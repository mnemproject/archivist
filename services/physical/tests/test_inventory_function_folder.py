"""Phase 3d — function determines the folder; a medium is catalogued ONCE.

What an object DOES (its custody function, carried by its ytype) decides the single folder it lives in.
A storage medium that content is `custody:storedOn` is catalogued in `storage/`; the same medium can NOT
also be catalogued in `devices/`. Re-filing the same asset in its existing folder is a normal update;
re-filing it under a DIFFERENT folder is rejected — one object, one folder, one kuri.
"""
import pytest

from content.factory import make_yobj

from physical.inventory import AlreadyCataloguedError

from _invkit import make_book, sqlite_repo

# the SAME medium described two ways — schema-valid records (the validation gate runs before the
# one-folder guard), so what's under test is purely function→folder + the catalogued-once rule.
DISK_AS_STORAGE = make_yobj("storage", storage_kind="harddisk", name="archive-01", status="archived")
DISK_AS_DEVICE = make_yobj("device", device_kind="other", name="archive-01")


def test_update_within_the_same_folder_is_allowed(tmp_path):
    b = make_book(tmp_path / "c")
    b.put_asset("disk-1", DISK_AS_STORAGE, signer="c")
    b.put_asset("disk-1", {**DISK_AS_STORAGE, "status": "lost"}, signer="c")   # same folder → update
    assert b.get_asset("disk-1")["status"] == "lost"


def test_same_medium_cannot_be_catalogued_in_two_folders(tmp_path):
    b = make_book(tmp_path / "c")
    b.put_asset("disk-1", DISK_AS_STORAGE, signer="c")          # catalogued in storage/
    with pytest.raises(AlreadyCataloguedError, match="storage"):
        b.put_asset("disk-1", DISK_AS_DEVICE, signer="c")       # cannot duplicate under devices/
    assert b.get_asset("disk-1")["ytype"] == "/ytypes/storage/"  # the storage entry is untouched


def test_conflict_is_enforced_after_restart(tmp_path):
    content_dir, db = tmp_path / "content", tmp_path / "index.db"
    b = make_book(content_dir, repository=sqlite_repo(db))
    b.put_asset("disk-1", DISK_AS_STORAGE, signer="c")

    b2 = make_book(content_dir, repository=sqlite_repo(db))
    b2.resume()
    with pytest.raises(AlreadyCataloguedError):
        b2.put_asset("disk-1", DISK_AS_DEVICE, signer="c")      # the once-only rule survives reload


def test_distinct_keys_in_distinct_folders_are_fine(tmp_path):
    b = make_book(tmp_path / "c")
    b.put_asset("disk-1", DISK_AS_STORAGE, signer="c")
    b.put_asset("node-1", DISK_AS_DEVICE, signer="c")           # a different asset → its own folder
    assert b.get_asset("disk-1")["ytype"] == "/ytypes/storage/"
    assert b.get_asset("node-1")["ytype"] == "/ytypes/device/"
