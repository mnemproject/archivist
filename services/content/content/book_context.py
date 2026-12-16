"""A book as CONTEXT, and a codebook as an ENVIRONMENT — built by root, refreshed by kuri.

The concierge processes a mail inside one project: the project's CODEBOOK is its working environment (its
`PROCESSING.md`, skills, templates and code, materialized as files), and the project's DATABOOK is the
context it reasons over. This module builds both, from any content store and a root kuri:

- `snapshot(store, root, unseal)` — the databook as context: every FOLDER's listing (names, types, sizes,
  counts) and every LEAF's entry (kuri, ytype, size), with the parsed yObj attached to each `.yobj` leaf.
  NO FILE BYTES: a raw leaf contributes its listing entry and nothing else. The structure is the point —
  it is how a reader knows where things already live.
- `patch(previous, store, new_root, unseal)` — the same snapshot at a later root, re-reading ONLY the leaves
  whose kuris changed: `treediff.diff_trees` prunes every unchanged subtree by folder kuri, and only the
  folders on the changed paths are re-listed. It also returns the change set, which is what a session that
  already holds the previous snapshot applies to its context.
- `environment_files(store, root, unseal)` / `environment_tar` — the codebook as files (code and
  instructions, so here the BYTES are the point), plus the `{path: kuri}` manifest that lets a later
  materialization fetch only the files that changed.

A `.yobj` leaf is read by the rule every reader here uses: the leaf's raw bytes are parsed first — a
stack-filed record is a CLEARTEXT yObj whose `source.ypath` names its content elsewhere, and reading it
"through" would return the media instead of the record — and only bytes that do not parse are unsealed with
the book key (a kilai-staged record is sealed content). What will not open is recorded as unreadable, never
guessed at.

Reads only: a duck-typed `store` (`get`, optionally `read_batch`) and an `unseal(kuri, raw) -> bytes`.
"""
from __future__ import annotations

import io
import json
import tarfile
import time
from typing import Any, Callable, Iterable, Optional

from . import applied
from .navigate import NotInTree, children, resolve
from .treediff import ADDED, MODIFIED, REMOVED, RENAMED, diff_trees

FORMAT = "mnem-book-context/1"
Unseal = Callable[[str, bytes], bytes]


def _seg(label: str) -> str:
    return (label or "").rstrip("/").rsplit("/", 1)[-1]


def _join(folder: str, seg: str) -> str:
    return (folder.rstrip("/") or "") + "/" + seg


def _listing(store: Any, folder_kuri: str, folder: str) -> list:
    out = []
    for c in children(store, folder_kuri):
        item = {"name": _seg(c.label or c.name), "folder": bool(c.is_folder), "ytype": c.ytype,
                "size": int(c.size or 0), "kuri": c.kuri}
        if c.is_folder and c.leaf_count is not None:
            item["leaf_count"] = int(c.leaf_count)
        out.append(item)
    return out


def walk(store: Any, root: str) -> tuple:
    """`(folders, leaves)` for the whole tree under `root`: `folders[path] = listing`,
    `leaves[path] = {kuri, ytype, size}`. One `store.get` per folder; leaves are not read."""
    folders: dict = {}
    leaves: dict = {}
    stack = [("/", root)]
    while stack:
        path, kuri = stack.pop()
        items = _listing(store, kuri, path)
        folders[path] = items
        for it in items:
            child = _join(path, it["name"])
            if it["folder"]:
                if it["kuri"]:
                    stack.append((child, it["kuri"]))
            else:
                leaves[child] = {"kuri": it["kuri"], "ytype": it["ytype"], "size": it["size"]}
    return folders, leaves


_fetch = applied.fetch                  # one batched read, singles for the rest (content.applied)
_file_bytes = applied.leaf_content      # the bytes a leaf IS — the one rule, in content.applied
_TOO_LARGE = applied.TOO_LARGE


def _parse_yobj(raw: bytes, kuri: str, unseal: Unseal):
    try:
        obj = json.loads(bytes(raw).decode("utf-8"))
        if isinstance(obj, dict):
            return obj
    except (ValueError, UnicodeDecodeError):
        pass
    try:
        obj = json.loads(unseal(kuri, bytes(raw)).decode("utf-8"))
    except Exception as e:  # noqa: BLE001 — wrong key, a chunked manifest, not JSON
        return {"_unreadable": type(e).__name__}
    return obj if isinstance(obj, dict) else {"_unreadable": "not a yObj"}


def read_yobjs(store: Any, leaves: dict, unseal: Unseal) -> dict:
    """`{path: yObj}` for every `.yobj` path in `leaves` (`{path: {kuri, …}}`)."""
    paths = [p for p in leaves if p.endswith(".yobj")]
    raw = _fetch(store, [leaves[p]["kuri"] for p in paths])
    out = {}
    for p in paths:
        r = raw.get(leaves[p]["kuri"])
        out[p] = {"_unreadable": type(r).__name__} if isinstance(r, Exception) or r is None \
            else _parse_yobj(r, leaves[p]["kuri"], unseal)
    return out


def snapshot(store: Any, root: str, unseal: Unseal, *, book: str = "", channel: Optional[int] = None) -> dict:
    """The databook as context at `root`."""
    if not root:
        return {"format": FORMAT, "book": book, "channel": channel, "root": None, "folders": {}, "leaves": {},
                "built_at": _now()}
    folders, leaves = walk(store, root)
    for p, y in read_yobjs(store, leaves, unseal).items():
        leaves[p]["yobj"] = y
    return {"format": FORMAT, "book": book, "channel": channel, "root": root, "folders": folders,
            "leaves": leaves, "built_at": _now()}


def _ancestors(path: str) -> list:
    segs = [s for s in path.strip("/").split("/") if s][:-1]
    out = ["/"]
    for i in range(len(segs)):
        out.append("/" + "/".join(segs[: i + 1]))
    return out


def patch(previous: dict, store: Any, new_root: str, unseal: Unseal) -> tuple:
    """`(snapshot at new_root, changes)` from `previous`, re-reading only what changed. `changes` is
    `[{path, change, kuri, from_path?}]` (added | modified | removed | renamed)."""
    old_root = previous.get("root")
    if old_root == new_root:
        return previous, []
    if not old_root or not new_root:
        snap = snapshot(store, new_root, unseal, book=previous.get("book", ""), channel=previous.get("channel"))
        return snap, [{"path": p, "change": ADDED, "kuri": v["kuri"]} for p, v in snap["leaves"].items()]
    diff = diff_trees(store, old_root, new_root)
    leaves = {p: dict(v) for p, v in previous.get("leaves", {}).items()}
    folders = dict(previous.get("folders", {}))
    touched: set = set()
    reread: dict = {}
    changes = []
    for c in diff:
        touched.update(_ancestors(c.path))
        if c.change == REMOVED:
            leaves.pop(c.path, None)
            changes.append({"path": c.path, "change": REMOVED, "kuri": c.from_kuri})
            continue
        if c.change == RENAMED and c.from_path:
            touched.update(_ancestors(c.from_path))
            leaves.pop(c.from_path, None)
        entry = {"kuri": c.to_kuri, "ytype": c.ytype, "size": int(c.size or 0)}
        leaves[c.path] = entry
        reread[c.path] = entry
        rec = {"path": c.path, "change": c.change, "kuri": c.to_kuri}
        if c.from_path:
            rec["from_path"] = c.from_path
        changes.append(rec)
    for p, y in read_yobjs(store, reread, unseal).items():
        leaves[p]["yobj"] = y
    for folder in sorted(touched, key=lambda f: f.count("/")):
        try:
            fk = new_root if folder == "/" else resolve(store, new_root, folder)
            folders[folder] = _listing(store, fk, folder)
        except NotInTree:
            for f in [f for f in folders if f == folder or f.startswith(folder.rstrip("/") + "/")]:
                folders.pop(f, None)
    # a folder that is now listed but was never walked (a whole new subtree) gets its listing too
    for folder, items in list(folders.items()):
        for it in items:
            sub = _join(folder, it["name"])
            if it["folder"] and sub not in folders and it["kuri"]:
                stack = [(sub, it["kuri"])]
                while stack:
                    path, kuri = stack.pop()
                    folders[path] = _listing(store, kuri, path)
                    stack.extend((_join(path, i["name"]), i["kuri"]) for i in folders[path]
                                 if i["folder"] and i["kuri"])
    snap = {"format": FORMAT, "book": previous.get("book", ""), "channel": previous.get("channel"),
            "root": new_root, "folders": folders, "leaves": leaves, "built_at": _now()}
    return snap, changes


def changes_view(snap: dict, changes: list) -> dict:
    """What a session that holds the previous snapshot needs: the change set with each added / modified /
    renamed `.yobj`'s new yObj, and the re-listed folders."""
    out = []
    for c in changes:
        rec = dict(c)
        if c["change"] in (ADDED, MODIFIED, RENAMED):
            leaf = snap["leaves"].get(c["path"]) or {}
            for k in ("ytype", "size", "yobj"):
                if k in leaf:
                    rec[k] = leaf[k]
        out.append(rec)
    folders = sorted({a for c in changes for p in (c["path"], c.get("from_path")) if p for a in _ancestors(p)})
    return {"format": FORMAT, "book": snap.get("book"), "root": snap.get("root"), "changes": out,
            "folders": {f: snap["folders"][f] for f in folders if f in snap["folders"]},
            "removed_folders": [f for f in folders if f not in snap["folders"]]}


def size_report(snap: dict) -> dict:
    raw = json.dumps(snap, separators=(",", ":"))
    return {"folders": len(snap.get("folders", {})), "leaves": len(snap.get("leaves", {})),
            "yobjs": sum(1 for v in snap.get("leaves", {}).values() if "yobj" in v),
            "bytes": len(raw.encode("utf-8")), "approx_tokens": len(raw) // 4}


# ---- the codebook as an environment ----------------------------------------------------------------

def safe_member(path: str) -> bool:
    """A book path that can be a tar member: no empty, `.` or `..` segment and no control characters."""
    segs = path.strip("/").split("/")
    return bool(segs) and all(s not in ("", ".", "..") and not any(ord(c) < 32 for c in s) for s in segs)


SKIPPED_TOO_LARGE = "too large (a chunked blob — read it from the book, not the environment)"
SKIPPED_UNSAFE = "unsafe path for a working directory"


def environment_files(store: Any, root: str, unseal: Unseal, *, only: Optional[Iterable[str]] = None) -> tuple:
    """`(manifest {path: kuri}, files {path: bytes}, unreadable [path], skipped {path: why})` for the codebook
    at `root`. A leaf is its own sealed content (kilai) or a cleartext wrapper naming content elsewhere
    (stack-filed); both are resolved to the file's bytes. A chunked file (a large blob) and a path that
    cannot be a file in a working directory are SKIPPED and named — one of them must not make the whole
    environment unusable (the #801 gate). `only` limits the files READ (the manifest is always whole)."""
    if not root:
        return {}, {}, [], {}
    _folders, leaves = walk(store, root)
    manifest = {p: v["kuri"] for p, v in leaves.items()}
    want = list(only) if only is not None else list(manifest)
    skipped = {p: SKIPPED_UNSAFE for p in want if p in manifest and not safe_member(p)}
    raw = _fetch(store, [manifest[p] for p in want if p in manifest and p not in skipped])
    files, bad = {}, []
    for p in want:
        if p not in manifest or p in skipped:
            continue
        r = raw.get(manifest[p])
        if isinstance(r, Exception) or r is None:
            bad.append(p)
            continue
        data = _file_bytes(store, manifest[p], r, unseal)
        if data is _TOO_LARGE:
            skipped[p] = SKIPPED_TOO_LARGE
        elif data is None:
            bad.append(p)
        else:
            files[p] = data
    return manifest, files, bad, skipped


def environment_tar(files: dict, *, manifest: dict, root: str, removed: Iterable[str] = (),
                    skipped: Optional[dict] = None) -> bytes:
    """A gzip tarball of `files` at their book paths (no leading slash), plus `.mnem-environment.json`
    carrying the root, the full manifest and any removed paths — what a session unpacks as its working
    directory, and what it sends back as `since` next time."""
    buf = io.BytesIO()
    meta = json.dumps({"format": "mnem-environment/1", "root": root, "manifest": manifest,
                       "removed": sorted(removed), "skipped": dict(sorted((skipped or {}).items()))},
                      indent=1).encode("utf-8")
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for path, data in sorted(files.items()):
            if not safe_member(path):
                raise ValueError(f"unsafe tar member {path!r}")
            info = tarfile.TarInfo(name=path.lstrip("/"))
            info.size, info.mtime, info.mode = len(data), 0, 0o644
            tar.addfile(info, io.BytesIO(data))
        info = tarfile.TarInfo(name=".mnem-environment.json")
        info.size, info.mtime, info.mode = len(meta), 0, 0o644
        tar.addfile(info, io.BytesIO(meta))
    return buf.getvalue()


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
