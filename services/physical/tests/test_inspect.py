"""Slice 4: the book-level read primitives (content.inspect) — browse/show over a real persisted book.
Structure is plaintext (read_root, no key); leaves are sealed (walk_records/read_record, decrypted). These
are what browse-inventory.py hand-rolled, now reusable for ANY mnembook."""
from content import inspect
from content.factory import make_yobj
from content.principal import build_principal

from _invkit import make_book


def _populated(tmp_path):
    b = make_book(tmp_path / "c")
    b.put_asset("p-1", build_principal("op", "person", {"a": "S"}), signer="c")
    b.put_asset("dev-1", make_yobj("device", device_kind="compute_host", name="host-1"), signer="c")
    b.put_asset("stg-1", make_yobj("storage", storage_kind="harddisk", name="disk-1"), signer="c")
    return b


def test_read_root_is_plaintext_structure(tmp_path):
    b = _populated(tmp_path)
    root = inspect.read_root(b._tree)                      # NO key — structure is plaintext
    assert root["ytype"] == "/ytypes/list/"
    folders = {it["yobj_name"] for it in root["items"]}
    assert {"devices", "storage", "principals"} <= folders
    assert "uuid" in root                                  # the root yObj now carries a uuid (slice 2 fix)


def test_walk_records_decrypts_every_leaf(tmp_path):
    b = _populated(tmp_path)
    by_ytype = {y["ytype"] for _p, y in inspect.walk_records(b._tree, key=b.key)}
    assert by_ytype == {"/ytypes/principal/", "/ytypes/device/", "/ytypes/storage/"}


def test_read_record_at_path(tmp_path):
    b = _populated(tmp_path)
    path = next(p for p, _k in b._tree.walk() if "/devices/" in p)
    rec = inspect.read_record(b._tree, path, key=b.key)
    assert rec["ytype"] == "/ytypes/device/" and rec["name"] == "host-1"
