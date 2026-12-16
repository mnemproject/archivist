"""R4: verifiable resolution. A host proves path→kuri with the folder authentication path; a lite client
verifies it against the on-chain root with no store and no trust. Forged/stale/wrong-root proofs fail."""
import json

import pytest

from content.navigate import NotInTree
from content.proof import ProofError, prove_resolution, verify_resolution
from content.store import ContentStore, LocalDirBackend, blake3_kuri
from content.tree import LIST_YTYPE


def folder(items):
    yobj = {"ytype": LIST_YTYPE, "items": [
        {"yobj_name": n, "yobj_label": n, "ytype": LIST_YTYPE if f else "ydoc", "kuri": k, "size": 0}
        for (n, k, f) in items]}
    data = json.dumps(yobj, sort_keys=True).encode()
    return data, blake3_kuri(data)


def tree(tmp_path):
    """root → docs/ → a.txt(leaf). Returns (store, root_kuri, docs_kuri, leaf_kuri)."""
    store = ContentStore(LocalDirBackend(tmp_path))
    leaf = b"the file bytes"; lk = blake3_kuri(leaf)
    docs_data, docs_k = folder([("a.txt", lk, False)])
    root_data, rk = folder([("docs", docs_k, True)])
    for b in (leaf, docs_data, root_data):
        store.put(b)
    return store, rk, docs_k, lk


def test_prove_then_verify_round_trips_to_the_leaf(tmp_path):
    store, rk, docs_k, lk = tree(tmp_path)
    proof = prove_resolution(store, rk, "/docs/a.txt")
    assert proof.leaf_kuri == lk
    assert verify_resolution(rk, "/docs/a.txt", proof.folders) == lk     # trustless, no store


def test_verify_resolves_a_folder(tmp_path):
    store, rk, docs_k, lk = tree(tmp_path)
    proof = prove_resolution(store, rk, "/docs")
    assert verify_resolution(rk, "/docs", proof.folders) == docs_k


def test_root_path_returns_root_with_empty_proof(tmp_path):
    store, rk, docs_k, lk = tree(tmp_path)
    assert verify_resolution(rk, "/", []) == rk


def test_tampered_folder_fails_verification(tmp_path):
    store, rk, docs_k, lk = tree(tmp_path)
    proof = prove_resolution(store, rk, "/docs/a.txt")
    forged = list(proof.folders)
    forged[1] = forged[1] + b" "          # flip the docs folder → its hash no longer matches
    with pytest.raises(ProofError):
        verify_resolution(rk, "/docs/a.txt", forged)


def test_wrong_root_anchor_fails(tmp_path):
    store, rk, docs_k, lk = tree(tmp_path)
    proof = prove_resolution(store, rk, "/docs/a.txt")
    with pytest.raises(ProofError):       # a client that holds a DIFFERENT on-chain root rejects the proof
        verify_resolution("blake3://" + "00" * 32, "/docs/a.txt", proof.folders)


def test_forged_child_kuri_cannot_pass(tmp_path):
    """A prover that swaps the root for one pointing 'a.txt'→EVIL can't: the swapped root won't hash to the
    real on-chain root_kuri."""
    store, rk, docs_k, lk = tree(tmp_path)
    evil_docs, _ = folder([("a.txt", "blake3://" + "ee" * 32, False)])
    evil_root, _ = folder([("docs", blake3_kuri(evil_docs), True)])
    with pytest.raises(ProofError):
        verify_resolution(rk, "/docs/a.txt", [evil_root, evil_docs])    # anchored at the REAL rk → fails


def test_prove_missing_path_raises(tmp_path):
    store, rk, docs_k, lk = tree(tmp_path)
    with pytest.raises(NotInTree):
        prove_resolution(store, rk, "/docs/missing.txt")
