"""Inventory census (the "all infrastructure accounted for" check — acceptance Eval 2).

A populated inventory book is only trustworthy if it's a COMPLETE, CONSISTENT census of what the
deployment actually runs. This module is the pure checker the eval (and the operator status panel) runs
over (live facts, catalogued records):

  COMPLETENESS (live -> book): every live infrastructure item has a catalogued record — every signing
    address an `addresses/` entry, every running service a `services/` entry, every storage target a
    `storage/` entry, etc. A live thing with no record is `missing` — the inventory under-counts reality.

  CONSISTENCY (book internal): every record sits in the folder its function dictates (`folder_for`), uses
    only closed-vocabulary edge predicates (`validate_graph_predicates`), and every edge target resolves
    to a known identity — either another catalogued record or a declared `external_refs` entry (a
    `custody:storedOn` edge legitimately points at the ARCHIVED book, which is content, not inventory).
    An unresolved edge is `dangling` — a pointer into nothing.

`extra` (catalogued but not in the live set) is reported for visibility but does NOT fail the census — a
decommissioned medium or a retired key is a legitimate historical record. The census is `accounted` iff
there is nothing missing, mis-filed, bad-predicate, or dangling.

Pure set logic over plain dicts (like `reconcile.py`); the caller wires the live facts from chain queries
+ deployment config and the catalogued records from the inventory book.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Iterable, Mapping, Optional

from content.predicates import CLOSED_PREDICATES

from .inventory import folder_for


def _default_identities(yobj: dict) -> set[str]:
    """The strings by which other records may address this one: its uuid, name, and (if present) the
    address it represents. An edge whose target matches any of these resolves to this record."""
    return {str(yobj[k]) for k in ("uuid", "name", "address") if yobj.get(k)}


def _default_targets(yobj: dict) -> set[str]:
    """What this record's edges point at — the `yobj` (target ref) of each `graph[]` edge."""
    return {str(e["yobj"]) for e in (yobj.get("graph") or []) if e.get("yobj")}


@dataclass(frozen=True)
class CensusReport:
    missing: dict[str, list[str]]       # folder -> live keys with no catalogued record (under-count)
    misfiled: list[str]                 # record ids filed in the wrong folder (function != location)
    bad_predicate: list[str]            # record ids with an edge predicate outside the closed enum
    dangling: list[str]                 # edge targets that resolve to nothing (pointer into the void)
    extra: dict[str, list[str]] = field(default_factory=dict)  # catalogued, not live (info — not a failure)

    @property
    def accounted(self) -> bool:
        """True iff the inventory is a complete, consistent census — nothing missing, mis-filed,
        bad-predicate, or dangling. `extra` is informational and does not block."""
        return not (any(self.missing.values()) or self.misfiled or self.bad_predicate or self.dangling)

    def as_panel_census(self) -> dict:
        """Serialize for the operator status panel's Infrastructure section (the `census` argument of
        `operator-status.build_infrastructure`) — so the panel renders this verdict without recomputing it
        or importing this module (single source of truth, stdlib-only panel)."""
        return {"accounted": self.accounted, "summary": self.summary(), "missing": self.missing,
                "dangling": self.dangling, "misfiled": self.misfiled}

    def summary(self) -> str:
        if self.accounted:
            return "accounted: inventory is a complete, consistent census of the deployment"
        parts = []
        miss = {f: v for f, v in self.missing.items() if v}
        if miss:
            parts.append(f"missing {sum(len(v) for v in miss.values())} ({miss})")
        if self.misfiled:
            parts.append(f"mis-filed {self.misfiled}")
        if self.bad_predicate:
            parts.append(f"bad-predicate {self.bad_predicate}")
        if self.dangling:
            parts.append(f"dangling {self.dangling}")
        return "NOT accounted: " + "; ".join(parts)


def census(
    records: Iterable[tuple[str, dict]],
    live: Mapping[str, Iterable[str]],
    *,
    key_for: Callable[[str, dict], Optional[str]],
    identities_of: Callable[[dict], set[str]] = _default_identities,
    targets_of: Callable[[dict], set[str]] = _default_targets,
    external_refs: Iterable[str] = (),
) -> CensusReport:
    """Reconcile the catalogued `records` against the `live` infrastructure facts.

    `records`        — the catalogued inventory as `(folder, yobj)` pairs (folder = where it's filed).
    `live`           — folder -> the natural keys of what the deployment ACTUALLY runs (signing
                       addresses, running services, storage targets, …). Folders absent from `live` are
                       not completeness-checked (e.g. `credentials/` has no live probe).
    `key_for(folder, yobj)` — the record's natural key in that folder, to join against `live` (e.g. the
                       `address` for `addresses/`, an endpoint/uuid for `services/`). None -> not joinable.
    `identities_of` / `targets_of` — how a record is addressed / what its edges point at (defaults cover
                       uuid/name/address and `graph[].yobj`).
    `external_refs`  — edge targets that are valid but OUTSIDE the inventory (the archived book(s) a
                       `custody:storedOn` edge points at). These resolve and never count as dangling.
    """
    records = [(folder, yobj) for folder, yobj in records]

    # --- consistency: folder placement + closed predicates ---
    misfiled: list[str] = []
    bad_predicate: list[str] = []
    for folder, yobj in records:
        rid = str(yobj.get("uuid") or yobj.get("name") or yobj.get("address") or yobj.get("ytype", "?"))
        try:
            expected = folder_for(yobj)
        except Exception:
            misfiled.append(rid)  # not an infra ytype at all -> doesn't belong in the inventory
            continue
        if expected != folder:
            misfiled.append(rid)
        for edge in (yobj.get("graph") or []):
            if edge.get("predicate") not in CLOSED_PREDICATES:
                bad_predicate.append(rid)
                break

    # --- consistency: every edge target resolves to a known identity ---
    known: set[str] = set(external_refs)
    for _folder, yobj in records:
        known |= identities_of(yobj)
    dangling: list[str] = []
    for _folder, yobj in records:
        for tgt in sorted(targets_of(yobj)):
            if tgt not in known:
                dangling.append(tgt)

    # --- completeness + extra: live keys vs catalogued keys, per folder ---
    catalogued: dict[str, set[str]] = {}
    for folder, yobj in records:
        k = key_for(folder, yobj)
        if k is not None:
            catalogued.setdefault(folder, set()).add(str(k))
    missing: dict[str, list[str]] = {}
    extra: dict[str, list[str]] = {}
    for folder, keys in live.items():
        want = {str(k) for k in keys}
        have = catalogued.get(folder, set())
        if want - have:
            missing[folder] = sorted(want - have)
    for folder, have in catalogued.items():
        want = {str(k) for k in live.get(folder, ())}
        if have - want and folder in live:
            extra[folder] = sorted(have - want)

    return CensusReport(missing=missing, misfiled=misfiled, bad_predicate=sorted(set(bad_predicate)),
                        dangling=sorted(set(dangling)), extra=extra)
