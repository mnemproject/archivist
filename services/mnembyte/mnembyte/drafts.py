"""The DRAFT store — where an upload's bytes land before they are archived.

A holder's browser never sends file bytes to the drive. The drive opens a RESUMABLE upload session on the
tenant's draft bucket for one object, hands the browser the session URI, and the browser PUTs the file
there in pieces (a 200 GB file survives a dropped connection). When the browser says it is done, the drive
reads the object back once, streaming it through `KilaiLocal.put_stream` into the book, and deletes it. The
bucket's lifecycle rule (7 days) removes anything abandoned.

A LONG SEAL LEAVES A NOTE beside its draft (`put_note`, `<draft>.seal`): how far it got, so a seal stopped by a
restart or a deploy resumes instead of starting over (a 1 TB file takes hours to seal). A note is small, holds
no secret, and goes with its draft — deleted with it, or by the same lifecycle rule.

A LARGE FILE MAY ARRIVE IN PIECES SENT SIDE BY SIDE. A resumable session takes its bytes strictly in order,
so one session is one connection's worth of speed. The drive may instead open one session per PIECE (each
its own draft object, each declared at its exact size) and, once every piece has arrived, `compose` them in
order into the one draft object the rest of the path reads. Composing is the bucket's own operation: no
byte passes through the drive, and the composed object carries a CRC32C like any other.

`DraftStore` is the seam: `GcsDrafts` in production, `MemoryDrafts` under test. ABSENCE IS `None` IN BOTH
— `stat` answers None for an object that is not there, and the GCS adapter gets that from
`Bucket.get_blob`, which itself returns None for a missing object (no exception to translate, so the
double cannot be simpler than the real thing in the one dimension the complete route branches on).
"""
from __future__ import annotations

import io
import threading
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Callable, Optional, Protocol

#: How the seal reads a draft back: blocks this large, this many fetched ahead of the one being read, on
#: this many connections. One 8 MiB request at a time ran at ~16 MB/s (each waited on its own round trip),
#: and that read was what the 4 chunk writers waited on. Memory: up to AHEAD blocks (≈ 192 MiB).
READ_BLOCK = 64 * 1024 * 1024
READ_AHEAD = 3
READ_FETCHERS = 3


@dataclass(frozen=True)
class DraftStat:
    size: int
    crc32c: Optional[str] = None
    generation: Optional[int] = None      # GCS: which object this is; a replaced draft has another (a scan
                                          # names it, and the seal must match it)


class DraftStore(Protocol):
    def start(self, name: str, *, size: int, mime: str, origin: Optional[str]) -> str: ...
    def stat(self, name: str) -> Optional[DraftStat]: ...
    def open(self, name: str, generation: Optional[int] = None): ...
    def head(self, name: str, limit: int, generation: Optional[int] = None) -> bytes: ...
    def read_range(self, name: str, start: int, end: int) -> bytes: ...
    def delete(self, name: str) -> None: ...
    def cancel(self, name: str, session: str) -> None: ...
    def compose(self, name: str, pieces: list, *, mime: str) -> None: ...
    def write(self, name: str, chunks, *, size: int) -> None: ...
    def put_note(self, name: str, data: bytes) -> None: ...
    def get_note(self, name: str) -> Optional[bytes]: ...


class ReadAhead(io.RawIOBase):
    """A forward-only reader over `size` bytes that `fetch(start, end)` returns in ranges: blocks of `block`
    bytes, up to `ahead` of them requested before they are needed, on `fetchers` connections, handed out in
    order. Memory holds at most `ahead` blocks. A fetch that fails raises from `read`; a short or long block
    is an error rather than a silently wrong file. `close` stops asking for more."""

    def __init__(self, fetch: Callable[[int, int], bytes], size: int, *, block: int = READ_BLOCK,
                 ahead: int = READ_AHEAD, fetchers: int = READ_FETCHERS):
        super().__init__()
        if block <= 0 or ahead <= 0 or fetchers <= 0:
            raise ValueError("block, ahead and fetchers are positive")
        self._fetch, self._size, self._block, self._ahead = fetch, int(size), int(block), int(ahead)
        self._pool = ThreadPoolExecutor(max_workers=int(fetchers), thread_name_prefix="draft-read")
        self._next = 0                      # the offset of the next block to ask for
        self._waiting: deque = deque()      # (start, end, future), in order
        self._buf = memoryview(b"")
        self._lock = threading.Lock()

    def readable(self) -> bool:
        return True

    def _get(self, start: int, end: int) -> bytes:
        data = self._fetch(start, end)
        if len(data) != end - start:
            raise IOError(f"the draft gave {len(data)} bytes for {start}-{end - 1}, not {end - start}")
        return bytes(data)

    def _fill(self) -> None:
        while len(self._waiting) < self._ahead and self._next < self._size:
            start, end = self._next, min(self._next + self._block, self._size)
            self._waiting.append(self._pool.submit(self._get, start, end))
            self._next = end

    def read(self, n: int = -1) -> bytes:
        with self._lock:
            if self.closed:
                raise ValueError("read of a closed draft")
            if not len(self._buf):
                self._fill()
                if not self._waiting:
                    return b""
                self._buf = memoryview(self._waiting.popleft().result())
                self._fill()                # keep `ahead` in flight while this block is read
            take = len(self._buf) if n is None or n < 0 else min(n, len(self._buf))
            out, self._buf = bytes(self._buf[:take]), self._buf[take:]
            return out

    def readinto(self, b) -> int:
        got = self.read(len(b))
        b[:len(got)] = got
        return len(got)

    def close(self) -> None:
        if not self.closed:
            for f in self._waiting:
                f.cancel()
            self._waiting.clear()
            self._buf = memoryview(b"")
            self._pool.shutdown(wait=False, cancel_futures=True)
        super().close()


class MemoryDrafts:
    """In-memory drafts. `put` is what the browser's PUT to the session URI does."""

    def __init__(self):
        self.objects: dict = {}
        self.sessions: dict = {}
        self.notes: dict = {}
        self.generations: dict = {}
        self._gen = 1_700_000_000_000_000

    def start(self, name: str, *, size: int, mime: str, origin: Optional[str]) -> str:
        self.sessions[name] = {"size": size, "mime": mime, "origin": origin}
        return f"memory://drafts/{name}"

    def put(self, name: str, data: bytes) -> None:
        if name not in self.sessions:
            raise KeyError(f"no upload session for {name}")
        self.objects[name] = bytes(data)
        self._bump(name)

    def _bump(self, name: str) -> None:
        self._gen += 1
        self.generations[name] = self._gen

    def stat(self, name: str) -> Optional[DraftStat]:
        data = self.objects.get(name)
        return None if data is None else DraftStat(size=len(data), generation=self.generations.get(name))

    def open(self, name: str, generation: Optional[int] = None):
        if generation is not None and self.generations.get(name) != generation:
            raise FileNotFoundError(f"{name} is not at generation {generation}")
        return io.BytesIO(self.objects[name])

    def head(self, name: str, limit: int, generation: Optional[int] = None) -> bytes:
        if generation is not None and self.generations.get(name) != generation:
            raise FileNotFoundError(f"{name} is not at generation {generation}")
        return self.objects[name][:limit]

    def read_range(self, name: str, start: int, end: int) -> bytes:
        """`[start, end)` — how the type check reads a zip's table of contents from the end of the file."""
        return self.objects[name][start:end]

    def delete(self, name: str) -> None:
        # as GCS: deleting the OBJECT leaves an unfinished resumable session open — it still takes PUTs
        self.objects.pop(name, None)
        self.notes.pop(name, None)

    def put_note(self, name: str, data: bytes) -> None:
        self.notes[name] = bytes(data)

    def get_note(self, name: str) -> Optional[bytes]:
        return self.notes.get(name)

    def cancel(self, name: str, session: str) -> None:
        """End the session (later PUTs are refused), then drop anything it already finished."""
        self.sessions.pop(name, None)
        self.objects.pop(name, None)

    def compose(self, name: str, pieces: list, *, mime: str) -> None:
        """The pieces, in order, become `name`. A piece that has not arrived is a KeyError (GCS: NotFound); a
        `name` that already exists is refused, as GCS's `if_generation_match=0` refuses it (412)."""
        if name in self.objects:
            raise FileExistsError(name)
        self.objects[name] = b"".join(self.objects[p] for p in pieces)
        self._bump(name)

    def write(self, name: str, chunks, *, size: int) -> None:
        """The drive's own object (a re-scan's plaintext), written whole from `chunks`; exactly `size` bytes."""
        data = b"".join(bytes(c) for c in chunks)
        if len(data) != size:
            raise IOError(f"{name}: wrote {len(data)} bytes, not {size}")
        self.objects[name] = data
        self._bump(name)


class GcsDrafts:  # pragma: no cover — live wiring; the seam is exercised through MemoryDrafts
    def __init__(self, bucket_name: str, *, client=None):
        from google.cloud import storage
        self.client = client or storage.Client()
        self.bucket = self.client.bucket(bucket_name)

    def start(self, name: str, *, size: int, mime: str, origin: Optional[str]) -> str:
        blob = self.bucket.blob(name)
        return blob.create_resumable_upload_session(content_type=mime, size=int(size), origin=origin)

    def stat(self, name: str) -> Optional[DraftStat]:
        blob = self.bucket.get_blob(name)
        if blob is None:
            return None
        return DraftStat(size=int(blob.size or 0), crc32c=blob.crc32c,
                         generation=None if blob.generation is None else int(blob.generation))

    def open(self, name: str, generation: Optional[int] = None):
        """The draft as a read-ahead stream, pinned to `generation` (the one that was scanned) or else to the
        generation it is now: a draft replaced while the seal reads it fails the read (412) instead of mixing
        two files."""
        blob = self.bucket.get_blob(name, generation=generation) if generation is not None else \
            self.bucket.get_blob(name)
        if blob is None:
            raise FileNotFoundError(name)
        generation, size = blob.generation, int(blob.size or 0)

        def fetch(start: int, end: int) -> bytes:
            return self.bucket.blob(name).download_as_bytes(start=start, end=end - 1, checksum=None,
                                                            if_generation_match=generation)
        return ReadAhead(fetch, size)

    def head(self, name: str, limit: int, generation: Optional[int] = None) -> bytes:
        return self.bucket.blob(name, generation=generation).download_as_bytes(start=0, end=max(0, int(limit) - 1))

    def read_range(self, name: str, start: int, end: int) -> bytes:
        if end <= start:
            return b""
        return self.bucket.blob(name).download_as_bytes(start=int(start), end=int(end) - 1, checksum=None)

    def delete(self, name: str) -> None:
        from google.api_core.exceptions import NotFound
        try:
            self.bucket.blob(name).delete()
        except NotFound:
            pass

    def write(self, name: str, chunks, *, size: int) -> None:
        """Stream `chunks` into a new object (a re-scan's plaintext, in the tenant's own bucket, deleted after the
        scan; the bucket's lifecycle removes one a crash left behind). Only if nothing is there yet."""
        blob = self.bucket.blob(name)
        n = 0
        with blob.open("wb", if_generation_match=0, chunk_size=16 * 1024 * 1024) as f:
            for c in chunks:
                f.write(c)
                n += len(c)
        if n != size:
            raise IOError(f"{name}: wrote {n} bytes, not {size}")

    def compose(self, name: str, pieces: list, *, mime: str) -> None:
        """One compose call takes at most 32 sources; the drive never opens more pieces than that."""
        blob = self.bucket.blob(name)
        blob.content_type = mime
        # `if_generation_match=0`: only if nothing is there yet. The caller has just seen it absent, so this
        # costs nothing — and it makes the call retryable (the library retries compose only with a
        # precondition) and refuses a second instance joining over the same draft during a rollout.
        blob.compose([self.bucket.blob(p) for p in pieces], if_generation_match=0)

    def put_note(self, name: str, data: bytes) -> None:
        self.bucket.blob(name).upload_from_string(bytes(data), content_type="application/json")

    def get_note(self, name: str) -> Optional[bytes]:
        from google.api_core.exceptions import NotFound
        try:
            return self.bucket.blob(name).download_as_bytes()
        except NotFound:
            return None

    def cancel(self, name: str, session: str) -> None:
        """DELETE on a resumable session URI ends it: GCS answers 499 and refuses every later PUT. A session
        that already finished or expired (404/410) is ended too. Then the object, if it finished, goes."""
        import urllib.error
        import urllib.request
        req = urllib.request.Request(session, method="DELETE", headers={"Content-Length": "0"})
        try:
            urllib.request.urlopen(req, timeout=30).close()
        except urllib.error.HTTPError as e:
            if e.code not in (499, 404, 410):
                raise
        self.delete(name)
