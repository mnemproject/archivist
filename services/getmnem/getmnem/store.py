"""The release bucket, as getmnem sees it: read releases, read and overwrite link records, sign a download URL.

    <product>/<version>.zip       uploaded once by `ops/release-code.py publish`; never changed
    <product>/latest.json         the signed pointer to the current release; replaced when a chain is added
    links/<jti>.json              one record per link (getmnem's own writes; the record is the authority)
    public/reading-room/...       the room's `ops/release.py publish`: latest.json, .sig, payload zips (served
                                  publicly by the operator's decision, 2026-11-29; read-only here)

    files/<blake3 hex>            a release-line build's file, copied by the nightly (never overwritten); only
                                  signed out, pinned to a generation getmnem has itself hashed to the name
    records/<blake3 hex>          a release record's sealed leaf, copied by the nightly; read and re-hashed

The release lines read those two prefixes through a second `GcsStore` (`GETMNEM_RELEASE_BUCKET`, the same
`mnem-releases` bucket), read-only. getmnem holds NO access to any deployment's content bucket (the operator,
2026-12-03).

The service account can read everything above and write only `links/` (an IAM condition on the object-name
prefix). Every record write carries a generation precondition — `create` is if-generation-match 0, `replace`
the generation that was read — so two downloads at once cannot lose a count, and nothing is ever written
blind. The zip itself never passes through the service: `signed_url` hands the holder a 5-minute V4 URL.

`MemoryStore` is the test double. It keeps generations and refuses a stale `replace` exactly as GCS answers
a failed precondition, because the download counter depends on that refusal.
"""
from __future__ import annotations

import threading
from typing import Optional


class MemoryStore:
    def exists(self) -> bool:
        """The bucket itself is there (a MemoryStore always is)."""
        return True

    def __init__(self):
        self._data: dict = {}            # key -> (bytes, generation)
        self._meta: dict = {}            # key -> custom metadata (what `seed` set)
        self._gen = 0
        self._lock = threading.Lock()
        self.signed: list = []           # (key, ttl_seconds, filename) for every URL handed out
        self.signed_generations: list = []   # the generation each of those URLs is pinned to
        self.hashed: list = []           # (key, generation) for every object `blake3_of` read

    # the test's own hand (what release-code.py publish would have uploaded)
    def seed(self, key: str, data: bytes, metadata: Optional[dict] = None) -> None:
        with self._lock:
            self._gen += 1
            self._data[key] = (bytes(data), self._gen)
            self._meta[key] = dict(metadata or {})

    def stat(self, key: str) -> Optional[dict]:
        """`{"size", "generation", "metadata"}` (custom metadata) or None when absent."""
        with self._lock:
            got = self._data.get(key)
            return {"size": len(got[0]), "generation": got[1],
                    "metadata": dict(self._meta.get(key) or {})} if got else None

    def blake3_of(self, key: str, generation) -> Optional[str]:
        """The blake3 hex of that generation's bytes, or None when that generation is not the live one."""
        import blake3
        with self._lock:
            self.hashed.append((key, generation))
            got = self._data.get(key)
            if not got or got[1] != generation:
                return None
            return blake3.blake3(got[0]).hexdigest()

    def get(self, key: str) -> Optional[tuple]:
        """`(bytes, generation)` or None when absent."""
        with self._lock:
            got = self._data.get(key)
            return (got[0], got[1]) if got else None

    def size(self, key: str) -> Optional[int]:
        with self._lock:
            got = self._data.get(key)
            return len(got[0]) if got else None

    def create(self, key: str, data: bytes) -> bool:
        with self._lock:
            if key in self._data:
                return False
            self._gen += 1
            self._data[key] = (bytes(data), self._gen)
            return True

    def replace(self, key: str, data: bytes, generation) -> bool:
        if generation is None:                       # no precondition is never a blind write
            return False
        with self._lock:
            got = self._data.get(key)
            if not got or got[1] != generation:
                return False
            self._gen += 1
            self._data[key] = (bytes(data), self._gen)
            return True

    def signed_url(self, key: str, *, ttl_seconds: int, filename: str, generation=None) -> str:
        self.signed.append((key, ttl_seconds, filename))
        self.signed_generations.append(generation)
        g = f"&generation={generation}" if generation is not None else ""
        return f"https://storage.example/{key}?X-Goog-Expires={ttl_seconds}{g}&sig=fake"


class GcsStore:  # pragma: no cover — live wiring; the seam is exercised through MemoryStore
    def __init__(self, bucket: str, *, client=None):
        from google.cloud import storage
        self._bucket = (client or storage.Client()).bucket(bucket)

    def exists(self) -> bool:
        """The release bucket is there and holds records: one object listed under `records/`. Needs only
        `storage.objects.list` (getmnem's account has objectViewer, not `buckets.get`). A missing bucket raises
        NotFound; a wiped `records/` is False. `get` answers None for any 404, so it cannot tell these apart."""
        from .releases import RECORDS_PREFIX
        return next(iter(self._bucket.list_blobs(prefix=RECORDS_PREFIX, max_results=1)), None) is not None

    def get(self, key: str) -> Optional[tuple]:
        from google.api_core.exceptions import NotFound, PreconditionFailed
        for _ in range(3):
            blob = self._bucket.get_blob(key)
            if blob is None:
                return None
            try:                                     # bytes and generation from ONE object generation
                return blob.download_as_bytes(if_generation_match=blob.generation), blob.generation
            except (NotFound, PreconditionFailed):
                continue
        raise RuntimeError(f"{key} kept changing while it was read")

    def size(self, key: str) -> Optional[int]:
        blob = self._bucket.get_blob(key)
        return None if blob is None else int(blob.size)

    def stat(self, key: str) -> Optional[dict]:
        """One metadata GET: `{"size", "generation", "metadata"}`, or None."""
        blob = self._bucket.get_blob(key)
        return None if blob is None else {"size": int(blob.size), "generation": int(blob.generation),
                                          "metadata": dict(blob.metadata or {})}

    def blake3_of(self, key: str, generation) -> Optional[str]:
        """Stream THAT generation of the object through blake3 (never held whole in memory), or None when it is
        gone. The read is pinned, so a replacement mid-read fails instead of mixing two objects' bytes."""
        import blake3
        from google.api_core.exceptions import NotFound, PreconditionFailed

        h = blake3.blake3()

        class _Sink:
            def write(self, b):
                h.update(b)
                return len(b)

        try:
            self._bucket.blob(key, generation=int(generation)).download_to_file(_Sink())
        except (NotFound, PreconditionFailed):
            return None
        return h.hexdigest()

    def _put(self, key: str, data: bytes, generation) -> bool:
        from google.api_core.exceptions import PreconditionFailed
        try:
            self._bucket.blob(key).upload_from_string(data, content_type="application/json",
                                                     if_generation_match=generation)
            return True
        except PreconditionFailed:
            return False

    def create(self, key: str, data: bytes) -> bool:
        return self._put(key, data, 0)

    def replace(self, key: str, data: bytes, generation) -> bool:
        if generation is None:
            return False
        return self._put(key, data, generation)

    def signed_url(self, key: str, *, ttl_seconds: int, filename: str, generation=None) -> str:
        """A V4 signed GET URL. Cloud Run's credentials hold no private key, so the URL is signed through the
        IAM signBlob API (the service account needs roles/iam.serviceAccountTokenCreator on itself). With
        `generation`, the URL names that generation: if the object is replaced, it 404s rather than serving the
        new bytes."""
        import datetime

        import google.auth
        import google.auth.transport.requests

        creds, _ = google.auth.default()
        creds.refresh(google.auth.transport.requests.Request())
        return self._bucket.blob(key).generate_signed_url(
            version="v4", expiration=datetime.timedelta(seconds=ttl_seconds), method="GET",
            service_account_email=creds.service_account_email, access_token=creds.token,
            response_disposition=f'attachment; filename="{filename}"',
            **({"generation": int(generation)} if generation is not None else {}))
