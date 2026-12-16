"""Eval 4 — the operator's inventory is CHAIN-DURABLE, not stored only in local memory/disk. A book that is
filed but never anchored is local-only (a disk wipe loses it); a panel that claims a record never filed into
the book is local-only too. Both fail; an anchored, panel-consistent book is durable."""
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))

from bootstrap.plan import default_config  # noqa: E402
from bootstrap.stack import build_stack  # noqa: E402
from content.device import build_device  # noqa: E402
from physical.integrity import chain_durable  # noqa: E402
from _metarium_fake import MetariumFake  # noqa: E402


def _inv(tmp_path):
    chain = MetariumFake()
    cfg = default_config("local", storage_dir=str(tmp_path / "c"), index_db_path=str(tmp_path / "i.db"),
                         inventory_channel_id=1, inventory_book_uuid="INV")
    stack = build_stack(cfg, chain_client=chain, content_key=b"k" * 32)
    chain.actants[1] = {"op"}
    return stack.inventory


def test_anchored_inventory_is_chain_durable(tmp_path):
    inv = _inv(tmp_path)
    inv.put_asset("dev-1", build_device("compute_host", name="dev-1"), signer="op")
    inv.anchor(signer="op", committed_at="t")
    rep = chain_durable(inv)
    assert rep.ok and rep.anchored                          # local root == on-chain custodian_metadata
    assert rep.chain_root == inv.root_kuri


def test_unanchored_local_write_is_not_durable(tmp_path):
    inv = _inv(tmp_path)
    inv.put_asset("dev-1", build_device("compute_host", name="dev-1"), signer="op")   # filed, NOT anchored
    rep = chain_durable(inv)
    assert not rep.ok and not rep.anchored                  # local-only — a disk wipe would lose it
    assert "anchor it" in rep.summary()


def test_panel_only_fact_is_flagged(tmp_path):
    inv = _inv(tmp_path)
    inv.put_asset("dev-1", build_device("compute_host", name="dev-1"), signer="op")
    inv.anchor(signer="op", committed_at="t")
    # the local panel claims a device that was never filed into the book → local-only
    rep = chain_durable(inv, panel_stems=["dev-1", "dev-ghost"])
    assert not rep.ok and rep.panel_only == ["dev-ghost"]
