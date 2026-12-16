"""`.committing` is a LEASE (docs/oar-store-lane-and-timeline-plan.md, SL3).

Production 2026-09-28: the claim was advisory — `prepare_window` swallowed `PreoccupiedName` — so a Cloud Task
committer and an inline Store flush anchored the same window on one instance. The claim now holds
`{by, at}`: a fresh lease held by somebody else is `WindowBusy`, a stale one is taken over (through a new
create-only generation, since no session store can replace an object conditionally), a pass may re-enter
its own lease, and a pass that fails gives its lease back.

What these pin: two concurrent committers give exactly one anchor; a crashed claimant's lease is taken over
after the TTL; a same-claimant re-entry proceeds; the old advisory `{}` is stale; a failed commit releases
only a lease it still holds; and a racing takeover has exactly one winner."""
import json
import os
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.dirname(__file__))

from test_kilai_window import CID, _Clock, _origin, _shallow  # noqa: E402

import bootstrap.stack as stack_mod  # noqa: E402
from bootstrap.kilai_window import KilaiWindow  # noqa: E402
from bootstrap.session_commit import (  # noqa: E402
    COMMIT_LEASE_SECONDS, WindowBusy, lease_key, prepare_window, release_window,
)
from content.app_session import (  # noqa: E402
    WINDOW_SECONDS, FileSessionStore, InMemoryTaskClient, committed_key, committing_key, window_id,
)

JOIN = 10.0     # every wait in this file is bounded: a hang is a failure, never a stuck suite


def _two_committers(tmp_path):
    """One origin, two lanes (two instances) over ONE real file session store, three actions in a closed
    window. Either lane can commit that window — which is exactly the duplicate this lease is for."""
    origin_s, chain = _origin(tmp_path)
    store = FileSessionStore(str(tmp_path / "sessions"))
    clock = _Clock()
    lanes = []
    for name in ("a", "b"):
        (tmp_path / name).mkdir()
        lanes.append(KilaiWindow(_shallow(tmp_path / name, origin_s, chain), store=store, signer="op",
                                 now=clock, tasks=InMemoryTaskClient()))
    for i in range(3):
        lanes[0].record_add(f"/docs/p-{i}.txt", f"p{i}".encode())
    window = window_id(clock())
    clock.advance(WINDOW_SECONDS)
    return lanes, store, chain, window


def _cas(chain):
    return len(chain.cas_history.get(CID, []))


def test_TWO_CONCURRENT_COMMITTERS_ON_ONE_WINDOW_GIVE_EXACTLY_ONE_ANCHOR(tmp_path, monkeypatch):
    """The 2026-09-28 race, reproduced: committer A is INSIDE its anchor (held there) when committer B arrives
    for the same window. B must be told busy without anchoring; A lands; one anchor reaches the chain."""
    (a, b), store, chain, window = _two_committers(tmp_path)
    before = _cas(chain)
    real = stack_mod.Stack.anchor_window
    calls, entered, release = [], threading.Event(), threading.Event()

    def held(self, *args, **kw):
        calls.append(threading.current_thread().name)
        entered.set()
        release.wait(JOIN)
        return real(self, *args, **kw)

    monkeypatch.setattr(stack_mod.Stack, "anchor_window", held)
    out: dict = {}

    def run(name, lane):
        try:
            out[name] = lane.commit(window)
        except Exception as e:  # noqa: BLE001 — the outcome is what is asserted
            out[name] = e

    ta = threading.Thread(target=run, args=("a", a), name="a")
    ta.start()
    assert entered.wait(JOIN), "committer A never reached its anchor"
    tb = threading.Thread(target=run, args=("b", b), name="b")
    tb.start()
    tb.join(5.0)                              # B must answer while A still holds the window
    release.set()
    ta.join(JOIN)
    tb.join(JOIN)
    assert not ta.is_alive() and not tb.is_alive()

    assert calls == ["a"], f"the window was anchored by {calls} — a fresh foreign lease was taken"
    assert isinstance(out["b"], WindowBusy), out["b"]
    assert out["a"]["done"] and out["a"]["actions"] == 3, out["a"]
    assert _cas(chain) == before + 1, "exactly one anchor reaches the chain"
    assert chain.custodian_metadata[CID] == out["a"]["root"]
    # B's retry, once A is done, is the `.committed` no-op
    again = b.commit(window)
    assert again["already"] and again["root"] == out["a"]["root"]
    assert calls == ["a"]


def test_A_RACING_CLAIM_HAS_EXACTLY_ONE_WINNER_FRESH_AND_ON_TAKEOVER(tmp_path):
    """Eight committers released at once against one window — first on an unclaimed window, then on one whose
    lease is stale. Each time exactly one holds the lease and the other seven are busy: the create-only put of
    the next generation is the whole arbiter."""
    store = FileSessionStore(str(tmp_path / "s"))
    t0 = time.time()

    def race(window, start_gen):
        barrier = threading.Barrier(8)
        got = [None] * 8

        def one(i):
            barrier.wait(JOIN)
            try:
                got[i] = prepare_window(store, window, claimant=f"c{i}")
            except WindowBusy as e:
                got[i] = e
        threads = [threading.Thread(target=one, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(JOIN)
        winners = [g for g in got if not isinstance(g, WindowBusy)]
        assert len(winners) == 1, got
        assert sum(isinstance(g, WindowBusy) for g in got) == 7, got
        assert winners[0].lease_gen == start_gen
        lease = json.loads(store.get(lease_key(window, start_gen)))
        assert lease["by"] == winners[0].claimant

    race(5_000_001, 0)                                     # nobody had it: generation 0, `.committing`
    stale = 5_000_002
    store.put_new(committing_key(stale), json.dumps(
        {"by": "dead", "at": _iso(t0 - COMMIT_LEASE_SECONDS - 5)}).encode())
    race(stale, 1)                                         # a takeover: generation 1, one taker only


def _iso(t):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(t, tz=timezone.utc).isoformat()


def test_A_CRASHED_CLAIMANTS_LEASE_IS_TAKEN_OVER_AFTER_THE_TTL(tmp_path):
    """A claimant that died holding the lease blocks the window only until the lease is stale: inside the TTL
    another committer is busy, after it the window anchors — `.committing` still at its key throughout."""
    (a, _b), store, chain, window = _two_committers(tmp_path)
    before = _cas(chain)
    prepare_window(store, window, claimant="crashed", now=lambda: time.time() - 10)
    with pytest.raises(WindowBusy):
        a.commit(window)
    assert _cas(chain) == before and not store.exists(committed_key(window))

    # TIME PASSES: the same lease, now older than the TTL (aged in place — nothing else touches it)
    with open(store._p(committing_key(window)), "w") as fh:
        fh.write(json.dumps({"by": "crashed", "at": _iso(time.time() - COMMIT_LEASE_SECONDS - 1)}))
    done = a.commit(window)
    assert done["done"] and done["actions"] == 3, done
    assert _cas(chain) == before + 1
    assert store.exists(committing_key(window)), "the writer's check key must stay"
    assert json.loads(store.get(lease_key(window, 1)))["by"] != "crashed"


def test_THE_SAME_CLAIMANT_RE_ENTERS_ITS_OWN_LEASE(tmp_path):
    store = FileSessionStore(str(tmp_path / "s"))
    first = prepare_window(store, 7_000_001, claimant="me")
    again = prepare_window(store, 7_000_001, claimant="me")
    assert first.lease_gen == again.lease_gen == 0
    assert not store.exists(lease_key(7_000_001, 1)), "a re-entry wrote a new generation"
    with pytest.raises(WindowBusy):
        prepare_window(store, 7_000_001, claimant="somebody-else")


def test_THE_OLD_ADVISORY_CLAIM_IS_STALE(tmp_path):
    """Before the lease, `.committing` held the bytes `{}`. A leftover one has no `at`, so it is stale at once —
    an advisory claim from an old revision must never hold a window forever."""
    (a, _b), store, chain, window = _two_committers(tmp_path)
    store.put_new(committing_key(window), b"{}")
    before = _cas(chain)
    done = a.commit(window)
    assert done["done"] and done["actions"] == 3
    assert _cas(chain) == before + 1


def test_A_FAILED_COMMIT_RELEASES_ITS_LEASE(tmp_path, monkeypatch):
    """A pass that fails after taking the lease gives it back, so its retry — or anybody's — runs now rather than
    after the TTL. `.committing` itself stays: a writer still re-records out of a window a committer began."""
    (a, b), store, chain, window = _two_committers(tmp_path)
    real = stack_mod.Stack.anchor_window

    def boom(self, *args, **kw):
        raise RuntimeError("the chain was unreachable")
    monkeypatch.setattr(stack_mod.Stack, "anchor_window", boom)
    with pytest.raises(RuntimeError, match="unreachable"):
        a.commit(window)
    assert store.exists(committing_key(window))
    assert json.loads(store.get(lease_key(window, 1))).get("released") is True
    assert not store.exists(committed_key(window))

    monkeypatch.setattr(stack_mod.Stack, "anchor_window", real)
    done = b.commit(window)                                # not busy: the failed pass let go
    assert done["done"] and done["actions"] == 3, done


def test_A_RELEASE_NEVER_GIVES_BACK_A_LEASE_SOMEBODY_ELSE_TOOK(tmp_path):
    store = FileSessionStore(str(tmp_path / "s"))
    mine = prepare_window(store, 8_000_001, claimant="slow", now=lambda: time.time() - COMMIT_LEASE_SECONDS - 1)
    theirs = prepare_window(store, 8_000_001, claimant="taker")      # took over the stale lease
    assert theirs.lease_gen == 1
    assert release_window(store, mine) is False
    assert not store.exists(lease_key(8_000_001, 2))
    with pytest.raises(WindowBusy):
        prepare_window(store, 8_000_001, claimant="third")


def test_A_SWEEP_REPORTS_A_BUSY_WINDOW_AS_BUSY_AND_LEAVES_IT_DUE(tmp_path):
    (a, _b), store, chain, window = _two_committers(tmp_path)
    prepare_window(store, window, claimant="the-task")
    rows = a.commit_due()
    assert [(r["window"], r["done"], r.get("busy")) for r in rows] == [(window, False, True)], rows
    assert window in a.due(), "a busy window must stay owed"


def test_THE_FILE_STORE_NEVER_SHOWS_A_NAME_WITHOUT_ITS_BYTES(tmp_path):
    """The defect the racing-claim test found: `O_EXCL` then `write` made a name visible EMPTY, and a reader in
    that gap read a lease as `{}` (stale) and took it over. Writers race one key with different bytes while
    readers poll it: every read is one writer's complete body, exactly one writer wins, no temp file is left
    and none is ever listed. Repeated over many keys, because the gap is microseconds wide."""
    from content.cloud_store import PreoccupiedName
    store = FileSessionStore(str(tmp_path / "s"))
    bodies = [json.dumps({"by": f"w{i}", "pad": "x" * 65536}).encode() for i in range(6)]
    torn = []
    for n in range(40):
        key = committing_key(n)
        won, stop = [], threading.Event()

        def reader():
            while not stop.is_set():
                try:
                    got = store.get(key)
                except FileNotFoundError:
                    continue
                if got not in bodies:
                    torn.append((n, len(got)))

        def writer(i):
            try:
                store.put_new(key, bodies[i])
                won.append(i)
            except PreoccupiedName:
                pass

        rs = [threading.Thread(target=reader) for _ in range(2)]
        for r in rs:
            r.start()
        ws = [threading.Thread(target=writer, args=(i,)) for i in range(6)]
        for t in ws:
            t.start()
        for t in ws:
            t.join(JOIN)
        stop.set()
        for r in rs:
            r.join(JOIN)
        assert len(won) == 1, (n, won)
    assert not torn, f"a reader saw a name before (or without) its bytes: {torn[:5]}"
    assert store.list_keys("sessions/") == sorted(committing_key(n) for n in range(40))
    assert os.listdir(tmp_path / "s" / ".tmp") == []
    assert oct(os.stat(store._p(committing_key(1))).st_mode & 0o777) == "0o600"


def _stale_lease(store, window, by="slow"):
    store.put_new(committing_key(window), json.dumps(
        {"by": by, "at": _iso(time.time() - COMMIT_LEASE_SECONDS - 5)}).encode())


def test_A_TAKER_WHOSE_SLOW_HOLDER_MARKED_COMMITTED_MEANWHILE_NO_OPS(tmp_path):
    """The takeover's own race: the holder was only slow, and marks `.committed` after the taker's first
    sentinel check but before the taker's lease lands. The taker must no-op on the sentinel, never replay."""
    from bootstrap.session_commit import commit_window

    class MarksOnTheLeasePut(FileSessionStore):
        def put_new(self, key, data):
            if key == lease_key(W1, 1) and not self.exists(committed_key(W1)):
                super().put_new(committed_key(W1), json.dumps(
                    {"root": "R-by-the-slow-holder", "commit_kuri": None, "actions": 3}).encode())
            return super().put_new(key, data)

    W1 = 9_000_001
    store = MarksOnTheLeasePut(str(tmp_path / "s"))
    _stale_lease(store, W1)

    class NoAnchor:
        def anchor_window(self, *a, **k):
            pytest.fail("a window its holder had already committed was anchored again")
    out = commit_window(NoAnchor(), "BK", CID, W1, store=store, signer="op", committed_at="t")
    assert out == {"done": True, "already": True, "root": "R-by-the-slow-holder", "actions": 3}


def test_A_STORE_ERROR_WHILE_RELEASING_NEVER_REPLACES_THE_COMMITS_OWN_FAILURE(tmp_path):
    """The release after a failed commit reads the store; if the store fails there too, the exception that
    reaches the task queue must still be the commit's own (here a merge conflict), not the store's."""
    from types import SimpleNamespace

    from bootstrap.session_commit import PreparedWindow, commit_window
    from content.action_log import MergeConflict

    failed = []

    class BreaksAfterTheFailure(FileSessionStore):
        def exists(self, key):
            if failed:
                raise OSError("the session store went away")
            return super().exists(key)

        def get(self, key):
            if failed:
                raise OSError("the session store went away")
            return super().get(key)

    store = BreaksAfterTheFailure(str(tmp_path / "s"))
    prep = prepare_window(store, 9_000_002, claimant="me")
    prep = PreparedWindow(window=prep.window, log=SimpleNamespace(actions=[object()]),
                          claimant=prep.claimant, lease_gen=prep.lease_gen)

    class Conflicts:
        def anchor_window(self, *a, **k):
            failed.append(1)
            raise MergeConflict("two edits to /x from one base")
    with pytest.raises(MergeConflict, match="two edits"):
        commit_window(Conflicts(), "BK", CID, 9_000_002, store=store, signer="op", committed_at="t",
                      prepared=prep)


def test_A_RELEASE_RACING_A_TAKEOVER_LEAVES_THE_TAKER_HOLDING_IT(tmp_path):
    """A slow holder fails and releases just as a taker takes its stale lease over. Both want generation 1;
    the create-only put gives it to exactly one. Here the taker lands first: the release is refused, the
    taker holds the window, and nobody else can take it."""
    W2 = 9_000_003

    class TakerSneaksIn(FileSessionStore):
        def put_new(self, key, data):
            if key == lease_key(W2, 1) and b"released" in data and not self.exists(key):
                self.taken = prepare_window(self, W2, claimant="taker")   # lands generation 1 first
            return super().put_new(key, data)

    store = TakerSneaksIn(str(tmp_path / "s"))
    _stale_lease(store, W2)
    from bootstrap.session_commit import PreparedWindow
    holder = PreparedWindow(window=W2, log=None, claimant="slow", lease_gen=0)
    assert release_window(store, holder) is False, "the release won a generation the taker holds"
    assert store.taken.lease_gen == 1
    assert json.loads(store.get(lease_key(W2, 1))) ["by"] == "taker"
    assert not store.exists(lease_key(W2, 2))
    with pytest.raises(WindowBusy):
        prepare_window(store, W2, claimant="third")


def test_THE_FILE_STORE_REAPS_A_DEAD_WRITERS_TEMP_FILES_AND_NEVER_FAILS_ON_IT(tmp_path, monkeypatch):
    store = FileSessionStore(str(tmp_path / "s"))
    store.put_new("sessions/s1/a.action", b"a")
    tmp_dir = tmp_path / "s" / ".tmp"
    old, fresh = tmp_dir / "dead.tmp", tmp_dir / "alive.tmp"
    old.write_bytes(b"x")
    fresh.write_bytes(b"y")
    hour_ago = time.time() - FileSessionStore.TEMP_REAP_SECONDS - 60
    os.utime(old, (hour_ago, hour_ago))
    store.put_new("sessions/s1/b.action", b"b")
    assert sorted(os.listdir(tmp_dir)) == ["alive.tmp"], "an hour-old temp file was not reaped"

    def broken(*_a, **_k):
        raise PermissionError("cannot list .tmp")
    monkeypatch.setattr(os, "scandir", broken)
    store.put_new("sessions/s1/c.action", b"c")             # reaping fails; the write does not
    assert store.get("sessions/s1/c.action") == b"c"
