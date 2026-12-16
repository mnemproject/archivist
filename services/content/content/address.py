"""The address yObj (Phase 2d) — an ss58 on-chain keypair the operator controls (the addresses/ folder).

PUBLIC identity only: the address string, its signature scheme, key-class, and lifecycle. The SECRET
material that signs for this address (its seed) is NEVER here — it lives in a credential yObj
(credentials/), which `addresses/` structurally cannot home. That split keeps the "addresses are ss58
public identity" invariant clean.

Like principal.py/commit.py this is a pure builder returning a schema-valid `/ytypes/address/` (2.0.0)
yObj — it carries base's required fields so it validates against the resolved (base ⊕ address) schema.
Relationships are authored as base `graph` edges in ONE authoritative direction (the reverse is derived
at read time, never stored): the key is `custody:sealedOn` a device, and on rotation it
`identity:supersedes` the prior address (the address→address rotation chain). The principal→address
`identity:controls` claim lives on the principal side, not here.

The schema declares its vocabularies as `x:enum` (a hint jsonschema does NOT enforce), so the builder
enforces them itself — an out-of-vocabulary value raises ValueError rather than silently corrupting an
immutable, content-addressed yObj.
"""
from __future__ import annotations

import re
from typing import Optional
from uuid import UUID, uuid5

from .tree import yobj_kuri

ADDRESS_YTYPE = "/ytypes/address/"

# the address 2.0.0 x:enum vocabularies
KEY_SCHEMES = ("sr25519", "ed25519", "secp256k1", "ecdsa", "rsa", "other")
KEY_CLASSES = ("control", "operational")
STATUSES = ("active", "revoked", "superseded")
ADDRESS_FORMATS = ("ss58", "0x", "did", "pgp", "other")

# the closed-vocabulary edge predicates this yObj authors (base graph[].predicate enum)
SEALED_ON = "custody:sealedOn"
SUPERSEDES = "identity:supersedes"

# stable namespace: a deterministic uuid keeps the yObj byte-for-byte reproducible (never random)
_ADDRESS_UUID_NAMESPACE = UUID("a44d6e55-1c2d-4e3f-8a9b-0c1d2e3f4a5b")

_NAME_RE = re.compile(r"[^A-Za-z0-9_-]+")


def _safe_name(s: str) -> str:
    """A base-`name`-safe slug (`^[a-zA-Z0-9_-]+$`) from an arbitrary string."""
    return _NAME_RE.sub("_", s).strip("_") or "address"


def _leaf_label(path: str) -> str:
    """A human-ish label for an edge target: its last path segment, minus a trailing `.yobj`."""
    seg = path.rstrip("/").split("/")[-1]
    return seg[:-5] if seg.endswith(".yobj") else seg or path


def _edge(predicate: str, ytype: str, ytype_label: str, yobj: str) -> dict:
    """One base `graph` edge — carries the full required set (predicate, ytype, ytype_label, yobj,
    yobj_label) so it validates against base's edge schema."""
    return {"predicate": predicate, "ytype": ytype, "ytype_label": ytype_label,
            "yobj": yobj, "yobj_label": _leaf_label(yobj)}


def build_address(address: str, *, key_scheme: str = "sr25519", key_class: str = "operational",
                  status: str = "active", address_format: str = "ss58",
                  valid_from: Optional[str] = None, valid_until: Optional[str] = None,
                  sealed_on: Optional[str] = None, supersedes: Optional[str] = None,
                  name: Optional[str] = None, label: Optional[str] = None,
                  description: Optional[str] = None, uuid: Optional[str] = None) -> dict:
    """Build a schema-valid `/ytypes/address/` (2.0.0) yObj for one on-chain keypair.

    `address`     — the ss58 (or other-format) public identifier; the only type-required field.
    `key_scheme`  — signature scheme ∈ KEY_SCHEMES (default sr25519, the substrate default).
    `key_class`   — control | operational. `control` may authorize principal-level grants; `operational`
                    signs but cannot expand the principal.
    `status`      — active | revoked | superseded (lifecycle).
    `valid_from` / `valid_until` — ISO-8601 lifecycle window; passed in to keep the builder pure (no
                    wall-clock), and omitted entirely when None (never a null in an immutable yObj).
    `sealed_on`   — lookup path of the device this key's secret is sealed on → a `custody:sealedOn` edge.
    `supersedes`  — lookup path of the prior address this key rotates over → an `identity:supersedes`
                    edge (the rotation chain is an authoritative edge, never a scalar field).
    `name`/`label`/`description`/`uuid` — base fields; `uuid` defaults to a deterministic uuid5 of the
                    address, `name` to a schema-safe slug of it.

    Raises ValueError on an empty address or an out-of-vocabulary enum value (jsonschema cannot — the
    schema uses x:enum hints)."""
    if not address:
        raise ValueError("address is required")
    for field, value, allowed in (("key_scheme", key_scheme, KEY_SCHEMES),
                                  ("key_class", key_class, KEY_CLASSES),
                                  ("status", status, STATUSES),
                                  ("address_format", address_format, ADDRESS_FORMATS)):
        if value not in allowed:
            raise ValueError(f"{field}={value!r} not in {allowed}")

    graph = []
    if supersedes:
        graph.append(_edge(SUPERSEDES, ADDRESS_YTYPE, "Address", supersedes))
    if sealed_on:
        graph.append(_edge(SEALED_ON, "/ytypes/device/", "Device", sealed_on))

    yobj = {
        "ytype": ADDRESS_YTYPE,
        "ytype_label": "Address",
        "name": _safe_name(name) if name else _safe_name(address),
        "label": label or address,
        "description": description or f"On-chain {address_format} address ({key_scheme}, {key_class}).",
        "uuid": uuid or str(uuid5(_ADDRESS_UUID_NAMESPACE, f"address:{address}")),
        "address": address,
        "key_scheme": key_scheme,
        "key_class": key_class,
        "status": status,
        "address_format": address_format,
        "graph": graph,
    }
    if valid_from is not None:
        yobj["valid_from"] = valid_from
    if valid_until is not None:
        yobj["valid_until"] = valid_until
    return yobj


def address_kuri(addr_yobj: dict) -> str:
    """The content address of an address yObj — `blake3://<hash>` (like any yObj)."""
    return yobj_kuri(addr_yobj)
