"""Chain tapping T3: the tap engine. A real TreeBook is the "GCS" source; temp dirs are the volumes. Covers
the post-order pruned copy, incremental taps, a pulled cable mid-tap (and a torn blob), a volume filling
up mid-tap, a missing next volume, rebuilding the index from the disks alone, locks and namespaces."""
import json
import os

import pytest

from content import tap_engine as te
from content import tapping as t
from content.archiver import Archiver
from content.crypto import generate_key
from content.replicate import tree_closure
from content.store import ContentStore, LocalDirBackend, blake3_kuri

BOOK = "b" * 32
NS = f"bkt/{BOOK}/"
A, B = "a" * 32, "c" * 32


class _Chain:
    def add_arikuri(self, kuri, channel_id, *, signer):
        pass

    def list_arikuris(self, channel_id):
        return []


def make_book(tmp_path, n=6):
    from content.treebook import TreeBook
    src = tmp_path / "gcs" / "bkt" / BOOK
    book = TreeBook(Archiver(ContentStore(LocalDirBackend(src)), _Chain()), channel_id=5, book_uuid=BOOK)
    key = generate_key()
    for i in range(n):
        book.file(f"/letters/{i % 3}/l{i}.txt", f"letter {i} ".encode() * 50, key=key, signer="s",
                  file_arikuri=False)
    return book, LocalDirBackend(src), key


def closure(backend, root):
    blobs: set = set()
    structure = tree_closure(ContentStore(backend), root, home_book_uuid=BOOK, _blobs=blobs)
    return structure | blobs


def make_volume(tmp_path, vid, free=10**12):
    mount = tmp_path / vid
    mount.mkdir()
    (mount / "MNEM-VOLUME.json").write_text(json.dumps({"format": "mnem-volume/1", "volume_id": vid}))
    budget = {"free": free}

    def free_bytes():
        used = sum(os.path.getsize(os.path.join(r, f)) for r, _, fs in os.walk(mount / "store") for f in fs)
        return budget["free"] - used
    return te.Volume(str(mount), free_bytes=free_bytes, reserve_bytes=0)


def index(tmp_path, sid="IYK-S1"):
    return te.SeriesIndex(str(tmp_path / "idx" / f"{sid}.sqlite"), sid)


def chan(book, backend, *, from_root=None, source=None):
    return te.ChannelTap(channel=5, to_root=book.root_kuri, from_root=from_root,
                         source=source or te.Source(backend, NS, book_uuid=BOOK))


def on_disk(vol, kuri, ns=NS):
    p = vol.blob_path(ns, kuri)
    return os.path.exists(p) and blake3_kuri(open(p, "rb").read()) == kuri


NOSYNC = dict(flush=lambda mount: None)


# ── the basic tap ──

def test_full_tap_mirrors_every_blob_at_its_gcs_key(tmp_path):
    book, be, _ = make_book(tmp_path)
    vol, idx = make_volume(tmp_path, "IYK-S1-V001"), index(tmp_path)
    res = te.run_tap("IYK-S1", 1, [chan(book, be)], index=idx, volume=vol, host="mac", **NOSYNC)
    rec = res.record
    assert rec["status"] == "complete" and rec["fixity"]["verified_roots"] == [book.root_kuri]
    want = closure(be, book.root_kuri)
    assert all(on_disk(vol, k) for k in want) and idx.count() == len(want) == res.written
    # the disk path is exactly <mount>/store/<bucket>/<book>/blake3/ab/cd/<hash>, the GCS object key
    k = book.root_kuri
    h = k.split("://")[1]
    assert os.path.exists(os.path.join(vol.mount, "store", "bkt", BOOK, "blake3", h[:2], h[2:4], h))
    # manifest + tap record on the volume, and in the result for filing
    man = open(os.path.join(vol.mount, "manifests", "T0001", te.ns_file(NS) + ".bin"), "rb").read()
    assert set(t.decode_manifest(man)) == want and res.manifests[("IYK-S1-V001", NS)]["kuri"] == blake3_kuri(man)
    assert all(idx.complete(NS, k) for k in want)
    assert rec["manifests"] == [{"volume": "IYK-S1-V001", "namespace": NS, "kuri": blake3_kuri(man),
                                 "count": len(want)}]
    on_vol = json.load(open(os.path.join(vol.mount, "taps", "IYK-S1-T0001.yobj")))
    assert on_vol == rec
    assert not os.path.exists(os.path.join(vol.mount, "taps", te.LOCK_NAME))   # lock released
    assert open(os.path.join(vol.mount, "taps", "IYK-S1-T0001.journal")).read().count("\n") == len(want)


def test_incremental_tap_copies_only_the_delta(tmp_path):
    book, be, key = make_book(tmp_path)
    vol, idx = make_volume(tmp_path, "IYK-S1-V001"), index(tmp_path)
    first = book.root_kuri
    te.run_tap("IYK-S1", 1, [chan(book, be)], index=idx, volume=vol, **NOSYNC)
    book.file("/letters/9/new.txt", b"a new letter", key=key, signer="s", file_arikuri=False)
    res = te.run_tap("IYK-S1", 2, [chan(book, be, from_root=first)], index=idx, volume=vol, **NOSYNC)
    delta = closure(be, book.root_kuri) - closure(be, first)
    assert res.written == len(delta) and 0 < len(delta) < 8        # new leaf + media + changed folders
    assert res.record["channels"][0] == {"channel": 5, "from_root": first, "to_root": book.root_kuri,
                                         "blobs": len(delta), "bytes": res.written_bytes}
    assert all(on_disk(vol, k) for k in closure(be, first))      # history kept: the old root still served
    again = te.run_tap("IYK-S1", 3, [chan(book, be, from_root=book.root_kuri)], index=idx, volume=vol, **NOSYNC)
    assert again.written == 0 and again.record["status"] == "complete"


# ── a pulled cable ──

class Flaky:
    """A source backend that dies after `n` reads, like a cable pulled mid-tap."""
    def __init__(self, backend, n):
        import threading
        self.backend, self.n, self.lock = backend, n, threading.Lock()

    def exists(self, kuri):
        return self.backend.exists(kuri)

    def read(self, kuri):
        with self.lock:                          # the mirror reads from several threads
            if self.n <= 0:
                raise OSError("device not configured")
            self.n -= 1
        return self.backend.read(kuri)


def test_resume_after_a_pulled_cable_and_a_torn_blob(tmp_path):
    book, be, _ = make_book(tmp_path)
    vol, idx = make_volume(tmp_path, "IYK-S1-V001"), index(tmp_path)
    want = closure(be, book.root_kuri)
    flaky = te.Source(Flaky(be, len(want) // 2), NS, book_uuid=BOOK)
    with pytest.raises(OSError):
        te.run_tap("IYK-S1", 1, [chan(book, be, source=flaky)], index=idx, volume=vol,
                   checkpoint_blobs=3, **NOSYNC)
    indexed = idx.count()
    assert 0 < indexed < len(want)                                 # some checkpoints landed
    assert not os.path.exists(os.path.join(vol.mount, "taps", te.LOCK_NAME))
    # every indexed blob is intact on the disk — the index never runs ahead of a flush
    written = [os.path.join(r, f) for r, _, fs in os.walk(os.path.join(vol.mount, "store", "bkt")) for f in fs]
    unindexed = [p for p in written if not idx.has(NS, "blake3://" + os.path.basename(p))]
    if unindexed:                                                   # tear one that was never checkpointed
        open(unindexed[0], "wb").write(b"torn")
    open(os.path.join(vol.mount, "store", te.TMP_DIR, "x.123.tmp"), "wb").write(b"half")  # a crash leftover
    res = te.run_tap("IYK-S1", 1, [chan(book, be)], index=idx, volume=vol, checkpoint_blobs=3, **NOSYNC)
    assert res.record["status"] == "complete"
    assert all(on_disk(vol, k) for k in want) and idx.count() == len(want)
    assert os.listdir(os.path.join(vol.mount, "store", te.TMP_DIR)) == []


def test_a_crashed_tap_must_be_finished_before_another_starts(tmp_path):
    book, be, _ = make_book(tmp_path)
    vol, idx = make_volume(tmp_path, "IYK-S1-V001"), index(tmp_path)
    want = closure(be, book.root_kuri)
    with pytest.raises(OSError):
        te.run_tap("IYK-S1", 1, [chan(book, be, source=te.Source(Flaky(be, len(want) // 2), NS, book_uuid=BOOK))],
                   index=idx, volume=vol, checkpoint_blobs=3, **NOSYNC)
    with pytest.raises(te.TapError, match="unfinished tap IYK-S1-T0001"):
        te.run_tap("IYK-S1", 2, [chan(book, be)], index=idx, volume=vol, **NOSYNC)


def test_resume_on_another_machine_and_rebuild_from_the_disk_covers_everything(tmp_path):
    """The crash leaves checkpointed blobs only in the journal; a fresh index (another machine) must
    pick them up, and the final manifests must list every blob, so a rebuild from the disk is whole."""
    book, be, _ = make_book(tmp_path)
    vol, idx = make_volume(tmp_path, "IYK-S1-V001"), index(tmp_path)
    want = closure(be, book.root_kuri)
    with pytest.raises(OSError):
        te.run_tap("IYK-S1", 1, [chan(book, be, source=te.Source(Flaky(be, len(want) // 2), NS, book_uuid=BOOK))],
                   index=idx, volume=vol, checkpoint_blobs=3, **NOSYNC)
    other = te.SeriesIndex(str(tmp_path / "other-machine.sqlite"), "IYK-S1")
    res = te.run_tap("IYK-S1", 1, [chan(book, be)], index=other, volume=vol, checkpoint_blobs=3, **NOSYNC)
    assert res.record["status"] == "complete"
    assert sum(m["count"] for m in res.record["manifests"]) == len(want)
    rebuilt = te.SeriesIndex(str(tmp_path / "rebuilt.sqlite"), "IYK-S1")
    assert rebuilt.rebuild_from_volume(vol.mount) == len(want)
    assert all(rebuilt.has(NS, k) for k in want)


def test_a_held_lock_refuses_a_second_tap(tmp_path):
    book, be, _ = make_book(tmp_path)
    vol, idx = make_volume(tmp_path, "IYK-S1-V001"), index(tmp_path)
    os.makedirs(os.path.join(vol.mount, "taps"))
    open(os.path.join(vol.mount, "taps", te.LOCK_NAME), "w").write("IYK-S1-T0001 other-host pid 9\n")
    with pytest.raises(te.TapError, match="locked by another tap"):
        te.run_tap("IYK-S1", 2, [chan(book, be)], index=idx, volume=vol, **NOSYNC)


# ── a volume fills up ──

def test_rollover_to_the_next_volume_mid_tap(tmp_path):
    book, be, _ = make_book(tmp_path, n=12)
    want = closure(be, book.root_kuri)
    total = sum(len(be.read(k)) for k in want)
    v1 = make_volume(tmp_path, "IYK-S1-V001", free=total // 2)
    v2 = make_volume(tmp_path, "IYK-S1-V002")
    idx = index(tmp_path)
    res = te.run_tap("IYK-S1", 1, [chan(book, be)], index=idx, volume=v1, next_volume=lambda full: v2,
                     checkpoint_blobs=4, **NOSYNC)
    rec = res.record
    assert rec["status"] == "complete" and rec["volumes"] == ["IYK-S1-V001", "IYK-S1-V002"]
    assert rec["sealed_volumes"] == ["IYK-S1-V001"]
    # together the two volumes hold the closure; the root (written last) is on the second
    assert all(on_disk(v1, k) or on_disk(v2, k) for k in want)
    assert idx.volume_of(NS, book.root_kuri) == 2 and on_disk(v2, book.root_kuri)
    assert {vid for vid, _ in res.manifests} == {"IYK-S1-V001", "IYK-S1-V002"}
    assert v1.sealed_by() == "IYK-S1-T0001"
    with pytest.raises(te.TapError, match="sealed"):               # a sealed volume is never written again
        te.run_tap("IYK-S1", 2, [chan(book, be)], index=idx, volume=v1, **NOSYNC)


def test_no_next_volume_stops_cleanly_as_partial_and_continues_later(tmp_path):
    book, be, _ = make_book(tmp_path, n=12)
    want = closure(be, book.root_kuri)
    total = sum(len(be.read(k)) for k in want)
    v1 = make_volume(tmp_path, "IYK-S1-V001", free=total // 3)
    idx = index(tmp_path)
    res = te.run_tap("IYK-S1", 1, [chan(book, be)], index=idx, volume=v1, checkpoint_blobs=4, **NOSYNC)
    assert res.record["status"] == "partial" and res.record["sealed_volumes"] == ["IYK-S1-V001"]
    assert not idx.has(NS, book.root_kuri)                         # the root never lands before its tree
    v1_files = sorted(os.listdir(os.path.join(v1.mount, "taps")))
    v2 = make_volume(tmp_path, "IYK-S1-V002")
    res2 = te.run_tap("IYK-S1", 1, [chan(book, be)], index=idx, volume=v2, **NOSYNC)
    rec = res2.record
    assert rec["status"] == "complete"
    # ONE record for the tap, carrying its whole history: both volumes, V001 sealed, both manifests
    assert rec["volumes"] == ["IYK-S1-V001", "IYK-S1-V002"] and rec["sealed_volumes"] == ["IYK-S1-V001"]
    assert {m["volume"] for m in rec["manifests"]} == {"IYK-S1-V001", "IYK-S1-V002"}
    assert sum(m["count"] for m in rec["manifests"]) == len(want)
    assert all(on_disk(v1, k) or on_disk(v2, k) for k in want)
    assert sorted(os.listdir(os.path.join(v1.mount, "taps"))) == v1_files    # nothing more on the sealed volume


# ── the index from the disks alone ──

def test_index_rebuilt_from_the_disks_alone(tmp_path):
    book, be, _ = make_book(tmp_path, n=12)
    want = closure(be, book.root_kuri)
    total = sum(len(be.read(k)) for k in want)
    v1 = make_volume(tmp_path, "IYK-S1-V001", free=total // 2)
    v2 = make_volume(tmp_path, "IYK-S1-V002")
    idx = index(tmp_path)
    te.run_tap("IYK-S1", 1, [chan(book, be)], index=idx, volume=v1, next_volume=lambda f: v2,
               checkpoint_blobs=4, **NOSYNC)
    rows = {(k, idx.volume_of(NS, k)) for k in want}
    idx.close()
    fresh = te.SeriesIndex(str(tmp_path / "rebuilt.sqlite"), "IYK-S1")
    assert fresh.rebuild_from_volume(v1.mount) + fresh.rebuild_from_volume(v2.mount) == len(want)
    assert {(k, fresh.volume_of(NS, k)) for k in want} == rows
    assert fresh.volumes_holding(book.root_kuri) == [2]            # "connect IYK-S1-V002"
    v3 = make_volume(tmp_path, "IYK-S1-V003")
    again = te.run_tap("IYK-S1", 2, [chan(book, be)], index=fresh, volume=v3, **NOSYNC)
    assert again.written == 0                                      # the rebuilt index prunes everything


def test_an_index_belongs_to_one_series(tmp_path):
    p = str(tmp_path / "i.sqlite")
    te.SeriesIndex(p, "IYK-S1").close()
    with pytest.raises(te.TapError):
        te.SeriesIndex(p, "IYK-S2")


def test_a_volume_of_another_series_is_refused(tmp_path):
    book, be, _ = make_book(tmp_path)
    with pytest.raises(te.TapError):
        te.run_tap("IYK-S1", 1, [chan(book, be)], index=index(tmp_path),
                   volume=make_volume(tmp_path, "IYK-S2-V001"), **NOSYNC)


# ── namespaces + source integrity ──

def test_shared_namespace_blobs_land_under_the_shared_key(tmp_path):
    book, be, _ = make_book(tmp_path)
    # move one blob (a media blob) from the book's namespace into the shared "public" one
    shared_dir = tmp_path / "gcs" / "bkt" / "public"
    shared = LocalDirBackend(shared_dir)
    from content.replicate import _as_yobj
    media = sorted(k for k in closure(be, book.root_kuri) if _as_yobj(be.read(k)) is None)[0]   # sealed bytes
    shared.write(media, be.read(media))
    be.delete(media)
    vol, idx = make_volume(tmp_path, "IYK-S1-V001"), index(tmp_path)
    src = te.Source(be, NS, shared, "bkt/public/", book_uuid=BOOK)
    res = te.run_tap("IYK-S1", 1, [chan(book, be, source=src)], index=idx, volume=vol, **NOSYNC)
    assert res.record["status"] == "complete"
    assert on_disk(vol, media, "bkt/public/") and not on_disk(vol, media, NS)
    assert {ns for _, ns in res.manifests} == {NS, "bkt/public/"}


def test_same_bytes_in_two_books_are_kept_under_both_keys(tmp_path):
    idx = index(tmp_path)
    k = blake3_kuri(b"same")
    idx.add([("bkt/a/", k, 1, True), ("bkt/b/", k, 2, False), ("bkt/a/", k, 3, False)])  # first volume wins
    assert idx.complete("bkt/a/", k) and not idx.complete("bkt/b/", k)
    idx.add([("bkt/b/", k, 2, True)])
    assert idx.complete("bkt/b/", k)                                    # completeness only goes up
    assert idx.volume_of("bkt/a/", k) == 1 and idx.volumes_holding(k) == [1, 2]


def test_a_corrupt_source_blob_stops_the_tap_and_is_never_indexed(tmp_path):
    book, be, _ = make_book(tmp_path)

    class Bad:
        def exists(self, kuri):
            return be.exists(kuri)

        def read(self, kuri):
            data = be.read(kuri)
            return data + b"x" if kuri == book.root_kuri else data
    vol, idx = make_volume(tmp_path, "IYK-S1-V001"), index(tmp_path)
    with pytest.raises(Exception, match="hash"):
        te.run_tap("IYK-S1", 1, [chan(book, be, source=te.Source(Bad(), NS, book_uuid=BOOK))], index=idx, volume=vol, **NOSYNC)
    assert idx.count() == 0


def test_bad_namespaces_are_refused():
    for ns in ("", "/abs/", "no-slash", "a/../b/", "a\\b/"):
        with pytest.raises(te.TapError):
            te.ns_file(ns)
    assert te.ns_from_file(te.ns_file("bkt/x y/")) == "bkt/x y/"


# ── shared namespace: completeness is about what EVERY channel would read ──

def _ypath(book, kuri):
    h = kuri.split("://")[1]
    return f"/{book}/files/blake3/{h[:2]}/{h[2:4]}/{h}.ydata"


def _ns_backends(tmp_path):
    gcs = tmp_path / "gcs"
    return (LocalDirBackend(gcs / "bkt" / "public"), LocalDirBackend(gcs / "bkt" / "a"),
            LocalDirBackend(gcs / "bkt" / "b"))


def test_a_shared_folder_with_private_children_is_walked_by_each_channel(tmp_path):
    from content.tree import LIST_YTYPE
    shared, a, b = _ns_backends(tmp_path)
    c = b"child bytes"
    ck = blake3_kuri(c)
    a.write(ck, c)
    b.write(ck, c)
    f = json.dumps({"ytype": LIST_YTYPE, "items": [{"name": "c", "kuri": ck}]}).encode()
    fk = blake3_kuri(f)
    shared.write(fk, f)
    vol, idx = make_volume(tmp_path, "IYK-S1-V001"), index(tmp_path)
    chA = te.ChannelTap(1, fk, te.Source(a, "bkt/a/", shared, "bkt/public/", book_uuid=A))
    chB = te.ChannelTap(2, fk, te.Source(b, "bkt/b/", shared, "bkt/public/", book_uuid=B))
    res = te.run_tap("IYK-S1", 1, [chA, chB], index=idx, volume=vol, **NOSYNC)
    assert res.record["status"] == "complete"
    assert on_disk(vol, ck, "bkt/a/") and on_disk(vol, ck, "bkt/b/")     # each channel can serve its child
    assert idx.has("bkt/public/", fk) and not idx.complete("bkt/public/", fk)   # open: never pruned at
    rebuilt = te.SeriesIndex(str(tmp_path / "r.sqlite"), "IYK-S1")
    rebuilt.rebuild_from_volume(vol.mount)
    assert not rebuilt.complete("bkt/public/", fk)                       # the open mark survives a rebuild
    assert any(m.get("open_count") for m in res.record["manifests"])


def test_a_shared_leafs_media_is_followed_whichever_channel_gets_there_first(tmp_path):
    shared, a, b = _ns_backends(tmp_path)
    media = b"public media bytes"
    mk = blake3_kuri(media)
    shared.write(mk, media)
    leaf = json.dumps({"ytype": "/ytypes/document/", "source": {"ypath": _ypath(A, mk)}}).encode()
    lk = blake3_kuri(leaf)
    shared.write(lk, leaf)
    vol, idx = make_volume(tmp_path, "IYK-S1-V001"), index(tmp_path)
    chB = te.ChannelTap(2, lk, te.Source(b, "bkt/b/", shared, "bkt/public/", book_uuid=B))   # B, not the leaf's book
    te.run_tap("IYK-S1", 1, [chB], index=idx, volume=vol, **NOSYNC)
    assert on_disk(vol, mk, "bkt/public/") and idx.complete("bkt/public/", lk)


def test_a_shortcut_leaf_is_open_when_its_media_is_unreadable(tmp_path):
    shared, a, b = _ns_backends(tmp_path)
    media = b"A's private media"
    mk = blake3_kuri(media)
    a.write(mk, media)
    leaf = json.dumps({"ytype": "/ytypes/document/", "source": {"ypath": _ypath(A, mk)}}).encode()
    lk = blake3_kuri(leaf)
    shared.write(lk, leaf)
    vol, idx = make_volume(tmp_path, "IYK-S1-V001"), index(tmp_path)
    chB = te.ChannelTap(2, lk, te.Source(b, "bkt/b/", shared, "bkt/public/", book_uuid=B))
    chA = te.ChannelTap(1, lk, te.Source(a, "bkt/a/", shared, "bkt/public/", book_uuid=A))
    te.run_tap("IYK-S1", 1, [chB], index=idx, volume=vol, **NOSYNC)
    assert not idx.complete("bkt/public/", lk)                          # B could not follow it
    te.run_tap("IYK-S1", 2, [chA], index=idx, volume=vol, **NOSYNC)
    assert on_disk(vol, mk, "bkt/a/")                                   # A walked through it to its media
    assert not idx.complete("bkt/public/", lk)          # still open: what it means differs per channel


def test_a_missing_structural_child_stops_the_tap(tmp_path):
    from content.tree import LIST_YTYPE
    shared, a, _ = _ns_backends(tmp_path)
    f = json.dumps({"ytype": LIST_YTYPE, "items": [{"name": "x", "kuri": blake3_kuri(b"gone")}]}).encode()
    a.write(blake3_kuri(f), f)
    with pytest.raises(te.ContentMissing):
        te.run_tap("IYK-S1", 1, [te.ChannelTap(1, blake3_kuri(f), te.Source(a, "bkt/a/", book_uuid=A))],
                   index=index(tmp_path), volume=make_volume(tmp_path, "IYK-S1-V001"), **NOSYNC)


def test_hash_file_streams():
    import tempfile
    with tempfile.NamedTemporaryFile(delete=False) as f:
        f.write(b"x" * (te._CHUNK * 2 + 5))
    assert te.hash_file(f.name) == blake3_kuri(b"x" * (te._CHUNK * 2 + 5)) == te.hash_file(f.name, cold=True)
    os.unlink(f.name)


# ── second review: own media, resume after rollover elsewhere, crash inside a rollover ──

def test_this_books_own_missing_media_stops_the_tap(tmp_path):
    shared, a, _ = _ns_backends(tmp_path)
    mk = blake3_kuri(b"A media not uploaded yet")
    leaf = json.dumps({"ytype": "/ytypes/document/", "source": {"ypath": _ypath(A, mk)}}).encode()
    lk = blake3_kuri(leaf)
    a.write(lk, leaf)
    vol, idx = make_volume(tmp_path, "IYK-S1-V001"), index(tmp_path)
    src = te.Source(a, "bkt/a/", shared, "bkt/public/", book_uuid=A)
    with pytest.raises(te.ContentMissing, match="own media"):
        te.run_tap("IYK-S1", 1, [te.ChannelTap(1, lk, src)], index=idx, volume=vol, **NOSYNC)
    assert not idx.has("bkt/a/", lk)                                    # never called tapped
    a.write(mk, b"A media not uploaded yet")
    res = te.run_tap("IYK-S1", 1, [te.ChannelTap(1, lk, src)], index=idx, volume=vol, **NOSYNC)
    assert res.record["status"] == "complete" and on_disk(vol, mk, "bkt/a/")


def test_an_own_namespace_shortcut_is_complete(tmp_path):
    shared, a, _ = _ns_backends(tmp_path)
    mk = blake3_kuri(b"some other book's bytes")
    leaf = json.dumps({"ytype": "/ytypes/document/", "source": {"ypath": _ypath("d" * 32, mk)}}).encode()
    lk = blake3_kuri(leaf)
    a.write(lk, leaf)
    vol, idx = make_volume(tmp_path, "IYK-S1-V001"), index(tmp_path)
    te.run_tap("IYK-S1", 1, [te.ChannelTap(1, lk, te.Source(a, "bkt/a/", book_uuid=A))], index=idx,
               volume=vol, **NOSYNC)
    assert idx.complete("bkt/a/", lk)          # only this channel reads its own key: nothing is ambiguous


def _half_total(be, book):
    want = closure(be, book.root_kuri)
    return want, sum(len(be.read(k)) for k in want)


def test_resume_after_a_rollover_on_another_machine_keeps_the_first_volume(tmp_path):
    book, be, _ = make_book(tmp_path, n=12)
    want, total = _half_total(be, book)
    v1 = make_volume(tmp_path, "IYK-S1-V001", free=total // 2)
    v2 = make_volume(tmp_path, "IYK-S1-V002")
    with pytest.raises(OSError):
        te.run_tap("IYK-S1", 1, [chan(book, be, source=te.Source(Flaky(be, len(want) - 3), NS, book_uuid=BOOK))],
                   index=index(tmp_path), volume=v1, next_volume=lambda f: v2, checkpoint_blobs=2, **NOSYNC)
    other = te.SeriesIndex(str(tmp_path / "other-machine.sqlite"), "IYK-S1")
    rec = te.run_tap("IYK-S1", 1, [chan(book, be)], index=other, volume=v2, checkpoint_blobs=2, **NOSYNC).record
    assert rec["status"] == "complete"
    assert rec["volumes"] == ["IYK-S1-V001", "IYK-S1-V002"] and rec["sealed_volumes"] == ["IYK-S1-V001"]
    assert "IYK-S1-V001" in {m["volume"] for m in rec["manifests"]}


def test_a_crash_inside_a_rollover_can_still_finish(tmp_path, monkeypatch):
    book, be, _ = make_book(tmp_path, n=12)
    want, total = _half_total(be, book)
    v1 = make_volume(tmp_path, "IYK-S1-V001", free=total // 2)
    v2 = make_volume(tmp_path, "IYK-S1-V002")
    idx = index(tmp_path)
    real = te._Session.write_manifests

    def boom(self, vol):
        raise KeyboardInterrupt
    monkeypatch.setattr(te._Session, "write_manifests", boom)
    with pytest.raises(KeyboardInterrupt):
        te.run_tap("IYK-S1", 1, [chan(book, be)], index=idx, volume=v1, next_volume=lambda f: v2,
                   checkpoint_blobs=2, **NOSYNC)
    monkeypatch.setattr(te._Session, "write_manifests", real)
    rec = te.run_tap("IYK-S1", 1, [chan(book, be)], index=idx, volume=v1, next_volume=lambda f: v2,
                     checkpoint_blobs=2, **NOSYNC).record
    assert rec["status"] == "complete" and rec["sealed_volumes"] == ["IYK-S1-V001"]
    assert all(on_disk(v1, k) or on_disk(v2, k) for k in want)


def test_close_unfinished_settles_a_stuck_volume_and_keeps_its_blobs_findable(tmp_path):
    book, be, _ = make_book(tmp_path)
    vol, idx = make_volume(tmp_path, "IYK-S1-V001"), index(tmp_path)
    want = closure(be, book.root_kuri)
    with pytest.raises(OSError):
        te.run_tap("IYK-S1", 1, [chan(book, be, source=te.Source(Flaky(be, len(want) // 2), NS, book_uuid=BOOK))],
                   index=idx, volume=vol, checkpoint_blobs=3, **NOSYNC)
    journaled = open(os.path.join(vol.mount, "taps", "IYK-S1-T0001.journal")).read().count("\n")
    out = te.close_unfinished(idx, vol.mount, "IYK-S1-T0001", reason="given up in a test")
    assert sum(r["count"] for r in out["manifests"]) == journaled
    rebuilt = te.SeriesIndex(str(tmp_path / "r.sqlite"), "IYK-S1")
    assert rebuilt.rebuild_from_volume(vol.mount) == journaled
    res = te.run_tap("IYK-S1", 2, [chan(book, be)], index=idx, volume=vol, **NOSYNC)   # no longer blocked
    assert res.record["status"] == "complete" and all(on_disk(vol, k) for k in want)
    with pytest.raises(te.TapError):
        te.close_unfinished(idx, vol.mount, "IYK-S1-T0001", reason="again")


def test_a_wide_folder_costs_no_probes_for_children_already_complete(tmp_path):
    book, be, key = make_book(tmp_path, n=30)
    vol, idx = make_volume(tmp_path, "IYK-S1-V001"), index(tmp_path)
    te.run_tap("IYK-S1", 1, [chan(book, be)], index=idx, volume=vol, **NOSYNC)
    book.file("/letters/0/one-more.txt", b"x", key=key, signer="s", file_arikuri=False)

    class Counting:
        def __init__(self):
            self.probes = 0

        def exists(self, kuri):
            self.probes += 1
            return be.exists(kuri)

        def read(self, kuri):
            return be.read(kuri)
    c = Counting()
    te.run_tap("IYK-S1", 2, [chan(book, be, source=te.Source(c, NS, book_uuid=BOOK))], index=idx, volume=vol, **NOSYNC)
    assert c.probes < 10                     # the changed path only, not every letter in the folder


# ── T5: the blocks lane ──

import hashlib  # noqa: E402

GEN = "0x" + "7e" * 32


class Ranges:
    """A fake `blocks/ranges/` prefix: name -> bytes, as backup-blocks.sh writes it."""
    def __init__(self):
        self.objs = {}

    def add(self, f, t, *, data=None, genesis=GEN, finished=True, sha=None):
        name = f"blocks/ranges/{f:09d}-{t:09d}"
        data = data if data is not None else f"blocks {f}..{t} ".encode() * 40
        digest = sha or hashlib.sha256(data).hexdigest()
        self.objs[name + ".bin"] = data
        self.objs[name + ".sha256"] = f"{digest}  {f:09d}-{t:09d}.bin\n".encode()
        if finished:
            self.objs[name + ".json"] = json.dumps({"format": "mnem-blocks-range/1", "genesis": genesis, "from": f,
                                                    "to": t, "to_hash": "0x%064x" % t, "sha256": digest,
                                                    "bytes": len(data), "exported_at": "x"}).encode()

    def list(self):
        return sorted(self.objs)

    def read(self, name):
        return self.objs[name]


def blocks_tap(rng, after=0, **kw):
    return te.BlocksTap(source=rng, after=after, genesis=GEN, block_hash=lambda h: "0x%064x" % h, **kw)


def test_blocks_are_copied_with_the_channels(tmp_path):
    book, be, _ = make_book(tmp_path)
    rng = Ranges()
    rng.add(1, 100)
    rng.add(101, 180)
    rng.add(181, 200, finished=False)                                  # no .json yet: not a range
    vol, idx = make_volume(tmp_path, "IYK-S1-V001"), index(tmp_path)
    rec = te.run_tap("IYK-S1", 1, [chan(book, be)], index=idx, volume=vol, blocks=blocks_tap(rng), **NOSYNC).record
    assert rec["blocks"]["from_height"] == 1 and rec["blocks"]["to_height"] == 180
    assert rec["blocks"]["to_hash"] == "0x%064x" % 180
    assert [f["name"] for f in rec["blocks"]["files"]] == ["000000001-000000100.bin", "000000101-000000180.bin"]
    d = os.path.join(vol.mount, "chain", "blocks")
    assert sorted(os.listdir(d)) == sorted(f"{n}.{e}" for n in ("000000001-000000100", "000000101-000000180")
                                           for e in ("bin", "json", "sha256"))
    assert open(os.path.join(d, "000000001-000000100.bin"), "rb").read() == rng.objs["blocks/ranges/000000001-000000100.bin"]


def test_a_blocks_only_tap_continues_from_the_frontier(tmp_path):
    rng = Ranges()
    for f, t in ((1, 100), (101, 180), (181, 260)):
        rng.add(f, t)
    vol, idx = make_volume(tmp_path, "IYK-S1-V001"), index(tmp_path)
    rec = te.run_tap("IYK-S1", 2, [], index=idx, volume=vol, blocks=blocks_tap(rng, after=180), **NOSYNC).record
    assert rec["status"] == "complete" and rec["channels"] == []
    assert (rec["blocks"]["from_height"], rec["blocks"]["to_height"]) == (181, 260)
    assert [f["name"] for f in rec["blocks"]["files"]] == ["000000181-000000260.bin"]


@pytest.mark.parametrize("setup,match", [
    (lambda r: (r.add(1, 100), r.add(150, 200)), "not contiguous"),
    (lambda r: r.add(5, 100), "not contiguous"),
    (lambda r: r.add(1, 100, genesis="0x" + "00" * 32), "another chain"),
    (lambda r: r.add(1, 100, sha="00" * 32), "does not match its sha256"),
])
def test_bad_ranges_stop_the_tap_and_nothing_is_written(tmp_path, setup, match):
    rng = Ranges()
    setup(rng)
    vol, idx = make_volume(tmp_path, "IYK-S1-V001"), index(tmp_path)
    with pytest.raises(te.TapError, match=match):
        te.run_tap("IYK-S1", 1, [], index=idx, volume=vol, blocks=blocks_tap(rng), **NOSYNC)
    assert not os.path.isdir(os.path.join(vol.mount, "chain", "blocks")) or \
        not os.listdir(os.path.join(vol.mount, "chain", "blocks"))


def test_a_range_whose_last_block_is_not_the_chains_is_refused(tmp_path):
    rng = Ranges()
    rng.add(1, 100)
    vol, idx = make_volume(tmp_path, "IYK-S1-V001"), index(tmp_path)
    bt = te.BlocksTap(source=rng, after=0, genesis=GEN, block_hash=lambda h: "0xfork")
    with pytest.raises(te.TapError, match="on the chain is not"):
        te.run_tap("IYK-S1", 1, [], index=idx, volume=vol, blocks=bt, **NOSYNC)


def test_a_volume_of_another_chain_refuses_its_blocks(tmp_path):
    rng = Ranges()
    rng.add(1, 100)
    vol = make_volume(tmp_path, "IYK-S1-V001")
    vol.marker["chain_genesis"] = "0x" + "11" * 32
    with pytest.raises(te.TapError, match="belongs to chain"):
        te.run_tap("IYK-S1", 1, [], index=index(tmp_path), volume=vol, blocks=blocks_tap(rng), **NOSYNC)


def test_block_ranges_roll_over_and_resume(tmp_path):
    rng = Ranges()
    for f, t in ((1, 100), (101, 200), (201, 300), (301, 400)):
        rng.add(f, t, data=os.urandom(5000))
    v1 = make_volume(tmp_path, "IYK-S1-V001", free=14000)
    v2 = make_volume(tmp_path, "IYK-S1-V002")
    # make_volume counts only store/ as used; count chain/blocks too for this test
    def free_v1():
        used = sum(os.path.getsize(os.path.join(r, f)) for r, _, fs in os.walk(v1.mount) for f in fs)
        return 14000 - used
    v1._free = free_v1
    rec = te.run_tap("IYK-S1", 1, [], index=index(tmp_path), volume=v1, next_volume=lambda f: v2,
                     blocks=blocks_tap(rng), **NOSYNC).record
    vols = [f["volume"] for f in rec["blocks"]["files"]]
    assert vols[0] == "IYK-S1-V001" and vols[-1] == "IYK-S1-V002" and rec["sealed_volumes"] == ["IYK-S1-V001"]
    assert rec["blocks"]["to_height"] == 400
    # a resumed tap keeps a range already on the volume
    v3 = make_volume(tmp_path, "IYK-S1-V003")
    rng.add(401, 500)
    import shutil as _sh
    os.makedirs(os.path.join(v3.mount, "chain", "blocks"))
    for e in ("bin", "json", "sha256"):
        _sh.copy(os.path.join(v2.mount, "chain", "blocks", f"000000301-000000400.{e}"),
                 os.path.join(v3.mount, "chain", "blocks"))
    rec3 = te.run_tap("IYK-S1", 2, [], index=index(tmp_path, "IYK-S1"), volume=v3,
                      blocks=blocks_tap(rng, after=300), **NOSYNC).record
    assert [f["name"] for f in rec3["blocks"]["files"]] == ["000000301-000000400.bin", "000000401-000000500.bin"]



def test_resuming_after_a_full_disk_does_not_recopy_placed_ranges(tmp_path):
    rng = Ranges()
    rng.add(1, 100, data=os.urandom(6000))
    rng.add(101, 200, data=os.urandom(6000))
    v1 = make_volume(tmp_path, "IYK-S1-V001")

    def free_v1():
        return 11000 - sum(os.path.getsize(os.path.join(r, f)) for r, _, fs in os.walk(v1.mount) for f in fs)
    v1._free = free_v1
    idx = index(tmp_path)
    res = te.run_tap("IYK-S1", 1, [], index=idx, volume=v1, blocks=blocks_tap(rng), **NOSYNC)
    assert res.record["status"] == "partial" and res.record["sealed_volumes"] == ["IYK-S1-V001"]
    v2 = make_volume(tmp_path, "IYK-S1-V002")
    rec = te.run_tap("IYK-S1", 1, [], index=idx, volume=v2, blocks=blocks_tap(rng), **NOSYNC).record
    assert rec["status"] == "complete"
    assert [(f["name"], f["volume"]) for f in rec["blocks"]["files"]] == [
        ("000000001-000000100.bin", "IYK-S1-V001"), ("000000101-000000200.bin", "IYK-S1-V002")]
    assert not os.path.exists(os.path.join(v2.mount, "chain", "blocks", "000000001-000000100.bin"))


def test_a_range_cut_off_from_its_sidecars_gets_them_back(tmp_path):
    rng = Ranges()
    rng.add(1, 100)
    vol = make_volume(tmp_path, "IYK-S1-V001")
    d = os.path.join(vol.mount, "chain", "blocks")
    os.makedirs(d)
    open(os.path.join(d, "000000001-000000100.bin"), "wb").write(rng.objs["blocks/ranges/000000001-000000100.bin"])
    te.run_tap("IYK-S1", 1, [], index=index(tmp_path), volume=vol, blocks=blocks_tap(rng), **NOSYNC)
    assert sorted(os.listdir(d)) == ["000000001-000000100.bin", "000000001-000000100.json", "000000001-000000100.sha256"]


def test_nothing_to_tap_and_malformed_ranges_are_tap_errors(tmp_path):
    vol, idx = make_volume(tmp_path, "IYK-S1-V001"), index(tmp_path)
    with pytest.raises(te.TapError, match="nothing to tap"):
        te.run_tap("IYK-S1", 1, [], index=idx, volume=vol, blocks=blocks_tap(Ranges()), **NOSYNC)
    rng = Ranges()
    rng.objs["blocks/ranges/000000001-000000100.json"] = json.dumps(
        {"format": "mnem-blocks-range/1", "genesis": GEN, "from": "1", "to": 100, "bytes": 3, "sha256": "x"}).encode()
    with pytest.raises(te.TapError, match="malformed"):
        te.run_tap("IYK-S1", 1, [], index=idx, volume=vol, blocks=blocks_tap(rng), **NOSYNC)



def test_macos_appledouble_sidecars_are_ignored(tmp_path):
    book, be, _ = make_book(tmp_path)
    vol, idx = make_volume(tmp_path, "IYK-S1-V001"), index(tmp_path)
    te.run_tap("IYK-S1", 1, [chan(book, be)], index=idx, volume=vol, **NOSYNC)
    for rel in ("taps/._IYK-S1-T0001.journal", "taps/._IYK-S1-T0001.yobj", "manifests/T0001/._x.bin", "taps/._IYK-S1-T0009.journal"):
        open(os.path.join(vol.mount, rel), "wb").write(b"\x00\x05\x16\x07 appledouble")
    assert te._unfinished_taps(vol.mount) == [] and vol.sealed_by() is None
    assert te.SeriesIndex(str(tmp_path / "r.sqlite"), "IYK-S1").rebuild_from_volume(vol.mount) > 0
    assert te.run_tap("IYK-S1", 2, [chan(book, be)], index=idx, volume=vol, **NOSYNC).record["status"] == "complete"


# ── mirroring the book's own namespace (media behind sealed leaves) ──

def listed(backend):
    root = str(backend.root)
    return lambda: te.kuris_under([os.path.relpath(os.path.join(d, f), root).replace(os.sep, "/")
                                   for d, _, fs in os.walk(root) for f in fs], "")


def test_mirror_copies_what_no_keyless_walk_reaches_and_keeps_the_root_last(tmp_path):
    book, be, _ = make_book(tmp_path)
    hidden = os.urandom(5000)               # e.g. media referenced only from inside a sealed leaf
    hk = blake3_kuri(hidden)
    be.write(hk, hidden)
    want = closure(be, book.root_kuri)
    assert hk not in want
    walk_only = make_volume(tmp_path, "IYK-S1-V001")
    te.run_tap("IYK-S1", 1, [chan(book, be)], index=index(tmp_path), volume=walk_only, **NOSYNC)
    assert not on_disk(walk_only, hk)

    vol, idx = make_volume(tmp_path, "IYK-S2-V001"), index(tmp_path, "IYK-S2")
    src = te.Source(be, NS, book_uuid=BOOK, listing=listed(be))
    res = te.run_tap("IYK-S2", 1, [chan(book, be, source=src)], index=idx, volume=vol, **NOSYNC)
    every = listed(be)()                    # the closure, the hidden blob, and older folder versions
    assert res.record["status"] == "complete" and res.written == len(every) > len(want) + 1
    assert all(on_disk(vol, k) and idx.complete(NS, k) for k in every)   # old versions completed too
    assert "open_count" not in res.record["manifests"][0]
    lines = open(os.path.join(vol.mount, "taps", "IYK-S2-T0001.journal")).read().split()
    assert lines[-2] == book.root_kuri.split("://")[1]           # the root is still the last blob written
    again = te.run_tap("IYK-S2", 2, [chan(book, be, from_root=book.root_kuri, source=src)], index=idx,
                       volume=vol, **NOSYNC)
    assert again.written == 0 and again.record["status"] == "complete"


def test_mirror_resumes_after_a_pulled_cable(tmp_path):
    book, be, _ = make_book(tmp_path)
    for i in range(5):
        be.write(blake3_kuri(b"media %d" % i * 999), b"media %d" % i * 999)
    vol, idx = make_volume(tmp_path, "IYK-S2-V001"), index(tmp_path, "IYK-S2")
    flaky = Flaky(be, 4)
    src = te.Source(flaky, NS, book_uuid=BOOK, listing=listed(be))
    with pytest.raises(OSError):
        te.run_tap("IYK-S2", 1, [chan(book, be, source=src)], index=idx, volume=vol,
                   checkpoint_blobs=2, **NOSYNC)
    res = te.run_tap("IYK-S2", 1, [chan(book, be, source=te.Source(be, NS, book_uuid=BOOK, listing=listed(be)))],
                     index=idx, volume=vol, **NOSYNC)
    assert res.record["status"] == "complete"
    every = listed(be)()
    assert all(on_disk(vol, k) and idx.complete(NS, k) for k in every)   # older versions completed too
    assert all("open_count" not in m for m in res.record["manifests"])


def test_kuris_under_takes_only_content_keys():
    h = "ab" + "cd" + "e" * 60
    keys = [f"p/{'b' * 32}/blake3/ab/cd/{h}", f"p/{'b' * 32}/blake3/ab/ce/{h}", f"p/{'b' * 32}/x.json",
            f"p/{'b' * 32}/blake3/ab/cd/{h.upper()}", f"q/blake3/ab/cd/{h}"]
    assert te.kuris_under(keys, f"p/{'b' * 32}/") == [f"blake3://{h}"]


def test_a_bad_object_in_the_prefix_is_skipped_and_reported_not_fatal(tmp_path):
    book, be, _ = make_book(tmp_path)
    good = os.urandom(800)
    be.write(blake3_kuri(good), good)
    liar = "blake3://" + "ab" * 32                 # bytes that do not hash to their key
    be.write(liar, b"not what the key says")
    junk = json.dumps({"ytype": "/ytypes/list/", "items": [{"kuri": "sha256://" + "00" * 32}]}).encode()
    be.write(blake3_kuri(junk), junk)              # an unreachable yObj naming a kuri no tap takes
    vol, idx = make_volume(tmp_path, "IYK-S2-V001"), index(tmp_path, "IYK-S2")
    src = te.Source(be, NS, book_uuid=BOOK, listing=listed(be))
    res = te.run_tap("IYK-S2", 1, [chan(book, be, source=src)], index=idx, volume=vol, **NOSYNC)
    assert res.record["status"] == "complete" and on_disk(vol, blake3_kuri(good))
    why = {k: w for _, k, w in res.skipped}
    assert why[liar].startswith("not mirrored") and why[blake3_kuri(junk)].startswith("left open")
    assert not on_disk(vol, liar) and not idx.complete(NS, blake3_kuri(junk))
    lines = open(os.path.join(vol.mount, "taps", "IYK-S2-T0001.journal")).read().split()
    assert lines[-2] == book.root_kuri.split("://")[1]           # the root is still written last


def test_prefetch_keeps_order_window_and_errors():
    from concurrent.futures import ThreadPoolExecutor
    import threading
    live, peak, lock = [0], [0], threading.Lock()

    def f(x):
        with lock:
            live[0] += 1
            peak[0] = max(peak[0], live[0])
        try:
            if x == 7:
                raise ValueError("seven")
            return x * 2
        finally:
            with lock:
                live[0] -= 1
    with ThreadPoolExecutor(8) as ex:
        assert [y for _, y in te._prefetch(ex, range(6), f, 3)] == [0, 2, 4, 6, 8, 10]
        assert peak[0] <= 3
        with pytest.raises(ValueError):
            list(te._prefetch(ex, range(10), f, 3))


def test_clear_temps_tolerates_a_sidecar_that_vanishes_with_its_file(tmp_path, monkeypatch):
    d = tmp_path / "store" / te.TMP_DIR
    d.mkdir(parents=True)
    (d / "a.1.tmp").write_bytes(b"x")
    (d / "._a.1.tmp").write_bytes(b"y")
    real = os.unlink

    def unlink(p):                       # what macOS does on exFAT: the sidecar goes with its file
        real(p)
        side = os.path.join(os.path.dirname(p), "._" + os.path.basename(p))
        if os.path.exists(side):
            real(side)
    monkeypatch.setattr(te.os, "unlink", unlink)
    monkeypatch.setattr(te.os, "listdir", lambda _d: ["a.1.tmp", "._a.1.tmp"])
    assert te._clear_temps(str(tmp_path)) == 1
    assert not any(d.iterdir())


def test_a_guard_pause_checkpoints_first_so_a_pulled_disk_loses_nothing(tmp_path):
    """The memory guard's pre-wait hook is the session's checkpoint: whatever was written before a pause is
    journaled + indexed before the tap sleeps — even with periodic checkpoints effectively off."""
    book, be, _ = make_book(tmp_path)
    vol, idx = make_volume(tmp_path, "IYK-S1-V001"), index(tmp_path)
    journaled = []

    def lines():
        d = os.path.join(vol.mount, "taps")
        js = [f for f in os.listdir(d) if f.endswith(".journal")] if os.path.isdir(d) else []
        return sum(1 for _ in open(os.path.join(d, js[0]))) if js else 0

    class Guard:
        before_wait = None

        def __call__(self):                       # every read is "a pause" here
            if self.before_wait:
                self.before_wait()
                journaled.append(lines())

    g = Guard()
    res = te.run_tap("IYK-S1", 1, [chan(book, be)], index=idx, volume=vol, throttle=g,
                     checkpoint_blobs=10**6, checkpoint_bytes=10**12, **NOSYNC)
    assert res.record["status"] == "complete" and g.before_wait is None   # cleared when the tap ends (a dead session never checkpoints)
    assert max(journaled) >= 1                    # mid-tap pauses journaled what was written so far


def test_a_fixity_failure_during_an_opened_yobj_walk_stops_the_tap(tmp_path, monkeypatch):
    """#931 re-review: a pre-pause checkpoint that finds a blob that did not read back intact, raised while
    copy_channel walks a mirror-opened yObj, must STOP the tap — never be recorded as "left open"."""
    import os as _os
    book, be, _ = make_book(tmp_path)
    vol, idx = make_volume(tmp_path, "IYK-S1-V001"), index(tmp_path)
    root = str(be.root)

    def listing():
        out = []
        for d, _, fs in _os.walk(root):
            for x in fs:
                p = _os.path.join(d, x)
                out.append((_os.path.relpath(p, root).replace(_os.sep, "/"), _os.path.getsize(p)))
        return te.kuris_with_sizes(out, "")
    src = te.Source(be, NS, book_uuid=BOOK, listing=listing)
    phase = {"now": "mirror", "fired": 0}
    real_walk = te._Session._walk

    def walk(self, s, r, ns):
        phase["now"] = "openwalk" if r != book.root_kuri else "rootwalk"
        return real_walk(self, s, r, ns)

    class Guard:
        before_wait = None

        def __call__(self):
            if phase["now"] == "openwalk" and self.before_wait and not phase["fired"]:
                phase["fired"] = 1
                self.before_wait()
    real_hash = te.hash_file

    def bad(p, cold=False):
        return "blake3://" + "0" * 64 if cold else real_hash(p)
    monkeypatch.setattr(te._Session, "_walk", walk)
    monkeypatch.setattr(te, "hash_file", bad)
    with pytest.raises(te.FixityError):
        te.run_tap("IYK-S1", 1, [chan(book, be, source=src)], index=idx, volume=vol, throttle=Guard(),
                   checkpoint_blobs=10**6, checkpoint_bytes=10**12, **NOSYNC)
    assert phase["fired"] == 1, "the pause happened during an opened-yObj walk"
    assert phase["now"] == "openwalk", "it stopped in the opened-yObj walk, not later at the root"


# ── just in time: the walk reads what the mirror just took from memory or the disk, not the source ──

class CountingSource:
    """A backend that counts reads and `exists` probes per kuri."""
    def __init__(self, backend):
        import collections
        import threading
        self.backend, self.lock = backend, threading.Lock()
        self.reads, self.probes = collections.Counter(), 0

    def exists(self, kuri):
        with self.lock:
            self.probes += 1
        return self.backend.exists(kuri)

    def read(self, kuri):
        with self.lock:
            self.reads[kuri] += 1
        return self.backend.read(kuri)


def test_the_walk_never_fetches_a_mirrored_blob_twice(tmp_path):
    book, be, _ = make_book(tmp_path, n=12)
    vol, idx = make_volume(tmp_path, "IYK-S2-V001"), index(tmp_path, "IYK-S2")
    c = CountingSource(be)
    src = te.Source(c, NS, book_uuid=BOOK, listing=listed(be))
    res = te.run_tap("IYK-S2", 1, [chan(book, be, source=src)], index=idx, volume=vol, **NOSYNC)
    every = listed(be)()
    assert res.record["status"] == "complete" and all(on_disk(vol, k) and idx.complete(NS, k) for k in every)
    twice = {k: n for k, n in c.reads.items() if n > 1}
    assert not twice, f"read from the source more than once: {twice}"
    assert res.walk_reads["memory"] > 0 and res.walk_reads["source"] <= 1     # only the root is unmirrored
    assert c.probes <= 2                     # the root's locate (+ the verify): mirrored children need no HEAD


def test_past_the_cache_cap_the_walk_reads_the_disk_not_the_source(tmp_path, monkeypatch):
    monkeypatch.setattr(te, "WALK_CACHE_BYTES", 1)        # nothing fits in memory
    book, be, _ = make_book(tmp_path, n=12)
    vol, idx = make_volume(tmp_path, "IYK-S2-V001"), index(tmp_path, "IYK-S2")
    c = CountingSource(be)
    src = te.Source(c, NS, book_uuid=BOOK, listing=listed(be))
    res = te.run_tap("IYK-S2", 1, [chan(book, be, source=src)], index=idx, volume=vol, **NOSYNC)
    assert res.record["status"] == "complete"
    assert not {k for k, n in c.reads.items() if n > 1}
    assert res.walk_reads["memory"] == 0 and res.walk_reads["disk"] > 0


def test_a_bad_copy_on_the_disk_is_never_trusted_by_the_walk(tmp_path, monkeypatch):
    """The disk read is re-hashed: a blob that went bad between the mirror's write and the walk is read
    from the source instead (and the checkpoint's own re-hash still decides fixity)."""
    monkeypatch.setattr(te, "WALK_CACHE_BYTES", 1)
    book, be, _ = make_book(tmp_path, n=6)
    vol, idx = make_volume(tmp_path, "IYK-S2-V001"), index(tmp_path, "IYK-S2")
    c = CountingSource(be)
    src = te.Source(c, NS, book_uuid=BOOK, listing=listed(be))
    s = te._Session("IYK-S2", 1, index=idx, next_volume=lambda v: None, flush=lambda m: None,
                    checkpoint_blobs=10**6, checkpoint_bytes=10**12)
    s.enter(vol)
    try:
        ch = chan(book, be, source=src)
        opened = s.mirror_own(ch)
        k = opened[0]
        with open(vol.blob_path(NS, k), "wb") as f:
            f.write(b"rot")
        before = c.reads[k]
        assert s._read(src, NS, k) == be.read(k) and c.reads[k] == before + 1
        assert s.reads["source"] == 1
    finally:
        s.leave()


def test_the_walk_cache_holds_nothing_while_memory_is_short(tmp_path):
    book, be, _ = make_book(tmp_path, n=6)
    vol, idx = make_volume(tmp_path, "IYK-S2-V001"), index(tmp_path, "IYK-S2")

    class Low:
        before_wait = None

        def low(self):
            return True

        def __call__(self):
            pass
    src = te.Source(be, NS, book_uuid=BOOK, listing=listed(be))
    res = te.run_tap("IYK-S2", 1, [chan(book, be, source=src)], index=idx, volume=vol, throttle=Low(), **NOSYNC)
    assert res.record["status"] == "complete" and res.walk_reads["memory"] == 0


def test_reserve_scales_down_for_small_volumes():
    from content import tap_engine as te_
    assert te_.reserve_for(5 * 10**12) == 100 * 10**9            # big disk: 2 %
    assert te_.reserve_for(500 * 10**9) == 20 * 10**9            # mid disk: the 20 GB floor
    assert te_.reserve_for(16 * 2**30) == int(16 * 2**30 * 0.10)  # a 16 GiB container: a tenth, not 20 GB
    assert te_.reserve_for(16 * 2**30) < 16 * 2**30 // 2
