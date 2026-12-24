"""arann's inbox answers a `request_keys` by the custodian's own hand (docs/design/namespace-own-book-keys.md), with the
toolbox's `request_keys`: proven filed by its requester, checked against the archive's people directory, and recorded on
the request as the hosted custodian's narrow rule records it. What the tool refuses stays open."""
import pytest

from arann import toolbox as tb
from test_local_namespace_requests import CTX, REQ, inbox

BOOK = "bk-1"
KEYS = {**REQ, "uuid": "abcd1111-2222-4333-8444-555566667777", "kind": "request_keys", "target": BOOK,
        "params": {"scope": "book", "book_uuid": BOOK}}
FOLDER = {**KEYS, "uuid": "abcd2222-2222-4333-8444-555566667777", "target": "/acme/lab",
          "params": {"scope": "namespace", "path": "/acme/lab"}}
DEP = {"deployment_name": "berlin", "genesis": "0x1", "directory_databook": {"uuid": "DIR", "channel": 9}}


def answer(status="delivered", outcome="delivered", **kw):
    return {"request_keys": {"status": status, "books": [{"book_uuid": BOOK, "outcome": outcome}], **kw}}


def desk(tmp_path, req=KEYS, results=None, dep=DEP, **kw):
    r, calls, book = inbox(tmp_path, [req], results=results or answer(), **kw)
    r._dep = None if dep is None else (lambda: dep)
    return r, calls, book


def test_the_inbox_offers_the_approval(tmp_path):
    r, _, _ = desk(tmp_path)
    row, = r.requests(None, {})["requests"]
    assert row["approvable"] is True and row["by_hand"] is False


def test_approving_runs_the_shared_tool_for_the_address_that_filed_it_and_files_the_answer(tmp_path):
    r, calls, book = desk(tmp_path)
    out = r.approve_request(CTX, {"uuid": KEYS["uuid"]})
    (name, p), = calls
    assert name == "request_keys" and p == {
        "requester": KEYS["requester"], "scope": "book", "book_uuid": BOOK, "deployment": DEP, "deliver": "K",
        "inventory_book_uuid": "inv", "inventory_channel": 3}
    result = {"request_keys": {"outcome": "delivered", "books": [{"book_uuid": BOOK, "outcome": "delivered"}]}}
    assert book.updates == [(KEYS["uuid"], "done", "the-wallet-signer", "2026-12-06", result)]
    assert out["status"] == "done" and book.list_requests(status="pending") == []


def test_a_whole_namespace_is_asked_for_by_its_path(tmp_path):
    r, calls, _ = desk(tmp_path, FOLDER)
    r.approve_request(CTX, {"uuid": FOLDER["uuid"]})
    assert calls[0][1]["scope"] == "namespace" and calls[0][1]["path"] == "/acme/lab" and "book_uuid" not in calls[0][1]


def test_a_key_already_on_file_only_files_the_status(tmp_path):
    r, _, book = desk(tmp_path, results=answer(outcome="already"))
    assert r.approve_request(CTX, {"uuid": KEYS["uuid"]})["status"] == "done" and book.updates[0][1] == "done"


@pytest.mark.parametrize("status", ["refused", "routed", "planned", None])
def test_what_the_tool_does_not_deliver_stays_open(tmp_path, status):
    r, _, book = desk(tmp_path, results=answer(status=status, outcome="refused", reason="holds no seat on this book now"))
    with pytest.raises(RuntimeError, match="not carried out: holds no seat"):
        r.approve_request(CTX, {"uuid": KEYS["uuid"]})
    assert book.updates == [] and book.list_requests(status="pending")
    r.reject_request(CTX, {"uuid": KEYS["uuid"], "response": "you hold no seat there"})       # and can be declined


def rows(**outcomes):
    return [{"book_uuid": b.replace("_", "-"), "outcome": o, **({"code": "no_seat", "reason": "holds no seat"}
                                                                if o == "refused" else {})} for b, o in outcomes.items()]


def test_a_part_delivery_is_on_the_request_and_a_key_that_went_is_never_said_refused_later(tmp_path):
    held = {"status": "routed", "reason": "bk-2: failed", "books": rows(bk_1="delivered", bk_2="failed")}
    r, _, book = desk(tmp_path, FOLDER, results={"request_keys": held})
    with pytest.raises(RuntimeError, match="PARTLY carried out: bk-2.*Delivered already: bk-1"):
        r.approve_request(CTX, {"uuid": FOLDER["uuid"]})
    assert book.updates[-1][1] == "in_progress" and book.updates[-1][4]["request_keys"]["books"] == held["books"]
    with pytest.raises(ValueError, match="close it with a note"):
        r.reject_request(CTX, {"uuid": FOLDER["uuid"], "response": "no"})
    held.update(status="delivered", books=rows(bk_1="refused", bk_2="delivered"))           # its seat on bk-1 went since
    assert r.approve_request(CTX, {"uuid": FOLDER["uuid"]})["status"] == "done"
    assert book.updates[-1][4]["request_keys"]["books"] == rows(bk_1="delivered", bk_2="delivered")


def test_a_key_held_from_before_is_no_part_delivery(tmp_path):
    held = {"status": "routed", "reason": "bk-2: failed", "books": rows(bk_1="already", bk_2="failed")}
    r, _, book = desk(tmp_path, FOLDER, results={"request_keys": held})
    with pytest.raises(RuntimeError, match="^not carried out: bk-2.*Held before: bk-1"):
        r.approve_request(CTX, {"uuid": FOLDER["uuid"]})
    assert book.updates == []
    r.reject_request(CTX, {"uuid": FOLDER["uuid"], "response": "no"})


@pytest.mark.parametrize("status, said", [("routed", "PARTLY.*could not be filed"), ("delivered", "keys were given, but")])
def test_keys_that_went_but_could_not_be_filed_are_said_and_never_rejected(tmp_path, status, said):
    r, _, book = desk(tmp_path, results=answer(status=status, reason="bk-2: failed"))

    def down(*_a, **_k):
        raise ConnectionError("rpc")
    book.update_request_status = down
    with pytest.raises(RuntimeError, match=said):
        r.approve_request(CTX, {"uuid": KEYS["uuid"]})
    with pytest.raises(ValueError, match="close it with a note"):
        r.reject_request(CTX, {"uuid": KEYS["uuid"], "response": "no"})
    r.reject_request(CTX, {"uuid": KEYS["uuid"], "response": "bk-1 went", "status": "closed"})


def test_a_run_that_broke_off_is_never_rejected_as_if_nothing_went(tmp_path):
    r, _, _ = desk(tmp_path, results={"request_keys": ConnectionError("gone")})
    with pytest.raises(ConnectionError):
        r.approve_request(CTX, {"uuid": KEYS["uuid"]})
    with pytest.raises(ValueError, match="may have"):
        r.reject_request(CTX, {"uuid": KEYS["uuid"], "response": "no"})


def test_the_status_is_filed_only_over_the_one_it_was_decided_from(tmp_path):
    r, _, book = desk(tmp_path)
    seen, real = [], book.update_request_status
    book.update_request_status = lambda *a, **k: seen.append(k["expect_status"]) or real(*a, **k)
    r.approve_request(CTX, {"uuid": KEYS["uuid"]})
    assert seen == ["pending"]


def test_a_refused_book_in_a_finished_answer_says_why(tmp_path):
    r, _, book = desk(tmp_path, FOLDER, results={"request_keys": {"status": "delivered", "books": rows(
        bk_1="refused", bk_2="delivered")}})
    r.approve_request(CTX, {"uuid": FOLDER["uuid"]})
    assert book.updates[-1][4]["request_keys"]["books"][0]["code"] == "no_seat"


def test_a_request_that_changed_since_the_custodian_looked_delivers_nothing(tmp_path):
    r, calls, _ = desk(tmp_path)
    with pytest.raises(ValueError, match="changed since you looked"):
        r.approve_request(CTX, {"uuid": KEYS["uuid"], "digest": "another"})
    assert calls == []


def test_a_request_somebody_else_wrote_in_their_name_delivers_nothing(tmp_path):
    r, calls, book = desk(tmp_path, bound=False)
    with pytest.raises(ValueError, match="cannot be shown"):
        r.approve_request(CTX, {"uuid": KEYS["uuid"]})
    assert calls == [] and book.updates == []


@pytest.mark.parametrize("dep, why", [({**DEP, "directory_databook": None}, "no people directory"), (None, "coordinates")])
def test_with_no_directory_nobody_can_be_shown_active_so_nothing_is_delivered(tmp_path, dep, why):
    r, calls, book = desk(tmp_path, dep=dep)
    with pytest.raises(ValueError, match=why):
        r.approve_request(CTX, {"uuid": KEYS["uuid"]})
    assert calls == [] and book.updates == []


def test_a_request_whose_target_and_params_disagree_delivers_nothing(tmp_path):
    r, calls, _ = desk(tmp_path, {**KEYS, "target": "another"})
    with pytest.raises(ValueError):
        r.approve_request(CTX, {"uuid": KEYS["uuid"]})
    assert calls == []


def test_an_ask_in_the_book_of_an_operator_whose_address_was_rotated_delivers_nothing(tmp_path):
    r, calls, _ = desk(tmp_path)
    r.rb, r._own = "ab12", {"state": "rotated", "operator_address": KEYS["requester"]}
    r._routed = lambda: {(r.rb, KEYS["uuid"]): "by hand"}
    with pytest.raises(ValueError, match="rotated"):
        r.approve_request(CTX, {"uuid": KEYS["uuid"]})
    assert calls == []


def test_only_a_request_the_processor_left_to_the_custodian_is_answered(tmp_path):
    r, calls, _ = desk(tmp_path, routed={})
    with pytest.raises(ValueError, match="has not routed"):
        r.approve_request(CTX, {"uuid": KEYS["uuid"]})
    assert calls == []


def test_no_standing_rule_approves_a_key_request():
    from physical.policy import is_non_delegable
    assert is_non_delegable(KEYS) and "request_keys" in tb.TOOL_KINDS and "request_keys" not in tb.EXECUTED_KINDS


# ---- an index page: shown to the custodian first ---------------------------------------------------------------------

def paged(tmp_path):
    held = {"status": "routed", "reason": f"{BOOK}: deferred (it once held an index page; a person decides)",
            "books": [{"book_uuid": BOOK, "outcome": "deferred", "code": "holds_index_page"}]}
    r, calls, book = desk(tmp_path, results={"request_keys": held})
    return r, calls, book, held


YES = {"uuid": KEYS["uuid"], "index_page_ok": [BOOK]}


def test_the_custodian_is_told_of_the_page_first_and_a_yes_that_names_it_gives_the_key(tmp_path):
    r, calls, book, held = paged(tmp_path)
    with pytest.raises(RuntimeError, match="index page.*approves again with index_page_ok="):
        r.approve_request(CTX, dict(YES))                        # said before it was shown: no yes to it
    assert "index_page_ok" not in calls[0][1] and book.updates == []
    held.update(status="delivered", books=[{"book_uuid": BOOK, "outcome": "delivered"}])
    assert r.approve_request(CTX, dict(YES))["status"] == "done"
    assert calls[1][1]["index_page_ok"] == [BOOK]


def test_the_same_approval_sent_twice_is_no_yes_to_the_page(tmp_path):
    r, calls, _, _ = paged(tmp_path)
    for _ in range(2):                                           # a double click, a retry
        with pytest.raises(RuntimeError):
            r.approve_request(CTX, {"uuid": KEYS["uuid"]})
    assert "index_page_ok" not in calls[1][1]


def test_the_yes_is_for_the_ask_and_the_books_the_custodian_was_shown(tmp_path):
    r, calls, book, held = paged(tmp_path)
    with pytest.raises(RuntimeError):
        r.approve_request(CTX, {"uuid": KEYS["uuid"]})
    book.reqs[0].update(target="bk-2", params={"scope": "book", "book_uuid": "bk-2"})      # filed again, for another book
    with pytest.raises(RuntimeError):
        r.approve_request(CTX, {"uuid": KEYS["uuid"], "index_page_ok": [BOOK, "bk-2"]})
    assert "index_page_ok" not in calls[1][1]


@pytest.mark.parametrize("ending", ["done", "rejected", "closed"])
def test_an_answered_ask_filed_again_is_shown_the_page_again(tmp_path, monkeypatch, ending):
    r, calls, book, held = paged(tmp_path)
    with pytest.raises(RuntimeError):
        r.approve_request(CTX, {"uuid": KEYS["uuid"]})
    if ending == "done":
        held.update(status="delivered", books=[{"book_uuid": BOOK, "outcome": "delivered"}])
        r.approve_request(CTX, dict(YES))
    else:
        r.reject_request(CTX, {"uuid": KEYS["uuid"], "response": "no", "status": ending})
    book.reqs[0]["status"] = "pending"
    try:
        r.approve_request(CTX, dict(YES))
    except RuntimeError:
        pass
    assert "index_page_ok" not in [c for c in calls if c[0] == "request_keys"][-1][1]


@pytest.mark.parametrize("outcome", ["failed", "deferred"])
def test_a_delivery_that_was_tried_and_not_confirmed_may_have_landed(tmp_path, outcome):
    r, _, _ = desk(tmp_path, results={"request_keys": {"status": "routed", "reason": "no word", "books": [
        {"book_uuid": BOOK, "outcome": outcome, "tried": True}]}})
    with pytest.raises(RuntimeError):
        r.approve_request(CTX, {"uuid": KEYS["uuid"]})
    with pytest.raises(ValueError, match="may have"):
        r.reject_request(CTX, {"uuid": KEYS["uuid"], "response": "no"})


def test_after_a_run_that_broke_off_a_key_found_there_counts_as_sent(tmp_path):
    held = {"request_keys": ConnectionError("gone")}
    r, _, book = desk(tmp_path, FOLDER, results=held)
    with pytest.raises(ConnectionError):
        r.approve_request(CTX, {"uuid": FOLDER["uuid"]})
    held["request_keys"] = {"status": "routed", "reason": "bk-2: failed", "books": rows(bk_1="already", bk_2="failed")}
    with pytest.raises(RuntimeError, match="PARTLY.*Delivered already: bk-1"):
        r.approve_request(CTX, {"uuid": FOLDER["uuid"]})
    assert book.updates[-1][1] == "in_progress"
    with pytest.raises(ValueError, match="close it with a note"):
        r.reject_request(CTX, {"uuid": FOLDER["uuid"], "response": "no"})


def test_a_run_that_broke_off_stays_unsure_until_an_answer_is_whole(tmp_path):
    held = {"request_keys": ConnectionError("gone")}
    r, _, _ = desk(tmp_path, results=held)
    with pytest.raises(ConnectionError):
        r.approve_request(CTX, {"uuid": KEYS["uuid"]})
    held["request_keys"] = {"status": "routed", "reason": "chain read failed", "books": rows(bk_1="failed")}
    with pytest.raises(RuntimeError):
        r.approve_request(CTX, {"uuid": KEYS["uuid"]})
    with pytest.raises(ValueError, match="may have"):
        r.reject_request(CTX, {"uuid": KEYS["uuid"], "response": "no"})


# ---- the name --------------------------------------------------------------------------------------------------------

NAMED = {"book_uuid": BOOK, "outcome": "delivered", "namespace": {"path": "/acme/vault/lab", "channel": 13}}


def test_the_requester_alone_is_told_where_the_namespace_is(tmp_path):
    sent = []
    r, _, book = desk(tmp_path, results={"request_keys": {"status": "delivered", "books": [dict(NAMED)]}},
                      response=lambda leaf: sent.append(leaf) or True)
    out = r.approve_request(CTX, {"uuid": KEYS["uuid"]})
    assert "namespace: /acme/vault/lab\nnamespace_channel: 13" in sent[0]["response"]
    assert sent[0]["requester"] == KEYS["requester"] and "untold" not in out
    assert "/acme/vault" not in str(book.updates) and book.updates[-1][1] == "done"      # others can read the request


def test_a_name_that_does_not_arrive_leaves_the_key_given_and_the_custodian_told(tmp_path):
    r, _, book = desk(tmp_path, results={"request_keys": {"status": "delivered", "books": [dict(NAMED)]}},
                      response=lambda leaf: False)
    out = r.approve_request(CTX, {"uuid": KEYS["uuid"]})
    assert out["status"] == "done" and out["untold"] and "/acme/vault" not in str(book.updates)


@pytest.mark.parametrize("status", ["refused", "routed"])
def test_an_answer_that_gives_no_key_sends_no_name(tmp_path, status):
    sent = []
    r, _, _ = desk(tmp_path, results=answer(status=status, outcome="refused", reason="no"),
                   response=lambda leaf: sent.append(leaf) or True)
    with pytest.raises(RuntimeError):
        r.approve_request(CTX, {"uuid": KEYS["uuid"]})
    assert sent == []


@pytest.mark.parametrize("state, passes", [("building", False), ("done", True)])
def test_a_part_built_designs_record_is_never_replaced_by_a_key_request_under_its_uuid(tmp_path, state, passes):
    r, calls, _ = desk(tmp_path)
    record = {"begun": "2026-12-23", "design": {"id": "d1", "state": state,
                                                 "steps": [{"id": "@request:claim", "state": "done"}]}}
    r._save(KEYS["uuid"], record)
    if passes:
        assert r.approve_request(CTX, {"uuid": KEYS["uuid"]})["status"] == "done"
    else:
        with pytest.raises(ValueError, match="design"):
            r.approve_request(CTX, {"uuid": KEYS["uuid"]})
        assert calls == []
    assert r._state(KEYS["uuid"]) == record                   # beside it, never in its place


def test_a_part_delivery_under_the_uuid_of_a_design_that_never_started_can_be_closed(tmp_path):
    held = {"status": "routed", "reason": "bk-2: failed", "books": rows(bk_1="delivered", bk_2="failed")}
    r, _, book = desk(tmp_path, FOLDER, results={"request_keys": held})
    r._save(FOLDER["uuid"], {"begun": "2026-12-23", "design": {"id": "d1", "state": "stopped",
                                                                "steps": [{"id": "@request:claim", "state": "failed"}]}})
    with pytest.raises(RuntimeError, match="PARTLY carried out"):
        r.approve_request(CTX, {"uuid": FOLDER["uuid"]})
    assert book.updates[-1][1] == "in_progress"
    with pytest.raises(ValueError, match="close it with a note"):           # keys went out, so it is never called refused
        r.reject_request(CTX, {"uuid": FOLDER["uuid"], "response": "no"})
    out = r.reject_request(CTX, {"uuid": FOLDER["uuid"], "status": "closed", "response": "bk-1 only"})
    assert out["status"] == "closed" and "design" not in r._state(FOLDER["uuid"])
    book.reqs[0]["status"] = "pending"                                      # filed again: its keys still went out
    with pytest.raises(ValueError, match="close it with a note"):
        r.reject_request(CTX, {"uuid": FOLDER["uuid"], "response": "no"})


@pytest.mark.parametrize("record, holder, passes", [
    ({"steps": [{"id": "@request:claim", "state": "needs_look"}]}, "d1", False),       # its claim landed after all
    ({"steps": [{"id": "@request:claim", "state": "needs_look"}]}, None, True),        # nobody of ours holds it
    ({"steps": [{"id": "@request:claim", "state": "needs_look"}],
      "undo": [{"id": "undo:@request:undo_begin", "state": "done"}, {"id": "undo:op-1:unseat", "state": "failed"}]}, None, False)])
def test_a_design_in_progress_is_closed_by_hand_only_when_no_job_of_ours_holds_it(record, holder, passes):
    req = {"kind": "design_namespaces", "status": "in_progress", "result": {"design_job": {"id": holder}} if holder else None}
    job = {"id": "d1", "state": "stopped", **record}
    if passes:
        return tb.Requests._design_may_be_answered(job, req, "closed")
    with pytest.raises(ValueError, match="part built"):
        tb.Requests._design_may_be_answered(job, req, "closed")
