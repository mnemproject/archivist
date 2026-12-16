"""The WINDOW lane over a kilai worktree (`bootstrap.kilai_window`) — the session-write pattern's
BATCHED mode reached from a local worktree instead of an app with Cloud Tasks.

What these pin is the reason the lane exists: many writes inside one window become ONE anchor (so a
burst of clicks cannot race each other for the channel lock), the ack happens without touching the
chain, un-anchored work survives a shutdown, and a reader sees their own write before it anchors.
"""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
sys.path.insert(0, os.path.join(_REPO, "tests"))

from _metarium_fake import MetariumFake  # noqa: E402

from bootstrap.kilai_window import KilaiWindow, StaleBaseInWindow  # noqa: E402
from bootstrap.plan import default_config  # noqa: E402
from bootstrap.stack import build_stack  # noqa: E402
from content.app_session import (  # noqa: E402
    WINDOW_SECONDS, FileSessionStore, TimerTaskClient, committed_key, open_windows, window_id,
)
from content.crypto import generate_key  # noqa: E402
from content.kilai import KilaiLocal  # noqa: E402

KEY = generate_key()
CID = 1
T1 = "2026-09-12T10:00:00Z"


def _origin(tmp_path):
    chain = MetariumFake()
    chain.actants[CID], chain.arikuris[CID], chain.locked_by[CID] = {"op"}, set(), None
    cfg = default_config("local", storage_dir=str(tmp_path / "origin"),
                         index_db_path=str(tmp_path / "origin-i.db"), inventory_channel_id=CID)
    s = build_stack(cfg, chain_client=chain, content_key=KEY)
    s.commit("BK", "/docs/a.txt", b"alpha", CID, key=KEY, signer="op", committed_at=T1)
    return s, chain


def _shallow(tmp_path, origin_s, chain):
    from content.store import CachingProxyBackend, LocalDirBackend
    factory = lambda bu: CachingProxyBackend(                              # noqa: E731
        LocalDirBackend(str(tmp_path / "cache" / bu)), origin_s.book_store(bu).backend)
    cfg = default_config("local", storage_dir=str(tmp_path / "local"),
                         index_db_path=str(tmp_path / "local-i.db"), inventory_channel_id=CID)
    local_s = build_stack(cfg, chain_client=chain, content_key=KEY, content_backend_factory=factory)
    return KilaiLocal.clone(origin_book_uuid="BK", origin_channel_id=CID, origin_stack=origin_s,
                            local_stack=local_s, key=KEY, project_path=str(tmp_path / "p.json"),
                            signer="op", shallow=True)


class _Clock:
    """A hand-wound clock: the window is arithmetic on it, so a test moves time instead of sleeping."""
    def __init__(self, t=1_757_000_000.0):
        self.t = float(t)

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += float(seconds)


def _lane(tmp_path, kl, clock, **kw):
    # `tasks` is the in-memory fake by default: the TIMER is proven in its own test, and every other
    # test drives the committer explicitly so nothing depends on wall-clock scheduling.
    from content.app_session import InMemoryTaskClient
    return KilaiWindow(kl, store=FileSessionStore(str(tmp_path / "sessions")), signer="op",
                       now=clock, tasks=kw.pop("tasks", InMemoryTaskClient()), **kw)


@pytest.fixture()
def lane(tmp_path):
    origin_s, chain = _origin(tmp_path)
    kl = _shallow(tmp_path, origin_s, chain)
    clock = _Clock()
    return _lane(tmp_path, kl, clock), kl, chain, clock


def test_a_burst_of_writes_in_one_window_lands_as_one_anchor(lane):
    """THE POINT OF THE LANE. Four writes a few hundred milliseconds apart used to be four pushes, each
    taking the channel lock and waiting a block, with the losers retrying or exhausting. Here they join
    the same window and the committer anchors all four in ONE custodian-metadata update."""
    w, kl, chain, clock = lane
    before = len(chain.cas_history.get(CID, []))
    acks = []
    for i in range(4):
        acks.append(w.record_add(f"/docs/burst-{i}.txt", f"b{i}".encode()))
        clock.advance(0.3)
    assert len({a["window"] for a in acks}) == 1, "the burst shares one window"

    clock.advance(WINDOW_SECONDS)                       # the window closes
    done = w.commit_due()
    assert [d["done"] for d in done] == [True] and done[0]["actions"] == 4
    # one anchor: the four leaves are all under the ONE root the single commit left
    root = chain.custodian_metadata[CID]
    assert done[0]["root"] == root
    for i in range(4):
        assert kl.read_shallow(f"/docs/burst-{i}.txt") == f"b{i}".encode()
    # the claim, measured on the chain double itself: FOUR writes, ONE root advance
    assert len(chain.cas_history.get(CID, [])) - before == 1


def test_the_request_path_never_touches_the_chain(lane):
    """The ack is "the bytes are durable and a committer is armed" — not "it is anchored". That is the
    whole latency win: filing returns without a block-time round trip. Proven by anchoring nothing: the
    chain root is untouched while the action is already durable in the session store."""
    w, kl, chain, clock = lane
    root_before = chain.custodian_metadata[CID]
    ack = w.record_add("/docs/fast.txt", b"fast")
    assert chain.custodian_metadata[CID] == root_before
    assert ack["closes_at"] > clock()
    assert w.store.exists(ack["key"])


def test_an_acked_write_survives_the_process_that_acked_it(tmp_path):
    """A local lane has no task queue to retry it, so the store must be durable and the start-up sweep
    must find the window: a lane built fresh over the SAME directory (the next run of the app) anchors
    what the previous one acked and never got to."""
    origin_s, chain = _origin(tmp_path)
    kl = _shallow(tmp_path, origin_s, chain)
    clock = _Clock()
    first = _lane(tmp_path, kl, clock)
    first.record_add("/docs/orphan.txt", b"kept")
    first.close()                                        # the app quits with the window still open
    clock.advance(WINDOW_SECONDS * 2)

    second = _lane(tmp_path, kl, clock)                  # the next run, same directory
    assert second.due(), "the un-anchored window is found by the sweep"
    assert [d["done"] for d in second.commit_due()] == [True]
    assert kl.read_shallow("/docs/orphan.txt") == b"kept"
    assert not second.due(), "and it is not committed twice"


def test_a_re_fire_of_a_committed_window_is_a_no_op(lane):
    """The `.committed` sentinel: a duplicate trigger (a retry, a sweep racing a timer) must not write a
    second commit for the same window."""
    w, kl, chain, clock = lane
    w.record_add("/docs/once.txt", b"once")
    clock.advance(WINDOW_SECONDS)
    window = window_id(clock() - WINDOW_SECONDS)
    first = w.commit(window)
    root = chain.custodian_metadata[CID]
    again = w.commit(window)
    assert again["already"] is True and again["root"] == first["root"]
    assert chain.custodian_metadata[CID] == root, "no second anchor"


def test_a_windowed_write_rebases_onto_a_concurrent_origin_write(lane):
    """Stale local writes are rebased, not overwritten: the action was recorded against one root and
    another writer advanced the tree before the window closed. The committer replays onto the LIVE root,
    so BOTH the concurrent write and the windowed one are in the tree the anchor leaves."""
    w, kl, chain, clock = lane
    origin_s = kl.origin_stack if hasattr(kl, "origin_stack") else None
    w.record_add("/docs/mine.txt", b"mine")
    # another writer lands on the same book while the window is open
    kl.local_stack.commit("BK", "/docs/theirs.txt", b"theirs", CID, key=KEY, signer="op",
                          committed_at=T1)
    clock.advance(WINDOW_SECONDS)
    assert [d["done"] for d in w.commit_due()] == [True]
    assert kl.read_shallow("/docs/mine.txt") == b"mine"
    assert kl.read_shallow("/docs/theirs.txt") == b"theirs"
    assert kl.read_shallow("/docs/a.txt") == b"alpha", "the pre-existing tree is intact"


def test_an_author_reads_their_own_un_anchored_write(lane):
    """W5: batching must be invisible. The overlay spans the OPEN window and the last three CLOSED ones,
    because a window closes before its committer has landed anything — an overlay of only the open
    window blinks a just-written record out of the listing for as long as the anchor takes."""
    w, _kl, _chain, clock = lane
    w.record_add("/docs/draft.txt", b"draft")
    view = w.overlay({"/docs/a.txt": "kuri-a"})
    assert "/docs/draft.txt" in view and view["/docs/a.txt"] == "kuri-a"

    clock.advance(WINDOW_SECONDS + 1)                    # closed, committer not yet run
    assert "/docs/draft.txt" in w.overlay({"/docs/a.txt": "kuri-a"}), "still visible while it anchors"

    clock.advance(WINDOW_SECONDS * 4)                    # far enough back that the anchor is the truth
    assert "/docs/draft.txt" not in w.overlay({"/docs/a.txt": "kuri-a"})


def test_an_author_reads_their_own_write_AFTER_A_FLUSH(lane):
    """THE OVERLAY'S WHOLE PURPOSE, IN THE ONE CASE IT MISSED.

    `flush` raises `min_window`, so the next write lands in a window AHEAD of wall-clock — that is
    precisely what `_window()` returns and why it exists. `overlay` computed its own `current` from
    `window_id(now)` and scanned only BACKWARD from it, so a record written after a flush was
    durable, acked, and invisible to its own writer.

    Measured on the Reading Room's prefs lane, 2026-09-15: the write landed in window …598 while the
    overlay scanned …594–…597, and the operator's change silently reverted. Any lane that flushes and
    then writes inside the same window hits this — the request lane included."""
    w, _kl, _chain, _clock = lane

    w.record_add("/docs/first.txt", b"one")
    w.flush()                                    # raises the floor past the wall-clock window
    w.record_add("/docs/after-the-flush.txt", b"two")

    # A DIFFERENT PATH, deliberately. Re-writing the SAME path would leave it in the overlay via the
    # PRE-flush window, which is still scanned — the assertion would pass with the bug fully present,
    # measuring that a path is mentioned rather than that the new write is visible.
    assert "/docs/after-the-flush.txt" in w.overlay({}), \
        "an author cannot see their own un-anchored write once a flush has moved the floor"


def test_the_overlay_hands_back_the_NEWER_kuri_not_merely_the_path(lane):
    """"An author reads their own write" is about CONTENT, and the sibling test above can only show
    that a path is mentioned. Written the obvious way — same path before and after the flush — the
    pre-flush action keeps the path in the overlay under the bug, and `in` passes while the kuri
    handed back is the STALE one. So this asserts the kuri the second `record_add` acked."""
    w, _kl, _chain, _clock = lane

    w.record_add("/docs/p.txt", b"one")
    before = w.overlay({})["/docs/p.txt"]
    w.flush()
    w.record_add("/docs/p.txt", b"two")

    after = w.overlay({}).get("/docs/p.txt")
    assert after and after != before, "the overlay handed back the superseded write"


def test_an_OWED_window_whose_anchor_FAILED_stays_visible(lane, monkeypatch):
    """Raising the top of the scan must not slide the bottom with it. A window below the floor is
    normally `.committed` and skipped anyway — EXCEPT one whose anchor raised, which stays
    un-committed, stays owed, and still holds actions the author should see. Chain down, operator
    pressing "anchor now" four times inside one 18s window, and the owed write left the scan."""
    w, _kl, _chain, _clock = lane

    w.record_add("/docs/owed.txt", b"not anchored yet")

    def wont_commit(*a, **kw):
        raise RuntimeError("chain down")

    # `flush` raises the floor and THEN calls `commit_due`, which leaves a raising window un-marked
    # and still due — so the floor climbs on every press while the write stays owed
    monkeypatch.setattr(w, "commit", wont_commit)
    for _ in range(4):
        try:
            w.flush()
        except Exception:      # noqa: BLE001 — the failure is the point; the floor rises regardless
            pass

    assert "/docs/owed.txt" in w.overlay({}), \
        "a write still owed an anchor fell out of its own author's view"


def test_a_delete_rides_the_window_too(lane):
    w, kl, _chain, clock = lane
    w.record_delete("/docs/a.txt")
    clock.advance(WINDOW_SECONDS)
    assert [d["done"] for d in w.commit_due()] == [True]
    from content.navigate import NotInTree
    with pytest.raises(NotInTree):
        kl.read_shallow("/docs/a.txt")


def test_the_first_write_arms_one_timer_and_the_rest_join_it(tmp_path):
    """The named-task contract, locally: get-or-create by name is what makes "the window closing fires ONE
    committer" true. The first write in a window arms the timer; every later write finds the same name."""
    fired = []
    clock = _Clock()
    tasks = TimerTaskClient(fired.append, clock=clock)
    armed = [tasks.create_named("w-1", fire_at=clock() + 3600, url="x", payload=b"{}")
             for _ in range(3)]
    assert armed == [True, False, False]
    assert tasks.pending() == ["w-1"]
    tasks.cancel_all()
    assert tasks.pending() == [] and fired == []


def test_the_timer_actually_fires_the_committer(tmp_path):
    """End to end through the real trigger — no hand-driven commit. The window is one second long here so
    the test does not sit on the 18-second cadence."""
    import time as _time

    origin_s, chain = _origin(tmp_path)
    kl = _shallow(tmp_path, origin_s, chain)
    root_before = chain.custodian_metadata[CID]
    lane = KilaiWindow(kl, store=FileSessionStore(str(tmp_path / "sessions")), signer="op")
    ack = lane.record_add("/docs/timed.txt", b"timed")
    assert ack["trigger_armed"] is True
    deadline = _time.time() + 90
    while _time.time() < deadline and not lane.store.exists(committed_key(ack["window"])):
        _time.sleep(0.25)
    lane.close()
    assert lane.store.exists(committed_key(ack["window"])), "the armed timer committed the window"
    assert chain.custodian_metadata[CID] != root_before
    assert kl.read_shallow("/docs/timed.txt") == b"timed"


def test_the_file_session_store_is_create_only(tmp_path):
    """The same precondition the object store gives: identical bytes are the idempotent re-drive, and
    different bytes under a held name are an alarm, never a silent overwrite."""
    from content.cloud_store import PreoccupiedName

    store = FileSessionStore(str(tmp_path / "s"))
    store.put_new("sessions/s1/a.action", b"{}")
    store.put_new("sessions/s1/a.action", b"{}")                     # re-drive
    with pytest.raises(PreoccupiedName):
        store.put_new("sessions/s1/a.action", b'{"other": 1}')
    assert store.get("sessions/s1/a.action") == b"{}"
    assert store.list_keys("sessions/s1/") == ["sessions/s1/a.action"]


def test_open_windows_skips_the_current_window_and_the_committed_ones(tmp_path):
    store = FileSessionStore(str(tmp_path / "s"))
    now = 1_757_000_000.0
    current = window_id(now)
    for w in (current - 3, current - 2, current):
        store.put_new(f"sessions/s{w}/a.action", json.dumps({"w": w}).encode())
    store.put_new(committed_key(current - 2), b"{}")
    assert open_windows(store, now=now) == [current - 3]


def test_the_schema_gate_runs_on_the_request_path_not_at_replay(lane):
    """§10 rule 1: replay must never be the FIRST place an action can fail. An app validates in its own
    request handler before it reaches the rail; this lane IS the request handler, so the gate
    `KilaiLocal.stage` applies has to run here — otherwise a malformed record is acked, sits in the
    window, and takes the whole window down at commit time, with its author already told it landed."""
    from content.schema import YObjValidationError

    w, _kl, _chain, clock = lane
    with pytest.raises(YObjValidationError):
        w.record_add("/docs/bad.yobj", b'{"ytype": "/ytypes/document/"}')   # missing required fields
    assert not w.due() and w.overlay({}) == {}, "nothing was acked, so nothing is in the window"


def test_a_window_that_loses_the_lock_stays_due_and_lands_on_the_next_sweep(lane):
    """THE CROSS-OPERATOR CASE. Two operators anchoring ch4 at once contend for the channel's commit
    lock; the rebase loop is bounded (`max_attempts`), so a window CAN exhaust its retries. What must not
    happen is what happens today on an exhausted push — the work is gone. Here the actions are still in
    the store with no `.committed` mark, so the window stays due and the next sweep lands it.

    (The window also makes the collision RARER: a burst that was N anchors racing is now one.)"""
    w, kl, chain, clock = lane
    w.record_add("/docs/contended.txt", b"mine")
    clock.advance(WINDOW_SECONDS)
    window = w.due()[0]

    chain.locked_by[CID] = "someone-else"                # another operator holds the commit thread
    results = w.commit_due()
    assert results[0]["done"] is False, "the anchor did not land"
    assert w.due() == [window], "and the window is still owed — nothing was acked away"

    chain.locked_by[CID] = None                          # they finish
    assert [d["done"] for d in w.commit_due()] == [True]
    assert kl.read_shallow("/docs/contended.txt") == b"mine"
    assert not w.due()


def test_flush_anchors_the_open_window_without_waiting_for_the_cadence(lane):
    """The cadence spares a BURST N anchors; it should not make a lone author wait 18 seconds when
    nothing more is coming. `flush` closes the open window now — for an operator who pressed it, an app
    shutting down, or a test that wants determinism."""
    w, kl, chain, clock = lane
    before = len(chain.cas_history.get(CID, []))
    w.record_add("/docs/now.txt", b"now")
    assert [d["done"] for d in w.flush()] == [True]
    assert kl.read_shallow("/docs/now.txt") == b"now"
    assert len(chain.cas_history.get(CID, [])) - before == 1


def test_a_write_landing_right_after_a_flush_opens_the_NEXT_window(lane):
    """THE TRAP the floor exists for. A flush marks the open window `.committed`; the clock has not
    moved on, so the very next write would compute the SAME window id and land in a window no committer
    will ever look at again — durable, acked, and anchored by nobody. It must open the next one."""
    w, kl, _chain, clock = lane
    first = w.record_add("/docs/a.txt", b"a")
    w.flush()
    second = w.record_add("/docs/b.txt", b"b")           # same wall-clock window as `first`
    assert second["window"] == first["window"] + 1, "the floor moved the new write past the flushed one"
    from content.app_session import committed_key
    assert not w.store.exists(committed_key(second["window"])), "the new window is open, not closed"
    clock.advance(WINDOW_SECONDS * 2)
    assert [d["done"] for d in w.commit_due()] == [True]
    assert kl.read_shallow("/docs/b.txt") == b"b"
    assert kl.read_shallow("/docs/a.txt") == b"a"


def test_flush_on_an_empty_window_anchors_nothing(lane):
    w, _kl, chain, _clock = lane
    before = len(chain.cas_history.get(CID, []))
    assert w.flush() == []
    assert len(chain.cas_history.get(CID, [])) == before


def test_a_flushed_window_whose_anchor_failed_is_owed_immediately(lane):
    """A flushed window is CLOSED from the moment it is flushed — the floor means nothing more can join
    it. So if its anchor failed, it is owed right then. Waiting for the clock to agree would leave it
    owed by nobody and reported by nothing for the rest of the cadence, which is exactly the interval an
    operator is looking at the bar."""
    w, kl, chain, clock = lane
    w.record_add("/docs/stuck.txt", b"stuck")
    chain.locked_by[CID] = "someone-else"
    assert [d.get("done") for d in w.flush()] == [False]
    assert w.due(), "owed now — the clock has not moved and must not have to"

    chain.locked_by[CID] = None
    assert [d["done"] for d in w.commit_due()] == [True]
    assert kl.read_shallow("/docs/stuck.txt") == b"stuck"
    assert not w.due()


def test_a_filing_that_races_a_committer_is_re_recorded_not_stranded(lane):
    """THE LOST WRITE THIS LANE EXISTS TO REMOVE, in its session-store form.

    Reading the window id and writing the action are two steps, and `stage_add` seals the leaf and
    writes it THROUGH to origin in between — an HTTP PUT in a gateway deployment. A committer starting
    in that gap collects the window and marks it `.committed`; the action lands in a window nothing will
    ever collect again, and the author is told it is durable and scheduled. Durable yes; scheduled by
    nobody. Here the store is rigged so a commit happens inside exactly that gap."""
    w, kl, _chain, clock = lane
    w.record_add("/docs/first.txt", b"first")

    raced = []
    real_put = w.store.put_new

    def put_new(key, data):
        # the committer runs mid-filing, exactly once, between the window read and this write
        if key.endswith(".action") and not raced:
            raced.append(key)
            w.flush()
        return real_put(key, data)

    w.store.put_new = put_new
    ack = w.record_add("/docs/second.txt", b"second")
    w.store.put_new = real_put

    assert raced, "the race was actually exercised"
    from content.app_session import committed_key
    assert not w.store.exists(committed_key(ack["window"])), "acked into an OPEN window"
    # the re-record opened the window just above the flushed one, so the clock has to pass THAT
    clock.advance(WINDOW_SECONDS * 2)
    assert [d["done"] for d in w.commit_due()] == [True]
    assert kl.read_shallow("/docs/second.txt") == b"second", "the raced filing is on chain"
    assert kl.read_shallow("/docs/first.txt") == b"first"


def test_a_timer_commit_closes_the_window_to_new_joins_before_collecting(lane):
    """The same protection on the ordinary path: `commit` raises the floor before it collects, so a
    filing whose write lands mid-commit sees a floor above its window and re-records."""
    w, _kl, _chain, clock = lane
    w.record_add("/docs/x.txt", b"x")
    clock.advance(WINDOW_SECONDS)
    target = w.due()[0]
    w.commit(target)
    assert w.min_window > target, "the window is closed to new joins"
    assert w.record_add("/docs/y.txt", b"y")["window"] > target


def test_a_BURST_IS_ONE_WINDOW_EVEN_WHEN_A_COMMITTER_FIRES_MID_BURST(lane):
    """**THE RECORD AND THE LEAVES THAT FIND IT MUST NOT SPLIT ACROSS TWO ANCHORS.**

    A caller filing a record plus its index and facet leaves had to call `record_add` once per leaf,
    and a committer firing BETWEEN two of those calls collects the window holding the first. The rest
    land in the next window — so the record anchors without the leaves that make it discoverable:
    present, findable by nothing, and no error anywhere. `_into_an_open_window` protected one action
    against that; nothing protected a burst.

    Reproduced here by committing the open window in the middle of the burst, which is what a timer
    does under load. With `record_add` this ends in two anchors; `record_many` retries the WHOLE burst
    into the next window, so it is one.

    (mnem-reading-room#96 — it surfaced there as a load-correlated test failure: green 10/10 on a
    quiet machine, failing at 3.4s and 12.4s run times. The gap between two adds is where the
    committer has to fire, and a slow process widens it.)"""
    w, kl, chain, clock = lane
    before = len(chain.cas_history.get(CID, []))

    fired = {"n": 0}
    # THE SEAM IS THE RECORD HALF. A burst seals every leaf once, up front, and records them per
    # attempt (`BatchedWriter.seal` / `record_actions`); the committer that splits a burst is the one
    # firing between two RECORDS, which is where this wedges: the first action is recorded, the
    # committer collects the window, then the rest are recorded (SL7b records a burst's actions in one
    # `record_actions` call, so the wedge splits that call in two).
    real_record = w._writer.record_actions

    def record_then_commit(book, *, actions, window):
        if fired["n"] == 0 and len(actions) > 1:
            fired["n"] = 1
            out = real_record(book, actions=actions[:1], window=window)
            # ONE committer, in the middle — the timer firing between two leaves of one burst.
            w.commit(window)
            return out + real_record(book, actions=actions[1:], window=window)
        return real_record(book, actions=actions, window=window)

    w._writer.record_actions = record_then_commit
    ack = w.record_many([{"path": f"/docs/one-burst-{i}.txt", "data": f"x{i}".encode()}
                         for i in range(3)])
    w._writer.record_actions = real_record
    w.flush()

    assert fired["n"] == 1, "the committer never fired mid-burst, so this proves nothing"

    # **THE COUNT OF ANCHORS IS NOT THE TEST, AND A FIRST VERSION OF THIS ASSERTED IT.** `anchors <= 2`
    # passed with the OLD per-leaf path too — a SPLIT also produces two anchors (the record in one, the
    # leaves in the next), so counting them cannot tell the defect from the fix. Proven by running this
    # body against `record_add`: green. The #93 lesson arriving again — an assertion that cannot fail
    # for the reason it was written is not an instrument.
    #
    # What distinguishes them is WHICH WINDOW the leaves are in. `record_many` places every leaf of the
    # burst in ONE window — the retry moves the WHOLE burst — so one ack covers all three. The per-leaf
    # path returns one ack per leaf, and under a mid-burst committer their windows differ.
    assert isinstance(ack.get("window"), int), "the burst did not return a single window"
    assert len(ack["keys"]) == 3, "a caller that filed three leaves was answered for fewer"
    anchors = len(chain.cas_history.get(CID, [])) - before
    assert anchors >= 1, f"nothing anchored at all ({anchors})"
    for i in range(3):
        assert kl.read_shallow(f"/docs/one-burst-{i}.txt") == f"x{i}".encode(), (
            f"leaf {i} of the burst is not in the book — a record that is findable by nothing")


def test_AN_EMPTY_BURST_IS_A_CALLER_BUG_AND_SAYS_SO(lane):
    """Acking an empty burst would report a window nothing was placed in — a durable-sounding answer
    about no work at all."""
    w, _kl, _chain, _clock = lane
    with pytest.raises(ValueError, match="at least one leaf"):
        w.record_many([])


def test_a_media_record_carries_its_blobs_into_the_anchor(lane):
    """**THE PRESERVATION MODEL, THROUGH THE WINDOW.** Bytes go in by content address with `put_blob`
    — no tree path, no action. The folder's ONLY leaf is a record whose `source.ypath` names them, and
    listing those kuris as `derivative_kuris` is what makes the push file their arikuris alongside the
    record's.

    **A BLOB NOBODY LISTED IS A BLOB THE ANCHOR DOES NOT VOUCH FOR** — the data-book attestation rule
    broken by omission, and permanently, because a yObj seals forever. `record_add` has no way to name
    what a record holds, so before this the batched lane could stage only records that hold nothing:
    an app writing media through a session window had to bypass the window, losing the burst-in-one-
    anchor property, or file bytes nothing attests.

    The size assertion is the second half and is not decoration: without `derivative_bytes` a 4 MB
    picture reads as a 2 KB folder entry, and the statistics of a preservation-model book say nothing
    about the bytes it preserves."""
    import json

    from content.files import ypath_for

    w, kl, chain, clock = lane
    before = len(chain.cas_history.get(CID, []))

    picture = b"\x89PNG\r\n\x1a\n" + b"pixels" * 200
    thumb = b"\x89PNG\r\n\x1a\n" + b"tiny" * 10
    media_kuri = kl.put_blob(picture)
    thumb_kuri = kl.put_blob(thumb)
    assert media_kuri and thumb_kuri != media_kuri

    # THE REAL BUILDER, not a hand-rolled dict: `build_document_leaf` is what an app calls, it sets
    # `source.ypath` to the self-contained `/<book>/files/…` address, and it validates. A literal here
    # would have tested a shape no writer produces — and the gate caught exactly that, refusing
    # `/ytypes/base/` as abstract on the first attempt.
    from content.leaf import build_document_leaf

    record = build_document_leaf(kl.origin.book_uuid, media_kuri, mime_type="image/png",
                                 label="A picture", description="one record, two blobs")
    record["thumbnail"] = {"ypath": ypath_for(kl.origin.book_uuid, thumb_kuri)}
    ack = w.record_media("/pictures/a-picture.yobj", json.dumps(record).encode(),
                         derivative_kuris=[media_kuri, thumb_kuri],
                         derivative_bytes=len(picture) + len(thumb))
    assert ack.get("window") is not None, "the media record did not join a window"

    clock.advance(WINDOW_SECONDS)
    done = w.commit_due()
    assert [d["done"] for d in done] == [True], f"the window did not anchor: {done}"
    assert len(chain.cas_history.get(CID, [])) - before == 1, "the record and its blobs took two anchors"

    #: THE RECORD IS THE ONLY TREE LEAF. The blobs are held by address, not filed at a path — a folder
    #: holding a picture, a thumbnail AND a companion is the shape this model exists to replace.
    landed = json.loads(kl.read_shallow("/pictures/a-picture.yobj"))
    # THE DIGEST, not the kuri string: a kuri is `blake3://<hex>` and `ypath_for` expands it into
    # `/<book>/files/blake3/<aa>/<bb>/<hex>.ydata`. Asserting the whole kuri appears verbatim would
    # fail against a correct address, which is a test wrong in the direction that costs an afternoon.
    assert media_kuri.rsplit("/", 1)[-1] in landed["source"]["ypath"]
    assert thumb_kuri.rsplit("/", 1)[-1] in landed["thumbnail"]["ypath"]

    #: **THE ATTESTATION, MEASURED ON THE CHAIN ITSELF — and my first version of this test asserted
    #: nothing of the kind.** It checked that the record landed and that its ypaths named the blobs,
    #: both of which are true whether or not the derivatives were carried; the one size check it had
    #: sat behind a `hasattr` that is False, so it never ran. Dropping `derivative_kuris` on the floor
    #: left it GREEN — a vacuous test for the exact property the change exists for.
    #:
    #: `chain.arikuris[CID]` is the per-channel arikuri set the fake keeps, and it is the real
    #: instrument: a blob listed as a derivative gets its arikuri filed by the push, and a blob nobody
    #: listed does not. That is the data-book attestation rule, observable.
    attested = chain.arikuris.get(CID, set())
    assert media_kuri in attested, (
        "the picture's bytes are NOT an arikuri on the channel — the anchor vouches for the record "
        "and for none of the bytes it exists to preserve, permanently, because a yObj seals forever")
    assert thumb_kuri in attested, "the thumbnail's bytes are not attested"


def test_a_media_record_must_be_staged_at_a_yobj_path(lane):
    """The record IS a yObj and the path says so. Staged anywhere else the gate would not run, and the
    thing naming the blobs would not be validated against a type at all."""
    w, _kl, _chain, _clock = lane
    with pytest.raises(ValueError, match="`.yobj` path"):
        w.record_media("/pictures/not-a-record.png", b"{}", derivative_kuris=["k"])


def test_AN_UPDATE_CARRYING_A_STALE_BASE_IS_REJECTED_RATHER_THAN_OVERWRITING(lane):
    """**WITHOUT `base_kuri` AN UPDATE IS LAST-WRITER-WINS, SILENTLY** — and that was the state of
    every app on this rail until this test.

    `action_log.replay` treats an add as a compare-and-swap ONLY when the action carries a base. An
    add without one applies unconditionally, so two people editing the same record do not conflict:
    the second overwrites the first, nothing is dropped, nothing is reported, and there is no trace
    that two edits existed. That is the shape of "my change vanished and nobody can say why".

    Here: one writer reads the leaf, somebody else lands a different version at that path, and the
    first files their edit against the base they read. It must come back in `rejected` and the
    archive must still hold the OTHER writer's body — asserting only the rejection would pass against
    an implementation that dropped both."""
    w, kl, _chain, clock = lane
    path = "/docs/contested.txt"

    w.record_add(path, b"original")
    clock.advance(WINDOW_SECONDS)
    assert [d["done"] for d in w.commit_due()] == [True]

    #: WHAT THE FIRST EDITOR READ. The anchored leaf, which is what everyone else can see — comparing
    #: against an un-anchored write of one's own would make the swap succeed exactly when it must not.
    base = kl.leaf_kuri_at(path)
    assert base, "the anchored leaf has no kuri, so there is nothing to compare against"

    #: SOMEBODY ELSE GETS THERE FIRST.
    w.record_add(path, b"the other writer's version")
    clock.advance(WINDOW_SECONDS)
    assert [d["done"] for d in w.commit_due()] == [True]

    #: THE STALE EDIT, filed against the base the first editor read.
    w.record_add(path, b"my edit, from the version I was shown", base_kuri=base)
    clock.advance(WINDOW_SECONDS)
    done = w.commit_due()

    rejected = [r for d in done for r in (d.get("rejected") or [])]
    assert rejected, (
        "a stale update was applied — two people editing one record silently overwrite each other, "
        "and the loser is told nothing")
    assert any(r["path"] == path for r in rejected), f"the wrong action was rejected: {rejected}"
    assert kl.read_shallow(path) == b"the other writer's version", (
        "the stale edit landed anyway, or took the winner's version down with it")


def test_AN_UPDATE_WITH_NO_BASE_STILL_APPLIES(lane):
    """The other direction, and it is why `base_kuri` is opt-in rather than always-on.

    A record being CREATED has no base to be stale against, and most writes on this rail are creates.
    Making the compare mandatory would refuse every first write; making it default to the current leaf
    would silently turn a create into an update. Empty means unconditioned, and that is a real case
    rather than a fallback."""
    w, kl, _chain, clock = lane
    w.record_add("/docs/fresh.txt", b"first")
    clock.advance(WINDOW_SECONDS)
    done = w.commit_due()
    assert not [r for d in done for r in (d.get("rejected") or [])], "a create was treated as stale"
    assert kl.read_shallow("/docs/fresh.txt") == b"first"


class _TickingClock(_Clock):
    """A clock that MOVES ON EVERY READ — the only kind that can observe a per-leaf stamp.

    `_Clock` is hand-wound, so `_committed_at()` returns the same value on every call inside a
    burst, and a burst's stamps are identical whether the code stamps each leaf or hoists one out
    of the loop. The per-leaf change was therefore unpinnable with the existing fixture: re-hoisting
    it passed the whole suite. The window is still arithmetic on `t`, and the tick is far smaller
    than a window, so nothing about window membership changes."""

    def __init__(self, t=1_757_000_000.0, tick=0.001):
        super().__init__(t)
        self.tick = float(tick)

    def __call__(self):
        self.t += self.tick
        return self.t


def test_EACH_LEAF_IN_A_BURST_IS_STAMPED_SEPARATELY(tmp_path):
    """**THE BURST SHARES A WINDOW, NOT AN INSTANT.** `collect_actions` orders by
    `(recorded_at, key)`, so leaves sharing a stamp are ordered by a random `uuid4` hex — the
    survivor of two same-path items becomes nondeterministic across committers, and OAR's calendar
    lost an index entry to exactly that.

    Hand-wound `_Clock` cannot see this: every call returns the same float, so a hoisted stamp and a
    per-leaf stamp are indistinguishable. Hence the ticking clock."""
    origin_s, chain = _origin(tmp_path)
    kl = _shallow(tmp_path, origin_s, chain)
    w = _lane(tmp_path, kl, _TickingClock())
    w.record_many([{"path": f"/docs/m{i}.txt", "data": f"m{i}".encode()} for i in range(4)])

    from content.app_session import collect_actions
    stamps = [a.recorded_at for a in collect_actions(w.store, w._window()).actions]  # noqa: SLF001
    assert len(stamps) == 4
    assert len(set(stamps)) == 4, f"the burst shared one stamp across its leaves: {stamps}"


def test_AN_EDIT_ON_AN_UNANCHORED_CREATE_IS_REFUSED_RATHER_THAN_DOWNGRADED(lane):
    """**THE CHAIN'S PRECONDITION IS "THE PATH WAS ABSENT", AND NO ACTION CAN SAY THAT.**

    Coalescing keeps one action per path and the CAS is evaluated after it, so an edit based on a
    create the coalescing discards was compared against a tree the create never reached: both writes
    acked, the edit rejected as stale, and THE RECORD DID NOT EXIST. That is the loss this branch
    was opened to fix.

    Inheriting the create's base looked like the fix and is a second bug: an empty base means
    *apply unconditionally*, so the author's compare-and-swap would quietly become
    last-writer-wins and overwrite anything anchored at that path meanwhile — a clobber introduced
    in the same breath as the loss was removed, with `rejected` empty and the commit reporting
    success.

    So it refuses, and `flush()` is the way through. A refusal costs an author one extra anchor; the
    alternatives cost somebody a write, silently, in one direction or the other."""
    w, kl, chain, clock = lane
    w.record_add("/docs/draft.txt", b"v1")
    base = w.overlay({})["/docs/draft.txt"]
    clock.advance(0.3)
    with pytest.raises(StaleBaseInWindow) as caught:
        w.record_add("/docs/draft.txt", b"v2", base_kuri=base)
    assert "unconditioned" in str(caught.value)

    # THE WAY THROUGH, asserted so the refusal's advice is not just prose: flush, then edit.
    assert [d["done"] for d in w.flush()] == [True]
    w.record_add("/docs/draft.txt", b"v2", base_kuri=kl.leaf_kuri_at("/docs/draft.txt"))
    assert [d["done"] for d in w.flush()] == [True]
    assert kl.read_shallow("/docs/draft.txt") == b"v2"


def test_AN_EDIT_CHAINS_OFF_A_PENDING_EDIT_THAT_CARRIED_ITS_OWN_BASE(lane):
    """The chain that IS expressible: the pending write was itself conditioned, so its base is a
    real leaf on the live tree and the whole chain hangs off it. Two edits in one window, both by
    the same author reading their own work, end with the second's body and no rejection."""
    w, kl, chain, clock = lane
    w.record_add("/docs/n.txt", b"v1")
    assert [d["done"] for d in w.flush()] == [True]
    anchored = kl.leaf_kuri_at("/docs/n.txt")

    w.record_add("/docs/n.txt", b"v2", base_kuri=anchored)
    clock.advance(0.2)
    w.record_add("/docs/n.txt", b"v3", base_kuri=w.overlay({})["/docs/n.txt"])
    done = w.flush()
    assert not any(d.get("rejected") for d in done), done
    assert kl.read_shallow("/docs/n.txt") == b"v3", "a legitimate chain was dropped"


def test_THE_RETRY_DOES_NOT_MISTAKE_ITS_OWN_EARLIER_ATTEMPT_FOR_A_RIVAL(lane):
    """`_into_an_open_window` re-records when a committer takes the window between the write and the
    check — *"at least once, never at most once"*, its own docstring, and the duplicate coalesces to
    the same leaf.

    Consulting the window inside that loop made attempt 2 see attempt 1's own add and refuse it: the
    lane defeating its own retry, nacking a write that may still anchor, and naming a concurrent
    author who does not exist.

    **WHAT PINS THAT PROPERTY HAS CHANGED, AND SAYING SO IS THE POINT OF THIS PARAGRAPH.** It used
    to be an `own` set of this call's leaf kuris, consulted in the same window. Raising `min_window`
    on a closed window moved every retry into a HIGHER one, which made that set unreachable — so it
    is gone, and what stands in its place is `replay`'s convergence: the same sealed action arriving
    in two windows anchors once and rejects NOTHING. That is asserted below rather than assumed,
    because it is now the whole of the guarantee."""
    w, kl, chain, clock = lane
    w.record_add("/docs/r.txt", b"v1")
    assert [d["done"] for d in w.flush()] == [True]
    anchored = kl.leaf_kuri_at("/docs/r.txt")

    # Make the FIRST attempt's post-write check see a committer, so the loop re-records into the
    # same window — the exact situation `_into_an_open_window` documents as deliberate.
    seen = {"n": 0}
    real_exists = w.store.exists

    def once(key):
        if ".committing" in key:
            seen["n"] += 1
            return seen["n"] == 1
        return real_exists(key)

    w.store.exists = once
    try:
        ack = w.record_add("/docs/r.txt", b"v2", base_kuri=anchored)
    finally:
        w.store.exists = real_exists
    assert seen["n"] >= 2, "the wedge did not force a second attempt — re-aim this test"
    assert ack["window"], "the retry never produced an ack"

    # **THE RETRY NOW MOVES TO THE NEXT WINDOW, AND THAT IS THE FIX RATHER THAN A REGRESSION.**
    # A window carrying `.committing` is closed to new joins, so re-recording into it risks landing
    # in a window the committer has already collected — durable and anchored by nobody, the exact
    # loss `_into_an_open_window` exists to prevent. It only ever worked because an IN-PROCESS
    # `commit` raises `min_window` before writing that marker, so the floor had already moved; this
    # wedge writes the marker without the floor, which is the CROSS-INSTANCE shape, and there the
    # old code re-recorded into the closed window four times and then refused the write outright.
    # So two windows anchor here — attempt 1's and attempt 2's — carrying the same sealed action,
    # which replay converges to one leaf ("identical leaf already there"). At least once, never at
    # most once.
    done = w.flush()
    assert all(d["done"] for d in done) and len(done) == 2, done
    assert kl.read_shallow("/docs/r.txt") == b"v2", "the re-recorded write did not land"
    # **NOTHING REJECTED, and this is the assertion that replaced `own`.** The duplicate must
    # converge, not lose: `action_log.replay` skips an action whose leaf already IS the effective
    # leaf at that path BEFORE it evaluates staleness. If that order ever flipped, the second
    # window's copy would be judged against a base the first window already moved past and come
    # back as a rejection — the author told their own retry lost to a rival that is itself.
    assert [d.get("rejected") or [] for d in done] == [[], []], done


def test_TWO_WRITERS_IN_ONE_WINDOW_CONFLICT_RATHER_THAN_ONE_VANISHING(lane):
    """The scenario `base_kuri` exists for, at the interval where it is most likely: **inside one
    window.** Both read the same anchored leaf and file against it; coalescing keeps the second, its
    base still matches the live tree, and it applies. The first is neither applied nor rejected, and
    the committer reports `applied: 2`.

    The loser is now told at RECORD time. §10 rule 1 — replay must never be the first place an
    action can fail — and an ack is a promise, so a write that will be discarded must not be acked."""
    w, kl, chain, clock = lane
    w.record_add("/docs/n.txt", b"v1")
    assert [d["done"] for d in w.flush()] == [True]
    anchored = kl.leaf_kuri_at("/docs/n.txt")
    assert anchored, "the fixture did not anchor the record this test is about"

    w.record_add("/docs/n.txt", b"alice", base_kuri=anchored)
    clock.advance(0.2)
    with pytest.raises(StaleBaseInWindow) as caught:
        w.record_add("/docs/n.txt", b"bob", base_kuri=anchored)
    assert "already holds a write" in str(caught.value)

    w.flush()
    assert kl.read_shallow("/docs/n.txt") == b"alice", "the writer who was acked did not win"


def test_A_BURST_NAMING_ONE_PATH_TWICE_IS_REFUSED(lane):
    """Coalescing keeps the last, so a burst naming a path twice drops one of its OWN leaves and
    hands back `keys` for both. A caller cannot mean that: a burst is atomic, so "both" is the only
    reading of two adds."""
    w, kl, chain, clock = lane
    with pytest.raises(ValueError) as caught:
        w.record_many([{"path": "/docs/dup.txt", "data": b"one"},
                       {"path": "/docs/dup.txt", "data": b"two"}])
    assert "twice" in str(caught.value)


def test_A_BURST_ITEM_WITH_A_FIELD_THE_LANE_DOES_NOT_READ_IS_REFUSED(lane):
    """`.get()` is right for "absent means the default" and silently wrong for "present under a name
    nothing reads". The natural typo — `derivative_kuri`, singular — used to anchor the record green
    with its blobs never attested, permanently. An unread field is now a refusal, and it is refused
    BEFORE anything is staged: a burst is atomic, so nothing of it may be in the window either."""
    from content.app_session import collect_actions

    w, kl, _chain, _clock = lane
    blob = kl.put_blob(b"bytes the record holds")
    with pytest.raises(ValueError) as caught:
        w.record_many([{"path": "/docs/ok.txt", "data": b"fine"},
                       {"path": "/pictures/p.yobj", "data": b"{}", "derivative_kuri": [blob]}])
    assert "derivative_kuri" in str(caught.value) and "item 1" in str(caught.value)
    assert collect_actions(w.store, w._window()).actions == [], (
        "the refused burst left a leaf in the window — a burst is atomic, so none of it may stage")


def test_A_MEDIA_RECORD_THAT_NAMES_NO_BLOB_IS_REFUSED(lane):
    """A source-bearing record with nothing listed is a record whose `source.ypath` points at bytes
    the anchor will never attest — the omission `record_media` exists to make impossible, arriving
    through its own front door. A record that holds nothing is `record_add`'s."""
    w, _kl, _chain, _clock = lane
    for empty in ([], None, [""]):
        with pytest.raises(ValueError, match="names no blob"):
            w.record_media("/pictures/hollow.yobj", b"{}", derivative_kuris=empty)


def _picture(kl, label):
    """A valid media record body + the kuri of the blob it holds — the real builder, as an app calls it."""
    import json as _json

    from content.leaf import build_document_leaf

    blob = kl.put_blob(b"\x89PNG\r\n\x1a\n" + label.encode() * 40)
    record = build_document_leaf(kl.origin.book_uuid, blob, mime_type="image/png", label=label,
                                 description=f"the {label} version")
    return _json.dumps(record).encode(), blob


def test_A_MEDIA_RECORD_CAN_SAY_WHICH_VERSION_IT_WAS_EDITING(lane):
    """`record_add` had a compare-and-swap and a one-item `record_many` had one; `record_media` did
    not — same semantics, two surfaces, one of them last-writer-wins. A caption edit on a picture is
    exactly the two-staff-one-record case, so the media surface takes `base_kuri` too, and both
    directions are pinned: the stale edit is rejected AND the winner's body still holds."""
    import json as _json

    w, kl, _chain, clock = lane
    path = "/pictures/contested.yobj"

    body1, blob1 = _picture(kl, "original")
    w.record_media(path, body1, derivative_kuris=[blob1])
    assert [d["done"] for d in w.flush()] == [True]
    base = kl.leaf_kuri_at(path)
    assert base, "the anchored record has no kuri to compare against"

    body2, blob2 = _picture(kl, "the other editor")            # somebody else lands a version
    w.record_media(path, body2, derivative_kuris=[blob2])
    assert [d["done"] for d in w.flush()] == [True]

    body3, blob3 = _picture(kl, "mine, from the version I was shown")
    w.record_media(path, body3, derivative_kuris=[blob3], base_kuri=base)
    # `flush()`, not advance-then-`commit_due()`: the two flushes above raised `min_window`, so
    # this write sits in a window AHEAD of the clock and one advance does not make it due.
    done = w.flush()

    rejected = [r for d in done for r in (d.get("rejected") or [])]
    assert any(r["path"] == path for r in rejected), (
        f"a stale media edit was applied — the media surface is still last-writer-wins: {done}")
    landed = _json.loads(kl.read_shallow(path))
    assert landed["label"] == "the other editor", "the stale edit landed, or took the winner down with it"


def _stale_write(w, kl, clock, path):
    """Arrange a write the committer WILL drop: base on the anchored leaf, let another write land."""
    w.record_add(path, b"v1")
    assert [d["done"] for d in w.flush()] == [True]
    base = kl.leaf_kuri_at(path)
    w.record_add(path, b"the winner")
    assert [d["done"] for d in w.flush()] == [True]
    ack = w.record_add(path, b"the loser", base_kuri=base)
    clock.advance(WINDOW_SECONDS)
    return ack["window"]


def test_A_DROPPED_WRITE_REACHES_THE_HOOK_ON_THE_TIMER_ROUTE(tmp_path):
    """The lane's own documented trigger is the timer, and `_fire` discarded `commit()`'s return —
    so on the default route the loser of a compare-and-swap was told nothing, and "comes back in
    `rejected`" was true only for a caller that did not exist. `on_rejected` is called from `commit`
    itself, so the timer reaches it. And a hook that raises must not re-write the commit's outcome:
    the anchor has landed by then, and `commit_due` reporting it as failed would be a lie the next
    sweep contradicts."""
    heard = []
    origin_s, chain = _origin(tmp_path)
    kl = _shallow(tmp_path, origin_s, chain)
    clock = _Clock()
    w = _lane(tmp_path, kl, clock, on_rejected=lambda win, rej: heard.append((win, rej)))

    window = _stale_write(w, kl, clock, "/docs/timed-conflict.txt")
    w._fire(json.dumps({"w": window}).encode())          # the timer's entry point, exactly
    assert heard and heard[0][0] == window, f"the timer route told nobody: {heard}"
    assert [r["path"] for r in heard[0][1]] == ["/docs/timed-conflict.txt"]
    assert kl.read_shallow("/docs/timed-conflict.txt") == b"the winner"

    def explode(_win, _rej):
        raise RuntimeError("the app's notifier is down")

    w.on_rejected = explode
    window2 = _stale_write(w, kl, clock, "/docs/second-conflict.txt")
    w._fire(json.dumps({"w": window2}).encode())         # must not raise…
    assert w.store.exists(committed_key(window2)), "…and the window is marked as the landed commit it is"
    assert w.commit_due() == [], "a landed window was reported owed because the HOOK raised"


def test_A_DROPPED_WRITE_IS_A_WARNING_BY_DEFAULT(lane, caplog):
    """INFO is where the committer already put it, and INFO is where nothing was looking. A write an
    author was acked for and that will never land is a warning by any reading of the word, and it
    names the path."""
    import logging as _logging

    w, kl, _chain, clock = lane
    window = _stale_write(w, kl, clock, "/docs/quiet-loss.txt")
    with caplog.at_level(_logging.WARNING, logger="kilai_window"):
        w.commit(window)
    warned = [r for r in caplog.records if r.levelno >= _logging.WARNING and r.name == "kilai_window"]
    assert warned, "the dropped write was not surfaced at WARNING by the lane"
    assert "/docs/quiet-loss.txt" in warned[0].getMessage()


def _wedge_record_action(w, *, before=None, after=None):
    """Run `before(window)` / `after(window)` around this lane's FIRST `record_action` only — the gap
    `_into_an_open_window` documents, made deterministic. Later calls (a rival's write, the retry) pass
    straight through."""
    real = w._writer.record_action
    state = {"armed": True}

    def wrapped(book, *, action, author, window, action_id):
        if state["armed"]:
            state["armed"] = False
            if before:
                before(window)
            res = real(book, action=action, author=author, window=window, action_id=action_id)
            if after:
                after(window)
            return res
        return real(book, action=action, author=author, window=window, action_id=action_id)

    w._writer.record_action = wrapped
    return state


def test_TWO_CONDITIONED_WRITERS_ACROSS_THE_RETRY_STILL_CONFLICT(lane):
    """**THE GATE'S BLOCKING FINDING, VERBATIM.** Bob files against the anchored leaf and lands in
    Y+1 (a commit raised the floor). Alice, who read the same leaf, has her first attempt orphaned in
    Y by that commit and retries into Y+1 — where the guard, settled once per call against an empty
    Y, had never looked. Measured before the fix: tree `bob`, `rejected: []`, `applied: 2`. Alice was
    acked with a compare-and-swap and told nothing.

    Now the guard runs against the window the retry actually enters, sees Bob's pending write at
    her path, and refuses her at RECORD time — the same `StaleBaseInWindow` she would get in the
    same-window case. Bob's write is the one that lands, and the committer counts one."""
    w, kl, chain, clock = lane
    P = "/docs/race.txt"
    w.record_add(P, b"v0")
    assert [d["done"] for d in w.flush()] == [True]
    anchored = kl.leaf_kuri_at(P)

    def commit_then_bob(window):                 # inside Alice's gap: Y is collected, Bob lands in Y+1
        w.commit(window)
        w.record_add(P, b"bob", base_kuri=anchored)

    _wedge_record_action(w, before=commit_then_bob)
    with pytest.raises(StaleBaseInWindow) as caught:
        w.record_add(P, b"alice", base_kuri=anchored)
    assert "already holds a write" in str(caught.value)

    done = w.flush()
    landed = [d for d in done if d.get("actions")]
    assert kl.read_shallow(P) == b"bob"
    assert [r for d in done for r in (d.get("rejected") or [])] == []
    assert sum(d.get("applied", 0) for d in landed) == 1, (
        f"the committer counted a write that never reached the tree: {done}")


def test_A_RETRY_AFTER_A_COLLECTED_ATTEMPT_LANDS_ONCE_AND_ALARMS_NOBODY(lane):
    """**THE GATE'S HIGH: the retry's safety argument was false.** "The same pinned add lands the same
    leaf kuri" — but each attempt re-SEALED (a fresh nonce), so when attempt 1 was in fact collected
    and applied, attempt 2 arrived with a different kuri and a base the path had moved past: rejected
    as stale, and `on_rejected` named a rival who did not exist, for a write that had landed.

    Sealing once and re-recording the same action makes the argument true: replay converges the
    identical leaf before it looks at the base. One leaf in the tree, one kuri in both windows,
    nothing rejected, the hook silent."""
    from content.app_session import collect_actions

    heard = []
    w, kl, chain, clock = lane
    w.on_rejected = lambda win, rej: heard.append((win, rej))
    P = "/docs/twice.txt"
    w.record_add(P, b"v0")
    assert [d["done"] for d in w.flush()] == [True]
    anchored = kl.leaf_kuri_at(P)

    first = {}

    def collect_it(window):                      # attempt 1 is durable: the committer takes it
        first["window"] = window
        w.commit(window)

    _wedge_record_action(w, after=collect_it)
    ack = w.record_add(P, b"alice", base_kuri=anchored)
    assert ack["window"] == first["window"] + 1, "the retry did not cross into the next window"

    done = w.flush()
    assert [r for d in done for r in (d.get("rejected") or [])] == [], (
        f"the retry was rejected as a stale update by its own first attempt: {done}")
    assert heard == [], f"on_rejected fired for a write that landed: {heard}"
    assert kl.read_shallow(P) == b"alice"
    k1 = [a.leaf_kuri for a in collect_actions(w.store, first["window"]).actions if a.path == P]
    k2 = [a.leaf_kuri for a in collect_actions(w.store, ack["window"]).actions if a.path == P]
    assert k1 and k1 == k2, f"the retry re-sealed instead of re-recording: {k1} vs {k2}"


def test_AN_UNCONDITIONED_WRITE_OVER_A_PENDING_COMPARE_AND_SWAP_IS_REFUSED(lane):
    """The guard was one-directional: only an INCOMING base was checked, so a create with none, or a
    delete, coalesced straight over somebody's compare-and-swap — she was promised a hearing if she
    lost, and lost without one. Both directions now refuse."""
    w, kl, chain, clock = lane
    P = "/docs/guarded.txt"
    w.record_add(P, b"v0")
    assert [d["done"] for d in w.flush()] == [True]
    anchored = kl.leaf_kuri_at(P)

    w.record_add(P, b"alice", base_kuri=anchored)
    with pytest.raises(StaleBaseInWindow, match="compare-and-swap"):
        w.record_add(P, b"bob, unconditioned")
    with pytest.raises(StaleBaseInWindow, match="compare-and-swap"):
        w.record_delete(P)
    w.flush()
    assert kl.read_shallow(P) == b"alice", "the conditioned writer lost to a write that was refused"


def test_A_STRING_OF_DERIVATIVE_KURIS_IS_REFUSED_NOT_ITERATED_PER_CHARACTER(lane):
    """`derivative_kuris="blake3://…"` iterates per character; eleven one-character "kuris" pass the
    non-empty gate and get filed as arikuris, permanently."""
    w, kl, _chain, _clock = lane
    blob = kl.put_blob(b"held bytes")
    with pytest.raises(ValueError, match="single string"):
        w.record_media("/pictures/s.yobj", b"{}", derivative_kuris=blob)
    with pytest.raises(ValueError, match="single string"):
        w.record_many([{"path": "/pictures/s.yobj", "data": b"{}", "derivative_kuris": blob}])


def test_TWO_GENUINELY_CONCURRENT_CONDITIONED_WRITERS_DO_NOT_BOTH_LAND(lane):
    """**ISSUE #710: the guard read the window and then recorded, with nothing in between.**

    Two conditioned writers interleaving inside that gap both saw an empty window, both recorded,
    the window coalesced to one, and the committer reported `applied: 2` with `rejected` empty — one
    acked write gone and its author told nothing. It needed real interleaving, which one operator at
    one keyboard never produces and which a shared store across instances does, so it survived the
    whole offline build as a non-blocking note.

    Driven here by running the rival to completion INSIDE the first writer's guard read, which is
    exactly the interleaving the reviewer measured. The claim is one create-only `put_new`, so one
    writer proceeds and the other is refused BEFORE recording — never dropped at replay."""
    w, kl, chain, clock = lane
    P = "/docs/concurrent.txt"
    w.record_add(P, b"v0")
    assert [d["done"] for d in w.flush()] == [True]
    anchored = kl.leaf_kuri_at(P)

    # THE INTERLEAVE: the rival runs to completion inside the first writer's window read.
    real_list = w.store.list_keys
    fired = {"n": 0}

    def rival_lands_mid_read(prefix):
        out = real_list(prefix)
        if fired["n"] == 0:
            fired["n"] = 1
            w.store.list_keys = real_list          # the rival must not recurse into this wedge
            w.record_add(P, b"the rival", base_kuri=anchored)
            w.store.list_keys = rival_lands_mid_read
        return out

    w.store.list_keys = rival_lands_mid_read
    try:
        with pytest.raises(StaleBaseInWindow) as caught:
            w.record_add(P, b"mine", base_kuri=anchored)
    finally:
        w.store.list_keys = real_list
    assert fired["n"] == 1, "the rival never landed mid-read — re-aim this test"
    assert "got there first" in str(caught.value)

    done = w.flush()
    assert kl.read_shallow(P) == b"the rival", "the writer that was acked did not win"
    assert [r for d in done for r in (d.get("rejected") or [])] == [], (
        "the loser was dropped at replay instead of refused at record time")
    landed = [d for d in done if d.get("actions")]
    assert sum(d.get("applied", 0) for d in landed) == 1, (
        f"the committer counted a write that never reached the tree: {done}")


def test_AN_AUTHOR_STILL_CHAINS_OFF_THEIR_OWN_PENDING_WRITE(lane):
    """The claim must not break the legitimate sequential case it sits beside: an author editing
    their own un-anchored write holds the claim already, and the guard decides that from what is in
    the store rather than from a race. Pinned because the first version of the claim DID break it —
    a second write by the same author carries a different leaf kuri, so a per-write token refused
    the author's own edit."""
    w, kl, _chain, clock = lane
    P = "/docs/mine-twice.txt"
    w.record_add(P, b"v1")
    assert [d["done"] for d in w.flush()] == [True]
    base = kl.leaf_kuri_at(P)

    w.record_add(P, b"v2", base_kuri=base)          # conditioned: takes the claim
    pending = [a for a in __import__("content.app_session", fromlist=["x"])
               .collect_actions(w.store, w._window()).actions if a.path == P]
    assert pending, "the first edit did not reach the window"
    # **ADVANCE THE CLOCK, OR THE ASSERTION BELOW IS A COIN FLIP.** `collect_actions` sorts by
    # `(recorded_at, key)` and the key carries a random uuid4, so two actions stamped from a FROZEN
    # clock order at random — v2 and v3 swap places about half the time and `_final_intent` keeps
    # whichever sorted last. The first version of this test omitted the advance its sibling already
    # does, failed 4 runs in 8, and the "595 passed" it shipped on was the lucky half.
    clock.advance(0.2)
    w.record_add(P, b"v3", base_kuri=pending[-1].leaf_kuri)   # chains off it — must NOT be refused

    assert [d["done"] for d in w.flush()] == [True]
    assert kl.read_shallow(P) == b"v3", "the author's own chained edit was lost"


def test_A_WINDOW_ANOTHER_INSTANCE_CLOSED_DOES_NOT_REFUSE_THE_WRITE(tmp_path):
    """**THE SHARED-STORE FAILURE THE LOCAL LANE CANNOT HAVE.** `_window()` is
    `max(window_id(now), min_window)` and `min_window` is per-PROCESS memory. A committer running in
    THIS process raises the floor, so the retry moves on; a committer in ANOTHER INSTANCE — the whole
    point of a shared session store — leaves this process's floor untouched. The clock has not moved,
    so all four attempts re-record into the window somebody else marked `.committed`, and the caller
    is told `could not place the action in an open window after 4 attempts`: a hard refusal of a good
    write, for a person who pressed Store and was routed elsewhere inside the same 18 seconds.

    Driven with ONE store and TWO lanes, which is what two instances share, on a frozen clock so the
    window cannot advance on its own and hide it."""
    from content.app_session import InMemorySessionStore, committed_key, window_id

    origin_s, chain = _origin(tmp_path)
    shared = InMemorySessionStore()
    clock = _Clock()

    (tmp_path / "a").mkdir(exist_ok=True)
    (tmp_path / "b").mkdir(exist_ok=True)
    kl_a = _shallow(tmp_path / "a", origin_s, chain)
    a = KilaiWindow(kl_a, store=shared, signer="op", now=clock,
                    tasks=__import__("content.app_session", fromlist=["x"]).InMemoryTaskClient())
    a.record_add("/docs/first.txt", b"from A")
    assert [d["done"] for d in a.flush()] == [True]
    closed = window_id(clock())
    assert shared.exists(committed_key(closed)), "instance A did not close the window"

    # INSTANCE B: same store, same frozen clock, its own (zero) floor — a fresh process.
    kl_b = _shallow(tmp_path / "b", origin_s, chain)
    b = KilaiWindow(kl_b, store=shared, signer="op", now=clock,
                    tasks=__import__("content.app_session", fromlist=["x"]).InMemoryTaskClient())
    ack = b.record_add("/docs/second.txt", b"from B")
    assert ack["window"] > closed, (
        f"B recorded into window {ack['window']}, which A already committed ({closed}) — its write "
        f"would never anchor")
    assert [d["done"] for d in b.flush()] == [True]
    assert kl_b.read_shallow("/docs/second.txt") == b"from B", "B's write did not land"


def test_A_TRANSIENT_FAILURE_AFTER_THE_CLAIM_DOES_NOT_LOCK_THE_AUTHOR_OUT_OF_THEIR_OWN_PATH(lane):
    """**A CLAIM TAKEN FOR A WRITE THAT THEN FAILS MUST NOT REFUSE THE RETRY.**

    `_base_against_window` claims and THEN records, so any error in between — a store timeout, a
    dropped connection — leaves a claim standing on a path nothing was written to. Nothing releases
    it, by design: the claim's scope is one window and a dead claimant must not block the next
    writer forever. The cost is only acceptable if a LIVE claimant can retry, and with a per-write
    token it could not: re-filing re-sealed, computed a different token, and the author was told
    "another writer holds this path and got there first" — about itself, with a remedy ("re-read
    the record and file against what is there now") that cannot help, because the record has not
    moved. On the Store button that is a recoverable blip turned into a hard refusal for a window.

    Measured against the failure rather than around it: `record_action` raises once, the caller
    re-files the identical write, and it must land."""
    w, kl, _chain, clock = lane
    P = "/docs/retry-after-claim.txt"
    w.record_add(P, b"v1")
    assert [d["done"] for d in w.flush()] == [True]
    base = kl.leaf_kuri_at(P)

    real, boom = w._writer.record_action, {"n": 0}

    def once(*a, **k):
        boom["n"] += 1
        if boom["n"] == 1:
            raise RuntimeError("transient store failure, after the claim was taken")
        return real(*a, **k)

    w._writer.record_action = once
    try:
        w.record_add(P, b"v2", base_kuri=base)
    except RuntimeError:
        pass
    else:
        raise AssertionError("the injected failure did not reach the caller")

    clock.advance(0.2)
    w.record_add(P, b"v2", base_kuri=base)          # the SAME write, re-filed — must not be refused
    assert [d["done"] for d in w.flush()] == [True]
    assert kl.read_shallow(P) == b"v2", "the author's retry of their own failed write was lost"


def test_A_REFUSED_BURST_DOES_NOT_STRAND_CLAIMS_ON_THE_PATHS_IT_NEVER_WROTE(lane):
    """**EVERY BASE IS RESOLVED BEFORE ANY LEAF IS RECORDED, so a refusal on the last item strands
    a claim on every earlier one.** That ordering is deliberate and right — a refusal on the fourth
    leaf must not leave three already in the window — but it means a burst that loses on ONE path
    has claimed all the others, and none of them was written.

    With a per-write token the caller could then make no progress at all: re-filing the innocent
    path alone re-sealed, and the refusal named a rival that was its own dead attempt. The token is
    the caller's intent instead, so the re-file walks through its own claim."""
    from bootstrap.kilai_window import StaleBaseInWindow

    w, kl, _chain, clock = lane
    A, B = "/docs/burst-a.txt", "/docs/burst-b.txt"
    w.record_many([{"path": A, "data": b"a1"}, {"path": B, "data": b"b1"}])
    assert [d["done"] for d in w.flush()] == [True]
    base_a, base_b = kl.leaf_kuri_at(A), kl.leaf_kuri_at(B)

    clock.advance(0.2)
    w.record_add(B, b"b2", base_kuri=base_b)        # B now has a pending write in this window
    clock.advance(0.2)
    try:                                            # the burst loses on B — and has claimed A
        w.record_many([{"path": A, "data": b"a2", "base_kuri": base_a},
                       {"path": B, "data": b"b-rival", "base_kuri": base_b}])
    except StaleBaseInWindow:
        pass
    else:
        raise AssertionError("the burst was not refused on B, so this test proves nothing")

    clock.advance(0.2)
    w.record_add(A, b"a2", base_kuri=base_a)        # A alone, same window — its own claim stands
    assert [d["done"] for d in w.flush()] == [True]
    assert kl.read_shallow(A) == b"a2", "the innocent path of a refused burst could not be re-filed"


def test_A_CLAIM_THE_STORE_COULD_NOT_CONFIRM_IS_NOT_REPORTED_AS_A_RIVAL(lane):
    """**THE REFUSAL MUST NAME THE RIGHT CAUSE, because the two causes have opposite remedies.**

    `put_new` is strict on a session key, so a collision it cannot verify — a 503 on one metadata
    HEAD, or no crc32c to compare with — refuses rather than falling through to "benign re-push".
    Refusing is right: on a name whose occupancy IS the signal, falling through switches the whole
    guard off with nothing raised. But `PreoccupiedName` then carries two meanings, and reporting
    the store's silence as "another writer got there first" tells the author a fiction about a rival
    that does not exist — and sends them to re-read a record that has not moved, when what they
    should do is file the same edit again.

    `UnverifiableName` is a subclass, so every existing `except PreoccupiedName` still catches it;
    this pins that the lane tells them apart rather than merely catching both."""
    from content.cloud_store import UnverifiableName

    w, kl, _chain, clock = lane
    P = "/docs/unconfirmable.txt"
    w.record_add(P, b"v1")
    assert [d["done"] for d in w.flush()] == [True]
    base = kl.leaf_kuri_at(P)

    real_put = w.store.put_new

    def cannot_confirm(key, data):
        if ".claim-" in key:
            raise UnverifiableName(f"object {key!r} is occupied and IDENTITY COULD NOT BE "
                                   f"ESTABLISHED — the stored object's metadata could not be read")
        return real_put(key, data)

    clock.advance(0.2)
    w.store.put_new = cannot_confirm
    try:
        with pytest.raises(StaleBaseInWindow) as caught:
            w.record_add(P, b"v2", base_kuri=base)
    finally:
        w.store.put_new = real_put

    said = str(caught.value)
    assert "not another writer" in said.lower() or "STORE failing to answer" in said, said
    assert "got there first" not in said, (
        "the store's silence was reported as a rival — the author is sent to re-read a record that "
        f"has not moved: {said}")
    assert isinstance(caught.value.__cause__, UnverifiableName), (
        "the cause was dropped, so nothing downstream can tell the two refusals apart")


def test_THE_COMMIT_URL_THE_LANE_WAS_GIVEN_IS_THE_ONE_THE_TRIGGER_CARRIES(tmp_path):
    """**A DURABLE TRIGGER POSTS SOMEWHERE, AND THE SOMEWHERE CANNOT BE A PLACEHOLDER.**

    The lane hard-coded `local://commit-window`, which is honest while the trigger is a timer —
    `TimerTaskClient` fires in-process and carries `url` only to satisfy the protocol. A queue does
    not: it delivers an HTTP POST to that URL, from Google, minutes later, into whichever instance
    is alive. A placeholder there means every task fails delivery and every window sits owed while
    the store says the write is durable and the person was told it was staged.

    Pinned at the seam rather than through a queue, because what can silently rot is whether the
    lane's argument reaches `record_and_schedule` at all — a `commit_url` accepted and dropped would
    leave every test green and every task undeliverable."""
    from content.app_session import InMemoryTaskClient

    origin_s, chain = _origin(tmp_path)
    kl = _shallow(tmp_path, origin_s, chain)
    tasks = InMemoryTaskClient()
    w = _lane(tmp_path, kl, _Clock(), tasks=tasks,
              commit_url="https://oar.example.net/-/commit-window")
    w.record_add("/docs/one.txt", b"v1")

    (task,) = tasks.tasks.values()
    assert task["url"] == "https://oar.example.net/-/commit-window", (
        "the lane's commit_url never reached the trigger — the task is undeliverable and the "
        "window it was armed for will sit owed")

    # and the default still says what it is, for the in-process trigger that ignores it
    second = tmp_path / "second"
    second.mkdir()
    plain = _lane(second, _shallow(second, origin_s, chain), _Clock())
    plain.record_add("/docs/two.txt", b"v1")
    assert next(iter(plain.tasks.tasks.values()))["url"] == "local://commit-window"


# --- read_shallow(root=): N reads describe ONE tree for ONE chain read ------------------------------

def test_read_shallow_with_a_PINNED_root_asks_the_chain_nothing_and_reads_that_tree(tmp_path):
    """**TWO DIRECTIONS, BECAUSE EITHER ALONE PASSES A BROKEN VERSION.** Measured on the OAR residency
    lane: a store checking 25 book-local types made 25 live-root chain reads inside one operation,
    all for the same answer.

    Counting alone would pass a `root=` that was silently ignored AND a version that cached the root
    forever; a content check alone would pass one that re-read the live root every call. So: pinned
    reads make ZERO live-root reads, and after a NEWER commit lands they still return the PINNED tree's
    bytes — while an unpinned read returns the new ones, which is the control."""
    origin_s, chain = _origin(tmp_path)
    kl = _shallow(tmp_path, origin_s, chain)
    pinned = kl.root_kuri
    origin_s.commit("BK", "/docs/a.txt", b"alpha-2", CID, key=KEY, signer="op", committed_at=T1)
    assert kl.root_kuri != pinned, "the second commit did not move the root — the fixture is void"

    asked = {"n": 0}
    real = kl.origin_stack.mnembook.channel_custodian_metadata

    def counting(channel_id):
        asked["n"] += 1
        return real(channel_id)

    kl.origin_stack.mnembook.channel_custodian_metadata = counting
    try:
        got = [kl.read_shallow("/docs/a.txt", root=pinned) for _ in range(5)]
        assert asked["n"] == 0, f"five pinned reads asked the chain for the live root {asked['n']} times"
        assert got == [b"alpha"] * 5, "a pinned read returned the LIVE tree — `root=` was ignored"
        assert kl.read_shallow("/docs/a.txt") == b"alpha-2", "control: an unpinned read reads live"
        assert asked["n"] == 1, "the unpinned control should read the live root exactly once"
    finally:
        kl.origin_stack.mnembook.channel_custodian_metadata = real


def test_source_bytes_at_reads_ONE_tree_even_when_a_commit_lands_mid_call(tmp_path):
    """**THE CALLER THE PIN WAS FOR, AND IT DID NOT USE IT** (found by the #722 gate). `source_bytes_at`
    reads the item's size off the root it resolved, then re-read the file through an UNPINNED
    `read_shallow` — a second live-root read. A commit landing between them subtracted the NEW record's
    bytes from the OLD item's size: a plain leaf reported source bytes it does not have, and
    `restage_record` carries that into the committed leaf as `derivative_bytes`.

    The commit is made to land exactly between the two reads by answering the live-root read with the
    OLD root first and the NEW root after. Pinned, the answer is 0 and the chain is asked once."""
    origin_s, chain = _origin(tmp_path)
    origin_s.commit("BK", "/docs/plain.txt", b"a-much-longer-first-version", CID, key=KEY, signer="op",
                    committed_at=T1)
    kl = _shallow(tmp_path, origin_s, chain)
    old_root = kl.root_kuri
    origin_s.commit("BK", "/docs/plain.txt", b"short", CID, key=KEY, signer="op", committed_at=T1)
    new_root = kl.root_kuri
    assert new_root != old_root

    answers = iter([old_root])
    asked = {"n": 0}

    def straddling_root():
        asked["n"] += 1
        return next(answers, new_root)      # the first read sees the old tree; a commit then lands

    kl._origin_root = straddling_root
    assert kl.source_bytes_at("/docs/plain.txt") == 0, (
        "a plain leaf reported source bytes: its size came from one tree and its bytes from another")
    assert asked["n"] == 1, f"one call read the live root {asked['n']} times"
