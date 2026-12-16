"""The books the hands can see, each a shallow kilai worktree held by the concierge's seat.

`ReadBook` is a project book read as context or as environment (no writes, ever). `DirectoryHand` is the
directory databook — the concierge's own memory — the one book the hands write, as the seat, one anchored
commit per call, serially, discarding inside the lock on any failure (the #798 gate's lesson).
"""
from __future__ import annotations

import threading
from typing import Any, Callable, Optional


class ReadBook:
    def __init__(self, kl: Any):
        self.kl = kl

    @property
    def book_uuid(self) -> str:
        return self.kl.origin.book_uuid

    @property
    def channel(self) -> int:
        return int(self.kl.origin.channel_id)

    def root(self) -> Optional[str]:
        return self.kl._origin_root()

    def store(self) -> Any:
        return self.kl._proxy_store()

    def unseal(self) -> Callable[[str, bytes], bytes]:
        arch, cid, key = self.kl._archiver(), self.channel, self.kl.key
        return lambda kuri, raw: arch.unseal(kuri, raw, cid, key=key)


class DirectoryHand:
    """`DirectoryBook` over a shallow worktree: `read` from the live root, `write` stages, `commit` pushes."""

    def __init__(self, kl: Any, signer: Any, *, genesis: str):
        from content import directory_actant as da
        self.kl, self.signer = kl, signer
        self.lock = threading.RLock()
        self._now = ""
        self.book = da.DirectoryBook(self._read, self._write, genesis=genesis, delete=self._delete,
                                     children=self._children)
        self._resolver = self.book.resolver()
        self._types_current = False

    def _read(self, path: str) -> Optional[bytes]:
        from content.navigate import NotInTree
        try:
            return self.kl.read_shallow(path)
        except (NotInTree, KeyError):
            return None

    def _write(self, path: str, data: bytes, ytype: str) -> None:
        self.kl.stage(path, data, recorded_at=self._now, ytype=ytype, load=self._resolver)

    def _delete(self, path: str) -> None:
        """Retire one leaf (the other half of a folder-state move), pinned at push time to the live leaf."""
        self.kl.stage_delete(path, recorded_at=self._now)

    def _children(self, folder: str) -> list:
        """The names directly under `folder` in the live root ([] when it is absent) — one folder read per level."""
        from content.navigate import NotInTree, list_folder
        root = self.kl._origin_root()
        if not root:
            return []
        try:
            return [c.label.rstrip("/").rsplit("/", 1)[-1] for c in list_folder(self.kl._proxy_store(), root, folder)]
        except NotInTree:
            return []

    def write(self, fn: Callable[[Any, str], Any], *, now: str, message: str) -> Any:
        """Run `fn(book, now)` and land what it staged as ONE commit. Anything but a fast-forward is a
        failure; the buffer is discarded inside the lock either way it fails."""
        from content.action_log import ActionLog
        with self.lock:
            self._now = now
            try:
                if not self._types_current:
                    # the book's OWN type docs follow this build (memory_note 1.1.0 carries decisions[]);
                    # rides the same commit as the first write, once per process (the #801 gate)
                    self.book.ensure_types()
                out = fn(self.book, now)
                res = self.kl.push_shallow(signer=self.signer, committed_at=now, message=message)
                if res.kind != "fast_forward":
                    raise RuntimeError(f"the directory commit did not land ({res.kind})")
                self._types_current = True
                return out
            except BaseException:
                self.kl.pending_log = ActionLog()
                raise

    def read_record(self, path: str) -> Optional[dict]:
        """A yObj leaf of the directory book, parsed, or None."""
        import json
        raw = self._read(path)
        if raw is None:
            return None
        try:
            got = json.loads(raw)
        except ValueError:
            return None
        return got if isinstance(got, dict) else None

    def notes_since(self, since: str, today: str, *, limit: int = 200) -> tuple:
        """`content.custodian_memory.notes_since` over this worktree — point reads of the date-sharded notes."""
        from content import custodian_memory as cm
        from content.navigate import NotInTree, walk_subtree_leaves
        root = self.kl._origin_root()
        if not root:
            return [], False
        store = self.kl._proxy_store()

        def leaves(folder: str) -> list:
            try:
                return [p for p, _k in walk_subtree_leaves(store, root, folder)]
            except NotInTree:
                return []
        return cm.notes_since(self.book, leaves, since, today, limit=limit)


def project_types() -> tuple:
    """The book-local types a team book carries for its project folders (Part 8 P1–P3)."""
    from content import concierge_request, contract, project_folder
    return tuple(project_folder.LOCAL_TYPES) + tuple(concierge_request.LOCAL_TYPES) + tuple(contract.LOCAL_TYPES)


def project_resolver():
    """name → type doc over the project types, then the global bundle."""
    from content.schema import _load as _load_global
    own = {d["name"]: d for d in project_types()}
    return lambda name: own[name] if name in own else _load_global(name)


class ProjectHand:
    """A TEAM book (Part 8 P1): project folders live here. Written as the seat, one anchored commit per call,
    serially, the buffer discarded inside the lock on any failure — `DirectoryHand`'s discipline. Reads come
    from the live root; a write path outside a project folder is the caller's wall (app.py), never this."""

    def __init__(self, kl: Any, signer: Any):
        self.kl, self.signer = kl, signer
        self.lock = threading.RLock()
        self._resolver = project_resolver()
        self._types_current = False

    @property
    def book_uuid(self) -> str:
        return self.kl.origin.book_uuid

    @property
    def channel(self) -> int:
        return int(self.kl.origin.channel_id)

    def read(self, path: str) -> Optional[bytes]:
        from content.navigate import NotInTree
        try:
            return self.kl.read_shallow(path)
        except (NotInTree, KeyError):
            return None

    def record(self, path: str) -> Optional[dict]:
        import json
        raw = self.read(path)
        if raw is None:
            return None
        try:
            got = json.loads(raw)
        except ValueError:
            return None
        return got if isinstance(got, dict) else None

    def leaves(self, folder: str, *, limit: int) -> tuple:
        """`(paths, truncated)`: the leaf paths under `folder` (recursively), at most `limit` — one root read for
        the walk; `truncated` says there were more, so a caller never mistakes a cap for the whole folder."""
        from content.navigate import NotInTree, walk_subtree_leaves
        root = self.kl._origin_root()
        if not root:
            return [], False
        out = []
        try:
            for p, _k in walk_subtree_leaves(self.kl._proxy_store(), root, folder):
                if len(out) >= limit:
                    return out, True
                out.append(p)
        except NotInTree:
            return [], False
        return out, False

    def put(self, data: bytes) -> dict:
        """Seal + store bytes as a (chunked) blob, write-through to origin — `{kuri, derivative_kuris, size,
        blake3}`. Durable before any commit; a commit that then fails leaves an unreferenced blob, never a
        reference to a missing one."""
        import io
        return self.kl.put_stream(io.BytesIO(bytes(data)), size_hint=len(data))

    def _ensure_types(self, now: str) -> None:
        """Define or upgrade the project types in the book's `/.ytypes/` (never downgrade a book ahead of us)."""
        import json
        from content.book_local_types import _semver, local_type_path
        for doc in project_types():
            path = local_type_path(doc["name"])
            have = self.record(path)
            if have is not None:
                if _semver(have.get("$version")) > _semver(doc["$version"]):
                    continue
                if json.dumps(have, sort_keys=True) == json.dumps(doc, sort_keys=True):
                    continue
            self.kl.stage(path, json.dumps(doc).encode("utf-8"), recorded_at=now, ytype="/ytypes/ytype/")

    def write(self, fn: Callable[..., Any], *, now: str, message: Any) -> Any:
        """Run `fn(stage, record)` INSIDE the lock — `record(path)` reads the live root, `stage(path,
        yobj_or_bytes)` buffers — and land what it staged as ONE commit. Every read-modify-write reads inside the
        lock, so two writers never lose each other's change (the #818 gate). A yObj is validated strictly against
        the project types before it is staged. `message` may be a callable of fn's result (a commit message that
        names what the read found). A fn that stages nothing lands nothing."""
        import json
        from content.action_log import ActionLog
        from content.schema import validate_yobj_strict

        def stage(path: str, data: Any, *, derivatives: tuple = (), held: int = 0) -> None:
            """A yObj (validated) or raw bytes; a SOURCE-BEARING record names the blobs it points at in
            `derivatives` (from `put`), so the commit attests them with the record."""
            if isinstance(data, dict):
                clean = {k: v for k, v in data.items() if not k.startswith("_")}
                validate_yobj_strict(clean, load=self._resolver)
                raw = json.dumps(clean, sort_keys=True).encode("utf-8")
                if derivatives:
                    self.kl.stage_record(path, raw, recorded_at=now, derivative_kuris=list(derivatives),
                                         derivative_bytes=int(held), load=self._resolver)
                else:
                    self.kl.stage(path, raw, recorded_at=now, ytype=clean["ytype"], load=self._resolver)
            else:
                self.kl.stage(path, bytes(data), recorded_at=now)

        with self.lock:
            try:
                out = fn(stage, self.record)
                if not self.kl.pending_log.actions:
                    return out
                if not self._types_current:
                    self._ensure_types(now)
                text = message(out) if callable(message) else message
                res = self.kl.push_shallow(signer=self.signer, committed_at=now, message=text)
                if res.kind != "fast_forward":
                    raise RuntimeError(f"the project commit did not land ({res.kind})")
                self._types_current = True
                return out
            except BaseException:
                self.kl.pending_log = ActionLog()
                raise


def work_types() -> tuple:
    """The book-local types a set's common book carries: the job's thread (R5d)."""
    from content import residents_thread
    return tuple(residents_thread.LOCAL_TYPES)


def work_resolver():
    """name → type doc over the work-book types, then the global bundle."""
    from content.schema import _load as _load_global, ytype_name
    own = {d["name"]: d for d in work_types()}
    return lambda name: own.get(ytype_name(name)) or _load_global(ytype_name(name))


class WorkHand:
    """A set's COMMON book (docs/residents-build-plan.md §1.3, R4): the concierge operates it, so it seals a copied
    subject into it, reads a round's hand-in back out, files the job's thread (R5d) and streams the subject's video
    by byte range. Raw files, document leaves, and the thread's records — a yObj is validated STRICTLY against the
    work-book types before it is staged, and the types themselves ride the first commit that needs them — written
    as the seat, one anchored commit per call, serially, the buffer discarded inside the lock on any failure
    (`DirectoryHand`'s discipline). Which paths may be written is the caller's wall (app.py), never this."""

    #: chunked manifests kept per process (a video's manifest is read once, not on every range a player asks for)
    MANIFESTS = 64

    def __init__(self, kl: Any, signer: Any):
        self.kl, self.signer = kl, signer
        self.lock = threading.RLock()
        self._resolver = work_resolver()
        self._types_current = False
        self._manifests: dict = {}
        self._manifest_lock = threading.Lock()

    def read(self, path: str) -> Optional[bytes]:
        from content.navigate import NotInTree
        try:
            return self.kl.read_shallow(path)
        except (NotInTree, KeyError):
            return None

    @property
    def book_uuid(self) -> str:
        return self.kl.origin.book_uuid

    def read_blob(self, kuri: str, *, limit: int) -> Optional[bytes]:
        """The plaintext of the blob a record's `source.ypath` names (a sealed copy's file, R4), or None when it is
        larger than `limit` — a chunked blob's size is read from its manifest first, so an oversize file is never
        fetched. Raises when the blob is not here or will not open."""
        arch = self.kl._archiver()
        channel, key = self.kl.origin.channel_id, self.kl.key
        manifest = arch.open_manifest(kuri, channel, key=key)
        if manifest is None:
            data = self.kl.read_kuri(kuri)
            return data if len(data) <= limit else None
        if manifest.size > limit:
            return None
        return b"".join(arch.iter_plaintext(manifest, channel, key=key))

    def _manifest(self, kuri: str):
        """The chunked manifest at `kuri` (cached), or None for an ordinary blob."""
        with self._manifest_lock:
            if kuri in self._manifests:
                return self._manifests[kuri]
        arch = self.kl._archiver()
        got = arch.open_manifest(kuri, self.kl.origin.channel_id, key=self.kl.key)
        with self._manifest_lock:
            if len(self._manifests) >= self.MANIFESTS:
                self._manifests.pop(next(iter(self._manifests)))
            self._manifests[kuri] = got
        return got

    def blob_size(self, kuri: str, *, whole_limit: int) -> Optional[int]:
        """The plaintext size of the blob at `kuri` — from a chunked blob's manifest, without reading a chunk; an
        ordinary blob is read to learn it, and is None when it is larger than `whole_limit`."""
        manifest = self._manifest(kuri)
        if manifest is not None:
            return int(manifest.size)
        data = self.kl.read_kuri(kuri)
        return len(data) if len(data) <= whole_limit else None

    def iter_range(self, kuri: str, start: int, end: int, *, piece: int = 256 * 1024):
        """The plaintext bytes `[start, end)` of the blob at `kuri`, in pieces of at most `piece` bytes, with ONE
        chunk in memory at a time. Every chunk is opened under its AEAD with the file id and its index (a chunk that
        was swapped, moved or tampered with does not open), and its length is checked against the manifest; a read
        of the WHOLE blob also checks the plaintext's blake3 against the manifest at the end."""
        from content import chunked
        manifest = self._manifest(kuri)
        if manifest is None:
            data = self.kl.read_kuri(kuri)
            for i in range(start, end, piece):
                yield data[i:min(i + piece, end)]
            return
        if start == 0 and end == manifest.size:
            src = self.kl._archiver().iter_plaintext(manifest, self.kl.origin.channel_id, key=self.kl.key)
            for plain in src:
                for i in range(0, len(plain), piece):
                    yield plain[i:i + piece]
            return
        arch, channel, key = self.kl._archiver(), self.kl.origin.channel_id, self.kl.key
        for index, lo, hi in chunked.plan_range(manifest, start, end):
            plain = arch.read_chunk(manifest, index, channel, key=key)
            for i in range(lo, hi, piece):
                yield plain[i:min(i + piece, hi)]
            del plain

    def _ensure_types(self, now: str) -> None:
        """Define or upgrade the work-book types in the book's `/.ytypes/` (never downgrade a book ahead of us)."""
        import json
        from content.book_local_types import _semver, local_type_path
        for doc in work_types():
            path = local_type_path(doc["name"])
            have = self.read(path)
            if have is not None:
                try:
                    have = json.loads(have)
                except ValueError:
                    have = {}
                if _semver(have.get("$version")) > _semver(doc["$version"]):
                    continue
                if json.dumps(have, sort_keys=True) == json.dumps(doc, sort_keys=True):
                    continue
            self.kl.stage(path, json.dumps(doc).encode("utf-8"), recorded_at=now, ytype="/ytypes/ytype/")

    def put_stream(self, fileobj, *, size: int) -> dict:
        """Seal + store a file of any size as a chunked blob, reading `fileobj` once with bounded memory —
        `{kuri, derivative_kuris, size, blake3}`. Durable before any commit (an unreferenced blob, never a reference
        to a missing one)."""
        return self.kl.put_stream(fileobj, size_hint=int(size))

    def write(self, fn: Callable[..., Any], *, now: str, message: str) -> Any:
        """Run `fn(stage, read)` inside the lock — `stage(path, data, derivatives=(), held=0)` buffers raw bytes, a
        record (bytes) that names the blobs it holds (`derivatives`, from `put_stream`), or a yObj (a dict: validated
        strictly against the work-book types, staged as its own ytype) — `read(path)` reads the live root — and land
        what it staged as ONE commit. A fn that stages nothing lands nothing."""
        import json
        from content.action_log import ActionLog
        from content.schema import validate_yobj_strict
        typed = []

        def stage(path: str, data: Any, derivatives: tuple = (), held: int = 0) -> None:
            if isinstance(data, dict):
                clean = {k: v for k, v in data.items() if not k.startswith("_")}
                validate_yobj_strict(clean, load=self._resolver)
                self.kl.stage(path, json.dumps(clean, sort_keys=True).encode("utf-8"), recorded_at=now,
                              ytype=clean["ytype"], load=self._resolver)
                typed.append(path)
            elif derivatives:
                self.kl.stage_record(path, bytes(data), recorded_at=now, derivative_kuris=list(derivatives),
                                     derivative_bytes=int(held))
            else:
                self.kl.stage(path, bytes(data), recorded_at=now)

        with self.lock:
            try:
                out = fn(stage, self.read)
                if not self.kl.pending_log.actions:
                    return out
                if typed and not self._types_current:
                    self._ensure_types(now)
                res = self.kl.push_shallow(signer=self.signer, committed_at=now, message=message)
                if res.kind != "fast_forward":
                    raise RuntimeError(f"the work book commit did not land ({res.kind})")
                if typed:
                    self._types_current = True
                return out
            except BaseException:
                self.kl.pending_log = ActionLog()
                raise
