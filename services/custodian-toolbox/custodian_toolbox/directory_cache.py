"""Book snapshots for the console's READ tools, reused while the book's anchored root has not moved.

WHY. Every directory read used to open the book from nothing: load the tree (one store read per folder node),
then walk it again for each `list_records` and resolve each record's path through the store once more. On a live
tenant that is thousands of object-store reads per call, and `list_actant_machines` opened the whole book again
for every person. This module keeps the part that costs, the loaded book, for as long as the chain says the book
is the same book.

WHAT IS CACHED, per (stack, book uuid, channel, anchored root):

* the book's leaf map at that root (path -> leaf kuri): paths and content addresses only;
* the plaintext of each leaf and identity blob READ through the snapshot, memoised by its kuri. A kuri is a
  content address, so the bytes it names never change; the memo only saves the fetch and the unseal;
* (`memo_by_root`) a small value a tool derived from one book at one root, such as the ledger's namespace
  registrations, deep-copied in and out.

WHAT IS NOT CACHED. Key material: an entry holds no Databook and no key. A hit opens a fresh, UNLOADED book
through the stack (no I/O) to fetch whatever the memo does not hold yet, with the key the stack's own keyring
gives it, exactly as an uncached read does. Chain state: the seats on channels (`channel_actants`,
`channel_listeners`), the genesis, and the anchored root itself are read live on every call. Nothing any WRITE
tool uses: the write tools (`backfill_directory`, `rename_directory_people`, `migrate_directory`, the seat,
machine, file and identity tools, every apply) open their books through `onboarding._open_loaded`,
`machines.directory_book` or `identity_admin._people`, none of which goes through here, so a write is planned
and pinned on a fresh load every time.

WHAT INVALIDATES IT. Each call first reads the book's CURRENT anchored root from the chain
(`channel_custodian_metadata`, one read) and is served from cache only on an exact match. A write that anchors
moves the root, so the next read misses and loads the new root; the old entry is never served again and ages
out of the LRU. A book whose root cannot be read, or that has none, is never cached: it is opened fresh, as
before. A load whose tree does not sit at the root read just before it (a writer landed in between) is used
for that call only and never stored.

THE ROOT IS THE CHAIN'S, AND SO IS WHAT IS SERVED. A fresh `_open_loaded` resumes the local projection and then
refreshes to the anchored root, so a fresh read and a snapshot read see the same tree. A local tail the chain
never anchored is not shown by either.

BOUNDS AND THREADS. At most `MAX_ENTRIES` entries, and at most `MAX_TOTAL_BYTES` across all of them: least recently
used evicted first until both hold, on every put and whenever a snapshot's memo grows. Each snapshot holds at most
`MAX_ENTRY_BYTES` (past it a leaf is still served, just not kept). Sizes are MEASURED as the Python objects cost
(`sys.getsizeof` of the containers, each pair, each string and each bytes value, plus a dict slot per memo entry), not
as string lengths; a test holds the count to what `tracemalloc` sees. The leaf map is kept ONCE, as a path-sorted
tuple of pairs looked up by bisection (no second dict). An entry's leaf map is immutable once built; the memo is a
dict guarded by the entry's lock, keyed by kind and kuri (`("leaf", kuri)`, `("blob", kuri)`), and its values are
`bytes`. The LRU has its own lock, and no code holds both locks at once. So a second worker thread (should `--concurrency` ever rise) reads either a
whole entry or none, never half of one; two threads that miss on the same leaf both fetch it, and both get the
same bytes.

ONE ROOT PER CALL. Inside `pinned()`, the first open of a book reads its root and every later open of the same
book in that call reuses the same snapshot without reading the chain again, so a tool that opens the directory
once per person (`list_actant_machines`) reads one root, not one per person, and sees one book throughout.

Personal data (names, emails) sits in the memo, in this process's memory only, as it does in every read's own
book for the length of the call. Nothing here logs or returns a value."""
from __future__ import annotations

import bisect
import contextlib
import contextvars
import copy
import hmac
import json
import sys
import threading
import weakref
from collections import OrderedDict
from typing import Any, Callable, Iterator, Optional

MAX_ENTRIES = 6
MAX_ENTRY_BYTES = 16 * 1024 * 1024
MAX_TOTAL_BYTES = 128 * 1024 * 1024

#: what one more key costs a dict beyond its key and value objects (a hash-table slot plus index, with the table's
#: growth headroom): measured on CPython 3.11-3.14 at about 50-100 bytes; counted high
_DICT_SLOT = 112

#: per-call pin: {(id(stack), book, channel): BookSnapshot} while `pinned()` is open in this context
_PINNED: contextvars.ContextVar[Optional[dict]] = contextvars.ContextVar("directory_cache_pinned", default=None)

#: counters for tests and the bench (approximate under threads: plain int increments)
STATS = {"hits": 0, "misses": 0, "uncached": 0, "loads": 0}


class BookSnapshot:
    """One book at one anchored root: its leaf map, and the plaintext of what has been read, by kuri. Holds no
    key and no book object."""

    def __init__(self, book_uuid: str, channel: int, root: Optional[str], leaves: dict):
        self.book_uuid, self.channel, self.root = book_uuid, channel, root
        # the leaf map, ONCE: path-sorted pairs, looked up by bisection; never mutated after this
        self._items = tuple(sorted(leaves.items()))
        self._bytes: dict = {}                                 # (kind, kuri) -> bytes, under _lock
        self._lock = threading.Lock()
        self._size = (sys.getsizeof(self) + sys.getsizeof(self._bytes) + sys.getsizeof(self._items)
                      + sum(sys.getsizeof(pair) + sys.getsizeof(p) + sys.getsizeof(k) for pair in self._items
                            for p, k in (pair,)))

    @property
    def size(self) -> int:
        return self._size

    def leaves(self) -> dict:
        return dict(self._items)

    def items(self) -> tuple:
        return self._items

    def kuri_of(self, path: str) -> Optional[str]:
        i = bisect.bisect_left(self._items, (path,))
        if i < len(self._items) and self._items[i][0] == path:
            return self._items[i][1]
        return None

    def has(self, path: str) -> bool:
        return self.kuri_of(path) is not None

    def bytes_of(self, kind: str, kuri: str, fetch: Callable[[str], bytes]) -> bytes:
        """The bytes of `kuri` read as `kind` ("leaf" or "blob"), from the memo or `fetch`. Kept while the entry is
        under `MAX_ENTRY_BYTES`; the total budget is enforced right after a keep."""
        key = (kind, kuri)
        with self._lock:
            got = self._bytes.get(key)
        if got is not None:
            return got
        data = bytes(fetch(kuri))
        # a leaf's kuri string is the leaf map's own (counted there); a blob's is new
        cost = sys.getsizeof(key) + (0 if kind == "leaf" else sys.getsizeof(kuri)) + sys.getsizeof(data) + _DICT_SLOT
        kept = False
        with self._lock:
            if key not in self._bytes and self._size + cost <= MAX_ENTRY_BYTES:
                self._bytes[key] = data
                self._size += cost
                kept = True
        if kept:
            _enforce_budget()
        return data


class _ReadArchiver:
    """The one archiver call a reader makes (`retrieve` of a blob by kuri), memoised in the snapshot. No upload."""

    def __init__(self, view: "SnapshotBook"):
        self._view = view

    def retrieve(self, kuri: str, channel: Any = None, *, key: Any = None) -> bytes:
        """The blob `kuri`, unsealed with THIS book's key on THIS book's channel. A `channel` or `key` given that is not
        the book's is REFUSED (ValueError): the memo holds this book's plaintext only, so serving another key's request
        from it would hand back the wrong plaintext. None means the book's own."""
        v = self._view
        if channel is not None and int(channel) != int(v.channel_id):
            raise ValueError("this snapshot reads its own book's channel only")
        own = v._db.key
        if key is not None and not (key is own or (isinstance(key, (bytes, bytearray)) and isinstance(own, (bytes, bytearray))
                                                   and hmac.compare_digest(bytes(key), bytes(own)))):
            raise ValueError("this snapshot unseals with its own book's key only")
        return v.snapshot.bytes_of("blob", kuri, lambda k: v._db.archiver.retrieve(k, v.channel_id, key=own))


class SnapshotBook:
    """The READ surface of a Databook over a `BookSnapshot`: `leaf_map`, `has_path`, `retrieve`, `read_record`,
    `list_records`, `walk`, `key`, `archiver.retrieve`. It has no write verb: `file_leaf`, `file_record`,
    `define_type`, `anchor` and `archiver.upload` do not exist on it. Built per call over a fresh, unloaded book
    (`db`) that fetches only what the snapshot has not memoised."""

    def __init__(self, snapshot: BookSnapshot, db: Any):
        self.snapshot, self._db = snapshot, db
        self.book_uuid, self.channel_id = snapshot.book_uuid, snapshot.channel
        self.anchored_root = snapshot.root
        self.archiver = _ReadArchiver(self)

    @property
    def key(self) -> Any:
        return self._db.key

    @property
    def root_kuri(self) -> Optional[str]:
        return self.snapshot.root

    def leaf_map(self) -> dict:
        return self.snapshot.leaves()

    def walk(self) -> Iterator:
        return iter(self.snapshot.items())

    def has_path(self, path: str) -> bool:
        return self.snapshot.has(path)

    def retrieve(self, path: str) -> bytes:
        kuri = self.snapshot.kuri_of(path)
        if kuri is None:
            from content.navigate import NotInTree  # noqa: PLC0415
            raise NotInTree(path)
        return self.snapshot.bytes_of("leaf", kuri, lambda k: self._db.retrieve_leaf(k))

    def read_record(self, path: str) -> dict:
        return json.loads(self.retrieve(path))

    def list_records(self, folder: str, *, where: Optional[Callable[[dict], bool]] = None) -> list:
        """`Databook.list_records` over the snapshot: every `.yobj` under `/<folder>/`, path-sorted."""
        prefix = f"/{folder}/"
        out = []
        for path, _kuri in self.snapshot.items():
            if path.startswith(prefix) and path.endswith(".yobj"):
                rec = json.loads(self.retrieve(path))
                if where is None or where(rec):
                    out.append(rec)
        return out


class _Entry:
    __slots__ = ("stack_ref", "value", "_size")

    def __init__(self, stack: Any, value: Any, size: int):
        self.stack_ref = weakref.ref(stack)
        self.value, self._size = value, size

    @property
    def size(self) -> int:
        """A snapshot's size as it is NOW (its memo grows); a memo value's as measured when stored."""
        return self.value.size if isinstance(self.value, BookSnapshot) else self._size


_LOCK = threading.Lock()
_ENTRIES: "OrderedDict[tuple, _Entry]" = OrderedDict()


def clear() -> None:
    """Drop every entry (tests; an operator who wants a cold read)."""
    with _LOCK:
        _ENTRIES.clear()
    for k in STATS:
        STATS[k] = 0


def _get(stack: Any, key: tuple) -> Any:
    with _LOCK:
        e = _ENTRIES.get(key)
        if e is None:
            return None
        if e.stack_ref() is not stack:            # an id reused by another stack: never someone else's entry
            del _ENTRIES[key]
            return None
        _ENTRIES.move_to_end(key)
        return e.value


def _put(stack: Any, key: tuple, value: Any, size: int) -> None:
    try:
        entry = _Entry(stack, value, size)
    except TypeError:                              # a stack that cannot be weakly referenced is not cached
        return
    with _LOCK:
        _ENTRIES[key] = entry
        _ENTRIES.move_to_end(key)
        _evict_locked()


def _evict_locked() -> None:
    """Under `_LOCK`: drop least-recently-used entries until both the entry count and the byte budget hold. The
    most recent entry is never dropped for the budget (each is under `MAX_ENTRY_BYTES`, far below the total)."""
    while len(_ENTRIES) > MAX_ENTRIES:
        _ENTRIES.popitem(last=False)
    total = sum(e.size for e in _ENTRIES.values())
    while total > MAX_TOTAL_BYTES and len(_ENTRIES) > 1:
        _k, e = _ENTRIES.popitem(last=False)
        total -= e.size


def _enforce_budget() -> None:
    with _LOCK:
        _evict_locked()


def total_bytes() -> int:
    """The measured bytes every entry holds now."""
    with _LOCK:
        return sum(e.size for e in _ENTRIES.values())


def deep_size(obj: Any, _seen: Optional[set] = None) -> int:
    """`sys.getsizeof` of `obj` and everything it holds (dicts, lists, tuples, sets, strings, numbers), each object
    once: what a memoised value costs."""
    seen = set() if _seen is None else _seen
    if id(obj) in seen:
        return 0
    seen.add(id(obj))
    n = sys.getsizeof(obj)
    if isinstance(obj, dict):
        n += sum(deep_size(k, seen) + deep_size(v, seen) for k, v in obj.items())
    elif isinstance(obj, (list, tuple, set, frozenset)):
        n += sum(deep_size(x, seen) for x in obj)
    return n


def _raw(stack: Any) -> Any:
    raw = getattr(stack, "raw", None)
    return raw() if callable(raw) else (raw or stack)


def anchored_root(stack: Any, channel: int) -> Optional[str]:
    """The channel's anchored root, read from the chain now; None when there is none or it cannot be read."""
    read = getattr(getattr(_raw(stack), "mnembook", None), "channel_custodian_metadata", None)
    if read is None:
        return None
    try:
        return read(int(channel)) or None
    except Exception:  # noqa: BLE001 — an unreadable root is simply not cacheable
        return None


def _open_unloaded(raw: Any, book: str, channel: int) -> Any:
    open_book = getattr(raw, "open_book", None)
    if open_book is None:
        raise RuntimeError("this needs a stack that can open books (Stack.open_book)")
    return open_book(book, channel)


def _load(raw: Any, book: str, channel: int, root: Optional[str]) -> tuple:
    """`(snapshot, db, cacheable)`: a fresh load, and whether its tree sits exactly at `root`."""
    from .tools.onboarding import _open_loaded  # noqa: PLC0415 — call-time (cycle)
    db = _open_loaded(raw, book, channel)
    STATS["loads"] += 1
    at = getattr(db, "root_kuri", None)
    # a tree that is not at the root read before the load (a writer landed in between) is labelled with the root
    # it IS at, when there was a chain root at all, and is used for this call only
    snap = BookSnapshot(book, channel, root if at == root else (at if root else None), db.leaf_map())
    cacheable = bool(root) and at == root and snap.size <= MAX_ENTRY_BYTES
    return snap, db, cacheable


def snapshot_book(stack: Any, book: str, channel: int) -> SnapshotBook:
    """The book (`book`, `channel`) as a READ-ONLY `SnapshotBook` at its current anchored root, from cache when
    that root is the one cached. Raises what `_open_loaded` raises when the book cannot be opened."""
    raw = _raw(stack)
    book, channel = str(book), int(channel)
    pin_key = (id(raw), book, channel)
    pins = _PINNED.get()
    if pins is not None and pin_key in pins:
        snap = pins[pin_key]
        return SnapshotBook(snap, _open_unloaded(raw, book, channel))
    root = anchored_root(raw, channel)
    key = ("book", id(raw), book, channel, root)
    snap = _get(raw, key) if root else None
    if snap is not None:
        STATS["hits"] += 1
        view = SnapshotBook(snap, _open_unloaded(raw, book, channel))
    else:
        snap, db, cacheable = _load(raw, book, channel, root)
        if cacheable:
            STATS["misses"] += 1
            _put(raw, key, snap, snap.size)
        else:
            STATS["uncached"] += 1
        view = SnapshotBook(snap, db)
    if pins is not None:
        pins[pin_key] = snap
    return view


@contextlib.contextmanager
def pinned() -> Iterator[None]:
    """Within this block every `snapshot_book` of one book is the same snapshot, its root read once."""
    token = _PINNED.set({} if _PINNED.get() is None else _PINNED.get())
    try:
        yield
    finally:
        _PINNED.reset(token)


def memo_by_root(stack: Any, book: str, channel: int, name: str, compute: Callable[[], Any],
                 *, root_after: Callable[[], Optional[str]]) -> Any:
    """`compute()` (a value derived from ONE book), reused while that book's anchored root is unchanged. Kept only
    when `root_after()` (the root of the tree `compute` read) equals the anchored root read before it. Values are
    deep-copied in and out, so a caller can never change what a later call gets."""
    raw = _raw(stack)
    root = anchored_root(raw, channel)
    key = ("memo", name, id(raw), str(book), int(channel), root)
    if root:
        got = _get(raw, key)
        if got is not None:
            STATS["hits"] += 1
            return copy.deepcopy(got)
    value = compute()
    try:
        same = bool(root) and root_after() == root
    except Exception:  # noqa: BLE001
        same = False
    if same:
        STATS["misses"] += 1
        stored = copy.deepcopy(value)
        size = deep_size(stored)
        if size <= MAX_ENTRY_BYTES:
            _put(raw, key, stored, size)
    else:
        STATS["uncached"] += 1
    return value


def directory_snapshot(stack: Any, deployment: Any) -> SnapshotBook:
    """`machines.directory_book` for a READ tool: the deployment's directory book as a `SnapshotBook`. Raises
    `machines.DirectoryUnavailable` as that one does. Never hand its result to a write."""
    from .tools.machines import DirectoryUnavailable  # noqa: PLC0415 — call-time (cycle)
    d = deployment.get("directory_databook") if isinstance(deployment, dict) else None
    if not isinstance(d, dict) or not d.get("uuid"):
        raise DirectoryUnavailable("the deployment names no directory book (deployment.directory_databook)")
    try:
        return snapshot_book(stack, str(d["uuid"]), int(d["channel"]))
    except Exception as exc:  # noqa: BLE001
        raise DirectoryUnavailable(f"the directory book could not be opened ({type(exc).__name__})") from None
