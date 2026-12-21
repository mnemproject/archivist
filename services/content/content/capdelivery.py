"""Verified capability delivery — seal a short-lived media-server PUSH token to a requester's principal.

The self-serve stream-capability flow (docs/self-serve-stream-capability.md). A joiner who is the on-chain
ACTANT of a media/stream book (e.g. loops) needs a media-server capability to go live — but the media
server verifies with ONE deployment-wide key (`INDEX_CAPABILITY_KEY`) that must NEVER be shared. So the
custodian's request loop MINTS a scoped, short-lived token custodian-side (index.capability.CapabilityMinter
over that key) and delivers it here — SEALED to the requester's verified enc_key, filed into the REQUESTER's
own principal book.

This is the exact shape of `content.keydelivery.deliver_key`, with one difference: what's sealed is a
capability TOKEN (a variable-length `v1.<payload>.<sig>` string), not a 32-byte content key — so it uses the
`keywrap.seal_key_to` primitive directly (which handles arbitrary-length plaintext) rather than the
fixed-key keygrants path. The delivered yObj is a small CLEARTEXT `stream_capability_grant` (the token is
sealed INSIDE it, so the yObj is safe to serve openly, exactly like a keygrants yObj); only the holder of the
recipient enc-private recovers the token.

Security invariants (honored here + at the executor's ACL gate):
  - the deployment capability key NEVER leaves the custodian's process — only a minted, scoped, short-lived
    token reaches this module, and it is delivered ONLY sealed to a verified enc_key;
  - delivery is gated on principal verification (deliverable_enc_key): the principal must verify, the
    requester must be one of its co-signed addresses, and it must carry an enc_key. Any gate failure raises
    `CapabilityDeliveryError` and the caller DEFERS (queues a human seal task) rather than sealing to an
    unverified/stranger key.
"""
from __future__ import annotations

from typing import Any, Callable, Optional

from .keydelivery import deliverable_enc_key
from .keywrap import KeyUnwrapError, unwrap_key_scheme

STREAM_CAPABILITY_GRANT_YTYPE = "/ytypes/stream_capability_grant/"

# Book-local type doc (single construction + validation gate — yettagam-software-design's single-gate
# doctrine; this was a sealed dict with no schema until this pass). uuid = book_uuid (already a real UUID,
# and the grant's own natural key — one grant per book, superseded in place on re-delivery).
CAPABILITY_GRANT_TYPE_DOC = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json", "$version": "1.1.0",
    "$role": "type-definition", "name": "stream_capability_grant", "label": "Stream Capability Grant",
    "description": "Book-local: a short-lived media-server push token, sealed to the requester's verified "
                   "enc_key (v2, X25519 + ML-KEM-1024, to its PQ-seed hybrid key when it publishes one), filed "
                   "into the REQUESTER's own principal book. Cleartext envelope; the ONLY sealed field is "
                   "`sealed_token_hex`; `scheme` names a v2 seal and is absent for v1.",
    "kind": "concrete", "final": False, "singleton": False, "inherits_from": ["/ytypes/base/"],
    "schema": {"type": "object",
               "properties": {"book_uuid": {"type": "string"}, "recipient_public": {"type": "string"},
                              "exp": {"type": "integer"}, "sealed_token_hex": {"type": "string"},
                              "scheme": {"type": "string"}},
               "required": ["book_uuid", "recipient_public", "exp", "sealed_token_hex"]},
}


def _ensure_type(book: Any, *, key: bytes, signer: Any) -> Optional[dict]:
    """Register-or-UPGRADE the book-local `stream_capability_grant` type. Returns the type-def leaf's
    `_pending` record (`{path, kuri, change}`) when it FILED one this call, else None. The caller MUST
    append a returned record to `book._pending` so the type-definition leaf rides the same anchor's
    `documents`/`leaf_kuris` — mirrors `physical.inventory._define_record_type`.

    Version-aware (`local_type_state`, as mnem-core's `correspondence._ensure_type_leaf`): an absent copy is filed
    ("added"), an OLDER same-major copy superseded ("modified"), so a book registered at 1.0.0 learns the 1.1.0
    `scheme` field before its first v2 grant. A current, newer or other-major copy is left alone."""
    from .book_local_types import (TYPE_ABSENT, TYPE_AHEAD, TYPE_CURRENT, TYPE_MAJOR_MISMATCH,
                                   define_local_type, local_type_path, local_type_state)
    from .cascade import normalize_path

    state = local_type_state(book, CAPABILITY_GRANT_TYPE_DOC, key=key)
    if state in (TYPE_CURRENT, TYPE_AHEAD, TYPE_MAJOR_MISMATCH):
        return None
    kuri = define_local_type(book, CAPABILITY_GRANT_TYPE_DOC, key=key, signer=signer)
    return {"path": normalize_path(local_type_path("stream_capability_grant")), "kuri": kuri,
            "change": "added" if state == TYPE_ABSENT else "modified"}


class CapabilityDeliveryError(Exception):
    """Delivery could not be safely automated (principal unverifiable, requester not a verified member,
    or no enc_key). The caller defers to the seal/intelligence path rather than sealing to an unverified
    key — the same defer contract as `keydelivery.KeyDeliveryError`."""


def capability_context(book_uuid: str) -> bytes:
    """Domain-separate the seal by book — a token sealed for book A can't be unwrapped as book B (the AEAD
    check fails). Book-bound context, as directed: `mnem-stream-capability:<book_uuid>`. The unwrap side
    (ops/request-capability.py) must pass the SAME context."""
    return f"mnem-stream-capability:{book_uuid}".encode("utf-8")


def grant_path(book_uuid: str) -> str:
    """The leaf the sealed grant is filed at in the REQUESTER's principal book — one grant per book,
    superseded in place on re-delivery. Mirrors keydelivery's `keyring/<bookUUID>.yobj` home."""
    return f"/capabilities/{book_uuid}.yobj"


def build_capability_grant(token: str, book_uuid: str, recipient: Any, exp: int, *, hybrid: bool = True) -> dict:
    """The cleartext `stream_capability_grant` yObj — the token sealed to `recipient`, plus the
    non-secret metadata a requester needs to find + unwrap + know when it expires. Safe to serve openly:
    the ONLY sensitive thing (the token) is sealed inside `sealed_token_hex`; nothing else is a secret.

    `recipient` is the requester's verified principal RECORD: sealed v2 to its PQ-seed hybrid key and never v1 when it
    carries a PQ-seed entry (`KeyDeliveryError`), else by the tier rule (`content.recipient_seal`); raw 32-byte X25519
    bytes are sealed v1 [transition]. A v2 grant records `scheme`.

    `exp` is the token's own unix expiry (from the minter) — surfaced so a client can tell a live grant
    from a stale one WITHOUT decrypting. The recipient unwraps `sealed_token_hex` with their enc-private
    key (or the bundle from their PQ seed) + `capability_context(book_uuid)`."""
    from .recipient_seal import recipient_enc_key, seal_to
    sealed, scheme = seal_to(token.encode("utf-8"), recipient, context=capability_context(book_uuid),
                             hybrid=hybrid, what=f"the stream capability for book {book_uuid}")
    recipient_public = recipient_enc_key(recipient)
    grant = {
        "ytype": STREAM_CAPABILITY_GRANT_YTYPE, "ytype_label": "Stream Capability Grant",
        "name": f"stream-capability-{book_uuid[:8]}",
        "label": f"stream capability for {book_uuid[:8]}…",
        "description": f"stream capability grant for book {book_uuid}, expires {int(exp)}",
        "uuid": book_uuid, "graph": [],
        "book_uuid": book_uuid,
        "recipient_public": recipient_public.hex(),
        "exp": int(exp),
        "sealed_token_hex": sealed.hex(),
    }
    if scheme is not None:
        grant["scheme"] = scheme
    return grant


def deliver_capability(token: str, book_uuid: str, principal_yobj: Optional[dict],
                       requester_address: str, *, exp: int,
                       verify: Callable[[str, bytes, str], bool]) -> dict:
    """Seal `token` for `book_uuid` to the requester's VERIFIED principal record (v2 to its PQ-seed hybrid key, never
    v1 when it carries one) and return the cleartext `stream_capability_grant` yObj (to file into the REQUESTER's
    principal book at `grant_path`). Raises `CapabilityDeliveryError` if the verification gate fails or the record
    cannot be sealed v2 and must not be sealed v1 — the caller then defers (queues a seal task) instead of sealing
    to an unverified key. NEVER logs or returns the raw token except sealed."""
    enc_key = deliverable_enc_key(principal_yobj, requester_address, verify=verify)
    if enc_key is None:
        raise CapabilityDeliveryError(
            f"cannot auto-deliver a stream capability for book {book_uuid} to {requester_address}: "
            f"principal does not verify, requester is not a verified member, or no enc_key on file — "
            f"defer to the seal/intelligence loop")
    from .keydelivery import KeyDeliveryError
    try:
        return build_capability_grant(token, book_uuid, principal_yobj, exp)
    except KeyDeliveryError as exc:
        raise CapabilityDeliveryError(f"cannot deliver a stream capability for book {book_uuid} to "
                                      f"{requester_address}: {exc}") from exc


def validate_capability_grant(book: Any, grant: dict, *, key: bytes, signer: Any) -> Optional[dict]:
    """Register the book-local `stream_capability_grant` type (if not already) and schema-validate `grant`
    — call this BEFORE filing it. Mutates `grant` in place (stamps `ytype_version`). The delivery caller
    (`autoapprover.live.CapabilityDeliverer`) keeps its own file/pending/anchor bookkeeping; this is just
    the single construction+validation gate every yObj must pass through before it's persisted.

    Returns the type-def leaf's `_pending` record when a book-local type was FILED this call (else None);
    the caller MUST append it to `book._pending` so the type definition is attested by the anchor commit
    (see `_ensure_type`)."""
    from .book_local_types import book_local_resolver
    from .schema import validate_yobj

    typedef = _ensure_type(book, key=key, signer=signer)
    validate_yobj(grant, strict=True, require_schema=True, load=book_local_resolver(book, key=key))
    return typedef


def unwrap_capability(grant_yobj: dict, recipient_private: bytes) -> str:
    """A requester recovers the capability token from their `stream_capability_grant`. Raises
    `KeyUnwrapError` if the private key / book context doesn't match (the AEAD check fails). The client
    (ops/request-capability.py) then writes the token to a 0600 file for ops/stream.py."""
    book_uuid = grant_yobj["book_uuid"]
    wrapped = bytes.fromhex(grant_yobj["sealed_token_hex"])
    raw = unwrap_key_scheme(wrapped, recipient_private, scheme=grant_yobj.get("scheme"),
                            context=capability_context(book_uuid))
    return raw.decode("utf-8")


__all__ = [
    "STREAM_CAPABILITY_GRANT_YTYPE",
    "CAPABILITY_GRANT_TYPE_DOC",
    "CapabilityDeliveryError",
    "KeyUnwrapError",
    "capability_context",
    "grant_path",
    "build_capability_grant",
    "deliver_capability",
    "validate_capability_grant",
    "unwrap_capability",
]
