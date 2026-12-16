"""The continuous sync worker: keep storage nodes converged via sync_tree, skipping when the dest already
holds the root (the content-addressed watermark). O(1) when unchanged, O(delta) when changed."""
from bootstrap.replicator import Replicator, SyncTarget
from content.cascade import Leaf, cascade
from content.store import ContentStore, LocalDirBackend


class FakeChain:
    """channel_custodian_metadata(channel_id) -> the current root (settable per channel)."""

    def __init__(self):
        self.roots: dict[int, str] = {}

    def channel_custodian_metadata(self, channel_id):
        return self.roots.get(channel_id)


def _store(tmp_path, name):
    return ContentStore(LocalDirBackend(tmp_path / name))


def _file_version(src, leaves):
    entries = [Leaf(path=p, kuri=src.put(d), ytype="/ytypes/document/", size=len(d)) for p, d in leaves]
    return cascade(entries, src).root_kuri


def test_sync_once_converges_then_skips_when_unchanged(tmp_path):
    chain = FakeChain()
    src, dest = _store(tmp_path, "src"), _store(tmp_path, "dest")
    root = _file_version(src, [("/a.txt", b"aaa"), ("/docs/b.txt", b"bbb")])
    chain.roots[7] = root
    rep = Replicator(chain, [SyncTarget("BK", 7, src, dest)])

    [out] = rep.sync_once()
    assert not out.skipped and out.report.copied > 0 and out.root == root
    assert dest.has(root)                                   # converged

    [again] = rep.sync_once()
    assert again.skipped and again.report is None           # dest has the root => skipped (O(1) watermark)


def test_sync_once_is_incremental_after_a_change(tmp_path):
    chain = FakeChain()
    src, dest = _store(tmp_path, "src"), _store(tmp_path, "dest")
    chain.roots[7] = _file_version(src, [("/a/1.txt", b"a1"), ("/b/2.txt", b"b2")])
    rep = Replicator(chain, [SyncTarget("BK", 7, src, dest)])
    rep.sync_once()                                         # initial full sync

    # change one leaf under /a -> a new root; the dest must catch up touching only the delta
    chain.roots[7] = _file_version(src, [("/a/1.txt", b"a1-EDITED"), ("/b/2.txt", b"b2")])
    [out] = rep.sync_once()
    assert not out.skipped and out.report.pruned >= 1       # /b subtree pruned (unchanged)
    assert dest.has(chain.roots[7])                         # converged to the new root


def test_the_converger_asks_for_the_serial_walk_explicitly(tmp_path, monkeypatch):
    """`sync_tree`'s default is now a worker pool. This worker must NOT take it: it runs every cycle over
    every target to converge a delta and holds no prior root to decide with, so the parallel coordinator
    would plan (and read from `src`) the whole tree each cycle — an O(delta) converger turned O(total).
    The serial ask is deliberate, and an accidental removal of it must fail here, not in production."""
    from bootstrap import replicator as R
    seen = []
    real = R.sync_tree

    def _wrapped(*a, **kw):
        seen.append(kw["concurrency"] if "concurrency" in kw else "<omitted>")
        return real(*a, **kw)
    monkeypatch.setattr(R, "sync_tree", _wrapped)

    chain = FakeChain()
    src, dest = _store(tmp_path, "src"), _store(tmp_path, "dest")
    chain.roots[7] = _file_version(src, [("/a.txt", b"aaa")])
    [out] = Replicator(chain, [SyncTarget("BK", 7, src, dest)]).sync_once()

    assert not out.skipped and dest.has(chain.roots[7])
    assert seen == [1], f"the converger must ask for the serial walk explicitly, got {seen}"


def test_skips_a_book_with_nothing_filed(tmp_path):
    chain = FakeChain()  # channel 9 has no root
    src, dest = _store(tmp_path, "src"), _store(tmp_path, "dest")
    [out] = Replicator(chain, [SyncTarget("BK", 9, src, dest)]).sync_once()
    assert out.skipped and out.root is None


def test_run_forever_loops_until_should_stop(tmp_path):
    chain = FakeChain()
    src, dest = _store(tmp_path, "src"), _store(tmp_path, "dest")
    chain.roots[7] = _file_version(src, [("/a.txt", b"aaa")])
    rep = Replicator(chain, [SyncTarget("BK", 7, src, dest)])
    state = {"n": 0}

    def should_stop():
        return state["n"] >= 3

    def sleep(_):
        state["n"] += 1

    cycles = rep.run_forever(0.0, sleep=sleep, should_stop=should_stop)
    assert cycles == 3 and dest.has(chain.roots[7])


def test_a_failing_target_is_isolated(tmp_path):
    chain = FakeChain()
    good_src, good_dest = _store(tmp_path, "gs"), _store(tmp_path, "gd")
    chain.roots[7] = _file_version(good_src, [("/a.txt", b"aaa")])
    chain.roots[8] = "blake3://" + "9" * 64            # a root whose blobs the (empty) src lacks -> sync_tree raises

    bad_src, bad_dest = _store(tmp_path, "bs"), _store(tmp_path, "bd")
    rep = Replicator(chain, [SyncTarget("BAD", 8, bad_src, bad_dest), SyncTarget("BK", 7, good_src, good_dest)])
    outs = rep.sync_once()
    assert {o.book_uuid: o.skipped for o in outs}["BAD"] is True   # bad target isolated
    assert good_dest.has(chain.roots[7])                            # the good target still converged
