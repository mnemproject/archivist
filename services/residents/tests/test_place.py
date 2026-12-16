"""The place (docs/residents-build-plan.md R5c): its logo in every page's header, and the mnem look on a phone.

R5c's acceptance on the portal side, each a test: the header shows the logo when the custodian has set one (with the
tenant's name as its alt text) and the wordmark — the name over the portal's domain — when not, on EVERY page (sign-in,
the code page, home, the inbox, a job page, and the error pages); `/logo` is public, serves only an image with its CID
as the ETag (304 on a match), and says nothing when unset (404); the portal reads the logo from the hands cached by CID
and never fails a page over it; a resident's session has no way to set it; the CSP is unchanged; and every page is
built for a 360 px phone (one column, nothing wider than the screen, phone-kind inputs with visible labels, the serif
voice for greetings, empty states and guidance, light and dark by the system's theme only).
"""
from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient

from residents import pages
from residents.app import PUBLIC, Config, create_app
from residents.jobs import HandsJobs
from residents.login import Login, MemoryCodeStore
from residents.logo import HandsLogo, StaticLogo
from residents.mailer import RecordingMailer
from residents.sessions import MemorySessionStore, Sessions

from .test_job_pages import HANDS, JOB, ORIGIN, SAME, TOKEN, FakeHands, _directory, _sign_in

CID = "bafkreih4chlpfdsz2pgdhqfrjtvwis7qsaxl2y6wcimn77u6pwwhyjkfii"
CID2 = "bafkreibm6jg3ux5qumhcn2b3flc3tyu6dmlb4xa7u5bf44yegnrjhc4yeq"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + b"\x00" * 40
WEBP = b"RIFF\x20\x00\x00\x00WEBPVP8 " + b"\x00" * 30
CSP = pages.CSP                     # R5c changes no directive (R5d adds media-src 'self'): every page carries this
HTML = {"Accept": "text/html,application/xhtml+xml"}


class FakeLogoHands:
    """The hands' `GET /residents/logo`, answering from one slot, recording every call."""

    def __init__(self, data=PNG, cid=CID, ctype="image/png"):
        self.data, self.cid, self.ctype = data, cid, ctype
        self.calls, self.down = [], False

    def request(self, method, url, headers, body):
        self.calls.append((method, url, dict(headers)))
        if self.down:
            raise OSError("connection refused")
        assert headers["Authorization"] == f"Bearer {TOKEN}" and method == "GET"
        assert url == f"{HANDS}/residents/logo"
        if self.data is None:
            return 404, {"content-type": "application/json"}, b'{"detail":"no logo"}'
        if headers.get("If-None-Match") == f'"{self.cid}"':
            return 304, {"etag": f'"{self.cid}"'}, b""
        return 200, {"Content-Type": self.ctype, "ETag": f'"{self.cid}"', "X-Logo-Cid": self.cid}, self.data


def _kit(logo=None):
    d, mailer, hands = _directory(), RecordingMailer(), FakeHands()
    login = Login(MemoryCodeStore(), mailer, d.resolve, send_sync=True, tenant="Example", pepper=b"p" * 32)
    sessions = Sessions(MemorySessionStore(), b"s" * 32)
    jobs = HandsJobs(HANDS, TOKEN, request=hands.request)
    app = create_app(Config(tenant="Example", origin=ORIGIN), login=login, sessions=sessions, directory=d, jobs=jobs,
                     logo=logo)
    k = type("K", (), {})()
    k.client, k.mailer, k.hands, k.sessions = TestClient(app, base_url=ORIGIN), mailer, hands, sessions
    return k


@pytest.fixture()
def plain():
    return _kit()


@pytest.fixture()
def logoed():
    return _kit(StaticLogo(PNG, CID))


def _every_page(k) -> dict:
    """Every page a person can land on, signed out and in: {what: response}."""
    out = {"sign-in": k.client.get("/"),
           "signed-out job link": k.client.get(f"/jobs/{JOB}"),
           "signed-out inbox (error)": k.client.get("/jobs", headers=HTML),
           "code page": k.client.post("/signin/code", data={"email": "ana@example.org"}, headers=SAME)}
    _sign_in(k, "ana@example.org")
    out["home"] = k.client.get("/")
    out["inbox"] = k.client.get("/jobs")
    out["job page"] = k.client.get(f"/jobs/{JOB}")
    out["missing job (error)"] = k.client.get("/jobs/0b7d8a52-6f0e-4c1a-9d3b-000000000000")
    out["nowhere (error)"] = k.client.get("/no/such/page", headers=HTML)
    k.hands.down = True
    out["outage (error)"] = k.client.get("/jobs")
    k.hands.down = False
    return out


# ---- the header: the logo when set, the wordmark when not ---------------------------------------------------------

def test_EVERY_PAGE_SHOWS_THE_LOGO_WHEN_ONE_IS_SET(logoed):
    for what, r in _every_page(logoed).items():
        assert r.headers["content-type"].startswith("text/html"), what
        head = re.search(r'<header class="site">.*?</header>', r.text, re.S)
        assert head, what
        assert f'<img class="place-logo" src="/logo?v={CID}" alt="Example">' in head.group(0), what
        assert "place-name" not in head.group(0) and "place-domain" not in head.group(0), what


def test_EVERY_PAGE_SHOWS_THE_WORDMARK_WHEN_NONE_IS_SET(plain):
    for what, r in _every_page(plain).items():
        head = re.search(r'<header class="site">.*?</header>', r.text, re.S)
        assert head, what
        assert ('<a class="place wordmark" href="/"><span class="place-name">Example</span>'
                '<span class="place-domain">residents.example.org</span></a>') in head.group(0), what
        assert "<img" not in head.group(0), what


def test_THE_WORDMARK_IS_THE_DISPLAY_FACE_OVER_THE_DOMAIN_IN_MONO(plain):
    css = pages.STYLE
    name = re.search(r"\.place-name\{([^}]*)\}", css).group(1)
    domain = re.search(r"\.place-domain\{([^}]*)\}", css).group(1)
    assert "font-family:var(--font-display)" in name and "font-family:var(--font-mono)" in domain


def test_THE_LOGO_AND_THE_NAME_ARE_ESCAPED():
    page = pages.signin(pages.Place('A "place" <b>', "residents.example.org", CID))
    assert 'alt="A &quot;place&quot; &lt;b&gt;"' in page and "<b>" not in page.split("</header>")[0]


# ---- /logo: public, an image only, ETag by CID ----------------------------------------------------------------------

def test_THE_LOGO_IS_SERVED_PUBLICLY_WITH_ITS_CID_AS_THE_ETAG(logoed):
    assert ("GET", "/logo") in PUBLIC
    r = logoed.client.get("/logo")                                   # no session: the sign-in page shows it too
    assert r.status_code == 200 and r.content == PNG
    assert r.headers["content-type"] == "image/png" and r.headers["etag"] == f'"{CID}"'
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["cache-control"] == "public, max-age=300"
    assert r.headers["content-security-policy"] == CSP
    again = logoed.client.get("/logo", headers={"If-None-Match": f'"{CID}"'})
    assert again.status_code == 304 and again.content == b""
    other = logoed.client.get("/logo", headers={"If-None-Match": f'"{CID2}"'})
    assert other.status_code == 200 and other.content == PNG
    assert "set-cookie" not in r.headers


def test_NO_LOGO_IS_A_404_THAT_SAYS_NOTHING(plain):
    r = plain.client.get("/logo")
    assert r.status_code == 404 and r.content == b""


def test_A_RESIDENTS_SESSION_CANNOT_SET_THE_LOGO(logoed):
    """The logo is the custodian's (the hands' settings bearer). The portal holds no such bearer and has no route
    that writes one: a signed-in resident's PUT, POST or DELETE to /logo goes nowhere, and the hands are never asked."""
    k = logoed
    _sign_in(k, "ana@example.org")
    before = list(k.hands.calls)
    for method in ("PUT", "POST", "DELETE", "PATCH"):
        r = k.client.request(method, "/logo", content=PNG, headers={**SAME, "Content-Type": "image/png"})
        assert r.status_code in (404, 405), method
        r = k.client.request(method, "/settings/logo", content=PNG, headers={**SAME, "Content-Type": "image/png"})
        assert r.status_code in (401, 404, 405), method
    assert k.hands.calls == before
    assert k.client.get("/logo").content == PNG                       # unchanged
    import inspect

    from residents import logo as logo_module
    src = inspect.getsource(logo_module)
    assert re.findall(r'\{self\.hands_url\}([^"]*)"', src) == ["/residents/logo"]   # the one route it asks …
    assert re.findall(r'self\._request\("([A-Z]+)"', src) == ["GET"]                 # … and only to read


# ---- the hands' logo, cached by CID ----------------------------------------------------------------------------------

def test_THE_PORTAL_ASKS_THE_HANDS_AT_MOST_ONCE_A_TTL_AND_REVALIDATES_BY_CID():
    fake, now = FakeLogoHands(), [1000.0]
    logo = HandsLogo(HANDS, TOKEN, request=fake.request, ttl=300, clock=lambda: now[0])
    k = _kit(logo)
    for _ in range(5):
        assert f'src="/logo?v={CID}"' in k.client.get("/").text
        assert k.client.get("/logo").content == PNG
    assert len(fake.calls) == 1 and "If-None-Match" not in fake.calls[0][2]
    now[0] += 301
    assert k.client.get("/logo").content == PNG                       # a 304: the bytes kept
    assert len(fake.calls) == 2 and fake.calls[1][2]["If-None-Match"] == f'"{CID}"'
    fake.data, fake.cid, fake.ctype = WEBP, CID2, "image/webp"        # the custodian gives a new one
    now[0] += 301
    r = k.client.get("/logo")
    assert r.content == WEBP and r.headers["etag"] == f'"{CID2}"' and r.headers["content-type"] == "image/webp"
    assert f'src="/logo?v={CID2}"' in k.client.get("/").text
    fake.data = None                                                   # … and then removes it
    now[0] += 301
    assert k.client.get("/logo").status_code == 404
    assert 'class="place wordmark"' in k.client.get("/").text


def test_AN_OUTAGE_KEEPS_THE_LAST_LOGO_AND_NEVER_FAILS_A_PAGE():
    fake, now = FakeLogoHands(), [1000.0]
    logo = HandsLogo(HANDS, TOKEN, request=fake.request, ttl=300, clock=lambda: now[0])
    k = _kit(logo)
    assert k.client.get("/logo").content == PNG
    fake.down, now[0] = True, now[0] + 301
    r = k.client.get("/")
    assert r.status_code == 200 and f'src="/logo?v={CID}"' in r.text
    assert k.client.get("/logo").content == PNG
    calls = len(fake.calls)
    for _ in range(3):
        k.client.get("/")
    assert len(fake.calls) == calls                                    # not asked again until the TTL is out
    cold_fake = FakeLogoHands()
    cold_fake.down = True
    cold = _kit(HandsLogo(HANDS, TOKEN, request=cold_fake.request, clock=lambda: 0.0))
    r = cold.client.get("/")
    assert r.status_code == 200 and 'class="place wordmark"' in r.text      # never a logo: the wordmark
    assert cold.client.get("/logo").status_code == 404


@pytest.mark.parametrize("data, ctype", [
    (b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>', "image/png"),
    (b"<!doctype html><script>alert(1)</script>", "image/png"),
    (PNG, "image/svg+xml"),
    (PNG, "text/html"),
    (WEBP, "image/png"),                                               # the type must be the bytes' own
])
def test_THE_PORTAL_SERVES_ONLY_AN_IMAGE_WHATEVER_THE_HANDS_ANSWER(data, ctype):
    fake = FakeLogoHands(data=data, ctype=ctype)
    k = _kit(HandsLogo(HANDS, TOKEN, request=fake.request))
    assert k.client.get("/logo").status_code == 404
    assert 'class="place wordmark"' in k.client.get("/").text


def test_A_MALFORMED_CID_IS_NOT_TAKEN():
    fake = FakeLogoHands(cid='x" onerror="alert(1)')
    k = _kit(HandsLogo(HANDS, TOKEN, request=fake.request))
    assert k.client.get("/logo").status_code == 404 and "onerror" not in k.client.get("/").text


def test_A_STATIC_LOGO_IS_AN_IMAGE_AND_ITS_CID():
    with pytest.raises(ValueError):
        StaticLogo(b"<svg/>", CID)
    with pytest.raises(ValueError):
        StaticLogo(PNG, "not-a-cid")
    assert StaticLogo().current() is None


# ---- the CSP is unchanged -----------------------------------------------------------------------------------------------

def test_THE_CSP_IS_UNCHANGED_ON_EVERY_PAGE(logoed):
    # exactly these directives: R5d added `media-src 'self'` (the job's video and its subtitle tracks), nothing else
    assert CSP == ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
                   "media-src 'self'; connect-src 'self'; form-action 'self'; frame-ancestors 'none'; "
                   "base-uri 'none'")
    for d in ("default-src 'none'", "script-src 'self'", "img-src 'self' data:", "media-src 'self'",
              "connect-src 'self'"):
        assert d in CSP
    assert "unsafe" not in CSP
    for what, r in _every_page(logoed).items():
        assert r.headers["content-security-policy"] == CSP, what
        assert "<script>" not in r.text, what                                    # no inline script
        for tag in re.findall(r"<[a-z][^>]*>", r.text):
            assert not re.search(r"\son[a-z]+\s*=", re.sub(r'"[^"]*"', '""', tag)), (what, tag)   # no handlers


# ---- a 360 px phone -----------------------------------------------------------------------------------------------------

def _rules_outside_media(css: str) -> str:
    """The stylesheet without its `@media (min-width…)` blocks (what a 360 px phone obeys)."""
    out, i = [], 0
    for m in re.finditer(r"@media[^{]*\{", css):
        out.append(css[i:m.start()])
        depth, j = 1, m.end()
        while depth:
            depth += {"{": 1, "}": -1}.get(css[j], 0)
            j += 1
        i = j
    out.append(css[i:])
    return "".join(out)


def _px(v: str) -> float:
    n = float(re.match(r"[\d.]+", v).group(0))
    return n * 16 if v.endswith("rem") or v.endswith("em") else n


def test_NOTHING_A_PHONE_SHOWS_IS_WIDER_THAN_360_PX():
    """As far as a unit test can say it: the viewport is the device's; no rule a phone obeys sets a width or a
    minimum width past 360 px, or keeps text from wrapping; the column only CAPS its width; inputs, buttons and images
    fit their column; long names and addresses break."""
    phone = _rules_outside_media(pages.STYLE)
    for prop, val in re.findall(r"(?<![-\w])(width|min-width|flex-basis|grid-template-columns)\s*:\s*([^;}]+)", phone):
        for size in re.findall(r"[\d.]+(?:px|rem|em)\b", val):
            assert _px(size) <= 360, (prop, val)
    assert "nowrap" not in phone and "100vw" not in phone
    assert re.search(r"main\{max-width:[^;]+;margin:0 auto;padding:[^}]*1\.25rem", phone)
    assert re.search(r"input,textarea\{[^}]*width:100%;max-width:100%", phone)
    assert re.search(r"button\{[^}]*width:100%", phone)
    assert "img{max-width:100%}" in phone and "*{box-sizing:border-box}" in phone
    for cls in ("place-name", "place-domain", "who"):
        assert re.search(rf"\.{cls}\{{[^}}]*overflow-wrap:anywhere", phone), cls
    review = (pages.STATIC_DIR / "subtitle_review.css").read_text()
    assert re.search(r"@media \(max-width:40rem\)\{\s*\.sr-row\{grid-template-columns:minmax\(0,1fr\) minmax\(0,1fr\)\}",
                     review)


def test_EVERY_PAGE_IS_ONE_COLUMN_FOR_THE_DEVICE_WIDTH_WITH_LARGE_TARGETS(logoed):
    for what, r in _every_page(logoed).items():
        assert '<meta name="viewport" content="width=device-width,initial-scale=1">' in r.text, what
        assert "user-scalable" not in r.text and "maximum-scale" not in r.text, what      # zoom is never taken away
        assert "<table" not in r.text, what
    assert "min-height:48px" in pages.STYLE and re.search(r"\.site button\{[^}]*min-height:44px", pages.STYLE)


def test_EVERY_INPUT_IS_KIND_TO_A_PHONE_KEYBOARD_WITH_A_VISIBLE_LABEL(logoed):
    seen = 0
    for what, r in _every_page(logoed).items():
        for tag in re.findall(r"<(?:input|textarea)\b[^>]*>", r.text):
            if 'type="hidden"' in tag:
                continue
            seen += 1
            ident = re.search(r'id="([^"]+)"', tag).group(1)
            assert f'<label for="{ident}">' in r.text, (what, tag)
            assert r.text.index(f'<label for="{ident}">') < r.text.index(tag), (what, tag)    # above the field
            if 'type="file"' in tag:                    # a picture picker (R5d) opens no keyboard: label only
                assert 'accept="image/*"' in tag, (what, tag)
                continue
            assert "autocomplete=" in tag and "enterkeyhint=" in tag, (what, tag)
            if tag.startswith("<input"):
                assert "inputmode=" in tag, (what, tag)
    assert seen >= 2


def test_THE_SERIF_VOICE_SPEAKS_THE_GREETINGS_EMPTY_STATES_AND_GUIDANCE(plain):
    serif = re.search(r"\.voice,\.prose,p\.muted,\.empty\{font-family:var\(--font-serif\)", pages.STYLE)
    assert serif
    k = plain
    assert '<p class="voice">Welcome to Example.</p>' in k.client.get("/").text
    k.hands.jobs.clear()
    _sign_in(k, "ana@example.org")
    assert '<p class="voice">Good to have you here at Example.</p>' in k.client.get("/").text
    inbox = k.client.get("/jobs").text
    assert '<p class="empty">' in inbox and '<p class="prose">' in inbox
    err = k.client.get("/nowhere", headers=HTML)
    assert err.status_code == 404 and '<p class="prose">' in err.text


def test_LIGHT_AND_DARK_FOLLOW_THE_SYSTEM_ONLY(logoed):
    assert "@media (prefers-color-scheme: dark)" in pages.TOKENS
    for what, r in _every_page(logoed).items():
        assert "data-theme" not in r.text and '<meta name="color-scheme" content="light dark">' in r.text, what
    assert "prefers-color-scheme" not in pages.STYLE                 # residents.css has no palette of its own
    assert not re.search(r"#[0-9a-fA-F]{3,8}\b|rgba?\(|hsla?\(", pages.STYLE)


def test_THE_REVIEW_SCREEN_WEARS_THE_MNEM_TOKENS_ON_THE_JOB_PAGE():
    rule = re.search(r"#job\{([^}]*)\}", pages.STYLE).group(1)
    for var, token in (("--bg", "--paper"), ("--fg", "--ink"), ("--muted", "--ink-muted"), ("--sr-bad", "--critical")):
        assert f"{var}:var({token})" in rule


def test_A_BROWSER_GETS_AN_ERROR_PAGE_AND_AN_API_CLIENT_ITS_JSON(plain):
    k = plain
    page = k.client.get("/jobs", headers=HTML)
    assert page.status_code == 401 and page.headers["content-type"].startswith("text/html")
    assert "<h1>Sign in first</h1>" in page.text and '<header class="site">' in page.text
    api = k.client.get("/jobs")
    assert api.status_code == 401 and api.json() == {"detail": "sign in first"}


def test_A_PAGE_NAMING_A_NEWER_CID_REFETCHES_ONCE_AND_NEVER_CACHES_A_MISMATCH():
    fake, now = FakeLogoHands(), [1000.0]
    k = _kit(HandsLogo(HANDS, TOKEN, request=fake.request, ttl=300, clock=lambda: now[0]))
    assert k.client.get("/logo").content == PNG and len(fake.calls) == 1
    fake.data, fake.cid, fake.ctype = WEBP, CID2, "image/webp"               # changed at the hands, cache still fresh
    r = k.client.get(f"/logo?v={CID2}")                                       # a page that already names the new one
    assert len(fake.calls) == 2 and r.content == WEBP and r.headers["cache-control"] == "public, max-age=300"
    r = k.client.get(f"/logo?v={CID}")                                        # an older page: refetch is rate-limited
    assert len(fake.calls) == 2 and r.content == WEBP and r.headers["cache-control"] == "no-store"
    now[0] += 11
    r = k.client.get("/logo?v=bafkreiaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")   # still not it after a refetch
    assert len(fake.calls) == 3 and r.headers["cache-control"] == "no-store"
    k.client.get("/logo?v=not-a-cid")                                         # not CID-shaped: never forces a call
    assert len(fake.calls) == 3


def test_THE_LOGO_CACHE_IS_SINGLE_FLIGHT_AND_NEVER_HOLDS_A_READER():
    import threading
    import time as _t
    gate, fake = threading.Event(), FakeLogoHands()
    calls = []

    def slow(method, url, headers, body):
        calls.append(1)
        gate.wait(5)
        return fake.request(method, url, headers, body)
    logo = HandsLogo(HANDS, TOKEN, request=slow)
    out = []
    first = threading.Thread(target=lambda: out.append(logo.current()))
    first.start()
    while not calls:
        _t.sleep(0.01)
    t0 = _t.monotonic()
    assert logo.current() is None                                             # served the (empty) cache at once …
    assert _t.monotonic() - t0 < 1.0 and len(calls) == 1                      # … without a second hands call
    gate.set()
    first.join()
    assert out[0].cid == CID and logo.current().cid == CID and len(calls) == 1


def test_A_FLIGHT_THAT_DIES_STILL_ENDS_SO_THE_NEXT_READER_ASKS_AGAIN():
    """R5c review nit: the single-flight cleanup is in a `finally`. A BaseException out of the fetch (not an
    Exception: the outage path catches those) must not leave `_inflight` set, or every later reader would wait on a
    flight that never lands and the cache would never refresh."""
    fake = FakeLogoHands()
    boom = [True]

    class Dying(BaseException):
        pass

    def dies_once(method, url, headers, body):
        if boom:
            boom.clear()
            raise Dying()
        return fake.request(method, url, headers, body)
    logo = HandsLogo(HANDS, TOKEN, request=dies_once)
    with pytest.raises(Dying):
        logo.current()
    assert logo._inflight is None                                             # the flight is over …
    assert logo.current().cid == CID                                          # … so the next reader asks, and gets it


def test_AN_ERROR_PAGE_KEEPS_SIGN_OUT_FOR_A_SIGNED_IN_RESIDENT(plain):
    k = plain
    _sign_in(k, "ana@example.org")
    r = k.client.get("/no/such/page", headers=HTML)
    assert r.status_code == 404 and "ana@example.org" in r.text and 'action="/signout"' in r.text


def test_THE_HIDDEN_ATTRIBUTE_ALWAYS_HIDES():
    assert "[hidden]{display:none!important}" in pages.STYLE
