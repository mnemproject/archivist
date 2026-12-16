"""Phase 4 (4d): transfer / migrate — a MOVE is a verified copy followed by a release. `safe_migrate`
copies the book to the destination medium, verifies the destination re-derives the root, and only THEN
deletes the source blobs. The inventory records follow: the destination becomes the live record, the
source is demoted to `decommissioned`.

The load-bearing invariant has its own test: when the destination can't be verified complete, NOTHING is
released — the source stays whole and its record untouched. The last copy is never dropped before the new
one verifies."""
from _invkit import book_store, make_book
from content.replicate import tree_closure, verify_present
from content.store import ContentStore, LocalDirBackend
from content.storage import build_storage
from physical.preservation import MigrationResult, migrate_book

BOOK = "mnem://BK/objects/"


def _accession(inv, root, *, serial="WD-1"):
    rec = build_storage("harddisk", status="online", fixity_anchor=root, stores=BOOK,
                        serial_number=serial, accessioned_at="2026-06-27", media_lifetime="P5Y")
    inv.put_asset(rec["uuid"], rec, signer="op")
    return rec["uuid"]


def test_migrate_promotes_destination_and_decommissions_source(tmp_path):
    inv = make_book(tmp_path / "inv")
    src, root = book_store(tmp_path / "src")
    dest = book_store(tmp_path / "dest", leaves=[])[0]
    closure = tree_closure(src, root)
    source_acc = _accession(inv, root, serial="WD-1")

    res = migrate_book(inv, source_accession=source_acc, src_store=src, dest_store=dest,
                       dest_storage_kind="harddisk", signer="op", dest_serial_number="WD-2")

    assert isinstance(res, MigrationResult) and res.done and res.dest_accession
    # destination medium holds the complete tree; the source medium was released (the "move")
    assert verify_present(dest, closure) == set()
    assert all(not src.has(k) for k in closure)
    # records follow: destination live (online), source decommissioned
    assert inv.get_asset(res.dest_accession)["status"] == "online"
    assert inv.get_asset(source_acc)["status"] == "decommissioned"


def test_incomplete_destination_never_drops_the_last_copy(tmp_path):
    # a destination that drops writes -> verify fails -> migrate must release NOTHING and touch no record
    class LossyStore(ContentStore):
        def put(self, data):
            return self.hasher(bytes(data))   # compute the kuri but DON'T persist (a bad dest)

    inv = make_book(tmp_path / "inv")
    src, root = book_store(tmp_path / "src")
    dest = LossyStore(LocalDirBackend(tmp_path / "dest"))
    closure = tree_closure(src, root)
    source_acc = _accession(inv, root, serial="WD-1")

    res = migrate_book(inv, source_accession=source_acc, src_store=src, dest_store=dest,
                       dest_storage_kind="harddisk", signer="op", dest_serial_number="WD-2")

    assert not res.done and res.blocked and res.dest_accession is None
    assert all(src.has(k) for k in closure)                  # the source copy is fully INTACT — not dropped
    assert inv.get_asset(source_acc)["status"] == "online"   # the source record is untouched
