"""Principal registry (App layer, arch §2/§6): address <-> principal, with key roles.

A principal P owns a set of substrate addresses (keys), each tagged **control** (access-bearing —
may authorize principal-level access decisions) or **operational** (signs content/extrinsics, may
sit in channel sets, but cannot expand P's footprint). The registry enforces:

  - **uniqueness index**: an address belongs to at most ONE active principal (§6 — one authority).
  - **the consent binding** (`authorizes_grant`): a "grant the principal that owns T into a set"
    request is authorized only by a CONTROL key of that same principal. This is the registry side of
    "key-control != principal-consent": the coordinator verifies the control-key *signature* (proof.py)
    and the registry confirms the signer is actually a control key of the target's principal.

Stdlib only; JSON-persisted. Revocation marks a principal revoked and frees its addresses.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from enum import Enum
from typing import Optional


class KeyRole(str, Enum):
    CONTROL = "control"          # access-bearing: may authorize principal-level grants
    OPERATIONAL = "operational"  # acts (signs content/extrinsics) but cannot expand the principal


class RegistryError(Exception):
    pass


@dataclass(frozen=True)
class PrincipalKey:
    address: str
    role: KeyRole


class PrincipalRegistry:
    def __init__(self) -> None:
        # principal_id -> {address: KeyRole}; only ACTIVE principals are kept here.
        self._principals: dict[str, dict[str, KeyRole]] = {}
        self._owner: dict[str, str] = {}  # address -> principal_id (the uniqueness index)
        self._enc_keys: dict[str, str] = {}  # principal_id -> X25519 encryption pubkey (hex)
        self._revoked: set[str] = set()

    def register(self, principal_id: str, keys: list[tuple[str, KeyRole | str]]) -> None:
        if not principal_id or not principal_id.strip():
            raise RegistryError("principal_id required")
        if principal_id in self._principals:
            raise RegistryError(f"principal {principal_id} already registered")
        if principal_id in self._revoked:
            raise RegistryError(f"principal {principal_id} is revoked")
        normalized = {addr: KeyRole(role) for addr, role in keys}
        if not normalized:
            raise RegistryError("a principal needs at least one key")
        for addr in normalized:
            if addr in self._owner:
                raise RegistryError(f"address {addr} already owned by {self._owner[addr]}")
        self._principals[principal_id] = normalized
        for addr in normalized:
            self._owner[addr] = principal_id

    def add_key(self, principal_id: str, address: str, role: KeyRole | str) -> None:
        if principal_id not in self._principals:
            raise RegistryError(f"unknown principal {principal_id}")
        if address in self._owner:
            raise RegistryError(f"address {address} already owned by {self._owner[address]}")
        self._principals[principal_id][address] = KeyRole(role)
        self._owner[address] = principal_id

    def principal_of(self, address: str) -> Optional[str]:
        return self._owner.get(address)

    def role_of(self, address: str) -> Optional[KeyRole]:
        pid = self._owner.get(address)
        return self._principals[pid][address] if pid else None

    def is_control_key(self, address: str) -> bool:
        return self.role_of(address) is KeyRole.CONTROL

    def control_keys(self, principal_id: str) -> list[str]:
        keys = self._principals.get(principal_id, {})
        return sorted(a for a, r in keys.items() if r is KeyRole.CONTROL)

    def set_encryption_key(self, principal_id: str, public_key: bytes) -> None:
        """Register the principal's X25519 **encryption** public key — the key a listener's read grant
        is sealed to (keywrap). Distinct from signing keys (addresses); replaceable; 32 bytes."""
        if principal_id not in self._principals:
            raise RegistryError(f"unknown principal {principal_id}")
        if len(public_key) != 32:
            raise RegistryError(f"encryption public key must be 32 bytes, got {len(public_key)}")
        self._enc_keys[principal_id] = public_key.hex()

    def encryption_key(self, principal_id: str) -> Optional[bytes]:
        """The principal's X25519 encryption public key (raw bytes), or None if unset/inactive."""
        hexkey = self._enc_keys.get(principal_id)
        return bytes.fromhex(hexkey) if hexkey else None

    def authorizes_grant(self, control_key_address: str, target_address: str) -> bool:
        """§6 consent binding: True iff `control_key_address` is a CONTROL key of the SAME
        principal that owns `target_address` (both active)."""
        target_principal = self._owner.get(target_address)
        if target_principal is None:
            return False
        return (self._owner.get(control_key_address) == target_principal
                and self.is_control_key(control_key_address))

    def revoke(self, principal_id: str) -> bool:
        """Revoke a principal: free all its addresses and mark it revoked. Returns True if it was
        active. (On-chain removal of its keys from sets is the coordinator's job.)"""
        keys = self._principals.pop(principal_id, None)
        if keys is None:
            return False
        for addr in keys:
            self._owner.pop(addr, None)
        self._enc_keys.pop(principal_id, None)
        self._revoked.add(principal_id)
        return True

    def is_revoked(self, principal_id: str) -> bool:
        return principal_id in self._revoked

    def to_json(self) -> str:
        return json.dumps({
            "principals": {pid: {a: r.value for a, r in keys.items()}
                           for pid, keys in self._principals.items()},
            "enc_keys": dict(self._enc_keys),
            "revoked": sorted(self._revoked),
        }, sort_keys=True)

    @classmethod
    def from_json(cls, text: str) -> "PrincipalRegistry":
        data = json.loads(text)
        reg = cls()
        for pid, keys in data.get("principals", {}).items():
            reg.register(pid, [(a, KeyRole(r)) for a, r in keys.items()])
        reg._enc_keys = dict(data.get("enc_keys", {}))
        reg._revoked = set(data.get("revoked", []))
        return reg

    @classmethod
    def project_from_principals(cls, principal_yobjs, *, verify_cosignature) -> "PrincipalRegistry":
        """Build the registry as a PROJECTION over inventory-book `principal` yObjs (Phase 2c).

        The canonical source of the App-layer key-role / consent model is now the **inventory book's
        principals** — each a self-verifying co-signed claim — not a separate in-memory registration. For
        each yObj, every `proof[]` item whose co-signature verifies contributes its address with its
        `key_class` (control | operational); the principal's `enc_key` carries over. Forged / unverified
        proof items are dropped. `verify_cosignature(principal_id, address, signature) -> bool` is injected
        so the registry stays decoupled from the content/crypto layer (the caller wires it from
        `content.principal`). The in-memory `register()` path remains for legacy/test scaffolding."""
        reg = cls()
        for p in principal_yobjs:
            pid = p.get("principal_id")
            if not pid:
                continue
            keys = [(item["signed_by"], item.get("key_class") or "operational")
                    for item in p.get("proof", [])
                    if item.get("signed_by")
                    and verify_cosignature(pid, item["signed_by"], item.get("signature", ""))]
            if not keys:
                continue
            reg.register(pid, keys)
            enc = p.get("enc_key")
            if enc:
                reg._enc_keys[pid] = enc
        return reg
