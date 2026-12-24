"""L5 (docs/local-custodian-plan.md): the request inbox. Open requests in the custodian's request book; approving
one the processor carries out runs the processor's own Executor and records the status signed by the custodian
(the wallet, or `arann sign`); declining or closing files an answer the requester reads."""
from types import SimpleNamespace

import pytest

from arann import toolbox as tb

REQ = {"uuid": "aaaa1111-2222-4333-8444-555566667777", "kind": "grant_read", "requester": "5Member",
       "target": "book-x", "created_at": "2026-12-03T00:00:00Z", "status": "pending", "params": {"book": "x"}}


class Book:
    book_uuid = "req-book"

    def __init__(self, reqs):
        self.reqs, self.updates = list(reqs), []

    def list_requests(self, status=None):
        return [r for r in self.reqs if status is None or r.get("status") == status]

    def update_request_status(self, uuid, status, *, created_at, signer, committed_at, result=None, expect_status=None):
        self.updates.append((uuid, status, signer, committed_at, result))


class Executor:
    def __init__(self, status, reason=""):
        self.status, self.reason, self.ran = status, reason, []

    def execute(self, req, *, at):
        self.ran.append((req["uuid"], at))
        return SimpleNamespace(status=SimpleNamespace(value=self.status), reason=self.reason, result={"book": "x"})


STATE = {}


def requests(book, executor, routed=None, state_dir=None):
    return tb.Requests(request_book="req-book", request_channel=4, custodian="5C", inventory_book="inv",
                       inventory_channel=3, keyring_path="", state_dir=state_dir or STATE["dir"],
                       now=lambda: "2026-12-03T05:00:00Z", build=lambda ctx: (book, executor),
                       routed=(lambda: routed) if routed is not None else (lambda: {r["uuid"]: "no policy" for r in book.reqs}))


@pytest.fixture(autouse=True)
def _state(tmp_path):
    STATE["dir"] = str(tmp_path / "toolbox")


def test_the_inbox_lists_open_requests_and_says_which_can_be_approved_here():
    other = {**REQ, "uuid": "b" * 8 + "-2222-4333-8444-555566667777", "kind": "deploy_service"}
    done = {**REQ, "uuid": "c" * 8 + "-2222-4333-8444-555566667777", "status": "done"}
    rows = requests(Book([REQ, other, done]), None).requests(None, {})["requests"]
    assert [(r["kind"], r["approvable"], r["waits_for_you"]) for r in rows] == [("grant_read", True, True),
                                                                                ("deploy_service", False, True)]
    assert rows[0]["digest"] == tb.ask_digest(REQ)


def test_approving_runs_the_processors_fulfilment_and_records_it_signed_by_the_custodian():
    book, ex = Book([REQ]), Executor("delivered")
    ctx = SimpleNamespace(signer="the-wallet-signer")
    out = requests(book, ex).approve_request(ctx, {"uuid": REQ["uuid"]})
    assert ex.ran == [(REQ["uuid"], "2026-12-03")]
    assert book.updates == [(REQ["uuid"], "done", "the-wallet-signer", "2026-12-03", {"book": "x"})]
    assert out["status"] == "done"


@pytest.mark.parametrize("st", ["route", "failed"])
def test_a_request_the_processor_cannot_carry_out_stays_open(st):
    book, ex = Book([REQ]), Executor(st, reason="the requester could not be bound to the filing")
    with pytest.raises(RuntimeError, match="could not be bound"):
        requests(book, ex).approve_request(SimpleNamespace(signer="w"), {"uuid": REQ["uuid"]})
    assert book.updates == []


def test_a_kind_the_processor_does_not_carry_out_is_not_approved_here():
    book = Book([{**REQ, "kind": "deploy_service"}])
    with pytest.raises(ValueError, match="not built yet"):
        requests(book, Executor("done")).approve_request(SimpleNamespace(signer="w"), {"uuid": REQ["uuid"]})


def test_a_decline_needs_words_the_requester_will_read():
    r = requests(Book([REQ]), None)
    with pytest.raises(ValueError, match="says why"):
        r.reject_request(None, {"uuid": REQ["uuid"], "response": " "})
    assert r.reject_request(None, {"uuid": REQ["uuid"], "response": "not this book", "status": "closed"})["status"] == "closed"


# ---- review fixes ----------------------------------------------------------------------------------------

FUNDS = {**REQ, "uuid": "dddd1111-2222-4333-8444-555566667777", "kind": "grant_balance", "amount": 5 * 10**12,
         "params": {}}


class FailingBook(Book):
    def __init__(self, reqs, fail_times=1):
        super().__init__(reqs)
        self.fail_times = fail_times

    def update_request_status(self, *a, **k):
        if self.fail_times:
            self.fail_times -= 1
            raise RuntimeError("not signed: refused in the wallet")
        return super().update_request_status(*a, **k)


def test_a_transfer_whose_status_failed_to_record_is_recorded_not_sent_again():
    book, ex = FailingBook([FUNDS]), Executor("done")
    r = requests(book, ex)
    with pytest.raises(RuntimeError, match="refused in the wallet"):
        r.approve_request(SimpleNamespace(signer="w"), {"uuid": FUNDS["uuid"]})
    assert r.requests(None, {})["requests"][0]["approval"] == "executed"
    r.approve_request(SimpleNamespace(signer="w"), {"uuid": FUNDS["uuid"]})
    assert len(ex.ran) == 1 and book.updates[0][1] == "done"       # one transfer; its status recorded


def test_an_approval_that_never_reported_back_is_not_repeated_blindly():
    class Dies(Executor):
        def execute(self, req, *, at):
            self.ran.append(req["uuid"])
            raise KeyboardInterrupt                                   # the process died mid-transfer
    book, ex = Book([FUNDS]), Dies("done")
    r = requests(book, ex)
    with pytest.raises(KeyboardInterrupt):
        r.approve_request(SimpleNamespace(signer="w"), {"uuid": FUNDS["uuid"]})
    with pytest.raises(ValueError, match="may have been carried out"):
        r.approve_request(SimpleNamespace(signer="w"), {"uuid": FUNDS["uuid"]})
    r2 = requests(book, Executor("done"))
    r2.approve_request(SimpleNamespace(signer="w"), {"uuid": FUNDS["uuid"], "again": True})   # the person checked


def test_an_ask_routed_in_an_operators_own_book_is_not_answered_here():
    from arann.toolbox import routed_reasons
    assert routed_reasons([{"uuid": "a", "route_reason": "own", "request_book": "OWN"},
                           {"uuid": "b", "route_reason": "shared"}, {"route_reason": "no uuid"}, "junk"]) == {
                               ("OWN", "a"): "own", "b": "shared"}
    assert routed_reasons([{"uuid": "a", "route_reason": "shared"},
                           {"uuid": "a", "route_reason": "own", "request_book": "OWN"}]) == {"a": "shared", ("OWN", "a"): "own"}


def test_only_a_request_the_processor_routed_is_answered_here():
    book = Book([FUNDS])
    r = requests(book, Executor("done"), routed={})
    assert r.requests(None, {})["requests"][0]["waits_for_you"] is False
    with pytest.raises(ValueError, match="has not routed"):
        r.approve_request(SimpleNamespace(signer="w"), {"uuid": FUNDS["uuid"]})


def test_a_request_that_changed_since_the_custodian_looked_is_refused():
    book = Book([FUNDS])
    r = requests(book, Executor("done"))
    seen = r.requests(None, {})["requests"][0]["digest"]
    book.reqs[0] = {**FUNDS, "amount": 10**18}                         # re-filed with another amount
    with pytest.raises(ValueError, match="changed since you looked"):
        r.approve_request(SimpleNamespace(signer="w"), {"uuid": FUNDS["uuid"], "digest": seen})


def test_an_in_progress_grant_is_closed_with_a_note_not_declined():
    book = Book([{**REQ, "status": "in_progress"}])
    r = requests(book, None)
    with pytest.raises(ValueError, match="close it with a note"):
        r.reject_request(None, {"uuid": REQ["uuid"], "response": "no"})
    assert r.reject_request(None, {"uuid": REQ["uuid"], "response": "done by hand", "status": "closed"})["status"] == "closed"


def test_stream_capability_is_left_to_the_processor():
    assert "stream_capability" not in tb.EXECUTED_KINDS


def test_a_routed_top_up_is_approved_by_hand():
    """The automated top-up lane routes an ask over a limit (or an agent's) to the custodian; approving it here runs the
    processor's Executor with `by_hand` and the level the custodian's sheet states (`fund_to`); a figure that is not a
    positive whole number reaches the Executor as None, which refuses it."""
    ask = {**REQ, "uuid": "eeee1111-2222-4333-8444-555566667777", "kind": "top_up", "target": "5Member",
           "amount": 5 * 10**12, "params": {"balance_seen": 10**12}}
    seen = []

    class TopUpExecutor(Executor):
        def execute(self, req, *, at, top_up=None):
            seen.append(top_up)
            return super().execute(req, at=at)

    book, ex = Book([ask]), TopUpExecutor("done")
    rows = requests(book, ex).requests(None, {})["requests"]
    assert rows[0]["approvable"] is True
    out = requests(book, ex).approve_request(SimpleNamespace(signer="w"), {"uuid": ask["uuid"], "fund_to": "5000000000000"})
    assert seen == [{"by_hand": True, "fund_to": 5 * 10**12}] and out["status"] == "done"
    from arann.toolbox import _fund_to
    assert [_fund_to({"fund_to": v}) for v in (None, "", "0", "-1", True, "1.5", 7)] == [None] * 6 + [7]


def test_a_stuck_top_up_payment_is_listed_and_cleared_with_a_note(tmp_path, monkeypatch):
    from datetime import datetime, timezone

    from autoapprover.top_up_ledger import open_ledger
    from physical.top_up import TopUpPlan
    path = str(tmp_path / "ledger.sqlite")
    monkeypatch.setenv("TOP_UP_LEDGER_PATH", path)
    open_ledger(path).reserve("/requests/2026-12/07/u.yobj", uuid="u", requester="5M", rule="r",
                              now=datetime(2026, 1, 7, tzinfo=timezone.utc),
                              plan=lambda counted: TopUpPlan(send=5, level=5))
    tools = requests(Book([]), Executor("done")).tools()
    rows = tools["top_up_unsettled"](None, {})["unsettled"]
    assert [r["key"] for r in rows] == ["/requests/2026-12/07/u.yobj"]
    token = rows[0]["token"]
    with pytest.raises(ValueError, match="with that token"):
        tools["clear_top_up_payment"](None, {"key": "/requests/2026-12/07/u.yobj", "token": "wrong", "note": "x"})
    with pytest.raises(ValueError, match="says why"):
        tools["clear_top_up_payment"](None, {"key": "/requests/2026-12/07/u.yobj", "token": token})
    assert tools["clear_top_up_payment"](None, {"key": "/requests/2026-12/07/u.yobj", "token": token,
                                                 "note": "not on chain"}) \
        == {"cleared": "/requests/2026-12/07/u.yobj"}
    assert tools["top_up_unsettled"](None, {})["unsettled"] == []
