"""Where the hands keep what they built: a book's context snapshot and a codebook's environment tarball,
each keyed by (book, root). A root is a content address, so an entry never goes stale — a later root is a
new key. `latest(book)` names the newest snapshot so a new root is a PATCH of it, not a rebuild.

`MemoryCache` under test; `GcsCache` in production (`gs://<bucket>/<book>/<root-hex>.context.json.gz`,
`…/<root-hex>.environment.tar.gz`, `…/latest.json`). Absence is `None` in both.
"""
from __future__ import annotations

import gzip
import json
from typing import Optional, Protocol


def _hex(root: str) -> str:
    return str(root).split("://", 1)[-1]


class Cache(Protocol):
    def snapshot(self, book: str, root: str) -> Optional[dict]: ...
    def put_snapshot(self, book: str, root: str, snap: dict) -> None: ...
    def latest(self, book: str) -> Optional[dict]: ...
    def environment(self, book: str, root: str) -> Optional[bytes]: ...
    def put_environment(self, book: str, root: str, tar: bytes) -> None: ...


class MemoryCache:
    def __init__(self):
        self.snapshots: dict = {}
        self.environments: dict = {}
        self.newest: dict = {}

    def snapshot(self, book: str, root: str) -> Optional[dict]:
        return self.snapshots.get((book, root))

    def put_snapshot(self, book: str, root: str, snap: dict) -> None:
        self.snapshots[(book, root)] = snap
        self.newest[book] = root

    def latest(self, book: str) -> Optional[dict]:
        root = self.newest.get(book)
        return self.snapshots.get((book, root)) if root else None

    def environment(self, book: str, root: str) -> Optional[bytes]:
        return self.environments.get((book, root))

    def put_environment(self, book: str, root: str, tar: bytes) -> None:
        self.environments[(book, root)] = tar


class GcsCache:  # pragma: no cover — live wiring; the seam is exercised through MemoryCache
    def __init__(self, bucket: str, *, client=None):
        from google.cloud import storage
        self.bucket = (client or storage.Client()).bucket(bucket)

    def _get(self, name: str) -> Optional[bytes]:
        blob = self.bucket.get_blob(name)
        return None if blob is None else blob.download_as_bytes()

    def snapshot(self, book: str, root: str) -> Optional[dict]:
        raw = self._get(f"{book}/{_hex(root)}.context.json.gz")
        return None if raw is None else json.loads(gzip.decompress(raw))

    def put_snapshot(self, book: str, root: str, snap: dict) -> None:
        data = gzip.compress(json.dumps(snap, separators=(",", ":")).encode("utf-8"))
        self.bucket.blob(f"{book}/{_hex(root)}.context.json.gz").upload_from_string(data, content_type="application/gzip")
        self.bucket.blob(f"{book}/latest.json").upload_from_string(json.dumps({"root": root}),
                                                                   content_type="application/json")

    def latest(self, book: str) -> Optional[dict]:
        raw = self._get(f"{book}/latest.json")
        return None if raw is None else self.snapshot(book, json.loads(raw)["root"])

    def environment(self, book: str, root: str) -> Optional[bytes]:
        return self._get(f"{book}/{_hex(root)}.environment.tar.gz")

    def put_environment(self, book: str, root: str, tar: bytes) -> None:
        self.bucket.blob(f"{book}/{_hex(root)}.environment.tar.gz").upload_from_string(tar, content_type="application/gzip")
