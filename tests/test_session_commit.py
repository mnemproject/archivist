"""W3 e2e (docs/app-session-write-pattern.md §6–§7): the task-fired committer over the real anchor
machinery (MetariumFake: CAS + commit lock + arikuris). The §12 test matrix rows exercised here:
committer idempotence (re-fire no-ops on the sentinel; re-run converges to the same root),
duplicate-committer convergence, the crash rows (after CAS before MARK; mid-window re-drive),
rebase-replay onto a moved root (a concurrent foreign anchor), and the empty window."""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))

from _metarium_fake import MetariumFake  # noqa: E402

from bootstrap.plan import default_config  # noqa: E402
from bootstrap.session_commit import commit_window  # noqa: E402
from bootstrap.stack import build_stack  # noqa: E402
from content.app_session import (InMemorySessionStore, InMemoryTaskClient,  # noqa: E402
                                 build_session_action, committed_key, record_and_schedule)
from content.crypto import generate_key  # noqa: E402

KEY = generate_key()
CID = 1
W = 42


def _world(tmp_path):
    chain = MetariumFake()
    cfg = default_config("local", storage_dir=str(tmp_path / "shared-store"),
                         index_db_path=str(tmp_path / "i.db"), inventory_channel_id=CID)
    stack = build_stack(cfg, chain_client=chain, content_key=KEY)
    chain.actants[CID], chain.arikuris[CID], chain.locked_by[CID] = {"A0"}, set(), None
    store, tasks = InMemorySessionStore(), InMemoryTaskClient()
    return chain, stack, store, tasks


def _record(stack, store, tasks, author, n, *, window=W):
    session = stack.action_session("BK", CID)
    rec = build_session_action(session, author=author, path=f"/checkins/{author}/{n}.json",
                               data=json.dumps({"by": author, "n": n}).encode(),
                               recorded_at=f"t{n}")
    record_and_schedule(store, tasks, book_uuid="BK", window=window, action_id=f"{author}{n}",
                        record=rec, commit_url="https://app/commit-window")


def test_burst_of_parallel_actions_lands_as_one_anchor(tmp_path):
    chain, stack, store, tasks = _world(tmp_path)
    for i, author in enumerate(("alice", "bob", "carol")):     # N parallel check-ins, one window
        _record(stack, store, tasks, author, i)
    assert len(tasks.tasks) == 1                                # ONE named trigger for the window
    out = commit_window(stack, "BK", CID, W, store=store, signer="A0", committed_at="t9")
    assert out["done"] and out["actions"] == 3
    assert chain.custodian_metadata[CID] == out["root"]         # one CAS for the whole burst
    assert len(chain.cas_history[CID]) == 1
    for author in ("alice", "bob", "carol"):                    # every actor's record reachable
        assert stack.retrieve("BK", f"/checkins/{author}/{0 if author=='alice' else 1 if author=='bob' else 2}.json",
                              CID, key=KEY)


def test_refire_noops_on_the_sentinel_and_redrive_converges(tmp_path):
    chain, stack, store, tasks = _world(tmp_path)
    _record(stack, store, tasks, "alice", 1)
    out1 = commit_window(stack, "BK", CID, W, store=store, signer="A0", committed_at="t9")
    out2 = commit_window(stack, "BK", CID, W, store=store, signer="A0", committed_at="t9")
    assert out2["already"] and out2["root"] == out1["root"]     # sentinel: re-fire is a no-op
    assert len(chain.cas_history[CID]) == 1                     # no double anchor


def test_crash_after_cas_before_mark_recovers(tmp_path):
    """§7 row 'after CAS, before MARK': the re-drive replays onto the new root, finds nothing to do,
    and marks — no second anchor, same root.

    The crashed pass still holds its `.committing` lease (SL3), so a re-drive inside the TTL is told
    busy and one after it takes the lease over."""
    import time
    from datetime import datetime, timezone

    from bootstrap.session_commit import COMMIT_LEASE_SECONDS, WindowBusy
    from content.app_session import committing_key
    chain, stack, store, tasks = _world(tmp_path)
    _record(stack, store, tasks, "alice", 1)
    out1 = commit_window(stack, "BK", CID, W, store=store, signer="A0", committed_at="t9")
    store._objs.pop(committed_key(W))                           # simulate the crash: mark lost
    with pytest.raises(WindowBusy):                             # the dead pass's lease is still fresh
        commit_window(stack, "BK", CID, W, store=store, signer="A0", committed_at="t9")
    lease = json.loads(store._objs[committing_key(W)])          # …until the TTL has passed
    lease["at"] = datetime.fromtimestamp(time.time() - COMMIT_LEASE_SECONDS - 1, tz=timezone.utc).isoformat()
    store._objs[committing_key(W)] = json.dumps(lease).encode()
    out2 = commit_window(stack, "BK", CID, W, store=store, signer="A0", committed_at="t9")
    assert out2["done"] and out2["root"] == out1["root"]
    assert len(chain.cas_history[CID]) == 1                     # converged, not re-anchored
    assert store.exists(committed_key(W))                       # the sentinel is back


def test_committer_rebases_over_a_concurrent_foreign_anchor(tmp_path):
    chain, stack, store, tasks = _world(tmp_path)
    _record(stack, store, tasks, "alice", 1)
    # a foreign writer anchors the SAME book between the window close and the commit
    stack.commit("BK", "/foreign/f.txt", b"landed first", CID, key=KEY, signer="A0", committed_at="t8")
    out = commit_window(stack, "BK", CID, W, store=store, signer="A0", committed_at="t9")
    assert out["done"]
    assert stack.retrieve("BK", "/foreign/f.txt", CID, key=KEY) == b"landed first"   # composed
    assert stack.retrieve("BK", "/checkins/alice/1.json", CID, key=KEY)


def test_empty_window_marks_without_anchoring(tmp_path):
    chain, stack, store, tasks = _world(tmp_path)
    out = commit_window(stack, "BK", CID, W, store=store, signer="A0", committed_at="t9")
    assert out["done"] and out["empty"] and out["actions"] == 0
    assert chain.cas_history.get(CID, []) == []                 # nothing anchored
    assert store.exists(committed_key(W))                       # but the sweep is recorded


def test_windows_are_independent_sessions(tmp_path):
    chain, stack, store, tasks = _world(tmp_path)
    _record(stack, store, tasks, "alice", 1, window=W)
    _record(stack, store, tasks, "alice", 2, window=W + 1)      # the next window's action
    assert len(tasks.tasks) == 2                                # one named trigger PER window
    out1 = commit_window(stack, "BK", CID, W, store=store, signer="A0", committed_at="t9")
    assert out1["actions"] == 1                                 # only the window's own actions
    out2 = commit_window(stack, "BK", CID, W + 1, store=store, signer="A0", committed_at="t9")
    assert out2["actions"] == 1
    assert len(chain.cas_history[CID]) == 2                     # one anchor per active window
