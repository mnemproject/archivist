"""Chain-backed verifiers for the coordinator: set membership + referral authority.

These produce two of the four `Verification` inputs the decision consumes:
  - `already_in_set`  — is the target already in the scribe/custodian set? (don't re-grant)
  - `referral_valid`  — is the referrer authorized? (a referrer must themselves be a scribe)

Both read on-chain state: `Metarium.ScribeSetMap` / `Metarium.CustodianSetMap`
(`StorageMap<AccountId, bool, ValueQuery>` — an absent key decodes to `false`). Duck-typed over
the substrate-interface client so unit tests inject a fake; `connect()` builds a live oracle lazily.
The signature verifiers (target key-control + control-key countersignature) are a separate slice.
"""
from __future__ import annotations

from typing import Any, Protocol

from .decision import GrantTarget


class SetMembershipOracle(Protocol):
    def is_in_set(self, target_set: GrantTarget, address: str) -> bool: ...


class ChainSetOracle:
    """`is_in_set` via Metarium.ScribeSetMap / CustodianSetMap (absent -> false)."""

    STORAGE = {GrantTarget.SCRIBE: "ScribeSetMap", GrantTarget.CUSTODIAN: "CustodianSetMap"}

    def __init__(self, client: Any):
        self._client = client

    def is_in_set(self, target_set: GrantTarget, address: str) -> bool:
        result = self._client.query("Metarium", self.STORAGE[target_set], [address])
        value = getattr(result, "value", result)
        return bool(value) if value is not None else False


class ReferralPolicy(Protocol):
    def is_authorized_referrer(self, referrer: str) -> bool: ...


class ScribeReferralPolicy:
    """A referrer is authorized iff they are themselves a scribe — enrollment is membership-gated
    (an existing scribe vouches for a newcomer), so auto-grant can't be self-bootstrapped."""

    def __init__(self, oracle: SetMembershipOracle):
        self._oracle = oracle

    def is_authorized_referrer(self, referrer: str) -> bool:
        return bool(referrer and referrer.strip()) and self._oracle.is_in_set(GrantTarget.SCRIBE, referrer)


def connect(ws_url: str = "ws://127.0.0.1:9944") -> ChainSetOracle:
    """Live set-membership oracle against a node's loopback RPC (live-only — `.[live]` extra)."""
    from mnembook.client import dial_substrate  # noqa: PLC0415 (intentionally lazy)

    # Dial through the stale-socket armor, never a bare SubstrateInterface: the oracle this returns is
    # held for the process lifetime by `coordinator.api:live_app`, and one idle-dropped websocket would
    # wedge every later membership read permanently (see `mnembook.client.dial_substrate`).
    return ChainSetOracle(dial_substrate(ws_url))
