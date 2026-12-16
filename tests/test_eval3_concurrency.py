"""Eval-3 (concurrency): TWO actants write to the same mnembook. The per-channel commit-thread lock +
the custodian-metadata compare-and-swap must serialize them so the tree is NOT corrupted, commits are
recorded one after the other, and each commit is based off the previous root_kuri.

Driven by a fake that faithfully models the pallet's lock + CAS + arikuris + actant gate, so two
contending writers behave like the real chain. (`ops/live-e2e-eval.py` demonstrates the same on the
real mnemchain; this is the deterministic, always-run proof.)
"""
import json

import pytest

from _metarium_fake import MetariumFake

from bootstrap.plan import default_config
from bootstrap.stack import build_stack
from content.crypto import generate_key
from content.navigate import walk_leaves
from mnembook.client import ChainError

KEY = generate_key()


def test_two_actants_serialize_and_do_not_corrupt_the_tree(tmp_path):
    chain = MetariumFake()
    store_dir, db = str(tmp_path / "store"), str(tmp_path / "i.db")

    def site():  # two SITE writers sharing the SAME chain + store + index (two actants, one mnembook)
        cfg = default_config("local", storage_dir=store_dir, index_db_path=db, inventory_channel_id=1)
        return build_stack(cfg, chain_client=chain, content_key=KEY)

    a, b = site(), site()
    cid = a.mnembook.create_channel("A", signer="A")
    a.add_actant(cid, "A", signer="A")
    a.add_actant(cid, "B", signer="A")

    # A commits first: empty -> root1
    _, root1, c1 = a.commit("BK", "a.txt", b"alpha", cid, key=KEY, signer="A", committed_at="t1")
    assert chain.custodian_metadata[cid] == root1 and chain.locked_by[cid] is None

    # (1) MUTUAL EXCLUSION: while A holds the lock, B cannot acquire it
    a.mnembook.request_commit_lock(cid, signer="A")
    with pytest.raises(ChainError) as exc:
        b.mnembook.request_commit_lock(cid, signer="B")
    assert "AlreadyLocked" in str(exc.value)
    a.mnembook.release_commit_lock(cid, signer="A")

    # (2) STALE-WRITE REJECTION: B holds the lock but anchors off a stale from_kuri -> CAS rejects it
    b.mnembook.request_commit_lock(cid, signer="B")
    with pytest.raises(ChainError) as exc:
        b.mnembook.update_custodian_metadata(cid, from_kuri="", to_kuri=root1, commit_kuri=root1,
                                             signer="B", release_lock=True)   # "" != current root1
    assert "Mismatch" in str(exc.value)
    b.mnembook.release_commit_lock(cid, signer="B")

    # (3) CORRECT SERIALIZED COMMIT: B re-reads root1, builds ON A's tree -> root2, chained off root1/c1
    _, root2, c2 = b.commit("BK", "b.txt", b"beta", cid, key=KEY, signer="B", committed_at="t2")
    assert root2 not in ("", root1) and chain.custodian_metadata[cid] == root2 and chain.locked_by[cid] is None

    # NO CORRUPTION / NO LOST UPDATE: the final tree has BOTH actants' leaves
    assert set(dict(walk_leaves(b.book_store("BK"), root2))) == {"/a.txt", "/b.txt"}
    # the commits are recorded one after the other, each based off the previous root
    commit2 = json.loads(b.book_store("BK").get(c2).decode("utf-8"))
    assert commit2["from_root_kuri"] == root1        # B's commit is based off A's root
    assert commit2["previous_commit_kuri"] == c1     # chained to A's commit (via the on-chain head)
