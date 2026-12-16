"""The restore bundle manifest — the self-describing index a decommissioned deployment leaves on disk, and the
recipe `mnem-restore` reads to bring it back. Design: `docs/deployment-lifecycle.md` §5.

Decommission is a safe COLD ARCHIVE, not deletion: sudo writes this manifest alongside the archived content +
the archive-node DB + the chain code, so the whole deployment is restorable. The manifest records POINTERS +
verification anchors, NEVER secrets:
- `genesis_hash` — restore MUST reproduce it verbatim (bookUUIDs = uuid5(genesis:channel), the read-request
  delegation context, and mnem:// permalinks all bind to it), so the chainspec is archived byte-for-byte.
- `chain` — the code (repo@commit) + `spec_version` + the archive-node DB snapshot location (= the full
  on-chain state; restoring it brings back every resolver/channel/ACL/root_kuri intact).
- `channels` — per archived book: `{book_uuid, channel, root_kuri, disk_path}`. `root_kuri` is the FIXITY
  ANCHOR restore re-verifies the disk content against.
- `key_custody` — POINTERS to where keys are backed up off-system (`{kind, fingerprint, location}`) — the
  keyring + validator/session/sudo keys. **NEVER the key bytes** (a guard rejects a manifest that carries any).

The inventory/principal book is the fuller manifest (what runs, where); this is the bundle's top-level index.
"""
from __future__ import annotations

import json
import os
from typing import Any, Callable

_SECRET_FIELD_HINTS = ("secret", "seed", "private", "key_bytes", "mnemonic", "keyhex", "key_hex")


def _assert_no_secrets(key_custody: list) -> None:
    """A restore manifest records key CUSTODY (where a key is backed up), never the bytes. Reject any custody
    entry whose field names hint at secret material — the same discipline as the credential yObj."""
    for entry in key_custody or []:
        for field in entry:
            if any(hint in str(field).lower() for hint in _SECRET_FIELD_HINTS):
                raise ValueError(
                    f"restore manifest key_custody entry has a secret-looking field {field!r} — record only a "
                    f"custody POINTER (kind / non-secret fingerprint / off-system location), never key bytes")


def build_restore_manifest(*, name: str, genesis_hash: str, chain_code: str, spec_version: Any,
                           archive_db: str, channels: list, key_custody: list, nodes: list,
                           created_at: str) -> dict:
    """Assemble the restore bundle's top-level index (see the module docstring). `channels` = `[{book_uuid,
    channel, root_kuri, disk_path}]`; `key_custody` = `[{kind, fingerprint, location}]` (pointers only — a
    secret-looking field raises). Pure: assembles a dict from the passed facts, stamps nothing itself."""
    _assert_no_secrets(key_custody)
    return {
        "name": name,
        "created_at": created_at,
        "genesis_hash": genesis_hash,
        "chain": {"code": chain_code, "spec_version": spec_version, "archive_db": archive_db},
        "channels": list(channels),
        "key_custody": list(key_custody),
        "nodes": list(nodes),
    }


def write_restore_manifest(path: str, manifest: dict) -> None:
    """Write the manifest as JSON beside the archive (0644 — it holds only pointers, no secrets)."""
    _assert_no_secrets(manifest.get("key_custody", []))
    path = os.path.expanduser(path)
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2, sort_keys=True)


def read_restore_manifest(path: str) -> dict:
    with open(os.path.expanduser(path), encoding="utf-8") as f:
        return json.load(f)


def verify_bundle_content(manifest: dict, resolve_root: Callable[[int], Any]) -> list:
    """Manifest↔chain AGREEMENT pre-flight for restore (NOT a content fixity check): for each archived channel,
    the on-chain `root_kuri` the restored chain reports (`resolve_root(channel)`) MUST equal the manifest's
    recorded `root_kuri`. Returns the list of MISMATCHED channels (empty = the restored chain agrees with the
    manifest the bundle was written against). `resolve_root` is injected (the restored chain client / a fake in
    tests).

    IMPORTANT — this does NOT touch the re-hydrated store or re-hash any content: both values ultimately trace
    to the same decommission-time snapshot, so an empty result only proves the chain came back consistent with
    the bundle, NOT that the disk blobs are present/intact. The GENUINE content re-derivation is
    `physical.preservation.verify_fixity(inventory, accession, store, …)`, which re-hashes the store against the
    `fixity_anchor`. Restore must run BOTH: this as a cheap manifest sanity gate, verify_fixity per channel for
    real fixity (see mnem-restore step 3)."""
    mismatched = []
    for ch in manifest.get("channels", []):
        if resolve_root(ch["channel"]) != ch.get("root_kuri"):
            mismatched.append(ch)
    return mismatched
