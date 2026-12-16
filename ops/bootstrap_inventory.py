#!/usr/bin/env python3
"""C4 CLI — bootstrap an operator's inventory book from a JSON spec, in the dependency-correct order.

This is the thin operator-facing wrapper over `physical.bootstrap.bootstrap_inventory` (the tested
orchestration). It turns a declarative spec — the operator's self-declared PROFILE + the real
infrastructure facts (addresses, locations, devices, source media, services, credentials) — into the
content-builder yObjs and files them in the right order, so a run never again hand-rolls the inventory,
loses a hardware/location reference, or hits the `blake3://pending` fixity trap.

It does NOT provision the chain (fund / scribe / custodian / create-channel + set_principal_channel) — that
is the operator's deliberate, key-signing flow (Workflow 1 + the chain skills). Point this at an inventory
book that already has its channel, by passing a built `Stack` via the same env the evals use.

Spec (JSON) shape — every section optional except principal + address:

  {
    "principal": {"principal_id": "op", "principal_kind": "person",
                  "signatures": {"5Op…": "<hex co-sig over the claim>"}, "algo": "sr25519",
                  "profile": {"full_name": "…", "role": "archivist", "email": "…"}},
    "address":   {"address": "5Op…", "key_class": "control", "name": "operator-key"},
    "locations":   [{"id": "site-a", "place_kind": "site", "name": "site-a"}],
    "devices":     [{"id": "host-1", "device_kind": "compute_host", "name": "host-1", "within": "site-a"}],
    "source_media":[{"id": "src-disk", "storage_kind": "harddisk", "serial_number": "SRC-1",
                     "within": "site-a"}],
    "services":    [{"id": "validator", "service_kind": "validator", "name": "validator",
                     "runs_on": "host-1"}],
    "credentials": [{"id": "gw-tls", "credential_kind": "tls_key", "name": "gw-tls",
                     "fingerprint": "sha256:…"}],
    "inventory_disk": {"id": "inv-disk", "storage_kind": "harddisk", "serial_number": "INV-1",
                       "stores": "<book ref>", "within": "site-a"}
  }

Usage:  python ops/bootstrap_inventory.py SPEC.json     # prints the filed order + the source-medium refs
The build (env-driven Stack) is wired in `_build_stack_from_env`; see ops/inventory-eval.py for the live
provisioning that precedes this.
"""
from __future__ import annotations

import json
import sys
from typing import Any


def _pop_id(d: dict) -> tuple[str, dict]:
    d = dict(d)
    aid = d.pop("id")
    return aid, d


def build_assets(spec: dict) -> dict:
    """Turn the declarative spec into `(asset_id, yObj)` inputs for `bootstrap_inventory` (pure, no chain)."""
    from content.address import build_address
    from content.credential import build_credential
    from content.device import build_device
    from content.location import build_location
    from content.principal import build_principal
    from content.service import build_service
    from content.storage import build_storage

    p = spec["principal"]
    principal = (p["principal_id"], build_principal(
        p["principal_id"], p.get("principal_kind", "person"), p["signatures"],
        algo=p.get("algo", "sr25519"), display_name=p.get("display_name"), profile=p.get("profile")))
    a = spec["address"]
    address = (a["address"], build_address(a["address"], key_class=a.get("key_class", "control"),
                                           name=a.get("name", "operator-key")))

    def _many(key, builder, first):
        out = []
        for item in spec.get(key, []):
            aid, kw = _pop_id(item)
            out.append((aid, builder(kw.pop(first), **kw)))
        return out

    return dict(
        principal=principal, address=address,
        locations=_many("locations", build_location, "place_kind"),
        devices=_many("devices", build_device, "device_kind"),
        source_media=_many("source_media", build_storage, "storage_kind"),
        services=_many("services", build_service, "service_kind"),
        credentials=_many("credentials", build_credential, "credential_kind"),
        inventory_disk=(_pop_id(spec["inventory_disk"]) if spec.get("inventory_disk") else None),
    )


def run(inventory: Any, *, signer: Any, spec: dict) -> dict:
    """Build the yObjs from `spec` and file them via the tested orchestration. Returns the summary."""
    from physical.bootstrap import bootstrap_inventory
    return bootstrap_inventory(inventory, signer=signer, **build_assets(spec))


def main(argv: list) -> int:
    if len(argv) != 2:
        print("usage: bootstrap_inventory.py SPEC.json", file=sys.stderr)
        return 2
    spec = json.load(open(argv[1]))
    inventory, signer = _build_stack_from_env()
    summary = run(inventory, signer=signer, spec=spec)
    print(f"filed {len(summary['order'])} records in order: {' → '.join(summary['order'])}")
    if summary["source_media"]:
        print("source-medium refs (pass to ingest as source_medium=):")
        for aid, path in summary["source_media"]:
            print(f"  {aid}: {path}")
    inv_st = summary["inventory_storage"]
    if inv_st:
        print(f"inventory disk {inv_st['asset_id']} anchored at {inv_st['fixity_anchor']}")
    return 0


def _build_stack_from_env():  # pragma: no cover — live-chain wiring, exercised by the operator, not in CI
    """Construct the inventory book + signer from env. Mirrors ops/inventory-eval.py's Stack assembly:
    needs the chain RPC, the inventory channel id, the content key, and the operator keypair. Kept thin and
    out of the unit-tested path so this module imports cleanly without substrate-interface."""
    import os
    from substrateinterface import Keypair, SubstrateInterface  # noqa: PLC0415

    from bootstrap.plan import default_config
    from bootstrap.stack import build_stack
    from content.store import generate_key

    rpc = os.environ["MNEM_RPC"]
    channel_id = int(os.environ["MNEM_INVENTORY_CHANNEL"])
    book_ref = os.environ.get("MNEM_BOOK_REF", "INV")
    key = bytes.fromhex(os.environ["MNEM_CONTENT_KEY_HEX"]) if os.environ.get("MNEM_CONTENT_KEY_HEX") \
        else generate_key()
    op_kp = Keypair.create_from_mnemonic(os.environ["MNEM_OPERATOR_MNEMONIC"], ss58_format=42)
    si = SubstrateInterface(url=rpc)
    cfg = default_config("local", storage_dir=os.environ.get("MNEM_STORE_DIR", "./inv-store"),
                         index_db_path=os.environ.get("MNEM_INDEX_DB", "./inv-index.db"),
                         inventory_channel_id=channel_id, inventory_book_uuid=book_ref)
    stack = build_stack(cfg, chain_client=si, content_key=key)
    return stack.inventory, op_kp


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
