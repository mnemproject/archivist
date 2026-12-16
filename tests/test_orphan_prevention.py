"""Orphan-prevention invariants — after ANY interleaving of writers, drains, and process restarts:

  1. NOTHING the live root references is missing — every folder/leaf kuri reachable from the anchored
     chain root has a durable blob in the store (`verify_present == set()`), and every content kuri the
     commit chain PROMISES is attested on-chain (the closure ⊆ arikuris);
  2. drained ⟺ landed — after a drain, `Stack.reconcile` (the commit-manifest vs on-chain-arikuri diff)
     is EMPTY; a `posted` row and an on-chain attestation are the same fact;
  3. a FRESH PROCESS after a partial drain does not orphan the prior roots — its rebase-before-write
     lands its batch ON TOP of everything already anchored (the empty-tree / stale-projection orphan
     class, closed by resume/rebase-before-filing).
"""
import os
import sys
import threading

sys.path.insert(0, os.path.dirname(__file__))

from _metarium_fake import MetariumFake  # noqa: E402

from bootstrap.plan import default_config  # noqa: E402
from bootstrap.stack import build_stack  # noqa: E402
from content.crypto import generate_key  # noqa: E402
from content.navigate import walk_leaves, walk_tree_entries  # noqa: E402
from content.reconcile import expected_arikuris  # noqa: E402
from mnembook.client import ChainError  # noqa: E402

KEY = generate_key()
CID = 1


def _stack(chain, tmp_path, name="p0"):
    cfg = default_config("local", storage_dir=str(tmp_path / "shared-store"),
                         index_db_path=str(tmp_path / f"{name}.db"), inventory_channel_id=CID)
    return build_stack(cfg, chain_client=chain, content_key=KEY)


def _chain_with_actants(*signers):
    chain = MetariumFake()
    chain.actants[CID], chain.arikuris[CID], chain.locked_by[CID] = set(signers), set(), None
    return chain


def verify_present(store, root_kuri) -> set:
    """The closure check: every kuri reachable from `root_kuri` (folders AND leaves) that the store
    does NOT hold. Empty == nothing the root references is missing."""
    missing = set()
    for _kind, _path, kuri, _ytype, _size in walk_tree_entries(store, root_kuri):
        if not store.has(kuri):
            missing.add(kuri)
    return missing


def test_after_concurrent_writes_every_kuri_the_live_root_references_is_present(tmp_path):
    """Race N writers, then walk the FINAL root's closure: no phantom blobs, and everything the commit
    chain promises is attested on-chain — the two halves of 'the chain precisely tracks state'."""
    import time
    N = 6
    chain = _chain_with_actants(*[f"A{i}" for i in range(N)])
    stacks = [_stack(chain, tmp_path, f"p{i}") for i in range(N)]
    barrier = threading.Barrier(N)
    errors = []

    def writer(i):
        try:
            barrier.wait()
            for _attempt in range(100_000):
                try:
                    stacks[i].commit("BK", f"/notes/a{i}.txt", f"writer {i}".encode(), CID,
                                     key=KEY, signer=f"A{i}", committed_at=f"t{i}")
                    return
                except ChainError:
                    time.sleep(0)
                    continue
            errors.append(f"writer {i}: never landed")
        except Exception as e:  # noqa: BLE001
            errors.append(f"writer {i}: {type(e).__name__}: {e}")

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(N)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)
    assert errors == []

    store = stacks[0].book_store("BK")
    final = chain.custodian_metadata[CID]
    assert verify_present(store, final) == set()                    # no orphaned reference anywhere
    # the chain attests the whole promised manifest: commit-chain closure ⊆ on-chain arikuris
    expected = expected_arikuris(store, chain.latest_commit[CID])
    assert expected - set(chain.arikuris[CID]) == set()
    # and the root itself is attested (a reader trusts only an arikuri root)
    assert final in chain.arikuris[CID]


def test_async_ingest_drained_equals_landed(tmp_path):
    """The drain's trust check end-to-end: after commit_batch → drain, `reconcile` is EMPTY (every
    promised kuri attested), the chain root IS the book root, and every batched leaf is reachable."""
    chain = _chain_with_actants("A")
    s = _stack(chain, tmp_path)
    items = [{"path": f"/docs/f{i}.txt", "data": f"content {i}".encode(), "mime_type": "text/plain"}
             for i in range(5)]
    root, content_kuris, ck = s.commit_batch("BK", items, CID, key=KEY, committed_at="t0")

    assert chain.custodian_metadata.get(CID) is None                # local only until the drain
    posted = s.drain_chain_writes(CID, signer="A")
    assert posted == [ck]

    assert s.reconcile("BK", CID) == set()                          # drained ⟺ landed, nothing missing
    assert chain.custodian_metadata[CID] == root == s.books["BK"].root_kuri
    store = s.book_store("BK")
    assert verify_present(store, root) == set()
    assert set(content_kuris) <= set(chain.arikuris[CID])           # every leaf attested
    assert set(dict(walk_leaves(store, root))) == {f"/docs/f{i}.txt" for i in range(5)}


def test_fresh_process_after_partial_drain_does_not_orphan_prior_roots(tmp_path):
    """The empty-tree / stale-projection orphan class: process 1 anchors a batch and DIES with a second
    batch still queued; process 2 (fresh stack, EMPTY in-memory tree, its OWN index db — a different
    machine's projection) files new work. Its rebase-before-write must land ON TOP of everything the
    chain already holds — the final root reaches process 1's leaves, the queued tail, and its own."""
    chain = _chain_with_actants("A")

    # process 1: batch 1 drains + lands; batch 2 enqueues but is never drained (the "crash")
    p1 = _stack(chain, tmp_path, "p1")
    _, k1, ck1 = p1.commit_batch("BK", [{"path": "/docs/one.txt", "data": b"first batch",
                                         "mime_type": "text/plain"}], CID, key=KEY, committed_at="t0")
    assert p1.drain_chain_writes(CID, signer="A") == [ck1]
    r1 = chain.custodian_metadata[CID]
    p1.commit_batch("BK", [{"path": "/docs/two.txt", "data": b"queued tail",
                            "mime_type": "text/plain"}], CID, key=KEY, committed_at="t1")

    # process 2: fresh stack over the SAME store + chain, its own (empty) projection. It knows nothing
    # of p1's in-memory state; the sync commit rebases to the live chain root under the lock.
    p2 = _stack(chain, tmp_path, "p2")
    _, r2, _ = p2.commit("BK", "/docs/three.txt", b"fresh process", CID, key=KEY, signer="A",
                         committed_at="t2")
    assert chain.custodian_metadata[CID] == r2 and r2 != r1

    store = p2.book_store("BK")
    leaves = dict(walk_leaves(store, r2))
    assert "/docs/one.txt" in leaves                                # p1's ANCHORED write survived
    assert "/docs/three.txt" in leaves                              # p2's write landed on top
    assert verify_present(store, r2) == set()

    # the queued tail (batch 2) is NOT lost either: p1's outbox still holds it; a later drain diverts or
    # halts (stale from_root — p2 advanced the chain), never clobbers p2's root silently.
    posted = p1.drain_chain_writes(CID, signer="A")
    assert posted == []                                             # stale base → HALT, no silent clobber
    rows = {w.commit_kuri: w.status for w in p1.outbox.all(CID)}
    assert "failed" in set(rows.values()) or "pending" in set(rows.values())   # tail retryable, not lost
    assert chain.custodian_metadata[CID] == r2                      # p2's root intact
    leaves_after = dict(walk_leaves(store, chain.custodian_metadata[CID]))
    assert "/docs/three.txt" in leaves_after and "/docs/one.txt" in leaves_after
