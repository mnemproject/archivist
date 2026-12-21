#!/usr/bin/env python3
"""Register YOUR mailbox — build + co-sign your principal yObj carrying a `mailbox` descriptor.

The post-office twin of `ops/seed-principal.py`. A sender addresses a message to YOU by resolving your
address → your principal → your `mailbox` (where to deposit) + your `enc_key` (the E2E seal target).
This builds that principal yObj — your stable identity, CO-SIGNED by your join key so the binding is
forgery-proof — now carrying `mailbox = {deposit_endpoint, inbox_book_uuid, accepts}` alongside the
`enc_key` and `profile` that seed-principal already stamps. It prints the yObj as JSON — a PUBLIC record
(your address, co-signature, enc public key, mailbox coordinates; NO secret) — to hand to your custodian,
who files it into your principal book (same reasoning as seed-principal: the joiner AUTHORS + co-signs,
the custodian FILES because they hold the store).
Encryption keys (post-quantum design PD1/PD2, build plan N2; `ops/_pq_publish.py` decides): an identity minted
PQ-NATIVE (the born-native marker on its record or in its join keys) publishes its PQ-seed `enc_key` and ONE
`enc_keys[]` entry derived from its separate 24-word PQ seed; any other identity, including one that only holds PQ
words for a bound signing key, publishes exactly what it did before (`enc_key`, no `enc_keys[]`). No entry derived
from the account's own seed is ever published: the PQ seed is separate for ENTROPY (12 account words cap a derived
key near NIST level 1; the PQ seed is 24) and KEY SEPARATION, not because the public key would give the seed away
(Shor recovers the sr25519 scalar, not the mini secret every encryption key is derived from).

  ops/register-mailbox.py --keyfile ~/.mnem-archivist/<name>/join-keys.json \
      --inbox-book <inbox-book-uuid> [--deposit-endpoint https://index…:8067] \
      [--accepts substrate,api] [--full-name … --email … --role … --org …]
  # run with a venv that has substrate-interface + the content deps, e.g. services/bootstrap/.venv/bin/python
"""
from __future__ import annotations

import argparse
import json
import os
import sys

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(_REPO, "services", "content"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _pq_publish as _pq  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="Build + co-sign your principal yObj with a mailbox descriptor, to hand to your custodian.")
    ap.add_argument("--keyfile", default=None,
                    help="your join-keys.json (or set DEP and it uses <DEP>/join-keys.json)")
    ap.add_argument("--dep", default=os.environ.get("DEP"))
    ap.add_argument("--principal-id", default=None,
                    help="a stable id for your principal (default: your ss58 address)")
    ap.add_argument("--deposit-endpoint", default=None,
                    help="where a sender POSTs a message TO you (the index origin hosting your inbox); "
                         "absent, senders fall back to the well-known relay hosting the inbox")
    ap.add_argument("--inbox-book-uuid", "--inbox-book", dest="inbox_book_uuid", default=None,
                    help="the uuid of the book that IS your inbox (the mailbox book)")
    ap.add_argument("--accepts", default="substrate,api",
                    help="comma-separated subset of {substrate,api} — the lanes your inbox accepts "
                         "(default both)")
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

    # the mailbox descriptor — how a sender deposits TO you. accepts ⊆ {substrate, api}; drop None fields
    # so build_principal (which prunes them too) never carries an empty coordinate.
    accepts = [a.strip() for a in args.accepts.split(",") if a.strip()]
    bad = [a for a in accepts if a not in ("substrate", "api")]
    if bad:
        ap.error(f"--accepts values {bad} not in {{substrate, api}}")
    mailbox = {"deposit_endpoint": args.deposit_endpoint,
               "inbox_book_uuid": args.inbox_book_uuid,
               "accepts": accepts or None}
    mailbox = {k: v for k, v in mailbox.items() if v}
    if not mailbox.get("inbox_book_uuid"):
        ap.error("pass --inbox-book-uuid (--inbox-book) — the book that is your inbox")

    # Encryption keys (design PD1, build plan N2). A born-native identity publishes its PQ-seed `enc_key` and ONE
    # `enc_keys[]` entry from its separate 24-word PQ seed; any other identity publishes no `enc_keys[]` (a grant to
    # it is sealed v1 to the classical `enc_key`, as before). Never an entry from the account's own seed: not
    # because a quantum attacker could get it from the public key (Shor recovers the sr25519 scalar, not the mini
    # secret the keys are derived from) but for ENTROPY (12 account words cap a derived key near NIST level 1) and
    # KEY SEPARATION (signing and encryption from different secrets). Keyed on the marker, never on PQ words.
    try:
        enc_key, enc_keys = _pq.published_enc_keys(s, dep=None if args.keyfile else args.dep, keyfile=args.keyfile)
    except _pq.PublishRefused as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    # co-sign the claim with the join key — the forgery-proof binding (sr25519, the chain's scheme)
    sig = kp.sign(_claim_msg(pid)).hex()
    principal = build_principal(pid, "person", {kp.ss58_address: (sig, "control")},
                                algo="sr25519", enc_key=enc_key, enc_keys=enc_keys, profile=profile,
                                mailbox=mailbox)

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
    print(f"\n# ↑ this is your principal + mailbox (public — address {kp.ss58_address}, "
          f"inbox {mailbox['inbox_book_uuid']}, accepts {','.join(mailbox['accepts'])}). "
          f"Send the JSON above to your custodian; they file it into your principal book.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
