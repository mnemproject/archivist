"""Chunked blobs (`content.chunked`): a file too large to hold in memory, sealed and stored a chunk at a
time, read back by range. REAL store, REAL crypto, the REAL `DeferredWrites` buffer that
`KilaiLocal.staged_writes` uses — the only stand-in is the host object `put_stream` runs on, which
supplies `staged_writes` exactly as `KilaiLocal` does (one `DeferredWrites` per block, flushed on exit)."""
from __future__ import annotations

import contextlib
import io
import os
from types import SimpleNamespace

import blake3
import pytest

from content import chunked
from content.archiver import Archiver
from content.crypto import DecryptionError, generate_key
from content.kilai import KilaiLocal
from content.store import ContentStore, DeferredWrites, LocalDirBackend

CH = 21


class _Mnembook:
    def add_arikuri(self, *a, **k):
        pass

    def list_arikuris(self, channel_id):
        return []


class _Host:
    """What `KilaiLocal.put_stream` touches on `self`: `key` and `staged_writes`.
    `staged_writes` is `KilaiLocal`'s own shape — a fresh `DeferredWrites` over the real store, yielded
    in a book namespace and flushed on exit — and it records the most bytes any one block buffered."""

    def __init__(self, store: ContentStore, key: bytes):
        self.store, self.key = store, key
        self.blocks = 0
        self.peak_buffered = 0

    @contextlib.contextmanager
    def staged_writes(self):
        deferred = DeferredWrites(self.store)
        yield SimpleNamespace(archiver=Archiver(deferred, _Mnembook()), channel_id=CH, book_uuid="b")
        self.peak_buffered = max(self.peak_buffered,
                                 sum(len(d) for d in deferred.buffered().values()))
        self.blocks += 1
        deferred.flush()

    put_stream = KilaiLocal.put_stream


@pytest.fixture
def world(tmp_path):
    store = ContentStore(LocalDirBackend(tmp_path))
    key = generate_key()
    return SimpleNamespace(store=store, key=key, host=_Host(store, key),
                           reader=Archiver(store, _Mnembook()))


def _put(world, data: bytes, chunk: int = 64 * 1024, observe=None) -> dict:
    return world.host.put_stream(io.BytesIO(data), observe=observe, chunk_size=chunk)


def test_A_FILE_ROUND_TRIPS_AS_CHUNKS_AND_ITS_MANIFEST_IS_ITS_ADDRESS(world):
    data = os.urandom(1_000_003)                       # not a multiple of the chunk: a short last chunk
    out = _put(world, data)
    assert out["size"] == len(data) and out["blake3"] == blake3.blake3(data).hexdigest()
    manifest = world.reader.open_manifest(out["kuri"], CH, key=world.key)
    assert manifest is not None and len(manifest.chunks) == 16
    assert out["derivative_kuris"] == [*manifest.chunks, out["kuri"]], "every chunk AND the manifest"
    assert b"".join(world.reader.iter_plaintext(manifest, CH, key=world.key)) == data


def test_A_RANGED_READ_FETCHES_ONLY_THE_CHUNKS_IT_FALLS_IN(world, monkeypatch):
    data = os.urandom(640 * 1024)                      # ten 64 KiB chunks
    out = _put(world, data)
    manifest = world.reader.open_manifest(out["kuri"], CH, key=world.key)
    fetched = []
    real = world.store.get
    monkeypatch.setattr(world.store, "get", lambda k: fetched.append(k) or real(k))
    got = world.reader.read_range(manifest, 200_000, 260_000, CH, key=world.key)
    assert got == data[200_000:260_000]
    assert fetched == list(manifest.chunks[3:4]), "a 60 KB read inside one chunk fetched others"
    fetched.clear()
    assert world.reader.read_range(manifest, 60_000, 70_000, CH, key=world.key) == data[60_000:70_000]
    assert fetched == list(manifest.chunks[0:2]), "a read across one boundary fetches exactly two"


def test_A_RANGE_OUTSIDE_THE_BLOB_IS_REFUSED_AND_AN_EMPTY_ONE_IS_EMPTY(world):
    out = _put(world, b"x" * 100_000)
    manifest = world.reader.open_manifest(out["kuri"], CH, key=world.key)
    assert world.reader.read_range(manifest, 5, 5, CH, key=world.key) == b""
    assert world.reader.read_range(manifest, 99_990, None, CH, key=world.key) == b"x" * 10
    for bad in ((0, 100_001), (-1, 10), (50, 40)):
        with pytest.raises(chunked.ChunkedError):
            world.reader.read_range(manifest, *bad, CH, key=world.key)


def test_MEMORY_IS_BOUNDED_BY_ONE_CHUNK_WHATEVER_THE_FILE_SIZE(world):
    """The whole point. `DeferredWrites` holds every put until its block flushes, so one block for the
    whole file would buffer the whole file. Each chunk is its own block — one object, so never scanned
    for references (the #779 gate) — and the peak any block buffered is one sealed chunk."""
    chunk = 64 * 1024
    data = os.urandom(chunk * 23 + 7)                  # 24 chunks
    _put(world, data, chunk)
    assert world.host.peak_buffered <= chunk + 12 + 16, world.host.peak_buffered
    assert world.host.blocks == 24 + 1, "one block per chunk, then the manifest's"


def test_OBSERVE_SEES_EVERY_BYTE_ONCE_IN_ORDER(world):
    data = os.urandom(300_000)
    seen = bytearray()
    _put(world, data, observe=seen.extend)
    assert bytes(seen) == data


def test_A_PLAIN_BLOB_IS_NOT_A_MANIFEST_AND_READS_AS_BEFORE(world):
    kuri = world.reader.archive(b"an ordinary small file", CH, key=world.key)
    assert world.reader.open_manifest(kuri, CH, key=world.key) is None
    assert world.reader.retrieve(kuri, CH, key=world.key) == b"an ordinary small file"


def test_A_PLAIN_BLOB_THAT_LOOKS_LIKE_A_MANIFEST_IS_STILL_A_PLAIN_BLOB(world):
    """What a blob IS is decided by which context authenticates it, never by its content."""
    out = _put(world, os.urandom(100_000))
    manifest = world.reader.open_manifest(out["kuri"], CH, key=world.key)
    mimic = world.reader.archive(manifest.to_bytes(), CH, key=world.key)
    assert world.reader.open_manifest(mimic, CH, key=world.key) is None
    assert world.reader.retrieve(mimic, CH, key=world.key) == manifest.to_bytes()


def test_A_WHOLE_BLOB_READ_OF_A_MANIFEST_IS_NAMED_NOT_REASSEMBLED(world):
    out = _put(world, os.urandom(200_000))
    with pytest.raises(chunked.ChunkedBlobError) as e:
        world.reader.retrieve(out["kuri"], CH, key=world.key)
    assert e.value.manifest.size == 200_000 and "read_range" in str(e.value)


def test_A_CHUNK_OUT_OF_ITS_PLACE_WILL_NOT_OPEN(world):
    """The kuri pins a chunk's bytes; its AAD pins its position. Two chunks swapped in a manifest, or a
    chunk from another file, fail to open — the order the manifest states is binding."""
    out = _put(world, os.urandom(200_000))
    m = world.reader.open_manifest(out["kuri"], CH, key=world.key)
    swapped = chunked.Manifest(file_id=m.file_id, size=m.size, blake3=m.blake3,
                               chunks=(m.chunks[1], m.chunks[0], *m.chunks[2:]), chunk_size=m.chunk_size)
    with pytest.raises(DecryptionError):
        world.reader.read_range(swapped, 0, 10, CH, key=world.key)
    other = world.reader.open_manifest(_put(world, os.urandom(200_000))["kuri"], CH, key=world.key)
    spliced = chunked.Manifest(file_id=m.file_id, size=m.size, blake3=m.blake3,
                               chunks=(other.chunks[0], *m.chunks[1:]), chunk_size=m.chunk_size)
    with pytest.raises(DecryptionError):
        world.reader.read_range(spliced, 0, 10, CH, key=world.key)


def test_THE_WRONG_KEY_OR_CHANNEL_OPENS_NOTHING(world):
    out = _put(world, os.urandom(100_000))
    with pytest.raises(DecryptionError):
        world.reader.open_manifest(out["kuri"], CH, key=generate_key())
    with pytest.raises(DecryptionError):
        world.reader.open_manifest(out["kuri"], CH + 1, key=world.key)


def test_A_MANIFEST_THAT_DOES_NOT_ADD_UP_IS_REFUSED():
    kx, ky = "blake3://" + "1" * 64, "blake3://" + "2" * 64
    ok = dict(file_id="ab" * 16, size=10, blake3="0" * 64, chunks=(kx,), chunk_size=8)
    with pytest.raises(chunked.ChunkedError):
        chunked.Manifest(**ok)                         # 10 bytes in 8-byte chunks is 2 chunks
    chunked.Manifest(**dict(ok, chunks=(kx, ky)))
    good = dict(ok, chunks=(kx, ky))
    for bad in (dict(file_id="zz" * 16), dict(size=-1, chunks=()), dict(format="mnem-chunked-v9"),
                dict(chunks=("x", "y")), dict(blake3="short")):
        with pytest.raises(chunked.ChunkedError):
            chunked.Manifest(**{**good, **bad})
    with pytest.raises(chunked.ChunkedError):
        chunked.Manifest.from_bytes(b'{"format":"mnem-chunked-v1","extra":1}')


def test_AN_EMPTY_FILE_IS_A_MANIFEST_WITH_NO_CHUNKS(world):
    out = _put(world, b"")
    m = world.reader.open_manifest(out["kuri"], CH, key=world.key)
    assert m.size == 0 and m.chunks == () and out["derivative_kuris"] == [out["kuri"]]
    assert b"".join(world.reader.iter_plaintext(m, CH, key=world.key)) == b""


def test_ITER_CHUNKS_FILLS_EVERY_CHUNK_FROM_SHORT_READS():
    class Trickle(io.RawIOBase):
        def __init__(self, data):
            self.buf = io.BytesIO(data)

        def read(self, n=-1):
            return self.buf.read(min(n, 3) if n and n > 0 else 3)

    pieces = list(chunked.iter_chunks(Trickle(b"a" * 25), 10))
    assert [len(p) for p in pieces] == [10, 10, 5]


def test_A_STREAM_THAT_RETURNS_NONE_IS_REFUSED_NOT_TAKEN_FOR_ITS_END():
    """A non-blocking stream with nothing ready answers `None`; treating it as the end would seal a
    truncated file under a manifest that vouches for it (gate L5)."""
    class NotReady(io.RawIOBase):
        calls = 0

        def read(self, n=-1):
            NotReady.calls += 1
            return b"abc" if NotReady.calls == 1 else None

    with pytest.raises(chunked.ChunkedError):
        list(chunked.iter_chunks(NotReady(), 10))


def test_A_HUGE_FILE_GETS_LARGER_CHUNKS_FROM_ITS_HINT_AND_IS_REFUSED_WITHOUT_ONE(world, monkeypatch):
    """Every chunk is an arikuri of one commit, and a commit carries at most 2046 (gate L6)."""
    assert chunked.chunk_size_for(None) == chunked.CHUNK_SIZE
    assert chunked.chunk_size_for(chunked.CHUNK_SIZE * chunked.MAX_CHUNKS) == chunked.CHUNK_SIZE
    big = 100 * 1024 ** 3                               # 100 GB
    size = chunked.chunk_size_for(big)
    assert size % (1024 * 1024) == 0 and -(-big // size) <= chunked.MAX_CHUNKS
    monkeypatch.setattr(chunked, "MAX_CHUNKS", 3)
    with pytest.raises(chunked.ChunkedError) as e:
        _put(world, os.urandom(4 * 1024), chunk=1024)
    assert "size_hint" in str(e.value)
    out = world.host.put_stream(io.BytesIO(os.urandom(4 * 1024)), size_hint=4 * 1024)
    assert len(out["derivative_kuris"]) - 1 <= 3


def test_A_MANIFEST_IS_CHECKED_EXACTLY():
    """Gate L1: one spelling of each field and nothing near it — a reader that lives forever."""
    good = dict(file_id="ab" * 16, size=10, blake3="0" * 64,
                chunks=("blake3://" + "a" * 64, "blake3://" + "b" * 64), chunk_size=8)
    chunked.Manifest(**good)
    for bad in (dict(file_id="0x" + "a" * 30), dict(file_id=" " + "a" * 31), dict(file_id="AB" * 16),
                dict(file_id="a_" * 16), dict(size=True), dict(chunk_size=True), dict(blake3="z" * 64),
                dict(chunks=("blake3://", "blake3://" + "b" * 64))):
        with pytest.raises(chunked.ChunkedError):
            chunked.Manifest(**{**good, **bad})


def test_A_MANIFEST_THAT_OPENS_BUT_DOES_NOT_PARSE_IS_NOT_CALLED_A_WRONG_KEY(world):
    """Gate L4: bytes sealed under the manifest context by a key holder, that do not parse, are a
    malformed manifest — the key was right, and saying otherwise sends somebody after the wrong fault."""
    from content.crypto import seal

    junk = seal(b'{"format":"mnem-chunked-v1"}', world.key, context=chunked.manifest_context(CH))
    kuri = world.store.put(junk)
    with pytest.raises(chunked.MalformedManifest):
        world.reader.open_manifest(kuri, CH, key=world.key)
    with pytest.raises(chunked.MalformedManifest):
        world.reader.retrieve(kuri, CH, key=world.key)


# ---- the real `KilaiLocal`, over the real proxy store, pushed and anchored (gate M1) --------------

def _bootstrap_fixtures():
    import sys
    from pathlib import Path

    here = Path(__file__).resolve()
    tests = here.parents[2] / "bootstrap" / "tests"
    if not tests.exists():
        pytest.skip("the bootstrap service's tests are not beside this one")
    sys.path.insert(0, str(tests))
    try:
        import bootstrap  # noqa: F401,PLC0415 — the one reason to skip: the package is not on this path
    except ImportError as e:
        pytest.skip(f"the bootstrap package is not importable here: {e}")
    # FIXTURES THAT MOVED ARE A FAILURE, NOT A SKIP (#779 round 2): a skip here would quietly turn the
    # attestation pin into nothing, and the green gate forbids only failures.
    from test_kilai_window import CID, KEY, _origin, _shallow  # noqa: PLC0415
    return CID, KEY, _origin, _shallow


def test_REAL_KILAI_PUT_STREAM_THEN_A_PUSH_ATTESTS_EVERY_CHUNK_AND_THE_MANIFEST(tmp_path):
    """The double above stands in for `KilaiLocal`'s `staged_writes` only. This runs the real one —
    `CachingProxyBackend` over origin, `stage_record` with the returned `derivative_kuris`, a real push
    — and pins that every chunk AND the manifest are arikuris on the chain and held at origin, with
    real-size 8 MiB chunks (the origin here is a local directory; the gateway's per-object path for
    an over-size sealed chunk is exercised live, not in this suite)."""
    import json

    from content.leaf import build_document_leaf

    CID_, KEY_, _origin, _shallow = _bootstrap_fixtures()
    origin_s, chain = _origin(tmp_path)
    kl = _shallow(tmp_path, origin_s, chain)
    data = os.urandom(2 * chunked.CHUNK_SIZE + 12345)                    # 3 real chunks
    out = kl.put_stream(io.BytesIO(data))
    assert len(out["derivative_kuris"]) == 4
    rec = build_document_leaf(kl.origin.book_uuid, out["kuri"], mime_type="video/mp4", label="v",
                              description="a chunked video")
    t = "2026-10-01T10:00:00Z"
    kl.stage_record("/v/a.yobj", json.dumps(rec).encode(), recorded_at=t,
                    derivative_kuris=out["derivative_kuris"], derivative_bytes=out["size"])
    kl.push_shallow(signer="op", committed_at=t)
    missing = [k for k in out["derivative_kuris"] if k not in chain.arikuris[CID_]]
    assert not missing, f"{len(missing)} of the file's blobs were not attested"
    held = origin_s.book_store(kl.origin.book_uuid)
    assert all(held.has(k) for k in out["derivative_kuris"]), "origin is missing a chunk"
    with pytest.raises(chunked.ChunkedBlobError):
        kl.read_kuri(out["kuri"])
    m = kl._archiver().open_manifest(out["kuri"], CID_, key=KEY_)
    assert b"".join(kl._archiver().iter_plaintext(m, CID_, key=KEY_)) == data


def test_REAL_KILAI_A_READ_THAT_FAILS_PART_WAY_LEAVES_NO_MANIFEST(tmp_path):
    CID_, _KEY, _origin, _shallow = _bootstrap_fixtures()
    origin_s, chain = _origin(tmp_path)
    kl = _shallow(tmp_path, origin_s, chain)

    class Boom(io.RawIOBase):
        n = 0

        def read(self, size=-1):
            Boom.n += 1
            if Boom.n > 6:
                raise IOError("disk gone")
            return b"z" * 4096

    before = set(chain.arikuris.get(CID_, []))
    with pytest.raises(IOError):
        kl.put_stream(Boom(), chunk_size=4096)
    assert list(kl.pending_log.actions) == [], "a failed stream staged something"
    assert set(chain.arikuris.get(CID_, [])) == before, "a failed stream attested something"


# ---- several chunks in flight (put_stream's in_flight) -----------------------------------------------------

class _SlowStore:
    """A store whose `put` takes a while and may finish out of order — and counts how many run at once."""

    def __init__(self, inner, delay=0.03, jitter=True):
        import threading
        self.inner, self.delay, self.jitter = inner, delay, jitter
        self.now = self.peak = 0
        self.lock = threading.Lock()

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def put(self, data: bytes, **kw) -> str:
        import random
        import time
        with self.lock:
            self.now += 1
            self.peak = max(self.peak, self.now)
        try:
            time.sleep(self.delay * (random.random() * 2 if self.jitter else 1))
            return self.inner.put(data, **kw)
        finally:
            with self.lock:
                self.now -= 1


def _slow_host(world, **kw):
    slow = _SlowStore(world.store, **kw)
    host = _Host(slow, world.key)
    return host, slow


@pytest.mark.parametrize("n", [2, 4, 7])
def test_CHUNKS_IN_FLIGHT_ROUND_TRIP_IN_ORDER_AND_MATCH_THE_ONE_AT_A_TIME_FILE(world, n):
    data = os.urandom(13 * 4096 + 77)                                   # 14 chunks, a short last one
    host, slow = _slow_host(world)
    seen: list = []
    out = host.put_stream(io.BytesIO(data), chunk_size=4096, in_flight=n, observe=seen.append)
    assert b"".join(seen) == data, "observe did not see the file in order"
    assert out["size"] == len(data) and out["blake3"] == blake3.blake3(data).hexdigest()
    manifest = world.reader.open_manifest(out["kuri"], CH, key=world.key)
    assert len(manifest.chunks) == 14 and out["derivative_kuris"][:-1] == list(manifest.chunks)
    assert b"".join(world.reader.iter_plaintext(manifest, CH, key=world.key)) == data
    assert 1 < slow.peak <= n, f"{slow.peak} writes ran at once with in_flight={n}"


class _FourAtOnce:
    """A store whose chunk writes return only `together` at a time: each waits inside `put` until that many are in it.
    The writes after the first `chunks` (the manifest) go straight through."""

    def __init__(self, inner, together, chunks, patience):
        import itertools
        import threading
        self.inner, self.chunks, self.patience = inner, chunks, patience
        self.door, self.n, self.met = threading.Barrier(together), itertools.count(), []

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def put(self, data: bytes, **kw) -> str:
        if next(self.n) < self.chunks:
            self.met.append(self.door.wait(self.patience))      # BrokenBarrierError when the others never come
        return self.inner.put(data, **kw)


def test_FOUR_IN_FLIGHT_MEANS_FOUR_WRITES_WAIT_ON_THEIR_ROUND_TRIP_TOGETHER(world):
    """What makes it fast on a slow link: 16 writes cost 4 round trips, not 16. Counted, not timed: a clock says how
    busy the machine is. No write returns until four are waiting, so with fewer at once, at any point of the file, none
    ever would. The patience only bounds that failure; a pass never waits for it."""
    data = os.urandom(16 * 4096)
    store = _FourAtOnce(world.store, together=4, chunks=16, patience=60)
    out = _Host(store, world.key).put_stream(io.BytesIO(data), chunk_size=4096, in_flight=4)
    assert sorted(store.met) == sorted([0, 1, 2, 3] * 4), "the 16 writes did not go as four groups of four"
    manifest = world.reader.open_manifest(out["kuri"], CH, key=world.key)
    assert b"".join(world.reader.iter_plaintext(manifest, CH, key=world.key)) == data


def test_A_WRITE_THAT_FAILS_IN_FLIGHT_RAISES_AND_LEAVES_NO_MANIFEST(world):
    host, slow = _slow_host(world)
    calls = {"n": 0}
    real = slow.put

    def flaky(data, **kw):
        calls["n"] += 1
        if calls["n"] == 5:
            raise IOError("origin said no")
        return real(data, **kw)
    slow.put = flaky
    with pytest.raises(IOError, match="origin said no"):
        host.put_stream(io.BytesIO(os.urandom(20 * 4096)), chunk_size=4096, in_flight=4)
    assert calls["n"] < 20, "the reading did not stop after a write failed"


def test_A_READ_THAT_FAILS_WITH_CHUNKS_IN_FLIGHT_RAISES(world):
    host, _ = _slow_host(world)

    class Boom(io.RawIOBase):
        n = 0

        def readable(self):
            return True

        def read(self, size=-1):
            Boom.n += 1
            if Boom.n > 9:
                raise IOError("disk gone")
            return b"z" * min(size, 4096)
    with pytest.raises(IOError, match="disk gone"):
        host.put_stream(Boom(), chunk_size=4096, in_flight=4)


def test_REAL_KILAI_CHUNKS_IN_FLIGHT_ARE_ALL_ATTESTED_AND_READ_BACK(tmp_path):
    import json

    from content.leaf import build_document_leaf

    CID_, KEY_, _origin, _shallow = _bootstrap_fixtures()
    origin_s, chain = _origin(tmp_path)
    kl = _shallow(tmp_path, origin_s, chain)
    data = os.urandom(5 * chunked.CHUNK_SIZE + 999)                    # 6 real chunks, 4 at a time
    out = kl.put_stream(io.BytesIO(data), in_flight=4)
    assert len(out["derivative_kuris"]) == 7
    rec = build_document_leaf(kl.origin.book_uuid, out["kuri"], mime_type="video/mp4", label="v",
                              description="a chunked video, sealed four chunks at a time")
    t = "2026-11-17T10:00:00Z"
    kl.stage_record("/v/b.yobj", json.dumps(rec).encode(), recorded_at=t,
                    derivative_kuris=out["derivative_kuris"], derivative_bytes=out["size"])
    kl.push_shallow(signer="op", committed_at=t)
    assert not [k for k in out["derivative_kuris"] if k not in chain.arikuris[CID_]]
    held = origin_s.book_store(kl.origin.book_uuid)
    assert all(held.has(k) for k in out["derivative_kuris"])
    m = kl._archiver().open_manifest(out["kuri"], CID_, key=KEY_)
    assert b"".join(kl._archiver().iter_plaintext(m, CID_, key=KEY_)) == data


# ---- the record's declaration of a chunked source (flat-commit-fee plan, phase 1) ---------------------------

def test_A_RECORD_DECLARES_ITS_CHUNKED_SOURCE_AND_THE_DECLARATION_READS_BACK(world):
    from content.leaf import build_document_leaf, build_media_leaf
    data = os.urandom(3 * 4096 + 11)
    out = world.host.put_stream(io.BytesIO(data), chunk_size=4096)
    assert out["chunks"] == 4
    decl = {"chunks": out["chunks"], "size": out["size"]}
    for rec in (build_document_leaf("bk", out["kuri"], mime_type="video/quicktime", label="a.mov", chunked=decl),
                build_media_leaf("bk", out["kuri"], mime_type="application/octet-stream", label="a.bin",
                                 chunked=decl)):
        assert rec["source"]["layout"] == chunked.LAYOUT
        d = chunked.declared_layout(rec)
        assert (d.manifest_kuri, d.chunks, d.size) == (out["kuri"], 4, len(data))
        manifest = world.reader.open_manifest(d.manifest_kuri, CH, key=world.key)
        assert chunked.agrees(d, manifest) is None


def test_A_RECORD_WITHOUT_A_DECLARATION_IS_ONE_OBJECT():
    from content.leaf import build_document_leaf
    rec = build_document_leaf("bk", "blake3://" + "ab" * 32, mime_type="text/plain", label="n.txt")
    assert "layout" not in rec["source"] and chunked.declared_layout(rec) is None
    assert chunked.declared_layout({}) is None and chunked.declared_layout({"source": "x"}) is None


@pytest.mark.parametrize("bad", [
    {"layout": "chunked-manifest:v2"}, {"layout": None}, {"chunks": 0}, {"chunks": True}, {"chunks": "4"},
    {"size": -1}, {"size": 1.5}, {"ypath": "files/blake3/ab/cd/x.ydata"}, {"ypath": "/bk/../etc/hosts"},
    {"ypath": "/../files/blake3/cd/cd/" + "cd" * 32 + ".ydata"}, {"ypath": "/bk/files/../x/y/" + "cd" * 32 + ".ydata"},
    {"ypath": "/bk/files/blake3/a/b/XYZ.ydata"}, {"ypath": "//bk//files/blake3/cd/cd/" + "cd" * 32 + ".ydata"},
    {"ypath": "/bk/files/blake3/zz/zz/" + "cd" * 32 + ".ydata"}, {"chunks": 500, "size": 100},
])
def test_A_DECLARATION_THIS_READER_CANNOT_HONOUR_IS_REFUSED_NOT_GUESSED(bad):
    from content.files import ypath_for
    source = {"mime_type": "video/mp4", "ypath": ypath_for("bk", "blake3://" + "cd" * 32),
              "layout": chunked.LAYOUT, "chunks": 4, "size": 100}
    source.update(bad)
    with pytest.raises(chunked.ChunkedError):
        chunked.declared_layout({"source": source})


def test_AN_EMPTY_FILE_DECLARES_NO_CHUNKS_AND_ONLY_AN_EMPTY_FILE_MAY(world):
    from content.files import ypath_for
    out = world.host.put_stream(io.BytesIO(b""), chunk_size=4096)
    assert (out["chunks"], out["size"]) == (0, 0)
    src = chunked.declare_layout({"mime_type": "text/plain", "ypath": ypath_for("bk", out["kuri"])}, chunks=0, size=0)
    assert chunked.declared_layout({"source": src}).chunks == 0
    with pytest.raises(chunked.ChunkedError):
        chunked.declare_layout({"mime_type": "x", "ypath": ypath_for("bk", out["kuri"])}, chunks=0, size=5)


def test_A_MANIFEST_THAT_DISAGREES_WITH_ITS_DECLARATION_IS_NAMED(world):
    out = world.host.put_stream(io.BytesIO(os.urandom(2 * 4096)), chunk_size=4096)
    manifest = world.reader.open_manifest(out["kuri"], CH, key=world.key)
    assert "declares 3 chunks" in chunked.agrees(chunked.DeclaredLayout(out["kuri"], 3, out["size"]), manifest)
    assert "declares 1 bytes" in chunked.agrees(chunked.DeclaredLayout(out["kuri"], 2, 1), manifest)


def test_AN_EXTRACTOR_FIELD_CANNOT_FORGE_A_DECLARATION():
    """`rich` (EXIF/probe facts from the FILE) must never set or replace `source` and its declaration."""
    from content.leaf import build_media_leaf
    rec = build_media_leaf("bk", "blake3://" + "ef" * 32, mime_type="application/octet-stream", label="a.bin",
                           rich={"source": {"layout": chunked.LAYOUT, "chunks": 1, "size": 1, "ypath": "/x"},
                                 "layout": chunked.LAYOUT})
    assert "layout" not in rec["source"] and chunked.declared_layout(rec) is None


# ---- docs/flat-commit-fee-plan.md phase 6: no chunk ceiling for a declared record; a seal that resumes ----

def test_AN_UNBOUNDED_FILE_KEEPS_ITS_CHUNK_SIZE_AND_HAS_NO_CHUNK_CEILING(world, monkeypatch):
    """A record that declares its layout files only the manifest, so a commit does not bound its chunks."""
    assert chunked.chunk_size_for(10 ** 12, bounded=False) == chunked.CHUNK_SIZE
    assert chunked.chunk_size_for(10 ** 12) > chunked.CHUNK_SIZE            # a bounded one still grows
    monkeypatch.setattr(chunked, "MAX_CHUNKS", 3)
    for in_flight in (1, 3):
        data = os.urandom(8 * 1024 + 5)
        out = world.host.put_stream(io.BytesIO(data), chunk_size=1024, bounded=False, in_flight=in_flight)
        assert out["chunks"] == 9 and out["attest_kuris"] == [out["kuri"]]
        manifest = world.reader.open_manifest(out["kuri"], CH, key=world.key)
        assert b"".join(world.reader.iter_plaintext(manifest, CH, key=world.key)) == data


class _Dies(io.RawIOBase):
    """A file that stops being readable after `after` bytes — an instance restarted mid-seal."""

    def __init__(self, data: bytes, after: int):
        self.buf, self.after, self.pos = data, after, 0

    def readable(self):
        return True

    def read(self, n=-1):
        if self.pos >= self.after:
            raise OSError("the instance went away")
        n = len(self.buf) - self.pos if n is None or n < 0 else n
        out = self.buf[self.pos:min(self.pos + n, self.after)]
        self.pos += len(out)
        return out


@pytest.mark.parametrize("in_flight", [1, 3])
def test_A_SEAL_THAT_STOPS_RESUMES_FROM_ITS_PROGRESS_AND_SEALS_NOTHING_TWICE(world, monkeypatch, in_flight):
    data = os.urandom(10 * 1024 + 7)                                     # 11 chunks of 1 KiB
    kept: list = []
    with pytest.raises(OSError):
        world.host.put_stream(_Dies(data, 7 * 1024), chunk_size=1024, bounded=False, in_flight=in_flight,
                              checkpoint=kept.append, checkpoint_every=2)
    assert kept and all(len(p.kuris) % 2 == 0 for p in kept)
    assert len({p.started_at for p in kept}) == 1 and kept[0].started_at > 0
    progress = chunked.SealProgress.from_bytes(kept[-1].to_bytes())      # as it would come back from a note
    assert progress == kept[-1] and 2 <= len(progress.kuris) <= 6

    sealed: list = []
    real = chunked.seal_chunk
    monkeypatch.setattr(chunked, "seal_chunk", lambda *a, **k: sealed.append(k["index"]) or real(*a, **k))
    seen = bytearray()
    out = world.host.put_stream(io.BytesIO(data), chunk_size=1024, bounded=False, in_flight=in_flight,
                                resume=progress, observe=seen.extend)
    assert bytes(seen) == data                                           # observe sees the WHOLE file again
    assert sorted(sealed) == list(range(len(progress.kuris), 11))        # only what was not sealed yet
    assert out["blake3"] == blake3.blake3(data).hexdigest() and out["size"] == len(data)
    manifest = world.reader.open_manifest(out["kuri"], CH, key=world.key)
    assert manifest.file_id == progress.file_id and manifest.chunks[:len(progress.kuris)] == progress.kuris
    assert b"".join(world.reader.iter_plaintext(manifest, CH, key=world.key)) == data


def test_PROGRESS_THAT_DOES_NOT_FIT_THE_FILE_IS_REFUSED(world):
    data = os.urandom(6 * 1024)
    kept: list = []
    world.host.put_stream(io.BytesIO(data), chunk_size=1024, bounded=False, checkpoint=kept.append,
                          checkpoint_every=4)
    progress = kept[-1]
    with pytest.raises(chunked.ChunkedError, match="chunks of 1024"):     # sealed at another chunk size
        world.host.put_stream(io.BytesIO(data), chunk_size=2048, bounded=False, resume=progress)
    with pytest.raises(chunked.ChunkedError, match="ends before"):        # a shorter file
        world.host.put_stream(io.BytesIO(data[:3 * 1024]), chunk_size=1024, bounded=False, resume=progress)
    for gone in (progress.kuris[:-1] + ("blake3://" + "0" * 64,),         # its newest chunk is not there
                 ("blake3://" + "0" * 64,) + progress.kuris[1:]):        # its OLDEST is not (a reaper's first)
        with pytest.raises(chunked.ChunkedError, match="not at origin"):
            world.host.put_stream(io.BytesIO(data), chunk_size=1024, bounded=False,
                                  resume=chunked.SealProgress(file_id=progress.file_id, chunk_size=1024,
                                                              kuris=gone))


def test_SEAL_PROGRESS_IS_CHECKED_EXACTLY():
    good = chunked.SealProgress(file_id="ab" * 16, chunk_size=8, kuris=("blake3://" + "a" * 64,), started_at=5)
    assert chunked.SealProgress.from_bytes(good.to_bytes()) == good
    for bad in (dict(file_id="zz" * 16), dict(chunk_size=0), dict(chunk_size=True), dict(kuris=("x",)),
                dict(kuris=["blake3://" + "a" * 64]), dict(started_at=-1), dict(started_at=True)):
        with pytest.raises(chunked.ChunkedError):
            chunked.SealProgress(**{**dict(file_id="ab" * 16, chunk_size=8, kuris=()), **bad})
    with pytest.raises(chunked.ChunkedError):
        chunked.SealProgress.from_bytes(b'{"format":"other","file_id":"' + b"ab" * 16 + b'","chunk_size":8,"kuris":[]}')
    with pytest.raises(chunked.ChunkedError):                            # no start time: not this format
        chunked.SealProgress.from_bytes(b'{"format":"mnem-seal-progress-v1","file_id":"' + b"ab" * 16 +
                                        b'","chunk_size":8,"kuris":[]}')


def test_NO_PROGRESS_IS_KEPT_THAT_ENDS_IN_THE_SHORT_LAST_CHUNK(world):
    """Progress ending in the file's short last chunk could never resume ("ends before"): it is not kept."""
    kept: list = []
    world.host.put_stream(io.BytesIO(os.urandom(3 * 1024 + 5)), chunk_size=1024, bounded=False,
                          checkpoint=kept.append, checkpoint_every=2)
    assert [len(p.kuris) for p in kept] == [2]                           # not 4: the 4th chunk is 5 bytes
    kept.clear()
    world.host.put_stream(io.BytesIO(os.urandom(3 * 1024 + 5)), chunk_size=1024, bounded=False, in_flight=3,
                          checkpoint=kept.append, checkpoint_every=2)
    assert [len(p.kuris) for p in kept] == [2]


def test_A_TERABYTE_MANIFEST_OPENS_AND_A_RANGED_READ_IS_STILL_ONE_CHUNK(world):
    """~120,000 chunk addresses (~9 MB): sealed, opened and planned in well under a second each."""
    import time
    size = 10 ** 12
    n = -(-size // chunked.CHUNK_SIZE)
    m = chunked.Manifest(file_id="ab" * 16, size=size, blake3="0" * 64,
                         chunks=tuple("blake3://" + f"{i:064x}" for i in range(n)), chunk_size=chunked.CHUNK_SIZE)
    t = time.monotonic()
    token = chunked.seal_manifest(m, world.key, channel_id=CH)
    back = chunked.unseal_manifest(token, world.key, channel_id=CH)
    assert back == m and 8_000_000 < len(m.to_bytes()) < 10_000_000
    assert chunked.plan_range(back, size - 100, size) == [(n - 1, back.chunk_length(n - 1) - 100,
                                                           back.chunk_length(n - 1))]
    assert time.monotonic() - t < 10
