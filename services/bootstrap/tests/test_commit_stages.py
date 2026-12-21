"""Staged progress and lease renewal (docs/oar-store-lane-and-timeline-plan.md, SL5).

A Store blocks until its window lands, so the deck shows where the commit has got to. The committer reports
each stage it reaches — `session_commit.STAGES` — to a `progress(stage, detail)` callback, and
`stage_recorder` writes them as the window's stage marker (`sessions/s<w>/.stage`, `.stage.1`, …), which
`content.app_session.window_status` reads back in one listing and two small reads.

While a pass holds its `.committing` lease, a KEEPER renews it on its own timer (the SL3 known limit): a
create-only put of the generation above the one it holds, once per third of the TTL, never above somebody
else's, stopping when the pass marks, releases, loses the lease or ends.

What these pin: a commit through the fake chain reports every stage in order, exactly once; a no-op reports
`already`; a refusal reports `refused` and why; a raising callback does not break the commit; renewal writes
a generation only when due and only while holding the top; and a renewing holder is not taken over during a
commit longer than its TTL."""
import json
import os
import sys
import threading
import time
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(__file__))

from test_kilai_window import CID, _Clock, _origin, _shallow  # noqa: E402

import bootstrap.stack as stack_mod  # noqa: E402
from bootstrap.kilai_window import KilaiWindow  # noqa: E402
from bootstrap.session_commit import (  # noqa: E402
    STAGES, PreparedWindow, WindowBusy, _Lease, commit_window, lease_key, prepare_window,
    stage_recorder,
)
from content.app_session import (  # noqa: E402
    WINDOW_SECONDS, FileSessionStore, InMemoryTaskClient, stage_key, window_id, window_status,
)

JOIN = 10.0


def _one_lane(tmp_path, n=3):
    origin_s, chain = _origin(tmp_path)
    store = FileSessionStore(str(tmp_path / "sessions"))
    clock = _Clock()
    (tmp_path / "a").mkdir()
    lane = KilaiWindow(_shallow(tmp_path / "a", origin_s, chain), store=store, signer="op", now=clock,
                       tasks=InMemoryTaskClient())
    for i in range(n):
        lane.record_add(f"/docs/p-{i}.txt", f"p{i}".encode())
    window = window_id(clock())
    clock.advance(WINDOW_SECONDS)
    return lane, store, chain, window


def _heard():
    got = []
    return got, (lambda stage, detail=None: got.append((stage, detail)))


def test_A_COMMIT_REPORTS_EVERY_STAGE_IN_ORDER_EXACTLY_ONCE_AND_THE_MARKER_FOLLOWS(tmp_path):
    lane, store, chain, window = _one_lane(tmp_path)
    got, hear = _heard()
    prep = prepare_window(store, window, claimant="me",
                          progress=stage_recorder(store, window, by="me", also=hear))
    out = lane.commit(window, prepared=prep)
    assert out["done"] and out["actions"] == 3, out
    assert [s for s, _ in got] == list(STAGES), (got, out)
    detail = dict(got)
    assert detail["collected"] == {"actions": 3}
    assert detail["writing"]["objects"] >= 2          # the rebuilt folders and the commit, in one flush
    assert "block" in detail["landed"]
    assert detail["marked"]["commit_kuri"] == out["commit_kuri"]

    status = window_status(store, window)
    assert status["stage"] == "marked" and status["by"] == "me"
    assert status["done"] is True
    assert status["root"] == out["root"] and status["commit_kuri"] == out["commit_kuri"]
    # one marker generation per stage, in order
    stages = [json.loads(store.get(stage_key(window, g)))["stage"] for g in range(len(STAGES))]
    assert stages == list(STAGES)
    assert not store.exists(stage_key(window, len(STAGES)))


def test_A_COMMIT_WITHOUT_A_PREPARED_HEAD_TAKES_ITS_PROGRESS_DIRECTLY(tmp_path):
    lane, store, chain, window = _one_lane(tmp_path, n=1)
    got, hear = _heard()
    out = commit_window(lane.kilai.local_stack, lane.kilai.origin.book_uuid, CID, window, store=store,
                        signer="op", committed_at="2026-09-28T00:00:00Z", progress=hear)
    assert out["done"]
    assert [s for s, _ in got] == list(STAGES)


def test_A_NO_OP_REPORTS_ALREADY_AND_WRITES_NO_MARKER(tmp_path):
    lane, store, chain, window = _one_lane(tmp_path, n=1)
    lane.commit(window)
    got, hear = _heard()
    rec = stage_recorder(store, window, by="again", also=hear)
    out = commit_window(lane.kilai.local_stack, lane.kilai.origin.book_uuid, CID, window, store=store,
                        signer="op", committed_at="t", progress=rec)
    assert out["already"]
    assert [s for s, _ in got] == ["already"]
    assert not store.exists(stage_key(window))
    assert window_status(store, window)["done"] is True


def test_A_REFUSAL_REPORTS_WHERE_IT_STOPPED_AND_WHY(tmp_path, monkeypatch):
    from content.action_log import MergeConflict
    lane, store, chain, window = _one_lane(tmp_path, n=1)

    def conflicts(self, *a, progress=None, **k):
        progress("read_chain", None)
        raise MergeConflict("two edits to /docs/p-0.txt from one base")
    monkeypatch.setattr(stack_mod.Stack, "anchor_window", conflicts)
    got, hear = _heard()
    prep = prepare_window(store, window, progress=stage_recorder(store, window, by="me", also=hear))
    with pytest.raises(MergeConflict):
        lane.commit(window, prepared=prep)
    assert [s for s, _ in got] == ["claimed", "collected", "read_chain", "refused"]
    assert "two edits" in got[-1][1]["reason"] and "MergeConflict" in got[-1][1]["reason"]
    status = window_status(store, window)
    assert status["stage"] == "refused" and not status["done"]
    assert "two edits" in status["detail"]["reason"]


def test_A_BUSY_PASS_REPORTS_NOTHING_INTO_THE_HOLDERS_WINDOW(tmp_path):
    store = FileSessionStore(str(tmp_path / "s"))
    prepare_window(store, 5_000_001, claimant="holder")
    got, hear = _heard()
    with pytest.raises(WindowBusy):
        prepare_window(store, 5_000_001, claimant="other",
                       progress=stage_recorder(store, 5_000_001, by="other", also=hear))
    assert got == [] and not store.exists(stage_key(5_000_001))


def test_A_RAISING_CALLBACK_NEVER_BREAKS_THE_COMMIT(tmp_path):
    lane, store, chain, window = _one_lane(tmp_path, n=2)
    calls = []

    def broken(stage, detail=None):
        calls.append(stage)
        raise RuntimeError("the progress bar fell over")
    prep = prepare_window(store, window, progress=broken)
    out = lane.commit(window, prepared=prep)
    assert out["done"] and out["actions"] == 2
    assert chain.custodian_metadata[CID] == out["root"]
    assert calls == list(STAGES)


# ---- renewal -------------------------------------------------------------------------------------------

def test_RENEWAL_WRITES_ONLY_WHEN_DUE_AND_ONLY_WHILE_HOLDING_THE_TOP(tmp_path):
    store = FileSessionStore(str(tmp_path / "s"))
    clock = _Clock()
    W = 6_000_001
    prep = prepare_window(store, W, claimant="me", lease_seconds=30.0, now=clock, keep_alive=False)
    lease = prep.lease
    assert lease.gen == 0

    clock.advance(9.9)                                    # under a third of the TTL: nothing written
    assert lease.renew(store) is False
    assert not store.exists(lease_key(W, 1))

    clock.advance(0.2)                                    # past it: the next generation, same holder
    assert lease.renew(store) is True
    body = json.loads(store.get(lease_key(W, 1)))
    assert body["by"] == "me" and lease.gen == 1
    assert lease.renew(store) is False                    # just renewed: not due again
    assert not store.exists(lease_key(W, 2))

    # somebody else holds the generation above ours: never written over, never stepped over
    store.put_new(lease_key(W, 2), json.dumps({"by": "taker", "at": "2026-09-28T00:00:00+00:00"}).encode())
    clock.advance(20.0)
    assert lease.renew(store) is False
    assert json.loads(store.get(lease_key(W, 2)))["by"] == "taker"
    assert not store.exists(lease_key(W, 3)), "renewal stole a lease it did not hold"
    assert lease.lost and lease.gen == 1
    clock.advance(20.0)
    assert lease.renew(store) is False and not store.exists(lease_key(W, 3))


def test_RENEWAL_STEPS_OVER_NOTHING_A_RELEASE_WROTE(tmp_path):
    """A released generation above ours is somebody's final word on the window; the holder never renews
    past it either."""
    store = FileSessionStore(str(tmp_path / "s"))
    clock = _Clock()
    lease = _Lease(6_000_002, "me", 0, lease_seconds=3.0, now=clock)
    store.put_new(lease_key(6_000_002, 0), b'{"at": "x", "by": "me"}')
    store.put_new(lease_key(6_000_002, 1), b'{"at": "x", "by": "me", "released": true}')
    clock.advance(5)
    assert lease.renew(store) is False and not store.exists(lease_key(6_000_002, 2))


def test_A_RENEWING_HOLDER_IS_NOT_TAKEN_OVER_DURING_A_COMMIT_LONGER_THAN_ITS_TTL(tmp_path):
    """TTL 0.6 s, a commit of about 2 s. A rival asks for the window every 50 ms throughout, judging the
    lease with the same TTL; the holder's keeper renews it and the rival is told busy every time."""
    store = FileSessionStore(str(tmp_path / "s"))
    W, TTL = 6_000_003, 0.6
    head = prepare_window(store, W, claimant="holder", lease_seconds=TTL)
    prep = PreparedWindow(window=W, log=SimpleNamespace(actions=[SimpleNamespace(path="/x")]),
                          claimant="holder", lease_gen=head.lease_gen, lease=head.lease)

    class Slow:
        def anchor_window(self, *a, progress=None, **k):
            for s in ("read_chain", "built", "writing", "verifying", "submitted", "landed"):
                time.sleep(0.33)
                progress(s, None)
            return SimpleNamespace(landed=True, root_kuri="R", commit_kuri="C", rejected=[])

    stop, taken, busy = threading.Event(), [], []     # busy: when the rival was told busy (monotonic)

    def rival():
        while not stop.is_set():
            try:
                got = prepare_window(store, W, claimant="rival", lease_seconds=TTL)
                if got.already is None:          # the holder's `.committed` is not a takeover
                    taken.append(got)
                return
            except WindowBusy:
                busy.append(time.monotonic())
            time.sleep(0.05)
    t = threading.Thread(target=rival)
    t.start()
    try:
        out = commit_window(Slow(), "BK", CID, W, store=store, signer="op", committed_at="t", prepared=prep)
    finally:
        stop.set()
        t.join(JOIN)
    assert out["done"] and out["commit_kuri"] == "C"
    assert taken == [], "a live, renewing holder's window was taken over"
    # the rival kept asking, and kept being told busy, for well past the TTL (a count of its tries was a timing
    # proxy: 18 of 20 under the nightly's load, 2026-12-21, with the holder never taken over)
    assert len(busy) >= 5 and busy[-1] - busy[0] > 2 * TTL, (len(busy), busy[-1] - busy[0] if busy else None)
    gens = [json.loads(store.get(lease_key(W, g)))["by"] for g in range(prep.lease.gen + 1)]
    assert len(gens) >= 3 and set(gens) == {"holder"}, gens


def test_THE_FULL_PATH_REPORTS_THE_SAME_STAGES_IN_THE_SAME_ORDER(tmp_path, monkeypatch):
    """A first commit (no base root) takes the full `anchor_actions` path, not the delta; the deck must
    show the same steps for it. Forced here by answering the attempt's chain read with no root."""
    lane, store, chain, window = _one_lane(tmp_path, n=2)
    real = stack_mod.Stack._anchor_state
    monkeypatch.setattr(stack_mod.Stack, "_anchor_state",
                        lambda self, cid: {**real(self, cid), "root": None})
    took_full = []
    real_full = stack_mod.Stack.anchor_actions
    monkeypatch.setattr(stack_mod.Stack, "anchor_actions",
                        lambda self, *a, **k: took_full.append(1) or real_full(self, *a, **k))
    got, hear = _heard()
    out = lane.commit(window, prepared=prepare_window(store, window, progress=hear))
    assert out["done"] and took_full == [1]
    assert [s for s, _ in got] == list(STAGES), got


def test_A_BACKGROUND_RECORDER_WRITES_EVERY_MARKER_IN_ORDER_OFF_THE_COMMITS_PATH(tmp_path):
    """`background=True`: the commit does not wait for the marker puts (a slow store is slow for the
    display only), the markers still arrive in stage order, and each carries when its stage was reached."""
    lane, store, chain, window = _one_lane(tmp_path, n=1)
    gate = threading.Event()

    class SlowMarkers:
        def __init__(self, inner):
            self.inner = inner

        def put_new(self, key, data):
            if "/.stage" in key:
                gate.wait(JOIN)
            return self.inner.put_new(key, data)

        def __getattr__(self, name):
            return getattr(self.inner, name)

    got, hear = _heard()
    rec = stage_recorder(SlowMarkers(store), window, by="me", also=hear, background=True)
    t0 = time.monotonic()
    out = lane.commit(window, prepared=prepare_window(store, window, progress=rec))
    assert out["done"] and time.monotonic() - t0 < JOIN / 2, "the commit waited for its display"
    assert [s for s, _ in got] == list(STAGES)
    assert not store.exists(stage_key(window)), "a marker was written while the store was held"
    gate.set()
    deadline = time.monotonic() + JOIN
    while not store.exists(stage_key(window, len(STAGES) - 1)) and time.monotonic() < deadline:
        time.sleep(0.02)
    stages = [json.loads(store.get(stage_key(window, g)))["stage"] for g in range(len(STAGES))]
    assert stages == list(STAGES)
    assert window_status(store, window)["stage"] == "marked"


# ---- the keeper (SL5 gate) -----------------------------------------------------------------------------

def _rival_until(store, W, TTL, stop, taken):
    while not stop.is_set():
        try:
            got = prepare_window(store, W, claimant="rival", lease_seconds=TTL, keep_alive=False)
            if got.already is None:
                taken.append(got)
            return
        except WindowBusy:
            pass
        time.sleep(0.05)


def test_A_STAGELESS_WAIT_LONGER_THAN_THE_TTL_IS_KEPT_ALIVE(tmp_path):
    """The gate's probe: a pipelined lane reports its first stages, then waits 1.5 s for the lanes before
    it (`before_submit` → `wait_turn`) with NO stage, against a 0.6 s TTL. Renewal at stages alone let a
    rival take the window; the keeper renews on its own clock, so the rival stays busy throughout."""
    store = FileSessionStore(str(tmp_path / "s"))
    W, TTL = 6_100_001, 0.6
    head = prepare_window(store, W, claimant="holder", lease_seconds=TTL)
    prep = PreparedWindow(window=W, log=SimpleNamespace(actions=[SimpleNamespace(path="/x")]),
                          claimant="holder", lease_gen=head.lease_gen, lease=head.lease)

    class Pipelined:
        def anchor_window(self, *a, progress=None, **k):
            for s in ("read_chain", "built", "writing", "verifying"):
                time.sleep(0.05)
                progress(s, None)
            time.sleep(1.5)                       # wait_turn: the lanes before this one land
            for s in ("submitted", "landed"):
                progress(s, None)
            return SimpleNamespace(landed=True, root_kuri="R", commit_kuri="C", rejected=[])

    stop, taken = threading.Event(), []
    t = threading.Thread(target=_rival_until, args=(store, W, TTL, stop, taken))
    t.start()
    try:
        out = commit_window(Pipelined(), "BK", CID, W, store=store, signer="op", committed_at="t",
                            prepared=prep)
    finally:
        stop.set()
        t.join(JOIN)
    assert out["done"]
    assert taken == [], "a live pipelined holder was taken over during its stage-less wait"
    assert not prep.lease.lost and prep.lease.gen >= 3
    # and the keeper STOPPED with the pass. The stop after a mark does not wait (a landed pass must not sit
    # behind a renewal put), so ONE renewal already past its stopped-check may still land its generation
    # after the mark: harmless, since nothing reads the lease chain of a committed window. What must not
    # happen is a keeper that goes on renewing — so allow that one, then nothing more for a whole TTL.
    from bootstrap.session_commit import _top_generation
    top = prep.lease.gen
    time.sleep(TTL / 4)
    settled = _top_generation(store, W)
    assert settled <= top + 1, f"{settled - top} generations landed after the mark; at most one may"
    time.sleep(TTL)
    assert _top_generation(store, W) == settled, "the keeper went on renewing a window already marked"


def test_THE_KEEPER_KEEPS_A_HEAD_WAITING_BESIDE_A_BUILD_AND_STOPS_ON_RELEASE(tmp_path):
    from bootstrap.session_commit import release_window
    store = FileSessionStore(str(tmp_path / "s"))
    W, TTL = 6_100_002, 0.3
    prep = prepare_window(store, W, claimant="holder", lease_seconds=TTL)
    time.sleep(1.0)                                # a lane's build, longer than the TTL
    with pytest.raises(WindowBusy):
        prepare_window(store, W, claimant="rival", lease_seconds=TTL, keep_alive=False)
    assert release_window(store, prep)
    top = prep.held_generation()
    assert json.loads(store.get(lease_key(W, top + 1))).get("released") is True
    time.sleep(2 * TTL)
    assert not store.exists(lease_key(W, top + 2)), "the keeper renewed above its own release"


def test_A_PASS_THAT_RENEWED_AND_THEN_FAILED_RELEASES_THE_GENERATION_IT_HOLDS_NOW(tmp_path):
    """Renewed g→g+1, then refused: the release goes above g+1. A release that looked at the generation
    first taken would see g+1 (its own renewal), decide the window was taken over, and release nothing —
    leaving the retry busy against its own lease for the whole TTL."""
    from content.action_log import MergeConflict
    store = FileSessionStore(str(tmp_path / "s"))
    W, TTL = 6_100_003, 0.3
    head = prepare_window(store, W, claimant="me", lease_seconds=TTL)
    prep = PreparedWindow(window=W, log=SimpleNamespace(actions=[SimpleNamespace(path="/x")]),
                          claimant="me", lease_gen=head.lease_gen, lease=head.lease)

    class RenewsThenFails:
        def anchor_window(self, *a, **k):
            deadline = time.monotonic() + JOIN
            while prep.lease.gen == prep.lease_gen and time.monotonic() < deadline:
                time.sleep(0.02)
            raise MergeConflict("two edits to /x from one base")
    with pytest.raises(MergeConflict):
        commit_window(RenewsThenFails(), "BK", CID, W, store=store, signer="op", committed_at="t",
                      prepared=prep)
    held = prep.lease.gen
    assert held > prep.lease_gen, "the keeper never renewed"
    assert json.loads(store.get(lease_key(W, held + 1))).get("released") is True
    again = prepare_window(store, W, claimant="the-retry", lease_seconds=150.0, keep_alive=False)
    assert again.lease_gen == held + 2, "the retry was not let straight in"


def test_A_RENEWAL_WHOSE_PUT_LANDED_AND_THEN_FAILED_IS_ADOPTED_NOT_LOST(tmp_path):
    """The put created g+1 and then raised (a timeout after the write). The next renewal meets its own g+1:
    it adopts it and carries on, rather than calling its own lease taken over."""
    from content.cloud_store import PreoccupiedName

    class CreatesThenRaises(FileSessionStore):
        armed = False

        def put_new(self, key, data):
            super().put_new(key, data)
            if self.armed and key.endswith(".committing.1"):
                self.armed = False
                raise TimeoutError("the write landed; the answer did not")

    store = CreatesThenRaises(str(tmp_path / "s"))
    clock = _Clock()
    W = 6_100_004
    prep = prepare_window(store, W, claimant="me", lease_seconds=3.0, now=clock, keep_alive=False)
    lease = prep.lease
    store.armed = True
    clock.advance(1.5)
    with pytest.raises(TimeoutError):
        lease.renew(store)
    assert lease.gen == 0 and store.exists(lease_key(W, 1))
    clock.advance(1.5)
    assert lease.renew(store) is True, "its own generation read as a takeover"
    assert lease.gen == 1 and not lease.lost
    clock.advance(1.5)
    assert lease.renew(store) is True and lease.gen == 2
    assert json.loads(store.get(lease_key(W, 2)))["by"] == "me"
    # somebody else's g+1 is still a loss
    store.put_new(lease_key(W, 3), json.dumps({"by": "taker", "at": "2026-09-28T00:00:00+00:00"}).encode())
    clock.advance(1.5)
    assert lease.renew(store) is False and lease.lost
    assert not store.exists(lease_key(W, 4))
    assert PreoccupiedName  # the adoption path is the PreoccupiedName branch


def test_A_SAME_CLAIMANT_RE_ENTRY_KEEPS_THE_STORED_LEASES_AGE(tmp_path):
    store = FileSessionStore(str(tmp_path / "s"))
    W = 6_100_005
    first = prepare_window(store, W, claimant="me", now=lambda: time.time() - 40, keep_alive=False)
    again = prepare_window(store, W, claimant="me", keep_alive=False)
    assert again.lease_gen == first.lease_gen
    age = time.time() - again.lease.at
    assert 39 < age < 45, f"the re-entered lease reads as {age:.1f} s old, not the stored 40"


def test_A_NEW_PASS_WRITES_ITS_STAGES_ABOVE_THE_MARKERS_ALREADY_THERE(tmp_path):
    store = FileSessionStore(str(tmp_path / "s"))
    W = 6_100_006
    for g in range(70):                            # seven-odd earlier passes' worth
        store.put_new(stage_key(W, g), json.dumps({"stage": "claimed", "by": f"p{g}"}).encode())
    rec = stage_recorder(store, W, by="new")
    rec("claimed", None)
    rec("collected", {"actions": 1})
    assert json.loads(store.get(stage_key(W, 71)))["stage"] == "collected"
    assert window_status(store, W)["by"] == "new" and window_status(store, W)["stage"] == "collected"


@pytest.mark.parametrize("full", [False, True], ids=["delta", "full"])
def test_A_RETRY_AFTER_A_LOST_COMPARE_AND_SWAP_REPORTS_ITS_STAGES_AGAIN_IN_ORDER(tmp_path, monkeypatch, full):
    from mnembook.client import ChainError
    lane, store, chain, window = _one_lane(tmp_path, n=2)
    if full:
        real_s = stack_mod.Stack._anchor_state
        monkeypatch.setattr(stack_mod.Stack, "_anchor_state",
                            lambda self, cid: {**real_s(self, cid), "root": None})
    real = stack_mod.Stack._chain_commit_root
    n = [0]

    def once(self, *a, **k):
        n[0] += 1
        if n[0] == 1:
            raise ChainError("ChannelCustodianMetadataMismatch")
        return real(self, *a, **k)
    monkeypatch.setattr(stack_mod.Stack, "_chain_commit_root", once)
    got, hear = _heard()
    out = lane.commit(window, prepared=prepare_window(store, window, progress=hear))
    assert out["done"]
    attempt = ["read_chain", "built", "writing", "verifying", "submitted"]
    assert [s for s, _ in got] == ["claimed", "collected"] + attempt + attempt + ["landed", "marked"]


# ---- the keeper, round 2 of the gate ---------------------------------------------------------------------

def _chain(store, W):
    out, g = [], 0
    while store.exists(lease_key(W, g)):
        body = json.loads(store.get(lease_key(W, g)))
        out.append((body.get("by"), bool(body.get("released"))))
        g += 1
    return out


def test_A_FAILING_RENEWAL_BACKS_OFF_AND_SAYS_SO_ONCE(tmp_path, caplog):
    """Every renewal put fails (a full disk, say). The keeper retries four times per TTL/3 — not in a
    10 ms loop (the gate measured 72 tries a second), and not once a tick either, which would let a fault
    that clears in time still lose the lease. TTL 1.2 s: due at 0.4 s, then a try every 0.1 s, so about
    ten tries in the 1.4 s watched. It fails in EITHER direction. And it warns once, not per try."""
    import logging

    class DiskFull(FileSessionStore):
        attempts = 0

        def put_new(self, key, data):
            if ".committing." in key:
                DiskFull.attempts += 1
                raise OSError(28, "No space left on device")
            return super().put_new(key, data)

    caplog.set_level(logging.WARNING, logger="session_commit")
    store = DiskFull(str(tmp_path / "s"))
    t0 = time.monotonic()
    prep = prepare_window(store, 6_200_001, claimant="me", lease_seconds=1.2)
    time.sleep(1.4)
    n = DiskFull.attempts
    elapsed = time.monotonic() - t0
    prep.lease.stop()
    # Bounded by the time that actually passed, not the time asked for: under load `sleep` overshoots
    # and a correct keeper earns more tries. First try due at 0.4 s, then one per 0.1 s (+2 slack).
    # A 10 ms loop is ~100; once per tick (0.4 s) is 3, below the floor.
    ceiling = 3 + max(0.0, elapsed - 0.4) / 0.1
    assert 5 <= n <= ceiling, (
        f"{n} renewal attempts in {elapsed:.2f} s; the backoff allows at most {ceiling:.0f}")
    warned = [r for r in caplog.records if "lease renewal by me failed" in r.getMessage()]
    assert len(warned) == 1, [r.getMessage() for r in warned]
    assert "No space left" in warned[0].getMessage()


def test_A_FAILURE_THAT_CLEARS_IS_RENEWED_BEFORE_THE_LEASE_GOES_STALE(tmp_path):
    class Blip(FileSessionStore):
        down = True

        def put_new(self, key, data):
            if ".committing." in key and Blip.down:
                raise OSError("a blip")
            return super().put_new(key, data)

    store = Blip(str(tmp_path / "s"))
    W, TTL = 6_200_002, 1.2
    prep = prepare_window(store, W, claimant="me", lease_seconds=TTL)
    time.sleep(0.6)                       # due at 0.4 s: two tries have failed
    Blip.down = False
    time.sleep(0.3)
    try:
        assert prep.lease.gen >= 1, "the keeper did not renew once the fault cleared"
        with pytest.raises(WindowBusy):
            prepare_window(store, W, claimant="rival", lease_seconds=TTL, keep_alive=False)
    finally:
        prep.lease.stop()


def test_AFTER_A_MARK_THE_PASS_DOES_NOT_WAIT_FOR_AN_IN_FLIGHT_RENEWAL(tmp_path):
    """The gate's probe: a renewal put takes 2 s and is in flight when the anchor lands at 0.35 s. The
    pass is done at the mark; it returned after 2.21 s, sitting behind the put. It must return at once."""
    class SlowRenew(FileSessionStore):
        def put_new(self, key, data):
            if key.endswith(".committing.1"):
                time.sleep(2.0)
            return super().put_new(key, data)

    store = SlowRenew(str(tmp_path / "s"))
    W = 6_200_003
    head = prepare_window(store, W, claimant="me", lease_seconds=0.6)      # renewal due at 0.2 s
    prep = PreparedWindow(window=W, log=SimpleNamespace(actions=[SimpleNamespace(path="/x")]),
                          claimant="me", lease_gen=head.lease_gen, lease=head.lease)

    class Fast:
        def anchor_window(self, *a, **k):
            time.sleep(0.35)
            return SimpleNamespace(landed=True, root_kuri="R", commit_kuri="C", rejected=[])
    t0 = time.monotonic()
    out = commit_window(Fast(), "BK", CID, W, store=store, signer="op", committed_at="t", prepared=prep)
    took = time.monotonic() - t0
    assert out["done"]
    assert took < 1.2, f"commit_window took {took:.2f} s: it waited for the renewal put"


def test_A_RELEASE_DURING_AN_IN_FLIGHT_RENEWAL_WAITS_FOR_IT_AND_RELEASES_ABOVE_IT(tmp_path):
    """The race the keeper's lock exists for. Without `release_window` stopping the keeper — or with a
    `stop` that does not take the lock — the release reads g, writes g+1 released, and the renewal then
    meets it: the chain says `me, me+released`, the renewal is lost, and nothing was released above it."""
    inflight = threading.Event()

    class SlowRenew(FileSessionStore):
        def put_new(self, key, data):
            if key.endswith(".committing.1") and b"released" not in data:
                inflight.set()
                time.sleep(0.5)
            return super().put_new(key, data)

    from bootstrap.session_commit import release_window
    store = SlowRenew(str(tmp_path / "s"))
    W = 6_200_004
    prep = prepare_window(store, W, claimant="me", lease_seconds=0.3)
    assert inflight.wait(JOIN), "the keeper never renewed"
    assert release_window(store, prep) is True
    assert _chain(store, W) == [("me", False), ("me", False), ("me", True)], _chain(store, W)


def test_THE_KEEPERS_CAP_ENDS_ITS_RENEWALS_AND_SAYS_SO(tmp_path, caplog):
    import logging
    caplog.set_level(logging.WARNING, logger="session_commit")
    store = FileSessionStore(str(tmp_path / "s"))
    W = 6_200_005
    prep = prepare_window(store, W, claimant="me", lease_seconds=0.3, keep_alive=False)
    prep.lease.keep(store, max_seconds=0.5)
    time.sleep(0.8)
    at_cap = prep.lease.gen
    time.sleep(0.5)
    try:
        assert at_cap >= 2, "the keeper did not renew before its cap"
        assert prep.lease.gen == at_cap, "the keeper renewed past its cap"
        assert any("reached its" in r.getMessage() and "cap" in r.getMessage() for r in caplog.records)
    finally:
        prep.lease.stop()


def test_THE_CAP_IS_DERIVED_FROM_THE_WAITS_A_LIVE_PASS_CAN_MAKE():
    """One `anchor_state` wait and a `wait_turn` per anchor attempt, plus a TTL: two sequential 600 s
    waits (the gate's case) are well inside it."""
    from bootstrap.session_commit import (COMMIT_LEASE_SECONDS, PIPELINE_WAIT_SECONDS, PipelineStage,
                                          keeper_max_seconds)
    from bootstrap.stack import ANCHOR_MAX_ATTEMPTS
    assert keeper_max_seconds() == (PIPELINE_WAIT_SECONDS * (1 + ANCHOR_MAX_ATTEMPTS)
                                    + COMMIT_LEASE_SECONDS)
    assert keeper_max_seconds() > 2 * PIPELINE_WAIT_SECONDS
    assert PipelineStage()._timeout == PIPELINE_WAIT_SECONDS
    import inspect
    assert inspect.signature(stack_mod.Stack.anchor_window).parameters["max_attempts"].default \
        == ANCHOR_MAX_ATTEMPTS
