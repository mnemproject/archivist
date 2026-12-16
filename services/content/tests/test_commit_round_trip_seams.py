"""SL7c's content-side seams (the lane-level counts are `services/bootstrap/tests/test_commit_round_trips.py`).

- `DeltaAnchorView.prefetch_touched(head=)`: the chain's head commit rides in the ROOT's batch, and its
  `changed[]` names the deeper folders ahead of the walk — a prediction only, used when the commit left
  THIS root, fetched only in a batch, never by itself;
- `DeferredWrites.durable`: exactly the kuris an ordered bulk write (`write_levels`) acknowledged — the
  one write that carries a durability statement — and nothing written any other way;
- `CachingProxyBackend.remember`: what a caller names goes into the local read cache whatever
  `cache_writes` says."""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))

from test_replay_delta import _kuri, _two_deep_batch, _two_deep_paths  # noqa: E402

from content import navigate  # noqa: E402
from content.delta_anchor import DeltaAnchorView, replay_delta  # noqa: E402
from content.store import CachingProxyBackend, ContentStore, DeferredWrites, LocalDirBackend  # noqa: E402


def _head(store, root, *, of_root=None, paths=None):
    """A commit yObj as the anchor writes one: `root_kuri` and `changed[]` of folder path → kuri."""
    folders = navigate.walk_folder_kuris(store, root)
    changed = [{"path": p, "kuri": k, "previous_kuri": None} for p, k in folders.items()
               if paths is None or p in paths]
    body = {"ytype": "/ytypes/commit/", "seq": 4, "root_kuri": of_root or root, "changed": changed}
    return store.put(json.dumps(body, sort_keys=True).encode("utf-8"))


def test_A_HEAD_THAT_LEFT_THIS_ROOT_PREDICTS_EVERY_DEEPER_LEVEL_TWO_BATCHES_NOT_FOUR(tmp_path):
    rec, store, root, log = _two_deep_batch(tmp_path)
    head = _head(store, root)
    rec.reset()
    view = DeltaAnchorView(store, root, channel_id=7, book_uuid="BK")
    assert view.prefetch_touched([a.path for a in log.actions], head=head) == 7
    assert len(rec.batch_calls) == 2, rec.batch_calls           # [root, head], then level 1 + predicted
    assert rec.batch_calls[0] == [root, head]
    assert rec.reads == [] and rec.prefetch_calls == []
    assert json.loads(view.fetched[head])["root_kuri"] == root, "the head was not kept for the anchor"

    plan = replay_delta(log, view)
    result = view.apply_delta(plan["add"], plan["remove"])
    assert rec.reads == [], "replay + cascade read again what the walk had"
    _rec2, store2, root2, log2 = _two_deep_paths(tmp_path / "plain")
    plain = DeltaAnchorView(store2, root2, channel_id=7, book_uuid="BK")
    plan2 = replay_delta(log2, plain)
    assert plain.apply_delta(plan2["add"], plan2["remove"]).root_kuri == result.root_kuri


def test_A_HEAD_FROM_ANOTHER_ROOT_PREDICTS_NOTHING_AND_THE_WALK_IS_A_BATCH_PER_LEVEL(tmp_path):
    rec, store, root, log = _two_deep_batch(tmp_path)
    head = _head(store, root, of_root=_kuri("elsewhere"))
    rec.reset()
    view = DeltaAnchorView(store, root, channel_id=7, book_uuid="BK")
    view.prefetch_touched([a.path for a in log.actions], head=head)
    assert len(rec.batch_calls) == 4 and rec.batch_calls[0] == [root, head], rec.batch_calls
    assert sum(len(b) for b in rec.batch_calls) == 7 + 1, "a folder off the touched chains was fetched"
    assert head in view.fetched


def test_A_PARTIAL_PREDICTION_IS_TOPPED_UP_BY_THE_WALK(tmp_path):
    """The head moved `/a` and `/a/b` only: the `/x` side and `/a/b/c` are walked, and the predicted ones
    are not asked for twice."""
    rec, store, root, log = _two_deep_batch(tmp_path)
    head = _head(store, root, paths={"/a", "/a/b"})
    rec.reset()
    view = DeltaAnchorView(store, root, channel_id=7, book_uuid="BK")
    assert view.prefetch_touched([a.path for a in log.actions], head=head) == 7
    asked = [k for b in rec.batch_calls for k in b]
    assert len(asked) == len(set(asked)), f"a kuri was asked for twice: {rec.batch_calls}"
    assert len(rec.batch_calls) == 4 and rec.reads == []


def test_WITHOUT_A_BATCH_THE_HEAD_IS_NEVER_READ_BY_ITSELF(tmp_path):
    """A store with no batch (a local directory): predictions and the head are batch-only, so it reads
    exactly the folders it read before — never the head — and the anchor reads the head as it always did."""
    rec, store, root, log = _two_deep_paths(tmp_path)
    head = _head(store, root)
    rec.reset()
    view = DeltaAnchorView(store, root, channel_id=7, book_uuid="BK")
    assert view.prefetch_touched([a.path for a in log.actions], head=head) == 7
    assert head not in rec.reads and len(rec.reads) == 7 and view.fetched == {}


def test_A_HEAD_THAT_IS_NOT_A_COMMIT_PREDICTS_NOTHING(tmp_path):
    rec, store, root, log = _two_deep_batch(tmp_path)
    head = store.put(b"\x00 not json at all")
    rec.reset()
    view = DeltaAnchorView(store, root, channel_id=7, book_uuid="BK")
    assert view.prefetch_touched([a.path for a in log.actions], head=head) == 7
    assert len(rec.batch_calls) == 4


# ---- DeferredWrites.durable ------------------------------------------------------------------------------

class _Ordered(LocalDirBackend):
    """A backend with the ordered bulk write; `refuse` is answered unwritten (the caller then writes it
    per level, which carries no durability statement)."""

    def __init__(self, root, refuse=()):
        super().__init__(root)
        self.refuse = set(refuse)

    def write_levels(self, levels):
        unwritten = set()
        for level in levels:
            for k, d in level:
                if k in self.refuse:
                    unwritten.add(k)
                else:
                    self.write(k, d)
        return unwritten


class _BulkOnly(LocalDirBackend):
    def write_batch(self, items):
        for k, d in items:
            self.write(k, d)
        return set()


def _buffer(store):
    w = DeferredWrites(store)
    leaf = w.put(b"leaf bytes")
    folder = w.put(json.dumps({"children": [leaf]}).encode())
    return w, leaf, folder


def test_DURABLE_IS_WHAT_THE_ORDERED_WRITE_ACKNOWLEDGED(tmp_path):
    w, leaf, folder = _buffer(ContentStore(_Ordered(str(tmp_path / "o"))))
    w.flush()
    assert w.durable == {leaf, folder}


def test_DURABLE_EXCLUDES_WHAT_THE_ORDERED_WRITE_LEFT_TO_THE_FALLBACK(tmp_path):
    backend = _Ordered(str(tmp_path / "o"))
    w, leaf, folder = _buffer(ContentStore(backend))
    backend.refuse = {folder}
    w.flush()
    assert w.durable == {leaf}, "an object the fallback wrote was counted durable by acknowledgement"
    assert backend.exists(folder), "the fallback did not write it"


def test_NOTHING_IS_DURABLE_BY_ACKNOWLEDGEMENT_WITHOUT_THE_ORDERED_WRITE(tmp_path):
    for backend in (_BulkOnly(str(tmp_path / "b")), LocalDirBackend(str(tmp_path / "l"))):
        w, leaf, folder = _buffer(ContentStore(backend))
        w.flush()
        assert w.durable == set() and backend.exists(leaf) and backend.exists(folder)


def test_REMEMBER_CACHES_WHAT_IT_IS_GIVEN_WHATEVER_CACHE_WRITES_SAYS(tmp_path):
    cache, origin = LocalDirBackend(str(tmp_path / "c")), LocalDirBackend(str(tmp_path / "o"))
    proxy = CachingProxyBackend(cache, origin, cache_writes=False)
    store = ContentStore(proxy)
    kuri = store.put(b"a folder yObj")
    assert not cache.exists(kuri), "the fixture is void: cache_writes=False cached a write"
    proxy.remember([(kuri, b"a folder yObj")])
    assert cache.exists(kuri) and cache.read(kuri) == b"a folder yObj"

