"""Grafted-tree SHAPES, built once and shared by every suite that has to agree about mounts.

`test_index_refresh.py` (the anchor-side refresh) and `test_projection_writers_mounts.py` (the writers
that push a whole-book projection) both need trees carrying grafts, including shapes `TreeBook` has no
verb for — un-mounting, and mounting over a folder the book already owned. Two copies of this builder
would be two definitions of "a book with a mount", and a divergence here would show up as a green test on
one side of a disagreement the other side is pinning. So it lives in one place.

Byte-for-byte the shape `TreeBook.mount_folder` writes: one cascade child entry per mount, plus the mount
set recorded as the plaintext `MOUNTS_PATH` leaf that every walker discovers it from.
"""
from __future__ import annotations

from typing import Any

from content.cascade import Leaf, Mount, cascade
from content.navigate import MOUNTS_PATH, read_folder
from content.tree import canonical_json


def tree(store: Any, files: dict) -> str:
    """Cascade a `{path: bytes}` map into a tree; return its root_kuri."""
    leaves = [Leaf(path=p, kuri=store.put(data), size=len(data)) for p, data in sorted(files.items())]
    return cascade(leaves, store).root_kuri


def origin_subtree(store: Any, files: dict | None = None) -> str:
    """A subtree built as its OWN tree, the way another book built it — so its folder yObjs name its own
    paths (`/frame.html`), which is precisely what leaks when a walk descends into the graft."""
    return tree(store, files or {"/frame.html": b"<html>the stick</html>", "/scripts/app.js": b"draw()"})


def mounted_tree(store: Any, files: dict, mounts: dict) -> str:
    """`tree` plus GRAFTS — `{path: bytes}` owned content and `{path: folder_kuri}` mounts.

    `mount_leaves` is recorded and each `Mount` carries its `leaf_count`, because `mount_folder` does both
    (it takes the number from the readability check's own `read_folder`). Leaving it out here would make
    this builder's byte-for-byte claim false in the one way that matters — the mounted entry, and every
    folder above it, would differ from the real writer's."""
    leaves = [Leaf(path=p, kuri=store.put(data), size=len(data)) for p, data in sorted(files.items())]
    counts = {p: read_folder(store, k).get("leaf_count") for p, k in sorted(mounts.items())}
    body: dict = {"mounts": dict(sorted(mounts.items()))}
    counted = {p: n for p, n in counts.items() if n is not None}
    if counted:
        body["mount_leaves"] = counted
    doc = canonical_json(body).encode("utf-8")
    leaves.append(Leaf(path=MOUNTS_PATH, kuri=store.put(doc), size=len(doc)))
    return cascade(leaves, store,
                   mounts=[Mount(path=p, kuri=k, leaf_count=counts[p])
                           for p, k in sorted(mounts.items())]).root_kuri
