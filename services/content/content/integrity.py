"""Integrity backstop (P1e): every content leaf must resolve to a real yObj.

The list-yObj model assumes every list item references a yObj. A raw-bytes leaf — e.g. legacy `file()` that
sealed bytes directly and labelled them `/ytypes/document/` — masquerades as a yObj, and the schema gate
can't catch it (it validates a list's container shape, not that each item dereferences to a real yObj). The
write path now always ingests yObj leaves (so this can't happen normally), but this is the verifiable
backstop: walk a CONTENT book's tree and confirm each leaf's kuri dereferences to a parseable yObj of its
declared ytype.

Scope: content/ingest books, whose leaves are PLAINTEXT `document`/`media`/… yObjs stored via `store.put`
(the structure is plaintext; bytes live sealed under `files/…` via `source.ypath`). Sealed-leaf books (the
inventory, whose leaves are sealed yObjs) are out of scope here — verify those with the read key.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from . import navigate


@dataclass(frozen=True)
class LeafViolation:
    path: str
    kuri: str
    reason: str


def verify_leaves_are_yobjs(store: Any, root_kuri: str) -> list[LeafViolation]:
    """Every content leaf under `root_kuri` must dereference to a plaintext yObj of its declared ytype.
    Returns the violations (empty == clean). A leaf that doesn't parse as a yObj is raw bytes masquerading
    as one (the exact bug a real ingest run hit); a parse whose ytype differs is a mislabelled item."""
    out: list[LeafViolation] = []
    for path, kuri, declared, _size in navigate.walk_leaf_entries(store, root_kuri):
        try:
            obj = json.loads(bytes(store.get(kuri)))
            is_yobj = isinstance(obj, dict) and bool(obj.get("ytype"))
        except Exception:  # noqa: BLE001 — unparseable == not a yObj (raw/sealed bytes)
            obj, is_yobj = None, False
        if not is_yobj:
            out.append(LeafViolation(path, kuri,
                                     f"leaf is not a yObj (raw bytes masquerading as {declared})"))
        elif declared and obj.get("ytype") != declared:
            out.append(LeafViolation(path, kuri,
                                     f"list item declares {declared} but the leaf yObj is {obj.get('ytype')}"))
    return out
