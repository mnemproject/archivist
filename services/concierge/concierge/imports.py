"""Copying a confirmed folder of a source (Dropbox, Google Drive) into its project — the pure parts
(docs/project-concierge-build-plan.md Parts 12 X2b, 12b·A): the manifest a listing folds into, the destination names,
the batches, and the records.

Everything here is a function of its inputs: the hands (app.py) own the I/O — the source, the status store, the import
worktree and the team book's lock. The rules:

  * an item lands at `<project folder>/imports/<source>/<folder>/<its path below the mapped folder>`, each segment
    url-friendly (`sources.segment`: a name a script `url_name` drops becomes `item-<hash of its id>`); folders are
    keyed by their NODE, so a folder or file whose name collides with a sibling's is numbered, never merged and never
    overwritten; an item whose parent is not in the walk is never placed (a breadth-first source lists parents first);
  * an item its source cannot hand over, or one over MAX_FILE_BYTES, is skipped with the reason;
  * a batch is at most MAX_BATCH_FILES files or MAX_BATCH_BYTES, or ONE larger file alone, and only what the time left
    in the step covers at the measured rate;
  * "already copied" is decided from the BOOK (`resolve_dest` reads the provenance at the destination and its
    numbered siblings), so a crash between a commit and the manifest update never copies a file twice; a new
    revision of a copied file lands beside it (`dropbox.rev_segment`).
"""
from __future__ import annotations

import mimetypes
from typing import Callable, Optional

from content import project_folder as pf
from content.leaf import build_document_leaf

from . import sources as src

MAX_BATCH_FILES = 50
MAX_BATCH_BYTES = 2 * 1024 ** 3
MAX_FILE_BYTES = 10 * 1024 ** 3                    # v1 ceiling, to be revised from the measured rate (X5)
MAX_TRIES = 3
STEP_SECONDS = 20 * 60                             # no new file is started after this
LEASE_SECONDS = 45 * 60                            # longer than the hands' 40-minute request timeout
START_RATE = 10 * 1024 ** 2                        # bytes a second, until a batch has been measured
EXPORT_ESTIMATE = 10 * 1024 ** 2                   # an export's size before it is made (Google's export cap)
LIST_PAGES_PER_STEP = 25
SHARD = 500                                        # manifest rows per status-store object
MAX_NUMBERING = 1000


def new_state(entry: dict, now: str) -> dict:
    """The import's working state (status store): the listing cursor, the folder names given so far, the counts."""
    root = str(entry["node"])
    return {"phase": "listing", "cursor": None, "shards": 0, "folders": {root: str(entry["dest"])},
            "folder_names": {str(entry["dest"]): root}, "taken": {}, "rate": 0, "started_at": now,
            "counts": {"total": 0, "done": 0, "skipped": 0, "failed": 0, "bytes_done": 0}}


def numbered(seg: str, n: int, *, folder: bool = False) -> str:
    """`plan.pdf` → `plan-2.pdf`; a folder `notes` → `notes-2` (a folder's dots are not an extension)."""
    if folder or "." not in seg:
        return f"{seg}-{n}"
    stem, ext = seg.rsplit(".", 1)
    return f"{stem}-{n}.{ext}"


def _path_keyed(node: str) -> bool:
    """Dropbox keys its tree by path (`/a/b`), so a folder's parent is its path's parent; Drive keys it by id."""
    return isinstance(node, str) and node.startswith("/")


def _folder_dest(state: dict, node: str, display: str, parent: Optional[str]) -> Optional[str]:
    """The book folder an item's folder lands in, keyed by its NODE — two folders that name alike (siblings in
    Drive, or names differing in case) get two book folders, numbered, never one. None when the folder is outside
    the import's walk (its parent chain never reaches the import's root)."""
    folders, names = state["folders"], state["folder_names"]
    if node in folders:
        return folders[node]
    if parent in folders:
        parent_dest = folders[parent]
    elif _path_keyed(parent or ""):                    # Dropbox: a folder named before its parent — the parent first
        parent_dest = _folder_dest(state, parent, display.rpartition("/")[0], parent.rpartition("/")[0])
        if parent_dest is None:
            return None
    else:
        return None
    seg = src.segment(display.rpartition("/")[2], node, folder=True)
    dest, n = f"{parent_dest}/{seg}", 2
    while dest in names and names[dest] != node:
        if n > MAX_NUMBERING:
            raise ValueError(f"too many folders named like {display!r}")
        dest, n = f"{parent_dest}/{numbered(seg, n, folder=True)}", n + 1
    folders[node], names[dest] = dest, node
    return dest


def row_key(row: dict) -> str:
    """A manifest row's identity in a step: the item's id, and the export format for an export (a Doc is two rows)."""
    return row["id"] + (f"#{row['export']}" if row.get("export") else "")


def fold_page(state: dict, entry: dict, entries: list) -> list:
    """One page of the import folder's listing (`sources.entry` shape) → the manifest rows it adds (files only;
    folders only name things). An item outside the walk, or a deleted entry, adds nothing."""
    rows = []
    for e in sorted(entries, key=lambda x: (x.get(".tag") != "folder", len(str(x.get("path_display") or "")))):
        tag, display = e.get(".tag"), str(e.get("path_display") or "")
        if tag == "folder":
            _folder_dest(state, str(e["node"]), display, e.get("parent"))
            continue
        if tag != "file":
            continue
        parent = str(e.get("parent") or "")
        parent_dest = _folder_dest(state, parent, display.rpartition("/")[0],
                                   parent.rpartition("/")[0] if _path_keyed(parent) else None)
        if parent_dest is None:
            continue
        seg = src.segment(str(e.get("name") or display.rpartition("/")[2]), str(e["id"]) + (e.get("export") or ""))
        dest, n = f"{parent_dest}/{seg}", 2
        while dest in state["taken"]:
            if n > MAX_NUMBERING:
                raise ValueError(f"too many files named like {display!r}")
            dest, n = f"{parent_dest}/{numbered(seg, n)}", n + 1
        state["taken"][dest] = 1
        size = None if e.get("size") is None else int(e["size"])
        row = {"id": str(e["id"]), "rev": str(e.get("rev") or ""), "name": str(e.get("name") or ""),
               "path_display": display, "size": size, "checksum": e.get("checksum"), "modified": e.get("modified"),
               "export": e.get("export"), "dest": dest, "state": "pending", "tries": 0}
        row["key"] = row_key(row)
        if e.get("skip"):
            row.update({"state": "skipped", "why": str(e["skip"])[:300]})
        elif size is not None and size > MAX_FILE_BYTES:
            row.update({"state": "skipped", "why": f"over the {MAX_FILE_BYTES // 1024 ** 3} GB ceiling"})
        if len(dest) + 5 > pf.PATH_CHARS or len(display) > pf.PATH_CHARS:
            row.update({"state": "skipped", "why": f"its path is over {pf.PATH_CHARS} characters"})
        state["counts"]["total"] += 1
        if row["state"] == "skipped":
            state["counts"]["skipped"] += 1
        rows.append(row)
    return rows


def recount(shards) -> dict:
    """The counts, from the manifest itself — never carried across steps, so a crash between saves cannot skew
    them."""
    c = {"total": 0, "done": 0, "skipped": 0, "failed": 0, "bytes_done": 0}
    for rows in shards:
        for r in rows:
            c["total"] += 1
            if r["state"] in ("done", "skipped", "failed"):
                c[r["state"]] += 1
            if r["state"] == "done":
                c["bytes_done"] += int(r["size"] or 0)
    return c


def plan_batch(pending: list, *, seconds_left: float, rate: float) -> list:
    """The next batch: in manifest order, at most MAX_BATCH_FILES files or MAX_BATCH_BYTES, or one larger file on
    its own — and only what `seconds_left` covers at `rate` bytes a second (nothing when not even one fits)."""
    rate = rate if rate > 0 else START_RATE
    out, total = [], 0
    for row in pending:
        size = int(row["size"]) if row.get("size") is not None else EXPORT_ESTIMATE
        if out and (len(out) >= MAX_BATCH_FILES or total + size > MAX_BATCH_BYTES):
            break
        if (total + size) / rate > seconds_left:
            break
        out.append(row)
        total += size
        if size > MAX_BATCH_BYTES:
            break
    return out


def resolve_dest(record_at: Callable[[str], Optional[dict]], row: dict) -> Optional[str]:
    """`resolve_name`, read at the RECORD path (`<name>.yobj`); returns the name (no `.yobj`) or None."""
    return resolve_name(lambda name: record_at(name + ".yobj"), row)


def _same_item(prov: dict, row: dict) -> bool:
    return prov.get("id") == row["id"] and (prov.get("export") or None) == (row.get("export") or None)


def resolve_name(record_at: Callable[[str], Optional[dict]], row: dict) -> Optional[str]:
    """Where `row` lands, decided from the BOOK: None when the destination (or a numbered sibling, or its revision
    name) already holds this exact item — id, export and revision; the revision name when it holds another revision
    of it; the next free numbered name when it holds something else."""
    base = row["dest"]
    candidates = [base] + [numbered(base.rpartition("/")[2], n) for n in range(2, MAX_NUMBERING)]
    folder = base.rpartition("/")[0]
    rev_name = f"{folder}/{src.rev_segment(base.rpartition('/')[2], row['rev'])}" if row.get("rev") else None
    for i, cand in enumerate(candidates):
        path = cand if i == 0 else f"{folder}/{cand}"
        rec = record_at(path)
        if rec is None:
            return path
        prov = ((rec.get("provenance") or {}).get("source") or {}) if isinstance(rec, dict) else {}
        if _same_item(prov, row):
            if prov.get("rev") == row["rev"]:
                return None
            if rev_name:
                have = record_at(rev_name)
                hp = ((have or {}).get("provenance") or {}).get("source") or {}
                if have is None:
                    return rev_name
                if _same_item(hp, row) and hp.get("rev") == row["rev"]:
                    return None
    raise ValueError(f"no free name for {base}")


def mime_of(name: str) -> str:
    return mimetypes.guess_type(name)[0] or "application/octet-stream"


def build_record(book_uuid: str, put: dict, row: dict, dest: str, *, source: str, import_id: str,
                 now: str) -> dict:
    """The copied item's record (`imported_file`): a document leaf whose uuid derives from its DESTINATION, where it
    came from, and the organization's own material — `non_distributable` until the custodian says otherwise."""
    name = row["name"] or row["path_display"].rpartition("/")[2]
    rec = build_document_leaf(book_uuid, put["kuri"], mime_type=mime_of(name), native_path=dest, label=name,
                              description=f"copied from the organization's {source}: {row['path_display']}"[:1000])
    rec["provenance"] = {**(rec.get("provenance") or {}), "source": {
        "system": source, "id": row["id"], "rev": row["rev"], "path_display": row["path_display"],
        "checksum": row.get("checksum"), "modified": row.get("modified"), "size": int(put["size"]),
        "export": row.get("export")}}
    rec["extracted_metadata"] = {"blake3": put["blake3"], "size": int(put["size"]), "copied_at": now,
                                 "folder_import": import_id}
    rec["non_distributable"] = True
    rec["ytype"], rec["ytype_label"] = pf.IMPORTED_FILE_YTYPE, "Imported file"
    return rec
