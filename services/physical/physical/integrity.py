"""Inventory-book integrity (founding-ceremony acceptance Eval 3) — the book is SCHEMA-VALID + REFERENTIALLY
CLOSED.

`census` (Eval 2) proves the book is a COMPLETE, CONSISTENT census against the LIVE facts (nothing missing,
mis-filed, bad-predicate, or dangling). This is the complementary check on the BOOK ITSELF — what's actually
filed + anchored:

  SCHEMA-VALID — every catalogued yObj validates against its resolved (`base ⊕ … ⊕ type`) schema
    (`content.schema.validate_yobj`, strict + require_schema): a real, complete yObj, not a stub or a
    hand-rolled dict that slipped the gate.

  REFERENTIALLY CLOSED — every edge to hardware / a location / another record points at a yObj that is
    ITSELF defined in the book (or a declared `external_refs`), never a bare label or a missing reference.
    (This reuses `census`'s dangling-edge logic; here we run it over the records READ FROM THE BOOK.)

`validate_inventory_book(inventory)` reads every yObj actually in the book and runs the check — the founding
ceremony asserts it before declaring the inventory done. `book_integrity(records, …)` is the pure checker.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Iterable, Optional

from .census import CensusReport, census


@dataclass(frozen=True)
class IntegrityReport:
    schema_invalid: list[tuple[str, str]]   # (record id, why it failed schema validation)
    consistency: CensusReport               # mis-filed / bad-predicate / dangling (referential closure)

    @property
    def ok(self) -> bool:
        """True iff every yObj is schema-valid AND the book is referentially closed (no mis-filed,
        bad-predicate, or dangling edge). Completeness-vs-live (`missing`/`extra`) is Eval 2's job, not this
        one — `book_integrity` passes `live={}`, so those are empty here."""
        c = self.consistency
        return not self.schema_invalid and not (c.misfiled or c.bad_predicate or c.dangling)

    def summary(self) -> str:
        if self.ok:
            return "valid: every inventory yObj is schema-valid and every reference resolves in-book"
        parts = []
        if self.schema_invalid:
            parts.append(f"schema-invalid {[r for r, _ in self.schema_invalid]}")
        c = self.consistency
        if c.misfiled:
            parts.append(f"mis-filed {c.misfiled}")
        if c.bad_predicate:
            parts.append(f"bad-predicate {c.bad_predicate}")
        if c.dangling:
            parts.append(f"dangling refs {c.dangling} (a connection points at a label/missing yObj, not an in-book one)")
        return "INVALID: " + "; ".join(parts)


def book_integrity(records: Iterable[tuple[str, dict]], *, external_refs: Iterable[str] = (),
                   key_for: Callable[[str, dict], Optional[str]] = lambda f, y: None,
                   load=None) -> IntegrityReport:
    """Pure checker: schema-validate every record + assert referential closure (via `census`, `live={}`).
    `load` lets a book-local resolver validate book-local types; defaults to the bundled snapshot."""
    from content.schema import YObjValidationError, validate_yobj

    records = list(records)
    invalid: list[tuple[str, str]] = []
    for _folder, yobj in records:
        rid = str(yobj.get("uuid") or yobj.get("name") or yobj.get("address") or yobj.get("ytype", "?"))
        try:
            validate_yobj(yobj, strict=True, require_schema=True, load=load, stamp=False)
        except YObjValidationError as e:
            invalid.append((rid, str(e)))
    consistency = census(records, live={}, key_for=key_for, external_refs=external_refs)
    return IntegrityReport(schema_invalid=invalid, consistency=consistency)


@dataclass(frozen=True)
class ChainDurableReport:
    anchored: bool                 # the book's local root == its on-chain custodian_metadata
    chain_root: Optional[str]      # what the chain has anchored (a cold machine reconstructs from THIS)
    local_root: Optional[str]      # the local tree's current root
    panel_only: list[str]          # panel/registry stems absent from the anchored book (local-only facts)

    @property
    def ok(self) -> bool:
        return self.anchored and not self.panel_only

    def summary(self) -> str:
        if self.ok:
            return "durable: the operator's inventory is fully on-chain (nothing local-only)"
        parts = []
        if not self.anchored:
            parts.append(f"NOT anchored (local root {self.local_root} != chain {self.chain_root}) — "
                         f"local-only state a disk wipe would lose; anchor it")
        if self.panel_only:
            parts.append(f"panel/registry-only {self.panel_only} (claimed locally, never filed into the book)")
        return "NOT durable: " + "; ".join(parts)


def chain_durable(inventory, *, panel_stems: Iterable[str] = ()) -> ChainDurableReport:
    """Eval 4 — the operator's inventory is CHAIN-DURABLE, not stored only in local memory/disk. Two checks:
    (1) ANCHORED — the book's local root == its on-chain `custodian_metadata`, so nothing is filed-but-
        unanchored; a cold machine (chain + content key, no local index) reconstructs the whole inventory
        (`PrincipalChannelOf → channel → custodian_metadata → root → load`). `put_asset` files LOCALLY; only
        `anchor()` makes it durable — an unanchored tree is exactly "operator info stored only on disk".
    (2) NO PANEL-ONLY FACT — every stem the local panel/registry claims is present in the anchored book (the
        'updated only the panel, never the book' failure). Pass the panel's record stems as `panel_stems`.
    `ok` iff both."""
    chain = inventory.archiver.mnembook
    read = getattr(chain, "channel_custodian_metadata", None)
    chain_root = read(inventory.channel_id) if read else None
    local_root = inventory.root_kuri
    anchored = chain_root is not None and chain_root == local_root
    book_stems: set[str] = set()
    for stems in inventory.assets_by_folder().values():
        book_stems |= {str(s) for s in stems}
    panel_only = sorted({str(s) for s in panel_stems} - book_stems)
    return ChainDurableReport(anchored=anchored, chain_root=chain_root, local_root=local_root,
                              panel_only=panel_only)


def validate_inventory_book(inventory, *, external_refs: Iterable[str] = ()) -> IntegrityReport:
    """Read every yObj actually filed in the book (`assets_by_folder` + `get_asset`) and check it — the
    founding-ceremony assertion. `external_refs` = legitimate OUT-of-inventory edge targets (e.g. an archived
    content book a `custody:storedOn` edge points at)."""
    records: list[tuple[str, dict]] = []
    for folder, stems in inventory.assets_by_folder().items():
        for stem in stems:
            try:
                records.append((folder, inventory.get_asset(stem)))
            except KeyError:
                continue
    return book_integrity(records, external_refs=external_refs)
