"""Index channels — the catalog view layer (preservation model).

An **index channel** is an ordinary tree-backed book whose leaves are **shortcuts**: copies of a content
channel's `document` yObjs. Because a leaf's `source.ypath` is self-contained (`/<content_book>/files/…`),
a copied yObj keeps pointing at the *original* content channel — so the index holds the catalog/manifest
(always-online, light) while the bulk lives once, in the content channel(s), and can go offline as a unit.

`build_index` mirrors one content channel into an index channel. It re-reads the content channel's tree
(`walk_leaf_entries` over its `root_kuri`) and grafts each leaf yObj — so for a 1:1 mirror the index's
`root_kuri` equals the content channel's (content-addressing: identical leaves + structure → identical
tree). Curation/aggregation (different paths, multiple sources) is the same primitive with a different
leaf set; this is also the **sync** step for a live (non-archived) content channel — re-run it to converge.
"""
from __future__ import annotations

import json
from typing import Any

from .navigate import walk_leaf_entries


def shortcut_items(content_book: Any):
    """Yield `(path, leaf_yobj, size)` for every leaf of `content_book`, ready to graft into an index
    channel. The leaf yObjs are read back from the content channel's `root_kuri` (the durable truth)."""
    for path, leaf_kuri, _ytype, size in walk_leaf_entries(content_book.store, content_book.root_kuri):
        leaf_yobj = json.loads(bytes(content_book.store.get(leaf_kuri)).decode("utf-8"))
        yield path, leaf_yobj, size


def build_index(content_book: Any, index_book: Any) -> str:
    """Mirror `content_book` into `index_book` as a channel of shortcuts; return the index `root_kuri`.

    Idempotent and convergent: re-running it after the content channel changes re-mirrors the current
    state (the **sync** step for a live content channel). For an archived content channel the result is a
    permanent snapshot. A straight 1:1 mirror reproduces the content channel's exact `root_kuri`."""
    return index_book.graft_shortcuts(shortcut_items(content_book))


def sync_index(content_book: Any, index_book: Any, *, archived: bool) -> str:
    """Archive-aware sync (design §8). If the content channel is **archived** (frozen on-chain via the
    metarium-pallet archive flag), its `root_kuri` can never drift, so the index is a permanent snapshot and
    this is a **no-op** (returns the index's current root). If the content channel is **live**, re-mirror to
    converge (`build_index`). The `archived` flag is read from chain state by the caller (the follower/
    replicator that subscribes to the content channel's `custodian_metadata` changes)."""
    if archived:
        return index_book.root_kuri
    return build_index(content_book, index_book)
