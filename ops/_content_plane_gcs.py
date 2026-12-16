"""Shared GCS listing/deleting adapter for the content-plane ops (orphan-gc.py, prefix-usage.py).

WHY a separate helper: both the orphan reaper (content-plane-simplification.md §3) and the per-prefix
usage monitor need to ENUMERATE objects under a bucket prefix and read their (key, size, updated) — a
capability the tenant runtime deliberately does NOT have (§3 "no `storage.objects.list`") and that the
content-store `Backend`/`ObjectStoreClient` protocols therefore never expose. The custodian runs these,
holds `objects.list`, and needs a tiny listing surface with an in-memory fake so the reachability/aggregation
logic is unit-tested with no network. This is that surface: a `BlobLister` Protocol, a `FakeBlobLister`, and
the lazy real `GcsBlobLister` (imports `google-cloud-storage` only when a real bucket is actually walked).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterable, Iterator, Protocol, runtime_checkable


@dataclass(frozen=True)
class BlobInfo:
    """One object as the custodian sees it: its full key, byte size, and last-modified time (UTC-aware).
    `updated` is what the grace window in orphan-gc is compared against — GCS `timeCreated`/`updated`."""

    key: str
    size: int
    updated: datetime


@runtime_checkable
class BlobLister(Protocol):
    """List (and, for the reaper, delete) objects under a prefix. The custodian-only counterpart to the
    tenant's create+get `ObjectStoreClient` — it holds `objects.list`, which tenants never do."""

    def list_blobs(self, prefix: str) -> Iterator[BlobInfo]: ...
    def delete_blob(self, key: str) -> None: ...


class FakeBlobLister:
    """An in-memory `BlobLister` for tests — no network, no creds. Seed it with {key: (size, updated)}."""

    def __init__(self, blobs: dict[str, tuple[int, datetime]] | None = None):
        # key -> BlobInfo
        self._blobs: dict[str, BlobInfo] = {}
        for key, (size, updated) in (blobs or {}).items():
            self._blobs[key] = BlobInfo(key=key, size=int(size), updated=updated)
        self.deleted: list[str] = []

    def add(self, key: str, size: int, updated: datetime) -> None:
        self._blobs[key] = BlobInfo(key=key, size=int(size), updated=updated)

    def list_blobs(self, prefix: str) -> Iterator[BlobInfo]:
        for key, info in sorted(self._blobs.items()):
            if key.startswith(prefix):
                yield info

    def delete_blob(self, key: str) -> None:
        self._blobs.pop(key, None)
        self.deleted.append(key)


class GcsBlobLister:
    """The real `BlobLister` over a GCS bucket. Lazily imports `google-cloud-storage` (kept off the default
    import path, exactly like `content.cloud_store.GcsObjectStoreClient`), so importing these ops for a
    unit test — which injects `FakeBlobLister` — never needs the cloud dep."""

    def __init__(self, bucket_name: str, *, client=None):
        from google.cloud import storage  # lazy: only when a real bucket is walked

        self._client = client or storage.Client()
        self._bucket_name = bucket_name
        self._bucket = self._client.bucket(bucket_name)

    def list_blobs(self, prefix: str) -> Iterator[BlobInfo]:
        for blob in self._client.list_blobs(self._bucket_name, prefix=prefix):
            updated = blob.updated or blob.time_created
            if updated is None:
                updated = datetime.now(timezone.utc)
            elif updated.tzinfo is None:
                updated = updated.replace(tzinfo=timezone.utc)
            yield BlobInfo(key=blob.name, size=int(blob.size or 0), updated=updated)

    def delete_blob(self, key: str) -> None:
        self._bucket.blob(key).delete()


def parse_store_ref(store_ref: str) -> tuple[str, str]:
    """Split ``gs://bucket[/prefix]`` into ``(bucket, prefix)`` — prefix normalized to end in '/' (or '').
    The same normalization `watch-channels.py`'s refresher and `build_stack`'s cloud mode use."""
    if not store_ref.startswith("gs://"):
        raise ValueError(f"store-ref must be gs://bucket[/prefix] (got: {store_ref!r})")
    bucket, _, prefix = store_ref[len("gs://"):].partition("/")
    if not bucket:
        raise ValueError(f"store-ref names no bucket: {store_ref!r}")
    if prefix and not prefix.endswith("/"):
        prefix += "/"
    return bucket, prefix


def store_for_book(store_ref: str, book_uuid: str):
    """THE canonical `store_ref + book_uuid → ContentStore` factory for ops tooling — one copy of the
    physical layout (`<prefix><book_uuid>/…` on gs://, `<dir>/<book_uuid>` locally), byte-identical to
    `build_stack`'s cloud/local `make_store`. Every ops tool that READS a book's store (the reaper's
    live-set walk, the watcher's refresh) MUST come through here: a layout drift between a reader and
    the runtime writer makes trees look empty — for the reaper that is a data-DELETION hazard."""
    import os
    from content.store import ContentStore, LocalDirBackend
    if store_ref.startswith("gs://"):
        from content.cloud_store import CloudObjectStoreBackend, GcsObjectStoreClient
        bucket, prefix = parse_store_ref(store_ref)
        return ContentStore(CloudObjectStoreBackend(GcsObjectStoreClient(bucket),
                                                    prefix=f"{prefix}{book_uuid}/"))
    return ContentStore(LocalDirBackend(os.path.join(os.path.expanduser(store_ref), book_uuid)))


def public_prefix(store_ref: str) -> str:
    """The physical key prefix of the DEPLOYMENT-WIDE public namespace — `<prefix>public/`, a sibling of
    the per-book `<prefix><book_uuid>/`. Derived from `content.store.PUBLIC_NAMESPACE` rather than spelled
    here, for the same reason `store_for_book` exists: a second derivation of the key layout is what made
    every mirrored reel 404, twice. For a local dir store-ref the prefix is empty — the namespace is a
    subdirectory, which `public_store` builds instead."""
    from content.store import PUBLIC_NAMESPACE
    if not store_ref.startswith("gs://"):
        return ""
    _bucket, prefix = parse_store_ref(store_ref)
    return f"{prefix}{PUBLIC_NAMESPACE}/"


def public_store(store_ref: str):
    """THE canonical `store_ref → public-namespace ContentStore` factory for ops tooling — the shared-
    namespace twin of `store_for_book`, byte-identical to what `ContentStore.put(shared=True)` writes
    through (`<prefix>public/<schema>/<ab>/<cd>/<hash>`).

    A PUBLIC book seals nothing: its leaves AND its folder yObjs live here in cleartext (`TreeBook(
    shared=True)`), so this store alone is enough to tree-walk a published book — which is exactly what a
    custodian needs to establish what a de-publish may erase, holding no book key at all."""
    import os
    from content.store import PUBLIC_NAMESPACE, ContentStore, LocalDirBackend
    if store_ref.startswith("gs://"):
        from content.cloud_store import CloudObjectStoreBackend, GcsObjectStoreClient
        bucket, prefix = parse_store_ref(store_ref)
        return ContentStore(CloudObjectStoreBackend(GcsObjectStoreClient(bucket),
                                                    prefix=f"{prefix}{PUBLIC_NAMESPACE}/"))
    return ContentStore(LocalDirBackend(os.path.join(os.path.expanduser(store_ref), PUBLIC_NAMESPACE)))


def key_to_kuri(key: str, book_prefix: str) -> str | None:
    """Reverse the content-store object key back into its kuri, given the book's physical prefix
    (`<prefix><book_uuid>/`). The key layout is `<book_prefix><schema>/<ab>/<cd>/<hash>` (see
    `content.cloud_store.object_key`), so the tail is `<schema>/<ab>/<cd>/<hash>` → `<schema>://<hash>`.
    Returns None for a key that doesn't fit the sharded shape (a stray/foreign object — never reaped
    by kuri identity; the caller treats an unmappable key as a non-candidate)."""
    if not key.startswith(book_prefix):
        return None
    tail = key[len(book_prefix):]
    parts = tail.split("/")
    if len(parts) != 4:                 # schema / ab / cd / hash
        return None
    schema, _ab, _cd, digest = parts
    if not schema or not digest:
        return None
    return f"{schema}://{digest}"
