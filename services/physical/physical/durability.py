"""Durability audit + repair — the safety net for the recurring ORPHAN class: a channel whose root is
anchored on the (shared) chain while its content lives only in a LOCAL store, never mirrored to the
durable store-of-record (e.g. GCS). The chain then globally references content the store all readers
use doesn't hold — discovered painfully at re-provision time (the ch9 incident,
[[ch9-orphan-not-decryption]]).

PREVENTION is verify-after-write (docs/anchor-concurrency-audit.md rule 2): an anchor cannot advance a
root over a blob absent from the book's store. That closes it AT WRITE TIME **when the anchor runs
against the durable store**. This module is the belt to that suspenders — a DETECTION + REPAIR pass that
catches any root whose closure the durable store can't fully resolve (e.g. a tool that anchored against
a local store), and mirrors the missing blobs from a node that holds them.

Thin over `content.replicate` (`tree_closure` folding in the `source.ypath` media blobs, then
`store.has` presence checks / `copy_missing`) — the value is the framing (the FULL closure, media
included, is what must be durable), the per-deployment sweep, and the ops entry.
"""
from __future__ import annotations

from typing import Any, Optional


def _full_closure(source_store: Any, root_kuri: str, book_uuid: Optional[str]) -> set:
    """The COMPLETE set that must be durable to serve a book at `root_kuri`: the structure (root + folder
    yObjs + leaf yObjs + vcs vtrees) AND the sealed MEDIA blobs each document leaf points at via
    `source.ypath`. `tree_closure` returns structure-only and folds the media into `_blobs` ONLY when a
    set is passed ALONGSIDE `home_book_uuid` — passing `home_book_uuid` alone is a silent no-op (the
    530MB→23KB trap). Missing the media is exactly the ch9-class orphan (folder/leaf yObjs mirrored,
    media bytes local-only), so BOTH layers are folded in and unioned here."""
    from content.replicate import tree_closure

    blobs: set = set()
    structure = tree_closure(source_store, root_kuri, home_book_uuid=book_uuid, _blobs=blobs)
    return structure | blobs


def audit_book_durability(source_store: Any, durable_store: Any, root_kuri: str, *,
                          home_book_uuid: Optional[str] = None) -> dict:
    """Is a book's ANCHORED root fully present in the DURABLE store-of-record? Walk the root's FULL
    closure (structure + `source.ypath` media blobs) from `source_store` (a store that HOLDS the book —
    a node's local store, or the durable store itself to self-check) and PRESENCE-check each kuri against
    `durable_store` (`store.has` — O(N) HEADs, not a download+rehash of every blob, so a scheduled
    deployment-wide sweep is cheap egress). Returns `{root, total, missing:[kuris], complete:bool}`.
    `complete=False` ⇒ an ORPHAN: the chain attests a root whose content the durable store cannot fully
    resolve — INCLUDING the media-bytes-local-only case the ch9 orphan actually was. When
    `source_store IS durable_store`, a missing set means the root itself is unresolvable there (a total
    orphan from that vantage)."""
    if not root_kuri:
        return {"root": None, "total": 0, "missing": [], "complete": True}
    try:
        closure = _full_closure(source_store, root_kuri, home_book_uuid)
    except Exception:  # noqa: BLE001 — the root/structure isn't even in the source store: can't enumerate
        return {"root": root_kuri, "total": 0, "missing": [root_kuri], "complete": False,
                "unreadable_source": True}
    missing = sorted(k for k in closure if not durable_store.has(k))
    return {"root": root_kuri, "total": len(closure), "missing": missing, "complete": not missing}


def repair_book_durability(source_store: Any, durable_store: Any, root_kuri: str, *,
                           home_book_uuid: Optional[str] = None) -> list:
    """Mirror a book's FULL closure (structure + `source.ypath` media blobs) from `source_store` into the
    DURABLE `durable_store` (idempotent, content-addressed — only the absent blobs are copied). Run this
    ON THE NODE THAT HOLDS THE BLOBS (e.g. archive-1's local store) with `durable_store` = the shared
    store (GCS) to FIX an orphan. Returns the kuris copied. Verify with `audit_book_durability`
    afterwards (expect complete=True)."""
    from content.replicate import copy_missing

    if not root_kuri:
        return []
    return copy_missing(source_store, durable_store,
                        _full_closure(source_store, root_kuri, home_book_uuid))


def audit_deployment(mnembook: Any, durable_store_for: Any, channels: Any, *,
                     source_store_for: Any = None) -> list:
    """Sweep a deployment: for each `(channel_id, book_uuid)` in `channels`, audit whether the channel's
    live anchored root is fully resolvable in the durable store. `durable_store_for(book_uuid)` → the
    durable ContentStore (e.g. GCS); `source_store_for` (default = durable) → where to walk the closure
    from. Returns a row per channel: `{channel_id, book_uuid, root, total, missing, complete}`. Run it
    as a scheduled audit (the content-durability twin of the footprint reconcile) so an orphan is CAUGHT
    early, not at a re-provision. `missing` is truncated for the report; `complete` is the signal."""
    src_for = source_store_for or durable_store_for
    rows = []
    for channel_id, book_uuid in channels:
        root = mnembook.channel_custodian_metadata(channel_id)
        rep = audit_book_durability(src_for(book_uuid), durable_store_for(book_uuid), root,
                                    home_book_uuid=book_uuid)
        rows.append({"channel_id": channel_id, "book_uuid": book_uuid, **rep})
    return rows
