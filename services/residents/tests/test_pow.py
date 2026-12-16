"""R1c: the proof of work in front of the sign-in code request (docs/residents-build-plan.md)."""
from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient

from residents.app import PUBLIC, Config, create_app
from residents.directory import StaticDirectory
from residents.login import Login, MemoryCodeStore
from residents.mailer import RecordingMailer
from residents.pow import MAX_NUMBER, Pow, PowRefused, derive_key, solve
from residents.serve import online_pow
from residents.sessions import MemorySessionStore, Sessions

ORIGIN = "https://residents.example.org"
SAME = {"Sec-Fetch-Site": "same-origin"}
KEY = derive_key(b"s" * 32)


class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def _pow(clock=None, **kw):
    return Pow(KEY, max_number=2_000, now=clock or Clock(), **kw)


def _answer(p):
    ch = p.challenge()
    return dict(salt=ch["salt"], challenge=ch["challenge"], signature=ch["signature"], number=solve(ch))


# ---- the check itself ---------------------------------------------------------------------------------------------

def test_a_solved_challenge_passes_once():
    p = _pow()
    a = _answer(p)
    p.verify(**a)
    with pytest.raises(PowRefused, match="already used"):
        p.verify(**a)


def test_a_wrong_number_is_refused_and_does_not_spend_the_challenge():
    p = _pow()
    a = _answer(p)
    wrong = str((int(a["number"]) + 1) % p.max_number)
    with pytest.raises(PowRefused, match="wrong answer"):
        p.verify(**{**a, "number": wrong})
    p.verify(**a)                                        # the real answer still works: a wrong one marked nothing


def test_a_number_at_or_past_the_bound_is_refused():
    p = _pow()
    a = _answer(p)
    with pytest.raises(PowRefused):
        p.verify(**{**a, "number": str(p.max_number)})


def test_a_challenge_not_signed_by_this_portal_is_refused():
    p, other = _pow(), Pow(derive_key(b"t" * 32), max_number=2_000, now=Clock())
    a = _answer(other)
    with pytest.raises(PowRefused, match="not signed"):
        p.verify(**a)


def test_a_self_made_challenge_is_refused():
    """An attacker picks their own salt and number: easy to solve, but they cannot sign it."""
    import hashlib
    p = _pow()
    salt = f"{int(Clock()()) + 300:010d}." + "a" * 24
    ch = hashlib.sha256((salt + "0").encode()).hexdigest()
    with pytest.raises(PowRefused):
        p.verify(salt=salt, challenge=ch, signature="0" * 64, number="0")


def test_a_longer_expiry_cannot_be_written_into_the_salt():
    p = _pow()
    a = _answer(p)
    exp, rnd = a["salt"].split(".")
    with pytest.raises(PowRefused, match="not signed"):
        p.verify(**{**a, "salt": f"{int(exp) + 10**6:010d}.{rnd}"})


def test_an_expired_challenge_is_refused():
    clock = Clock()
    p = _pow(clock)
    a = _answer(p)
    clock.t += p.ttl + 1
    with pytest.raises(PowRefused, match="expired"):
        p.verify(**a)


@pytest.mark.parametrize("field,value", [
    ("salt", ""), ("salt", "1.2"), ("salt", "x" * 500), ("challenge", "Z" * 64), ("challenge", "a" * 63),
    ("signature", "A" * 64), ("number", "-1"), ("number", "01"), ("number", "1e3"), ("number", " 1"),
    ("number", "9" * 50), ("number", None),
])
def test_malformed_fields_are_refused_before_any_work(field, value):
    p = _pow()
    a = _answer(p)
    with pytest.raises(PowRefused):
        p.verify(**{**a, field: value})


def test_unicode_digits_in_the_salt_are_a_refusal_not_an_outage(portal):
    """Review of #884: `\\d` matched Arabic-Indic digits, `.encode("ascii")` then raised, and the page answered 503
    ("the directory cannot answer") to anyone, for free. They are malformed: a 400, nothing written."""
    p = _pow()
    a = _answer(p)
    salt = "\u0661" * 10 + "." + "a" * 24
    with pytest.raises(PowRefused, match="malformed"):
        p.verify(**{**a, "salt": salt})
    client, mailer, _ = portal
    work = {"pow_salt": salt, "pow_challenge": "a" * 64, "pow_signature": "b" * 64, "pow_number": "1"}
    r = client.post("/signin/code", data={"email": "ana@example.org", **work}, headers=SAME)
    assert r.status_code == 400 and mailer.sent == []


def test_the_key_is_derived_and_never_the_secret_itself():
    secret = b"s" * 32
    assert derive_key(secret) != secret and len(derive_key(secret)) == 32
    assert derive_key(secret) != derive_key(b"t" * 32)
    with pytest.raises(ValueError):
        derive_key(b"short")
    with pytest.raises(ValueError):
        Pow(b"short")


def test_the_default_work_is_small_enough_for_a_phone():
    assert 10_000 <= MAX_NUMBER <= 200_000


# ---- the online wiring: single use across instances, through the code store ----------------------------------------

def test_online_spends_a_challenge_once_across_instances_through_the_shared_store():
    codes = MemoryCodeStore()                            # stands in for the Datastore store both instances share
    one, two = online_pow(b"s" * 32, codes), online_pow(b"s" * 32, codes)
    ch = one.challenge()
    a = dict(salt=ch["salt"], challenge=ch["challenge"], signature=ch["signature"], number=solve(ch))
    one.verify(**a)
    with pytest.raises(PowRefused, match="already used"):
        two.verify(**a)                                  # another instance, same store: still spent


# ---- the portal ---------------------------------------------------------------------------------------------------

@pytest.fixture()
def portal():
    d = StaticDirectory({"ana": {"email": "ana@example.org", "rights": []}})
    mailer = RecordingMailer()
    codes = MemoryCodeStore()
    login = Login(codes, mailer, d.resolve, send_sync=True, tenant="Example", pepper=b"p" * 32)
    sessions = Sessions(MemorySessionStore(), b"s" * 32)
    p = Pow(KEY, max_number=2_000)
    app = create_app(Config(tenant="Example", origin=ORIGIN), login=login, sessions=sessions, directory=d, pow=p)
    return TestClient(app, base_url=ORIGIN), mailer, codes


def _form(html: str) -> dict:
    f = {k: re.search(rf'name="{k}" value="([^"]*)"', html).group(1)
         for k in ("pow_salt", "pow_challenge", "pow_signature")}
    f["max_number"] = int(re.search(r'data-pow-max="(\d+)"', html).group(1))
    return f


def _solved(html: str) -> dict:
    f = _form(html)
    n = solve({"salt": f["pow_salt"], "challenge": f["pow_challenge"], "max_number": f["max_number"]})
    return {"pow_salt": f["pow_salt"], "pow_challenge": f["pow_challenge"], "pow_signature": f["pow_signature"],
            "pow_number": n}


def test_the_sign_in_page_carries_a_fresh_challenge_and_the_script(portal):
    client, *_ = portal
    a, b = client.get("/").text, client.get("/").text
    assert _form(a)["pow_challenge"] != _form(b)["pow_challenge"]
    src = re.search(r'<script src="(/static/pow\.js\?v=[0-9a-f]{12})" defer></script>', a).group(1)
    js = client.get(src)
    assert js.status_code == 200 and js.headers["content-type"].startswith("text/javascript")
    assert "crypto.subtle.digest" in js.text
    assert ("GET", "/static/pow.js") in PUBLIC
    csp = client.get("/").headers["content-security-policy"]
    assert "script-src 'self'" in csp and "unsafe" not in csp and "default-src 'none'" in csp


def test_a_code_request_without_the_work_sends_nothing_and_spends_no_allowance(portal):
    client, mailer, codes = portal
    for _ in range(30):                                  # past every rate limit, if any were being counted
        r = client.post("/signin/code", data={"email": "ana@example.org"}, headers=SAME)
        assert r.status_code == 400 and "browser check" in r.text
    assert mailer.sent == []
    assert codes.get("ana@example.org") is None          # nothing stored, nothing counted
    html = client.get("/").text
    r = client.post("/signin/code", data={"email": "ana@example.org", **_solved(html)}, headers=SAME)
    assert r.status_code == 200 and len(mailer.sent) == 1


def test_a_solved_request_sends_the_code_and_a_replay_does_not(portal):
    client, mailer, _ = portal
    work = _solved(client.get("/").text)
    r = client.post("/signin/code", data={"email": "ana@example.org", **work}, headers=SAME)
    assert r.status_code == 200 and "Check your email" in r.text and len(mailer.sent) == 1
    again = client.post("/signin/code", data={"email": "ana@example.org", **work}, headers=SAME)
    assert again.status_code == 400 and len(mailer.sent) == 1
    assert _form(again.text)["pow_challenge"] != work["pow_challenge"]      # a refusal offers a fresh challenge


def test_the_refusal_is_the_same_for_a_known_and_an_unknown_address(portal):
    client, *_ = portal
    known = client.post("/signin/code", data={"email": "ana@example.org"}, headers=SAME)
    unknown = client.post("/signin/code", data={"email": "nobody@example.org"}, headers=SAME)
    strip = lambda t: re.sub(r'value="[^"]*"', "", re.sub(r"pow\.js\?v=\w+", "", t))      # noqa: E731
    assert known.status_code == unknown.status_code == 400 and strip(known.text) == strip(unknown.text)


def test_a_failing_used_mark_store_refuses_rather_than_waving_through():
    d = StaticDirectory({"ana": {"email": "ana@example.org", "rights": []}})
    mailer = RecordingMailer()
    login = Login(MemoryCodeStore(), mailer, d.resolve, send_sync=True, tenant="Example", pepper=b"p" * 32)

    def broken(_):
        raise RuntimeError("datastore down")

    p = Pow(KEY, max_number=2_000, mark_used=broken)
    app = create_app(Config(tenant="Example", origin=ORIGIN), login=login,
                     sessions=Sessions(MemorySessionStore(), b"s" * 32), directory=d, pow=p)
    client = TestClient(app, base_url=ORIGIN)
    r = client.post("/signin/code", data={"email": "ana@example.org", **_solved(client.get("/").text)},
                    headers=SAME)
    assert r.status_code == 503 and mailer.sent == []
