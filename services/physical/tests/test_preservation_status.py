"""Phase 4 (4e): offline / online — flip a medium's `storage.status` by filing a NEW storage-record
version (never a mutation in place). Going offline is shelved-but-findable: the record and its
`spatial:within` location edge remain, so the location chain still resolves where to physically go fetch
the medium. Round-trips back online."""
import pytest

from _invkit import make_book
from content.storage import WITHIN, build_storage
from physical.preservation import go_offline, go_online, set_storage_status

BOOK = "mnem://BK/objects/"
ROOT = "blake3://" + "cd" * 32
LOC = "mnem://INV/objects/locations/1c/77/rack73.yobj"


def _accession(inv, *, status="online"):
    rec = build_storage("harddisk", status=status, fixity_anchor=ROOT, stores=BOOK, within=LOC,
                        serial_number="WD-1", accessioned_at="2026-06-27", media_lifetime="P5Y")
    inv.put_asset(rec["uuid"], rec, signer="op")
    return rec["uuid"]


def test_offline_then_online_round_trips_via_new_versions(tmp_path):
    inv = make_book(tmp_path / "inv")
    acc = _accession(inv, status="online")

    k_off = go_offline(inv, acc, signer="op")
    assert inv.get_asset(acc)["status"] == "offline"
    assert k_off in inv.history(acc) and len(inv.history(acc)) == 2   # a NEW version, not a mutation

    k_on = go_online(inv, acc, signer="op")
    assert inv.get_asset(acc)["status"] == "online"
    assert k_on != k_off and len(inv.history(acc)) == 3


def test_offline_stays_findable_via_the_location_chain(tmp_path):
    inv = make_book(tmp_path / "inv")
    acc = _accession(inv, status="online")
    go_offline(inv, acc, signer="op")
    rec = inv.get_asset(acc)
    # the record + its spatial:within edge remain -> the location chain still resolves where to go
    assert any(e["predicate"] == WITHIN and e["yobj"] == LOC for e in rec["graph"])
    assert rec["fixity_anchor"] == ROOT                              # still re-derivable on remount


def test_set_storage_status_rejects_an_unknown_status(tmp_path):
    inv = make_book(tmp_path / "inv")
    acc = _accession(inv)
    with pytest.raises(ValueError):
        set_storage_status(inv, acc, "melted", signer="op")
