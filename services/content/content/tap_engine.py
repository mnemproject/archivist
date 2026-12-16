"""Chain tapping, T3 — the tap engine (docs/chain-tapping-plan.md §4, §5).

Copies, onto one disk SERIES, every blob reachable from each channel's new root that the series does not
hold yet — **children before parents, the root last**. That ordering is the whole mechanic:

    a COMPLETE node on the series  ⇒  its whole subtree is on the series

so the walk prunes at any complete node (the delta costs O(change)), a re-run after a pulled cable just
walks again (nothing half-done is trusted), and the root's presence is the tap's commit.

THE DISK MIRRORS GCS KEYS. A blob lives at `<mount>/store/<namespace><schema>/ab/cd/<hash>`, where the
namespace is the object-key prefix it has in its bucket: the book's own (`<bucket>/<prefix><book>/`) or the
shared one (`<bucket>/public/`). A channel reads own-then-shared, exactly like `ContentStore.get`, and the
engine LOCATES each node (an `exists` probe) before deciding anything, so every decision is about the copy
this channel would really read.

COMPLETE vs OPEN. A node is indexed COMPLETE when every child is complete and its subtree means the same
thing to every channel that can reach it: it sits in the channel's own namespace, or it sits in the shared
one and all its children (and a leaf's media) were found in the shared one too. Otherwise — a shared
folder whose child this channel found in its OWN namespace, a shared leaf whose media this channel cannot
read — the node is written but indexed OPEN: it is never pruned at, so every channel walks through it to
its own children. (Rare: a public book's folders and media are public together.)

PIECES
- `SeriesIndex` (SQLite, per series): (namespace, hash) → volume, complete. Also the progress of each
  tap in flight (its volumes, sealed volumes, and the blobs it wrote per volume), so an interrupted tap
  RESUMES under the same tap id with its whole history. Derivable from manifests; deletable.
- On the volume: a journal per tap (`taps/<tid>.journal`, appended + flushed at each checkpoint, BEFORE
  the index learns of those blobs), manifests per (tap, volume, namespace) — `<ns>.bin` (all written) and
  `<ns>.open.bin` (the open ones) — the final `tap` record, and a progress note on a volume sealed mid-tap.
- `run_tap` — the session. Checkpoints every `checkpoint_blobs` / `checkpoint_bytes`: flush the volume,
  re-read + re-hash what was written, journal it, then index it.

DURABILITY, honestly. The flush is `sync` plus, on macOS, `F_FULLFSYNC` (which also empties the drive's
own cache). The re-read asks the OS to drop its cached pages first where it can (Linux), so it usually
reads the disk; that is a check of the write path, not of the platter — full volume fixity (T7) is.

BLOCKS (T5). With `blocks=BlocksTap(...)`, the tap also copies the chain's finalized block ranges past the
series' block frontier into `chain/blocks/` — contiguous from the frontier, of this chain's genesis, each
checked by sha256 and size and (with an RPC) by its last block's hash. The record's `blocks` names every
range and the volume it landed on.

LIMITS. The source API reads whole blobs (and whole block ranges), so the largest must fit in memory
once. Filing records into the inventory book (a chain write) and volume fixity (T7) are not here.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import sqlite3
import sys
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Optional, Sequence

from collections import deque
from concurrent.futures import ThreadPoolExecutor
from itertools import islice

import blake3

from . import tapping as t
from .navigate import leaf_source
from .replicate import _as_yobj, _vcs_tree_kuri
from .store import ContentIntegrityError, ContentMissing, blake3_kuri, kuri_parts
from .tree import LIST_YTYPE

#: Free space every volume keeps back (plan §4.2: max(2 %, 20 GB)) — but never more than a tenth of a
#: small volume (a container volume of a few GB would otherwise be "full" before its first blob).
RESERVE_FRACTION = 0.02
RESERVE_MIN_BYTES = 20 * 10**9
RESERVE_SMALL_FRACTION = 0.10


def reserve_for(total_bytes: int) -> int:
    """Bytes a volume of `total_bytes` keeps free: max(2 %, min(20 GB, 10 %))."""
    return max(int(total_bytes * RESERVE_FRACTION), min(RESERVE_MIN_BYTES, int(total_bytes * RESERVE_SMALL_FRACTION)))
CHECKPOINT_BLOBS = 2000
CHECKPOINT_BYTES = 2 * 10**9
MIRROR_WORKERS = 8        # parallel source reads during the mirror pass
#: Bytes the mirror may hold read-but-not-yet-written. With 8 workers and no budget, eight large objects
#: at once could take GBs of RAM on a small machine. Reads in flight count at an estimate (see _prefetch).
MIRROR_BYTES_BUDGET = 256 * 2**20
#: Bytes of cleartext yObjs the mirror keeps for the walk that follows it in the same channel, so the walk
#: reads them JUST IN TIME from memory instead of fetching them from the source a second time. Oldest out
#: first past the cap; nothing is kept while the memory guard says memory is short.
WALK_CACHE_BYTES = 64 * 2**20
LOCK_NAME = ".tap.lock"
TMP_DIR = ".tmp"          # under store/: every write lands here first, then is renamed into place
_CHUNK = 8 * 2**20


class TapError(RuntimeError):
    """The tap cannot go on (a lock is held, a volume is sealed, another tap is unfinished, …)."""


class FixityError(TapError):
    """A blob written to the volume did not read back intact. Never caught as "skip this one": the volume just
    failed fixity, so the tap stops and nothing more is written to it."""


class NeedVolume(TapError):
    """The current volume is full and no next volume is connected. The tap stops cleanly (status
    `partial`); connect the next volume and run the SAME tap again — it resumes."""


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _digest(kuri: str) -> bytes:
    schema, hexd = kuri_parts(kuri)
    if schema != "blake3" or len(hexd) != 64:
        raise TapError(f"only blake3 kuris are tapped, got {kuri!r}")
    return bytes.fromhex(hexd)


def _kuri(digest: bytes) -> str:
    return f"blake3://{digest.hex()}"


def _check_ns(ns: str) -> str:
    if not isinstance(ns, str) or not ns or not ns.endswith("/") or ns.startswith("/") \
            or ".." in ns.split("/") or "\\" in ns:
        raise TapError(f"namespace must be a relative object-key prefix ending in '/', got {ns!r}")
    return ns


def ns_file(ns: str) -> str:
    """A namespace as one reversible filename (manifests are stored per namespace)."""
    return urllib.parse.quote(_check_ns(ns), safe="")


def ns_from_file(name: str) -> str:
    return _check_ns(urllib.parse.unquote(name))


def hash_file(path: str, *, cold: bool = False) -> str:
    """blake3 kuri of a file, streamed (a media blob can be bigger than memory). `cold` asks the OS to
    drop its cached pages first, so the bytes come from the disk where the OS allows it."""
    h = blake3.blake3()
    with open(path, "rb") as f:
        if cold:
            _drop_cache(f.fileno())
        for chunk in iter(lambda: f.read(_CHUNK), b""):
            h.update(chunk)
    return f"blake3://{h.hexdigest()}"


def _drop_cache(fd: int) -> None:
    try:
        if hasattr(os, "posix_fadvise"):
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        elif sys.platform == "darwin":
            import fcntl  # noqa: PLC0415
            fcntl.fcntl(fd, 48, 1)                   # F_NOCACHE: do not serve this fd from the cache
    except OSError:
        pass


def flush_volume(mount: str) -> None:
    """Flush everything written to the volume: `sync`, then on macOS `F_FULLFSYNC`, which also empties
    the drive's own write cache (plain `fsync`/`sync` do not, there)."""
    os.sync()
    if sys.platform == "darwin":
        import fcntl  # noqa: PLC0415
        p = os.path.join(mount, "taps", ".flush")
        os.makedirs(os.path.dirname(p), exist_ok=True)
        fd = os.open(p, os.O_CREAT | os.O_WRONLY, 0o644)
        try:
            fcntl.fcntl(fd, 51)                      # F_FULLFSYNC
        except OSError:
            os.fsync(fd)
        finally:
            os.close(fd)


# ── the series index (§5) ────────────────────────────────────────────────────────────────────────────

class SeriesIndex:
    """One series' derived index: (namespace, digest) → (volume_seq, complete); plus the progress of any
    tap in flight. Everything in it is derivable from the manifests and journals on the volumes."""

    def __init__(self, path: str, series_id: str):
        t.parse_series_id(series_id)
        self.series_id = series_id
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.executescript(
            "CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);"
            "CREATE TABLE IF NOT EXISTS blob(ns TEXT NOT NULL, hash BLOB NOT NULL, volume_seq INTEGER NOT NULL,"
            " complete INTEGER NOT NULL, PRIMARY KEY(ns, hash)) WITHOUT ROWID;"
            "CREATE INDEX IF NOT EXISTS blob_by_hash ON blob(hash);"
            "CREATE TABLE IF NOT EXISTS tap_state(tid TEXT PRIMARY KEY, volumes TEXT NOT NULL, sealed TEXT NOT NULL,"
            " rows TEXT NOT NULL DEFAULT '{}');"
            "CREATE TABLE IF NOT EXISTS tap_blob(tid TEXT NOT NULL, volume_seq INTEGER NOT NULL, ns TEXT NOT NULL,"
            " hash BLOB NOT NULL, PRIMARY KEY(tid, volume_seq, ns, hash)) WITHOUT ROWID;")
        row = self.db.execute("SELECT v FROM meta WHERE k='series'").fetchone()
        if row and row[0] != series_id:
            raise TapError(f"{path} is the index of {row[0]}, not {series_id}")
        self.db.execute("INSERT OR IGNORE INTO meta VALUES('series', ?)", (series_id,))
        self.db.commit()

    def close(self) -> None:
        self.db.close()

    # blobs
    def has(self, ns: str, kuri: str) -> bool:
        return self.db.execute("SELECT 1 FROM blob WHERE ns=? AND hash=?", (ns, _digest(kuri))).fetchone() is not None

    def complete(self, ns: str, kuri: str) -> bool:
        r = self.db.execute("SELECT complete FROM blob WHERE ns=? AND hash=?", (ns, _digest(kuri))).fetchone()
        return bool(r and r[0])

    def volume_of(self, ns: str, kuri: str) -> Optional[int]:
        r = self.db.execute("SELECT volume_seq FROM blob WHERE ns=? AND hash=?", (ns, _digest(kuri))).fetchone()
        return r[0] if r else None

    def volumes_holding(self, kuri: str) -> list[int]:
        """Every volume holding these bytes under any namespace — the "which disk" lookup. Content
        addressing makes any copy a valid one to serve."""
        return sorted({r[0] for r in self.db.execute("SELECT volume_seq FROM blob WHERE hash=?", (_digest(kuri),))})

    def add(self, entries: Iterable[tuple], *, tid: Optional[str] = None) -> None:
        """Add (ns, kuri, volume_seq, complete) rows in one transaction (and, with `tid`, record them as
        that tap's writes). A blob keeps its FIRST volume; completeness only ever goes up."""
        rows = [(_check_ns(ns), _digest(k), v, 1 if c else 0) for ns, k, v, c in entries]
        with self.db:
            self.db.executemany(
                "INSERT INTO blob VALUES(?,?,?,?) ON CONFLICT(ns, hash) DO UPDATE SET "
                "complete = max(complete, excluded.complete)", rows)
            if tid:
                self.db.executemany("INSERT OR IGNORE INTO tap_blob VALUES(?,?,?,?)",
                                    ((tid, v, ns, h) for ns, h, v, _ in rows))

    def count(self) -> int:
        return self.db.execute("SELECT count(*) FROM blob").fetchone()[0]

    # tap progress
    def tap_state(self, tid: str) -> tuple[list, list, dict]:
        """(volumes, sealed volumes, {sealed volume: its manifest rows}) of a tap in flight."""
        r = self.db.execute("SELECT volumes, sealed, rows FROM tap_state WHERE tid=?", (tid,)).fetchone()
        return (json.loads(r[0]), json.loads(r[1]), json.loads(r[2])) if r else ([], [], {})

    def save_tap_state(self, tid: str, volumes: list, sealed: list, rows: dict) -> None:
        with self.db:
            self.db.execute("INSERT INTO tap_state VALUES(?,?,?,?) ON CONFLICT(tid) DO UPDATE SET "
                            "volumes=excluded.volumes, sealed=excluded.sealed, rows=excluded.rows",
                            (tid, json.dumps(volumes), json.dumps(sealed), json.dumps(rows)))

    def tap_namespaces(self, tid: str, volume_seq: int) -> list[str]:
        return [r[0] for r in self.db.execute(
            "SELECT DISTINCT ns FROM tap_blob WHERE tid=? AND volume_seq=? ORDER BY ns", (tid, volume_seq))]

    def tap_manifest(self, tid: str, volume_seq: int, ns: str) -> tuple[bytes, bytes, int, int]:
        """(all written, the open ones, count, open count) as manifest bytes, from the database."""
        q = ("SELECT tb.hash, b.complete FROM tap_blob tb JOIN blob b ON b.ns=tb.ns AND b.hash=tb.hash "
             "WHERE tb.tid=? AND tb.volume_seq=? AND tb.ns=? ORDER BY tb.hash")
        allk, openk = [], []
        for h, c in self.db.execute(q, (tid, volume_seq, ns)):
            allk.append(_kuri(h))
            if not c:
                openk.append(_kuri(h))
        return t.encode_manifest(allk), t.encode_manifest(openk), len(allk), len(openk)

    # rebuilding
    def add_manifest(self, volume_seq: int, ns: str, manifest: bytes, open_manifest: Optional[bytes] = None) -> int:
        kuris = t.decode_manifest(manifest)
        opened = set(t.decode_manifest(open_manifest)) if open_manifest else set()
        self.add((ns, k, volume_seq, k not in opened) for k in kuris)
        if opened:                                  # an older tap's open entry stays open
            with self.db:
                self.db.executemany("UPDATE blob SET complete=0 WHERE ns=? AND hash=? AND volume_seq=?",
                                    ((ns, _digest(k), volume_seq) for k in opened))
        return len(kuris)

    def rebuild_from_volume(self, mount: str) -> int:
        """Re-index everything a mounted volume's own manifests list — the index rebuilt from the disks
        alone, with no inventory book and no cloud (§5). Journals of unfinished taps are replayed too."""
        marker = _read_marker(mount)
        ref = t.parse_volume_id(marker["volume_id"])
        if ref.series_id != self.series_id:
            raise TapError(f"{marker['volume_id']} is not in series {self.series_id}")
        n = 0
        root = os.path.join(mount, "manifests")
        for tap_dir in _listdir(root):
            d = os.path.join(root, tap_dir)
            for name in _listdir(d):
                if name.endswith(".bin") and not name.endswith(".open.bin"):
                    stem = name[:-4]
                    open_p = os.path.join(d, stem + ".open.bin")
                    with open(os.path.join(d, name), "rb") as f:
                        man = f.read()
                    opened = open(open_p, "rb").read() if os.path.exists(open_p) else None
                    n += self.add_manifest(ref.volume_seq, ns_from_file(stem), man, opened)
        for tid in _unfinished_taps(mount):
            n += _replay_journal(self, mount, tid, ref.volume_seq)
        return n


# ── source ───────────────────────────────────────────────────────────────────────────────────────────

class Source:
    """A channel's bytes, located and read the way `ContentStore.get` reads them: its own namespace
    first, then the shared one. `own` / `shared` are content Backends (`exists`, `read`)."""

    def __init__(self, own: Any, own_ns: str, shared: Any = None, shared_ns: Optional[str] = None, *,
                 book_uuid: str, listing: Optional[Callable[[], Iterable[str]]] = None):
        """`book_uuid`: the channel's own book. A leaf whose media is THIS book's and cannot be read
        stops the tap (the bytes are missing from the cloud); another book's unreadable media is a
        shortcut. `listing`, when given, returns every kuri stored in the OWN namespace: the tap then
        MIRRORS that namespace (see `_Session.mirror_own`), which is how media behind a sealed leaf —
        a reference no keyless walk can see — reaches the disk."""
        self.listing = listing
        if not book_uuid:
            raise TapError("a source needs its own book uuid")
        self.book_uuid = book_uuid
        self.own, self.own_ns = own, _check_ns(own_ns)
        self.shared, self.shared_ns = shared, (_check_ns(shared_ns) if shared_ns else None)
        if (shared is None) != (shared_ns is None):
            raise TapError("a shared backend needs its namespace, and the other way round")

    @property
    def namespaces(self) -> tuple:
        return (self.own_ns,) + ((self.shared_ns,) if self.shared_ns else ())

    def locate(self, kuri: str) -> Optional[str]:
        """Which namespace this channel would read `kuri` from, or None if it can't read it at all."""
        if self.own.exists(kuri):
            return self.own_ns
        if self.shared is not None and self.shared.exists(kuri):
            return self.shared_ns
        return None

    def read(self, ns: str, kuri: str) -> bytes:
        backend = self.own if ns == self.own_ns else self.shared if ns == self.shared_ns else None
        if backend is None:
            raise TapError(f"{ns} is not one of this source's namespaces")
        data = backend.read(kuri)
        if blake3_kuri(data) != kuri:
            raise ContentIntegrityError(f"source bytes for {kuri} hash to {blake3_kuri(data)}")
        return data


def kuris_with_sizes(objects: Iterable[tuple], prefix: str) -> list[tuple]:
    """(kuri, size) for each (object key, size) under `prefix` that is a content blob (see `kuris_under`)."""
    out = []
    for key, size in objects:
        for k in kuris_under([key], prefix):
            out.append((k, int(size) if size is not None else None))
    return out


def kuris_under(keys: Iterable[str], prefix: str) -> list[str]:
    """The kuris stored under an object-key `prefix` (`<prefix><schema>/<ab>/<cd>/<hash>`). Keys of any
    other shape are not content blobs and are skipped."""
    out = []
    for key in keys:
        if not key.startswith(prefix):
            continue
        parts = key[len(prefix):].split("/")
        if (len(parts) == 4 and parts[0] == "blake3" and len(parts[3]) == 64
                and parts[1] == parts[3][:2] and parts[2] == parts[3][2:4]
                and all(c in "0123456789abcdef" for c in parts[3])):
            out.append(f"blake3://{parts[3]}")
    return out


def _prefetch(ex: ThreadPoolExecutor, items: Iterable, fn: Callable, window: int,
              budget: Optional[int] = None, throttle: Optional[Callable[[], None]] = None,
              size_of: Optional[Callable[[Any], Optional[int]]] = None):
    """Yield `(item, fn(item))` in order, with at most `window` calls in flight and — with `budget` — at most
    about `budget` bytes HELD: finished reads waiting to be consumed count at their real size, reads still in
    flight at an ESTIMATE (the largest of the last 16 results; before the first result, the whole budget, so
    the first read runs alone until sizes are known). Past the budget no new read starts until the consumer
    catches up; one read always runs, so progress never stops. The estimate decays as big objects pass, so one
    large object narrows the window only for a while.

    `throttle` is the tapper's memory guard. When it has `low()` (MemoryGuard), a low reading stops NEW reads
    while the queue still holds data, so the consumer drains what the tap itself holds; only with the queue
    empty does `throttle()` wait. A plain callable is called before each read.

    `size_of(item)`, when given, is the item's size BEFORE it is read (the GCS listing's): in-flight reads
    then count at their real size and a read only starts if it fits the budget — a TRUE byte cap, so a run of
    small objects followed by large ones can no longer start `window` large reads at once. With `size_of`,
    an item whose size is unknown is charged the WHOLE budget (it runs alone); without it, every item counts
    at the estimate. The cap covers what `_prefetch` holds — the item the consumer is writing comes on top
    (about budget + one object at peak)."""
    it, q = iter(items), deque()
    pending = deque()                                    # one item looked ahead, to size it before submitting
    recent: deque = deque(maxlen=16)                     # sizes of the latest results
    low = getattr(throttle, "low", None)

    def est() -> int:
        return max(recent) if recent else (budget or 0)

    def known(x) -> Optional[int]:
        if size_of is None:
            return None
        try:
            s = size_of(x)
        except Exception:  # noqa: BLE001 — an unknown size falls back to the estimate
            return None
        return s if isinstance(s, int) and s >= 0 else None

    def cost(x) -> int:
        k = known(x)
        if k is not None:
            return k
        return (budget or 0) if size_of is not None else est()   # unknown among sized items: run it alone

    def held() -> int:
        n = 0
        for x, f in q:
            if f.done() and not f.exception():
                r = f.result()
                n += len(r) if isinstance(r, (bytes, bytearray)) else 0
            else:
                n += cost(x)
        return n

    def peek():
        if not pending:
            nxt = next(it, _END_OF_ITEMS)
            if nxt is _END_OF_ITEMS:
                return _END_OF_ITEMS
            pending.append(nxt)
        return pending[0]

    def refill():
        while len(q) < window:
            nxt = peek()
            if nxt is _END_OF_ITEMS:
                return
            if q and budget is not None and held() + cost(nxt) > budget:
                return
            if q and low is not None and low():
                return                                   # short of memory: drain first, read later
            pending.popleft()
            if throttle is not None and (low is None or not q):
                throttle()                               # waits (if at all) holding nothing read ahead
            q.append((nxt, ex.submit(fn, nxt)))
    refill()
    while q:
        x, fut = q.popleft()
        res = fut.result()
        del fut                                          # the future must not keep the bytes alive either
        if isinstance(res, (bytes, bytearray)):
            recent.append(len(res))
        yield x, res
        del res
        refill()


_END_OF_ITEMS = object()


@dataclass
class BlocksTap:
    """The chain's block history for this tap (T5): the append-only finalized ranges the archive node
    exports (`backup-blocks.sh` → `blocks/ranges/<from>-<to>.{bin,sha256,json}`).

    `source` lists object names (`list()`) and reads them (`read(name)`); `after` is the series' block
    frontier (the last height already on the series, 0 for none); `genesis` the chain's genesis hash;
    `block_hash(height)`, when given, checks each range's last block against the live chain."""
    source: Any
    after: int
    genesis: str
    block_hash: Optional[Callable[[int], str]] = None


BLOCKS_FORMAT = "mnem-blocks-range/1"


def _new_ranges(bt: BlocksTap) -> list[dict]:
    """The finished ranges past the frontier, in order, checked to be contiguous and of this chain."""
    metas = []
    for name in bt.source.list():
        base = name.rsplit("/", 1)[-1]
        if not base.endswith(".json"):
            continue
        m = json.loads(bt.source.read(name))
        if m.get("format") != BLOCKS_FORMAT:
            raise TapError(f"{name} is not a {BLOCKS_FORMAT} range")
        if m.get("genesis") != bt.genesis:
            raise TapError(f"{name} is from another chain (genesis {m.get('genesis')})")
        def _int(k, lo):
            v = m.get(k)
            return isinstance(v, int) and not isinstance(v, bool) and v >= lo
        if not (_int("from", 1) and _int("to", 1) and _int("bytes", 0) and isinstance(m.get("sha256"), str)):
            raise TapError(f"{name} has malformed heights, size or hash")
        if f"{m['from']:09d}-{m['to']:09d}.json" != base or m["from"] > m["to"]:
            raise TapError(f"{name} does not match its own heights")
        m["_prefix"] = name[:-len(".json")]
        if m["to"] > bt.after:
            metas.append(m)
    metas.sort(key=lambda m: m["from"])
    expect = bt.after + 1
    for m in metas:
        if m["from"] != expect:
            raise TapError(f"block ranges are not contiguous after height {expect - 1}: next starts at "
                           f"{m['from']} (a range must start exactly where the series' blocks end)")
        expect = m["to"] + 1
    return metas


@dataclass
class ChannelTap:
    channel: int
    to_root: str
    source: Source
    from_root: Optional[str] = None            # the series frontier for this channel (recorded only)
    # THE POST-TAP VERIFICATION (docs/flat-commit-fee-plan.md 3b): with the book's content key the tap ends by
    # checking every FILE — each record's object, each declared manifest and every chunk it lists, and every
    # `attested` address — is on the series. Without a key the check cannot open the records, and the tap
    # record says it was not checked.
    key: Optional[bytes] = None
    attested: Optional[Sequence[str]] = None


# ── volumes ──────────────────────────────────────────────────────────────────────────────────────────

def _read_marker(mount: str) -> dict:
    p = os.path.join(mount, "MNEM-VOLUME.json")
    if not os.path.exists(p):
        raise TapError(f"{mount} has no MNEM-VOLUME.json: not a registered volume")
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def _listdir(d: str) -> list:
    """A folder's entries on a volume, without macOS's AppleDouble sidecars (`._<name>`), which macOS
    writes beside files on exFAT to hold extended attributes. They are not ours and are never read."""
    return sorted(n for n in os.listdir(d) if not n.startswith("._")) if os.path.isdir(d) else []


def _taps_dir(mount: str) -> str:
    return os.path.join(mount, "taps")


_FINISHED_SUFFIXES = (".yobj", ".progress.json", ".closed.json")


def _unfinished_taps(mount: str) -> list[str]:
    """Taps with a journal on this volume but no final record, seal note or close note here."""
    names = set(_listdir(_taps_dir(mount)))
    out = []
    for n in names:
        if n.endswith(".journal"):
            tid = n[:-len(".journal")]
            if not any(f"{tid}{sfx}" in names for sfx in _FINISHED_SUFFIXES):
                out.append(tid)
    return sorted(out)


def close_unfinished(index: "SeriesIndex", mount: str, tid: str, *, reason: str) -> dict:
    """Settle a tap that will never finish ON THIS VOLUME (it finished elsewhere, or it is given up):
    its journal goes back into the index, its blobs get manifests on the volume (so a rebuild from the
    disk still sees them — they are valid, flushed and verified), and a close note marks it finished.
    Returns the manifest rows written. Nothing is deleted."""
    if tid not in _unfinished_taps(mount):
        raise TapError(f"{tid} is not an unfinished tap on {mount}")
    vseq = t.parse_volume_id(_read_marker(mount)["volume_id"]).volume_seq
    _replay_journal(index, mount, tid, vseq)
    tap_seq = t.parse_tap_id(tid)[2]
    rows = _write_volume_manifests(index, mount, tid, tap_seq, vseq)
    _write_atomic(os.path.join(_taps_dir(mount), f"{tid}.closed.json"), json.dumps(
        {"tap_id": tid, "closed_at": _now(), "reason": reason, "manifests": rows}, indent=2,
        sort_keys=True).encode("utf-8"))
    return {"tap_id": tid, "manifests": rows}


def _write_volume_manifests(index: "SeriesIndex", mount: str, tid: str, tap_seq: int, vseq: int) -> list:
    """Write this tap's manifests for one volume onto it; return the manifest rows for the record."""
    vid = t.parse_volume_id(_read_marker(mount)["volume_id"]).volume_id
    rows = []
    d = os.path.join(mount, "manifests", f"T{tap_seq:04d}")
    for ns in index.tap_namespaces(tid, vseq):
        man, opened, n, n_open = index.tap_manifest(tid, vseq, ns)
        _write_atomic(os.path.join(d, f"{ns_file(ns)}.bin"), man)
        row = {"volume": vid, "namespace": ns, "kuri": blake3_kuri(man), "count": n}
        if n_open:
            _write_atomic(os.path.join(d, f"{ns_file(ns)}.open.bin"), opened)
            row.update({"open_kuri": blake3_kuri(opened), "open_count": n_open})
        rows.append(row)
    return rows


def _replay_journal(index: SeriesIndex, mount: str, tid: str, volume_seq: int) -> int:
    """Put a journal's entries back into the index (as that tap's writes). Each line was written only
    after its blob was flushed and re-hashed, so every line is trustworthy."""
    p = os.path.join(_taps_dir(mount), f"{tid}.journal")
    rows = []
    with open(p, encoding="utf-8") as f:
        for line in f:
            parts = line.rstrip("\n").split("\t")
            if len(parts) == 3 and len(parts[1]) == 64:
                rows.append((parts[0], f"blake3://{parts[1]}", volume_seq, parts[2] == "1"))
    index.add(rows, tid=tid)
    return len(rows)


class Volume:
    """A mounted, registered volume. `free_bytes` and `reserve_bytes` are overridable (tests, and to
    keep a margin on a filesystem that reports free space loosely)."""

    def __init__(self, mount: str, *, free_bytes: Optional[Callable[[], int]] = None,
                 reserve_bytes: Optional[int] = None):
        self.mount = mount
        self.marker = _read_marker(mount)
        self.ref = t.parse_volume_id(self.marker["volume_id"])
        self._free = free_bytes or (lambda: shutil.disk_usage(mount).free)
        if reserve_bytes is None:
            reserve_bytes = reserve_for(shutil.disk_usage(mount).total)
        self.reserve = reserve_bytes

    @property
    def vid(self) -> str:
        return self.ref.volume_id

    def free_bytes(self) -> int:
        return self._free()

    def fits(self, n: int) -> bool:
        return self.free_bytes() - n >= self.reserve

    def blob_path(self, ns: str, kuri: str) -> str:
        schema, h = kuri_parts(kuri)
        return os.path.join(self.mount, "store", *_check_ns(ns).rstrip("/").split("/"), schema, h[:2], h[2:4], h)

    def sealed_by(self) -> Optional[str]:
        """The tap that sealed this volume, if any (from the records and seal notes it carries)."""
        d = _taps_dir(self.mount)
        for name in _listdir(d):
            if name.endswith(".yobj") or name.endswith(".progress.json"):
                with open(os.path.join(d, name), encoding="utf-8") as f:
                    rec = json.load(f)
                if self.vid in (rec.get("sealed_volumes") or ()):
                    return rec.get("tap_id")
        return None


def _write_atomic(path: str, data: bytes, *, tmp_dir: Optional[str] = None) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    d = tmp_dir or os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
    tmp = os.path.join(d, f"{os.path.basename(path)}.{os.getpid()}.tmp")
    with open(tmp, "wb") as f:
        f.write(data)
        if sys.platform == "darwin":       # macOS `sync` may return before buffers reach the drive;
            f.flush()                      # fsync each file (cheap there) and F_FULLFSYNC at checkpoints
            os.fsync(f.fileno())
    os.replace(tmp, path)


def _clear_temps(mount: str) -> int:
    """Remove the temp files a crash left. They all live in ONE folder (`store/.tmp`), so this is cheap
    however many blobs the volume holds."""
    d = os.path.join(mount, "store", TMP_DIR)
    n = 0
    for f in os.listdir(d) if os.path.isdir(d) else ():
        try:
            os.unlink(os.path.join(d, f))
        except FileNotFoundError:
            continue        # macOS on exFAT: removing `x.tmp` also removes its `._x.tmp` sidecar (seen live)
        n += 1
    return n


# ── the tap ──────────────────────────────────────────────────────────────────────────────────────────

@dataclass
class TapResult:
    record: dict                                # the `tap` yObj (complete or partial)
    manifests: dict = field(default_factory=dict)   # (volume_id, namespace) -> (manifest, open manifest)
    written: int = 0
    written_bytes: int = 0
    reused: int = 0                             # found on the disk from an interrupted run, re-verified
    reused_bytes: int = 0
    skipped: list = field(default_factory=list)  # (namespace, kuri, why): objects in a mirrored prefix
                                                # that could not be taken (corrupt, vanished, malformed)
    walk_reads: dict = field(default_factory=lambda: {"memory": 0, "disk": 0, "source": 0})
                                                # where the walk read each node it visited (just in time)


class _Session:
    def __init__(self, series_id: str, tap_seq: int, *, index: SeriesIndex,
                 next_volume: Callable[[Volume], Optional[Volume]], flush: Callable[[str], None],
                 checkpoint_blobs: int, checkpoint_bytes: int,
                 progress: Optional[Callable[[str, dict], None]] = None,
                 throttle: Optional[Callable[[], None]] = None):
        #: `progress(event, info)` — a read-only observer (the tap TUI's progress file). It is never
        #: allowed to fail the tap: any exception it raises is swallowed.
        self._progress = progress
        #: `throttle()` — called before each source read; the tapper passes a memory guard that sleeps
        #: while the machine is short of memory (never raises into the tap).
        self.throttle = throttle or (lambda: None)
        self.series_id, self.tap_seq = series_id, tap_seq
        self.code, self.sseq = t.parse_series_id(series_id)
        self.tid = t.tap_id(self.code, self.sseq, tap_seq)
        self.index, self.next_volume, self.flush = index, next_volume, flush
        self.cp_blobs, self.cp_bytes = checkpoint_blobs, checkpoint_bytes
        self.volumes, self.sealed, self.sealed_rows = index.tap_state(self.tid)   # a resumed tap keeps its history
        self.pending: list = []                                      # (ns, kuri, vseq, complete, on_this_vol)
        self.pending_bytes = 0
        self.state: dict = {}                                        # (ns, kuri) -> (complete, vseq), this run
        self.result = TapResult(record={})
        self.vol: Optional[Volume] = None
        self._yobjs: dict = {}                                       # (ns, kuri) -> bytes, for the walk
        self._yobj_bytes = 0
        self.reads = self.result.walk_reads                          # where the walk got each node

    # just-in-time reads for the walk
    def _keep(self, ns: str, kuri: str, data: bytes) -> None:
        """Hold a cleartext yObj the mirror just put, for this channel's walk. Best effort: never past
        WALK_CACHE_BYTES (oldest out first) and nothing while memory is short."""
        n = len(data)
        low = getattr(self.throttle, "low", None)
        if n > WALK_CACHE_BYTES or (low is not None and low()):
            return
        while self._yobjs and self._yobj_bytes + n > WALK_CACHE_BYTES:
            old = self._yobjs.pop(next(iter(self._yobjs)))
            self._yobj_bytes -= len(old)
        self._yobjs[(ns, kuri)] = data
        self._yobj_bytes += n

    def _drop_kept(self) -> None:
        self._yobjs.clear()
        self._yobj_bytes = 0

    def _read(self, src: Source, ns: str, kuri: str) -> bytes:
        """A node's bytes for the walk, from the nearest copy: what the mirror just held in memory, else
        the blob already on THIS volume (re-hashed, so a bad copy is never trusted), else the source."""
        data = self._yobjs.pop((ns, kuri), None)
        if data is not None:
            self._yobj_bytes -= len(data)
            self.reads["memory"] += 1
            return data
        if self.vol is not None and self.is_present(ns, kuri) and self.volume_of(ns, kuri) == self.vol.ref.volume_seq:
            try:
                with open(self.vol.blob_path(ns, kuri), "rb") as f:
                    data = f.read()
            except OSError:
                data = None
            if data is not None and blake3_kuri(data) == kuri:
                self.reads["disk"] += 1
                return data
        self.reads["source"] += 1
        return src.read(ns, kuri)

    def vid(self, vseq: int) -> str:
        return t.volume_id(self.code, self.sseq, vseq)

    def emit(self, event: str, **info) -> None:
        if self._progress is not None:
            try:
                self._progress(event, info)
            except Exception:  # noqa: BLE001 — an observer never fails the tap
                pass

    # volumes
    def enter(self, vol: Volume) -> None:
        if vol.ref.series_id != self.series_id:
            raise TapError(f"{vol.vid} is not in series {self.series_id}")
        if vol.vid in self.sealed:
            raise TapError(f"{vol.vid} was sealed by {self.tid}; connect the next volume")
        sealer = vol.sealed_by()
        if sealer:
            raise TapError(f"{vol.vid} was sealed by {sealer}; it is never written again")
        others = [x for x in _unfinished_taps(vol.mount) if x != self.tid]
        if others:
            raise TapError(f"{vol.vid} carries the unfinished tap {others[0]}: run that tap again to "
                           f"finish it, or settle it with close_unfinished, before starting {self.tid}")
        lock = os.path.join(_taps_dir(vol.mount), LOCK_NAME)
        os.makedirs(os.path.dirname(lock), exist_ok=True)
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            with open(lock, encoding="utf-8") as f:
                who = f.read().strip()
            raise TapError(f"{vol.vid} is locked by another tap ({who}); if none is running, delete "
                           f"{lock} and run again") from None
        self.vol = vol
        try:
            with os.fdopen(fd, "w") as f:
                f.write(f"{self.tid} {socket.gethostname()} pid {os.getpid()}\n")
            _clear_temps(vol.mount)
            if os.path.exists(os.path.join(_taps_dir(vol.mount), f"{self.tid}.journal")):
                _replay_journal(self.index, vol.mount, self.tid, vol.ref.volume_seq)   # resume, any machine
            note = os.path.join(_taps_dir(vol.mount), f"{self.tid}.state.json")
            if os.path.exists(note):                         # what this tap did on volumes not connected now
                with open(note, encoding="utf-8") as f:
                    st = json.load(f)
                for v in st.get("volumes", []):
                    if v not in self.volumes:
                        self.volumes.append(v)
                for v in st.get("sealed_volumes", []):
                    if v not in self.sealed:
                        self.sealed.append(v)
                for v, rows in (st.get("sealed_manifests") or {}).items():
                    self.sealed_rows.setdefault(v, rows)
            if vol.vid not in self.volumes:
                self.volumes.append(vol.vid)
            self.save_state()
        except BaseException:
            self.leave()
            raise

    def save_state(self) -> None:
        """The tap's progress, in the index AND on the open volume (so another machine can resume)."""
        self.index.save_tap_state(self.tid, self.volumes, self.sealed, self.sealed_rows)
        if self.vol is not None:
            _write_atomic(os.path.join(_taps_dir(self.vol.mount), f"{self.tid}.state.json"), json.dumps(
                {"tap_id": self.tid, "volumes": self.volumes, "sealed_volumes": self.sealed,
                 "sealed_manifests": self.sealed_rows}, indent=2, sort_keys=True).encode("utf-8"))

    def leave(self) -> None:
        if self.vol is not None:
            try:
                os.unlink(os.path.join(_taps_dir(self.vol.mount), LOCK_NAME))
            except FileNotFoundError:
                pass

    def roll_over(self) -> None:
        """Seal the full volume. Order matters for a crash at any point: manifests first, then the seal
        note (from then on the volume is sealed for every machine), then the state."""
        self.checkpoint()
        full = self.vol
        self.sealed_rows[full.vid] = self.write_manifests(full)
        if full.vid not in self.sealed:
            self.sealed.append(full.vid)
        _write_atomic(os.path.join(_taps_dir(full.mount), f"{self.tid}.progress.json"), json.dumps(
            {"tap_id": self.tid, "status": "partial", "volumes": self.volumes, "sealed_volumes": self.sealed,
             "continues_on_next_volume": True, "manifests": self.sealed_rows[full.vid]},
            indent=2, sort_keys=True).encode("utf-8"))
        self.flush(full.mount)
        self.save_state()
        self.leave()
        self.vol = None
        nxt = self.next_volume(full)
        if nxt is None:
            raise NeedVolume(f"{full.vid} is full; connect the next volume of {self.series_id} and run "
                             f"{self.tid} again")
        self.enter(nxt)

    # completeness
    def is_complete(self, ns: str, kuri: str) -> bool:
        st = self.state.get((ns, kuri))
        return st[0] if st is not None else self.index.complete(ns, kuri)

    def volume_of(self, ns: str, kuri: str) -> Optional[int]:
        st = self.state.get((ns, kuri))
        return st[1] if st is not None else self.index.volume_of(ns, kuri)

    def is_present(self, ns: str, kuri: str) -> bool:
        return (ns, kuri) in self.state or self.index.has(ns, kuri)

    # writes
    def put(self, ns: str, kuri: str, data: bytes, complete: bool) -> None:
        if self.is_present(ns, kuri):                        # bytes already on the series; maybe now complete
            if complete and not self.is_complete(ns, kuri):
                self.pend(ns, kuri, self.volume_of(ns, kuri), True, 0, written=False)
            return
        path = self.vol.blob_path(ns, kuri)
        if os.path.exists(path):
            if hash_file(path) == kuri:                      # left by an interrupted run: verified, reuse it
                self.result.reused += 1
                self.result.reused_bytes += len(data)
                self.pend(ns, kuri, self.vol.ref.volume_seq, complete, len(data), written=True)
                self.emit("put", bytes=len(data), reused=True)
                return
            os.unlink(path)                                  # torn by a crash: write it again
        if not self.vol.fits(len(data)):
            self.roll_over()
            if not self.vol.fits(len(data)):
                raise TapError(f"a {len(data)}-byte blob does not fit on {self.vol.vid} either")
            return self.put(ns, kuri, data, complete)       # on the new volume (it may hold a torn copy)
        _write_atomic(path, data, tmp_dir=os.path.join(self.vol.mount, "store", TMP_DIR))
        self.result.written += 1
        self.result.written_bytes += len(data)
        self.pend(ns, kuri, self.vol.ref.volume_seq, complete, len(data), written=True)
        self.emit("put", bytes=len(data), reused=False)

    def pend(self, ns: str, kuri: str, vseq: int, complete: bool, n: int, *, written: bool) -> None:
        """Queue an index change. `written`: the bytes went onto THIS volume in this run (so they are
        re-read, journaled and listed in this tap's manifest); otherwise it only upgrades an existing
        entry to complete (it stays in the index; a rebuild may see it as open, which is safe)."""
        self.pending.append((ns, kuri, vseq, complete, written))
        self.pending_bytes += n
        self.state[(ns, kuri)] = (complete, vseq)
        if len(self.pending) >= self.cp_blobs or self.pending_bytes >= self.cp_bytes:
            self.checkpoint()

    def checkpoint_if_open(self) -> None:
        """A checkpoint when a volume is open (the memory guard's pre-wait hook; never raises into it)."""
        if self.vol is not None:
            self.checkpoint()

    def checkpoint(self) -> None:
        """Flush the volume, re-read + re-hash every blob written since the last checkpoint, journal
        them (flushed), THEN index them. Only now does the series 'have' them."""
        if not self.pending:
            return
        self.flush(self.vol.mount)
        here = self.vol.ref.volume_seq
        written = [p for p in self.pending if p[4]]
        for ns, kuri, vseq, _, _ in written:
            if vseq != here or hash_file(self.vol.blob_path(ns, kuri), cold=True) != kuri:
                raise FixityError(f"{kuri} did not read back intact from {self.vol.vid}; stopping")
        journal = os.path.join(_taps_dir(self.vol.mount), f"{self.tid}.journal")
        with open(journal, "a", encoding="utf-8") as f:
            for ns, kuri, _, c, _ in written:
                f.write(f"{ns}\t{kuri_parts(kuri)[1]}\t{1 if c else 0}\n")
            f.flush()
            os.fsync(f.fileno())
        self.index.add([p[:4] for p in written], tid=self.tid)
        self.index.add([p[:4] for p in self.pending if not p[4]])            # completeness upgrades only
        self.emit("checkpoint", blobs=len(written), volume=self.vol.vid)
        self.pending, self.pending_bytes = [], 0
        self.state.clear()                                   # all in the index now: memory stays bounded

    # the walk
    def copy_channel(self, ch: ChannelTap) -> tuple[int, int]:
        """Post-order over the channel's tree. Returns the blobs and bytes this channel put on the
        series (written, or found intact from an interrupted run)."""
        before = (self.result.written + self.result.reused, self.result.written_bytes + self.result.reused_bytes)
        src = ch.source
        root_ns = src.locate(ch.to_root)
        if root_ns is None:
            raise ContentMissing(f"channel {ch.channel}: the source holds no root {ch.to_root}")
        # the mirror's open yObjs first (older folder versions, and any the root also reaches), so the
        # root's own walk comes last and its write is this channel's final one
        for k in self.mirror_own(ch):
            if k == ch.to_root or self.is_complete(src.own_ns, k):
                continue
            try:
                self._walk(src, k, src.own_ns)
            except (NeedVolume, FixityError):
                raise                                    # a full volume, or one that failed fixity: never "left open"
            except (ContentMissing, ContentIntegrityError, TapError, AttributeError, TypeError,
                    FileNotFoundError) as e:
                # an older version GCS no longer holds whole, or one that is malformed: it stays open
                # (on the disk, never pruned at); the live tree below decides the tap
                self.result.skipped.append((src.own_ns, k, f"left open: {e}"))
        try:
            self._walk(src, ch.to_root, root_ns)
        finally:
            self._drop_kept()                            # held for this channel's walk only
        return (self.result.written + self.result.reused - before[0],
                self.result.written_bytes + self.result.reused_bytes - before[1])

    def _walk(self, src: Source, root: str, root_ns: str) -> None:
        # frames: ("visit", kuri, ns), then ("write", kuri, ns, data, children[(kuri, ns)], unreadable)
        stack: list = [("visit", root, root_ns)]
        while stack:
            frame = stack.pop()
            if frame[0] == "visit":
                _, kuri, ns = frame
                if self.is_complete(ns, kuri):
                    continue                                 # complete on the series: so is its subtree
                self.throttle()
                data = self._read(src, ns, kuri)
                self.emit("visit", bytes=len(data))
                kids, unreadable = _children(data, src, self.is_complete, self.is_present)
                stack.append(("write", kuri, ns, data, kids, unreadable))
                for child, cns in reversed(kids):
                    stack.append(("visit", child, cns))
            else:
                _, kuri, ns, data, kids, unreadable = frame
                complete = all(self.is_complete(cns, c) for c, cns in kids) and (
                    ns == src.own_ns or (not unreadable and all(cns == ns for _, cns in kids)))
                self.put(ns, kuri, data, complete)

    def mirror_own(self, ch: ChannelTap) -> list:
        """Copy every blob in the channel's OWN namespace that the series lacks — the disk then holds
        what GCS holds for this book, whatever the tree can or cannot show without a key. A blob that is
        not a cleartext yObj (sealed bytes, media) has no children a keyless walk could follow, so it is
        indexed complete; a cleartext yObj is indexed open here and the walk that follows completes it,
        children first. The current root is left to the walk.

        Returns every listed yObj that is on the series but not complete — written open now, or by an
        interrupted run — for `copy_channel` to complete. An object that cannot be taken (its bytes do
        not hash to its key, or it vanished between the listing and the read) is skipped and reported
        in `result.skipped`, rather than stopping every tap of the book."""
        src = ch.source
        if src.listing is None:
            return []
        pairs = [(item if isinstance(item, tuple) else (item, None)) for item in src.listing()]
        listed = [k for k, _n in pairs if k != ch.to_root]
        todo = [k for k in listed if not self.is_present(src.own_ns, k)]
        wanted = set(todo)
        sizes: dict = {k: n for k, n in pairs if n is not None and k in wanted}   # only what will be read
        del pairs, wanted
        opened = [k for k in listed if self.is_present(src.own_ns, k) and not self.is_complete(src.own_ns, k)]

        def fetch(k: str):
            try:
                return src.read(src.own_ns, k)
            except (ContentIntegrityError, ContentMissing, FileNotFoundError) as e:
                return e
            except Exception as e:                     # noqa: BLE001 — only a vanished object is skipped
                if type(e).__name__ == "NotFound":
                    return e
                raise
        with ThreadPoolExecutor(MIRROR_WORKERS) as ex:
            for k, data in _prefetch(ex, todo, fetch, MIRROR_WORKERS, MIRROR_BYTES_BUDGET, self.throttle,
                                     size_of=sizes.get if sizes else None):
                if isinstance(data, Exception):
                    self.result.skipped.append((src.own_ns, k, f"not mirrored: {data}"))
                    self.emit("skip", ns=src.own_ns, kuri=k)
                    continue
                sealed = _as_yobj(data) is None
                self.put(src.own_ns, k, data, sealed)
                if not sealed:
                    self._keep(src.own_ns, k, data)      # the walk below needs it again: keep it, don't re-fetch
                del data                                 # held nothing while the guard may wait in next()
                if not sealed:
                    opened.append(k)
        return opened

    # blocks (T5)
    def copy_blocks(self, bt: BlocksTap) -> Optional[dict]:
        """Copy every new finished range onto the volume (`chain/blocks/`), each checked against its
        sha256 and size and, with `block_hash`, its last block against the live chain. A range already
        on the volume with the right hash is kept (resume). Returns the tap record's `blocks`, or None
        when there is nothing new."""
        marker_genesis = (self.vol.marker or {}).get("chain_genesis")
        if marker_genesis and marker_genesis != bt.genesis:
            raise TapError(f"{self.vol.vid} belongs to chain {marker_genesis}, not {bt.genesis}")
        files = []
        metas = _new_ranges(bt)
        placed = self.sealed_rows.setdefault("_blocks", {})     # name -> file row, kept in the tap state
        for m in metas:
            name = f"{m['from']:09d}-{m['to']:09d}"
            if name in placed and placed[name]["sha256"] == m["sha256"]:
                files.append(placed[name])                       # placed by an earlier run of this tap
                continue
            data = bt.source.read(m["_prefix"] + ".bin")
            digest = hashlib.sha256(data).hexdigest()
            if digest != m["sha256"] or len(data) != m["bytes"]:
                raise TapError(f"block range {name} does not match its sha256/size; not copied")
            if bt.block_hash is not None and bt.block_hash(m["to"]) != m["to_hash"]:
                raise TapError(f"block range {name}: block {m['to']} on the chain is not {m['to_hash']}")
            vol = self._place_range(name, data, digest, m)
            row = {"name": f"{name}.bin", "sha256": digest, "bytes": len(data), "volume": vol}
            placed[name] = row
            self.save_state()                                    # a resume (any machine) skips it
            files.append(row)
        if not metas:
            return None
        return {"from_height": bt.after + 1, "to_height": metas[-1]["to"], "to_hash": metas[-1]["to_hash"],
                "files": files}

    def _place_range(self, name: str, data: bytes, digest: str, meta: dict) -> str:
        d = os.path.join(self.vol.mount, "chain", "blocks")
        path = os.path.join(d, f"{name}.bin")
        tmp = os.path.join(self.vol.mount, "store", TMP_DIR)
        if os.path.exists(path) and _sha256_file(path) == digest:
            self._write_range_sidecars(d, name, digest, meta, tmp)   # a crash may have cut them off
            return self.vol.vid                                   # already here (a resumed tap)
        if not self.vol.fits(len(data) + 4096):
            self.roll_over()
            if not self.vol.fits(len(data) + 4096):
                raise TapError(f"block range {name} ({len(data)} bytes) does not fit on {self.vol.vid} either")
            return self._place_range(name, data, digest, meta)
        _write_atomic(path, data, tmp_dir=tmp)
        self.flush(self.vol.mount)
        if _sha256_file(path, cold=True) != digest:
            raise FixityError(f"block range {name} did not read back intact from {self.vol.vid}; stopping")
        self._write_range_sidecars(d, name, digest, meta, tmp)
        return self.vol.vid

    def _write_range_sidecars(self, d: str, name: str, digest: str, meta: dict, tmp: str) -> None:
        """The .sha256 and the .json (last, as on GCS) beside a range: what recover-chain.sh reads."""
        _write_atomic(os.path.join(d, f"{name}.sha256"), f"{digest}  {name}.bin\n".encode(), tmp_dir=tmp)
        clean = {k: v for k, v in meta.items() if not k.startswith("_")}
        _write_atomic(os.path.join(d, f"{name}.json"), json.dumps(clean, sort_keys=True).encode(), tmp_dir=tmp)
        self.flush(self.vol.mount)

    # records
    def write_manifests(self, vol: Volume) -> list:
        rows = _write_volume_manifests(self.index, vol.mount, self.tid, self.tap_seq, vol.ref.volume_seq)
        for r in rows:
            self.result.manifests[(r["volume"], r["namespace"])] = r
        return rows

    def manifest_rows(self) -> list:
        """Every volume this tap wrote to: from the index where it knows the blobs, else from the
        manifest rows saved when that volume was sealed (a resume on another machine)."""
        rows = []
        for vid in self.volumes:
            vseq = t.parse_volume_id(vid).volume_seq
            nss = self.index.tap_namespaces(self.tid, vseq)
            if nss:
                for ns in nss:
                    man, opened, n, n_open = self.index.tap_manifest(self.tid, vseq, ns)
                    row = {"volume": vid, "namespace": ns, "kuri": blake3_kuri(man), "count": n}
                    if n_open:
                        row.update({"open_kuri": blake3_kuri(opened), "open_count": n_open})
                    rows.append(row)
            else:
                rows.extend(self.sealed_rows.get(vid, []))
        return rows


def _sha256_file(path: str, *, cold: bool = False) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        if cold:
            _drop_cache(f.fileno())
        for chunk in iter(lambda: f.read(_CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


def _children(data: bytes, src: Source, known_complete: Callable[[str, str], bool] = lambda ns, k: False,
              known_own: Callable[[str, str], bool] = lambda ns, k: False) -> tuple[list, bool]:
    """A node's children, each with the namespace this channel would read it from, and whether some
    edge could NOT be followed (a leaf whose media this channel cannot read). Following a leaf's media
    whenever the source CAN read it — not only when the leaf names this channel's own book — keeps a
    shared leaf's subtree the same for every channel.

    `known_own(own_ns, k)`: the series already holds `k` under the channel's OWN namespace (the mirror
    took it from the own listing, or a read found it there), so the own backend has it and `locate`
    would answer own_ns — no `exists` probe is spent on it."""
    obj = _as_yobj(data)
    if obj is None:
        return [], False
    required, media = [], None                   # structure edges must exist; a leaf's media may not
    if obj.get("ytype") == LIST_YTYPE:
        required = [it["kuri"] for it in obj.get("items", []) if it.get("kuri")]
    else:
        vtree = _vcs_tree_kuri(obj)
        if vtree:
            required.append(vtree)
        try:
            ls = leaf_source(obj)
        except ValueError:
            ls = None
        media = ls[1] if ls else None
    kids = []
    for k in required:
        if known_complete(src.own_ns, k) or known_own(src.own_ns, k):   # held under the channel's own key:
            kids.append((k, src.own_ns))               # no probe needed (a wide folder costs no HEADs)
            continue
        ns = src.locate(k)
        if ns is None:
            raise ContentMissing(f"the source holds no {k}, a child of {blake3_kuri(data)}")
        kids.append((k, ns))
    unreadable = False
    if media:
        ns = src.own_ns if known_own(src.own_ns, media) else src.locate(media)
        if ns is None:
            if ls[0] == src.book_uuid:
                raise ContentMissing(f"this book's own media {media} (of leaf {blake3_kuri(data)}) is "
                                     f"missing from the source; refusing to call the leaf tapped")
            unreadable = True                     # a shortcut: those bytes belong to another book
        else:
            kids.append((media, ns))
    return kids, unreadable


class _SourceStore:
    """A tap `Source` as the read side of `completeness.check_complete`: records and manifests are read from
    the cloud the tap copied from, by address, wherever the channel would read them."""

    def __init__(self, source: Source, read: Optional[Callable[[Source, str, str], bytes]] = None,
                 on_series: Optional[Callable[[str, str], bool]] = None):
        self.source, self._read, self._on_series = source, read, on_series

    def get(self, kuri: str) -> bytes:
        from .store import ContentMissing
        # the nearest copy first: a blob on the volume just written needs no request to the cloud
        if self._read is not None and self._on_series is not None:
            for ns in self.source.namespaces:
                if self._on_series(ns, kuri):
                    return self._read(self.source, ns, kuri)
        ns = self.source.locate(kuri)
        if ns is None:
            raise ContentMissing(f"unknown kuri {kuri}")
        return self.source.read(ns, kuri)


def verify_files(ch: ChannelTap, index: SeriesIndex,
                 read: Optional[Callable[[Source, str, str], bytes]] = None) -> dict:
    """The post-tap completeness check for one channel (docs/flat-commit-fee-plan.md 3b): every file the
    channel's records name — each object, each declared manifest and its chunks, each attested address — is
    on the SERIES (the index, so the disks need not be mounted). Returns the tap record's `fixity.files` row."""
    if ch.key is None:
        return {"channel": ch.channel, "checked": False,
                "reason": "no book key: the records could not be opened, so files were not checked"}
    from .completeness import check_complete
    from .navigate import walk_leaves

    store = _SourceStore(ch.source, read, index.has)

    def on_series(kuri: str) -> bool:
        return any(index.has(ns, kuri) for ns in ch.source.namespaces)
    try:
        rep = check_complete(store, on_series, walk_leaves(store, ch.to_root), key=ch.key, channel_id=ch.channel,
                             book_uuid=ch.source.book_uuid, attested=ch.attested)
    except Exception as e:  # noqa: BLE001 — a read that failed: NOT complete, said so; the copy itself stands
        return {"channel": ch.channel, "checked": True, "complete": False, "records": 0, "files": 0,
                "chunked": 0, "objects": 0, "missing": 0, "problems": 1, "attested": ch.attested is not None,
                "first": f"the check could not read the book ({type(e).__name__}: {str(e)[:200]})"}
    row = {"channel": ch.channel, "checked": True, "complete": rep.complete, "records": rep.records,
           "files": rep.files, "chunked": rep.chunked, "objects": rep.objects, "missing": len(rep.missing),
           "problems": len(rep.problems), "attested": ch.attested is not None}
    if rep.missing:
        m = rep.missing[0]
        row["first"] = f"{m.what} {m.kuri}" + (f" of {m.record}" if m.record else "")
    elif rep.problems:
        row["first"] = rep.problems[0][:300]
    return row


def run_tap(series_id: str, tap_seq: int, channels: Sequence[ChannelTap], *, index: SeriesIndex,
            volume: Volume, next_volume: Callable[[Volume], Optional[Volume]] = lambda v: None,
            host: Optional[str] = None, flush: Callable[[str], None] = flush_volume,
            checkpoint_blobs: int = CHECKPOINT_BLOBS, checkpoint_bytes: int = CHECKPOINT_BYTES,
            started_at: Optional[str] = None, blocks: Optional[BlocksTap] = None,
            progress: Optional[Callable[[str, dict], None]] = None,
            throttle: Optional[Callable[[], None]] = None,
            manifests_filed: bool = True, manifests_note: Optional[str] = None) -> TapResult:
    """Tap `channels` onto the series, starting on `volume`. Returns the tap record (`complete`, or
    `partial` when it stopped on `NeedVolume` — then connect the next volume and call again with the SAME
    `tap_seq`; it resumes with its whole history) plus the manifests to file. Any other error propagates
    after the lock is released; whatever was checkpointed stays valid and a re-run continues.

    A `complete` record carries fixity on every channel root: each root is on the series, indexed only
    after it was re-read from the disk, and by the post-order rule nothing was indexed before everything
    under it.

    The channel rows' `blobs` / `bytes` count what THIS run put on the series. After a resume, work done
    by the interrupted runs is not counted again, so those totals can be low; the manifests (built from
    the index) are the full account of what the tap wrote.

    `manifests_filed=False` + `manifests_note` go into the COMPLETE record only (`tapping.build_tap`): the
    tap says, on the volume and in the staged record, that its manifests are deliberately not filed."""
    s = _Session(series_id, tap_seq, index=index, next_volume=next_volume, flush=flush,
                 checkpoint_blobs=checkpoint_blobs, checkpoint_bytes=checkpoint_bytes, progress=progress,
                 throttle=throttle)
    if throttle is not None and hasattr(throttle, "before_wait"):
        # before a long memory pause, make everything written so far durable (flush + re-hash + journal +
        # index): a disk pulled during the pause then loses nothing
        throttle.before_wait = s.checkpoint_if_open
    started = started_at or _now()
    rows, verified, block_rec = [], [], None
    try:
        s.enter(volume)
        try:
            for i, ch in enumerate(channels, 1):
                s.emit("channel", channel=ch.channel, index=i, count=len(channels))
                blobs, nbytes = s.copy_channel(ch)
                rows.append({"channel": ch.channel, "from_root": ch.from_root, "to_root": ch.to_root,
                             "blobs": blobs, "bytes": nbytes})
            s.checkpoint()
            if blocks is not None:
                s.emit("phase", phase="blocks")
                block_rec = s.copy_blocks(blocks)
        except NeedVolume:
            s.result.record = t.build_tap(
                series_id, tap_seq, host=host or socket.gethostname(), started_at=started, status="partial",
                volumes=s.volumes, sealed_volumes=s.sealed, channels=rows, manifests=s.manifest_rows())
            return s.result                             # nothing more is written on the sealed volume
        s.emit("phase", phase="verify")
        for ch in channels:
            ns = ch.source.locate(ch.to_root)
            if ns is None or not index.has(ns, ch.to_root):
                raise TapError(f"channel {ch.channel}: root {ch.to_root} is not on the series after the tap")
            verified.append(ch.to_root)
        s.emit("phase", phase="completeness")
        files = [verify_files(ch, index, s._read) for ch in channels]
        if not channels and block_rec is None:
            raise TapError("nothing to tap: no channels and no new block ranges")
        fin = _now()
        s.write_manifests(s.vol)
        # THE COPY IS COMPLETE; WHETHER EVERY FILE IS ON THE SERIES IS RECORDED BESIDE IT, per channel. A gap a
        # re-run cannot fill (a chunk missing in the cloud itself) must not stall every later tap of the series,
        # so the tap still completes and the frontier moves; a channel whose file check failed, or did not run,
        # is what a release may NOT cite (`tapping.files_verified`), until a later tap's check passes.
        s.result.record = t.build_tap(
            series_id, tap_seq, host=host or socket.gethostname(), started_at=started, finished_at=fin,
            status="complete", volumes=s.volumes, sealed_volumes=s.sealed, channels=rows,
            manifests=s.manifest_rows(), fixity={"verified_roots": verified, "at": fin, "files": files},
            blocks=block_rec, manifests_filed=manifests_filed, manifests_note=manifests_note)
        _write_atomic(os.path.join(_taps_dir(s.vol.mount), f"{s.tid}.yobj"),
                      json.dumps(s.result.record, indent=2, sort_keys=True).encode("utf-8"))
        s.flush(s.vol.mount)
        return s.result
    finally:
        if throttle is not None and getattr(throttle, "before_wait", None) == s.checkpoint_if_open:
            throttle.before_wait = None                  # a dead session's checkpoint never runs again
        s.leave()
