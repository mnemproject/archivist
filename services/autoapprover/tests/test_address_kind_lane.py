"""The address-kind lane's custodian half: re-verify the intake's asks, answer, never twice, never past the limits.
The access rules (active asker, seat scoping) live in the toolbox's `answer_ask`; here it is faked."""
import json

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from autoapprover.address_kind import AddressKindLane, address_kind_enabled
from content import addresskindpackets as akp
from content.restorepackets import iso, parse_ts

DEP, GEN = "berlin-archive", "0x" + "93" * 32
T0 = parse_ts("2026-12-08T10:00:00Z")
KEY = Ed25519PrivateKey.generate()
ASKER = KEY.public_key().public_bytes_raw().hex()
OTHER = "ab" * 32


def _verify(addr, msg, sig):
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(addr)).verify(bytes.fromhex(sig), msg)
        return True
    except Exception:
        return False


def _ask(key=KEY, nonce="nonce-0000000000001", created_at="2026-12-08T09:59:30Z", addresses=(OTHER,), genesis=GEN,
         received_at="2026-12-08T09:59:40Z", dep=DEP):
    asker = key.public_key().public_bytes_raw().hex()
    addresses = list(addresses)
    sig = key.sign(akp.claim_msg(dep, genesis, asker, created_at, nonce, addresses)).hex()
    return akp.build_request(dep, {"asker": asker, "genesis": genesis, "created_at": created_at, "nonce": nonce,
                                   "addresses": addresses, "signature": sig}, received_at=received_at)


class Intake:
    def __init__(self, *asks):
        self.pending, self.answers = list(asks), []

    def list_pending_asks(self, dep):
        return list(self.pending)

    def respond_ask(self, dep, answer):
        self.answers.append(answer)


class Chain:
    def genesis_hash(self):
        return GEN


def lane(intake, answer=None, now=T0 + 20, **kw):
    calls = []

    def default(*, asker, addresses):
        calls.append((asker, addresses))
        return {"outcome": "answered", "results": {a: {"kind": "agent", "status": "active"} for a in addresses}}
    ln = AddressKindLane(intake=intake, answer=answer or default, deployment={"deployment_name": DEP}, chain=Chain(),
                         verify=_verify, now=lambda: now, **kw)
    ln.calls = calls
    return ln


def test_a_valid_ask_is_answered_with_kind_and_status_only():
    i = Intake(_ask())
    out = lane(i).drain()
    assert out["answered"] == 1 and out["errors"] == []
    (a,) = i.answers
    assert a["status"] == "answered" and a["results"] == {OTHER: {"kind": "agent", "status": "active"}}


def test_a_richer_answer_than_kind_and_status_is_cut_down():
    def rich(*, asker, addresses):
        return {"outcome": "answered", "results": {OTHER: {"kind": "person", "status": "active", "handle": "k3m9",
                                                           "email": "a@example.org"}}}
    i = Intake(_ask())
    lane(i, rich).drain()
    assert i.answers[0]["results"] == {OTHER: {"kind": "person", "status": "active"}}
    assert "example.org" not in json.dumps(i.answers)


def test_forged_signature_wrong_chain_and_wrong_uuid_are_refused_without_asking_the_directory():
    forged = {**_ask(), "signature": "00" * 64}
    swapped = {**_ask(nonce="nonce-0000000000002"), "addresses": ["cd" * 32]}
    elsewhere = _ask(nonce="nonce-0000000000003", genesis="0x" + "11" * 32)
    wrong_uuid = {**_ask(nonce="nonce-0000000000004"), "uuid": "not-the-derived-one"}
    i = Intake(forged, swapped, elsewhere, wrong_uuid)
    ln = lane(i)
    ln.drain()
    assert [a["status"] for a in i.answers] == ["refused"] * 4
    assert {a["reason_code"] for a in i.answers} == {"bad_request"} and ln.calls == []


def test_a_stale_ask_is_never_evaluated():
    i = Intake(_ask())
    ln = lane(i, now=T0 + 3600)
    ln.drain()
    assert i.answers[0]["reason_code"] == "too_old" and ln.calls == []


def test_a_replay_in_this_process_is_answered_once():
    i = Intake(_ask())
    ln = lane(i)
    ln.drain()
    ln.drain()                                             # the intake still lists it (a failed settle)
    assert len(i.answers) == 1 and len(ln.calls) == 1


def test_rate_limit_per_asker():
    asks = [_ask(nonce=f"nonce-{n:016d}") for n in range(akp.RATE_LIMIT + 3)]
    i = Intake(*asks)
    lane(i).drain()
    codes = [a.get("reason_code") for a in i.answers]
    assert codes[:akp.RATE_LIMIT] == [None] * akp.RATE_LIMIT and codes[akp.RATE_LIMIT:] == ["rate_limited"] * 3


def test_kill_switch_answers_unavailable_without_reading_the_directory():
    for value in ("0", "false", "off", "no"):
        assert not address_kind_enabled({"AUTOAPPROVER_ADDRESS_KIND": value})
    assert address_kind_enabled({}) and address_kind_enabled({"AUTOAPPROVER_ADDRESS_KIND": "1"})
    i = Intake(_ask())
    ln = lane(i, enabled=False)
    ln.drain()
    assert i.answers[0]["reason_code"] == "unavailable" and ln.calls == []


def test_a_refusal_from_the_toolbox_is_posted_as_a_fixed_reason():
    i = Intake(_ask())
    lane(i, lambda **_k: {"outcome": "refused", "code": "not_active"}).drain()
    a = i.answers[0]
    assert a["status"] == "refused" and a["reason_code"] == "not_active" and a["reason"] == akp.REFUSALS["not_active"]


def test_a_fault_on_one_ask_is_isolated_and_names_only_the_type():
    def boom(*, asker, addresses):
        if addresses == ["cd" * 32]:
            raise RuntimeError("secret value")
        return {"outcome": "answered", "results": {a: {"kind": "person", "status": "active"} for a in addresses}}
    i = Intake(_ask(addresses=["cd" * 32]), _ask(nonce="nonce-0000000000002"))
    out = lane(i, boom).drain()
    assert out["answered"] == 1 and out["errors"][0]["error"] == "address_kind: RuntimeError"
    assert "secret" not in json.dumps(out)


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
                                now=lambda: "2026-12-08T00:00:00Z", address_kind_drain=drain)
    i = Intake(_ask())
    proc(lane(i).drain).run_cycle()
    assert len(i.answers) == 1

    def boom():
        raise ConnectionError("intake down")
    report = proc(boom).run_cycle()
    assert {"uuid": None, "error": "address_kind drain: ConnectionError"} in report.errors


def test_slug_and_nickname_survive_the_lane_for_an_active_person_and_nothing_else_does():
    def labelled(*, asker, addresses):
        return {"outcome": "answered", "results": {OTHER: {"kind": "person", "status": "active", "slug": "mei",
                                                           "nickname": "mei-laptop", "email": "a@example.org"}}}
    i = Intake(_ask())
    lane(i, answer=labelled).drain()
    (a,) = i.answers
    assert a["results"] == {OTHER: {"kind": "person", "status": "active", "slug": "mei", "nickname": "mei-laptop"}}
