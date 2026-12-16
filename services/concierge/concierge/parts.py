"""Where the chunks of an actant's resumable copy wait (docs/residents-build-plan.md R4) until every file of the copy
is complete and its CID verified — then they are streamed into the set's work book and dropped.

One object per chunk (`<prefix>/<job>/<file tag>/<offset>`), never appended in place, so a chunk is either stored
whole or not at all. `MemoryParts` under test; `GcsParts` live, in the hands' own cache bucket (whose lifecycle rule
is the backstop for anything the hands' own expiry sweep missed)."""
from __future__ import annotations

from typing import Optional


class MemoryParts:
    def __init__(self):
        self.objects: dict = {}

    def put(self, name: str, data: bytes) -> None:
        self.objects[name] = bytes(data)

    def get(self, name: str) -> Optional[bytes]:
        return self.objects.get(name)

    def delete(self, name: str) -> None:
        self.objects.pop(name, None)


class GcsParts:  # pragma: no cover — live wiring; the seam is exercised through MemoryParts
    def __init__(self, bucket: str, *, client=None):
        from google.cloud import storage
        self.bucket = (client or storage.Client()).bucket(bucket)

    def put(self, name: str, data: bytes) -> None:
        self.bucket.blob(name).upload_from_string(bytes(data), content_type="application/octet-stream")

    def get(self, name: str) -> Optional[bytes]:
        blob = self.bucket.get_blob(name)
        return None if blob is None else blob.download_as_bytes()

    def delete(self, name: str) -> None:
        from google.api_core.exceptions import NotFound
        try:
            self.bucket.blob(name).delete()
        except NotFound:
            pass
