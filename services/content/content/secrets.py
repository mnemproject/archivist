"""Service secrets — the encrypted yObj a Cloud Run instance unseals at cold start
(docs/cloud-orchestration-plan.md §3).

An application's secrets (API tokens, OAuth client secrets, its state book's content key) live in a
**sealed blob in the content store** — encrypted with a per-service **WRAP KEY** that is NOT the
book key: the cloud (GCP Secret Manager, IAM-scoped to the service's runtime SA) holds ONLY that
32-byte wrap; the CONTENT stays in the store (sovereign, versioned, content-addressed). The service
record's `secrets_ref` carries the blob's kuri — a custody pointer; bytes never enter any record.

    cold start:  fetch wrap key (IAM)  →  get blob by kuri  →  unseal IN MEMORY  →  configure app

- The seal context binds the blob to its service (`mnem-secrets:<provider_ref>`) — a blob lifted
  from one service cannot be unsealed as another's, same AAD discipline as channel sealing.
- **Rotation** = `store_secrets` a new version (a new kuri) + update the record's `secrets_ref`
  (re-file supersedes); instances pick it up on the next cold start. **Revocation** = delete the
  wrap key at the cloud — every instance goes blind at once, the sealed blobs become inert.
- The image never contains secrets; the Cloud Run env never contains plaintext.
"""
from __future__ import annotations

import json
from typing import Any, Callable

from .crypto import seal, unseal
from .tree import canonical_json

_CONTEXT_PREFIX = "mnem-secrets:"


def _context(service: str) -> bytes:
    if not service:
        raise ValueError("secrets need the service's provider_ref (the seal context)")
    return f"{_CONTEXT_PREFIX}{service}".encode()


def seal_secrets(secrets: dict, wrap_key: bytes, *, service: str) -> bytes:
    """Canonical-JSON + seal under the service-bound context. `secrets` is the full config dict the
    instance needs (INCLUDING its state book's content key, hex-encoded, if it reads its book)."""
    return seal(canonical_json(secrets).encode("utf-8"), wrap_key, context=_context(service))


def unseal_secrets(blob: bytes, wrap_key: bytes, *, service: str) -> dict:
    """The inverse — raises (crypto's DecryptionError) on a wrong key OR a wrong service context."""
    return json.loads(unseal(blob, wrap_key, context=_context(service)).decode("utf-8"))


def store_secrets(store: Any, secrets: dict, wrap_key: bytes, *, service: str) -> str:
    """Seal + content-address the secrets blob. Returns its kuri — what the service record carries
    as `secrets_ref`. A rotation stores a NEW version (a new kuri) and re-files the record."""
    return store.put(seal_secrets(secrets, wrap_key, service=service))


def load_secrets(store: Any, kuri: str, wrap_key: bytes, *, service: str) -> dict:
    """Fetch by kuri (the store re-hashes — integrity) + unseal. The read half of rotation-safe
    secrets: whichever kuri the record names is the live version."""
    return unseal_secrets(bytes(store.get(kuri)), wrap_key, service=service)


def cold_start(fetch_wrap_key: Callable[[], bytes], store: Any, secrets_ref: str, *,
               service: str) -> dict:
    """THE runtime entrypoint — what a Cloud Run instance calls first: fetch the wrap key (the
    injected callable wraps Secret Manager / KMS, under the instance's own IAM), load + unseal the
    secrets IN MEMORY, return the config dict. Nothing is written anywhere."""
    return load_secrets(store, secrets_ref, fetch_wrap_key(), service=service)
