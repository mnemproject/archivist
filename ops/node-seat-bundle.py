#!/usr/bin/env python3
"""Write the archive node's host-chain seat as a `mnem-node-seat/1` bundle on STDOUT, for Secret Manager.

docs/chain-sleep-mode.md §2, mnem-chain-sleep setup 2/4. The node's pusher (`/opt/mnem-host-push/host-push`, installed
by skills/metarium-chain-deployment/assets/install-host-pusher.sh) rebuilds a throwaway vault from this
bundle at every run (`host-push-vault.py`). Run it on the OPERATOR's machine, from the vault that holds the
seat, piped straight into the secret — the bundle never lands in a file:

    ops/node-seat-bundle.py --deployment <host> --identity chain-<name>-node --book <data book uuid> |
      gcloud secrets versions add node-host-key --project <tenant project> --data-file=-

What goes in: the seat's `deployment.json` (endpoints; any embedded relay_token dropped), its identity record
(label, ss58, enc_public_hex), `keys/join-keys.json`, `keys/relay.token`, and ONE key from its keyring — the
data book's. Nothing else the vault holds: the node can push to that book and open nothing more.

REFUSES (exit 2, nothing written) when stdout is a terminal (the bundle holds the seat's mnemonic), when the
bound identity is not an operator seat, its join keys are missing or are another address's, it has no relay
token, its keyring has no key for --book, or the deployment record has no index / media / relay_url.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys

_OPS = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _OPS)

import _vault_cli as vcli  # noqa: E402 — the ONE door into the operator vault

FORMAT = "mnem-node-seat/1"
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def build_bundle(ctx, book: str) -> dict:
    if not _UUID.match(book or ""):
        vcli.refuse(f"--book {book!r} is not a book uuid")
    jk = ctx.join_keys() or {}
    if not jk.get("sr25519_mnemonic"):
        vcli.refuse(f"{ctx.deployment}/{ctx.identity} holds no join keys in the vault")
    if jk.get("sr25519_address") != ctx.ss58:
        vcli.refuse(f"the join keys of {ctx.deployment}/{ctx.identity} are {jk.get('sr25519_address')!r}'s, not "
                    f"{ctx.ss58}'s — refusing to bundle another seat's keys")
    token = ctx.relay_token()
    if not token:
        vcli.refuse(f"{ctx.deployment}/{ctx.identity} holds no relay token (keys/relay.token); the node anchors "
                    f"over the relay")
    ring = ctx.keyring() or {}
    keys = ring.get("keys") if isinstance(ring.get("keys"), dict) else ring
    key = keys.get(book) if isinstance(keys, dict) else None
    if not isinstance(key, str) or not key:
        vcli.refuse(f"the keyring of {ctx.deployment}/{ctx.identity} holds no key for the data book {book} — "
                    f"collect it first (the grant_write on that book)")
    dj = {k: v for k, v in (ctx.deployment_json or {}).items() if k != "relay_token"}
    missing = [k for k in ("index", "media", "relay_url") if not dj.get(k)]
    if missing:
        vcli.refuse(f"deployment.json for {ctx.deployment!r} has no {', '.join(missing)}; refresh the vault "
                    f"(mnem-operator refresh) first")
    ident = ctx.identity_json or {}
    return {"format": FORMAT, "deployment": ctx.deployment, "deployment_json": dj,
            "identity": {"label": ident.get("label") or ctx.label, "ss58": ctx.ss58,
                         "enc_public_hex": ident.get("enc_public_hex")},
            "join_keys": jk, "relay_token": token, "keyring": {book: key}}


def main(argv=None, *, stdout=None) -> int:
    out = stdout or sys.stdout
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--book", required=True, help="the host data book uuid the node pushes ranges into")
    vcli.add_vault_args(ap)
    args = ap.parse_args(argv)
    if out.isatty():
        vcli.refuse("refusing to write the seat's bundle (it holds the seat's mnemonic) to a terminal — pipe it "
                    "into `gcloud secrets versions add <name> --project <p> --data-file=-`")
    ctx = vcli.bind(args)
    print(vcli.describe(ctx), file=sys.stderr)
    bundle = build_bundle(ctx, args.book)
    out.write(json.dumps(bundle, sort_keys=True))
    out.flush()
    print(f"# bundled {ctx.deployment}/{ctx.identity} ({ctx.ss58}) with 1 book key ({args.book})", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
