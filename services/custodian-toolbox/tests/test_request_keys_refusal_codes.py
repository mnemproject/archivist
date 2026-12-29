"""Every `request_keys` refusal carries a stable `code`, and `seat_keys.REFUSAL_FINAL` (the one place) says whether it
is FINAL (waiting never helps: the autoapprover rejects it) or may recover (it stays pending for the custodian).
One test per reason; the last test proves none is missing."""
import pytest
from custodian_toolbox.tools import seat_keys

from test_request_keys import (ASHA_ROOT, BOT, GONE, LAPTOP, OLD, OPEN_BOOK, SEALED_BOOK, STRANGER, DEPT, ROOT, DEP,
                               agent, machine, w)  # noqa: F401 — `w` is the fixture

SEEN: set = set()


def code_of(out):
    """The refusal's code: the answer's own, or the one shared by every refused book."""
    assert out["status"] == "refused", out
    codes = {out.get("code")} if out.get("code") else {r.get("code") for r in out["books"]}
    assert len(codes) == 1, codes
    code = codes.pop()
    SEEN.add(code)
    assert out["final"] is seat_keys.refusal_is_final(code)
    return code


def seat(w, who, ch=8):
    w.chain.actants[ch].append(who)


def test_identity_revoked_person(w):
    seat(w, GONE)
    assert code_of(w.run(GONE)) == "identity_revoked" and out_final(w, GONE)


def out_final(w, who):
    return w.run(who)["final"] is True


def test_identity_revoked_rotated_address(w):
    seat(w, OLD)
    assert code_of(w.run(OLD)) == "identity_revoked"


def test_identity_revoked_machine_address_in_the_directory(w):
    w.people.rows[LAPTOP] = ("revoked", "active")
    seat(w, LAPTOP)
    assert code_of(w.run(LAPTOP)) == "identity_revoked"


def test_identity_revoked_machines_person(w):
    w.people.rows[ASHA_ROOT] = ("active", "revoked")
    seat(w, LAPTOP)
    assert code_of(w.run(LAPTOP)) == "identity_revoked"


def test_machine_retired(w):
    w.records = [machine(ASHA_ROOT, "laptop", [(LAPTOP, "retired")], status="retired")]
    seat(w, LAPTOP)
    assert code_of(w.run(LAPTOP)) == "machine_retired" and w.run(LAPTOP)["final"] is True


def test_identity_pending_may_recover(w):
    w.people.rows[ASHA_ROOT] = ("pending", "active")
    seat(w, ASHA_ROOT)
    assert code_of(w.run(ASHA_ROOT)) == "identity_pending" and w.run(ASHA_ROOT)["final"] is False


def test_identity_suspended_may_recover(w):
    w.people.rows[ASHA_ROOT] = ("active", "suspended")
    seat(w, ASHA_ROOT)
    assert code_of(w.run(ASHA_ROOT)) == "identity_suspended" and w.run(ASHA_ROOT)["final"] is False


def test_identity_unlisted_may_recover(w):
    seat(w, STRANGER)
    assert code_of(w.run(STRANGER)) == "identity_unlisted" and w.run(STRANGER)["final"] is False


def test_agent_chain_unresolved_may_recover(w):
    w.records = [machine(ASHA_ROOT, "laptop", [(LAPTOP, "retired")], status="retired"), agent(ASHA_ROOT, "laptop", BOT)]
    seat(w, BOT)
    assert code_of(w.run(BOT)) == "agent_chain_unresolved" and w.run(BOT)["final"] is False


def test_machine_claimed_by_two_persons_may_recover(w):
    w.people.rows[STRANGER] = ("active", "active")
    w.records = [machine(ASHA_ROOT, "laptop", [(LAPTOP, "active")]), machine(STRANGER, "other", [(LAPTOP, "active")])]
    seat(w, LAPTOP)
    assert code_of(w.run(LAPTOP)) == "machine_claimed_twice" and w.run(LAPTOP)["final"] is False


def test_a_machine_filed_under_ones_address_but_owned_by_another_gets_no_key(w):
    """`person` is only the key a machine is filed under: `owner.handle` says whose it is."""
    w.people.rows[STRANGER] = ("active", "active")
    whose = {a: w.people.resolve(a)["handle"] for a in (ASHA_ROOT, STRANGER)}
    seat(w, LAPTOP)
    laptop = machine(ASHA_ROOT, "laptop", [(LAPTOP, "active")])
    w.people.merged_into = lambda _handle: None
    w.records = [{**laptop, "owner": {"handle": whose[STRANGER]}}]
    out = w.run(LAPTOP)
    assert code_of(out) == "machine_claimed_twice" and out["final"] is False and w.deliverer.calls == []
    w.records = [{**laptop, "owner": {"handle": whose[ASHA_ROOT]}}]
    assert w.run(LAPTOP)["status"] == "delivered"


def test_no_seat_now_is_final(w):
    seat(w, ASHA_ROOT)
    w.chain.actants[8].remove(ASHA_ROOT)
    out = w.run(ASHA_ROOT)
    assert code_of(out) == "no_seat" and out["final"] is True


def test_no_seat_seen_in_a_namespace_may_recover(w):
    out = w.run(ASHA_ROOT, scope="namespace", path="/berlin/open")
    assert code_of(out) == "no_seat_in_namespace" and out["final"] is False


def test_a_namespace_with_a_final_refusal_per_book_is_final(w):
    seat(w, BOT)
    w.chain.actants[103].append(BOT)
    out = w.run(BOT, scope="namespace", path="/berlin/open")
    assert out["status"] == "refused" and out["final"] is True


def test_a_namespace_with_an_unreadable_book_is_not_final(w, monkeypatch):
    seat(w, BOT)
    w.chain.actants[103].append(BOT)
    real = w.chain.channel_for_book
    def flaky(bk):
        if bk == "bk-open2":
            raise ConnectionError("rpc")
        return real(bk)
    monkeypatch.setattr(w.chain, "channel_for_book", flaky)
    out = w.run(BOT, scope="namespace", path="/berlin/open")
    assert out["status"] == "refused" and out["final"] is False and out["unread"] == 1


def test_a_truncated_namespace_is_not_final(w, monkeypatch):
    seat(w, BOT)
    w.chain.actants[103].append(BOT)
    monkeypatch.setattr(seat_keys, "REQUEST_KEYS_MAX_BOOKS", 0)
    seat(w, BOT, 9)
    out = w.run(BOT, scope="namespace", path="/berlin/open")
    assert out.get("truncated") and out.get("final") in (False, None)


def test_an_agent_that_is_a_namespace_actant_is_final(w):
    seat(w, BOT)
    w.chain.actants[103].append(BOT)
    out = w.run(BOT)
    assert code_of(out) == "agent_namespace_actant" and out["final"] is True


def test_sealed_may_recover(w):
    w.chain.actants[ROOT].append(ASHA_ROOT)
    w.chain.actants[7].append(ASHA_ROOT)
    out = w.run(ASHA_ROOT, book=SEALED_BOOK)
    assert code_of(out) == "sealed" and out["final"] is False


def test_escrow_home_may_recover(w):
    out = w.run(ASHA_ROOT, deployment={**DEP, "custodian_principal_book": OPEN_BOOK})
    assert code_of(out) == "escrow_home" and out["final"] is False


def test_not_content_may_recover(w):
    seat(w, ASHA_ROOT)
    out = w.run(ASHA_ROOT, book="some-request-book")
    assert code_of(out) == "not_content" and out["final"] is False


def test_not_a_namespace_may_recover(w):
    out = w.run(ASHA_ROOT, scope="namespace", path="/berlin/nowhere")
    assert code_of(out) == "not_a_namespace" and out["final"] is False


def test_a_mixed_namespace_refusal_is_not_final(w):
    """One book refused for good beside one that may recover: the custodian still looks."""
    seat(w, BOT)
    seat(w, BOT, 9)
    w.chain.actants[103].append(BOT)                   # final on both books ...
    w.records = w.records                              # (agent_namespace_actant)
    out = w.run(BOT, scope="namespace", path="/berlin/open", deployment={**DEP, "custodian_principal_book": "bk-open2"})
    codes = {r["code"] for r in out["books"]}
    assert codes == {"agent_namespace_actant", "escrow_home"} and out["final"] is False


def test_an_unknown_or_missing_code_is_never_final():
    assert not seat_keys.refusal_is_final("brand_new") and not seat_keys.refusal_is_final(None)


def test_every_reason_is_classified_and_tested():
    """Each code in the table has a test above that names it (read from this file, so it needs no run order)."""
    import pathlib
    src = pathlib.Path(__file__).read_text()
    missing = [c for c in seat_keys.REFUSAL_FINAL if f'== "{c}"' not in src]
    assert not missing, missing
