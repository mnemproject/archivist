"""The reusable disk-ingest orchestration (batched): walk a dir, commit in BATCHES (one root move each),
skip hidden + already-filed (resumable). The chain is decoupled (commit_batch is injected) → pure unit test."""
import importlib.util
import os

_OPS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "ops", "ingest_disk.py")
_spec = importlib.util.spec_from_file_location("ingest_disk", _OPS)
ing = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ing)


def _disk(tmp_path):
    (tmp_path / "reels").mkdir()
    (tmp_path / "reels" / "a.mp4").write_bytes(b"VID")
    (tmp_path / "reels" / "._a.mp4").write_bytes(b"APPLEDOUBLE")   # macOS sidecar — must be skipped
    (tmp_path / "notes.txt").write_bytes(b"hello")
    (tmp_path / ".DS_Store").write_bytes(b"junk")                  # dotfile — must be skipped
    return tmp_path


def test_ingests_real_files_with_mime_skipping_hidden(tmp_path):
    d = _disk(tmp_path)
    batches = []
    ing.ingest_dir(str(d), lambda items: batches.append(items))
    files = {it["path"] for b in batches for it in b}
    assert files == {"/notes.txt", "/reels/a.mp4"}                 # hidden + ._sidecars skipped
    by = {it["path"]: it["mime_type"] for b in batches for it in b}
    assert by["/reels/a.mp4"] == "video/mp4" and by["/notes.txt"] == "text/plain"


def test_skips_already_filed_for_resumability(tmp_path):
    d = _disk(tmp_path)
    batches = []
    summary = ing.ingest_dir(str(d), lambda items: batches.append(items),
                             is_filed=lambda p: p == "/reels/a.mp4")   # pretend the reel was already filed
    assert [it["path"] for b in batches for it in b] == ["/notes.txt"]
    assert summary["ingested"] == 1 and summary["skipped"] == 1


def test_chunks_by_batch_size_one_root_move_per_batch(tmp_path):
    d = _disk(tmp_path)                                              # 2 real files
    batches = []
    summary = ing.ingest_dir(str(d), lambda items: batches.append(items), batch_size=1)
    assert summary["batches"] == 2 and all(len(b) == 1 for b in batches)   # one file per batch
    assert summary["ingested"] == 2


def test_source_medium_and_native_path_ride_on_each_item(tmp_path):
    d = _disk(tmp_path)
    items = []
    ing.ingest_dir(str(d), lambda b: items.extend(b), source_medium="/inv/objects/storage/ab/cd/hdd.yobj")
    assert items and all(it["source_medium"] == "/inv/objects/storage/ab/cd/hdd.yobj" for it in items)
    assert all(it["native_path"].startswith(str(d)) for it in items)   # provenance = the source-disk path
