"""P3 — the SHARED-PATH read client for a remote reader (a joiner who runs NO node).

A joiner has no local store and no reach-tier peers (unlike `remote.ReadThroughCache`, which is node-to-node);
it fetches sealed content over the deployment's **media gateway**. This client walks all three read gates
(design: `docs/two-level-authority-and-per-book-keys.md` §"What stays the same" — listener + per-book key +
a reachable authorizer):

  1. **AUTHORIZE** (gate iii, a reachable authorizer): sign the `(book, kuri)` request with the ephemeral
     ed25519 **device key** (`content.reqauth.sign_request`) + carry the one-time chain-rooted **delegation**;
     hand both to `authorize(token, delegation)` (the index's `POST /authorize-request`), which checks gate i
     — the on-chain LISTENER set — and mints a short-TTL capability. The precious chain key never signs a
     request (it signed the delegation once, cold).
  2. **FETCH**: GET `<media>/<book>/objects/<kuri>` with the capability header; the media server
     302-redirects to a signed object-store URL (GCS-authoritative serving) — the HTTP client follows it and
     returns the sealed ciphertext.
  3. **VERIFY**: re-hash — `blake3_kuri(ciphertext) == kuri` (content-addressing → any host's copy is
     interchangeable and a corrupt/substituted blob is rejected; trustless).
  4. **UNSEAL** (gate ii, the per-book key): `unseal(ciphertext, content_key, context=archiver._context(
     channel_id))` — the book's content key from the joiner's keyring (Packet 2, unwrapped via
     `content.keygrants`). Reuses `archiver._context` so the seal/unseal binding can't drift.

Network I/O is INJECTED (`authorize`, `http_get`), so this is unit-tested without a live server; production
wires them to the index `/authorize-request` client + `content.transport`'s urllib `GET` (which follows the
302). `nonce` is injected too (defaults to a random token) so a test is deterministic.
"""
from __future__ import annotations

import secrets
from typing import Any, Callable, Optional

from .archiver import _context
from .crypto import unseal
from .reqauth import sign_request
from .store import blake3_kuri
from .transport import CAPABILITY_HEADER


class RemoteReadError(Exception):
    """A remote read failed a gate — verification (hash mismatch) or fetch/authorize error."""


class RemoteReader:
    """Read sealed content by kuri over the media gateway, for a reader that runs no node. One `RemoteReader`
    is bound to ONE book (its `book_uuid`, `channel_id`, and `content_key` from the keyring); construct another
    for another book. `authorize(token, delegation) -> capability` and `http_get(url, headers) -> bytes` are
    injected transports (both raise on failure)."""

    def __init__(self, *, media_base: str, book_uuid: str, channel_id: int, content_key: bytes,
                 device_key: Any, delegation: Any,
                 authorize: Callable[[Any, Any], str], http_get: Callable[[str, dict], bytes],
                 now: Callable[[], int], nonce: Optional[Callable[[], str]] = None):
        self._media = str(media_base).rstrip("/")
        self._book = book_uuid
        self._channel_id = channel_id
        self._key = content_key
        self._device_key = device_key
        self._delegation = delegation
        self._authorize = authorize
        self._http_get = http_get
        self._now = now
        self._nonce = nonce or (lambda: secrets.token_hex(8))

    def read(self, kuri: str) -> bytes:
        """Fetch → verify → unseal one kuri, returning the PLAINTEXT. Raises `RemoteReadError` if the fetched
        bytes don't content-address to `kuri` (never unseal an unverified blob)."""
        token = sign_request(self._device_key, self._book, kuri, self._now(), self._nonce())
        capability = self._authorize(token, self._delegation)          # index checks the on-chain listener set
        url = f"{self._media}/{self._book}/objects/{kuri}"
        ciphertext = self._http_get(url, {CAPABILITY_HEADER: capability})   # follows the media 302 → signed URL
        if blake3_kuri(ciphertext) != kuri:
            raise RemoteReadError(
                f"content-address mismatch for {kuri} (fetched bytes hash to a different kuri) — refusing to "
                f"unseal an unverified blob")
        return unseal(ciphertext, self._key, context=_context(self._channel_id))
