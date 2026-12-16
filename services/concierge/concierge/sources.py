"""Where imported folders come from — the `Source` protocol every source meets (docs/project-concierge-build-plan.md
Part 12b·A), the errors the step tells apart, the survey, and the names a source's items take in a book.

A source is read-only by construction (its module names only the endpoints it may call). It answers:

  * `name` — "dropbox", "gdrive";
  * `status()` — the account, what it can see, the scopes or restrictions that bound it;
  * `survey_roots()` — the folder ids a survey walks (Dropbox: the root; Drive: each listed shared drive);
  * `page(folder_id, cursor)` → `{entries, cursor, has_more}`: a resumable listing of everything below a folder, each
    entry in ONE shape (`entry`);
  * `folder(folder_id)` → `{.tag, id, node, path_lower, path_display, ancestors}` — `node` is the identity the tree
    is keyed by and `ancestors` the nodes above it, root first (nesting is decided on these, within one source);
  * `valid_id(text)` — whether `text` can be one of its folder ids;
  * `refresh(row)` → the item's current `{rev, checksum, size}` when it changed since it was listed, else None (Drive:
    a file edited after listing is re-rowed once instead of failing its checksum; Dropbox pins the revision: None);
  * `open(row)` → a stream (`read(n)`, `close()`, context manager) that checks the row's checksum and size at its
    end when it has them, and raises `Mismatch` when the bytes are not the item listed.

The errors: `NotFound`, `Refused` and `Mismatch` are the ITEM's (a try); `CursorReset` restarts a listing; anything
else — `SourceError` itself, `Throttled` — is the source's (an outage: no try, the next step carries on).
"""
from __future__ import annotations

import hashlib
import os
from collections import Counter
from typing import Optional

from content.record_dest import url_name

SURVEY_DEPTH = 3
SAMPLES = 5
TOP_EXTENSIONS = 5


class SourceError(Exception):
    """The source failed (transport, 5xx, refusal of the whole account) — an outage. Never carries a credential."""


class NotFound(SourceError):
    """No such item (or not one this source may see)."""


class Refused(SourceError):
    """The source will not hand over THIS item (restricted, unsupported, too large to export): the item's fault."""


class Mismatch(SourceError):
    """The bytes are not the item listed (checksum or size)."""


class Skip(Refused):
    """The item is not copied, for good (Google's 10 MB export cap): counted skipped with the reason, never a try."""


class CursorReset(SourceError):
    """The source dropped a listing cursor: the listing starts over."""


class Throttled(SourceError):
    """Rate limited — an outage, never the item's fault."""


ITEM_FAULTS = (NotFound, Refused, Mismatch)


def entry(*, tag: str, id: str, node: str, parent: str, name: str, path_display: str, rev: str = "",
          size: Optional[int] = None, checksum: Optional[dict] = None, modified: Optional[str] = None,
          export: Optional[str] = None, skip: Optional[str] = None, path_lower: Optional[str] = None) -> dict:
    """One listed item in the shape every source gives: `node`/`parent` key the tree, `id` names the item to the
    source, `size`/`checksum` are None when the source cannot say (an export), `skip` a reason it is not copied."""
    return {".tag": tag, "id": id, "node": node, "parent": parent, "name": name, "path_display": path_display,
            "path_lower": path_lower if path_lower is not None else path_display.lower(), "rev": rev, "size": size, "checksum": checksum, "modified": modified,
            "export": export, "skip": skip}


# ---- the survey: a listing → what the operator needs to map folders to projects, never a byte of content -------------

def survey_add(state: dict, entries: list) -> dict:
    """Fold one page of normalized entries into the survey `state` (JSON-safe, kept between steps)."""
    folders = state.setdefault("folders", {})
    totals = state.setdefault("totals", {"files": 0, "bytes": 0, "folders": 0, "not_downloadable": 0})
    for e in entries:
        tag = e.get(".tag")
        lower = str(e.get("path_lower") or "")
        parts = [p for p in lower.split("/") if p]
        if tag == "folder":
            totals["folders"] += 1
            if 0 < len(parts) <= SURVEY_DEPTH:
                f = _folder(folders, lower)
                f["id"], f["path"] = e.get("id"), e.get("path_display") or lower
            continue
        if tag != "file":
            continue
        size = int(e.get("size") or 0)
        totals["files"] += 1
        totals["bytes"] += size
        if e.get("skip"):
            totals["not_downloadable"] += 1
        when = str(e.get("modified") or "")
        name = str(e.get("name") or "")
        ext = os.path.splitext(name)[1].lower().lstrip(".") or "(none)"
        for depth in range(1, min(len(parts) - 1, SURVEY_DEPTH) + 1):
            f = _folder(folders, "/" + "/".join(parts[:depth]))
            f["files"] += 1
            f["bytes"] += size
            if when:
                f["first"] = min(f["first"] or when, when)
                f["last"] = max(f["last"] or when, when)
            f["ext"][ext] = f["ext"].get(ext, 0) + 1
            if len(f["samples"]) < SAMPLES:
                f["samples"].append(name)
    return state


def _folder(folders: dict, lower: str) -> dict:
    return folders.setdefault(lower, {"id": None, "path": lower, "files": 0, "bytes": 0, "first": None, "last": None,
                                      "ext": {}, "samples": []})


def survey_summary(state: dict) -> dict:
    """The survey as the routine reads it: totals, and each folder to depth 3 with its top extensions."""
    out = []
    for lower in sorted((state.get("folders") or {})):
        f = state["folders"][lower]
        top = [k for k, _ in Counter(f["ext"]).most_common(TOP_EXTENSIONS)]
        out.append({"id": f["id"], "path": f["path"], "depth": lower.count("/"), "files": f["files"],
                    "bytes": f["bytes"], "first": f["first"], "last": f["last"], "extensions": top,
                    "samples": list(f["samples"])})
    return {"totals": dict(state.get("totals") or {}), "folders": out}


# ---- names: an item's name → a book path segment, never losing an item to its script ------------------------------

def _short(value: str, what: str) -> str:
    """8 hex of SHA-256 over the WHOLE value: ids in one account share long prefixes (and are case sensitive), so a
    prefix would collide where a hash does not."""
    raw = str(value or "")
    if not raw.strip():
        raise ValueError(f"an item's {what} is needed")
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]


def segment(name: str, item_id: str, *, folder: bool = False) -> str:
    """A url-friendly segment for an item. A stem `url_name` reduces to nothing (a Tamil name, an emoji) becomes
    `item-<8 hex of the id's SHA-256>`; a file keeps its extension; nothing is ever named like a record (`.yobj`).
    The real name is the record's label."""
    stem, ext = (str(name or ""), "") if folder else os.path.splitext(str(name or ""))
    try:
        s = url_name(stem)
    except ValueError:
        s = f"item-{_short(item_id, 'id')}"
    e = ""
    if ext:
        try:
            e = "." + url_name(ext.lstrip("."))
        except ValueError:
            e = ""
    if e == ".yobj":                                     # a file NAMED like a record is never taken for one
        s, e = f"{s}-yobj", ""
    if folder and s.endswith(".yobj"):                   # nor a folder, which would clash with a record's name
        s = s[:-5] + "-yobj"
    return s + e


def rev_segment(seg: str, rev: str) -> str:
    """`report.pdf` → `report-rev-<8 hex of the rev>.pdf`: a new revision lands beside the old, extension last."""
    stem, ext = os.path.splitext(seg)
    return f"{stem}-rev-{_short(rev, 'revision')}{ext}"


def nests(a: dict, b: dict) -> bool:
    """Whether two folders of ONE source nest: the same node, or either is among the other's ancestors."""
    return a["node"] == b["node"] or a["node"] in (b.get("ancestors") or []) or b["node"] in (a.get("ancestors") or [])
