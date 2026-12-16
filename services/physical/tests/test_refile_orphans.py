import importlib.util
import os

from content.crypto import seal
from content.keyring import KeyRing
from content.store import blake3_kuri

_P = os.path.join(os.path.dirname(__file__), "..", "..", "..", "ops", "refile-orphans.py")
spec = importlib.util.spec_from_file_location("refile_orphans", _P)
ro = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ro)


def test_identify_finds_the_key_and_channel_and_reports_metadata_only():
    k1, k2 = b"\x01" * 32, b"\x02" * 32
    ring = KeyRing({"book-a": k1, "book-b": k2})
    sealed = seal(b'{"ytype": "/ytypes/storage/", "name": "disk-1", "secret": "x"}', k2, context=b"mnembook:3")
    info = ro.identify(sealed, ro.candidate_keys(ring), range(1, 6))
    assert info["opened_by"] == "book-b" and info["channel"] == 3 and info["name"] == "disk-1"
    assert "secret" not in info


def test_identify_says_when_no_key_opens_it():
    info = ro.identify(seal(b"x", b"\x09" * 32, context=b"mnembook:1"), [("a", b"\x01" * 32)], range(1, 3))
    assert info["opened_by"] is None


def test_store_objects_reads_only_content_blobs_from_a_local_store(tmp_path):
    data = b"payload"
    h = blake3_kuri(data).split("://")[1]
    d = tmp_path / "inventory" / "blake3" / h[:2] / h[2:4]
    d.mkdir(parents=True)
    (d / h).write_bytes(data)
    (tmp_path / "inventory" / "notes.txt").write_text("not a blob")
    got = list(ro._store_objects(str(tmp_path), "inventory"))
    assert len(got) == 1 and got[0][1] == data
