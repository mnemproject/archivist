"""Slice S3: physical-object QR labels — QR of the stable inventory permalink + a caption built
from the asset's CURRENT yObj. Printed once, always shows live state."""
import pytest

from content.device import build_device
from content.storage import build_storage
from physical.labels import asset_label, asset_label_png, render_qr_png

from _invkit import make_book


def book(tmp_path, **kw):
    return make_book(tmp_path / "c", channel_id=1, book_uuid=kw.get("book_uuid", "INV"))


# canonical storage record (harddisk = a storage_kind; the distinct /ytypes/harddisk/ type was retired)
HD = build_storage("harddisk", name="archive-01", make="WD", model="8TB", serial_number="WX1",
                   status="archived")


def test_asset_label_caption_and_permalink(tmp_path):
    b = book(tmp_path, book_uuid="INV9")
    b.put_asset("disk-1", HD, signer="c")
    lbl = asset_label(b, "disk-1")
    assert lbl.permalink == "mnem://INV9/objects/assets/disk-1.yobj"
    assert lbl.caption["status"] == "archived" and lbl.caption["serial_number"] == "WX1"
    assert lbl.caption["ytype"] == "/ytypes/storage/"


def test_label_reflects_latest_state(tmp_path):
    b = book(tmp_path)
    b.put_asset("disk-1", {**HD, "status": "online"}, signer="c")
    b.put_asset("disk-1", {**HD, "status": "lost"}, signer="c")
    assert asset_label(b, "disk-1").caption["status"] == "lost"  # current, not the first version


def test_caption_skips_absent_fields(tmp_path):
    b = book(tmp_path)
    b.put_asset("m1", build_device("compute_host", name="node-1"), signer="c")
    cap = asset_label(b, "m1").caption
    assert "serial_number" not in cap and cap["name"] == "node-1"


def test_label_unknown_asset_raises(tmp_path):
    with pytest.raises(KeyError):
        asset_label(book(tmp_path), "nope")


def test_render_qr_png():
    pytest.importorskip("qrcode")
    png = render_qr_png("http://localhost:8066/INV/objects/assets/disk-1.yobj")
    assert png.startswith(b"\x89PNG\r\n\x1a\n") and len(png) > 50


def test_asset_label_png_encodes_the_permalink(tmp_path):
    pytest.importorskip("qrcode")
    b = book(tmp_path)
    b.put_asset("disk-1", HD, signer="c")
    assert asset_label_png(b, "disk-1").startswith(b"\x89PNG\r\n\x1a\n")
