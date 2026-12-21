#!/usr/bin/env python3
"""Mint an identity's SEPARATE 24-word seed for its quantum-safe keys, and keep it where its other key lives.

Decisions D11/D12 (the operator, 6 December 2026: "lets do seperate 24 word seed", the custodian included): every
identity's ML-DSA-87 (and later ML-KEM-1024) key comes from a NEW 24-word seed, bound to the existing address
with `ops/pq-bind.py`. This tool only mints and stores; the words are never printed, never argv.

  ops/pq-words.py mint   --deployment <d> --identity <i>        # an operator identity in the vault:
                                                                 #   keys/pq-words.json (0600), next to join-keys.json
  ops/pq-words.py public --deployment <d> --identity <i>        # its public half (ML-DSA-87 key hash), no secret
  ops/pq-words.py entry  --deployment <d> --identity <i>        # a BORN-NATIVE identity's PQ-seed encryption entry
                                                                 #   (enc_key + the enc_keys[] entry), public only;
                                                                 #   refused for an identity without the marker
  ops/pq-words.py mint-secret --secret <name>-pq-words --project <gcp-project> --for-address <ss58>
                                                                 # a cloud identity (the custodian): a NEW Secret
                                                                 #   Manager secret, written through gcloud's stdin

ROTATION (replace a bound key without losing either seed):
  ops/pq-words.py mint-next --deployment <d> --identity <i>     # keys/pq-words.next.json beside the current seed
  ops/pq-bind.py … rotate --submit                               # current words -> next words, on chain
  ops/pq-words.py promote --deployment <d> --identity <i> --rpc <ws://…> --genesis <0x…>
                                                                 # only if the chain shows the NEXT key bound:
                                                                 #   next -> current, old kept as pq-words.retired-*.json
  A cloud identity rotates to a new secret, `<name>-pq-words-2` (mint-secret), and its record (the custodian
  block's `pq_seed_secret`) is pointed at it after the rotate verifies; the old secret is kept, never rewritten.

Every mint refuses to overwrite: a key may already be bound from a seed, and replacing it would orphan that
key. Back the words up off-cloud like any other seed.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, "..", "services", "content"))

from content import operator_vault as ov  # noqa: E402
from content import pqbind, seed_words  # noqa: E402


def _public(words: str, for_address: str) -> dict:
    signer = pqbind.PqSigner.from_words(words)
    return {"for_address": for_address, "mldsa87_pk_hash": "0x" + signer.pk_hash.hex()}


def cmd_mint(a) -> dict:
    root = ov.vault_root()
    rec = ov.read_identity(root, a.deployment, a.identity)
    if not rec or not rec.get("ss58"):
        raise SystemExit(f"pq-words: no identity {a.identity!r} in deployment {a.deployment!r}")
    pub = ov.write_pq_words(root, a.deployment, a.identity, seed_words.new_mnemonic(), for_address=rec["ss58"])
    signer_hash = pqbind.blake2_256(bytes.fromhex(pub["mldsa87_public_hex"])).hex()
    return {"stored": f"{a.deployment}/{a.identity}/keys/{ov.PQ_WORDS_NAME}", "for_address": pub["for_address"],
            "mldsa87_pk_hash": "0x" + signer_hash, "derivation": pub["derivation"]}


def cmd_mint_next(a) -> dict:
    root = ov.vault_root()
    rec = ov.read_identity(root, a.deployment, a.identity)
    if not rec or not rec.get("ss58"):
        raise SystemExit(f"pq-words: no identity {a.identity!r} in deployment {a.deployment!r}")
    pub = ov.write_pq_words_next(root, a.deployment, a.identity, seed_words.new_mnemonic(), for_address=rec["ss58"])
    return {"stored": f"{a.deployment}/{a.identity}/keys/{ov.PQ_WORDS_NEXT_NAME}", "for_address": pub["for_address"],
            "next_mldsa87_pk_hash": "0x" + pqbind.blake2_256(bytes.fromhex(pub["mldsa87_public_hex"])).hex()}


def cmd_promote(a) -> dict:
    from substrateinterface import SubstrateInterface  # noqa: PLC0415
    root = ov.vault_root()
    cur = ov.read_pq_words(root, a.deployment, a.identity)
    if not cur:
        raise SystemExit(f"pq-words: {a.deployment}/{a.identity} has no PQ words")
    s = SubstrateInterface(url=a.rpc)
    if s.get_block_hash(0).lower() != a.genesis.lower():
        raise SystemExit("pq-words: REFUSED the chain's genesis is not --genesis")
    bound = pqbind.read_state(s, cur["for_address"]).bound_hash()
    if bound is None:
        raise SystemExit("pq-words: REFUSED the account has no bound key on this chain")
    return ov.promote_pq_words_next(root, a.deployment, a.identity, bound_pk_hash=bound)


def cmd_public(a) -> dict:
    rec = ov.read_pq_words(ov.vault_root(), a.deployment, a.identity)
    if not rec:
        raise SystemExit(f"pq-words: {a.deployment}/{a.identity} has no PQ words (mint them first)")
    return {"for_address": rec["for_address"],
            "mldsa87_pk_hash": "0x" + pqbind.blake2_256(bytes.fromhex(rec["mldsa87_public_hex"])).hex(),
            "minted_at": rec.get("minted_at")}


def cmd_entry(a) -> dict:
    """The PUBLIC encryption entry a BORN-NATIVE identity publishes (design PD1/PD2, build plan N2): its PQ-seed
    X25519 `enc_key` and the one `enc_keys[]` entry (scheme, 1,600-byte key, PQ-seed label), derived from its PQ
    words in process; no word, private key or seed is printed. Keyed on the born-native marker of the identity
    record, never on whether PQ words exist: an operator identity holding PQ words for a bound signing key is not
    born-native, its `enc_key` stays where it is until its migration (PQ2m), and this refuses it."""
    root = ov.vault_root()
    rec = ov.read_identity(root, a.deployment, a.identity)
    if not rec or not rec.get("ss58"):
        raise SystemExit(f"pq-words: no identity {a.identity!r} in deployment {a.deployment!r}")
    if not ov.is_pq_native(rec):
        raise SystemExit(f"pq-words: REFUSED {a.deployment}/{a.identity} was not born PQ-native (no "
                         f"{ov.PQ_NATIVE_FIELD} marker); its encryption keys move only at its migration (PQ2m)")
    pq = ov.read_pq_words(root, a.deployment, a.identity) or {}
    keys = ov.read_join_keys(root, a.deployment, a.identity) or {}
    enc_key = str(keys.get("enc_public_hex") or rec.get("enc_public_hex") or "").lower()
    entry = None
    try:
        from scalecodec.utils.ss58 import ss58_decode  # noqa: PLC0415
        from mnem_core.pq_seed import pq_seed_enc_key_entry  # noqa: PLC0415
        entry = pq_seed_enc_key_entry(str(pq.get("pq_mnemonic") or ""), account_public=bytes.fromhex(
            ss58_decode(rec["ss58"])), enc_key_hex=enc_key)
    except Exception:  # noqa: BLE001 — never echo the reason, which may quote the words
        entry = None
    if entry is None:
        raise SystemExit(f"pq-words: REFUSED {a.deployment}/{a.identity}'s PQ words are missing or do not give its "
                         f"enc_key; nothing to publish")
    return {"for_address": rec["ss58"], "enc_key": enc_key, "enc_keys": [entry],
            "pq_native": ov.read_pq_native(root, a.deployment, a.identity)}


def cmd_mint_secret(a, *, run=subprocess.run) -> dict:
    if not re.fullmatch(r"[A-Za-z0-9_-]+" + re.escape(ov.PQ_WORDS_SECRET_SUFFIX) + r"(-[0-9]+)?", a.secret):
        raise SystemExit(f"pq-words: the secret name must end in {ov.PQ_WORDS_SECRET_SUFFIX!r} or "
                         f"'{ov.PQ_WORDS_SECRET_SUFFIX}-<n>' for a rotation (e.g. custodian-key-pq-words)")
    ov._check_secret_name(a.secret, "secret")
    try:
        from scalecodec.utils.ss58 import ss58_decode  # noqa: PLC0415
        account_public = bytes.fromhex(ss58_decode(a.for_address))
    except Exception:  # noqa: BLE001
        raise SystemExit("pq-words: --for-address is not an ss58 address") from None
    exists = run(["gcloud", "secrets", "describe", a.secret, f"--project={a.project}", "--format=value(name)"],
                 capture_output=True, text=True)
    if exists.returncode == 0:
        raise SystemExit(f"pq-words: REFUSED secret {a.secret} already exists in {a.project}; never overwritten")
    words = seed_words.new_mnemonic()
    pqbind.PqSigner.from_words(words, account_public=account_public)     # never the account's own seed
    out = _public(words, a.for_address)
    made = run(["gcloud", "secrets", "create", a.secret, f"--project={a.project}",
                "--replication-policy=automatic", "--data-file=-"],
               input=words, capture_output=True, text=True)
    words = ""
    if made.returncode != 0:
        raise SystemExit(f"pq-words: gcloud could not create {a.secret}: {made.stderr.strip()[-300:]}")
    return {"stored": f"projects/{a.project}/secrets/{a.secret}", **out}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="pq-words.py", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("mint", "public", "entry", "mint-next", "promote"):
        p = sub.add_parser(name)
        p.add_argument("--deployment", required=True)
        p.add_argument("--identity", required=True)
        if name == "promote":
            p.add_argument("--rpc", required=True)
            p.add_argument("--genesis", required=True)
    p = sub.add_parser("mint-secret")
    p.add_argument("--secret", required=True)
    p.add_argument("--project", required=True)
    p.add_argument("--for-address", required=True)
    a = ap.parse_args(argv)
    try:
        out = {"mint": cmd_mint, "public": cmd_public, "entry": cmd_entry, "mint-next": cmd_mint_next,
               "promote": cmd_promote,
               "mint-secret": cmd_mint_secret}[a.cmd](a)
    except (ov.VaultError, pqbind.PqBindError) as e:
        print(f"pq-words: REFUSED {e}", file=sys.stderr)
        return 1
    print(json.dumps(out, indent=1, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
