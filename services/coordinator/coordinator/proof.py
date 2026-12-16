"""Signature proofs for the coordinator: target key-control + control-key consent (§6).

Two distinct proofs, per the key-control != principal-consent separation:
  - TARGET KEY-CONTROL (challenge-response): the coordinator issues a single-use, expiring nonce
    bound to (subject, address); the target signs it with the key for `address` -> proves they
    hold that key. `verify()` checks the signature and consumes the challenge (anti-replay).
  - CONTROL-KEY CONSENT: the principal's CONTROL key signs a canonical grant message
    (`grant_message`) -> authorizes the grant at the principal level. (Whether a given control key
    actually belongs to the principal is an App-layer registry lookup, layered on later.)

Both ride a duck-typed `SignatureVerifier` (live via substrate-interface `Keypair`, offline crypto).
Nonce/clock are injected for deterministic tests; defaults are `secrets.token_hex` / `time.monotonic`.
"""
from __future__ import annotations

import secrets
import time
from dataclasses import dataclass
from typing import Callable, Protocol

from .decision import GrantTarget


class SignatureVerifier(Protocol):
    def verify(self, address: str, message: str, signature: str) -> bool: ...


def grant_message(target_address: str, target_set: GrantTarget) -> str:
    """The canonical message a control key signs to consent to a grant. Deterministic."""
    return f"mnem.grant:{target_set.value}:{target_address}"


def verify_consent(target_address: str, target_set: GrantTarget, control_key_address: str,
                   signature: str, verifier: SignatureVerifier) -> bool:
    """True iff `signature` is the control key's signature over the canonical grant message."""
    return verifier.verify(control_key_address, grant_message(target_address, target_set), signature)


@dataclass
class _Issued:
    challenge: str
    address: str
    expires_at: float


class ChallengeStore:
    """Single-use, expiring challenge-response proving control of an address."""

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
        self._pending: dict[str, _Issued] = {}

    def issue(self, subject: str, address: str) -> str:
        if not subject or not subject.strip():
            raise ValueError("subject required")
        challenge = self._nonce()
        self._pending[subject] = _Issued(challenge, address, self._clock() + self._ttl)
        return challenge

    def verify(self, subject: str, address: str, challenge: str, signature: str) -> bool:
        issued = self._pending.get(subject)
        if issued is None:
            return False
        if self._clock() > issued.expires_at:
            self._pending.pop(subject, None)
            return False
        if issued.address != address or issued.challenge != challenge:
            return False
        ok = self._verifier.verify(address, challenge, signature)
        if ok:
            self._pending.pop(subject, None)  # single-use: consume on success
        return ok

    def pending_count(self) -> int:
        return len(self._pending)


def substrate_signature_verifier() -> SignatureVerifier:
    """Live verifier via substrate-interface `Keypair` (offline crypto, no node). Lazy import."""
    from substrateinterface import Keypair  # noqa: PLC0415 (intentionally lazy)

    class _SubstrateVerifier:
        def verify(self, address: str, message: str, signature: str) -> bool:
            try:
                return Keypair(ss58_address=address).verify(message, signature)
            except Exception:
                return False  # malformed -> fail closed

    return _SubstrateVerifier()
