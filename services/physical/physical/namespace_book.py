"""The records a NAMESPACE's own book holds (plan D1, §A.1 step 4; namespaces plan §3.1; NS2b).

A namespace is a channel with its own book. The custodian writes two kinds of record into it:

  * `/manifests/<project_id>.yobj` — a PROJECT, which gets no channel of its own: its repo, its volume, its
    owner and the request that made it (`app_registry.build_manifest`);
  * `/children/<channel>.yobj` — one entry per book placed in the namespace (`build_namespace_child`), so the
    namespace book alone can list what sits under it;
  * `/lifecycle.yobj` — the namespace's OWN archive state (`build_namespace_lifecycle`, O17 R3b).

The functions here take any `content.Databook` (`Stack.open_book(book_uuid, channel)`) and write through its
typed-record surface: the book-local type is registered-or-upgraded first, the record is filed (strict
validation, change detection), and the book is anchored once. Re-writing the same project or channel
supersedes in place (the paths are keyed on the id), so a re-run of a fulfilment rewrites, never duplicates.
A re-filed `children/` entry that names no `lifecycle` keeps the archive state already filed (`carry_child_state`,
O17 R3b): the entry carries the child's archive state, copied from its ledger registration.

The ledger (ch1) stays the source the console and the room read; these records make the tree readable from the
namespace book itself, and they are what a governor of the namespace sees."""
from __future__ import annotations

from typing import Any, Optional

from .app_registry import (MANIFEST_FOLDER, MANIFEST_LOCAL_TYPE, MANIFEST_YTYPE, NAMESPACE_CHILD_FOLDER,
                           NAMESPACE_CHILD_LOCAL_TYPE, NAMESPACE_CHILD_YTYPE, NAMESPACE_LIFECYCLE_LOCAL_TYPE,
                           NAMESPACE_LIFECYCLE_PATH, NAMESPACE_LIFECYCLE_YTYPE)


class AnchorRefused(RuntimeError):
    """The anchor's compare-and-swap was refused: another writer anchored this book after it was opened here, so
    nothing was written (the chain halts the stale base) and the caller reports it as failed — the next run, or
    the caller, retries from the new root. Never "written"."""


_BASE_ATTR = "_ns_open_root"


def _chain_root(book: Any) -> Optional[str]:
    """The root the chain holds for the book now (`""` for an unborn one); None when the chain surface cannot say."""
    read = getattr(getattr(getattr(book, "archiver", None), "mnembook", None), "channel_custodian_metadata", None)
    channel = getattr(book, "channel_id", None)
    if read is None or channel is None:
        return None                                   # a surface that cannot say: the anchor keeps its default
    return read(channel) or ""


def _note_open_root(book: Any) -> None:
    """Remember the root the chain held when this book was FIRST read here — the base every anchor on it is pinned
    to (`Databook.anchor`: the default re-applies this run's changes on a book that moved, and what they were
    decided from may no longer hold). Called BEFORE the read that freshens the book, and only the first time:
    a writer landing during the freshen then leaves the tree newer than the base, and the CAS refuses (safe); a
    later write, however long after, still pins the root this run's decisions were made on."""
    now = _chain_root(book)
    base = getattr(book, _BASE_ATTR, None)
    # An earlier run's save that never landed is still in the local copy. Built on, it would go out under a pin it was
    # not made from, and what another writer saved meanwhile would be gone: start from what the chain holds.
    if base is None and now is not None and not getattr(book, "pending", ()) and hasattr(book, "base_on_anchored"):
        book.base_on_anchored()
    # A base is stale only when a writer landed that this book has not read: a book whose tree IS the chain's root
    # (and holds nothing unanchored) has read everything, so its own earlier anchors (or a direct write on it) are
    # not a racer, and it is re-pinned to what it holds.
    if base is None or (now is not None and now == (getattr(book, "root_kuri", None) or "")
                        and not getattr(book, "pending", ())):
        setattr(book, _BASE_ATTR, now)


def _open(book: Any) -> None:
    """Pin the anchor base to the chain's root, THEN freshen `book` to it (a read does it)."""
    _note_open_root(book)
    reader = getattr(book, "list_records", None)
    if reader is not None:
        reader(NAMESPACE_CHILD_FOLDER)


def _anchor(book: Any, *, signer: Any, committed_at: str) -> Optional[str]:
    """Anchor `book` ONCE, with the CAS base pinned to the root it was opened on. A refusal because the root moved
    is `AnchorRefused`; any other failure is re-raised as it was. After a landed anchor the base is the new root,
    so a second write through the same book is its own."""
    base = getattr(book, _BASE_ATTR, None)
    try:
        pin = {} if base is None else {"from_root": base}      # no base (a surface that cannot say): the default
        anchor = book.anchor(signer=signer, committed_at=committed_at, **pin)
    except Exception as exc:
        now = _chain_root(book)
        if base is not None and now is not None and now == getattr(book, "root_kuri", None):
            setattr(book, _BASE_ATTR, now)                     # OUR root is on the chain: it landed, then something
            raise                                              # after it raised — not a refusal, say what it was
        if base is not None and now is not None and now != base:
            _drop_refused_tail(book)
            raise AnchorRefused(f"the book was written by someone else after it was opened here (it was at "
                                f"{base[:14] or 'nothing'}…, it is now at {now[:14]}…): the anchor was refused and "
                                f"nothing of this write landed — try again") from exc
        raise
    if anchor is not None:
        setattr(book, _BASE_ATTR, getattr(book, "root_kuri", None) or _chain_root(book))              # the root just anchored is the new base
    return anchor


def _drop_refused_tail(book: Any) -> None:
    """After a refusal the book's tree (our entries on the old base) was written through to the shared repository,
    and the next open over it would resume that tree and build on it, dropping the other writer's commit. Roll the
    book back to the root the chain holds, and forget the base: the next use of this object re-pins."""
    try:
        roll = getattr(book, "roll_back_to_anchored", None)
        if roll is not None:
            roll()
    except Exception:  # noqa: BLE001 — best effort; the refusal is what is reported
        pass
    try:
        setattr(book, _BASE_ATTR, None)
    except Exception:  # noqa: BLE001
        pass


def manifest_path(project_id: str) -> str:
    return f"/{MANIFEST_FOLDER}/{project_id}.yobj"


def child_path(channel_id: int) -> str:
    return f"/{NAMESPACE_CHILD_FOLDER}/{int(channel_id)}.yobj"


def _same(stored: Any, record: dict) -> bool:
    """Is the leaf already filed the same record? `file_record` stamps `ytype_version` into what it files, so that
    stamp is not part of the comparison."""
    if not isinstance(stored, dict):
        return False
    strip = lambda r: {k: v for k, v in r.items() if k != "ytype_version"}  # noqa: E731
    return strip(stored) == strip(record)


CHILD_STATE_FIELDS = ("lifecycle", "lifecycle_change")


def same_placement(record: dict, filed: Any) -> bool:
    """Is the filed `children/` entry the SAME placement as `record` — the same book placed by the same act — so
    that its archive state belongs to `record` too? The book uuid alone does not say so: a POOLED channel is reused
    with its book uuid for a new book (`create_book(use_pool=True)`), placed by another request for another
    project. So the book uuid, the `origin_request` and the `project_id` must all match (each compared as filed,
    absent == absent). A re-drive of the same `create_book` / `create_project` matches; a new book on a reused
    channel does not."""
    if not isinstance(filed, dict):
        return False
    return all(record.get(k) == filed.get(k) for k in ("book_uuid", "origin_request", "project_id"))


def carry_child_state(record: dict, filed: Any) -> dict:
    """A re-filed `children/` entry KEEPS the archive state already filed (O17 R3b), as a re-filed registration
    keeps its own (R3): the re-drive writers (`create_book`'s adopt path, `create_project`'s re-drive) build the
    entry afresh with no state, and must not un-archive the child. ONLY for the same placement
    (`same_placement`): an entry for a different book on the same channel (a pooled channel reused) is written
    `active`, never inheriting the old book's state or its (member-readable) reason. A record that names a
    `lifecycle` itself (the archive act, `sync_archive_entries`, `create_book`'s fresh path) is filed as it is."""
    if "lifecycle" in record:
        return record
    if not same_placement(record, filed):
        return {**record, "lifecycle": "active"} if isinstance(filed, dict) and filed.get("lifecycle") else record
    if not filed.get("lifecycle"):
        return record
    return {**record, **{k: filed[k] for k in CHILD_STATE_FIELDS if filed.get(k) is not None}}


def write_records(book: Any, *, manifest: Optional[dict] = None, children: Any = (), signer: Any,
                  committed_at: str, remove_children: Any = (), manifests: Any = (),
                  remove_manifests: Any = ()) -> dict:
    """File `manifest` (when given) and every `children` entry into the namespace book `book`, then anchor ONCE,
    so the manifest and the entries it names land in one commit. A record already filed unchanged is not
    re-filed, and nothing is anchored when nothing changed — a re-drive of a fulfilment costs no new commit.
    Returns `{"manifest": path|None, "children": [paths], "unchanged": [paths], "anchor": kuri|None,
    "type_registered": bool}`. Raises on any failure — the caller reports it; it is never "done". The anchor is pinned to the root the book
    was opened on: another writer's commit in between refuses it (`AnchorRefused`) rather than being dropped.
    `remove_children`: channels whose entries leave the list in the same anchor (a book moved out), and
    `remove_manifests`: ids of projects whose manifests do (a project recorded in another namespace). Their old versions
    stay in the book's history; the answer then carries `removed` (paths). `manifests`: more of them, in the same anchor
    (a namespace that takes over another's projects); their paths are in `manifests`."""
    _open(book)                                      # freshen to the chain's root, pin the anchor's CAS base to it
    wrote_type, every = False, [*([manifest] if manifest is not None else []), *manifests]
    # The anchor carries what is filed here where the chain lets it: one extrinsic then, however long the list
    carried = {"file_arikuri": False} if getattr(book, "commit_carries_leaves", lambda _s: False)(signer) else {}
    if every:
        wrote_type |= book.define_type(MANIFEST_LOCAL_TYPE, signer=signer, if_absent=True, **carried) is not None
    if children:
        wrote_type |= book.define_type(NAMESPACE_CHILD_LOCAL_TYPE, signer=signer, if_absent=True, **carried) is not None
    filed: dict = {}
    if every:
        filed.update({manifest_path(r["project_id"]): r for r in book.list_records(MANIFEST_FOLDER)})
    if children:
        filed.update({child_path(r["channel_id"]): r for r in book.list_records(NAMESPACE_CHILD_FOLDER)
                      if isinstance(r.get("channel_id"), int)})
    out: dict = {"manifest": None, "children": [], "unchanged": []}
    new: list = []
    todo = [(manifest_path(m["project_id"]), m, MANIFEST_YTYPE) for m in every] + \
        [(child_path(c["channel_id"]), c, NAMESPACE_CHILD_YTYPE) for c in (children or ())]
    for path, record, ytype in todo:
        if ytype == NAMESPACE_CHILD_YTYPE:
            record = carry_child_state(record, filed.get(path))
        if _same(filed.get(path), record):
            out["unchanged"].append(path)
        else:
            new.append((record, path))
        if ytype == MANIFEST_YTYPE:
            if manifest is not None and record is manifest:
                out["manifest"] = path
            else:
                out.setdefault("manifests", []).append(path)
        else:
            out["children"].append(path)
    if new:
        book.file_records(new, signer=signer)
    wrote = bool(new)
    gone = [p for p in (*map(child_path, remove_children), *map(manifest_path, remove_manifests)) if book.has_path(p)]
    if gone:
        book.unfile_records(gone)
        wrote, out["removed"] = True, gone
    out["anchor"] = _anchor(book, signer=signer, committed_at=committed_at) if (wrote or wrote_type) else None
    out["type_registered"] = wrote_type
    return out


def list_manifests(book: Any) -> list:
    _note_open_root(book)
    return list(book.list_records(MANIFEST_FOLDER))


def list_children(book: Any) -> list:
    _note_open_root(book)
    return list(book.list_records(NAMESPACE_CHILD_FOLDER))


def read_own_state(book: Any) -> Optional[dict]:
    """The namespace's own `/lifecycle.yobj` (O17 R3b), or None when its book holds none."""
    _open(book)                                      # freshens the book (`has_path` alone does not)
    if not book.has_path(NAMESPACE_LIFECYCLE_PATH):
        return None
    return book.read_record(NAMESPACE_LIFECYCLE_PATH)


def write_own_state(book: Any, record: dict, *, signer: Any, committed_at: str) -> dict:
    """File a namespace's own archive state (`build_namespace_lifecycle`) at `/lifecycle.yobj` in its OWN book and
    anchor once. Unchanged → nothing filed and nothing anchored. Returns `{"path", "unchanged", "anchor",
    "type_registered"}`. Raises on any failure — the caller reports it; the anchor is pinned as in `write_records`."""
    _open(book)
    wrote_type = book.define_type(NAMESPACE_LIFECYCLE_LOCAL_TYPE, signer=signer, if_absent=True) is not None
    unchanged = _same(read_own_state(book), record)
    if not unchanged:
        book.file_record(record, NAMESPACE_LIFECYCLE_PATH, ytype=NAMESPACE_LIFECYCLE_YTYPE, signer=signer,
                         anchor=False, committed_at=committed_at)
    anchor = _anchor(book, signer=signer, committed_at=committed_at) if (wrote_type or not unchanged) else None
    return {"path": NAMESPACE_LIFECYCLE_PATH, "unchanged": unchanged, "anchor": anchor,
            "type_registered": wrote_type}
