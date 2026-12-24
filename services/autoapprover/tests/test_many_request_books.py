"""The loop over several request books (docs/design/request-books-post-quantum.md, RB2a): each has its own cursor and its
own executor, one cycle reads them all, and one that cannot be read stops neither the others nor its own place."""
import pytest

from _binding_fakes import BOUND_TO_REQUESTER
from autoapprover.execute import Executor
from autoapprover.intelligence import IntelligenceRouter
from autoapprover.processor import RequestLane, RequestProcessor
from autoapprover.state import (Cursor, InMemoryCursorStore, InMemoryStateBook, SqliteBookCursorStore,
                                SqliteCursorStore)
from physical.policy import build_policy
from physical.requests import build_request
from test_processor import (CUSTODIAN, FakeBookGranter, FakeChainSubmitter, FakePolicyBook, FakePoster,
                            FakeRequestBook)

ALICE, BOB = "5Alice", "5Bob"
DAY = "2026-07-10T09:00:00Z"
A1, A2, B1 = ("0000aaaa-0000-4000-8000-000000000001", "0000aaaa-0000-4000-8000-000000000002",
              "ffffeeee-0000-4000-8000-000000000003")


def _bal(uuid, who, created_at=DAY, kind="grant_balance"):
    params = {"params": {"balance_seen": 0}} if kind == "top_up" else {}
    return build_request(kind, who, who, created_at=created_at, amount=10, uuid=uuid, **params)


class Loop:
    def __init__(self, shared, *own, policies=None):
        self.state, self.sent = InMemoryStateBook(), []
        self.policy_book = FakePolicyBook(policies or [
            build_policy("grant_balance", who, effect="allow", created_at="2026-07-01", uuid=who) for who in (ALICE, BOB)])
        for i, book in enumerate((shared, *own)):
            book.book_uuid = getattr(book, "book_uuid", None) or f"book-{i}"
        self.lanes = [self.lane(b) for b in own]
        self.listed = lambda: self.lanes
        first = self.lane(shared)
        self.proc = RequestProcessor(
            request_book=shared, policy_book=self.policy_book, executor=first.executor, cursor_store=first.cursor_store,
            router=IntelligenceRouter(state=self.state, http=FakePoster(), endpoint="https://i.example/route"),
            state=self.state, signer=CUSTODIAN, now=lambda: "2026-07-20", more_lanes=lambda: self.listed())
        self.shared_cursor = first.cursor_store

    def lane(self, book):
        ex = Executor(bind_requester=BOUND_TO_REQUESTER, submitter=FakeChainSubmitter(), granter=FakeBookGranter(),
                      state=self.state, configurator_addr=CUSTODIAN)
        real = ex.execute
        ex.execute = lambda request, **kw: (self.sent.append((book.book_uuid, request["uuid"])), real(request, **kw))[1]
        return RequestLane(book, ex, InMemoryCursorStore())


def test_one_cycle_answers_every_book_each_through_its_own_executor():
    shared, own = FakeRequestBook([_bal(A1, ALICE)]), FakeRequestBook([_bal(B1, BOB)])
    loop = Loop(shared, own)
    report = loop.proc.run_cycle()
    assert (report.seen, report.auto_done, report.errors) == (2, 2, [])
    assert loop.sent == [("book-0", A1), ("book-1", B1)]
    assert shared._by_uuid[A1]["status"] == own._by_uuid[B1]["status"] == "done"
    assert B1 not in shared._by_uuid


def test_each_book_keeps_its_own_place():
    """The shared book is far ahead. With one cursor for both, an older ask in a new book would never be listed."""
    shared, own = FakeRequestBook([_bal(B1, ALICE, "2026-07-19T09:00:00Z")]), FakeRequestBook([])
    loop = Loop(shared, own)
    loop.proc.run_cycle()
    own.add(_bal(A1, BOB, "2026-07-02T09:00:00Z"))
    assert loop.proc.run_cycle().auto_done == 1 and own._by_uuid[A1]["status"] == "done"
    assert loop.shared_cursor.load().uuid == B1 and loop.lanes[0].cursor_store.load().uuid == A1
    assert loop.proc.run_cycle().seen == 0                       # and nothing is handled twice in either


def test_a_book_that_cannot_be_read_holds_only_its_own_asks():
    shared, bad, own = FakeRequestBook([_bal(A1, ALICE)]), FakeRequestBook([_bal(A2, BOB)]), FakeRequestBook([_bal(B1, BOB)])
    loop = Loop(shared, bad, own)
    real, bad.list_requests = bad.list_requests, lambda **kw: (_ for _ in ()).throw(ConnectionError("secret detail"))
    report = loop.proc.run_cycle()
    assert report.auto_done == 2 and own._by_uuid[B1]["status"] == "done"
    assert len(report.errors) == 1 and "book-1" in report.errors[0]["error"] and "secret" not in str(report.errors)
    assert loop.lanes[0].cursor_store.load() == Cursor()
    bad.list_requests = real
    assert loop.proc.run_cycle().auto_done == 1 and bad._by_uuid[A2]["status"] == "done"


def test_the_shared_book_failing_still_fails_the_cycle_after_the_others_ran():
    shared, own = FakeRequestBook([_bal(A1, ALICE)]), FakeRequestBook([_bal(B1, BOB)])
    loop = Loop(shared, own)
    shared.list_requests = lambda **kw: (_ for _ in ()).throw(ConnectionError("no node"))
    with pytest.raises(ConnectionError):
        loop.proc.run_cycle()
    assert own._by_uuid[B1]["status"] == "done"
    log = loop.state.session_log                                  # and what they did is on record
    assert len(log) == 1 and [d[0] for d in log[0]["decisions"]] == [B1]
    assert "book-0 could not be read" in log[0]["report"]["errors"][0]["error"]


def test_a_failure_after_asks_were_decided_does_not_say_they_wait():
    shared, own = FakeRequestBook([]), FakeRequestBook([_bal(B1, BOB)])
    loop = Loop(shared, own)
    loop.lanes[0].cursor_store.save = lambda c: (_ for _ in ()).throw(OSError("disk"))
    error = loop.proc.run_cycle().errors[0]["error"]
    assert "after 1 of its asks" in error and "wait" not in error


def test_the_policy_book_failing_fails_the_cycle_and_blames_no_request_book():
    shared, own = FakeRequestBook([_bal(A1, ALICE)]), FakeRequestBook([_bal(B1, BOB)])
    loop = Loop(shared, own)
    loop.policy_book.list_policies = lambda **kw: (_ for _ in ()).throw(ConnectionError("no node"))
    with pytest.raises(ConnectionError):
        loop.proc.run_cycle()
    assert loop.sent == [] and loop.state.session_log == []


def test_no_payment_is_made_before_the_list_of_books_was_ever_read():
    """A policy book that is an operator's own request book is not recognised while that book is unknown."""
    shared, own = FakeRequestBook([_bal(A1, ALICE, kind="top_up")]), FakeRequestBook([])
    loop = Loop(shared, own, policies=[
        build_policy("top_up", "seated", effect="allow", created_at="2026-07-01", uuid="p")])
    loop.policy_book.book_uuid = "book-1"
    got = []
    loop.proc._shared.executor.execute = lambda request, **kw: (got.append(kw["top_up"]), type("R", (), {
        "status": None, "reason": "", "result": None})())[1]
    loop.listed = lambda: (_ for _ in ()).throw(ValueError("x"))
    loop.proc.run_cycle()
    assert len(got) == 1 and "refused" in got[0]


def test_an_act_in_one_book_is_not_reported_for_the_same_uuid_in_another():
    from physical.inventory import RequestChangedConcurrently
    shared, own = FakeRequestBook([_bal(A1, ALICE)]), FakeRequestBook([_bal(A1, BOB)])
    loop = Loop(shared, own, policies=[
        build_policy("grant_balance", ALICE, effect="allow", created_at="2026-07-01", uuid="a"),
        build_policy("grant_balance", BOB, effect="reject", created_at="2026-07-01", uuid="b")])
    own.update_request_status = lambda *a, **kw: (_ for _ in ()).throw(RequestChangedConcurrently("decided elsewhere"))
    report = loop.proc.run_cycle()
    assert report.auto_done == 1 and len(report.errors) == 1 and "EXECUTED" not in report.errors[0]["error"]


def test_the_list_of_books_is_asked_for_every_cycle_and_failing_it_leaves_the_shared_book():
    shared, own = FakeRequestBook([_bal(A1, ALICE)]), FakeRequestBook([_bal(B1, BOB)])
    loop = Loop(shared, own)
    loop.listed = lambda: (_ for _ in ()).throw(ValueError("x"))
    report = loop.proc.run_cycle()
    assert report.auto_done == 1 and "list of request books" in report.errors[0]["error"]
    loop.listed = lambda: loop.lanes                              # a book made since is read without a restart
    assert loop.proc.run_cycle().auto_done == 1 and own._by_uuid[B1]["status"] == "done"


def test_a_book_listed_twice_or_with_no_uuid_is_read_once_or_not_at_all():
    shared, own, nameless = FakeRequestBook([_bal(A1, ALICE)]), FakeRequestBook([_bal(B1, BOB)]), FakeRequestBook([])
    for book, uuid in ((shared, A2), (own, A2)):                  # never delegable: routed, and it stays pending
        book.add(build_request("revoke_address", ALICE, ALICE, created_at=DAY, uuid=uuid))
    loop = Loop(shared, own)
    nameless.book_uuid = None
    loop.listed = lambda: [loop.lane(shared), loop.lanes[0], loop.lane(own), loop.lane(nameless)]
    report = loop.proc.run_cycle()
    assert loop.sent == [("book-0", A1), ("book-1", B1)] and (report.auto_done, report.routed) == (2, 2)
    assert [e["error"] for e in report.errors] == ["a request book with no uuid was listed: skipped"]
    assert nameless.list_calls == []


def test_each_book_is_held_at_its_own_unfinalized_ask():
    shared, own = FakeRequestBook([_bal(A1, ALICE)]), FakeRequestBook([_bal(B1, BOB)])
    loop = Loop(shared, own)
    for book, final in ((shared, False), (own, True)):
        book.finalized_root = lambda: "r"
        book.request_finalized = lambda request, root, final=final: final
    report = loop.proc.run_cycle()
    assert (report.deferred, report.auto_done) == (1, 1) and shared._by_uuid[A1]["status"] == "pending"


@pytest.mark.parametrize("policy_in,asked_in,paid", [
    ("book-0", 1, False), ("book-1", 0, False), ("book-1", 1, False), ("book-0", 0, False), ("custodian", 1, True)])
def test_no_payment_rule_is_read_from_any_request_book(policy_in, asked_in, paid):
    """Whoever is seated on a request book can write a rule into it, whichever book the ask itself is in."""
    books = [FakeRequestBook([]), FakeRequestBook([])]
    books[asked_in].add(_bal(A1, ALICE, kind="top_up"))
    loop = Loop(*books, policies=[build_policy("top_up", "seated", effect="allow", created_at="2026-07-01", uuid="p")])
    loop.policy_book.book_uuid = policy_in
    got = []
    for lane in (loop.proc._shared, *loop.lanes):
        lane.executor.execute = lambda request, **kw: (got.append(kw["top_up"]), type("R", (), {
            "status": None, "reason": "", "result": None})())[1]
    loop.proc.run_cycle()
    assert len(got) == 1 and ("rule" in got[0]) is paid and ("refused" in got[0]) is not paid
    if not paid:                                    # and a list that then fails does not make the book look like another
        books[asked_in].add(_bal(A2, ALICE, kind="top_up"))
        if asked_in == 0:
            loop.listed = lambda: (_ for _ in ()).throw(ValueError("x"))
        loop.proc.run_cycle()
        assert len(got) == 2 and "refused" in got[1]


def test_the_cursors_of_several_books_share_a_file_and_survive_a_restart(tmp_path):
    db = str(tmp_path / "c.sqlite")
    shared, one, two = SqliteCursorStore(db), SqliteBookCursorStore(db, "one"), SqliteBookCursorStore(db, "two")
    assert one.load() == Cursor()
    shared.save(Cursor("s", DAY, (("2026-07-10", "s"),)))
    one.save(Cursor("a", DAY, (("2026-07-10", "a"),)))
    one.save(Cursor("b", DAY, (("2026-07-10", "a"), ("2026-07-10", "b"))))
    assert two.load() == Cursor() and SqliteCursorStore(db).load().uuid == "s"
    assert SqliteBookCursorStore(db, "one").load() == Cursor("b", DAY, (("2026-07-10", "a"), ("2026-07-10", "b")))
    with pytest.raises(ValueError):
        SqliteBookCursorStore(db, "")
