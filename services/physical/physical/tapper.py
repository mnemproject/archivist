"""Chain tapping, T6 — the tapper: recognise a connected disk, work out what changed since the series was
last tapped, run the tap, and stage the record (docs/chain-tapping-plan.md §4.4, §5, D6, D7).

It glues the pieces already built:
  shelf (T2)       chain config, the volume marker, staging
  tap_engine (T3)  the post-order copy, the series index, resume, rollover
  blocks (T5)      finalized block ranges from the archive node's `blocks/ranges/`

WHAT IT READS. The chain over JSON-RPC (keyless: `mnembook.client.connect` with no approver): genesis,
the finalized head, every channel's root at that head, every book's channel. The content bytes from GCS,
read-only, at exactly the layout `ops/_content_plane_gcs.store_for_book` / `public_store` use
(`<prefix><book>/…`, `<prefix>public/…`). Block ranges from the chain's artifacts bucket.

A chain whose node RPC is private (a mnem.com tenant such as tenant-a: in-VPC only) is reached through a
short-lived tunnel the person opens, e.g.
    gcloud compute ssh mnem-node --project <tenant-project> --tunnel-through-iap -- -N -L 9944:localhost:9944
and `--rpc ws://127.0.0.1:9944`. Nothing here opens tunnels or holds keys.

WHAT IT WRITES. Onto the disk: the tap (engine). On this machine: the series index
(`<shelf>/index/<series>.sqlite`) and the STAGED tap record + manifests under `<shelf>/staged/`, at the
paths they take in the inventory book. Filing them is a chain write: it waits for the custodian's word
(D7), and is not done here.

THE FRONTIER is derived, never stored: the latest staged COMPLETE tap of the series gives each channel's
last root and the last block height. An unfinished tap (a journal on the disk, a staged progress note,
or index state that wrote blobs) is resumed under its own tap id before any new one starts, and a new
tap's id is past every id this machine can see. A complete record found on the disk but not staged is
staged first.

ONE SHELF PER SERIES, FOR NOW. The frontier and tap ids come from THIS shelf's staged records (and the
disks). Until filing into the inventory book exists and the tapper reads the frontier back from it,
tap each series from one machine (or share its `$MNEM_SHELF_DIR`), and keep staged records after
filing.
"""
from __future__ import annotations

import glob
import json
import os
import subprocess
import sys
from dataclasses import dataclass, field
from typing import Any, Callable, Optional, Protocol, Sequence

from content import tap_engine as te
from content import tapping as t
from content.store import PUBLIC_NAMESPACE

from . import shelf as sh
from . import tap_frontier
from .shelf import ShelfError
from .tap_frontier import Frontier  # noqa: F401 — re-exported; callers import it from here

ACCESS_FILE = "access.json"


# ── per-chain access (mutable, secret-free) ──────────────────────────────────────────────────────────

@dataclass(frozen=True)
class ChainAccess:
    rpc: str = ""                 # ws://… (or a tunnel's ws://127.0.0.1:9944)
    store_ref: str = ""           # gs://<content bucket>[/<prefix>] — as build_stack / store_for_book use
    artifacts_bucket: str = ""    # the bucket whose blocks/ranges/ the archive node writes


def load_access(code: str, root: Optional[str] = None) -> ChainAccess:
    p = os.path.join(root or sh.shelf_dir(), ACCESS_FILE)
    if not os.path.exists(p):
        return ChainAccess()
    with open(p, encoding="utf-8") as f:
        return ChainAccess(**(json.load(f).get(code) or {}))


def set_access(code: str, root: Optional[str] = None, **fields) -> ChainAccess:
    """Set where a chain is read from. No secrets go here: credentials come from the machine's own
    gcloud login (read-only use), RPC needs none."""
    if code not in sh.load_chains(root):
        raise ShelfError(f"chain {code} is not configured")
    p = os.path.join(root or sh.shelf_dir(), ACCESS_FILE)
    allr = {}
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            allr = json.load(f)
    row = {**(allr.get(code) or {}), **{k: v for k, v in fields.items() if v is not None}}
    if row.get("store_ref") and not (row["store_ref"].startswith("gs://") or os.path.isabs(row["store_ref"])):
        raise ShelfError("store_ref must be gs://bucket[/prefix] (or an absolute local dir, for tests)")
    allr[code] = row
    sh._write_json(p, allr)
    return ChainAccess(**row)


# ── the chain, read keylessly ────────────────────────────────────────────────────────────────────────

class ChainView(Protocol):
    def genesis_hash(self) -> str: ...
    def finalized_head(self) -> tuple[int, str]: ...
    def channel_roots_snapshot(self, *, block_hash: Optional[str] = None) -> dict: ...
    def total_channels(self) -> int: ...               # the chain's TotalChannels: the tap's authority
    def books_snapshot(self, *, block_hash: Optional[str] = None) -> dict: ...
    def block_hash_of(self, block_number: int) -> str: ...


def rpc_view(rpc: str) -> ChainView:
    """A keyless `MnembookClient` (no approver: any write raises). The reads the tapper needs."""
    from mnembook.client import connect  # noqa: PLC0415
    return connect(rpc)


# ── sources (read-only) ──────────────────────────────────────────────────────────────────────────────

def _parse_store_ref(store_ref: str) -> tuple[str, str]:
    """`gs://bucket[/prefix]` → (bucket, prefix ending in '/' or ''). The same normalisation as
    `ops/_content_plane_gcs.parse_store_ref` (a reader that drifts from the writer sees empty trees)."""
    bucket, _, prefix = store_ref[len("gs://"):].partition("/")
    if not bucket:
        raise ShelfError(f"store_ref names no bucket: {store_ref!r}")
    return bucket, (prefix if not prefix or prefix.endswith("/") else prefix + "/")


def storage_folders(store_ref: str) -> Callable[[], list]:
    """The top-level folders of a content store (`gs://bucket[/prefix]` or a local dir) — what the plan compares
    with the chain's book bindings to name what it deliberately does not tap."""
    def folders() -> list:
        if store_ref.startswith("gs://"):
            from google.cloud import storage  # noqa: PLC0415
            bucket, prefix = _parse_store_ref(store_ref)
            out: set = set()
            for page in storage.Client().list_blobs(bucket, prefix=prefix, delimiter="/").pages:
                out |= {p[len(prefix):].rstrip("/") for p in page.prefixes}
            return sorted(out)
        base = os.path.abspath(store_ref)
        return sorted(d for d in os.listdir(base) if os.path.isdir(os.path.join(base, d)))
    return folders


def source_factory(store_ref: str, *, client: Any = None) -> Callable[[str], te.Source]:
    """`book_uuid → tap_engine.Source` over the chain's content store. The disk namespaces are the GCS
    keys under the bucket: `<bucket>/<prefix><book>/` and `<bucket>/<prefix>public/`. Each source LISTS
    its own namespace, so a tap mirrors the book's whole GCS prefix (the tapping identity needs
    `storage.objects.list` on the bucket as well as read)."""
    from content.store import LocalDirBackend  # noqa: PLC0415
    if store_ref.startswith("gs://"):
        from content.cloud_store import CloudObjectStoreBackend, GcsObjectStoreClient  # noqa: PLC0415
        bucket, prefix = _parse_store_ref(store_ref)
        gcs = client or GcsObjectStoreClient(bucket)
        shared = CloudObjectStoreBackend(gcs, prefix=f"{prefix}{PUBLIC_NAMESPACE}/")
        shared_ns = f"{bucket}/{prefix}{PUBLIC_NAMESPACE}/"

        def make(book: str) -> te.Source:
            own = f"{prefix}{book}/"
            return te.Source(CloudObjectStoreBackend(gcs, prefix=own), f"{bucket}/{own}", shared, shared_ns,
                             book_uuid=book, listing=lambda: (
                                 te.kuris_with_sizes(gcs.list_object_sizes(own), own)
                                 if hasattr(gcs, "list_object_sizes")
                                 else te.kuris_under(gcs.list_objects(own), own)))
        return make
    base = os.path.abspath(store_ref)                  # a local content dir (tests, dry runs)
    name = os.path.basename(base.rstrip("/")) or "local"
    shared_local = LocalDirBackend(os.path.join(base, PUBLIC_NAMESPACE))

    def make_local(book: str) -> te.Source:
        root = os.path.join(base, book)

        def listing() -> list:
            keys = [os.path.relpath(os.path.join(d, f), root).replace(os.sep, "/")
                    for d, _, fs in os.walk(root) for f in fs]
            return te.kuris_under(keys, "")
        return te.Source(LocalDirBackend(root), f"{name}/{book}/", shared_local,
                         f"{name}/{PUBLIC_NAMESPACE}/", book_uuid=book, listing=listing)
    return make_local


class GcsRanges:
    """The archive node's `blocks/ranges/` in the artifacts bucket, as a `BlocksTap.source`."""
    PREFIX = "blocks/ranges/"

    def __init__(self, bucket: str, *, client: Any = None):
        if client is None:
            from content.cloud_store import GcsObjectStoreClient  # noqa: PLC0415
            client = GcsObjectStoreClient(bucket)
        self.client = client

    def list(self) -> list:
        return self.client.list_objects(self.PREFIX)

    def read(self, name: str) -> bytes:
        return self.client.get_object(name)


# ── the frontier, from staged complete taps ──────────────────────────────────────────────────────────

def staged_taps(sid: str, root: Optional[str] = None) -> list[dict]:
    d = os.path.dirname(sh.staged_path(t.tap_path(t.tap_id(*t.parse_series_id(sid), 1)), root))
    out = []
    for p in sorted(glob.glob(os.path.join(d, "*.yobj"))):
        with open(p, encoding="utf-8") as f:
            out.append(json.load(f))
    return out


def stage_disk_states(sid: str, root: Optional[str] = None, *, volumes: Optional[Sequence[str]] = None,
                      warnings: Optional[list] = None) -> list[str]:
    """Re-stage each volume record of series `sid` (or just `volumes`) with how it filled and which books are on
    it, worked out from the series' staged tap records (`content.tapping.disk_state`). Returns the paths that
    changed. A volume with no staged record is skipped with a warning; nothing here signs or files anything."""
    taps = staged_taps(sid, root)
    changed = []
    for vid in volumes if volumes is not None else sh.staged_volume_ids(sid, root):
        path = t.volume_path(vid)
        rec = sh.read_staged(path, root)
        if rec is None:
            if warnings is not None:
                warnings.append(f"{vid}: no volume record is staged on this machine, so its taps were not added to it")
            continue
        p = sh.restage_volume(path, t.with_disk_state(rec, t.disk_state(vid, taps)), root)
        if p:
            changed.append(p)
    return changed


def _taps_dir(sid: str, root: Optional[str] = None) -> str:
    return os.path.dirname(sh.staged_path(t.tap_path(t.tap_id(*t.parse_series_id(sid), 1)), root))


def staged_progress(sid: str, root: Optional[str] = None) -> dict:
    out = {}
    for p in sorted(glob.glob(os.path.join(_taps_dir(sid, root), "*.progress.json"))):
        with open(p, encoding="utf-8") as f:
            note = json.load(f)
        out[note["tap_id"]] = note
    return out


def series_frontier(sid: str, root: Optional[str] = None) -> Frontier:
    return tap_frontier.fold(staged_taps(sid, root), staged_progress(sid, root))


def index_path(sid: str, root: Optional[str] = None) -> str:
    return os.path.join(root or sh.shelf_dir(), "index", f"{sid}.sqlite")


def open_index(sid: str, root: Optional[str] = None) -> te.SeriesIndex:
    """The series index; rebuilt from the staged manifests when it is new or was deleted."""
    path = index_path(sid, root)
    fresh = not os.path.exists(path)
    idx = te.SeriesIndex(path, sid)
    if fresh:
        mdir = os.path.dirname(os.path.dirname(sh.staged_path(
            t.manifest_path(t.tap_id(*t.parse_series_id(sid), 1), t.volume_id(*t.parse_series_id(sid), 1), "x/"),
            root)))
        for p in sorted(glob.glob(os.path.join(mdir, "T*-V*", "*.bin"))):
            if p.endswith(".open.bin"):
                continue
            vseq = int(os.path.basename(os.path.dirname(p)).split("-V")[1])
            open_p = p[:-4] + ".open.bin"
            with open(p, "rb") as f:
                man = f.read()
            opened = open(open_p, "rb").read() if os.path.exists(open_p) else None
            idx.add_manifest(vseq, te.ns_from_file(os.path.basename(p)[:-4]), man, opened)
    return idx


def _disk_tap_ids(mount: str, sid: str) -> set:
    d = os.path.join(mount, "taps")
    ids = set()
    for name in os.listdir(d) if os.path.isdir(d) else ():
        tid = name.split(".", 1)[0]
        try:
            code, sseq, _ = t.parse_tap_id(tid)
        except ValueError:
            continue
        if t.series_id(code, sseq) == sid:
            ids.add(tid)
    return ids


def choose_tap_seq(sid: str, mount: str, index: te.SeriesIndex, frontier: Frontier) -> tuple[int, bool]:
    """(tap seq, resuming?). A tap with REAL progress and no staged complete record is resumed under its
    own id: an unfinished journal on this disk, a staged progress note (a partial tap, any machine that
    shares this shelf), or index state that wrote blobs. Otherwise the next seq after EVERY tap id this
    machine can see (staged, on the disk, in the index), so an id is never reused."""
    pending = {x for x in te._unfinished_taps(mount) if x.startswith(sid + "-T")}
    pending |= set(frontier.progress)
    for (tid,) in index.db.execute("SELECT tid FROM tap_state"):
        if tid.startswith(sid + "-T") and tid not in frontier.complete and \
                index.db.execute("SELECT 1 FROM tap_blob WHERE tid=? LIMIT 1", (tid,)).fetchone():
            pending.add(tid)
    pending -= frontier.complete
    if pending:
        return min(t.parse_tap_id(x)[2] for x in pending), True
    seen = set(frontier.complete) | _disk_tap_ids(mount, sid)
    seen |= {r[0] for r in index.db.execute("SELECT tid FROM tap_state") if r[0].startswith(sid + "-T")}
    last = max([frontier.last_seq] + [t.parse_tap_id(x)[2] for x in seen])
    return last + 1, False


def adopt_disk_records(mount: str, sid: str, root: Optional[str] = None) -> list:
    """Stage any COMPLETE tap record found on this disk that this shelf has not staged (a tap that
    finished but whose staging was interrupted, or ran on another machine), with that volume's
    manifests for it. Records are the disk's own cleartext copies; nothing is signed or filed."""
    staged = []
    d = os.path.join(mount, "taps")
    for p in sorted(glob.glob(os.path.join(d, f"{sid}-T*.yobj"))):
        with open(p, encoding="utf-8") as f:
            rec = json.load(f)
        if rec.get("status") != "complete" or sh.read_staged(t.tap_path(rec["tap_id"]), root):
            continue
        marker = sh.read_marker(mount)
        for row in rec.get("manifests") or ():
            if row["volume"] != marker["volume_id"]:
                continue
            src = os.path.join(mount, "manifests", f"T{rec['tap_seq']:04d}", te.ns_file(row["namespace"]) + ".bin")
            if os.path.exists(src):
                dest = sh.staged_path(t.manifest_path(rec["tap_id"], row["volume"], row["namespace"]), root)
                with open(src, "rb") as a:
                    sh.atomic_write_bytes(dest, a.read(), mode=0o644)
                if os.path.exists(src[:-4] + ".open.bin"):
                    with open(src[:-4] + ".open.bin", "rb") as a:
                        sh.atomic_write_bytes(dest[:-4] + ".open.bin", a.read(), mode=0o644)
        staged.append(sh.stage_record(t.tap_path(rec["tap_id"]), rec, root))
    return staged


# ── blob locations (the tapping book) ────────────────────────────────────────────────────────────────

def unfiled_manifests_note(sid: str, tid: str) -> str:
    """The default `manifests_note` of a tap whose manifests are deliberately not filed (chain sleep's
    final tap): where they are instead."""
    return (f"{tid}'s manifests were deliberately NOT filed in the tapping book (a final tap: filing them "
            f"would be a write after the chain's final block). They are on the tap's volumes under manifests/ "
            f"and staged on the tapping machine under {sh.STAGED_DIR}/storage/manifests/{sid}/.")


LOCATIONS_DIR = "staged-locations"


def locations_staged_path(chain_code: str, path: str, root: Optional[str] = None) -> str:
    """A file staged for chain `chain_code`'s TAPPING book (a separate book from the inventory)."""
    return os.path.join(root or sh.shelf_dir(), LOCATIONS_DIR, chain_code, path.lstrip("/"))


def series_manifest_files(sid: str, root: Optional[str] = None) -> list[str]:
    mdir = os.path.join(root or sh.shelf_dir(), sh.STAGED_DIR, "storage", "manifests", sid)
    return sorted(p for p in glob.glob(os.path.join(mdir, "T*-V*", "*.bin")) if not p.endswith(".open.bin"))


def stage_locations(sid: str, root: Optional[str] = None, *, manifests: Optional[Sequence[str]] = None,
                    warnings: Optional[list] = None) -> list[str]:
    """Stage the manifests of series `sid` for the chain's TAPPING book, each at its blobs' own namespace
    (`tapping.location_manifest_path`): the manifest IS the location record (§4.3c, 2026-11-16 — a tap
    files one small file per volume and book, not a shard per blob prefix). `manifests`: the files to stage
    (a tap stages only its own; default: every staged manifest of the series, the backfill).

    Manifests are immutable per (tap, volume, book), so staging is a copy: a file already staged with the
    same bytes is skipped. Never stops on one bad file: an unreadable manifest is skipped and noted in
    `warnings`. A `.open.bin` is a subset of its `<ns>.bin` and is not staged. Returns the new files."""
    code, sseq = t.parse_series_id(sid)
    warnings = warnings if warnings is not None else []
    files = series_manifest_files(sid, root) if manifests is None else [
        m for m in manifests if not m.endswith(".open.bin")]
    changed = []
    for p in files:
        try:
            tpart, vpart = os.path.basename(os.path.dirname(p)).split("-V", 1)
            tid, vid = t.tap_id(code, sseq, int(tpart[1:])), t.volume_id(code, sseq, int(vpart))
            ns = te.ns_from_file(os.path.basename(p)[:-4])
            with open(p, "rb") as f:
                data = f.read()
            t.decode_manifest(data)
            dest = locations_staged_path(code, t.location_manifest_path(ns, tid, vid), root)
        except (ValueError, IndexError, OSError) as e:
            warnings.append(f"locations: skipped manifest {p}: {e}")
            continue
        if os.path.exists(dest):
            with open(dest, "rb") as f:
                if f.read() == data:
                    continue
        sh.atomic_write_bytes(dest, data, mode=0o644)
        changed.append(dest)
    return changed


# ── the plan ─────────────────────────────────────────────────────────────────────────────────────────

@dataclass
class TapPlan:
    chain: sh.ChainConfig
    marker: dict
    series_id: str
    tap_seq: int
    resuming: bool
    finalized: tuple
    channels: list = field(default_factory=list)      # te.ChannelTap to copy
    unchanged: list = field(default_factory=list)     # channel ids already at their root
    skipped: list = field(default_factory=list)       # (channel, why)
    blocks: Optional[te.BlocksTap] = None
    notes: list = field(default_factory=list)
    on_chain: int = 0                                 # TotalChannels, read from the chain
    rootless: list = field(default_factory=list)      # channel ids with no anchored root (and an empty book)

    def coverage(self) -> str:
        """The chain's channel count and where every channel went — so nothing is ever left out silently."""
        loud = [c for c, why in self.skipped if why.startswith("no root")]
        without = len(self.rootless) + len(loud)
        return (f"channels on chain: {self.on_chain} · with a root: {self.on_chain - without} · without: {without}"
                f"  →  tapped {len(self.channels)} · unchanged {len(self.unchanged)} · skipped "
                f"{len(self.skipped) + len(self.rootless)}")

    def describe(self) -> str:
        tid = t.tap_id(*t.parse_series_id(self.series_id), self.tap_seq)
        lines = [f"{self.marker['volume_id']} ({self.chain.name}, series {self.series_id}) — "
                 f"{'resume ' if self.resuming else ''}tap {tid} at finalized #{self.finalized[0]}",
                 f"  {self.coverage()}"]
        for c in self.channels:
            how = ("new" if not c.from_root else "remirror (root unchanged)" if c.from_root == c.to_root
                   else "moved")
            lines.append(f"  ch{c.channel}: {how} → {c.to_root[:22]}…")
        if self.unchanged:
            lines.append(f"  unchanged: {', '.join(f'ch{c}' for c in self.unchanged)}")
        for c, why in self.skipped:
            lines.append(f"  skipped ch{c}: {why}")
        if self.rootless:
            lines.append(f"  no root yet (empty: nothing anchored, nothing in its book): "
                         f"{', '.join(f'ch{c}' for c in self.rootless)}")
        if self.blocks is not None:
            lines.append(f"  blocks: ranges after #{self.blocks.after}")
        lines += [f"  note: {n}" for n in self.notes]
        if not self.channels and self.blocks is None:
            lines.append("  nothing to tap")
        return "\n".join(lines)


def stale_lock_hint(mount: str, marker: dict) -> Optional[str]:
    lock = os.path.join(mount, "taps", te.LOCK_NAME)
    if not os.path.exists(lock):
        return None
    if marker.get("filesystem") == "exfat":
        return (f"{lock} is left from a tap that did not finish cleanly. exFAT has no journal: unmount the "
                f"volume and check it first (macOS `fsck_exfat -n /dev/<disk>`, Linux `fsck.exfat -n "
                f"/dev/mapper/<volume>`, Windows `chkdsk <letter>:`); if it is clean and no tap is running, "
                f"delete the lock and run again (the tap resumes)")
    return f"{lock} is left from a tap that did not finish; if no tap is running, delete it and run again"


def _objects_in(make_source: Callable[[str], te.Source], book: str) -> int:
    """How many objects a book holds in storage (its own namespace), 0 when it has no listing."""
    try:
        src = make_source(book)
        return sum(1 for _ in src.listing()) if src.listing is not None else 0
    except Exception:  # noqa: BLE001 — unknown counts as 0 here; the reason line says "empty" only if 0
        return 0


@dataclass
class Unheld:
    """What the content store listed that a series does not hold, and the channels no tap copies. `objects`:
    {channel, or None for the shared public folder: {(namespace, kuri)}}. `odd`: {channel: how many objects of its book
    are not content blobs, which no tap copies}. `channels`: [(channel, why)]. `folders`: those of no channel's book."""
    objects: dict = field(default_factory=dict)
    odd: dict = field(default_factory=dict)
    channels: list = field(default_factory=list)
    folders: list = field(default_factory=list)
    #: {channel: how many objects are in the book of a channel with no root yet}: a tap follows roots, so it takes none
    rootless: dict = field(default_factory=dict)

    def recheck(self, index: te.SeriesIndex) -> "Unheld":
        """The same listing against the series as it is now."""
        left = {c: {x for x in got if not index.has(*x)} for c, got in self.objects.items()}
        self.objects = {c: got for c, got in left.items() if got}
        return self


def unheld(store_ref: str, *, view: ChainView, sizes: Callable[[str], Iterable[tuple]], index: te.SeriesIndex) -> Unheld:
    """Compare the WHOLE content store with a series, object by object, without a key: a sealed object that no keyless walk
    reaches (a chunk of a large file) is in the listing like any other. The index holds an object only once its bytes were
    read back from the disk and hashed to its name, so holding the name is holding the bytes. `sizes("bucket/prefix")`
    yields (object key, size)."""
    height, fin_hash = view.finalized_head()
    roots = view.channel_roots_snapshot(block_hash=fin_hash)
    books = {book: cid for book, cid in view.books_snapshot(block_hash=fin_hash).items()}
    bound, out = set(books.values()), Unheld()
    for cid in sorted(roots):
        if (roots[cid] or {}).get("root") and cid not in bound:
            out.channels.append((cid, "it has records on the chain, and no book to copy them from"))
    total = getattr(view, "total_channels", None)
    for cid in range(max(roots, default=0) + 1, int(total() if callable(total) else 0) + 1):
        out.channels.append((cid, f"it was made after block {height}"))
    if store_ref.startswith("gs://"):
        bucket, prefix = _parse_store_ref(store_ref)
    else:
        bucket, prefix = os.path.basename(os.path.abspath(store_ref)), ""
    folders = set()
    for key, _size in sizes(f"{bucket}/{prefix}"):
        folder, slash, _rest = key[len(prefix):].partition("/")
        cid = books.get(folder)
        if not slash or (cid is None and folder != PUBLIC_NAMESPACE):
            folders.add(folder)
            continue
        own = f"{prefix}{folder}/"
        blob = te.kuris_under([key], own)
        if not blob:
            if not key.endswith("/"):                      # a folder's own marker holds nothing
                out.odd[cid] = out.odd.get(cid, 0) + 1
        elif index.has(f"{bucket}/{own}", blob[0]):
            continue
        elif cid is not None and not (roots.get(cid) or {}).get("root"):
            out.rootless[cid] = out.rootless.get(cid, 0) + 1
        else:
            out.objects.setdefault(cid, set()).add((f"{bucket}/{own}", blob[0]))
    out.folders = sorted(folders)
    return out


def plan_tap(mount: str, *, view: ChainView, make_source: Callable[[str], te.Source],
             ranges: Any = None, index: te.SeriesIndex, root: Optional[str] = None,
             remirror: bool = False,
             storage_folders: Optional[Callable[[], Iterable[str]]] = None,
             key_for: Optional[Callable[[str], Optional[bytes]]] = None,
             attested_for: Optional[Callable[[int], Optional[list]]] = None) -> TapPlan:
    """Everything up to (not including) writing: which disk, which chain, which tap, which channels
    moved since the frontier, which block ranges are new. Read-only.

    A moved channel's tap mirrors its book's GCS prefix (new objects arrive with a root move). With
    `remirror`, channels whose root has NOT moved are mirrored too: a catch-up for a series tapped
    before mirroring existed, or after objects reached GCS without a root move. Resuming an unfinished
    tap always remirrors, so a remirror that was interrupted finishes without the flag."""
    marker, chain = sh.recognise(mount, root)
    hint = stale_lock_hint(mount, marker)
    if hint:
        raise ShelfError(hint)
    sid = marker["series_id"]
    sealer = te.Volume(mount, free_bytes=lambda: 0, reserve_bytes=0).sealed_by()
    if sealer:
        raise ShelfError(f"{marker['volume_id']} was sealed by {sealer}; connect the series' next volume")
    genesis = view.genesis_hash()
    if genesis != chain.genesis:
        raise ShelfError(f"the RPC serves genesis {genesis}, not {chain.name} ({chain.genesis}); wrong endpoint?")
    series = sh.read_staged(t.series_path(sid), root)
    if not series:
        raise ShelfError(f"this shelf has no record of series {sid} (registered elsewhere?); copy its staged "
                         f"series record here first — its scope decides which channels are tapped")
    scope = series.get("scope", "all")
    adopted = adopt_disk_records(mount, sid, root)
    fr = series_frontier(sid, root)
    seq, resuming = choose_tap_seq(sid, mount, index, fr)
    remirror = remirror or resuming        # an interrupted tap may have been a remirror: finish it as one
    height, fin_hash = view.finalized_head()
    roots = view.channel_roots_snapshot(block_hash=fin_hash)
    books = {cid: book for book, cid in view.books_snapshot(block_hash=fin_hash).items()}
    plan = TapPlan(chain=chain, marker=marker, series_id=sid, tap_seq=seq, resuming=resuming,
                   finalized=(height, fin_hash))
    if adopted:
        plan.notes.append(f"staged {len(adopted)} complete tap record(s) found on the disk")
        warn: list = []
        try:
            n = len(stage_locations(sid, root, warnings=warn))
            plan.notes.append(f"staged {n} location manifest(s) for the adopted tap(s)")
        except Exception as e:                       # noqa: BLE001
            warn.append(f"blob locations were not staged ({e}); run `ops/shelf.py locations {sid}`")
        plan.notes += warn
    # THE CHAIN'S CHANNEL COUNT IS THE AUTHORITY: every channel 1..TotalChannels is tapped, unchanged, or
    # skipped WITH A REASON. The roots snapshot decodes tolerantly (an undecodable entry reads as "no root"),
    # so a missing or rootless channel is never taken on trust.
    total = getattr(view, "total_channels", None)
    if callable(total):
        plan.on_chain = int(total())
        ids = set(range(1, plan.on_chain + 1))
    else:                                              # a view without the count: account for what it lists
        plan.on_chain, ids = len(roots), set(roots)
        plan.notes.append("the chain view gives no channel count; accounted for the channels it lists")
    gaps = sorted(c for c in ids - set(roots) if c <= max(roots, default=0))
    if gaps:
        raise ShelfError(f"the chain has {plan.on_chain} channels but the finalized snapshot is missing "
                         f"{', '.join(f'ch{c}' for c in gaps)}; refusing to tap an incomplete view of the chain")
    newer = sorted(ids - set(roots))
    if newer:
        plan.notes.append(f"{', '.join(f'ch{c}' for c in newer)} created after finalized #{height}: "
                          "the next tap takes them")
        plan.on_chain -= len(newer)
    for cid in sorted(c for c in roots if c in ids):
        root_kuri = (roots[cid] or {}).get("root")
        if not root_kuri:
            book = books.get(cid)
            if not book:
                plan.skipped.append((cid, "no root and no book bound to this channel"))
                continue
            n = _objects_in(make_source, book)
            if n:
                plan.skipped.append((cid, f"no root on chain, but its book {book} holds {n} object(s) in "
                                          "storage — not anchored, so not tapped; check this channel"))
            else:
                plan.rootless.append(cid)
            continue
        if scope != "all" and cid not in scope:
            plan.skipped.append((cid, "outside the series scope"))
            continue
        book = books.get(cid)
        if not book:
            plan.skipped.append((cid, "no book is bound to this channel"))
            continue
        if fr.roots.get(cid) == root_kuri and not remirror:
            plan.unchanged.append(cid)
            continue
        # the post-tap verification opens the channel's records with its book key (docs/flat-commit-fee-plan.md
        # 3b); `key_for` comes from the custodian's keyring, `attested_for` from the chain's list
        plan.channels.append(te.ChannelTap(channel=cid, to_root=root_kuri, from_root=fr.roots.get(cid),
                                           source=make_source(book),
                                           key=key_for(book) if key_for else None,
                                           attested=attested_for(cid) if attested_for else None))
    # The tap copies CHANNEL ROOTS only (the operator, 2026-11-16). Say plainly what else sits in the store and is
    # deliberately not tapped (app-session scratch, service state, orphans), so nothing is left out silently.
    if storage_folders is not None:
        try:
            bound = set(books.values()) | {PUBLIC_NAMESPACE}
            stray = sorted(f for f in storage_folders() if f not in bound)
        except Exception as e:  # noqa: BLE001 — the note is information; the plan does not depend on it
            plan.notes.append(f"could not list the store's folders ({type(e).__name__})")
        else:
            if stray:
                plan.notes.append(f"not channel content, not tapped (no channel's book): {', '.join(stray)}")
    if ranges is not None:
        bt = te.BlocksTap(source=ranges, after=fr.blocks_to, genesis=chain.genesis, block_hash=view.block_hash_of)
        try:
            new = te._new_ranges(bt)                   # checked NOW: contiguity, genesis, shape
        except te.TapError as e:
            raise ShelfError(f"block ranges: {e}") from e
        if new:
            plan.blocks = bt
        elif not any(n.endswith(".json") for n in ranges.list()):
            plan.notes.append("no block ranges yet (the archive node's backup cron must run the ranged "
                              "backup-blocks.sh); blocks are skipped this time")
    else:
        plan.notes.append("no artifacts bucket configured; blocks are skipped")
    return plan


# ── run + stage ──────────────────────────────────────────────────────────────────────────────────────

def run_and_stage(plan: TapPlan, *, index: te.SeriesIndex, volume: te.Volume,
                  next_volume: Callable[[te.Volume], Optional[te.Volume]] = lambda v: None,
                  flush: Callable[[str], None] = te.flush_volume, root: Optional[str] = None,
                  host: Optional[str] = None, progress=None, throttle=None,
                  file_manifests: bool = True, manifests_note: Optional[str] = None) -> dict:
    """Run the tap; on `complete`, stage the record and its manifests (rebuilt from the index and
    checked against the record's kuris). A `partial` tap stages nothing: connect the next volume and
    run again — it resumes.

    `file_manifests=False` is chain sleep's FINAL tap (filing its manifests would be a write after F): the
    record says so (`manifests_filed: false` + `manifests_note`, default `unfiled_manifests_note`) and NO
    location is staged for the tapping book. The manifests are still staged under `staged/storage/manifests/`
    and written to the volume's `manifests/`, as for any tap."""
    if not plan.channels and plan.blocks is None:
        raise ShelfError("nothing to tap")
    tid = t.tap_id(*t.parse_series_id(plan.series_id), plan.tap_seq)
    note = series_frontier(plan.series_id, root).progress.get(tid)
    if note and not index.tap_state(tid)[0]:
        # resuming a partial tap whose index state is gone (lost, or another machine): seed it from the
        # staged progress note so the record keeps every volume it sealed and their manifests
        rows: dict = {}
        for m in note.get("manifests") or ():
            rows.setdefault(m["volume"], []).append(m)
        index.save_tap_state(tid, list(note.get("volumes") or []), list(note.get("sealed_volumes") or []), rows)
    if progress is not None:
        progress.phase("copy")
    unfiled = {} if file_manifests else {
        "manifests_filed": False, "manifests_note": manifests_note or unfiled_manifests_note(plan.series_id, tid)}
    try:
        res = te.run_tap(plan.series_id, plan.tap_seq, plan.channels, index=index, volume=volume,
                         next_volume=next_volume, flush=flush, host=host, blocks=plan.blocks,
                         progress=progress, throttle=throttle, **unfiled)
    except BaseException as e:
        if progress is not None:
            progress.finish("failed", f"{type(e).__name__}: {e}")
        raise
    if progress is not None:
        progress.phase("stage")
    rec = res.record
    out = {"status": rec["status"], "tap_id": rec["tap_id"], "written": res.written,
           "written_bytes": res.written_bytes, "walk_reads": dict(getattr(res, "walk_reads", {}) or {}),
           "staged": [],
           "warnings": [f"{ns}{k}: {why}" for ns, k, why in res.skipped]}
    # the post-tap file check (docs/flat-commit-fee-plan.md 3b): name every channel whose files are not all on
    # the series — and say plainly that connecting another volume will not fix it
    for row in (rec.get("fixity") or {}).get("files") or ():
        if not row.get("checked"):                    # a note, not a warning: every keyless tap says it
            out.setdefault("notes", []).append(f"ch{row['channel']}: files not checked — {row.get('reason')}")
        elif not row.get("complete"):
            out["warnings"].append(f"ch{row['channel']}: FILES INCOMPLETE on the series — {row.get('missing', 0)} "
                                   f"missing, {row.get('problems', 0)} problem(s); first: {row.get('first')}. "
                                   f"No release may cite this tap for ch{row['channel']}; a later tap's check "
                                   f"must pass first. Another volume does not fix this.")
        elif not row.get("attested", True):
            out["warnings"].append(f"ch{row['channel']}: files checked without the chain's list — files written "
                                   f"before declarations were checked as one object each")
    if rec["status"] != "complete":
        p = os.path.join(_taps_dir(plan.series_id, root), f"{rec['tap_id']}.progress.json")
        sh._write_json(p, {"tap_id": rec["tap_id"], "status": "partial", "volumes": rec["volumes"],
                           "sealed_volumes": rec["sealed_volumes"], "manifests": rec.get("manifests") or []})
        out["staged"].append(p)
        out["warnings"].append("partial: connect the next volume of the series and run the tap again")
        if progress is not None:
            progress.finish("partial", "connect the next volume of the series and run the tap again")
        return out
    from content.store import blake3_kuri  # noqa: PLC0415
    for row in rec.get("manifests") or ():
        vseq = t.parse_volume_id(row["volume"]).volume_seq
        man, opened, n, n_open = index.tap_manifest(rec["tap_id"], vseq, row["namespace"])
        if blake3_kuri(man) != row["kuri"]:
            out["warnings"].append(f"manifest {row['volume']} {row['namespace']} is not on this machine; "
                                   f"take it from that volume's manifests/ folder when filing")
            continue
        p = t.manifest_path(rec["tap_id"], row["volume"], row["namespace"])
        dest = sh.staged_path(p, root)
        sh.atomic_write_bytes(dest, man, mode=0o644)
        out["staged"].append(dest)
        if n_open:
            sh.atomic_write_bytes(dest[:-4] + ".open.bin", opened, mode=0o644)
            out["staged"].append(dest[:-4] + ".open.bin")
    out["staged"].append(sh.stage_record(t.tap_path(rec["tap_id"]), rec, root))
    # each disk this tap wrote to: its record now says how it filled and which books are on it (plan P6)
    try:
        out["staged"] += stage_disk_states(plan.series_id, root, volumes=rec["volumes"],
                                           warnings=out.setdefault("notes", []))   # a note: the tap itself is fine
    except Exception as e:                           # noqa: BLE001 — the tap is done; the disk record can be redone
        out["warnings"].append(f"the disk record was not updated ({e}); run `ops/shelf.py disk-state "
                               f"{plan.series_id}`")
    mine = [p for p in out["staged"] if p.endswith(".bin") and not p.endswith(".open.bin")]
    if not file_manifests:
        out["locations"] = []                    # deliberately: the record says the manifests are not filed
        out.setdefault("notes", []).append(f"manifests NOT staged for the tapping book (--no-file-manifests): "
                                           f"{rec.get('manifests_note')}")
    else:
        try:
            out["locations"] = stage_locations(plan.series_id, root, manifests=mine, warnings=out["warnings"])
        except Exception as e:                       # noqa: BLE001 — the tap is done; locations can be redone
            out["locations"] = []
            out["warnings"].append(f"blob locations were not staged ({e}); run `ops/shelf.py locations "
                                   f"{plan.series_id}`")
    prog = os.path.join(_taps_dir(plan.series_id, root), f"{rec['tap_id']}.progress.json")
    if os.path.exists(prog):
        os.unlink(prog)                              # the complete record supersedes it
    if progress is not None:
        progress.log(f"staged {len(out['staged'])} record(s), {len(out.get('locations') or [])} location shard(s)")
        progress.finish("complete")
    return out


# ── connected disks, notifications, watcher units ────────────────────────────────────────────────────

def mount_roots(platform: Optional[str] = None) -> list[str]:
    p = platform or sys.platform
    own = os.path.join(sh.shelf_dir(), "mnt")         # where registration mounts volumes it opened itself
    if p == "darwin":
        return ["/Volumes", own]
    if p.startswith("linux"):
        return ["/media", "/run/media", "/mnt", own]
    if p == "win32":
        return [f"{c}:\\" for c in "DEFGHIJKLMNOPQRSTUVWXYZ"]
    return []


def connected_volumes(roots: Optional[list] = None) -> list[tuple[str, dict]]:
    """Every mounted registered volume: (mount, marker). Looks at each root's entries, and one level
    deeper under Linux's `/media` and `/run/media` (removable disks mount at /media/<user>/<label>)."""
    found, seen = [], set()
    for r in roots if roots is not None else mount_roots():
        cands = []
        try:
            entries = sorted(os.listdir(r)) if os.path.isdir(r) else None
        except OSError:                                # e.g. macOS "Removable Volumes" permission not granted
            entries = None
        if entries is not None:
            for e in entries:
                p = os.path.join(r, e)
                cands.append(p)
                if os.path.basename(r.rstrip("/")) == "media" and os.path.isdir(p) \
                        and not os.path.exists(os.path.join(p, sh.MARKER_NAME)):
                    try:
                        cands += [os.path.join(p, x) for x in sorted(os.listdir(p))]
                    except OSError:
                        pass
            cands.append(r)
        for c in cands:
            try:
                m = sh.read_marker(c)
            except (OSError, ValueError):
                continue
            if m and c not in seen:
                seen.add(c)
                found.append((c, m))
    return found


def notify(title: str, text: str, *, run: Callable = subprocess.run, platform: Optional[str] = None) -> str:
    """A desktop notification where the OS has one; always returns the line it showed."""
    p = platform or sys.platform
    line = f"{title}: {text}"
    try:
        if p == "darwin":
            run(["osascript", "-e", f"display notification {json.dumps(text)} with title {json.dumps(title)}"],
                check=False, capture_output=True)
        elif p.startswith("linux"):
            run(["notify-send", title, text], check=False, capture_output=True)
    except OSError:
        pass
    return line


def launchd_plist(python: str, script: str, shelf: str) -> str:
    """A LaunchAgent that runs `shelf.py scan --notify` each time ANY filesystem mounts (StartOnMount).
    On macOS the agent's Python needs the "Removable Volumes" permission to see external disks."""
    from xml.sax.saxutils import escape  # noqa: PLC0415
    python, script, shelf = escape(python), escape(script), escape(shelf)
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>net.mnem.shelf</string>
  <key>ProgramArguments</key><array>
    <string>{python}</string><string>{script}</string><string>scan</string><string>--notify</string>
  </array>
  <key>EnvironmentVariables</key><dict><key>MNEM_SHELF_DIR</key><string>{shelf}</string></dict>
  <key>StartOnMount</key><true/>
  <key>StandardOutPath</key><string>{shelf}/watcher.log</string>
  <key>StandardErrorPath</key><string>{shelf}/watcher.log</string>
</dict></plist>
"""


def systemd_user_units(python: str, script: str, shelf: str) -> dict:
    """A user service that polls for connected volumes (`watch`), for Linux desktops."""
    import shlex  # noqa: PLC0415
    q = lambda x: shlex.quote(x)  # noqa: E731
    return {"mnem-shelf.service": f"""[Unit]
Description=mnem shelf: notice tap volumes when they are connected

[Service]
Environment="MNEM_SHELF_DIR={shelf}"
ExecStart={q(python)} {q(script)} watch --interval 30
Restart=on-failure

[Install]
WantedBy=default.target
"""}
