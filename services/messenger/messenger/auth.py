"""The messenger signed-request envelope — the third auth lane (see docs/messenger-design.md §3).

Members hold NO seat on the messages book; they authenticate to the SERVICE by signing each request with
their substrate key. Every request carries three headers:

    X-Mnem-Address     the ss58 address acting (the `from`)
    X-Mnem-Timestamp   unix seconds when the request was signed (freshness / anti-replay)
    X-Mnem-Signature   sr25519 signature (hex) over the canonical request string

The canonical string binds the method, path, timestamp, and a hash of the body, so a captured signature
cannot be replayed against a different route or a mutated body, and only within a short freshness window.
(Replaying an identical /send inside the window is harmless: the message uuid is deterministic, so re-filing
supersedes the same leaf — the send is idempotent.) Verification is delegated to an injected
`verify(address, message, signature_hex) -> bool` (sr25519), so this module has no chain dependency and is
trivially testable. Party-agnostic: the address is just a keypair — person or agent, same lane.
"""
from __future__ import annotations

import hashlib
import time as _time

from typing import Callable, Optional

CANON_PREFIX = "mnem-messenger:v1"
DEFAULT_WINDOW = 300  # seconds a signed request stays valid (clock skew + in-flight)


class AuthError(Exception):
    """Raised when a request fails authentication. `status` maps to the HTTP code the app returns."""

    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


def body_hash(body: bytes) -> str:
    """sha256 hex of the raw request body (empty-body → the hash of b'')."""
    return hashlib.sha256(body or b"").hexdigest()


def canonical_request(method: str, path: str, timestamp: str, body: bytes) -> str:
    """The exact string the client signs and the server reconstructs. The client MUST sign this verbatim
    (see `ops/messenger.py`)."""
    return f"{CANON_PREFIX}:{method.upper()}:{path}:{timestamp}:{body_hash(body)}"


def verify_request(headers: dict, method: str, path: str, body: bytes, *,
                   verify: Callable[[str, str, str], bool],
                   now: Callable[[], float] = _time.time,
                   window: int = DEFAULT_WINDOW) -> str:
    """Authenticate a request → the proven ss58 address, or raise `AuthError`.

    Checks, in order: the three headers are present; the timestamp is a fresh integer within `window`
    of now (rejects stale + far-future); and the signature over `canonical_request(...)` binds to the
    claimed address. `headers` is case-insensitive-keyed (FastAPI's `request.headers` is)."""
    address = headers.get("x-mnem-address")
    timestamp = headers.get("x-mnem-timestamp")
    signature = headers.get("x-mnem-signature")
    if not address or not timestamp or not signature:
        raise AuthError(401, "signed request required (X-Mnem-Address / -Timestamp / -Signature)")
    try:
        ts = int(timestamp)
    except (TypeError, ValueError):
        raise AuthError(401, "X-Mnem-Timestamp must be unix seconds")
    if abs(now() - ts) > window:
        raise AuthError(401, "request expired or clock skew too large — re-sign with a fresh timestamp")
    canonical = canonical_request(method, path, timestamp, body)
    try:
        ok = verify(address, canonical, signature)
    except Exception:  # noqa: BLE001 — a malformed address/sig is an auth failure, not a 500
        ok = False
    if not ok:
        raise AuthError(401, "signature does not verify for the claimed address")
    return address
