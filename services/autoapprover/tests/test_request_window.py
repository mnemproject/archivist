"""The loop's read window: every pending request is eventually processed, at a bounded cost.

A request's leaf is `requests/<YYYY-MM>/<DD>/<uuid>.yobj`, and `list_requests` orders and pages by that
PATH — day-granular, then uuid. A pure path cursor ("everything after the last leaf I processed") skips a
request that lands behind it: one filed later on the same day whose uuid sorts lower, or one created just
before midnight and anchored after the loop has moved into the next day. Nothing lists it again, so it
stays `pending` forever with no reason. The loop now re-reads from one day before its high-water mark and
remembers which requests in that window it already handled, so a routed (still `pending`) request is not
routed twice.
"""
from _binding_fakes import BOUND_TO_REQUESTER  # noqa: E402
from autoapprover.execute import Executor
from autoapprover.intelligence import IntelligenceRouter
from autoapprover.processor import RequestProcessor
from autoapprover.state import Cursor, InMemoryCursorStore, InMemoryStateBook, SqliteCursorStore
from physical.policy import build_policy
from physical.requests import build_request
from test_processor import (CUSTODIAN, FakeBookGranter, FakeChainSubmitter, FakePolicyBook,
                            FakePoster, FakeRequestBook)

TODAY = "2026-07-20"
ALICE = "5Alice"

# two uuids that sort in the order the bug needs: LOW < HIGH as strings (and as leaf paths on one day)
LOW = "0000aaaa-0000-4000-8000-000000000001"
HIGH = "ffffeeee-0000-4000-8000-000000000002"
MID = "8888cccc-0000-4000-8000-000000000003"


def _bal(uuid, created_at):
    return build_request("grant_balance", ALICE, ALICE, created_at=created_at, amount=10, uuid=uuid)


def _routes(uuid, created_at):
    # revoke_address is never delegable: the decision ROUTES it and it stays `pending`.
    return build_request("revoke_address", ALICE, ALICE, created_at=created_at, uuid=uuid)


def _proc(book, *, cursor_store=None):
    state = InMemoryStateBook()
    executor = Executor(bind_requester=BOUND_TO_REQUESTER, submitter=FakeChainSubmitter(), granter=FakeBookGranter(), state=state,
                        configurator_addr=CUSTODIAN)
    poster = FakePoster()
    router = IntelligenceRouter(state=state, http=poster, endpoint="https://intelligence.example/route")
    cursor_store = cursor_store or InMemoryCursorStore()
    policies = [build_policy("grant_balance", ALICE, effect="allow", created_at="2026-07-01", uuid="p")]
    proc = RequestProcessor(request_book=book, policy_book=FakePolicyBook(policies), executor=executor,
                            router=router, cursor_store=cursor_store, state=state, signer=CUSTODIAN,
                            now=lambda: TODAY)
    return proc, cursor_store, state, poster


def test_a_same_day_request_with_a_lower_uuid_filed_after_the_cursor_passed_is_processed():
    """THE BUG: the loop passes HIGH on day D; LOW is filed later on day D. LOW's leaf sorts BEHIND the
    cursor's leaf, so a path cursor never lists it again."""
    book = FakeRequestBook([_bal(HIGH, "2026-07-10T09:00:00Z")])
    proc, _cursor, _state, _poster = _proc(book)
    assert proc.run_cycle().auto_done == 1

    book.add(_bal(LOW, "2026-07-10T15:00:00Z"))            # later on the SAME day, lower uuid
    report = proc.run_cycle()

    assert report.seen == 1 and report.auto_done == 1
    assert book._by_uuid[LOW]["status"] == "done"


def test_a_request_created_before_midnight_and_anchored_the_next_day_is_processed():
    """A request created at 23:59 on day D whose anchor lands after the loop has passed into D+1."""
    book = FakeRequestBook([_bal(LOW, "2026-07-11T08:00:00Z")])
    proc, _cursor, _state, _poster = _proc(book)
    proc.run_cycle()

    book.add(_bal(HIGH, "2026-07-10T23:59:00Z"))           # the PREVIOUS day, anchored late
    report = proc.run_cycle()

    assert report.auto_done == 1
    assert book._by_uuid[HIGH]["status"] == "done"


def test_a_routed_request_is_routed_once_while_it_stays_pending_in_the_window():
    """A routed request stays `pending` (the human/intelligence loop owns it). Re-reading the window must
    not route it again on every tick — including a tick after the high-water mark moved to the next day,
    while the routed request's day is still inside the window."""
    book = FakeRequestBook([_routes(HIGH, "2026-07-10T09:00:00Z")])
    proc, _cursor, state, poster = _proc(book)
    assert proc.run_cycle().routed == 1

    book.add(_bal(LOW, "2026-07-10T10:00:00Z"))            # same day
    proc.run_cycle()
    book.add(_bal(MID, "2026-07-11T10:00:00Z"))            # next day: HIGH's day is now the lookback day
    report = proc.run_cycle()
    proc.run_cycle()                                       # an idle tick

    assert report.routed == 0
    assert [e["uuid"] for e in state.routed] == [HIGH]
    assert len(poster.posts) == 1
    assert book._by_uuid[HIGH]["status"] == "pending"


def test_an_idle_tick_reads_nothing_it_already_handled():
    book = FakeRequestBook([_bal(HIGH, "2026-07-10T09:00:00Z"), _routes(LOW, "2026-07-10T09:30:00Z")])
    proc, _cursor, _state, _poster = _proc(book)
    proc.run_cycle()
    report = proc.run_cycle()
    assert report.seen == 0 and report.routed == 0 and report.auto_done == 0


def test_the_read_is_bounded_to_one_day_before_the_high_water_mark():
    """The cost bound: a tick lists only the shards from one day before the newest request it handled,
    and asks the book not to decrypt the ones it already handled there."""
    book = FakeRequestBook([_bal(LOW, "2026-07-01T09:00:00Z"), _bal(HIGH, "2026-07-10T09:00:00Z")])
    proc, cursor, _state, _poster = _proc(book)
    proc.run_cycle()

    proc.run_cycle()
    call = book.list_calls[-1]
    assert call["since"] == "2026-07-09"
    assert call["exclude_uuids"] == {HIGH}                 # LOW's day left the window: forgotten
    assert cursor.load().created_at.startswith("2026-07-10")


def test_a_late_request_does_not_move_the_high_water_mark_backwards():
    book = FakeRequestBook([_bal(LOW, "2026-07-11T08:00:00Z")])
    proc, cursor, _state, _poster = _proc(book)
    proc.run_cycle()
    book.add(_bal(HIGH, "2026-07-10T23:59:00Z"))
    proc.run_cycle()

    cur = cursor.load()
    assert (cur.uuid, cur.created_at[:10]) == (LOW, "2026-07-11")
    assert {u for _d, u in cur.seen} == {LOW, HIGH}


def test_the_handled_set_is_pruned_to_the_window():
    book = FakeRequestBook([_bal(LOW, "2026-07-01T09:00:00Z")])
    proc, cursor, _state, _poster = _proc(book)
    proc.run_cycle()
    book.add(_bal(HIGH, "2026-07-10T09:00:00Z"))
    proc.run_cycle()
    assert {u for _d, u in cursor.load().seen} == {HIGH}


def test_the_sqlite_cursor_keeps_the_handled_set_across_a_restart(tmp_path):
    db = str(tmp_path / "cursor.db")
    book = FakeRequestBook([_routes(HIGH, "2026-07-10T09:00:00Z")])
    proc, _c, state, _p = _proc(book, cursor_store=SqliteCursorStore(db))
    proc.run_cycle()

    proc2, _c2, state2, _p2 = _proc(book, cursor_store=SqliteCursorStore(db))   # a restarted process
    report = proc2.run_cycle()
    assert report.routed == 0 and state2.routed == []


def test_a_cursor_file_written_before_the_window_upgrades_in_place(tmp_path):
    """A cursor db from before this change has no `seen` column. It opens, keeps its watermark, and the
    first tick re-reads the window (which is exactly what rescues a request the old cursor skipped)."""
    import sqlite3
    db = str(tmp_path / "old.db")
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE cursor (id INTEGER PRIMARY KEY CHECK (id = 0), uuid TEXT, created_at TEXT)")
    conn.execute("INSERT INTO cursor (id, uuid, created_at) VALUES (0, ?, ?)", (HIGH, "2026-07-10T09:00:00Z"))
    conn.commit()
    conn.close()

    store = SqliteCursorStore(db)
    assert store.load() == Cursor(uuid=HIGH, created_at="2026-07-10T09:00:00Z")

    # LOW was filed on the cursor's day behind it — the old loop skipped it. The upgraded loop finds it.
    book = FakeRequestBook([{**_bal(HIGH, "2026-07-10T09:00:00Z"), "status": "done"},
                            _bal(LOW, "2026-07-10T15:00:00Z")])
    proc, _c, _s, _p = _proc(book, cursor_store=store)
    assert proc.run_cycle().auto_done == 1
    assert book._by_uuid[LOW]["status"] == "done"


class _IgnoresExclude(FakeRequestBook):
    """A book that lists the window but ignores `exclude_uuids` (an older reader, or one that cannot prune
    by name): the processor's own handled-filter is the guard, not the book's courtesy."""

    def list_requests(self, *, exclude_uuids=None, **kw):
        return super().list_requests(**kw)


def test_the_processor_skips_handled_requests_even_when_the_book_lists_them():
    book = _IgnoresExclude([_routes(HIGH, "2026-07-10T09:00:00Z")])
    proc, _cursor, state, poster = _proc(book)
    proc.run_cycle()
    report = proc.run_cycle()
    assert report.seen == 0 and report.routed == 0
    assert len(state.routed) == 1 and len(poster.posts) == 1


class _AdvanceFails(FakeRequestBook):
    def update_request_status(self, *a, **kw):
        raise RuntimeError("anchor failed")


def test_a_request_that_errored_is_not_executed_again_on_the_next_tick():
    """Unchanged from the path cursor: an error is recorded and the request is passed, never re-executed
    by the loop. Here the transfer went out and only the status advance failed — re-running it would pay
    twice. (Such a request stays `pending` with an error in the session log: a human picks it up.)"""
    book = _AdvanceFails([_bal(HIGH, "2026-07-10T09:00:00Z")])
    proc, _cursor, state, _poster = _proc(book)
    first = proc.run_cycle()
    assert [e["uuid"] for e in first.errors] == [HIGH]
    proc.run_cycle()
    assert proc._shared.executor._submitter.transfers == [(ALICE, 10)]
