#!/usr/bin/env python3
"""Seed YOUR principal — the JOINER side. **Offline / manual path only.** The normal join.mnem.com flow no
longer needs this: Packet 1 carries a REQUIRED `principal_signature` (filled by `sign_join_request`), so the
custodian BUILDS + FILES your principal at seat time from that packet
(`ops/join-accept.py --packet-json …` → `content.joinpackets.principal_from_join_request` →
`ops/file-principal.py`) — you hand back NOTHING. Use this ONLY for offline seating without a deposited
packet, or to author a principal by hand.

Your principal book arrives EMPTY. This builds your principal yObj — your stable identity, CO-SIGNED by your
join key so the binding is forgery-proof, carrying your X25519 `enc_key` so the custodian's request loop can
AUTO-DELIVER a book's content key to you (content.keydelivery) instead of a manual seal. It prints the yObj
as JSON — a PUBLIC record (your address, your co-signature, your enc public key; NO secret) — to hand to your
custodian, who files it into your principal book.

Why hand it over rather than POST it: writing content into a book means sealing with that book's key AND
writing the deployment's content store — a remote member holds the key but not the store's write access,
and the shared ingest spool has no per-book routing (a principal would mis-file). So the joiner AUTHORS +
co-signs (needs your key); the custodian FILES (holds the store). Once filed, every future grant to you is
self-service.

  ops/seed-principal.py --keyfile ~/.mnem-archivist/<name>/join-keys.json \
      --name "<a simple name, e.g. 'mnem live operator'>"  \
      [--principal-id <stable id, default your address>] [--full-name … --email … --role … --org …]
  # ASK the operator for --name (a simple display name); it becomes the principal yObj's name + label.
  # run with a venv that has substrate-interface + the content deps, e.g. services/bootstrap/.venv/bin/python
"""
from __future__ import annotations

import argparse
import json
import os
import sys

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(_REPO, "services", "content"))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Build + co-sign your principal yObj (with enc_key) to hand to your custodian.")
    ap.add_argument("--keyfile", default=None,
                    help="your join-keys.json (or set DEP and it uses <DEP>/join-keys.json)")
    ap.add_argument("--dep", default=os.environ.get("DEP"))
    ap.add_argument("--principal-id", default=None,
                    help="a stable id for your principal (default: your ss58 address)")
    ap.add_argument("--name", default=None,
                    help="a SIMPLE display name for the principal (e.g. 'mnem live operator') — becomes the "
                         "principal yObj's name + label. ASK the operator for it; don't derive it from the id.")
    for f in ("full-name", "email", "role", "org", "contact", "timezone", "bio"):
        ap.add_argument(f"--{f}", default=None)
    args = ap.parse_args(argv)

    if args.keyfile:
        if not os.path.exists(os.path.expanduser(args.keyfile)):
            ap.error(f"no such keyfile: {args.keyfile}")
        with open(os.path.expanduser(args.keyfile), encoding="utf-8") as f:
            s = json.load(f)
    elif args.dep:
        # a DEP workspace holds the legacy join-keys.json, or (identity plan I2) a seat naming the vault identity
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import _vault_cli as vcli  # noqa: PLC0415
        s = vcli.workspace_join_keys(args.dep)
        if s is None:
            ap.error(f"no identity minted in the workspace {args.dep}")
    else:
        ap.error("pass --keyfile <join-keys.json> (or --dep / DEP to your deployment workspace)")

    from substrateinterface import Keypair

    from content.principal import _claim_msg, build_principal, verify_principal

    enc_key = s.get("enc_public_hex")
    if not enc_key:
        ap.error("join-keys.json has no enc_public_hex — mint your identity with ops/join-request.py first")

    kp = Keypair.create_from_mnemonic(s["sr25519_mnemonic"], ss58_format=42)
    pid = args.principal_id or kp.ss58_address
    # the principal's field names (`content.principal.PROFILE_FIELDS`): `--org` is stored as `organization`
    _keys = {"full-name": "full_name", "org": "organization"}
    profile = {_keys.get(k, k): getattr(args, k.replace("-", "_"))
               for k in ("full-name", "email", "role", "org", "contact", "timezone", "bio")}
    profile = {k: v for k, v in profile.items() if v} or (s.get("profile") or None)

    # co-sign the claim with the join key — the forgery-proof binding (sr25519, the chain's scheme)
    enc_keys = None
    try:   # publish the hybrid (post-quantum) key beside enc_key when this identity's enc key is derived from its words
        from content.keywrap import hybrid_enc_key_entry
        enc_keys = [hybrid_enc_key_entry(bytes(kp.seed_hex), enc_key_hex=enc_key)]
    except Exception as e:  # noqa: BLE001 — ValueError: enc key not derived; others: no ML-KEM in this venv
        print(f"# not publishing a hybrid enc key: {type(e).__name__}: {e}", file=sys.stderr)
    sig = kp.sign(_claim_msg(pid)).hex()
    principal = build_principal(pid, "person", {kp.ss58_address: (sig, "control")},
                               algo="sr25519", display_name=args.name, enc_key=enc_key, enc_keys=enc_keys, profile=profile)

    # self-check: it must verify under sr25519 before you hand it over
    def _verify(addr, msg, sig_hex):
        try:
            return Keypair(ss58_address=addr).verify(msg, bytes.fromhex(sig_hex))
        except Exception:
            return False
    if not verify_principal(principal, verify=_verify):
        print("ERROR: the built principal does not self-verify — aborting", file=sys.stderr)
        return 1

    print(json.dumps(principal, indent=2))
    print(f"\n# ↑ this is your principal (public — address {kp.ss58_address}, enc_key {enc_key[:12]}…). "
          f"Send the JSON above to your custodian; they file it into your principal book.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
