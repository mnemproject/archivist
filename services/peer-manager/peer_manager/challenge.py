"""Challenge-response: prove control of the claimed address before admission (arch §6).

Flow: `issue()` a single-use, expiring nonce bound to (peer_id, address); the requester signs
it with the key for `address`; `verify()` checks the signature (via an injected
`SignatureVerifier`) AND that the challenge was issued for this peer, matches the address, isn't
expired — then consumes it (anti-replay). This separates "prove you hold the key" (here) from
"is the address a scribe" (oracle) and "does the principal authorize this" (coordinator §6).

The nonce source and clock are injected so the store is deterministic in tests; defaults are
`secrets.token_hex` and `time.monotonic`. The live sr25519/ed25519 verifier is built lazily
from `substrate-interface` (offline crypto — no node).
"""
from __future__ import annotations

import secrets
import time
from dataclasses import dataclass
from typing import Callable, Optional, Protocol


class SignatureVerifier(Protocol):
    def verify(self, address: str, message: str, signature: str) -> bool: ...


@dataclass
class _Issued:
    challenge: str
    address: str
    expires_at: float


class ChallengeStore:
    def __init__(
        self,
        verifier: SignatureVerifier,
        ttl_seconds: float = 300.0,
        nonce_factory: Callable[[], str] = lambda: secrets.token_hex(16),
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._verifier = verifier
        self._ttl = ttl_seconds
        self._nonce = nonce_factory
        self._clock = clock
        self._pending: dict[str, _Issued] = {}  # keyed on peer_id

    def issue(self, peer_id: str, address: str) -> str:
        """Issue a fresh challenge bound to (peer_id, address). Overwrites any prior one."""
        if not peer_id or not peer_id.strip():
            raise ValueError("peer_id required")
        challenge = self._nonce()
        self._pending[peer_id] = _Issued(challenge, address, self._clock() + self._ttl)
        return challenge

    def verify(self, peer_id: str, address: str, challenge: str, signature: str) -> bool:
        """True iff a matching, unexpired challenge was issued and the signature is valid.
        Consumes the challenge on success (single-use); expiry bounds failed attempts."""
        issued = self._pending.get(peer_id)
        if issued is None:
            return False
        if self._clock() > issued.expires_at:
            self._pending.pop(peer_id, None)
            return False
        if issued.address != address or issued.challenge != challenge:
            return False
        ok = self._verifier.verify(address, challenge, signature)
        if ok:
            self._pending.pop(peer_id, None)  # single-use: consume on success
        return ok

    def pending_count(self) -> int:
        return len(self._pending)


def substrate_signature_verifier() -> SignatureVerifier:
    """Live verifier via substrate-interface `Keypair` (offline crypto, no node). Lazy import
    so the dep is only needed when actually verifying signatures (`pip install '.[live]'`)."""
    from substrateinterface import Keypair  # noqa: PLC0415 (intentionally lazy)

    class _SubstrateVerifier:
        def verify(self, address: str, message: str, signature: str) -> bool:
            try:
                return Keypair(ss58_address=address).verify(message, signature)
            except Exception:
                return False  # malformed signature/address -> fail closed

    return _SubstrateVerifier()
