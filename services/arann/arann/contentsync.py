"""The content of a move: copy the old side's bucket to the new side's, live, and check every book
(A8.4, docs/arann-move-build-plan.md §3.4, §3.5).

THE COPY. The whole bucket, object by object — content-addressed, so it carries what no single tree walk
reaches (the public namespace, channel configs, chunked media), and needs no book key and no commit lock.
  - create-only on the new side (`put_object` is `ifGenerationMatch=0`), skipping what is already there;
  - every object is CHECKED as it is copied: one stored under a kuri (`<ns>/<schema>/<ab>/<cd>/<hash>`)
    must hash to its name (blake3); any other object must match the old side's size and crc32c; and the
    copy on the new side must then show the size and crc32c of the bytes sent. An object the new side
    already held is accepted only after the same check of ITS bytes. A failure stops the pass at once,
    naming the object (never its bytes);
  - an object under a kuri that the NEW side holds with different bytes is the pre-occupied-name alarm
    (`PreoccupiedName`): it stops the pass, nothing is overwritten;
  - an object NOT under a kuri may change on the old side while the archive keeps working: each pass
    compares it again and replaces the new side's copy when it differs; one that changes while it is being
    read is deferred to the next pass rather than called corrupt;
  - an object counts as gone from the old side only when the old side SAYS it is gone; a read that fails
    for any other reason stops the pass (a move never settles past objects it could not read);
  - a log of copied names (`copied.log`, beside the move's journal) makes a killed pass resume without
    sending anything twice. Its first line names the new side's endpoint and bucket, and a log written for
    another target is refused; a half-written last line is ignored.
  Deletions on the old side are not carried over (content objects are never deleted; session scratch on
  the new side is cleaned by its bucket's own lifecycle).

DELTA PASSES. `live_sync` repeats passes until one moves no more than `settle` objects and defers none.

THE BOOK CHECK. `check_books` takes each book's `root_kuri` as the chain has it at the recorded head and
the attested kuris the chain lists for its channel, walks the closure ON THE NEW STORE (tree, leaf
records, each leaf's sealed media, the attested kuris) and checks every kuri is present there — in the
book's own namespace or the shared `public/` one. It is a presence check: every object's bytes were
already hashed against its name when it was copied, so the switch-over does not re-read the whole bucket.

REACHING THE STORES. Each side gets its own storage client, chosen by what the side IS, not by its host:
an emulator (this machine, or another machine's through the person's tunnel — always a 127.0.0.1 port)
with anonymous credentials, or real GCS (https on googleapis.com) with the person's own
application-default credentials passed explicitly, so an exported STORAGE_EMULATOR_HOST cannot strip
them. Anything else is refused: a Google token is never sent to another host. Nothing is stored.
"""
from __future__ import annotations

import os
import re
import threading
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Optional
from urllib.parse import urlparse

KURI_KEY = re.compile(r"^(?:.*/)?(?P<schema>[a-z0-9]+)/(?P<ab>[0-9a-f]{2})/(?P<cd>[0-9a-f]{2})/"
                      r"(?P<digest>[0-9a-f]{64})$")
PUBLIC = "public/"
LOG_HEADER = "# arann-copylog/1"
BATCH = 256
Say = Callable[[str], None]


class CopyError(RuntimeError):
    """An object failed its check, or could not be read; the message names it."""


class BookIncomplete(RuntimeError):
    """A book's closure is not all on the new store."""

    def __init__(self, book: str, missing: list[str], total: int):
        self.book, self.missing, self.total = book, missing, total
        of = f" of {total}" if total else ""
        super().__init__(f"book {book} is missing {len(missing)}{of} kuris on the new store, e.g. "
                         f"{', '.join(missing[:5])}")


def kuri_name(key: str) -> Optional[tuple[str, str]]:
    """(schema, digest) when `key` is stored under a kuri, else None."""
    m = KURI_KEY.match(key)
    if not m or m.group("ab") != m.group("digest")[:2] or m.group("cd") != m.group("digest")[2:4]:
        return None
    return m.group("schema"), m.group("digest")


def _hash_ok(key: str, data: bytes) -> Optional[bool]:
    """True/False for a blake3-named object's bytes; None when the name is not a blake3 kuri."""
    named = kuri_name(key)
    if not named or named[0] != "blake3":
        return None
    import blake3
    return blake3.blake3(data).hexdigest() == named[1]


def check_bytes(key: str, data: bytes, stat: Optional[dict]) -> Optional[str]:
    """What is wrong with `data` as the object `key`, or None. Never says what the bytes are."""
    from content.cloud_store import crc32c_b64
    ok = _hash_ok(key, data)
    if ok is not None:
        return None if ok else "its bytes do not hash to its name"
    if stat:
        if stat.get("size") is not None and int(stat["size"]) != len(data):
            return "its bytes are not the size the store reports"
        local = crc32c_b64(data)
        if local and stat.get("crc32c") and stat["crc32c"] != local:
            return "its bytes do not match the store's crc32c"
    return None


def same(a: Optional[dict], b: Optional[dict]) -> bool:
    """Two stats describe the same bytes (size, and crc32c where both have one)."""
    if not a or not b or a.get("size") is None or b.get("size") is None:
        return False
    if int(a["size"]) != int(b["size"]):
        return False
    if a.get("crc32c") and b.get("crc32c"):
        return a["crc32c"] == b["crc32c"]
    return True


class CopyLog:
    """Names already copied (and checked), one per line, appended and flushed as each lands. The first line
    names the target (`<header> <endpoint> <bucket>`); a log for another target is refused."""

    def __init__(self, path: Path, *, target: str = "-"):
        if any(c.isspace() for c in target):
            raise CopyError("a copy log's target cannot contain spaces")
        self.path = Path(path)
        self.target = target
        self._lock = threading.Lock()
        self._repaired = False

    def _header(self) -> str:
        return f"{LOG_HEADER} {self.target}"

    def load(self) -> set[str]:
        try:
            text = self.path.read_text(encoding="utf-8")
        except OSError:
            return set()
        lines = text.split("\n")
        if not text.endswith("\n"):
            lines = lines[:-1]                     # a half-written last line: not a copied name
        if lines and lines[0].startswith(LOG_HEADER):
            if lines[0] != self._header():
                raise CopyError(f"{self.path} was written for another target ({lines[0][len(LOG_HEADER):].strip()}"
                                f"), not {self.target}; start the content step again with a fresh log")
            lines = lines[1:]
        return {ln for ln in lines if ln and not ln.startswith("#")}

    def _repair(self) -> None:
        """Once per log, before the first append: a log cut short by a crash is made whole again. With no
        complete line at all (the header itself was torn) it starts over with the header; with a torn last
        line, that line is ended so the next name does not run into it (it was never a copied name)."""
        if self._repaired:
            return
        self._repaired = True
        try:
            raw = self.path.read_bytes()
        except OSError:
            raw = b""
        if b"\n" not in raw:
            with open(self.path, "w", encoding="utf-8", newline="\n") as f:
                f.write(self._header() + "\n")
                f.flush()
                os.fsync(f.fileno())
        elif not raw.endswith(b"\n"):
            with open(self.path, "a", encoding="utf-8", newline="\n") as f:
                f.write("\n")
                f.flush()
                os.fsync(f.fileno())

    def add(self, name: str) -> None:
        if "\n" in name or "\r" in name:
            raise CopyError("an object name with a line break cannot be logged")
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._repair()
            with open(self.path, "a", encoding="utf-8", newline="\n") as f:
                f.write(name + "\n")
                f.flush()
                os.fsync(f.fileno())


@dataclass
class PassReport:
    listed: int = 0
    copied: int = 0
    replaced: int = 0
    already: int = 0
    vanished: int = 0        # gone from the old side since the listing (the old side said so)
    deferred: int = 0        # a mutable object that changed while it was read: next pass
    bytes: int = 0

    @property
    def moved(self) -> int:
        return self.copied + self.replaced + self.deferred

    def as_dict(self) -> dict:
        return {"listed": self.listed, "copied": self.copied, "replaced": self.replaced, "already": self.already,
                "vanished": self.vanished, "deferred": self.deferred, "bytes": self.bytes}


def _listing(client) -> list[str]:
    if hasattr(client, "list_object_sizes"):
        return [k for k, _size in client.list_object_sizes("")]
    return list(client.list_objects(""))


def _absent(client, name: str) -> bool:
    """True only when the store says the object is not there (errors propagate)."""
    return not client.object_exists(name)


def sync_pass(old, new, log: CopyLog, *, workers: int = 8, say: Say = print) -> PassReport:
    """One pass over the old bucket. Immutable (kuri-named) objects already logged are skipped without a
    request; every other object is compared and copied or replaced as needed. The first failure, or a
    Ctrl-C, stops the pass: nothing queued after it is started."""
    from content.cloud_store import PreoccupiedName, crc32c_b64
    names = _listing(old)
    done = log.load()
    rep = PassReport(listed=len(names))
    lock = threading.Lock()
    stop = threading.Event()

    def count(field_: str, n: int = 1) -> None:
        with lock:
            setattr(rep, field_, getattr(rep, field_) + n)

    def one(name: str) -> None:
        if stop.is_set():
            return
        if name in done and kuri_name(name):
            count("already")
            return
        ost = old.stat_object(name)
        if ost is None:
            if _absent(old, name):
                count("vanished")
                return
            raise CopyError(f"{name}: the old side lists it but its details could not be read")
        nst = new.stat_object(name)
        if same(ost, nst) and name not in done:
            # it is there already (an earlier, unlogged copy): accept it only after checking ITS bytes
            problem = check_bytes(name, new.get_object(name), nst)
            if problem:
                raise PreoccupiedName(f"{name}: the new side already holds it but {problem}; nothing was "
                                      f"overwritten")
            log.add(name)
            count("already")
            return
        if same(ost, nst):
            count("already")
            return
        try:
            data = old.get_object(name)
        except (FileNotFoundError, KeyError):
            count("vanished")
            return
        problem = check_bytes(name, data, ost)
        if problem and not kuri_name(name):
            now = old.stat_object(name)
            if not same(now, ost):              # it changed while we read it: copy it next pass
                count("deferred")
                return
        if problem:
            raise CopyError(f"{name} on the old side: {problem}")
        replaced = False
        if nst is not None:
            if kuri_name(name):
                raise PreoccupiedName(f"{name}: the new side already holds DIFFERENT bytes under this "
                                      f"content name (the pre-occupied-name alarm); nothing was overwritten")
            new.delete_object(name)             # a mutable (not content-addressed) object changed
            replaced = True
        new.put_object(name, data)
        if not same(new.stat_object(name), {"size": len(data), "crc32c": crc32c_b64(data)}):
            raise CopyError(f"{name}: the new side's copy is not the bytes that were sent")
        log.add(name)
        count("replaced" if replaced else "copied")
        count("bytes", len(data))

    if workers <= 1:
        for n in names:
            one(n)
    else:
        ex = ThreadPoolExecutor(max_workers=workers)
        try:
            for i in range(0, len(names), BATCH):
                futs = [ex.submit(one, n) for n in names[i:i + BATCH]]
                finished, _ = wait(futs, return_when=FIRST_EXCEPTION)
                for f in finished:
                    if f.exception() is not None:
                        raise f.exception()
                for f in futs:
                    f.result()
        except BaseException:
            stop.set()                          # the running copies finish their object; nothing new starts
            ex.shutdown(wait=True, cancel_futures=True)
            raise
        ex.shutdown(wait=True)
    say(f"  content pass: {rep.listed} objects, {rep.copied} copied, {rep.replaced} replaced, "
        f"{rep.already} already there, {rep.deferred} deferred, {rep.vanished} gone from the old side")
    return rep


def live_sync(old, new, log: CopyLog, *, settle: int = 10, max_passes: int = 20, workers: int = 8,
              between: Callable[[], None] = lambda: None, say: Say = print) -> dict:
    """Bulk pass, then delta passes until one moves no more than `settle` objects and defers none.
    `between()` runs between passes (the archive keeps working meanwhile)."""
    passes = []
    for i in range(max_passes):
        rep = sync_pass(old, new, log, workers=workers, say=say)
        passes.append(rep.as_dict())
        if i > 0 and rep.moved <= settle and rep.deferred == 0:
            return {"passes": passes, "settled": True}
        between()
    return {"passes": passes, "settled": False}


# ---- the per-book check ---------------------------------------------------------------------------

def book_store(client, book_uuid: str):
    from content.cloud_store import CloudObjectStoreBackend
    from content.store import ContentStore
    return ContentStore(CloudObjectStoreBackend(client, prefix=f"{book_uuid}/"),
                        shared=CloudObjectStoreBackend(client, prefix=PUBLIC))


def _missing(store, kuris) -> list[str]:
    """Kuris in neither the book's own namespace nor the shared public one (metadata only)."""
    out = []
    for k in kuris:
        if store.backend.stat(k) is None and (store.shared is None or store.shared.stat(k) is None):
            out.append(k)
    return sorted(out)


def check_books(client, books: Iterable[dict]) -> dict:
    """Each book `{book_uuid, root_kuri, attested?}` is whole on `client`'s bucket. Returns
    {book_uuid: kuris checked}; raises BookIncomplete for the first book with anything missing."""
    from content.replicate import manifest
    from content.store import ContentError
    out = {}
    for b in books:
        book, root = b["book_uuid"], b.get("root_kuri")
        if not root:
            out[book] = 0                           # a book with nothing committed has nothing to hold
            continue
        store = book_store(client, book)
        try:
            kuris = manifest(store, root_kuri=root, arikuris=b.get("attested") or None, home_book_uuid=book)
        except ContentError as e:
            # the walk itself met a kuri the new store cannot give: absent, or bytes that hash elsewhere
            # ("… hash to X, not Y") — the kuri it needed is the LAST one the message names
            named = re.findall(r"[a-z0-9]+://[0-9a-f]{64}", str(e))
            raise BookIncomplete(book, named[-1:] or [str(e)], 0) from None
        missing = _missing(store, kuris)
        if missing:
            raise BookIncomplete(book, missing, len(kuris))
        out[book] = len(kuris)
    return out


# ---- reaching a side's store ----------------------------------------------------------------------

LOOPBACK = ("127.0.0.1", "localhost", "::1")
SCOPES = ["https://www.googleapis.com/auth/devstorage.read_write"]


def store_client(endpoint: str, bucket: str, *, emulator: bool, project: str = "arann-local") -> Any:
    """A `GcsObjectStoreClient` for one side.
      emulator=True   a GCS-API emulator on this machine (another machine's comes through a tunnel to a
                      local port): anonymous credentials; only a 127.0.0.1 / localhost endpoint.
      emulator=False  real GCS: https on googleapis.com, with the person's own application-default
                      credentials, passed explicitly so an exported STORAGE_EMULATOR_HOST cannot replace
                      them with anonymous ones. Any other endpoint is refused."""
    from google.cloud import storage

    from content.cloud_store import GcsObjectStoreClient
    u = urlparse(endpoint)
    if emulator:
        if u.scheme not in ("http", "https") or u.hostname not in LOOPBACK:
            raise CopyError(f"an emulator side must be on this machine (127.0.0.1); got {endpoint!r}")
        from google.auth.credentials import AnonymousCredentials
        client = storage.Client(project=project, credentials=AnonymousCredentials(),
                                client_options={"api_endpoint": endpoint})
    else:
        if u.scheme != "https" or not (u.hostname or "").endswith(".googleapis.com"):
            raise CopyError(f"a GCS side's endpoint must be https on googleapis.com; got {endpoint!r} — your "
                            f"Google credentials are never sent anywhere else")
        import google.auth
        creds, proj = google.auth.default(scopes=SCOPES)
        client = storage.Client(project=proj, credentials=creds, client_options={"api_endpoint": endpoint})
    return GcsObjectStoreClient(bucket, client=client)


def side_store(side) -> Any:
    """The store client for a `side.Side`, by its endpoint's shape: a 127.0.0.1 port (this machine, or any
    side through the person's tunnel) is an emulator-style endpoint with anonymous access; anything else
    must be real GCS (https on googleapis.com) and is refused otherwise by `store_client`."""
    emulator = urlparse(side.store.endpoint).hostname in LOOPBACK
    return store_client(side.store.endpoint, side.store.bucket, emulator=emulator)
