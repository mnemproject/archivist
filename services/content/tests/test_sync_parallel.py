"""`sync_tree(concurrency>1)` — the bounded-CONCURRENCY transfer that makes a node-less operator's push
into a NON-GCS origin (the media gateway) fast: distinct blobs transfer through a worker pool instead of one
authorize-write + PUT round-trip at a time. These tests pin the INVARIANTS the parallelism must preserve —
bottom-up ordering (a present node implies a present subtree, so the crash/resume prune stays valid),
content-awareness, DAG dedup, the `done_subtrees` frontier, fail-loud abort — and that the final closure is
behaviour-identical to the serial path, while proving real concurrency actually happens."""
import threading
import time

import pytest

from content.cascade import Leaf, cascade
from content.leaf import build_document_leaf
from content.replicate import (SyncReport, _as_yobj, _folder_child_kuris, _native_content_kuri,
                                _vcs_tree_kuri, sync_tree, tree_closure, verify_present)
from content.store import ContentError, ContentStore, LocalDirBackend
from content.tree import canonical_json

BK = "BK-parallel"


def _store(tmp_path, name):
    return ContentStore(LocalDirBackend(tmp_path / name))


def _content_book(store, files):
    """A realistic content book: each file is a sealed BLOB (bytes) + a `document` leaf yObj whose
    `source.ypath` points at it, cascaded into a nested folder tree. Returns (root, blob_kuris, leaf_kuris)."""
    entries, blobs, leaves = [], [], []
    for path, data in files:
        ck = store.put(data)
        leaf = build_document_leaf(BK, ck, mime_type="application/octet-stream", native_path=path)
        lk = store.put(canonical_json(leaf).encode("utf-8"))
        entries.append(Leaf(path=path, kuri=lk, ytype="/ytypes/document/", size=len(data)))
        blobs.append(ck)
        leaves.append(lk)
    return cascade(entries, store).root_kuri, blobs, leaves


def _files(n, *, prefix=b"blob-"):
    """n files spread across a few nested folders (so parallelism spans folders + the invariant covers
    nesting), each with DISTINCT bytes."""
    folders = ["/src", "/src/pkg", "/docs", "/"]
    return [(f"{folders[i % len(folders)]}/f{i}.bin", prefix + str(i).encode() * 40) for i in range(n)]


class _WrapBackend:
    """Wraps a real backend to (a) ASSERT the bottom-up invariant at write time — every dependency of a node
    is durably present the moment the node is written, independent of thread scheduling — and (b) MEASURE the
    peak number of concurrent writes (to prove the transfer is actually parallel)."""

    def __init__(self, inner, *, home_book_uuid=None):
        self.inner = inner
        self.home = home_book_uuid
        self._lock = threading.Lock()
        self.live = 0
        self.max_live = 0
        self.written = []

    def _deps(self, data: bytes):
        children = _folder_child_kuris(data)
        if children is not None:
            return children
        obj = _as_yobj(data)
        if obj is None:
            return []
        deps = []
        vt = _vcs_tree_kuri(obj)
        if vt:
            deps.append(vt)
        if self.home is not None:
            ck = _native_content_kuri(obj, self.home)
            if ck:
                deps.append(ck)
        return deps

    def write(self, kuri, data):
        for dep in self._deps(data):
            assert self.inner.exists(dep), f"{kuri} written before its dependency {dep} was durable"
        with self._lock:
            self.live += 1
            self.max_live = max(self.max_live, self.live)
        try:
            time.sleep(0.005)                 # widen the window so genuine concurrency is observable
            self.inner.write(kuri, data)
        finally:
            with self._lock:
                self.live -= 1
                self.written.append(kuri)

    def read(self, kuri):
        return self.inner.read(kuri)

    def exists(self, kuri):
        return self.inner.exists(kuri)

    def delete(self, kuri):
        return self.inner.delete(kuri)


class _FailOnBackend:
    """A dest backend that raises the FIRST time a target kuri is written — to prove a worker failure aborts
    the whole sync (raises) rather than silently landing a partial closure."""

    def __init__(self, inner, target):
        self.inner = inner
        self.target = target

    def write(self, kuri, data):
        if kuri == self.target:
            raise ContentError(f"injected write failure for {kuri}")
        self.inner.write(kuri, data)

    def read(self, kuri):
        return self.inner.read(kuri)

    def exists(self, kuri):
        return self.inner.exists(kuri)

    def delete(self, kuri):
        return self.inner.delete(kuri)


# ---- behaviour-preserving: same closure + same copied total as the serial path ----
def test_parallel_matches_serial_closure_and_report(tmp_path):
    src = _store(tmp_path, "src")
    root, blobs, _ = _content_book(src, _files(14))
    serial_dest = _store(tmp_path, "serial")
    parallel_dest = _store(tmp_path, "parallel")

    ser = sync_tree(src, serial_dest, root, home_book_uuid=BK, concurrency=1)   # the serial walk, explicitly
    par = sync_tree(src, parallel_dest, root, home_book_uuid=BK, concurrency=6)

    assert isinstance(par, SyncReport)
    closure = tree_closure(src, root, home_book_uuid=BK)
    assert verify_present(parallel_dest, closure) == set()          # full closure durable (verify-after-write)
    assert par.copied == ser.copied                                 # same total copied as serial
    assert (par.folders, par.leaves, par.blobs) == (ser.folders, ser.leaves, ser.blobs)
    assert par.bytes == ser.bytes
    assert all(parallel_dest.has(ck) for ck in blobs)               # every sealed blob ported


# ---- the crash-safety invariant: a node is written only AFTER its whole subtree is durable ----
def test_parallel_preserves_bottom_up_ordering_and_is_concurrent(tmp_path):
    src = _store(tmp_path, "src")
    root, _, _ = _content_book(src, _files(16))
    wrap = _WrapBackend(LocalDirBackend(tmp_path / "dest"), home_book_uuid=BK)
    dest = ContentStore(wrap)

    rep = sync_tree(src, dest, root, home_book_uuid=BK, concurrency=6)   # _WrapBackend.write asserts the order

    assert verify_present(dest, tree_closure(src, root, home_book_uuid=BK)) == set()
    assert rep.copied == len(wrap.written)
    assert wrap.max_live >= 2                                        # the transfer genuinely ran in parallel


# ---- content-aware + DAG dedup: a shared blob (two identical files) is put exactly once ----
def test_parallel_dedups_a_shared_blob(tmp_path):
    src = _store(tmp_path, "src")
    same = b"identical bytes across two files" * 50
    root, blobs, leaves = _content_book(src, [("/a.bin", same), ("/dir/b.bin", same)])
    assert blobs[0] == blobs[1] and leaves[0] != leaves[1]          # one blob kuri, two distinct leaf yObjs
    dest = _store(tmp_path, "dest")

    rep = sync_tree(src, dest, root, home_book_uuid=BK, concurrency=4)

    assert dest.has(blobs[0]) and all(dest.has(lk) for lk in leaves)
    assert rep.blobs == 1 and rep.leaves == 2                       # the shared blob copied once, not twice
    assert verify_present(dest, tree_closure(src, root, home_book_uuid=BK)) == set()


# ---- resume: a second parallel run is pure prune (idempotent, nothing re-copied) ----
def test_parallel_rerun_is_pure_prune(tmp_path):
    src = _store(tmp_path, "src")
    root, _, _ = _content_book(src, _files(10))
    dest = _store(tmp_path, "dest")
    first = sync_tree(src, dest, root, home_book_uuid=BK, concurrency=5)
    again = sync_tree(src, dest, root, home_book_uuid=BK, concurrency=5)

    assert first.copied > 0 and again.copied == 0                  # everything already present -> pruned
    assert again.pruned == first.copied


# ---- the done_subtrees frontier is honoured WITHOUT reading the tip ----
def test_parallel_honors_done_subtrees_tip(tmp_path):
    src = _store(tmp_path, "src")
    root, blobs, _ = _content_book(src, _files(6))
    dest = _store(tmp_path, "dest")

    rep = sync_tree(src, dest, root, home_book_uuid=BK, concurrency=4, done_subtrees={root})

    assert rep.copied == 0 and rep.pruned == 1                      # the tip pruned without descending
    assert not any(dest.has(ck) for ck in blobs)                   # proves it short-circuited at the root tip


# ---- a folder's subtree-done tip fires exactly as the serial path does ----
def test_parallel_fires_subtree_done_for_written_folders(tmp_path):
    src = _store(tmp_path, "src")
    root, _, _ = _content_book(src, _files(8))
    dest = _store(tmp_path, "dest")
    tips = []
    lock = threading.Lock()

    def _on_done(k):
        with lock:                                                 # callback may fire from any worker
            tips.append(k)

    sync_tree(src, dest, root, home_book_uuid=BK, concurrency=5, on_subtree_done=_on_done)
    assert root in tips                                            # the root folder completed -> a tip


# ---- fail loud: a worker error aborts the whole sync (never a silent partial closure) ----
def test_parallel_propagates_worker_failure(tmp_path):
    src = _store(tmp_path, "src")
    root, blobs, _ = _content_book(src, _files(12))
    inner = LocalDirBackend(tmp_path / "dest")
    dest = ContentStore(_FailOnBackend(inner, target=blobs[3]))

    with pytest.raises(ContentError, match="injected write failure"):
        sync_tree(src, dest, root, home_book_uuid=BK, concurrency=6)
    assert not inner.exists(blobs[3])                              # the failed blob never landed


# ---- the knob is validated ----
@pytest.mark.parametrize("bad", [0, -1])
def test_concurrency_below_one_is_rejected(tmp_path, bad):
    src = _store(tmp_path, "src")
    root, _, _ = _content_book(src, _files(3))
    dest = _store(tmp_path, "dest")
    with pytest.raises(ValueError, match="concurrency must be >= 1"):
        sync_tree(src, dest, root, home_book_uuid=BK, concurrency=bad)
