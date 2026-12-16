"""Accession (Phase 4) — the formal act of taking a medium into the archive and recording it.

`accession(inventory, ...)` writes the `storage/` record bound to a book@root (a `custody:storedOn` edge
+ the `root_kuri` as the fixity anchor), places it `within` a location (`spatial:within`), files it in the
inventory book, and renders the QR of its stable permalink. The **accession number** is the storage yObj's
uuid (what the QR encodes). It is the umbrella act over the OAIS `ingest` content step (which is the
content Stack's job — pass the resulting `root_kuri` in here; skip ingest for a medium that already holds
a known book's bytes and just record + verify it).

Safety: the accession number is assigned first (the deterministic storage uuid); the record carries the
`root_kuri` so a later fixity check can re-derive it from the medium and prove the copy is complete and
unaltered.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional


@dataclass(frozen=True)
class AccessionRecord:
    """The result of accessioning a medium: the accession number (the storage yObj uuid), the filed
    storage kuri, its stable permalink, and the QR PNG to print + paste on the physical medium."""

    accession_number: str
    storage_kuri: str
    permalink: str
    qr_png: bytes


def accession(inventory: Any, *, stores: str, root_kuri: str, storage_kind: str, signer: Any,
              location: Optional[dict] = None, within: Optional[str] = None,
              serial_number: Optional[str] = None, accessioned_at: Optional[str] = None,
              media_lifetime: Optional[str] = None, status: str = "online",
              render_qr: bool = True, **storage_kwargs: Any) -> AccessionRecord:
    """Accession a medium into the `inventory` book.

    `stores`     — the book's lookup path / identity this medium holds (the `custody:storedOn` target).
    `root_kuri`  — the book's root, recorded as the storage record's fixity anchor.
    `storage_kind` — the medium kind (harddisk | cloud_object_store | vault | tape | other).
    Pass either `within` (an existing location's lookup path) or `location` (a built location yObj to file
    first, whose permalink becomes the `spatial:within` target). `render_qr=False` skips the QR (e.g. when
    `qrcode` isn't installed). Returns the `AccessionRecord`."""
    from content.storage import build_storage

    if location is not None:
        loc_uuid = location["uuid"]
        inventory.put_asset(loc_uuid, location, signer=signer)
        within = inventory.permalink(loc_uuid)

    storage = build_storage(storage_kind, status=status, fixity_anchor=root_kuri, stores=stores,
                            within=within, serial_number=serial_number, accessioned_at=accessioned_at,
                            media_lifetime=media_lifetime, **storage_kwargs)
    suid = storage["uuid"]
    kuri = inventory.put_asset(suid, storage, signer=signer)

    qr = b""
    if render_qr:
        from physical.labels import asset_label_png
        qr = asset_label_png(inventory, suid)
    return AccessionRecord(accession_number=suid, storage_kuri=kuri,
                           permalink=inventory.permalink(suid), qr_png=qr)
