"""The machine-requests lane's custodian half (docs/design/admit-this-address.md §3, VA2): re-verify the intake's asks,
answer SIGNED and SEALED, never twice, never in clear, never past the limits. The access rules and the rows live in the
toolbox's `answer_ask`; here it is faked. The intake double models the real routes: the same pending asks, the same
`GET /pending` shape, and a respond route that keeps only the closed answer (`mrp.build_answer`)."""
import json

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from autoapprover.machine_requests import (MachineRequestsLane, deposits_from_pending, machine_requests_enabled)
from content import machinerequestpackets as mrp
from content.keywrap import generate_recipient_keypair, seal_key_to, unwrap_key_scheme
from content.restorepackets import iso, parse_ts

DEP, GEN = "berlin-archive", "0x" + "93" * 32
T0 = parse_ts("2026-12-12T10:00:00Z")
KEY = Ed25519PrivateKey.generate()
ASKER = KEY.public_key().public_bytes_raw().hex()
CUSTODIAN = Ed25519PrivateKey.generate()
CUSTODIAN_ADDR = CUSTODIAN.public_key().public_bytes_raw().hex()
ENC_PRIV, ENC_PUB = generate_recipient_keypair()
ROW = {"invite_id": "inv_X", "state": "waiting", "address": "5Gj9Qn" + "x" * 40, "origin": "console"}


def _verify(addr, msg, sig):
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(addr)).verify(bytes.fromhex(sig), msg)
        return True
    except Exception:
        return False


def _ask(key=KEY, nonce="nonce-0000000000001", created_at="2026-12-12T09:59:30Z", genesis=GEN,
         received_at="2026-12-12T09:59:40Z", dep=DEP):
    asker = key.public_key().public_bytes_raw().hex()
    sig = key.sign(mrp.claim_msg(dep, genesis, asker, created_at, nonce)).hex()
    return mrp.build_request(dep, {"asker": asker, "genesis": genesis, "created_at": created_at, "nonce": nonce,
                                   "signature": sig}, received_at=received_at)


class Intake:
    """The real intake's contract: the respond route keeps only the closed answer (`mrp.build_answer`)."""

    def __init__(self, *asks, pending=None, deposits_fail=False):
        self.pending, self.answers = list(asks), []
        self._pending_doc, self.deposit_reads, self._fail = pending, 0, deposits_fail

    def list_pending_asks(self, dep):
        return list(self.pending)

    def list_deposits(self, dep):
        self.deposit_reads += 1
        if self._fail:
            raise RuntimeError("intake down")
        return deposits_from_pending(self._pending_doc or {"pending": [], "invites": {}})

    def respond_ask(self, dep, answer):
        if answer["status"] == "answered":
            self.answers.append(mrp.build_answer(answer["uuid"], dep, sealed=answer["sealed"],
                                                 signature=answer["signature"], signer=answer["signer"],
                                                 created_at=answer["created_at"]))
        else:
            self.answers.append(mrp.build_answer(answer["uuid"], dep, refusal=answer.get("reason_code"),
                                                 created_at=answer["created_at"]))


class Chain:
    def genesis_hash(self):
        return GEN


def seal_to_asker(asker, uuid, payload):
    return seal_key_to(payload, ENC_PUB, context=mrp.seal_context(uuid)).hex()


def lane(intake, answer=None, seal=seal_to_asker, now=T0 + 20, **kw):
    calls, self_cache = [], []

    def default(*, asker, deposits, now, cache=None):
        calls.append((asker, deposits, now))
        self_cache.append(cache)
        return {"outcome": "answered", "person": {"handle": "k3x9q2ma"}, "requests": [ROW], "truncated": False}
    ln = MachineRequestsLane(intake=intake, answer=answer or default, seal=seal,
                             sign=lambda m: CUSTODIAN.sign(m).hex(), signer_address=CUSTODIAN_ADDR,
                             deployment={"deployment_name": DEP},
                             chain=Chain(), verify=_verify, now=lambda: now, **kw)
    ln.calls, ln.caches = calls, self_cache
    return ln


def test_the_answer_is_signed_by_the_custodian_and_sealed_to_the_asker_and_only_the_asker_can_open_it():
    i = Intake(_ask())
    out = lane(i).drain()
    assert out["answered"] == 1 and out["errors"] == []
    (a,) = i.answers
    assert a["status"] == "answered" and set(a) == {"uuid", "deployment", "status", "sealed", "signature", "signer",
                                                       "created_at"}
    assert "k3x9q2ma" not in json.dumps(a) and "inv_X" not in json.dumps(a)          # nothing in clear
    ask = _ask()
    body = mrp.answer_body(unwrap_key_scheme(bytes.fromhex(a["sealed"]), ENC_PRIV, context=mrp.seal_context(ask["uuid"])))
    assert body["requests"] == [ROW] and body["person"] == {"handle": "k3x9q2ma"} and body["uuid"] == ask["uuid"]
    assert a["signer"] == CUSTODIAN_ADDR                              # named, so the room can pin it
    msg = mrp.answer_msg(DEP, GEN, ask["uuid"], ASKER, a["created_at"], body, a["signer"])
    assert _verify(CUSTODIAN_ADDR, msg, a["signature"])
    # the signer is part of the signed bytes: naming another signer does not verify
    assert not _verify(CUSTODIAN_ADDR, mrp.answer_msg(DEP, GEN, ask["uuid"], ASKER, a["created_at"], body, "5Other"),
                       a["signature"])
    # the signature binds the body: a changed row does not verify
    tampered = {**body, "requests": [{**ROW, "address": "5Evil"}]}
    assert not _verify(CUSTODIAN_ADDR, mrp.answer_msg(DEP, GEN, ask["uuid"], ASKER, a["created_at"], tampered, a["signer"]),
                       a["signature"])


def test_the_envelope_is_padded_so_its_size_does_not_say_how_many_machines_wait():
    sizes = []
    for n in (0, 3):
        i = Intake(_ask(nonce=f"nonce-00000000000{n}0"))
        lane(i, lambda **_: {"outcome": "answered", "person": {"handle": "h"}, "requests": [ROW] * n,
                             "truncated": False}).drain()
        sizes.append(len(i.answers[0]["sealed"]))
    assert sizes[0] == sizes[1]


def test_a_body_that_cannot_be_sealed_is_refused_unavailable_and_never_posted_in_clear():
    i = Intake(_ask())
    lane(i, seal=lambda *a: None).drain()
    (a,) = i.answers
    assert a["status"] == "refused" and a["reason_code"] == "unavailable" and "sealed" not in a


def test_a_refusal_from_the_answerer_is_posted_as_its_fixed_code():
    for code in ("not_active", "not_interactive", "unavailable"):
        i = Intake(_ask())
        lane(i, lambda **_: {"outcome": "refused", "code": code}).drain()
        assert i.answers[0]["reason_code"] == code and "sealed" not in i.answers[0]


def test_the_deposits_come_from_the_intakes_pending_list_only_for_invite_deposits():
    pending = {"pending": [{"uuid": "d1", "address": "5New", "created_at": "1999-01-01T00:00:00Z",   # the depositor's claim
                            "profile": {"device": "mac-3"}},
                           {"uuid": "d2", "address": "5Open", "created_at": "2026-12-12T09:56:00Z"}],
               "invites": {"d1": {"invite_id": "inv_X", "first_use": True, "machine": "ab" * 32, "deposits": 1,
                                 "received_at": "2026-12-12T09:55:00Z"}}}
    i = Intake(_ask(), pending=pending)
    ln = lane(i)
    ln.drain()
    (_asker, deposits, now) = ln.calls[0]
    assert deposits == [{"uuid": "d1", "address": "5New", "nickname": "mac-3", "deposited_at": "2026-12-12T09:55:00Z",
                         "invite_id": "inv_X", "machine": "ab" * 32, "first_use": True, "deposits": 1}]
    assert now == iso(T0 + 20)


def test_an_unreadable_door_is_unavailable_for_every_ask_never_an_empty_answer():
    i = Intake(_ask(), _ask(nonce="nonce-0000000000002"), deposits_fail=True)
    ln = lane(i)
    out = ln.drain()
    assert [a["reason_code"] for a in i.answers] == ["unavailable"] * 2 and ln.calls == []
    assert out["errors"] == [{"uuid": None, "error": "machine_requests deposits: RuntimeError"}]


def test_the_door_is_read_once_per_cycle_and_not_at_all_when_nothing_is_asked():
    i = Intake(_ask(), _ask(nonce="nonce-0000000000002"))
    lane(i).drain()
    assert i.deposit_reads == 1
    j = Intake()
    lane(j).drain()
    assert j.deposit_reads == 0


def test_forged_signature_wrong_chain_wrong_uuid_and_other_kinds_are_refused_without_reading_anything():
    forged = {**_ask(), "signature": "00" * 64}
    elsewhere = _ask(nonce="nonce-0000000000003", genesis="0x" + "11" * 32)
    wrong_uuid = {**_ask(nonce="nonce-0000000000004"), "uuid": "not-the-derived-one"}
    other_kind = {**_ask(nonce="nonce-0000000000005"), "kind": "address_kind_request"}
    i = Intake(forged, elsewhere, wrong_uuid, other_kind)
    ln = lane(i)
    ln.drain()
    assert [a["status"] for a in i.answers] == ["refused"] * 4
    assert {a["reason_code"] for a in i.answers} == {"bad_request"} and ln.calls == []


def test_a_stale_ask_is_never_evaluated_and_a_replay_is_never_answered_twice():
    i = Intake(_ask())
    ln = lane(i, now=T0 + 3600)
    ln.drain()
    assert i.answers[0]["reason_code"] == "too_old" and ln.calls == []
    j = Intake(_ask())
    ln2 = lane(j)
    ln2.drain()
    ln2.drain()
    assert len(j.answers) == 1 and len(ln2.calls) == 1


def test_rate_limit_is_12_a_minute_per_asker():
    asks = [_ask(nonce=f"nonce-{i:016d}") for i in range(mrp.RATE_LIMIT + 3)]
    i = Intake(*asks)
    lane(i).drain()
    codes = [a.get("reason_code") for a in i.answers]
    assert codes[:mrp.RATE_LIMIT] == [None] * mrp.RATE_LIMIT and codes[mrp.RATE_LIMIT:] == ["rate_limited"] * 3


def test_one_bad_ask_does_not_stop_the_others_and_the_error_carries_only_a_type():
    def flaky(*, asker, deposits, now, cache=None):
        if len(flaky.n) == 0:
            flaky.n.append(1)
            raise ValueError("secret detail 5Gj9Qn")
        return {"outcome": "answered", "person": {"handle": "h"}, "requests": [], "truncated": False}
    flaky.n = []
    i = Intake(_ask(), _ask(nonce="nonce-0000000000002"))
    out = lane(i, flaky).drain()
    assert out["answered"] == 1 and len(out["errors"]) == 1 and "secret" not in json.dumps(out["errors"])


import pytest


@pytest.mark.parametrize("value,expected", [(None, True), ("", True), ("1", True), ("true", True), ("ON", True),
                                            ("yes", True), ("0", False), ("false", False), (" Off ", False),
                                            ("NO", False)])
def test_the_switch_is_on_by_default_and_only_an_explicit_off_closes_it(value, expected):
    env = {} if value is None else {"AUTOAPPROVER_MACHINE_REQUESTS": value}
    assert machine_requests_enabled(env) is expected


def test_a_mistyped_switch_leaves_the_lane_on_and_says_so(caplog):
    with caplog.at_level("WARNING", logger="autoapprover"):
        assert machine_requests_enabled({"AUTOAPPROVER_MACHINE_REQUESTS": "of"}) is True
    assert "not a recognised value" in caplog.text
    assert machine_requests_enabled(None) is True


def test_an_ask_for_another_archive_or_chain_is_refused_and_never_reaches_the_answerer():
    other_dep, other_chain = _ask(dep="paris-archive"), _ask(genesis="0x" + "11" * 32, nonce="nonce-0000000000002")
    i = Intake(other_dep, other_chain)
    ln = lane(i, lambda **k: pytest.fail("the answerer must not be called for an ask that is not this archive's"))
    ln.drain()
    assert {a["reason_code"] for a in i.answers} == {"bad_request"}


def test_the_cycle_runs_the_lane_and_a_fault_in_it_does_not_stop_the_cycle():
    from autoapprover.execute import Executor
    from autoapprover.intelligence import IntelligenceRouter
    from autoapprover.processor import RequestProcessor
    from autoapprover.state import InMemoryCursorStore, InMemoryStateBook
    from custodian_toolbox import ToolContext
    from test_processor import FakePolicyBook, FakePoster, FakeRequestBook

    def proc(drain):
        state = InMemoryStateBook()
        ex = Executor(bind_requester=None, submitter=None, granter=None, state=state, configurator_addr="5C",
                      toolbox_ctx=ToolContext(stack=object()))
        return RequestProcessor(request_book=FakeRequestBook([]), policy_book=FakePolicyBook([]), executor=ex,
                                router=IntelligenceRouter(state=state, http=FakePoster(), endpoint="https://x.example"),
                                cursor_store=InMemoryCursorStore(), state=state, signer="5C",
                                now=lambda: "2026-12-12T00:00:00Z", machine_requests_drain=drain)
    i = Intake(_ask())
    proc(lane(i).drain).run_cycle()
    assert len(i.answers) == 1

    def boom():
        raise ConnectionError("intake down")
    report = proc(boom).run_cycle()
    assert {"uuid": None, "error": "machine_requests drain: ConnectionError"} in report.errors


def test_a_deposit_is_dated_by_the_intakes_receipt_time_never_the_packets_own_claim_and_one_without_is_left_out():
    pending = {"pending": [{"uuid": "d1", "address": "5A", "created_at": "2099-01-01T00:00:00Z"},
                           {"uuid": "d2", "address": "5B", "created_at": "1999-01-01T00:00:00Z"}],
               "invites": {"d1": {"invite_id": "inv_X", "received_at": "2026-12-12T09:55:00Z"},
                           "d2": {"invite_id": "inv_X"}}}                      # an intake that predates the field
    got = {d["uuid"]: d["deposited_at"] for d in deposits_from_pending(pending)}
    assert got == {"d1": "2026-12-12T09:55:00Z"}              # d2 has no receipt time: left out, never ordered by a guess


def test_one_drain_shares_one_cache_with_every_ask_and_a_new_drain_starts_empty():
    i = Intake(_ask(), _ask(nonce="nonce-0000000000002"), _ask(nonce="nonce-0000000000003"))
    ln = lane(i)
    ln.drain()
    assert len(ln.caches) == 3 and ln.caches[0] is ln.caches[1] is ln.caches[2]
    first = ln.caches[0]
    ln._answered.clear()
    ln.drain()
    assert ln.caches[-1] is not first


def test_asks_are_drained_newest_first_so_a_flood_of_old_ones_cannot_starve_a_real_ask(monkeypatch):
    import autoapprover.machine_requests as m
    monkeypatch.setattr(m, "MAX_PER_CYCLE", 2)
    old = [_ask(nonce=f"nonce-{i:016d}", received_at=f"2026-12-12T09:59:{10 + i}Z") for i in range(3)]
    real = _ask(key=Ed25519PrivateKey.generate(), nonce="nonce-9999999999999", received_at="2026-12-12T09:59:55Z")
    i = Intake(*old, real)
    ln = lane(i)
    ln.drain()
    answered = {a["uuid"] for a in i.answers}
    assert real["uuid"] in answered and old[2]["uuid"] in answered and old[0]["uuid"] not in answered


def test_the_live_wiring_builds_the_lane_with_the_custodians_own_address_and_the_real_sealer(monkeypatch):
    """The boot failure the reviewer found: the lane needs `signer_address`. The wiring `api.live_app` calls is one
    function, built here with the switch's inputs; a missing argument is a TypeError at boot."""
    import types
    from autoapprover import machine_requests as m
    import custodian_toolbox.machine_requests_ask as mra
    sealed_with = {}
    monkeypatch.setattr(mra, "asker_sealer", lambda ctx, verify: sealed_with.update(ctx=ctx) or (lambda *a: None))
    signer = types.SimpleNamespace(ss58_address=CUSTODIAN_ADDR, sign=lambda m_: CUSTODIAN.sign(m_))
    env = {"INTAKE_URL": "http://intake.invalid", "INTAKE_CUSTODIAN_TOKEN": "t"}
    assert m.machine_requests_enabled({"AUTOAPPROVER_MACHINE_REQUESTS": "1"}) and m.machine_requests_enabled({})
    ln = m.make_machine_requests_lane(env, answer=lambda **k: {}, signer=signer, toolbox_ctx="ctx", chain=Chain(),
                                      verify=_verify, deployment_name=DEP, now=lambda: T0)
    assert ln._signer_address == CUSTODIAN_ADDR and sealed_with["ctx"] == "ctx"
