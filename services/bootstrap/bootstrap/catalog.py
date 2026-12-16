"""F2 (arch §4, §8) — the catalog index: the user's books + their decrypted metadata, the read-side
**intelligence context**.

Tiered, because the chain is a public skeleton but the descriptive metadata is sealed content (arch §3):
  - **Tier 0 (chain, cheap):** `books_for_address` → channel ids + bookUUIDs + role + the metadata kuri.
  - **Tier 1 (fetch + decrypt, gated):** the descriptive metadata yObj → cache the DECRYPTED name/summary
    locally, **keyed by the metadata kuri** — re-loaded only when that kuri changes (content-addressed ⇒
    cheap diff). Caching decrypted data is fine: it's the user's own authorized device.
  - **Tier 2:** content via tools (not the catalog's job).

A book whose metadata is offline (deep archive) still appears (Tier 0) with no name yet — you know it
exists, you just can't read its summary until the source reconnects (the R6 `SourceOffline` distinction).

All chain/content access is injected, so the catalog is decoupled + unit-testable; the bootstrap wires the
seams to `mnembook.books_for_address`/`book_uuid_of`, the channel metadata kuri, and a fetch+decrypt path.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Optional


@dataclass
class CatalogEntry:
    book_uuid: str
    channel_id: int
    role: str
    metadata_kuri: Optional[str]
    metadata: Optional[dict]        # decoded descriptive metadata; None if absent / not yet loaded / offline
    metadata_offline: bool = False  # True if the metadata is indexed but its source is offline (R6)

    @property
    def name(self) -> str:
        """A display name for the agent's context — the metadata's name, else the bookUUID (Tier-0 only)."""
        return (self.metadata or {}).get("name") or self.book_uuid


class Catalog:
    """The user's book catalog, cached locally. Injected seams:
      - `list_books(address) -> [(channel_id, role)]`  (Tier 0; e.g. `mnembook.books_for_address`)
      - `book_uuid_of(channel_id) -> book_uuid`
      - `metadata_kuri_of(channel_id) -> kuri|None`    (the channel's descriptive `metadata` field)
      - `load_metadata(book_uuid, kuri) -> dict`       (Tier 1: fetch sealed yObj → decrypt → parse; may
        raise if the source is offline)
    """

    def __init__(self, *, list_books: Callable[[Any], list], book_uuid_of: Callable[[int], str],
                 metadata_kuri_of: Callable[[int], Optional[str]],
                 load_metadata: Callable[[str, str], dict]):
        self.list_books = list_books
        self.book_uuid_of = book_uuid_of
        self.metadata_kuri_of = metadata_kuri_of
        self.load_metadata = load_metadata
        self._cache: dict[str, CatalogEntry] = {}
        self.tier1_loads = 0            # count of fetch+decrypts performed — proves refresh-on-change

    def refresh(self, address: Any) -> list[CatalogEntry]:
        """Rebuild the catalog for `address`: Tier 0 from the chain, Tier 1 only for books whose metadata
        kuri changed (others reuse the cached decrypted metadata). Books no longer listed are pruned."""
        new_cache: dict[str, CatalogEntry] = {}
        for channel_id, role in self.list_books(address):
            book_uuid = self.book_uuid_of(channel_id)
            mkuri = self.metadata_kuri_of(channel_id)
            prev = self._cache.get(book_uuid)
            meta, offline = None, False
            if prev is not None and prev.metadata_kuri == mkuri:
                meta, offline = prev.metadata, prev.metadata_offline   # unchanged → reuse (no re-fetch)
            elif mkuri:
                try:
                    meta = self.load_metadata(book_uuid, mkuri)        # Tier 1: fetch + decrypt
                    self.tier1_loads += 1
                except Exception:
                    offline = True          # indexed but its source is offline → listed without a name
            new_cache[book_uuid] = CatalogEntry(book_uuid, channel_id, role, mkuri, meta, offline)
        self._cache = new_cache
        return self.books()

    def books(self) -> list[CatalogEntry]:
        """The cached catalog — the agent's top-level context (what books exist + what each is about)."""
        return sorted(self._cache.values(), key=lambda e: e.book_uuid)

    def get(self, book_uuid: str) -> Optional[CatalogEntry]:
        return self._cache.get(book_uuid)
