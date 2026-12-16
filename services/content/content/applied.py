"""Apply a book's metadata tree to get the files it describes — one rule for every view of a folder.

An LBFS folder is METADATA: a listing yObj per folder, a leaf per entry. Applying it gives CONTENT:

  * a folder listing                                   → a folder of the applied children;
  * a record `<name>.yobj` whose `source.ypath` names
    content in THIS book (`photo.jpg.yobj`)            → the file `<name>` (`photo.jpg`), that content's bytes;
  * a `site_ref` `<name>.yobj` (content.site)         → the file `<name>`, whatever its TARGET leaf applies to;
  * any other leaf — a codebook file, a public leaf,
    a pure-metadata yObj such as an actant record      → itself, as is (a yObj stays a `.yobj` JSON file).

So the drive's listing (the metadata, shown), a checkout or environment (the files), and a website (the
files over HTTP) are views of ONE folder kuri — immutable, cacheable by kuri, and testable off line:
`materialize` of a folder kuri on a laptop is byte-for-byte what a server applying the same kuri serves.
The inverse already exists: files → yObjs is `kilai import-dir` and the drive's upload.

Two layers, kept apart because their callers differ:
  * `leaf_content` — the bytes a LEAF is: its own sealed content, or the content a cleartext stack-filed
    wrapper names, or a public (cleartext) leaf as is. `book_context.environment_files` (the codebook as an
    environment) stops here: a codebook's `.yobj` files are files.
  * `plan` / `read` / `materialize` — the APPLIED view: records become the files they describe.

Never applied: any path with a segment starting with `.` (`/.links/`, `/.ytypes/`, `/.memory/`, dot-files),
a record whose source is in ANOTHER book (not this book's bytes to serve), a record whose `source.ypath` is
malformed, and a record whose applied name is already taken by a plain leaf (the plain leaf IS that file).
Each is named in `skipped`, never silently dropped.

Reads only: a duck-typed `store` (`get`, optionally `read_batch`) and an `unseal(kuri, raw) -> bytes`.
"""
from __future__ import annotations

import json
import mimetypes
import os
import shutil
import tempfile
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Optional

from . import navigate

Unseal = Callable[[str, bytes], bytes]

TOO_LARGE = object()            # `leaf_content`'s answer for a chunked blob: stream it, never one buffer

SKIP_DOT = "a dot-folder or dot-file is never applied"
SKIP_CROSS_BOOK = "a record whose source is in another book (not this book's bytes)"
SKIP_BAD_SOURCE = "a record whose source.ypath is malformed"
SKIP_UNREADABLE = "the leaf could not be read or unsealed"
SKIP_SHADOWED = "its applied name is taken by a plain leaf"
SKIP_REF_CHAIN = "a site_ref whose target is itself a site_ref (no chains, no cycles)"
SKIP_WITHHELD = "non_distributable — never part of a published view"
SKIP_FOLDER_UNJUDGED = "a record or licence in its folder would not read — the folder is withheld whole"
SKIP_REPORT = "an archive process report is not a file of a published view"
SKIP_BAD_REF = "a site_ref whose target is malformed: no kuri, a path that is not a plain path, or a folder"
SKIP_FOLDER_NAME = "its applied name is also a folder of the view"
SKIP_DUPLICATE = "a second leaf of the same name in one folder"


@dataclass(frozen=True)
class Entry:
    """One file of the applied view. `path` is relative to the applied folder (`/images/a.jpg`); `leaf` is
    the tree path it comes from (`/images/a.jpg.yobj`). `source_kuri` is set for an applied record (the
    content it names) and None for a plain leaf, whose bytes are `leaf_content` of `leaf_kuri`."""
    path: str
    leaf: str
    leaf_kuri: str
    source_kuri: Optional[str]
    mime: str
    size: Optional[int]

    @property
    def record(self) -> bool:
        return self.source_kuri is not None


def guess_mime(name: str) -> str:
    return mimetypes.guess_type(name)[0] or "application/octet-stream"


def applied_name(leaf_name: str) -> str:
    """`photo.jpg.yobj` → `photo.jpg`, `x.yobj` → `x`: the name a record takes once applied. Only a leaf
    named exactly `.yobj` keeps its name (nothing would be left) — and a dot-name is never applied anyway."""
    return leaf_name[:-5] if leaf_name.endswith(".yobj") and len(leaf_name) > 5 else leaf_name


def leaf_content(store: Any, kuri: str, raw: bytes, unseal: Unseal):
    """The bytes a leaf IS — `bytes`, `TOO_LARGE` for a chunked blob, or None when it will not open.

    A leaf is its own sealed content (kilai), or a cleartext wrapper naming content elsewhere (stack-filed),
    or a PUBLIC leaf (cleartext JSON, not a wrapper)."""
    from .chunked import ChunkedBlobError
    try:
        edge = navigate.leaf_source(raw)
    except ValueError:
        edge = None
    if edge is not None:                       # a cleartext wrapper: the file is the content it names
        try:
            inner = bytes(store.get(edge[1]))
            return unseal(edge[1], inner)
        except ChunkedBlobError:
            return TOO_LARGE
        except Exception:  # noqa: BLE001
            return None
    try:
        return unseal(kuri, bytes(raw))
    except ChunkedBlobError:
        return TOO_LARGE
    except Exception:  # noqa: BLE001
        try:                                    # a PUBLIC leaf (cleartext JSON, not a wrapper)
            json.loads(bytes(raw).decode("utf-8"))
            return bytes(raw)
        except (ValueError, UnicodeDecodeError):
            return None


def fetch(store: Any, kuris: Iterable[str]) -> dict:
    """`{kuri: raw bytes}` — one batch where the store has one, `get` for the rest; a kuri that cannot be
    fetched maps to the exception that said so."""
    wanted = [k for k in dict.fromkeys(kuris) if k]
    got: dict = {}
    batch = getattr(store, "read_batch", None)
    if batch is not None and wanted:
        try:
            got.update(batch(wanted) or {})
        except Exception:  # noqa: BLE001 — a failed batch falls back to singles, which carry the real error
            pass
    for k in wanted:
        if k not in got:
            try:
                got[k] = bytes(store.get(k))
            except Exception as e:  # noqa: BLE001
                got[k] = e
    return got


def _record_of(store: Any, kuri: str, raw: Any, unseal: Unseal) -> Optional[dict]:
    """The yObj a `.yobj` leaf holds, cleartext or sealed; None when it is not a JSON object."""
    for attempt in ("clear", "sealed"):
        try:
            data = bytes(raw) if attempt == "clear" else unseal(kuri, bytes(raw))
            obj = json.loads(bytes(data).decode("utf-8"))
        except Exception:  # noqa: BLE001 — not this form; try the other
            continue
        return obj if isinstance(obj, dict) else None
    return None


def _dotted(path: str) -> bool:
    return any(seg.startswith(".") for seg in path.strip("/").split("/") if seg)


def _walk(store: Any, folder_kuri: str):
    """`(path relative to the folder, (leaf kuri, size))` for every leaf under `folder_kuri` — a leaf's
    `label` is its ABSOLUTE book path, so the relative path is rebuilt from the last segment of each.

    A dot-folder is yielded once, as itself with kuri None, and never descended into: nothing under it is
    ever applied, so its listings are not worth reading."""
    stack = [("", folder_kuri)]
    while stack:
        base, kuri = stack.pop()
        for c in navigate.children(store, kuri):
            seg = str(c.label or c.name).rstrip("/").rsplit("/", 1)[-1]
            if c.is_folder:
                if seg.startswith("."):
                    yield f"{base}/{seg}/", (None, None)
                elif c.kuri:
                    stack.append((f"{base}/{seg}", c.kuri))
            elif c.kuri:
                yield f"{base}/{seg}", (c.kuri, c.size)


def _is_ref(rec: Optional[dict]) -> bool:
    from .schema import ytype_name
    return isinstance(rec, dict) and ytype_name(str(rec.get("ytype") or "")) == "site_ref"


def _ref_entry(store: Any, path: str, target: str, rec: dict, unseal: Unseal, book_uuid: str):
    """The Entry a `site_ref` applies to, or the reason it does not: the ref names its target LEAF by kuri;
    that leaf is a record (→ the content it names, in this book), a plain leaf (→ itself), never a ref."""
    from .drive_link import ScopeError, normalize_scope
    from .tree import LIST_YTYPE
    tk = rec.get("target_kuri")
    if not isinstance(tk, str) or not tk:
        return SKIP_BAD_REF
    try:
        normalize_scope(str(rec.get("target_path") or ""))     # a dot-path or a climb was never a valid target
    except ScopeError:
        return SKIP_BAD_REF
    try:
        raw = store.get(tk)
    except Exception:  # noqa: BLE001
        return SKIP_UNREADABLE
    inner = _record_of(store, tk, raw, unseal)
    if _is_ref(inner):
        return SKIP_REF_CHAIN
    if isinstance(inner, dict) and inner.get("ytype") == LIST_YTYPE:   # a folder's listing is not a file
        return SKIP_BAD_REF
    if isinstance(inner, dict) and inner.get("non_distributable"):     # the target record's own marker
        return SKIP_WITHHELD
    if isinstance(inner, dict) and inner.get("ytype") == "/ytypes/archive_process_report/":
        return SKIP_REPORT                                              # a report is never a site's file
    try:
        edge = navigate.leaf_source(inner) if inner is not None else None
    except ValueError:
        return SKIP_BAD_SOURCE
    if edge is None:
        return Entry(target, path, tk, None, guess_mime(target), None)
    if edge[0] != book_uuid:
        return SKIP_CROSS_BOOK
    src = inner.get("source") or {}
    return Entry(target, path, tk, edge[1], str(src.get("mime_type") or "") or guess_mime(target),
                 src.get("size") if isinstance(src.get("size"), int) else None)


def plan(store: Any, folder_kuri: Optional[str], unseal: Unseal, *, book_uuid: str,
         withhold: bool = False) -> tuple:
    """`(entries {applied path: Entry}, skipped {tree path: why})` for the folder at `folder_kuri`.

    Reads every folder listing once, every `.yobj` leaf once (to see whether it is a record) and, for each
    `site_ref`, its target leaf once (to see what it applies to); never reads a plain leaf's bytes or a
    record's content — that is `read`'s job, one file at a time.

    `withhold=True` is the PUBLISHABLE view (a site, a share): what `content.distributable` marks
    non_distributable is dropped, judged per folder exactly as the drive's read links judge it — and FAILING
    CLOSED: a folder with any `.yobj` or `*.license.md` that will not read or parse is withheld whole (a report
    nobody could read is a marker nobody saw). Archive process reports are not files of a published view. A
    ref's target is judged by its own record's `non_distributable` in every view (`_ref_entry`); the target
    folder's reports are judged when the ref is WRITTEN (`content.site.target_distributable`)."""
    if not folder_kuri:
        return {}, {}
    leaves: dict = {}
    skipped: dict = {}
    dupes: set = set()
    for p, v in _walk(store, folder_kuri):
        if p in leaves:
            dupes.add(p)
            continue
        leaves[p] = v
    for p in dupes:                              # which of two same-named leaves is "the" file? neither
        leaves.pop(p, None)
        skipped[p] = SKIP_DUPLICATE
    entries: dict = {}
    records: list = []
    for path in sorted(leaves):
        kuri, size = leaves[path]
        if _dotted(path):
            skipped[path.rstrip("/")] = SKIP_DOT
        elif path.endswith(".yobj") and applied_name(path.rsplit("/", 1)[-1]) != path.rsplit("/", 1)[-1]:
            records.append(path)
        else:
            entries[path] = Entry(path, path, kuri, None, guess_mime(path), _size(size))
    raw = fetch(store, [leaves[p][0] for p in records])
    for path in records:
        kuri, size = leaves[path]
        got = raw.get(kuri)
        if got is None or isinstance(got, Exception):
            skipped[path] = SKIP_UNREADABLE
            continue
        rec = _record_of(store, kuri, got, unseal)
        if rec is None:                         # neither cleartext nor sealed JSON: not a yObj we can read
            skipped[path] = SKIP_UNREADABLE
            continue
        try:
            edge = navigate.leaf_source(rec) if rec is not None else None
        except ValueError:
            skipped[path] = SKIP_BAD_SOURCE
            continue
        folder, name = path.rsplit("/", 1)
        target = f"{folder}/{applied_name(name)}"
        if _is_ref(rec):
            if target in entries:
                skipped[path] = f"{SKIP_SHADOWED} ({target})"
                continue
            got_ref = _ref_entry(store, path, target, rec, unseal, book_uuid)
            if isinstance(got_ref, str):
                skipped[path] = got_ref
            else:
                entries[target] = got_ref
            continue
        if edge is None:                        # a pure-metadata yObj: it stays the file it is
            entries[path] = Entry(path, path, kuri, None, "application/json", _size(size))
            continue
        if edge[0] != book_uuid:
            skipped[path] = SKIP_CROSS_BOOK
            continue
        if target in entries:
            skipped[path] = f"{SKIP_SHADOWED} ({target})"
            continue
        src = rec.get("source") or {}
        mime = str(src.get("mime_type") or "") or guess_mime(target)
        nbytes = src.get("size") if isinstance(src.get("size"), int) else None
        entries[target] = Entry(target, path, kuri, edge[1], mime, nbytes)
    folders = {p.rsplit("/", 1)[0] for p in entries}
    folders |= {f for p in list(folders) for f in _ancestors(p)}
    for p in [p for p in entries if p in folders]:
        skipped[entries.pop(p).leaf] = SKIP_FOLDER_NAME
    if withhold:
        entries, skipped = _withhold(store, leaves, entries, skipped, unseal, dupes=dupes)
    return entries, skipped


def _ancestors(folder: str) -> list:
    segs = [x for x in folder.strip("/").split("/") if x]
    return ["/" + "/".join(segs[:i]) for i in range(1, len(segs))]


def _size(size) -> Optional[int]:
    return int(size) if size is not None else None


def _withhold(store: Any, leaves: dict, entries: dict, skipped: dict, unseal: Unseal, *, dupes=()) -> tuple:
    """Judge every folder of the view as the drive's read links do (`distributable.withheld`). The judged
    leaves are every `.yobj` and `*.license.md` of a folder that is not itself a dot-folder — DOT-NAMED ones
    included, as the drive includes them — and a folder whose judged leaf is duplicated, unreadable or
    unparseable is withheld whole: two copies of a report are a report nobody can say was read (the #805 gate)."""
    from . import distributable

    def judged_leaf(p: str) -> bool:
        folder = p.rsplit("/", 1)[0]
        return not _dotted(folder) and (p.endswith(".yobj") or p.endswith(".license.md"))
    by_folder: dict = {}
    for path in leaves:
        if path.endswith("/") or _dotted(path.rsplit("/", 1)[0]):
            continue
        folder, name = path.rsplit("/", 1)
        by_folder.setdefault(folder, []).append(name)
    judged = [p for p in leaves if not p.endswith("/") and judged_leaf(p)]
    raw = fetch(store, [leaves[p][0] for p in judged])
    records: dict = {}
    licences: dict = {}
    broken: set = {p.rsplit("/", 1)[0] for p in dupes if judged_leaf(p)}
    for p in judged:
        folder, name = p.rsplit("/", 1)
        got = raw.get(leaves[p][0])
        if got is None or isinstance(got, Exception):
            broken.add(folder)
            continue
        if name.endswith(".license.md"):
            text = leaf_content(store, leaves[p][0], got, unseal)
            if not isinstance(text, (bytes, bytearray)):
                broken.add(folder)
                continue
            licences.setdefault(folder, {})[name] = bytes(text).decode("utf-8", "replace")
            continue
        rec = _record_of(store, leaves[p][0], got, unseal)
        if rec is None:
            broken.add(folder)
            continue
        records.setdefault(folder, {})[name] = rec
    refused: set = set()
    for folder, names in by_folder.items():
        if folder in broken:
            refused.update(f"{folder}/{n}" for n in names)
            continue
        refused.update(f"{folder}/{n}" for n in distributable.withheld(names, records.get(folder, {}),
                                                                       licences.get(folder, {})))
    out: dict = {}
    skipped = dict(skipped)
    for path, e in entries.items():
        folder, name = e.leaf.rsplit("/", 1)
        rec = records.get(folder, {}).get(name)
        if e.leaf in refused:
            skipped[e.leaf] = SKIP_FOLDER_UNJUDGED if folder in broken else SKIP_WITHHELD
            continue
        if isinstance(rec, dict) and rec.get("ytype") == distributable.REPORT_YTYPE:
            skipped[e.leaf] = SKIP_REPORT
            continue
        out[path] = e
    return out, skipped


def content_kuri(store: Any, entry: Entry, *, book_uuid: str) -> str:
    """The kuri of the bytes an applied file IS. A record's is the content it names (checked to be this
    book's in `plan`); a plain leaf's is its own kuri, or — when it is a cleartext stack-filed wrapper — the
    content the wrapper names, which must be THIS book's: `navigate.content_kuri_of` raises `NotInTree` for
    another book's, so a wrapper at a plain name can never reach across books (the W0 gate's B2)."""
    if entry.source_kuri is not None:
        return entry.source_kuri
    return navigate.content_kuri_of(store, entry.leaf_kuri, book_uuid=book_uuid)


def read(store: Any, entry: Entry, unseal: Unseal, *, book_uuid: str):
    """The bytes of one applied file — `bytes`, `TOO_LARGE` (a chunked blob: stream `content_kuri`), or
    None when it will not open (including a wrapper naming another book's content)."""
    from .chunked import ChunkedBlobError
    raw = None
    try:
        if entry.source_kuri is None:
            raw = store.get(entry.leaf_kuri)
            ck = navigate.content_kuri_of(store, entry.leaf_kuri, raw, book_uuid=book_uuid)
        else:
            ck = entry.source_kuri
    except Exception:  # noqa: BLE001 — NotInTree (another book), a malformed ypath, an unreadable leaf
        return None
    if entry.source_kuri is None and ck == entry.leaf_kuri:     # its own content, or a public leaf
        try:
            return leaf_content(store, ck, raw, unseal)
        except Exception:  # noqa: BLE001
            return None
    try:
        return unseal(ck, bytes(store.get(ck)))
    except ChunkedBlobError:
        return TOO_LARGE
    except Exception:  # noqa: BLE001
        return None


def safe_relpath(path: str) -> Optional[str]:
    """A tree path as a relative filesystem path, or None when it could escape or is not a plain name."""
    segs = path.strip("/").split("/")
    if not segs or any(s in ("", ".", "..") or "\\" in s or any(ord(c) < 32 for c in s) for s in segs):
        return None
    return os.path.join(*segs)


@dataclass(frozen=True)
class Materialized:
    dest: str
    files: tuple
    bytes_written: int
    skipped: dict


class _CaseNames:
    """The paths written so far, as a case-insensitive filesystem sees them: a new path clashes when it equals
    a written file or folder but for case, when one of its folders equals a written FILE, or when one of its
    folders is a written folder spelled differently (`Dir/` and `dir/` would merge)."""

    def __init__(self):
        self.files: set = set()
        self.dirs: dict = {}                     # lowercased folder → its first spelling

    def clashes(self, rel: str) -> bool:
        low = rel.lower()
        if low in self.files or low in self.dirs:
            return True
        segs = rel.split(os.sep)
        for i in range(1, len(segs)):
            d = os.sep.join(segs[:i])
            if d.lower() in self.files or self.dirs.get(d.lower(), d) != d:
                return True
        return False

    def add(self, rel: str) -> None:
        self.files.add(rel.lower())
        segs = rel.split(os.sep)
        for i in range(1, len(segs)):
            d = os.sep.join(segs[:i])
            self.dirs.setdefault(d.lower(), d)


def _identity(path: str):
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


def _protected(cwd: str, home: str) -> set:
    """(device, inode) of every directory `materialize` must never replace: the filesystem root, the home
    directory and its ancestors, the working directory and its ancestors."""
    out = set()
    for start in (cwd, home):
        p = os.path.realpath(start)
        while True:
            ident = _identity(p)
            if ident is not None:
                out.add(ident)
            parent = os.path.dirname(p)
            if parent == p:
                break
            p = parent
    return out


def _refuse_dest(dest: str) -> None:
    """Refuse a destination that IS — by (device, inode), never by spelling — the filesystem root, the home
    directory or one of its ancestors, the working directory or one of its ancestors; and anything that exists
    but is not a plain directory. Strings lie: `//home`, `/Users/X` vs `/users/x` on a case-insensitive disk,
    and a path through a symlink all name the same directory (the W0 gate's R1)."""
    if os.path.lexists(dest) and (os.path.islink(dest) or not os.path.isdir(dest)):
        raise ValueError(f"{dest!r} exists and is not a directory")
    ident = _identity(dest)
    if ident is None:
        return                                   # does not exist yet: nothing to replace
    if ident in _protected(os.getcwd(), os.path.expanduser("~")):
        raise ValueError(f"refusing to materialize over {dest!r} — give it a directory of its own")


def materialize(store: Any, folder_kuri: Optional[str], unseal: Unseal, dest: str, *, book_uuid: str,
                open_blob: Optional[Callable[[str], Iterable[bytes]]] = None) -> Materialized:
    """Write the applied view of `folder_kuri` to `dest`, all-or-nothing: everything lands in a fresh staging
    directory beside `dest`; the old `dest` (if any) is RENAMED aside, the staging directory renamed into
    place, and only then is the old one deleted — a failure at any step puts the old tree back (the W0 gate's
    B1). A chunked blob is streamed through `open_blob(content kuri)` when given, otherwise SKIPPED and named;
    a file that will not open, or a path that cannot be a file (unsafe, or equal to another but for case), is
    skipped and named — the caller decides whether a skip is fatal."""
    if not dest:
        raise ValueError("materialize needs a destination directory")
    if any(seg == ".." for seg in str(dest).replace("\\", "/").split("/")):
        raise ValueError(f"a destination never climbs ('..'): {dest!r}")
    absdest = os.path.abspath(dest)
    _refuse_dest(absdest)                        # the guard judges EXACTLY the path that will be replaced
    parent, base = os.path.dirname(absdest), os.path.basename(absdest)
    entries, skipped = plan(store, folder_kuri, unseal, book_uuid=book_uuid)
    skipped = dict(skipped)
    os.makedirs(parent, exist_ok=True)
    staging = tempfile.mkdtemp(prefix=f".{base}.applied-", dir=parent)
    # mkdtemp's 0700 would become the materialized root's mode. A fixed 0755 (not `0o777 & ~umask`: reading the
    # umask means setting it, process-wide, racing every other thread) — the files keep their own modes.
    os.chmod(staging, 0o755)
    written, total, names = [], 0, _CaseNames()
    try:
        for path in sorted(entries):
            e = entries[path]
            rel = safe_relpath(path)
            if rel is None:
                skipped[e.leaf] = "unsafe path for a directory"
                continue
            if names.clashes(rel):
                skipped[e.leaf] = "equal to another file or folder but for case (not every filesystem can hold both)"
                continue
            data = read(store, e, unseal, book_uuid=book_uuid)
            if data is None:
                skipped[e.leaf] = SKIP_UNREADABLE
                continue
            if data is TOO_LARGE and open_blob is None:
                skipped[e.leaf] = "too large (a chunked blob) and no streaming reader was given"
                continue
            target = os.path.join(staging, rel)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            n = 0
            with open(target, "wb") as f:
                if data is TOO_LARGE:
                    for chunk in open_blob(content_kuri(store, e, book_uuid=book_uuid)):
                        f.write(chunk)
                        n += len(chunk)
                else:
                    f.write(data)
                    n = len(data)
            names.add(rel)
            written.append(path)
            total += n
        backup = None
        if os.path.lexists(absdest):
            backup = tempfile.mkdtemp(prefix=f".{base}.previous-", dir=parent)
            os.rmdir(backup)                     # a fresh unused NAME; rename needs it absent
            os.rename(absdest, backup)
        try:
            os.rename(staging, absdest)
        except BaseException:
            if backup is not None:
                os.rename(backup, absdest)
            raise
        if backup is not None:
            shutil.rmtree(backup, ignore_errors=True)     # ours alone: a fresh name made above
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return Materialized(dest=absdest, files=tuple(written), bytes_written=total, skipped=skipped)
