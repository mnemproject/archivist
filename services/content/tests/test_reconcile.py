"""A3: commit-manifest ↔ chain reconciliation. The commit chain is the durable manifest of every kuri a
book promises the chain; expected_arikuris walks it, missing() diffs vs what's anchored — 0 == reconciled."""
from content.commit import build_commit
from content.reconcile import expected_arikuris, missing
from content.store import ContentStore, LocalDirBackend
from content.tree import canonical_json


def _put(store, c):
    return store.put(canonical_json(c).encode("utf-8"))


def test_expected_arikuris_walks_the_whole_commit_chain(tmp_path):
    store = ContentStore(LocalDirBackend(tmp_path))
    c1 = build_commit(seq=0, from_root=None, to_root="blake3://r1", previous_commit_kuri=None,
                      documents=[{"path": "/a", "kuri": "blake3://k1", "change": "added"},
                                 {"path": "/b", "kuri": "blake3://k2", "change": "added"}],
                      changed=[], size_bytes=2, size_delta_bytes=2, committed_at="t1", book="BK")
    c1k = _put(store, c1)
    c2 = build_commit(seq=1, from_root="blake3://r1", to_root="blake3://r2", previous_commit_kuri=c1k,
                      documents=[{"path": "/c", "kuri": "blake3://k3", "change": "added"}],
                      changed=[], size_bytes=3, size_delta_bytes=1, committed_at="t2", book="BK")
    c2k = _put(store, c2)
    # the manifest = every commit's content kuris + each commit kuri + each root (the arikuri invariant)
    assert expected_arikuris(store, c2k) == {
        c1k, c2k, "blake3://r1", "blake3://r2", "blake3://k1", "blake3://k2", "blake3://k3"}


def test_missing_flags_unanchored_then_clears(tmp_path):
    store = ContentStore(LocalDirBackend(tmp_path))
    c = build_commit(seq=0, from_root=None, to_root="blake3://r", previous_commit_kuri=None,
                     documents=[{"path": "/a", "kuri": "blake3://k1", "change": "added"},
                                {"path": "/b", "kuri": "blake3://k2", "change": "added"}],
                     changed=[], size_bytes=2, size_delta_bytes=2, committed_at="t", book="BK")
    exp = expected_arikuris(store, _put(store, c))
    assert missing(exp, exp - {"blake3://k2"}) == {"blake3://k2"}   # k2 not anchored → flagged
    assert missing(exp, exp) == set()                              # all anchored → reconciled
