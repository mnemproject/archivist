"""Phase 4 (4c): replicate — copy a book by `root_kuri` to a second medium and record the REPLICA. The
copy self-verifies (content-addressed), the replica record is online with the SAME fixity anchor and the
destination medium's own identity, and it carries an `identity:replicates` edge → the source record (one
authoritative direction). Replica count goes from 1 to 2 — the first durability invariant."""
from _invkit import book_store, make_book
from content.replicate import tree_closure, verify_present
from content.storage import build_storage
from physical.preservation import REPLICATES, ReplicaResult, replicate_book

BOOK = "mnem://BK/objects/"


def _accession(inv, root, *, serial="WD-1"):
    rec = build_storage("harddisk", status="online", fixity_anchor=root, stores=BOOK,
                        serial_number=serial, accessioned_at="2026-06-27", media_lifetime="P5Y")
    inv.put_asset(rec["uuid"], rec, signer="op")
    return rec["uuid"]


def test_replicate_copies_the_book_and_records_a_replica(tmp_path):
    inv = make_book(tmp_path / "inv")
    src, root = book_store(tmp_path / "src")
    dest = book_store(tmp_path / "dest", leaves=[])[0]      # an empty destination medium
    source_acc = _accession(inv, root, serial="WD-1")

    res = replicate_book(inv, source_accession=source_acc, src_store=src, dest_store=dest,
                         dest_storage_kind="harddisk", signer="op", dest_serial_number="WD-2",
                         within="mnem://INV/objects/locations/x/y/z.yobj")

    assert isinstance(res, ReplicaResult) and res.complete
    # the destination medium now holds the whole tree, self-verified
    assert verify_present(dest, tree_closure(src, root)) == set()
    # a distinct replica record, online, same fixity anchor, the dest medium's identity
    assert res.accession_number != source_acc
    replica = inv.get_asset(res.accession_number)
    assert replica["status"] == "online" and replica["fixity_anchor"] == root
    assert replica["serial_number"] == "WD-2"


def test_replica_carries_an_identity_replicates_edge_to_the_source(tmp_path):
    inv = make_book(tmp_path / "inv")
    src, root = book_store(tmp_path / "src")
    dest = book_store(tmp_path / "dest", leaves=[])[0]
    source_acc = _accession(inv, root, serial="WD-1")

    res = replicate_book(inv, source_accession=source_acc, src_store=src, dest_store=dest,
                         dest_storage_kind="harddisk", signer="op", dest_serial_number="WD-2")

    replica = inv.get_asset(res.accession_number)
    edges = {(e["predicate"], e["yobj"]) for e in replica["graph"]}
    assert (REPLICATES, inv.permalink(source_acc)) in edges     # one authoritative direction
    # the replica still records WHICH book it holds (carried over from the source)
    assert any(e["predicate"] == "custody:storedOn" and e["yobj"] == BOOK for e in replica["graph"])


def test_replicate_is_idempotent(tmp_path):
    inv = make_book(tmp_path / "inv")
    src, root = book_store(tmp_path / "src")
    dest = book_store(tmp_path / "dest", leaves=[])[0]
    source_acc = _accession(inv, root, serial="WD-1")
    replicate_book(inv, source_accession=source_acc, src_store=src, dest_store=dest,
                   dest_storage_kind="harddisk", signer="op", dest_serial_number="WD-2")
    # a second pass copies nothing new but still verifies complete
    again = replicate_book(inv, source_accession=source_acc, src_store=src, dest_store=dest,
                           dest_storage_kind="harddisk", signer="op", dest_serial_number="WD-2")
    assert again.complete and again.report.copied == 0
