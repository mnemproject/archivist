"""C2 — read-as-is (`files/native/…`): serve a disk's bytes IN PLACE, no CAS copy / re-seal (TB-scale).
The path seam, the NativeReader (in-place, traversal-guarded), the serving integration, and a read-as-is
media leaf whose `source.ypath` is the native form (and validates + behaves as a shortcut cross-book)."""
import pytest

from content.leaf import build_native_media_leaf, is_shortcut
from content.native import (NativeReader, is_native_files_path, native_files_path, native_rel_from_files_path,
                            native_ypath_for, parse_native_ypath)
from content.serving import ContentServer, NotFound, SourceOffline
from content.store import ContentStore, LocalDirBackend


# ---- path seam ----
def test_native_path_round_trips():
    p = native_files_path("REELS/clip 1.mp4")
    assert p == "files/native/REELS/clip 1.mp4"
    assert is_native_files_path(p) and is_native_files_path("/" + p)
    assert not is_native_files_path("files/blake3/ab/cd/x.ydata")
    assert native_rel_from_files_path(p) == "REELS/clip 1.mp4"


def test_native_ypath_round_trips():
    yp = native_ypath_for("BK", "REELS/clip 1.mp4")
    assert yp == "/BK/files/native/REELS/clip 1.mp4"
    assert parse_native_ypath(yp) == ("BK", "REELS/clip 1.mp4")
    with pytest.raises(ValueError):
        parse_native_ypath("/BK/files/blake3/ab/cd/x.ydata")   # not a native ypath


# ---- NativeReader: reads in place, never copies, refuses traversal ----
def test_reader_reads_bytes_in_place(tmp_path):
    (tmp_path / "REELS").mkdir()
    (tmp_path / "REELS" / "clip.mp4").write_bytes(b"the original bytes on the medium")
    r = NativeReader(str(tmp_path))
    assert r.has("files/native/REELS/clip.mp4")
    assert r.read("files/native/REELS/clip.mp4") == b"the original bytes on the medium"
    assert r.size("REELS/clip.mp4") == len(b"the original bytes on the medium")
    assert r.has("REELS/missing.mp4") is False


def test_reader_refuses_path_traversal(tmp_path):
    (tmp_path / "inside.txt").write_bytes(b"ok")
    r = NativeReader(str(tmp_path / "sub"))
    (tmp_path / "sub").mkdir()
    assert r.has("../inside.txt") is False                 # escape attempt is not "present"
    with pytest.raises(ValueError):
        r.read("../inside.txt")


# ---- serving integration ----
def test_server_serves_native_path_in_place(tmp_path):
    medium = tmp_path / "disk"; medium.mkdir()
    (medium / "a.bin").write_bytes(b"served straight off the disk")
    store = ContentStore(LocalDirBackend(tmp_path / "cas"))
    s = ContentServer(store, index=_EmptyIndex(), native_reader=NativeReader(str(medium)))
    assert s.serve("BK", "files/native/a.bin") == b"served straight off the disk"
    # nothing was copied into the CAS — the bytes live only on the medium
    cas = tmp_path / "cas"
    assert not cas.exists() or not any(p.is_file() for p in cas.rglob("*"))


def test_server_native_path_offline_without_reader(tmp_path):
    s = ContentServer(ContentStore(LocalDirBackend(tmp_path)), index=_EmptyIndex())  # no native_reader
    with pytest.raises(SourceOffline):
        s.serve("BK", "files/native/a.bin")


def test_server_native_per_book_reader(tmp_path):
    (tmp_path / "d1").mkdir(); (tmp_path / "d1" / "x").write_bytes(b"book-1 bytes")
    readers = {"BK1": NativeReader(str(tmp_path / "d1"))}
    s = ContentServer(ContentStore(LocalDirBackend(tmp_path / "cas")), index=_EmptyIndex(),
                      native_reader=lambda b: readers.get(b))
    assert s.serve("BK1", "files/native/x") == b"book-1 bytes"
    with pytest.raises(SourceOffline):                     # BK2 has no medium mounted
        s.serve("BK2", "files/native/x")


# ---- read-as-is leaf ----
def test_native_leaf_points_at_the_native_surface_and_validates():
    leaf = build_native_media_leaf("BK", "REELS/clip.mp4", mime_type="video/mp4", size=999,
                                   dimensions={"width": 1920, "height": 1080}, duration=12.5)
    assert leaf["source"]["ypath"] == "/BK/files/native/REELS/clip.mp4"
    assert leaf["ytype"] == "/ytypes/video/"               # right ytype, full metadata
    assert leaf["dimensions"]["width"] == 1920 and leaf["duration"] == 12.5


def test_native_leaf_is_a_shortcut_when_copied_cross_book():
    leaf = build_native_media_leaf("CONTENT", "a.bin", mime_type="application/octet-stream")
    assert is_shortcut(leaf, "INDEX") is True              # ypath.book (CONTENT) ≠ home (INDEX)
    assert is_shortcut(leaf, "CONTENT") is False


class _EmptyIndex:
    def kuri_for(self, book_uuid, path):
        return None
