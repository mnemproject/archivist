"""checkpoint — the content-layer core of channel-commit-policy step 4: triggers, the committer-
signed pending-head record, the pending-chain walk recovery relies on, the window's leaf union, and
lane-2 reconcile under two heads (finality flip / burst catch-up / divergence = chain-wins rebuild +
quarantine) with the re-thresholded anchor-lag alarm."""
from __future__ import annotations

import hashlib
import json

import pytest

from content.cascade import Leaf, cascade
from content.checkpoint import (ANCHOR_LAG_KIND, DIVERGENCE_KIND, PendingChainBroken,
                                check_anchor_lag, checkpoint_due, classify_anchor,
                                reconcile_anchor, sign_pending_head, verify_anchor_window,
                                verify_pending_head, verify_pending_tail, walk_pending_tail,
                                window_batch_kuris)
from content.commit_policy import checkpoint_windowed
from content.index_refresh import RefreshIntegrityError, full_projection
from content.store import ContentStore, LocalDirBackend
from content.tree import canonical_json


@pytest.fixture()
def store(tmp_path):
    return ContentStore(LocalDirBackend(tmp_path))


# ---- a toy sr25519 stand-in: deterministic sign/verify keyed by address --------------------------

class Signer:
    def __init__(self, address="5Committer"):
        self.ss58_address = address

    def sign(self, msg: bytes) -> bytes:
        return hashlib.sha256(self.ss58_address.encode() + msg).digest()


def verify(address: str, msg: bytes, signature_hex: str) -> bool:
    return hashlib.sha256(address.encode() + msg).hexdigest() == signature_hex


def _tree(store, files: dict) -> str:
    leaves = [Leaf(path=p, kuri=store.put(data), size=len(data)) for p, data in sorted(files.items())]
    return cascade(leaves, store).root_kuri


def _commit(store, *, seq, root, prev, documents=(), changed=(), signer=None) -> str:
    commit = {"seq": seq, "root_kuri": root, "documents": list(documents),
              "changed": list(changed)}
    if prev is not None:
        commit["previous_commit_kuri"] = prev
    if signer is not None:
        commit["signer"] = signer.ss58_address
        commit["signature"] = signer.sign(canonical_json(commit).encode("utf-8")).hex()
    return store.put(canonical_json(commit).encode("utf-8"))


def _chain(store, n, *, signer=None, base=None, start_seq=1):
    """n chained commits (each with one document leaf); returns [kuri, …] oldest-first."""
    kuris, prev = [], base
    for i in range(n):
        leaf = store.put(f"leaf-{start_seq + i}".encode())
        root = _tree(store, {f"/f{start_seq + i}.txt": f"leaf-{start_seq + i}".encode()})
        prev = _commit(store, seq=start_seq + i, root=root, prev=prev, signer=signer,
                       documents=[{"path": f"/f{start_seq + i}.txt", "kuri": leaf,
                                   "change": "added"}])
        kuris.append(prev)
    return kuris


# ---- triggers ------------------------------------------------------------------------------------

def test_empty_window_is_never_due():
    assert checkpoint_due({"every_n_commits": 1}, window_commits=0, window_bytes=0,
                          window_opened_at=0, now=1e9) is None


def test_trigger_every_n_commits():
    cp = {"every_n_commits": 3}
    assert checkpoint_due(cp, window_commits=2, window_bytes=0, window_opened_at=0, now=0) is None
    assert checkpoint_due(cp, window_commits=3, window_bytes=0, window_opened_at=0,
                          now=0) == "every_n_commits"


def test_trigger_every_seconds_and_bytes_whichever_first():
    cp = {"every_n_commits": 100, "every_seconds": 60, "max_unanchored_bytes": 1000}
    assert checkpoint_due(cp, window_commits=1, window_bytes=10, window_opened_at=100,
                          now=120) is None
    assert checkpoint_due(cp, window_commits=1, window_bytes=10, window_opened_at=100,
                          now=161) == "every_seconds"
    assert checkpoint_due(cp, window_commits=1, window_bytes=1000, window_opened_at=100,
                          now=120) == "max_unanchored_bytes"


def test_checkpoint_windowed_reads_the_residue():
    assert not checkpoint_windowed({"checkpoint": {"every_n_commits": 1}})
    assert checkpoint_windowed({"checkpoint": {"every_n_commits": 5}})
    assert checkpoint_windowed({"checkpoint": {"every_n_commits": 1, "every_seconds": 30}})
    # the burst guard alone opens no window (per-update anchoring leaves nothing unanchored)
    assert not checkpoint_windowed({"checkpoint": {"every_n_commits": 1,
                                                   "max_unanchored_bytes": 4096}})


# ---- pending-head signing ------------------------------------------------------------------------

def test_pending_head_sign_verify_round_trip():
    rec = {"book_uuid": "BK", "channel_id": 7, "pending_commit_kuri": "blake3://" + "aa" * 32,
           "pending_root_kuri": "blake3://" + "bb" * 32, "pending_seq": 3,
           "signer": None, "signature": None}
    addr, sig = sign_pending_head(rec, Signer())
    signed = {**rec, "signer": addr, "signature": sig}
    assert verify_pending_head(signed, verify) is True
    tampered = {**signed, "pending_commit_kuri": "blake3://" + "cc" * 32}
    assert verify_pending_head(tampered, verify) is False
    assert verify_pending_head(rec, verify) is None      # unsigned → None (caller decides)


# ---- the pending walk (crash recovery's shape) ----------------------------------------------------

def test_walk_pending_tail_oldest_first_excluding_base(store):
    signer = Signer()
    base = _chain(store, 1, signer=signer)[0]
    tail_kuris = _chain(store, 3, signer=signer, base=base, start_seq=2)
    tail = walk_pending_tail(store, head_kuri=tail_kuris[-1], base_commit_kuri=base)
    assert [k for k, _c in tail] == tail_kuris            # oldest-first, base excluded
    assert [c["seq"] for _k, c in tail] == [2, 3, 4]
    verify_pending_tail(tail, committer=signer.ss58_address, verify=verify)  # signatures all good


def test_walk_that_never_reaches_the_base_is_broken(store):
    head = _chain(store, 2, signer=Signer())[-1]
    with pytest.raises(PendingChainBroken):
        walk_pending_tail(store, head_kuri=head, base_commit_kuri="blake3://" + "99" * 32)


def test_walk_with_an_unreadable_commit_is_broken(store):
    with pytest.raises(PendingChainBroken):
        walk_pending_tail(store, head_kuri="blake3://" + "77" * 32, base_commit_kuri=None)


def test_tail_signed_by_a_non_committer_is_refused(store):
    imposter = Signer("5Imposter")
    base = _chain(store, 1, signer=imposter)[0]
    tail = walk_pending_tail(store, head_kuri=_chain(store, 1, signer=imposter, base=base,
                                                     start_seq=2)[-1], base_commit_kuri=base)
    with pytest.raises(PendingChainBroken, match="not the authorized committer"):
        verify_pending_tail(tail, committer="5Committer", verify=verify)


def test_unsigned_tail_is_refused_when_a_verifier_is_present(store):
    base = _chain(store, 1)[0]
    tail = walk_pending_tail(store, head_kuri=_chain(store, 1, base=base, start_seq=2)[-1],
                             base_commit_kuri=base)
    with pytest.raises(PendingChainBroken, match="unsigned"):
        verify_pending_tail(tail, committer=None, verify=verify)


def test_bad_signature_is_refused(store):
    signer = Signer()
    leaf = store.put(b"x")
    commit = {"seq": 1, "root_kuri": "blake3://" + "ab" * 32, "documents": [], "changed": [],
              "signer": signer.ss58_address, "signature": "00" * 32}   # forged
    kuri = store.put(canonical_json(commit).encode("utf-8"))
    tail = walk_pending_tail(store, head_kuri=kuri, base_commit_kuri=None)
    with pytest.raises(PendingChainBroken, match="BAD signature"):
        verify_pending_tail(tail, committer=signer.ss58_address, verify=verify)
    assert leaf  # the store held unrelated bytes too — the walk read only commits


# ---- the window union ------------------------------------------------------------------------------

def test_window_batch_kuris_unions_per_granularity(store):
    signer = Signer()
    l1, l2, f1 = ("blake3://" + h * 32 for h in ("11", "22", "33"))
    c1 = _commit(store, seq=1, root="blake3://" + "a1" * 32, prev=None, signer=signer,
                 documents=[{"path": "/a", "kuri": l1, "change": "added"}],
                 changed=[{"path": "/", "kuri": f1}])
    c2 = _commit(store, seq=2, root="blake3://" + "a2" * 32, prev=c1, signer=signer,
                 documents=[{"path": "/a", "kuri": l1, "change": "modified"},   # duplicate leaf
                            {"path": "/b", "kuri": l2, "change": "added"},
                            {"path": "/gone", "kuri": "blake3://" + "44" * 32,
                             "change": "removed"}])
    tail = walk_pending_tail(store, head_kuri=c2, base_commit_kuri=None)
    assert window_batch_kuris(tail, channel_granularity="Content", policy=None) == [l1, l2]
    assert window_batch_kuris(tail, channel_granularity="Detailed", policy=None) == [l1, f1, l2]
    assert window_batch_kuris(tail, channel_granularity="Minimal", policy=None) == []


# ---- lane 2: classify + reconcile ------------------------------------------------------------------

class FakeRepo:
    """The Repository surface reconcile touches — matches index.repository semantics (which the
    content package cannot import: per-service venvs)."""

    def __init__(self):
        self.books: dict = {}
        self.heads: dict = {}
        self.quarantine: dict = {}
        self.alarms: dict = {}

    # projection
    def put_book(self, book, *, root_kuri, paths, ytypes=None, sizes=None):
        self.books[book] = {"root": root_kuri, "paths": dict(paths)}

    def refresh_paths(self, book, *, root_kuri, upserts, removals, ytypes=None, sizes=None):
        b = self.books.setdefault(book, {"root": root_kuri, "paths": {}})
        b["root"] = root_kuri
        for p in removals:
            b["paths"].pop(p, None)
        b["paths"].update(upserts)

    def root_kuri(self, book):
        return self.books.get(book, {}).get("root")

    # two heads
    def _row(self, book):
        return self.heads.setdefault(book, {"serving_commit_kuri": None, "serving_root_kuri": None,
                                            "anchored_commit_kuri": None,
                                            "anchored_root_kuri": None, "anchored_block": None})

    def record_serving_head(self, book, *, commit_kuri, root_kuri, at):
        self._row(book).update(serving_commit_kuri=commit_kuri, serving_root_kuri=root_kuri)

    def record_anchored_head(self, book, *, commit_kuri, root_kuri, block_number=None, at=0.0):
        self._row(book).update(anchored_commit_kuri=commit_kuri, anchored_root_kuri=root_kuri,
                               anchored_block=block_number)

    def book_heads(self, book):
        row = self.heads.get(book)
        return dict(row) if row else None

    # quarantine + alarms
    def quarantine_pending_tail(self, book, rows, *, reason, at):
        added = 0
        for r in rows:
            if (book, r["commit_kuri"]) not in self.quarantine:
                self.quarantine[(book, r["commit_kuri"])] = {**r, "reason": reason}
                added += 1
        return added

    def raise_integrity_alarm(self, *, book_uuid, channel_id, root_kuri, missing_kuri, kind, at):
        self.alarms[(book_uuid, missing_kuri, kind)] = {"root_kuri": root_kuri,
                                                        "channel_id": channel_id}

    def clear_integrity_alarms(self, book_uuid, kind=None):
        keys = [k for k in self.alarms
                if k[0] == book_uuid and (kind is None or k[2] == kind)]
        for k in keys:
            del self.alarms[k]
        return len(keys)


def test_classify_anchor_all_four_relations(store):
    signer = Signer()
    chain = _chain(store, 3, signer=signer)          # c0 ← c1 ← c2
    c0, c1, c2 = chain
    fork = _chain(store, 1, signer=signer, base=c0, start_seq=9)[0]   # a divergent branch off c0
    assert classify_anchor(store, serving_commit=c2, anchored_commit=c2) == "current"
    assert classify_anchor(store, serving_commit=c2, anchored_commit=c1) == "behind_serving"
    assert classify_anchor(store, serving_commit=c1, anchored_commit=c2) == "ahead_of_serving"
    assert classify_anchor(store, serving_commit=c2, anchored_commit=fork) == "diverged"
    assert classify_anchor(store, serving_commit=None, anchored_commit=c2) == "current"


def _served_book(store, repo, book="BK"):
    """A book whose serving projection + heads model a checkpointing committer: anchored at seq 1,
    serving a pending tail through seq 3. Returns (anchored_kuri, [pending kuris], roots)."""
    signer = Signer()
    files1 = {"/a.txt": b"one"}
    root1 = _tree(store, files1)
    a1 = _commit(store, seq=1, root=root1, prev=None, signer=signer,
                 documents=[{"path": "/a.txt", "kuri": store.put(b"one"), "change": "added"}])
    files3 = {"/a.txt": b"one", "/b.txt": b"two", "/c.txt": b"three"}
    root3 = _tree(store, files3)
    p2 = _commit(store, seq=2, root=_tree(store, {"/a.txt": b"one", "/b.txt": b"two"}), prev=a1,
                 signer=signer,
                 documents=[{"path": "/b.txt", "kuri": store.put(b"two"), "change": "added"}])
    p3 = _commit(store, seq=3, root=root3, prev=p2, signer=signer,
                 documents=[{"path": "/c.txt", "kuri": store.put(b"three"), "change": "added"}])
    repo.put_book(book, root_kuri=root3, paths=full_projection(store, root3))   # lane 1 served it
    repo.record_serving_head(book, commit_kuri=p3, root_kuri=root3, at=1.0)
    repo.record_anchored_head(book, commit_kuri=a1, root_kuri=root1, block_number=10, at=1.0)
    return a1, [p2, p3], (root1, root3)


def test_reconcile_finality_flip_leaves_the_serving_projection_alone(store):
    repo = FakeRepo()
    a1, (p2, p3), (root1, root3) = _served_book(store, repo)
    root2 = json.loads(bytes(store.get(p2)))["root_kuri"]
    out = reconcile_anchor(store, repo, "BK", 7, anchored_root=root2, anchored_commit=p2,
                           block_number=20, at=2.0)
    assert out == {"case": "finality_flip", "pending": True}
    heads = repo.book_heads("BK")
    assert heads["anchored_commit_kuri"] == p2 and heads["anchored_block"] == 20
    assert heads["serving_commit_kuri"] == p3            # serving untouched
    assert repo.root_kuri("BK") == root3                 # the projection still serves the pending tail
    assert repo.alarms == {}


def test_reconcile_catch_up_when_the_anchor_is_ahead(store):
    repo = FakeRepo()
    a1, (p2, p3), (root1, root3) = _served_book(store, repo)
    # model a rebuilt/behind index: serving head stuck at the OLD anchor
    repo.record_serving_head("BK", commit_kuri=a1, root_kuri=root1, at=1.0)
    repo.put_book("BK", root_kuri=root1, paths=full_projection(store, root1))
    out = reconcile_anchor(store, repo, "BK", 7, anchored_root=root3, anchored_commit=p3,
                           block_number=30, at=3.0)
    assert out["case"] == "catch_up"
    heads = repo.book_heads("BK")
    assert heads["serving_commit_kuri"] == p3 == heads["anchored_commit_kuri"]
    assert repo.root_kuri("BK") == root3


def test_reconcile_divergence_chain_wins_and_quarantines_the_tail(store):
    repo = FakeRepo()
    a1, (p2, p3), (root1, root3) = _served_book(store, repo)
    # the committer revoked the served tail: the chain anchors a DIFFERENT continuation off a1
    other_root = _tree(store, {"/a.txt": b"one", "/x.txt": b"ex"})
    other = _commit(store, seq=2, root=other_root, prev=a1, signer=Signer(),
                    documents=[{"path": "/x.txt", "kuri": store.put(b"ex"), "change": "added"}])
    out = reconcile_anchor(store, repo, "BK", 7, anchored_root=other_root, anchored_commit=other,
                           block_number=40, at=4.0)
    assert out["case"] == "diverged" and out["quarantined"] == 2
    assert {k[1] for k in repo.quarantine} == {p2, p3}   # the orphaned tail, filed for audit
    heads = repo.book_heads("BK")
    assert heads["serving_commit_kuri"] == other == heads["anchored_commit_kuri"]
    assert repo.root_kuri("BK") == other_root            # chain-wins rebuild
    assert repo.books["BK"]["paths"] == full_projection(store, other_root)
    assert ("BK", p3, DIVERGENCE_KIND) in repo.alarms    # named by the revoked serving head


def test_verify_anchor_window_flags_a_missing_leaf(store, tmp_path):
    root1 = _tree(store, {"/a.txt": b"one"})
    # the window adds /b.txt but its blob never landed in this store
    ghost = ContentStore(LocalDirBackend(tmp_path / "ghost"))
    missing_leaf = ghost.put(b"two")
    root2 = cascade([Leaf(path="/a.txt", kuri=store.put(b"one"), size=3),
                     Leaf(path="/b.txt", kuri=missing_leaf, size=3)], store).root_kuri
    with pytest.raises(RefreshIntegrityError) as e:
        verify_anchor_window(store, root1, root2)
    assert missing_leaf in e.value.missing


# ---- the re-thresholded lag alarm -------------------------------------------------------------------

def test_anchor_lag_alarms_past_the_bound_and_clears_within_it(store):
    repo = FakeRepo()
    _served_book(store, repo)                            # pending: serving seq 3, anchored block 10
    assert check_anchor_lag(repo, book_uuid="BK", channel_id=7, max_anchor_lag=100,
                            finalized_block=50, at=5.0) is None       # lag 40 ≤ 100 — healthy
    assert repo.alarms == {}
    lag = check_anchor_lag(repo, book_uuid="BK", channel_id=7, max_anchor_lag=100,
                           finalized_block=200, at=6.0)
    assert lag == 190
    assert ("BK", "", ANCHOR_LAG_KIND) in repo.alarms
    # the anchor catches up → the kind-scoped clear removes only the lag alarm
    repo.raise_integrity_alarm(book_uuid="BK", channel_id=7, root_kuri="r", missing_kuri="m",
                               kind="missing_leaf", at=6.5)
    assert check_anchor_lag(repo, book_uuid="BK", channel_id=7, max_anchor_lag=100,
                            finalized_block=250, at=7.0) == 240       # still lagging — stays
    heads = repo.book_heads("BK")
    repo.record_anchored_head("BK", commit_kuri=heads["serving_commit_kuri"],
                              root_kuri=heads["serving_root_kuri"], block_number=249, at=7.0)
    assert check_anchor_lag(repo, book_uuid="BK", channel_id=7, max_anchor_lag=100,
                            finalized_block=250, at=8.0) is None
    assert ("BK", "", ANCHOR_LAG_KIND) not in repo.alarms
    assert ("BK", "m", "missing_leaf") in repo.alarms    # the data-loss alarm survived


def test_no_lag_alarm_without_a_pending_tail_or_a_bound(store):
    repo = FakeRepo()
    assert check_anchor_lag(repo, book_uuid="NOPE", channel_id=1, max_anchor_lag=10,
                            finalized_block=99, at=1.0) is None       # no heads at all
    _served_book(store, repo)
    assert check_anchor_lag(repo, book_uuid="BK", channel_id=7, max_anchor_lag=None,
                            finalized_block=10_000, at=1.0) is None   # unbounded channel
