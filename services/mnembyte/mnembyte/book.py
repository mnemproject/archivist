"""One book, as the drive sees it — a shallow kilai worktree held by the drive's own seat.

Everything the routes need from a book goes through here: read a record, list a folder, find out whether a
path is a folder or a file, open a file's bytes for streaming (a chunked blob a range at a time), and write
— stream a draft into the book, stage its record and the link's updated record, push ONE anchored commit.

WRITES ARE SERIAL PER BOOK (`lock`): a shallow worktree's `ActionLog` is one buffer, so two writers on the
same book would interleave their adds into one push. Reads take no lock — they go through the proxy store,
which only ever adds to its cache.
"""
from __future__ import annotations

import json
import threading
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Iterator, Optional

from content import drive_link as dl

#: what `scan_records` reads in one call (each new leaf is a store read), and how many records it remembers
SCAN_READS_PER_CALL = 500
SCAN_CACHE_MAX = 20_000
from content import navigate
from content.navigate import NotInTree


def iso(unix: float) -> str:
    return datetime.fromtimestamp(int(unix), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")



#: Chunks of ONE file sealed and written at once (`KilaiLocal.put_stream`'s `in_flight`). The drive seals one
#: file at a time; inside it, 4 chunks in flight hold ~6 plaintext + 8 sealed chunks at the peak (≈ 112 MiB at
#: 8 MiB — every size, with the manifest-only switch; ≈ 160 MiB at a 20 GB file's 11 MiB chunks without it)
#: rather than the round trip of one chunk at a time — the measured limit, not the CPU.
SEAL_IN_FLIGHT = 4

#: OPENED MANIFESTS KEPT, for files this many chunks or more. A 1 TB file's manifest is ~9 MB listing
#: ~120,000 chunks; a player seeking through it asks a ranged read at a time, and opening the manifest for
#: each (fetch, unseal, parse) cost more than the chunk it wanted. A manifest is immutable — its kuri is its
#: content — so a kept one is never stale. Keyed by (book, channel, kuri): a record in another book naming
#: the same kuri never reads a manifest it could not open itself.
MANIFEST_CACHE_MIN_CHUNKS = 2048
MANIFEST_CACHE_SIZE = 4         # a 1 TB manifest is ~15 MB of Python objects: ~60 MB at most
_manifests: "OrderedDict[tuple, Any]" = OrderedDict()
_manifests_lock = threading.Lock()


def _kept_manifest(key: tuple) -> Optional[Any]:
    with _manifests_lock:
        m = _manifests.get(key)
        if m is not None:
            _manifests.move_to_end(key)
        return m


def _keep_manifest(key: tuple, manifest: Any) -> None:
    if len(manifest.chunks) < MANIFEST_CACHE_MIN_CHUNKS:
        return
    with _manifests_lock:
        _manifests[key] = manifest
        _manifests.move_to_end(key)
        while len(_manifests) > MANIFEST_CACHE_SIZE:
            _manifests.popitem(last=False)

class PushFailed(RuntimeError):
    """The commit did not land (a conflict the drive cannot reconcile, or the base kept moving)."""


class BookNotReady(Exception):
    """A book the drive is meant to serve but cannot open YET: its seat is a writer, and the key has not been
    delivered (`drive_key_pending`), or the chain could not be read to say. Not a 404 — the book exists and is
    the drive's; the answer is "later"."""

    def __init__(self, detail: str, *, status: int = 409, code: str = "drive_key_pending",
                 extra: Optional[dict] = None):
        super().__init__(detail)
        self.detail, self.status, self.code, self.extra = detail, status, code, dict(extra or {})


@dataclass(frozen=True)
class Entry:
    name: str           # the leaf segment
    path: str           # the book path
    is_folder: bool
    size: int
    kuri: Optional[str]


@dataclass
class Source:
    """A file's bytes, ready to stream: `size` plaintext bytes, `ranges(start, end)` yields them."""
    size: int
    mime: str
    label: str
    ranges: Callable[[int, int], Iterator[bytes]]


class DriveBook:
    def __init__(self, kl: Any, *, signer: Any, attest_manifest_only: bool = False):
        self.kl = kl
        self.signer = signer
        # MNEMBYTE_ATTEST_MANIFEST_ONLY=1: an upload's commit attests its manifest, not every chunk
        # (docs/flat-commit-fee-plan.md phase 5) — the fee stops growing with the file's size
        self.attest_manifest_only = bool(attest_manifest_only)
        self.lock = threading.RLock()
        # the lease's FENCE (`state.SharedState.lease` sets it while held): called before anything lands, it
        # raises if this instance no longer holds the book — a writer paused past its lease never pushes
        self.before_push: Optional[Callable[[], None]] = None
        # the FEE GUARD (A5, refuel.Refuel): called after the fence and before anything lands — it makes sure the
        # seat can pay for the commit (topping it up from the float), or raises refuel.FloatEmpty so nothing does
        self.fee_guard: Optional[Callable[[], None]] = None
        self._scan_cache: dict = {}          # leaf kuri → parsed threat_scan record, or None (not one)
        self._link_cache: dict = {}          # leaf kuri → parsed drive_link record (a kuri never changes content)
        self._link_lock = threading.Lock()

    @property
    def book_uuid(self) -> str:
        return self.kl.origin.book_uuid

    @property
    def channel(self) -> int:
        return int(self.kl.origin.channel_id)

    # ---- reads ----------------------------------------------------------------------------------------

    def root(self) -> Optional[str]:
        return self.kl._origin_root()

    def read(self, path: str, *, root: Optional[str] = None) -> Optional[bytes]:
        root = root or self.root()
        if not root:
            return None
        try:
            return self.kl.read_shallow(path, root=root)
        except NotInTree:
            return None

    def record(self, path: str, *, root: Optional[str] = None) -> Optional[dict]:
        raw = self.read(path, root=root)
        if raw is None:
            return None
        try:
            obj = json.loads(raw)
        except ValueError:
            return None
        return obj if isinstance(obj, dict) else None

    def entries(self, folder: str, *, root: Optional[str] = None) -> Optional[list]:
        """The folder's direct children, or None when `folder` is not a folder here."""
        root = root or self.root()
        if not root:
            return None
        store = self.kl._proxy_store()
        try:
            fk = navigate.resolve(store, root, folder)
            kids = navigate.children(store, fk)
        except (NotInTree, KeyError, ValueError):
            return None
        except Exception:  # noqa: BLE001 — a LEAF's kuri does not parse as a folder: not a folder
            return None
        out = []
        for c in kids:
            seg = (c.label or c.name).rstrip("/").rsplit("/", 1)[-1]
            out.append(Entry(name=seg, path=folder.rstrip("/") + "/" + seg, is_folder=c.is_folder,
                             size=int(c.size or 0), kuri=c.kuri))
        return out

    def kind(self, path: str, *, root: Optional[str] = None) -> Optional[str]:
        """'folder', 'file', or None — found by listing the parent (a leaf is never resolved as a folder)."""
        parent, _, name = path.rstrip("/").rpartition("/")
        kids = self.entries(parent or "/", root=root)
        if kids is None:
            return None
        for e in kids:
            if e.name == name:
                return "folder" if e.is_folder else "file"
        return None

    def link_entries(self, *, root: Optional[str] = None) -> list:
        """`(path, record)` for every drive_link record under `/.links/`, read once per leaf KURI: a record
        superseded by a download count or an extend is a new kuri and is re-read; an unchanged one never is."""
        from content import drive_link as dl
        root = root or self.root()
        if not root:
            return []
        store = self.kl._proxy_store()
        found = [(p, k) for p, k in navigate.walk_subtree_leaves(store, root, "/" + dl.LINKS_FOLDER)
                 if p.endswith(".yobj")]
        out = []
        with self._link_lock:                    # sync routes run in a threadpool: one cache, one writer
            for path, kuri in found:
                if kuri not in self._link_cache:
                    rec = self.record(path, root=root)
                    self._link_cache[kuri] = rec if isinstance(rec, dict) and \
                        rec.get("ytype") == dl.DRIVE_LINK_YTYPE else None
                if self._link_cache[kuri] is not None:
                    out.append((path, self._link_cache[kuri]))
            seen = {k for _p, k in found}
            for k in [k for k in self._link_cache if k not in seen]:
                self._link_cache.pop(k, None)
        return out

    def link_records(self, *, root: Optional[str] = None) -> list:
        return [rec for _path, rec in self.link_entries(root=root)]

    def scan_records(self, folder: Optional[str] = None, *, root: Optional[str] = None,
                     limit: Optional[int] = SCAN_READS_PER_CALL) -> list:
        """Every `threat_scan` record under `/.scans/` (or under `/.scans<folder>`): what the custodian's held
        list reads. Uncached: it is asked rarely, by a writer, and must never show a stale disposition."""
        from content import threat_scan as ts
        root = root or self.root()
        if not root:
            return []
        base = "/" + ts.SCANS_FOLDER + (folder.rstrip("/") if folder and folder != "/" else "")
        store = self.kl._proxy_store()
        out, reads = [], 0
        for path, kuri in navigate.walk_subtree_leaves(store, root, base):
            if not path.endswith(".yobj"):
                continue
            with self._link_lock:                # a leaf is content-addressed: a kuri read once is read for good
                rec = self._scan_cache.get(kuri, False)
            if rec is False:
                reads += 1
                if limit is not None and reads > limit:   # bounded (a page's ask): the rest are read next time
                    break
                rec = self.record(path, root=root)
                rec = rec if isinstance(rec, dict) and rec.get("ytype") == ts.THREAT_SCAN_YTYPE else None
                with self._link_lock:
                    if len(self._scan_cache) >= SCAN_CACHE_MAX:
                        self._scan_cache.pop(next(iter(self._scan_cache)))
                    self._scan_cache[kuri] = rec
            if rec is not None:
                out.append(rec)
        return out

    def exists(self, path: str, *, root: Optional[str] = None) -> bool:
        return self.kind(path, root=root) is not None

    def records_in(self, folder: str, names: list, *, root: Optional[str] = None) -> tuple:
        """`({name: parsed yObj}, {name: licence text}, complete)` for the folder's `.yobj` and
        `*.license.md` leaves — what `content.distributable.withheld` judges the folder by. One batched read.

        `complete` is False when ANY of those leaves could not be read or parsed. The caller must then
        withhold the whole folder: a report that failed to load is a marker nobody saw, and on the gateway
        store every object read is authorised separately, so a blip on the report while the media read
        succeeds is an ordinary event, not a contrived one (the #798 gate's H1)."""
        wanted = [n for n in names if n.endswith(".yobj") or n.endswith(".license.md")]
        if not wanted:
            return {}, {}, True
        paths = {folder.rstrip("/") + "/" + n: n for n in wanted}
        try:
            got = self.kl.read_shallow_many(list(paths), root=root or self.root())
        except Exception:  # noqa: BLE001 — the batch itself failed: nothing in the folder is judged
            return {}, {}, False
        records, licences, complete = {}, {}, True
        for p, n in paths.items():
            try:
                raw = got[p]
            except Exception:  # noqa: BLE001 — unreadable: the judgement is incomplete
                complete = False
                continue
            if n.endswith(".license.md"):
                licences[n] = bytes(raw).decode("utf-8", "replace")
                continue
            try:
                obj = json.loads(raw)
            except ValueError:
                complete = False
                continue
            if isinstance(obj, dict):
                records[n] = obj
            else:
                complete = False
        return records, licences, complete

    def open_source(self, path: str, *, root: Optional[str] = None) -> Optional[Source]:
        """The bytes a file path stands for. A source-bearing record (`*.yobj` with `source.ypath` in THIS
        book) streams the blob it names — a chunked one a chunk at a time; any other leaf is its own bytes.
        A record pointing into another book is not ours to serve (None)."""
        from content import chunked
        leaf = path.rsplit("/", 1)[-1]
        try:
            raw = self.read(path, root=root)
        except chunked.ChunkedBlobError as e:
            # a RAW leaf that is itself a chunked blob (an archivist §6 `<slug>.<ext>` filed through
            # put_stream): stream its chunks, never one buffer (the #798 gate's M3)
            return self._manifest_source(e.manifest, _guess_mime(leaf), leaf)
        if raw is None:
            return None
        if path.endswith(".yobj"):
            try:
                rec = json.loads(raw)
            except ValueError:
                rec = None
            if isinstance(rec, dict) and isinstance(rec.get("source"), dict):
                try:
                    edge = navigate.leaf_source(rec)
                except ValueError:
                    return None
                if edge is None:
                    return None
                book, kuri = edge
                if book != self.book_uuid:
                    return None
                mime = rec["source"].get("mime_type") or "application/octet-stream"
                label = str(rec.get("label") or leaf[:-5])
                return self._blob_source(kuri, mime, label)
        return _bytes_source(raw, _guess_mime(leaf), leaf)

    def thumbnail_edge(self, record: Any) -> Optional[str]:
        """The kuri a record's `thumbnail.ypath` names when it is a blob of THIS book, else None."""
        try:
            edge = navigate.leaf_source(record, field="thumbnail")
        except ValueError:
            return None
        return edge[1] if edge is not None and edge[0] == self.book_uuid else None

    def has_thumbnail(self, record: Any) -> bool:
        """Does the record name a preview picture the drive would try to serve? (No read: the edge only.)"""
        return self.thumbnail_edge(record) is not None

    def thumbnail_source(self, record: Any) -> Optional[Source]:
        """The small picture a record's `thumbnail.ypath` names, when it is a blob of THIS book — else None
        (no thumbnail, one in another book, or an edge that does not parse)."""
        kuri = self.thumbnail_edge(record)
        return self._blob_source(kuri, "image/jpeg", "thumbnail.jpg") if kuri else None

    def _blob_source(self, kuri: str, mime: str, label: str) -> Source:
        arch, cid, key = self.kl._archiver(), self.channel, self.kl.key
        kept = (self.book_uuid, cid, kuri)
        manifest = _kept_manifest(kept)
        if manifest is None:
            manifest = arch.open_manifest(kuri, cid, key=key)
            if manifest is not None:
                _keep_manifest(kept, manifest)
        if manifest is None:
            return _bytes_source(arch.retrieve(kuri, cid, key=key), mime, label)
        return self._manifest_source(manifest, mime, label)

    def _manifest_source(self, manifest: Any, mime: str, label: str) -> Source:
        from content import chunked
        arch, cid, key = self.kl._archiver(), self.channel, self.kl.key

        def ranges(start: int, end: int) -> Iterator[bytes]:
            for i, lo, hi in chunked.plan_range(manifest, start, end):
                yield arch.read_chunk(manifest, i, cid, key=key)[lo:hi]
        return Source(size=manifest.size, mime=mime, label=label, ranges=ranges)

    # ---- writes (callers hold `lock`, and `discard()` inside it on any failure) --------------------------

    def ensure_types(self, *, now: float) -> list:
        from content.book_local_types import local_type_path
        written = []
        from content import site as st
        from content import threat_scan as ts
        for doc in dl.LOCAL_TYPES + st.LOCAL_TYPES + ts.LOCAL_TYPES:
            path = local_type_path(doc["name"])
            have = self.record(path)
            if have is not None and have.get("$version") == doc["$version"]:
                continue
            self.kl.stage(path, json.dumps(doc).encode("utf-8"), recorded_at=iso(now),
                          ytype="/ytypes/ytype/")
            written.append(doc["name"])
        return written

    def stage_link(self, record: dict, *, now: float) -> str:
        path = dl.link_path(record["jti"])
        self.kl.stage(path, _canonical(record), recorded_at=iso(now), ytype=dl.DRIVE_LINK_YTYPE,
                      load=dl.resolver(self._book_types()))
        return path

    def stage_scan(self, record: dict, *, now: float, ensure: bool = True) -> str:
        """A `threat_scan` record at ITS path (`/.scans/<file path>.yobj`), never a caller-chosen one. The
        type is ensured first (`ensure=False`: the caller already did, once for many records), so a book whose
        links predate the scan still carries the definition."""
        from content import threat_scan as ts
        if ensure:
            self.ensure_types(now=now)
        path = ts.scan_path(record["path"])
        self.kl.stage(path, _canonical(record), recorded_at=iso(now), ytype=ts.THREAT_SCAN_YTYPE,
                      load=ts.resolver(self._book_types()))
        return path

    def stage_site(self, record: dict, *, now: float) -> str:
        """A `website` record at ITS path (`/.sites/<ss>/<slug>/site.yobj`) — never a caller-chosen one."""
        from content import site as st
        path = st.website_path(record["slug"])
        self.kl.stage(path, _canonical(record), recorded_at=iso(now), ytype=st.WEBSITE_YTYPE,
                      load=st.resolver(self._book_types()))
        return path

    def site_records(self, *, root: Optional[str] = None) -> list:
        """Every well-formed `website` record of this book (at `website_path(slug)`; anything else ignored)."""
        from content import site as st
        root = root or self.root()
        if not root:
            return []
        out = []
        for path, _k in navigate.walk_subtree_leaves(self.kl._proxy_store(), root, "/" + st.SITES_FOLDER):
            if not path.endswith("/site.yobj"):
                continue
            rec = self.record(path, root=root)
            try:
                if isinstance(rec, dict) and rec.get("ytype") == st.WEBSITE_YTYPE and \
                        st.website_path(rec.get("slug")) == path:
                    out.append(rec)
            except (ValueError, TypeError):
                continue
        return out

    def stage_upload(self, fileobj, *, size: int, dest: str, filename: str, mime: str, now: float,
                     note: dict, observe: Optional[Callable[[bytes], None]] = None,
                     head: Optional[bytes] = None, resume: Optional[Any] = None,
                     checkpoint: Optional[Callable[[Any], None]] = None) -> dict:
        """Stream `fileobj` (exactly `size` bytes) into the book as a chunked blob and stage its record at
        `dest`. `head` — the whole file when it is small enough to hold — feeds metadata extraction and a
        thumbnail; a large file gets an honest record without them. Returns `{kuri, size, blake3, dest}`.

        With the manifest-only switch the file is UNBOUNDED (`put_stream(bounded=False)`): 8 MiB chunks at every
        size, however many. `checkpoint` / `resume` pass through to `put_stream` — how a seal stopped part-way
        continues where it got to."""
        from content import media_meta
        from content.files import ypath_for
        from content.leaf import build_document_leaf, build_media_leaf

        out = self.kl.put_stream(fileobj, size_hint=size, observe=observe, in_flight=SEAL_IN_FLIGHT,
                                 bounded=not self.attest_manifest_only, resume=resume, checkpoint=checkpoint)
        if int(out["size"]) != int(size):
            raise ValueError(f"the upload holds {out['size']} bytes, not the {size} it declared")
        derivatives = list(out["attest_kuris"] if self.attest_manifest_only else out["derivative_kuris"])
        held = int(out["size"])
        facts: dict = {}
        thumb = None
        if head is not None and media_meta.extraction_available(mime):
            try:
                facts = media_meta.extract(head, mime)
            except Exception as e:  # noqa: BLE001 — MetadataExtractionError and friends: an honest note
                facts = {"extraction_note": str(e)[:300]}
        if head is not None and mime.startswith("image/") and media_meta.thumbnail_available():
            try:
                tb = media_meta.make_thumbnail(head, mime)
                thumb = self.kl.put_blob(tb)
                derivatives.append(thumb)
                held += len(tb)
            except Exception as e:  # noqa: BLE001
                facts.setdefault("extraction_note", str(e)[:300])
        meta = dict(facts.get("extracted_metadata") or {})
        if facts.get("extraction_note"):
            meta["extraction_note"] = facts["extraction_note"]
        meta.update(note)
        meta["blake3"] = out["blake3"]
        desc = "uploaded through a mnembyte drive link"
        book = self.book_uuid
        # the record DECLARES that its source is a chunked manifest (docs/flat-commit-fee-plan.md phase 1), so
        # copiers and checkers follow the declaration instead of opening objects to find out
        chunked = {"chunks": int(out["chunks"]), "size": int(out["size"])}
        try:
            record = build_media_leaf(book, out["kuri"], mime_type=mime, size=held,
                                      dimensions=facts.get("dimensions"), duration=facts.get("duration"),
                                      extracted_metadata=meta,
                                      thumbnail=ypath_for(book, thumb) if thumb else None,
                                      label=filename, description=desc, chunked=chunked)
        except Exception:  # noqa: BLE001 — the media type's required facts are missing: an honest document
            record = build_document_leaf(book, out["kuri"], mime_type=mime, label=filename,
                                         description=desc + " (document: no media extraction for this file)",
                                         chunked=chunked)
            record["extracted_metadata"] = meta
            if thumb:
                record["thumbnail"] = {"ypath": ypath_for(book, thumb)}
        self.kl.stage_record(dest, _canonical(record), recorded_at=iso(now), derivative_kuris=derivatives,
                             derivative_bytes=held, attest_manifest_only=self.attest_manifest_only)
        return {"kuri": out["kuri"], "size": out["size"], "blake3": out["blake3"], "dest": dest}

    def leaf_kuri(self, path: str, *, root: str) -> Optional[str]:
        """The kuri of the leaf at `path` in the tree at `root`, or None."""
        try:
            return navigate.resolve(self.kl._proxy_store(), root, path)
        except (NotInTree, KeyError, ValueError):
            return None

    def stage_remove(self, path: str, *, now: float, expected_leaf_kuri: str) -> None:
        """Retire the leaf at `path` — the one whose kuri the caller read and judged. If another write
        replaced it before the push, the push is a conflict (a 409), never the removal of the replacement."""
        self.kl.stage_delete(path, recorded_at=iso(now), expected_leaf_kuri=expected_leaf_kuri)

    def push(self, *, now: float, message: str) -> str:
        """Land what was staged. Every caller stages before it pushes, so anything but a fast-forward —
        `up_to_date` included, which means the buffer was emptied under us — is a write that did not land."""
        for guard in (self.before_push, self.fee_guard):     # the fence first: a fenced-out writer spends nothing
            if guard is None:
                continue
            try:
                guard()
            except Exception:
                self.discard()
                raise
        res = self.kl.push_shallow(signer=self.signer, committed_at=iso(now), message=message)
        if res.kind != "fast_forward":
            self.discard()
            raise PushFailed(f"the commit did not land ({res.kind}): {'; '.join(res.conflicts or [])}")
        return res.commit_kuri or ""

    def discard(self) -> None:
        """Drop whatever is buffered — a failed write must not ride the next one."""
        from content.action_log import ActionLog
        self.kl.pending_log = ActionLog()

    def _book_types(self) -> Callable[[str], dict]:
        from content.book_local_types import local_type_path
        from content.schema import _load as _load_global, ytype_name

        def load(name: str) -> dict:
            rec = self.record(local_type_path(name))
            return rec if rec is not None else _load_global(ytype_name(name))
        return load


def _canonical(obj: dict) -> bytes:
    from content.tree import canonical_json
    return canonical_json(obj).encode("utf-8")


def _guess_mime(name: str) -> str:
    import mimetypes
    return mimetypes.guess_type(name)[0] or "application/octet-stream"


def _bytes_source(data: bytes, mime: str, label: str) -> Source:
    data = bytes(data)

    def ranges(start: int, end: int) -> Iterator[bytes]:
        yield data[start:end]
    return Source(size=len(data), mime=mime, label=label, ranges=ranges)
