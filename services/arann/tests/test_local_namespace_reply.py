"""The reply a by-hand approval sends (create_namespace, and a create_book in a namespace). The requester's Reading Room
learns of a namespace ONLY from a reply naming `namespace:` with `namespace_channel:`; without it their new folder never
appears. Sent before the request is closed (a closed request leaves the inbox, so a reply lost after that could never be
sent), sent once, and never lost silently: the custodian is told, and "Approve again" sends the reply alone."""
import json
import os
import re
import sys

import pytest

from test_local_namespace_requests import (BOOK_DELIVERED, BOOK_REQ, CTX, CUSTODIAN, NS_DONE, NS_REQ, MovingBook,
                                           NeverExecutor, ProcessDied, inbox)
from test_local_own_request_books import OWN

NS_LINES = "namespace: /entities\nnamespace_channel: 21\nnamespace_book_uuid: bk-ns"
BOOK_LINES = "namespace: /team\nnamespace_channel: 7\nbook_uuid: bk-41\nbook_channel: 41"
BOTH = [(NS_REQ, {"create_namespace": NS_DONE}, NS_LINES), (BOOK_REQ, {"create_book": BOOK_DELIVERED}, BOOK_LINES)]


class Mailbox:
    """The requester's own book, one leaf per request: `answers` is what each attempt does (True, False or a raise)."""

    def __init__(self, *answers):
        self.answers, self.tries, self.leaves = list(answers), 0, {}

    def __call__(self, answered):
        self.tries += 1
        a = self.answers.pop(0) if self.answers else True
        if isinstance(a, BaseException):
            raise a
        if a:
            self.leaves[answered["uuid"]] = answered
        return a


def leaf(book, req):
    return next(r for r in book.reqs if r["uuid"] == req["uuid"])


@pytest.mark.parametrize("req, results, lines", BOTH)
def test_the_requester_is_sent_where_it_is_before_the_request_is_closed(tmp_path, req, results, lines):
    seen, box = [], Mailbox()
    r, calls, book = inbox(tmp_path, [req], results=results,
                           response=lambda a: (seen.append(leaf(book, req)["status"]), box(a))[1])
    out = r.approve_request(CTX, {"uuid": req["uuid"]})
    sent = box.leaves[req["uuid"]]
    assert sent["response"].endswith("\n\n" + lines) and seen == ["pending"]
    assert (sent["status"], sent["requester"], sent["created_at"]) == ("closed", "5Member", req["created_at"])
    assert out["status"] == "done" and out["delivered"] is True and out["note"] is None
    assert leaf(book, req)["status"] == "done" and box.tries == 1 and len(calls) == 1


def test_the_reply_is_worded_as_mnem_com_words_it(tmp_path):
    box = Mailbox()
    r, _, _ = inbox(tmp_path, [NS_REQ], results={"create_namespace": NS_DONE}, response=box)
    r.approve_request(CTX, {"uuid": NS_REQ["uuid"]})
    assert box.leaves[NS_REQ["uuid"]]["response"] == f"your create_namespace request was fulfilled\n\n{NS_LINES}"
    r, _, _ = inbox(tmp_path, [BOOK_REQ], response=box,
                    results={"create_book": {**BOOK_DELIVERED, "reason": "created book bk-41; key auto-delivered"}})
    r.approve_request(CTX, {"uuid": BOOK_REQ["uuid"]})
    assert box.leaves[BOOK_REQ["uuid"]]["response"] == f"created book bk-41; key auto-delivered\n\n{BOOK_LINES}"


def test_only_coordinates_are_taken_from_the_tool_never_a_key(tmp_path):
    box, secret = Mailbox(), "ab" * 32
    r, _, _ = inbox(tmp_path, [NS_REQ, BOOK_REQ], response=box, results={
        "create_namespace": {**NS_DONE, "key": secret, "content_key": secret, "audit": [{"key": secret}]},
        "create_book": {**BOOK_DELIVERED, "key": secret, "seal": {"key": secret},
                        "book": {**BOOK_DELIVERED["book"], "key": secret}}})
    for req in (NS_REQ, BOOK_REQ):
        r.approve_request(CTX, {"uuid": req["uuid"]})
        assert secret not in json.dumps(box.leaves[req["uuid"]]) and secret not in json.dumps(r._state(req["uuid"]))


def test_the_custodians_own_act_has_nobody_to_tell(tmp_path):
    """The setup files its namespaces as the custodian's own requests, and reads `done` back from them."""
    mine, box = {**NS_REQ, "requester": CUSTODIAN}, Mailbox()
    r, _, book = inbox(tmp_path, [mine], results={"create_namespace": NS_DONE}, response=box)
    out = r.approve_request(CTX, {"uuid": mine["uuid"]})
    assert box.tries == 0 and "delivered" not in out and out["note"] is None
    assert r.namespace_request(CTX, {"request_uuid": mine["uuid"]})["status"] == "done"


# ---- a reply that does not arrive ------------------------------------------------------------------------------

@pytest.mark.parametrize("req, results, lines", BOTH)
@pytest.mark.parametrize("failure", [False, RuntimeError("the chain did not answer")])
def test_a_failed_reply_is_said_and_approve_again_sends_only_the_reply(tmp_path, req, results, lines, failure):
    box = Mailbox(failure, failure)
    r, calls, book = inbox(tmp_path, [req], results=results, response=box)
    out = r.approve_request(CTX, {"uuid": req["uuid"]})
    assert out["status"] == "in_progress" and out["delivered"] is False
    assert "did NOT reach 5Member" in out["note"] and "approve again" in out["note"]
    assert ("the chain did not answer" in out["note"]) is isinstance(failure, Exception)
    assert leaf(book, req)["status"] == "in_progress" and leaf(book, req)["result"]        # what was made is recorded
    assert r.requests(None, {})["requests"][0]["approval"] == "executed"                    # and it still waits here
    r.approve_request(CTX, {"uuid": req["uuid"]})                       # fails again: nothing more is written
    assert len(book.updates) == 1
    out = r.approve_request(CTX, {"uuid": req["uuid"]})
    assert out["status"] == "done" and out["delivered"] is True and leaf(book, req)["status"] == "done"
    assert box.leaves[req["uuid"]]["response"].endswith(lines) and len(calls) == 1          # the tool ran once


def test_an_archive_that_cannot_deliver_says_so(tmp_path):
    r, _, book = inbox(tmp_path, [NS_REQ], results={"create_namespace": NS_DONE}, response=None)
    out = r.approve_request(CTX, {"uuid": NS_REQ["uuid"]})
    assert out["delivered"] is False and "nothing here can deliver" in out["note"]
    assert leaf(book, NS_REQ)["status"] == "in_progress"


def test_a_closing_note_still_says_where_what_was_made_is(tmp_path):
    """The note takes the reply's place in their book (one leaf per request), so it must not lose the namespace."""
    r, _, _ = inbox(tmp_path, [NS_REQ], results={"create_namespace": NS_DONE}, response=Mailbox(False))
    r.approve_request(CTX, {"uuid": NS_REQ["uuid"]})
    out = r.reject_request(CTX, {"uuid": NS_REQ["uuid"], "response": "it is ready", "status": "closed"})
    assert out["response"] == f"it is ready\n\n{NS_LINES}"


def test_declining_a_request_nothing_was_made_for_names_no_namespace(tmp_path):
    r, _, _ = inbox(tmp_path, [NS_REQ])
    assert r.reject_request(CTX, {"uuid": NS_REQ["uuid"], "response": "no"})["response"] == "no"


# ---- a crash at each point -------------------------------------------------------------------------------------

@pytest.mark.parametrize("req, results, lines", BOTH)
def test_a_crash_before_the_reply_loses_nothing(tmp_path, req, results, lines):
    box = Mailbox(ProcessDied())
    r, calls, book = inbox(tmp_path, [req], results=results, response=box)
    with pytest.raises(ProcessDied):
        r.approve_request(CTX, {"uuid": req["uuid"]})
    assert leaf(book, req)["status"] == "pending" and box.leaves == {}
    assert r.approve_request(CTX, {"uuid": req["uuid"]})["delivered"] is True
    assert len(calls) == 1 and box.leaves[req["uuid"]]["response"].endswith(lines)


def test_a_crash_inside_the_tool_is_adopted_by_approve_again_and_then_told(tmp_path):
    r, _, _ = inbox(tmp_path, [NS_REQ], results={"create_namespace": ProcessDied()})
    with pytest.raises(ProcessDied):
        r.approve_request(CTX, {"uuid": NS_REQ["uuid"]})
    box = Mailbox()
    r, calls, _ = inbox(tmp_path, [NS_REQ], results={"create_namespace": NS_DONE}, response=box)
    with pytest.raises(ValueError, match="approve again"):
        r.approve_request(CTX, {"uuid": NS_REQ["uuid"]})
    assert box.tries == 0
    r.approve_request(CTX, {"uuid": NS_REQ["uuid"], "again": True})
    assert calls[0][1]["request_uuid"] == NS_REQ["uuid"] and box.tries == 1        # the key the tool adopts by


def test_a_crash_after_the_reply_does_not_send_it_twice(tmp_path):
    class DiesOnce(MovingBook):
        dead = True

        def update_request_status(self, *a, **k):
            if self.dead:
                self.dead = False
                raise ProcessDied()
            return super().update_request_status(*a, **k)
    box = Mailbox()
    r, calls, _ = inbox(tmp_path, [NS_REQ], results={"create_namespace": NS_DONE}, response=box)
    book = DiesOnce([dict(NS_REQ)])
    r._build = lambda ctx: (book, NeverExecutor())
    with pytest.raises(ProcessDied):
        r.approve_request(CTX, {"uuid": NS_REQ["uuid"]})
    out = r.approve_request(CTX, {"uuid": NS_REQ["uuid"]})
    assert out["status"] == "done" and out["delivered"] is True and box.tries == 1 and len(calls) == 1


def test_an_approval_carried_out_by_an_older_toolbox_is_still_told(tmp_path):
    """Its record has no reply text: the reply is made from the coordinates it kept."""
    box = Mailbox()
    r, calls, _ = inbox(tmp_path, [NS_REQ], response=box)
    r._save(NS_REQ["uuid"], {"begun": "t", "executed": {"status": "done", "result": {
        "path": "/entities", "channel_id": 21, "book_uuid": "bk-ns", "admin_seated": True}}})
    r.approve_request(CTX, {"uuid": NS_REQ["uuid"]})
    assert calls == [] and box.leaves[NS_REQ["uuid"]]["response"].endswith(NS_LINES)


# ---- a book whose key is still to come, and a rotated address ----------------------------------------------------

def test_a_book_whose_key_is_still_to_come_is_told_without_closing_the_exchange(tmp_path):
    box = Mailbox()
    r, _, book = inbox(tmp_path, [BOOK_REQ], response=box,
                       results={"create_book": {**BOOK_DELIVERED, "status": "in_progress"}})
    out = r.approve_request(CTX, {"uuid": BOOK_REQ["uuid"]})
    assert (out["status"], out["delivered"]) == ("in_progress", True) and "give them access" in out["note"]
    assert "did NOT reach" not in out["note"] and box.leaves[BOOK_REQ["uuid"]]["status"] == "answered"
    r.approve_request(CTX, {"uuid": BOOK_REQ["uuid"]})
    assert box.tries == 1
    out = r.reject_request(CTX, {"uuid": BOOK_REQ["uuid"], "response": "you have access now", "status": "closed"})
    assert out["response"] == f"you have access now\n\n{BOOK_LINES}"


def test_nothing_is_sent_to_an_address_that_was_rotated(tmp_path):
    box = Mailbox()
    r, _, book = inbox(tmp_path, [NS_REQ], response=box, routed={(OWN, NS_REQ["uuid"]): "by hand"})
    own = r._at({"uuid": OWN, "channel": 40, "operator_address": "5Member", "state": "rotated",
                 "build": lambda _ctx: (book, None)})
    own._save(NS_REQ["uuid"], {"begun": "t", "executed": {"status": "done", "result": {"path": "/entities", "channel_id": 21}}})
    # closing it with a note adds nothing to the note either
    assert own._reject(CTX, {"uuid": NS_REQ["uuid"], "response": "ask again", "status": "closed"})["response"] == "ask again"
    out = own._approve(CTX, {"uuid": NS_REQ["uuid"]})
    assert out["status"] == "done" and "address was rotated" in out["note"]
    assert box.tries == 0 and leaf(book, NS_REQ)["status"] == "done"


# ---- a uuid used again -------------------------------------------------------------------------------------------

ELSEWHERE = {**NS_REQ, "target": "/elsewhere"}
REFUSED = {"tool": "create_namespace", "status": "routed", "reason": "this request was already used for something else"}


@pytest.mark.parametrize("again", [{**ELSEWHERE, "requester": "5Mallory"}, ELSEWHERE, NS_REQ])
@pytest.mark.parametrize("told", [{}, {"told": "t"}])
def test_a_finished_uuid_filed_again_is_never_answered_with_what_the_first_one_made(tmp_path, again, told):
    """The filer picks the uuid and it is no secret: the first ask's namespace is not this one's to be told."""
    box = Mailbox()
    r, calls, book = inbox(tmp_path, [again], results={"create_namespace": REFUSED}, response=box)
    r._save(NS_REQ["uuid"], {"executed": {"status": "done", "result": {"path": "/entities", "channel_id": 21}},
                             "recorded": "t", **told})
    assert r.reject_request(CTX, {"uuid": again["uuid"], "response": "no"})["response"] == "no"
    with pytest.raises(RuntimeError, match="already used"):          # the tool ran, and its own check decided
        r.approve_request(CTX, {"uuid": again["uuid"]})
    assert len(calls) == 1 and box.tries == 0 and book.updates == []


@pytest.mark.parametrize("change", [{"requester": "5Mallory"}, {"target": "/elsewhere"}, {"params": {"admin": False}},
                                    {"created_at": "2026-12-04T00:00:00Z"}])
def test_an_approval_not_yet_recorded_is_not_finished_for_another_ask(tmp_path, change):
    box = Mailbox(ProcessDied())
    r, _, _ = inbox(tmp_path, [NS_REQ], results={"create_namespace": NS_DONE}, response=box)
    with pytest.raises(ProcessDied):
        r.approve_request(CTX, {"uuid": NS_REQ["uuid"]})
    r, calls, _ = inbox(tmp_path, [{**NS_REQ, **change}], results={"create_namespace": REFUSED}, response=box)
    with pytest.raises(RuntimeError, match="already used"):
        r.approve_request(CTX, {"uuid": NS_REQ["uuid"]})
    assert len(calls) == 1 and box.leaves == {}


def test_another_asks_refusal_leaves_the_first_asks_record_and_its_row_says_nothing_was_done(tmp_path):
    r, _, _ = inbox(tmp_path, [ELSEWHERE], results={"create_namespace": REFUSED})
    first = {"begun": "t", "ask": r._ask(NS_REQ), "executed": {"status": "done", "result": {"path": "/entities"}}}
    r._save(NS_REQ["uuid"], first)
    assert r.requests(None, {})["requests"][0]["approval"] is None
    with pytest.raises(RuntimeError, match="already used"):
        r.approve_request(CTX, {"uuid": NS_REQ["uuid"]})
    assert r._state(NS_REQ["uuid"]) == first                         # so the first can still only be finished
    r, _, _ = inbox(tmp_path, [NS_REQ])
    with pytest.raises(ValueError, match="finish it"):
        r.reject_request(CTX, {"uuid": NS_REQ["uuid"], "response": "no"})


def test_an_older_record_of_a_finished_ask_is_not_told_to_one_filed_as_in_progress(tmp_path):
    box, mallory = Mailbox(), {**NS_REQ, "requester": "5Mallory", "status": "in_progress"}
    r, calls, _ = inbox(tmp_path, [mallory], results={"create_namespace": REFUSED}, response=box)
    r._save(NS_REQ["uuid"], {"executed": {"status": "done", "result": {"path": "/entities", "channel_id": 21}}, "recorded": "t"})
    ask = {"uuid": NS_REQ["uuid"], "response": "bye", "status": "closed"}
    assert r.reject_request(CTX, ask)["response"] == "bye"
    with pytest.raises(RuntimeError, match="already used"):
        r.approve_request(CTX, {"uuid": NS_REQ["uuid"]})
    assert len(calls) == 1 and box.tries == 0


def test_a_book_the_executor_made_is_not_told_to_a_by_hand_ask_under_its_uuid(tmp_path):
    box, mallory = Mailbox(), {**BOOK_REQ, "requester": "5Mallory", "status": "in_progress"}
    r, calls, _ = inbox(tmp_path, [mallory], results={"create_book": {**REFUSED, "tool": "create_book"}}, response=box)
    r._save(BOOK_REQ["uuid"], {"executed": {"status": "in_progress", "result": {"book_uuid": "bk-victim", "channel_id": 30}},
                               "recorded": "t"})
    with pytest.raises(RuntimeError, match="already used"):
        r.approve_request(CTX, {"uuid": BOOK_REQ["uuid"]})
    assert len(calls) == 1 and box.tries == 0


def test_the_same_ask_filed_again_after_it_was_made_is_not_declined_over_its_reply(tmp_path):
    r, _, book = inbox(tmp_path, [NS_REQ], results={"create_namespace": NS_DONE})
    r.approve_request(CTX, {"uuid": NS_REQ["uuid"]})
    leaf(book, NS_REQ)["status"] = "pending"
    with pytest.raises(ValueError, match="carried out already"):
        r.reject_request(CTX, {"uuid": NS_REQ["uuid"], "response": "no"})
    out = r.reject_request(CTX, {"uuid": NS_REQ["uuid"], "response": "it is there", "status": "closed"})
    assert out["response"].endswith(NS_LINES)


def test_another_ask_under_an_unfinished_uuid_is_not_carried_out_for_a_rotated_address(tmp_path):
    r, calls, book = inbox(tmp_path, [BOOK_REQ], results={"create_book": BOOK_DELIVERED},
                           routed={(OWN, BOOK_REQ["uuid"]): "by hand"})
    own = r._at({"uuid": OWN, "channel": 40, "operator_address": "5Member", "state": "rotated",
                 "build": lambda _ctx: (book, None)})
    own._save(BOOK_REQ["uuid"], {"begun": "t", "ask": own._ask({**BOOK_REQ, "target": "first"}),
                                 "executed": {"status": "done", "result": {}}})
    with pytest.raises(ValueError, match="rotated"):
        own._approve(CTX, {"uuid": BOOK_REQ["uuid"]})
    assert calls == [] and book.updates == []


def test_a_note_on_another_kind_is_left_as_written(tmp_path):
    join = {**NS_REQ, "kind": "join_project", "status": "in_progress"}
    r, _, _ = inbox(tmp_path, [join])
    r._save(join["uuid"], {"executed": {"result": {"namespace": "/x", "book_uuid": "b"}}, "recorded": "t"})
    assert r.reject_request(CTX, {"uuid": join["uuid"], "response": "bye", "status": "closed"})["response"] == "bye"


def test_a_resend_says_what_the_first_try_would_have_and_survives_a_crash_after_it(tmp_path):
    class DiesSecond(MovingBook):
        def update_request_status(self, *a, **k):
            if len(self.updates) == 1 and not getattr(self, "died", False):
                self.died = True
                raise ProcessDied()
            return super().update_request_status(*a, **k)
    box = Mailbox(False)
    r, calls, _ = inbox(tmp_path, [BOOK_REQ], response=box,
                        results={"create_book": {**BOOK_DELIVERED, "reason": "created book bk-41"}})
    book = DiesSecond([dict(BOOK_REQ)])
    r._build = lambda ctx: (book, NeverExecutor())
    r.approve_request(CTX, {"uuid": BOOK_REQ["uuid"]})
    with pytest.raises(ProcessDied):
        r.approve_request(CTX, {"uuid": BOOK_REQ["uuid"]})
    assert box.leaves[BOOK_REQ["uuid"]]["response"] == f"created book bk-41\n\n{BOOK_LINES}"
    closed = r.reject_request(CTX, {"uuid": BOOK_REQ["uuid"], "response": "ready", "status": "closed"})
    assert closed["response"].endswith(BOOK_LINES)                 # still closable: it was recorded before
    assert r.approve_request(CTX, {"uuid": BOOK_REQ["uuid"]})["status"] == "done"
    assert box.tries == 2 and len(calls) == 1


# ---- the Reading Room reads it -----------------------------------------------------------------------------------

def room_facts(text):
    """A copy of the Reading Room's reader (readingroom/mailbox.py, `MailboxService._summary`): the namespace a reply names."""
    facts = dict(re.findall(r"^([a-z_]+):\s*(\S.*?)\s*$", text, flags=re.M))
    ns, ch = facts.get("namespace"), facts.get("namespace_channel")
    if not (isinstance(ns, str) and ns.startswith("/")):
        return None
    return {"path": ns, "channel": int(ch) if isinstance(ch, str) and re.fullmatch(r"[1-9][0-9]*", ch) else None,
            "book_uuid": facts.get("namespace_book_uuid")}


def opened(tmp_path, req, results):
    """What the requester opens: the reply sealed to their key as the live deliverer seals it, unsealed with it."""
    from content.correspondence import deliver_response, open_response_leaf
    from content.keywrap import generate_recipient_keypair
    priv, pub = generate_recipient_keypair()
    principal = {"ytype": "/ytypes/principal/", "principal_id": "p", "enc_key": pub.hex(),
                 "proof": [{"signed_by": "5Member", "signature": "sig"}]}
    leaves = []

    def response(a):
        leaves.append(deliver_response(a["uuid"], a["response"], a["responded_at"], a["status"], principal, a["requester"],
                                       verify=lambda who, _m, sig: (who, sig) == ("5Member", "sig")))
        return True
    r, _, _ = inbox(tmp_path, [req], results=results, response=response)
    assert r.approve_request(CTX, {"uuid": req["uuid"]})["delivered"] is True
    assert "/entities" not in json.dumps(leaves) and "/team" not in json.dumps(leaves)     # sealed to them alone
    return open_response_leaf(leaves[0], priv)


@pytest.mark.parametrize("req, results, want", [
    (NS_REQ, {"create_namespace": NS_DONE}, {"path": "/entities", "channel": 21, "book_uuid": "bk-ns"}),
    (BOOK_REQ, {"create_book": BOOK_DELIVERED}, {"path": "/team", "channel": 7, "book_uuid": None})])
def test_the_reading_room_reads_the_namespace_out_of_the_reply(tmp_path, req, results, want):
    payload = opened(tmp_path, req, results)
    assert payload["status"] == "closed" and room_facts(payload["response"]) == want
    room = os.environ.get("MNEM_READING_ROOM_ROOT")          # and the room's own code, when a checkout is named
    if room:
        sys.path.insert(0, room)
        from readingroom.mailbox import MailboxService
        s = MailboxService._summary({"lane": "correspondence", "kind": "response", "payload": payload, "meta": {},
                                      "uuid": req["uuid"], "path": "/correspondence/x.yobj", "kuri": "blake3://" + "0" * 64})
        assert s["namespace"] == want and s["status"] == "closed"
