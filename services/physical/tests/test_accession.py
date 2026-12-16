"""Phase 4 (4a): accession — file a storage record bound to a book@root (custody:storedOn + fixity
anchor), placed within a location (spatial:within), and render its QR. Uses a REAL persisted
PrincipalBook (the Phase 3 stack); the accession number is the storage yObj's uuid."""
import pytest

from _invkit import make_book
from content.location import build_location
from physical.accession import AccessionRecord, accession

ROOT = "blake3://" + "cd" * 32
BOOK = "mnem://BK/objects/"


def test_files_storage_record_bound_to_book_and_placed_in_location(tmp_path):
    inv = make_book(tmp_path / "c", channel_id=1, book_uuid="INV")
    rec = accession(inv, stores=BOOK, root_kuri=ROOT, storage_kind="harddisk", signer="op",
                    serial_number="WD-ABC123", accessioned_at="2026-06-27", media_lifetime="P5Y",
                    location=build_location("rack", label="rack 73"), render_qr=False)
    assert isinstance(rec, AccessionRecord) and rec.accession_number
    s = inv.get_asset(rec.accession_number)                 # re-reads through the persisted tree
    assert s["ytype"] == "/ytypes/storage/" and s["fixity_anchor"] == ROOT
    preds = {e["predicate"] for e in s["graph"]}
    assert "custody:storedOn" in preds and "spatial:within" in preds   # bound to book + placed in location


def test_accession_number_is_the_storage_uuid(tmp_path):
    inv = make_book(tmp_path / "c")
    rec = accession(inv, stores=BOOK, root_kuri=ROOT, storage_kind="vault", signer="op",
                    serial_number="V1", render_qr=False)
    assert inv.get_asset(rec.accession_number)["uuid"] == rec.accession_number


def test_accession_renders_a_qr(tmp_path):
    pytest.importorskip("qrcode")
    inv = make_book(tmp_path / "c")
    rec = accession(inv, stores=BOOK, root_kuri=ROOT, storage_kind="harddisk", signer="op",
                    serial_number="S1", within="mnem://INV/objects/locations/x/y/z.yobj")
    assert rec.qr_png[:8] == b"\x89PNG\r\n\x1a\n"           # a real PNG of the stable permalink


def test_survives_restart(tmp_path):
    # accession through one book; a SECOND book over the same store + db resumes and still reads it
    db = tmp_path / "i.db"
    inv = make_book(tmp_path / "c", repository=__import__("_invkit").sqlite_repo(db))
    rec = accession(inv, stores=BOOK, root_kuri=ROOT, storage_kind="tape", signer="op",
                    serial_number="T1", render_qr=False)
    inv2 = make_book(tmp_path / "c", repository=__import__("_invkit").sqlite_repo(db))
    assert inv2.resume()
    assert inv2.get_asset(rec.accession_number)["storage_kind"] == "tape"
