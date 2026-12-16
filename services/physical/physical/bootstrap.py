"""C4 — reusable inventory-book bootstrap (so each run stops hand-rolling it and re-paying the same traps).

The studio-vault run lost hardware/location references, hit the `blake3://pending` fixity chicken-and-egg,
and carried the source medium as a free-text string instead of a real record. This encodes the
**dependency-correct filing order** once, as a tested function:

1. **locations** first — devices + storage reference them via `spatial:within`.
2. **devices** next.
3. **source media** (the disks the content was ingested FROM) — registered as REAL `storage/` records
   BEFORE any ingest, so a media leaf's `axiom:derivedFrom` edge resolves to a record, not a string (C8).
4. **principal · addresses · services · credentials** — identity + infra facts.
5. the inventory's **own** storage record **LAST**, with `fixity_anchor = the book root` — only buildable
   once the book HAS a root, which is exactly why it is filed last (no `blake3://pending`).

It files prebuilt yObjs (built with the `content.*` builders) — pure orchestration, no signing logic — so
it unit-tests cleanly against a real `PrincipalBook`. The CLI wrapper is `ops/bootstrap_inventory.py`.
"""
from __future__ import annotations

from typing import Any, Iterable, Optional, Tuple

Asset = Tuple[str, dict]   # (asset_id, yObj)


def bootstrap_inventory(inventory: Any, *, signer: Any,
                        principal: Asset, address: Asset,
                        locations: Iterable[Asset] = (), devices: Iterable[Asset] = (),
                        source_media: Iterable[Asset] = (), services: Iterable[Asset] = (),
                        credentials: Iterable[Asset] = (),
                        inventory_disk: Optional[Tuple[str, dict]] = None,
                        committed_at: Optional[str] = None) -> dict:
    """File the inventory's folders in dependency-correct order (see module docstring) and return a summary.

    All asset args are `(asset_id, yObj)` pairs except `inventory_disk`, which is `(asset_id, kwargs)` for
    `content.storage.build_storage` — built + filed LAST with `fixity_anchor` set to the live book root, so
    it always pins a REAL root (never `blake3://pending`).

    `committed_at` (ISO-8601): when given, **anchors the book on-chain** after filing (`PrincipalBook.anchor`)
    so the inventory is durable + cold-start-resolvable, not just local — production ALWAYS passes it.
    (Omitting it files locally only — for a chain double that can't anchor.) Returns
    `{"order", "filed", "source_media", "inventory_storage", "anchor_commit"}`; `source_media` is what an
    ingest passes as `source_medium=` so the provenance edge resolves."""
    filed: dict = {}
    order: list = []

    def _file(asset_id: str, yobj: dict) -> str:
        inventory.put_asset(asset_id, yobj, signer=signer)
        order.append(asset_id)
        filed[asset_id] = inventory.permalink(asset_id)
        return filed[asset_id]

    for aid, y in locations:
        _file(aid, y)
    for aid, y in devices:
        _file(aid, y)
    src_paths = [(aid, _file(aid, y)) for aid, y in source_media]   # C8: source disks are records, filed pre-ingest
    _file(*principal)
    _file(*address)
    for aid, y in services:
        _file(aid, y)
    for aid, y in credentials:
        _file(aid, y)

    inventory_storage = None
    if inventory_disk is not None:
        from content.storage import build_storage   # local import keeps physical↔content coupling lazy
        disk_id, kwargs = inventory_disk
        anchor = inventory.root_kuri                 # the book HAS a root now — pin the real one (C9 pattern)
        if not (isinstance(anchor, str) and anchor.startswith("blake3://")):
            raise ValueError(f"inventory has no real root_kuri to anchor on (got {anchor!r}); "
                             "file the other folders first")
        kwargs = {**kwargs, "fixity_anchor": anchor}
        path = _file(disk_id, build_storage(**kwargs))
        inventory_storage = {"asset_id": disk_id, "permalink": path, "fixity_anchor": anchor}

    # ANCHOR (A1/A2): make the freshly-filed inventory durable + cold-start-resolvable on-chain, not just
    # local — the panel is then a PROJECTION of the anchored book, not a parallel source of truth.
    anchor_commit = inventory.anchor(signer=signer, committed_at=committed_at) if committed_at else None

    return {"order": order, "filed": filed, "source_media": src_paths,
            "inventory_storage": inventory_storage, "anchor_commit": anchor_commit}


def record_growth(inventory: Any, *, signer: Any, committed_at: str,
                  locations: Iterable[Asset] = (), devices: Iterable[Asset] = (),
                  storage: Iterable[Asset] = (), services: Iterable[Asset] = (),
                  addresses: Iterable[Asset] = (), credentials: Iterable[Asset] = (),
                  service_configs: Iterable[dict] = ()) -> dict:
    """File a batch of NEWLY-PROVISIONED infrastructure into the inventory book — in dependency order
    (locations → devices → storage → services → addresses → credentials → service_configs) — and
    ANCHOR once.

    This is what the operator calls right after provisioning growth (e.g. a cloud VM + bucket + validator +
    region + key): the run that surfaced this gap updated only the local panel and left the on-chain book —
    the source of truth — saying single-node/single-copy. `record_growth` keeps the book honest so the panel
    is a projection of it. Returns `{"order", "filed": {id: permalink}, "anchor_commit"}`.

    `service_configs` (config-in-inventory — docs/kilai-treebook-design.md slice B): CONFIG-BEARING
    service records (`physical.service_config.build_service_config` yObjs, passed whole — not
    `(id, yObj)` pairs). Each embeds its own config, making the inventory book the single source of
    truth a service reads at startup (`config_from_book`) and arann renders runners from
    (`render_runner`). Filed via `file_service_config(anchor=False)` so the whole growth batch rides
    this ONE anchor. The type registers (or upgrades) itself on that write path
    (`ensure_service_config_type`), staged into the same batch — it no longer needs defining first."""
    filed: dict = {}
    order: list = []

    def _file(asset_id: str, yobj: dict) -> str:
        inventory.put_asset(asset_id, yobj, signer=signer)
        order.append(asset_id)
        filed[asset_id] = inventory.permalink(asset_id)
        return filed[asset_id]

    for group in (locations, devices, storage, services, addresses, credentials):
        for aid, y in group:
            _file(aid, y)
    for yobj in service_configs:
        _kuri, path = inventory.file_service_config(yobj, signer=signer, committed_at=committed_at,
                                                    anchor=False)
        order.append(yobj["uuid"])
        filed[yobj["uuid"]] = path
    return {"order": order, "filed": filed,
            "anchor_commit": inventory.anchor(signer=signer, committed_at=committed_at)}
