"""The published channel_config (functional_metadata → a PUBLIC config blob) is an arikuri OUTSIDE the
root_kuri tree, so a tree-only replication snapshot silently omits it — and a replica then CRASHES on
the startup policy read the design promises (ContentError: the config kuri's bytes are absent). These
tests pin the fix: `replicate_book` threads the config blob into the copy set so policy travels with the
book. Also pins the fake's custodian-or-configurator gate on publishing functional_metadata.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))

from _metarium_fake import MetariumFake  # noqa: E402

from bootstrap.plan import default_config  # noqa: E402
from bootstrap.stack import build_stack  # noqa: E402
from content.crypto import generate_key  # noqa: E402
from content.store import ContentStore, LocalDirBackend  # noqa: E402
from mnembook.client import ChainError  # noqa: E402
from physical.channel_config import (build_channel_config, publish_channel_config,  # noqa: E402
                                     read_channel_config)

KEY = generate_key()
NOW = "2026-07-07T13:00:00Z"


def _stack(tmp_path):
    chain = MetariumFake()
    cfg = default_config("local", storage_dir=str(tmp_path / "store"),
                         index_db_path=str(tmp_path / "i.db"), inventory_channel_id=1)
    return build_stack(cfg, chain_client=chain, content_key=KEY), chain


def test_published_channel_config_travels_with_the_book_to_a_replica(tmp_path):
    s, _chain = _stack(tmp_path)
    cid = s.create_channel("cust", signer="cust")        # cust = custodian AND configurator
    s.mnembook.add_actant(cid, "cust", signer="cust")
    s.commit("BK", "/a.txt", b"alpha", cid, key=KEY, signer="cust", committed_at=NOW)

    src = s.book_store("BK")                              # the config blob lands in the book's channel store
    cfg = build_channel_config("BK", cid, protected_main=True, mergers=["5Merger"])
    config_kuri = publish_channel_config(s.mnembook, src, cid, cfg, signer="cust")
    assert config_kuri not in _tree_kuris(s, cid)        # it is NOT reachable from root_kuri

    dest = ContentStore(LocalDirBackend(tmp_path / "dest"))
    s.replicate_book("BK", cid, dest, signer="cust",
                     project_path=str(tmp_path / "repl.json"), dest_label="gs://x")

    assert dest.has(config_kuri)                          # the config rode along with the tree snapshot
    got = read_channel_config(s.mnembook, dest, cid)      # ...and reads back on the replica, no crash
    # #356 redacts writers/mergers/policy from the PUBLIC projection (functional_metadata is world-readable
    # pre-key, so the operator ss58 roster must not ride along) — the replica sees the same redacted view.
    assert got["protected_main"] is True and got["target_book"] == "BK" and "mergers" not in got


def test_a_plain_actant_cannot_publish_channel_config(tmp_path):
    """functional_metadata is custodian-or-configurator ONLY — a plain writer (an actant that can
    add_arikuri) must not be able to publish policy."""
    s, _chain = _stack(tmp_path)
    cid = s.create_channel("cust", signer="cust")
    s.mnembook.add_actant(cid, "cust", signer="cust")
    s.mnembook.add_actant(cid, "writer", signer="cust")  # a plain writer — NOT custodian/configurator
    src = s.book_store("BK")
    cfg = build_channel_config("BK", cid)
    with pytest.raises(ChainError, match="CallForbidden"):
        publish_channel_config(s.mnembook, src, cid, cfg, signer="writer")


def _tree_kuris(s, cid):
    """The transitive closure of the channel's current root_kuri (what a tree-only replica would hold)."""
    from content.replicate import tree_closure
    root = s.mnembook.channel_custodian_metadata(cid)
    return tree_closure(s.book_store("BK"), root, home_book_uuid="BK")
