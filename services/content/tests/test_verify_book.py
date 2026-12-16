"""verify_book — the policy-aware verifier checks the RIGHT invariants per channel shape
(docs/channel-commit-policy.md §verification): the false-all-clear class is the target, so each
test pins one shape × one invariant, both the clean pass and the violation."""
from __future__ import annotations

import json

from content.commit import build_commit
from content.store import ContentStore, LocalDirBackend
from content.tree import canonical_json
from content.verify_book import verify_book

CID = 7
BK = "BK"


class FakeChain:
    """Just the read surface verify_book consumes: policy struct, anchored root, commit head,
    and the arikuri set (point + enumeration reads)."""

    def __init__(self, granularity="AdHoc", committer=None, max_anchor_lag=None):
        self.policy = {"granularity": granularity, "authorized_committer": committer,
                       "max_anchor_lag": max_anchor_lag}
        self.root = None
        self.head = None
        self.arikuris: set = set()

    def channel_commit_policy(self, _cid):
        return dict(self.policy)

    def channel_custodian_metadata(self, _cid):
        return self.root

    def channel_commit_head(self, _cid):
        return self.head

    def has_arikuri(self, kuri, _cid):
        return kuri in self.arikuris

    def list_arikuris(self, _cid):
        return sorted(self.arikuris)


def _store(tmp_path):
    return ContentStore(LocalDirBackend(tmp_path / "store"))


def _commit(store, *, seq, documents=(), changed=(), prev=None, from_root=None,
            to_root="blake3://" + "aa" * 32, policy_stamp=None):
    c = build_commit(seq=seq, from_root=from_root, to_root=to_root, previous_commit_kuri=prev,
                     documents=list(documents), changed=list(changed), committed_at="t",
                     book=BK)
    if policy_stamp:            # the v2.2.0 stamp is an open YIP — graft it the way a stamped
        c["policy"] = policy_stamp   # writer would (schema-validated commits gain the field later)
    kuri = store.put(canonical_json(c).encode("utf-8"))
    return kuri, c


def _anchor(chain, store, *, granularity="AdHoc", documents=(), changed=(),
            attest_manifest=True, policy_stamp=None):
    """One anchored commit on a fresh fake chain, per the tier's real write shape: root+commit
    always land as arikuris (the pallet writes them itself); the manifest kuris land iff the tier
    batches them (`attest_manifest=False` models the broken-promise case)."""
    root = "blake3://" + "ab" * 32
    kuri, c = _commit(store, seq=0, documents=documents, changed=changed, to_root=root,
                      policy_stamp=policy_stamp)
    chain.policy["granularity"] = granularity
    chain.root, chain.head = root, kuri
    chain.arikuris |= {root, kuri}
    if attest_manifest:
        chain.arikuris |= {d["kuri"] for d in documents if d.get("change") != "removed"}
        if granularity == "Detailed":
            chain.arikuris |= {f["kuri"] for f in changed}
    return kuri, c


_DOCS = [{"path": "/a.txt", "kuri": "blake3://" + "01" * 32, "change": "added"},
         {"path": "/b.txt", "kuri": "blake3://" + "02" * 32, "change": "added"},
         {"path": "/gone.txt", "kuri": "blake3://" + "03" * 32, "change": "removed"}]
_FOLDERS = [{"path": "/", "kuri": "blake3://" + "0f" * 32}]


def test_empty_channel_is_ok(tmp_path):
    rep = verify_book(FakeChain(), _store(tmp_path), CID, book_uuid=BK)
    assert rep.ok and "empty channel" in rep.checked["anchored"]


def test_minimal_expects_nothing_beyond_root_and_commit(tmp_path):
    """The thin trust model: leaves off-chain is CORRECT on Minimal — a per-item check here would
    be the inverse false alarm."""
    store = _store(tmp_path)
    chain = FakeChain()
    _anchor(chain, store, granularity="Minimal", documents=_DOCS, attest_manifest=False)
    rep = verify_book(chain, store, CID, book_uuid=BK)
    assert rep.ok
    assert rep.checked["root_and_commit_attested"] == "ok"
    assert rep.checked["head_linkage"] == "ok"
    assert "no per-item promise" in rep.checked["manifest_attested"]


def test_content_clean_when_every_manifest_kuri_is_attested(tmp_path):
    store = _store(tmp_path)
    chain = FakeChain()
    _anchor(chain, store, granularity="Content", documents=_DOCS)
    rep = verify_book(chain, store, CID, book_uuid=BK)
    assert rep.ok and rep.checked["manifest_attested"].startswith("ok")


def test_content_flags_unattested_manifest_kuri(tmp_path):
    """THE false-all-clear fix: a Content channel whose commit promises leaves the chain never got
    must fail verification (a Minimal-shaped check would report clean)."""
    store = _store(tmp_path)
    chain = FakeChain()
    _anchor(chain, store, granularity="Content", documents=_DOCS, attest_manifest=False)
    rep = verify_book(chain, store, CID, book_uuid=BK)
    assert not rep.ok
    (v,) = [v for v in rep.violations if v["kind"] == "manifest_attested"]
    assert set(v["kuris"]) == {d["kuri"] for d in _DOCS if d["change"] != "removed"}


def test_removed_documents_are_not_promised(tmp_path):
    store = _store(tmp_path)
    chain = FakeChain()
    _anchor(chain, store, granularity="Content", documents=_DOCS)
    chain.arikuris.discard(_DOCS[2]["kuri"])          # the removed leaf was never batched
    assert verify_book(chain, store, CID, book_uuid=BK).ok


def test_detailed_also_promises_folder_yobjs(tmp_path):
    store = _store(tmp_path)
    chain = FakeChain()
    _anchor(chain, store, granularity="Detailed", documents=_DOCS, changed=_FOLDERS)
    assert verify_book(chain, store, CID, book_uuid=BK).ok
    chain.arikuris.discard(_FOLDERS[0]["kuri"])       # folder yObj missing → Detailed promise broken
    rep = verify_book(chain, store, CID, book_uuid=BK)
    assert not rep.ok and rep.violations[0]["kuris"] == [_FOLDERS[0]["kuri"]]
    # …but the SAME gap on Content is clean (folders only ride on Detailed)
    chain.policy["granularity"] = "Content"
    assert verify_book(chain, store, CID, book_uuid=BK).ok


def test_adhoc_makes_no_completeness_promise(tmp_path):
    store = _store(tmp_path)
    chain = FakeChain()
    _anchor(chain, store, granularity="AdHoc", documents=_DOCS, attest_manifest=False)
    rep = verify_book(chain, store, CID, book_uuid=BK)
    assert rep.ok and "no per-item promise" in rep.checked["manifest_attested"]


def test_policy_stamp_exempts_a_commit_built_under_a_lesser_tier(tmp_path):
    """A commit stamped `minimal` (v2.2.0) made no promise even though the channel is Content NOW —
    the migration rule ('verifiers must not start holding them to it') applied per commit."""
    store = _store(tmp_path)
    chain = FakeChain()
    _anchor(chain, store, granularity="Content", documents=_DOCS, attest_manifest=False,
            policy_stamp={"granularity": "minimal", "checkpoint_n": 1,
                          "write_model": "every_actant"})
    assert verify_book(chain, store, CID, book_uuid=BK).ok


def test_path_override_minimal_exempts_its_prefix(tmp_path):
    """A '/scratch/' → minimal override means those leaves legitimately never rode the batch; with
    the book policy in hand the verifier must not flag them."""
    docs = [{"path": "/scratch/tmp.bin", "kuri": "blake3://" + "04" * 32, "change": "added"},
            {"path": "/docs/keep.txt", "kuri": "blake3://" + "05" * 32, "change": "added"}]
    store = _store(tmp_path)
    chain = FakeChain()
    _anchor(chain, store, granularity="Content", documents=docs, attest_manifest=False)
    chain.arikuris.add(docs[1]["kuri"])               # only the kept leaf was batched
    policy = {"path_overrides": [{"prefix": "/scratch/", "granularity": "minimal"}]}
    assert verify_book(chain, store, CID, book_uuid=BK, book_policy=policy).ok
    # without the residue (no key — the watcher's view) the same book over-reports, documentedly
    assert not verify_book(chain, store, CID, book_uuid=BK).ok


def test_head_linkage_violation_when_commit_declares_another_root(tmp_path):
    store = _store(tmp_path)
    chain = FakeChain()
    _anchor(chain, store, granularity="Minimal")
    chain.root = "blake3://" + "ee" * 32              # chain says a root the head commit never declared
    chain.arikuris.add(chain.root)
    rep = verify_book(chain, store, CID, book_uuid=BK)
    assert not rep.ok and rep.violations[0]["kind"] == "head_linkage"


def test_manifest_walk_covers_history_and_max_commits_bounds_it(tmp_path):
    store = _store(tmp_path)
    chain = FakeChain()
    k0, _ = _commit(store, seq=0, documents=[_DOCS[0]], to_root="blake3://" + "aa" * 32)
    k1, _ = _commit(store, seq=1, documents=[_DOCS[1]], prev=k0,
                    from_root="blake3://" + "aa" * 32, to_root="blake3://" + "ab" * 32)
    chain.policy["granularity"] = "Content"
    chain.root, chain.head = "blake3://" + "ab" * 32, k1
    chain.arikuris = {chain.root, k0, k1, _DOCS[1]["kuri"]}   # older leaf NOT attested
    assert not verify_book(chain, store, CID, book_uuid=BK).ok          # full walk finds it
    assert verify_book(chain, store, CID, book_uuid=BK, max_commits=1).ok  # bounded walk stops first


def test_pending_tail_ok_inside_checkpoint_window_violation_without(tmp_path):
    """chain head == book head is only required at a flush — the same tail flips verdict with the
    checkpoint window."""
    store = _store(tmp_path)
    chain = FakeChain(committer="5Committer")
    anchored_kuri, _ = _anchor(chain, store, granularity="Minimal")
    pending_kuri, _ = _commit(store, seq=1, prev=anchored_kuri, from_root=chain.root,
                              to_root="blake3://" + "cc" * 32)
    windowed = {"checkpoint": {"every_n_commits": 10}}
    rep = verify_book(chain, store, CID, book_uuid=BK, book_head=pending_kuri,
                      book_policy=windowed)
    # unsigned pending on a single-committer channel is its own violation; the TAIL itself is fine
    assert rep.pending == [pending_kuri]
    assert rep.checked["pending_tail"].startswith("ok")
    rep2 = verify_book(chain, store, CID, book_uuid=BK, book_head=pending_kuri)  # no window
    assert not rep2.ok
    assert any(v["kind"] == "pending_tail" for v in rep2.violations)


def test_unsigned_pending_violates_single_committer_warns_every_actant(tmp_path):
    store = _store(tmp_path)
    chain = FakeChain(committer="5Committer")
    anchored_kuri, _ = _anchor(chain, store, granularity="Minimal")
    pending_kuri, _ = _commit(store, seq=1, prev=anchored_kuri, from_root=chain.root,
                              to_root="blake3://" + "cc" * 32)
    windowed = {"checkpoint": {"every_n_commits": 10}}
    rep = verify_book(chain, store, CID, book_uuid=BK, book_head=pending_kuri,
                      book_policy=windowed)
    assert any(v["kind"] == "pending_signatures" for v in rep.violations)   # single-committer: hard
    chain.policy["authorized_committer"] = None
    rep2 = verify_book(chain, store, CID, book_uuid=BK, book_head=pending_kuri)
    assert not any(v["kind"] == "pending_signatures" for v in rep2.violations)
    assert any(w["kind"] == "pending_signatures" for w in rep2.warnings)    # every-actant: warning


def test_pending_signed_by_committer_verifies_with_injected_verifier(tmp_path):
    class Keypair:
        ss58_address = "5Committer"

        @staticmethod
        def sign(message):
            return b"sig-over-" + message[:8]

    store = _store(tmp_path)
    chain = FakeChain(committer="5Committer")
    anchored_kuri, _ = _anchor(chain, store, granularity="Minimal")
    c = build_commit(seq=1, from_root=chain.root, to_root="blake3://" + "cc" * 32,
                     previous_commit_kuri=anchored_kuri, documents=[], changed=[],
                     committed_at="t", book=BK, signer=Keypair())
    pending_kuri = store.put(canonical_json(c).encode("utf-8"))

    def verifier(address, message, sig_hex):
        return bytes.fromhex(sig_hex) == b"sig-over-" + message[:8] and address == "5Committer"

    rep = verify_book(chain, store, CID, book_uuid=BK, book_head=pending_kuri,
                      book_policy={"checkpoint": {"every_n_commits": 10}},
                      signature_verifier=verifier)
    assert rep.ok, rep.violations
    # a signer who is NOT the committer is a violation even with a valid signature
    chain.policy["authorized_committer"] = "5SomeoneElse"
    rep2 = verify_book(chain, store, CID, book_uuid=BK, book_head=pending_kuri,
                       book_policy={"checkpoint": {"every_n_commits": 10}},
                       signature_verifier=verifier)
    assert any(v["kind"] == "pending_signatures" for v in rep2.violations)


def test_divergent_book_head_is_flagged(tmp_path):
    """A book head that does NOT descend from the chain head is divergence — the revocable zone
    exercised; the chain wins."""
    store = _store(tmp_path)
    chain = FakeChain()
    _anchor(chain, store, granularity="Minimal")
    stray, _ = _commit(store, seq=5, to_root="blake3://" + "dd" * 32)   # no lineage to the anchor
    rep = verify_book(chain, store, CID, book_uuid=BK, book_head=stray)
    assert not rep.ok and any(v["kind"] == "pending_tail" and "divergence" in v["detail"]
                              for v in rep.violations)


def test_anchor_lag_bound(tmp_path):
    store = _store(tmp_path)
    chain = FakeChain(max_anchor_lag=600)
    _anchor(chain, store, granularity="Minimal")
    assert verify_book(chain, store, CID, book_uuid=BK, anchor_lag_blocks=599).ok
    rep = verify_book(chain, store, CID, book_uuid=BK, anchor_lag_blocks=601)
    assert not rep.ok and rep.violations[0]["kind"] == "anchor_lag"
    # no bound on-chain → lag is not evaluated
    chain.policy["max_anchor_lag"] = None
    assert verify_book(chain, store, CID, book_uuid=BK, anchor_lag_blocks=10_000).ok


def test_at_head_verifies_a_snapshot_without_live_equality(tmp_path):
    """Accession fixity's mode: an accessioned medium at an OLDER anchor is not thereby rotten —
    the snapshot's own root+commit must be chain-attested, live-head equality is skipped."""
    store = _store(tmp_path)
    chain = FakeChain()
    old_kuri, old_c = _anchor(chain, store, granularity="Minimal")
    old_root = old_c["root_kuri"]
    new_root = "blake3://" + "ff" * 32
    new_kuri, _ = _commit(store, seq=1, prev=old_kuri, from_root=old_root, to_root=new_root)
    chain.root, chain.head = new_root, new_kuri
    chain.arikuris |= {new_root, new_kuri}
    rep = verify_book(chain, store, CID, book_uuid=BK, at_head=old_kuri)
    assert rep.ok, rep.violations
    # a snapshot whose kuris the chain never attested DOES fail
    chain.arikuris.discard(old_root)
    assert not verify_book(chain, store, CID, book_uuid=BK, at_head=old_kuri).ok
