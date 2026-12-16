"""A3: reconcile the LOCAL panel against the on-chain inventory BOOK. The run diverged — the panel said
2 devices/2 copies while the book said 1/1 — because growth was filed to the panel but not the book.
`PrincipalBook.assets_by_folder()` reads the book truth; `reconcile_inventory(panel, book)` flags drift."""
import importlib.util
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))

from bootstrap.plan import default_config  # noqa: E402
from bootstrap.stack import build_stack  # noqa: E402
from content.storage import build_storage  # noqa: E402
from content.device import build_device  # noqa: E402
from _metarium_fake import MetariumFake  # noqa: E402

_OPS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "ops", "operator-status.py")
_spec = importlib.util.spec_from_file_location("operator_status", _OPS)
opstat = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(opstat)


def _stack(tmp_path):
    chain = MetariumFake()
    cfg = default_config("local", storage_dir=str(tmp_path / "c"), index_db_path=str(tmp_path / "i.db"),
                         inventory_channel_id=1, inventory_book_uuid="INV")
    stack = build_stack(cfg, chain_client=chain, content_key=b"k" * 32)
    chain.actants[1] = {"op"}
    return stack


def test_book_and_panel_in_sync_is_not_divergent(tmp_path):
    stack = _stack(tmp_path)
    stack.inventory.put_asset("dev-1", build_device("compute_host", name="dev-1"), signer="op")
    stack.inventory.put_asset("disk-1", build_storage("harddisk", serial_number="SN1"), signer="op")
    stack.inventory.anchor(signer="op", committed_at="t")
    book = stack.inventory.assets_by_folder()
    assert book["devices"] == ["dev-1"] and book["storage"] == ["disk-1"]
    panel = {"devices": ["dev-1"], "storage": ["disk-1"]}        # the panel matches the book
    assert opstat.reconcile_inventory(panel, book)["divergent"] is False


def test_panel_claims_growth_not_in_the_book(tmp_path):
    """The run's exact failure: the panel records a cloud device the book never got."""
    stack = _stack(tmp_path)
    stack.inventory.put_asset("dev-1", build_device("compute_host", name="dev-1"), signer="op")
    stack.inventory.anchor(signer="op", committed_at="t")
    book = stack.inventory.assets_by_folder()
    panel = {"devices": ["dev-1", "berlin-vm"]}                  # panel claims a 2nd device the book lacks
    r = opstat.reconcile_inventory(panel, book)
    assert r["divergent"] and r["folders"]["devices"]["only_in_panel"] == ["berlin-vm"]
    assert any("berlin-vm" in a for a in r["attention"])


def test_stale_panel_missing_an_on_chain_record(tmp_path):
    stack = _stack(tmp_path)
    stack.inventory.put_asset("dev-1", build_device("compute_host", name="dev-1"), signer="op")
    stack.inventory.put_asset("dev-2", build_device("compute_host", name="dev-2"), signer="op")
    stack.inventory.anchor(signer="op", committed_at="t")
    book = stack.inventory.assets_by_folder()
    r = opstat.reconcile_inventory({"devices": ["dev-1"]}, book)  # panel forgot dev-2
    assert r["divergent"] and r["folders"]["devices"]["only_in_book"] == ["dev-2"]


def test_record_growth_keeps_book_and_panel_reconciled(tmp_path):
    """After record_growth (file + anchor), a panel built from the same ids reconciles cleanly — the fix."""
    from physical.bootstrap import record_growth

    stack = _stack(tmp_path)
    stack.inventory.put_asset("dev-1", build_device("compute_host", name="dev-1"), signer="op")
    stack.inventory.anchor(signer="op", committed_at="t")
    record_growth(stack.inventory, signer="op", committed_at="t",
                  devices=[("berlin-vm", build_device("compute_host", name="berlin-vm"))])
    book = stack.inventory.assets_by_folder()
    panel = {"devices": ["dev-1", "berlin-vm"]}                  # the panel now matches because we FILED it
    assert opstat.reconcile_inventory(panel, book)["divergent"] is False
