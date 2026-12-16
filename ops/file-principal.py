#!/usr/bin/env python3
"""File a member's co-signed principal yObj into their principal book — the CUSTODIAN side.

The counterpart to `ops/seed-principal.py`: a remote member authors + co-signs their principal (they hold
the key) and hands it over; the custodian files it (they hold the book's content key + the store's write
access, and the shared ingest spool has no per-book routing). After this, the member's principal is
readable + verified on-chain, so the request loop AUTO-DELIVERS book keys to them (content.keydelivery)
instead of a manual seal.

Verifies the principal self-verifies (sr25519) AND names the expected member before filing — a custodian
never files an unverified or misattributed principal into someone's book.

  MNEM_RPC=… MNEM_KEYRING_PATH=… MNEM_OPERATOR_MNEMONIC=…  ops/file-principal.py \
      --principal-file operator-principal.json --book-uuid <their principal book> --channel <n> \
      --expect-address <their ss58>  [--cloud-store gs://… | --store-dir …] [--index-db …]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _s in ("content", "physical", "index", "mnembook", "bootstrap"):
    sys.path.insert(0, os.path.join(_REPO, "services", _s))


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="File a member's co-signed principal into their principal book (custodian side).")
    ap.add_argument("--principal-file", required=True)
    ap.add_argument("--book-uuid", required=True, help="the member's principal book uuid")
    ap.add_argument("--channel", required=True, type=int)
    ap.add_argument("--expect-address", required=True, help="the member's ss58 — the principal MUST name it")
    args = ap.parse_args(argv)

    from substrateinterface import Keypair, SubstrateInterface

    from bootstrap.plan import default_config
    from bootstrap.stack import build_stack
    from content.cascade import normalize_path
    from content.keyring import KeyRing
    from content.principal import verified_addresses, verify_principal

    with open(os.path.expanduser(args.principal_file), encoding="utf-8") as f:
        principal = json.load(f)
    if principal.get("ytype") != "/ytypes/principal/":
        ap.error("that file is not a /ytypes/principal/ yObj")

    def _verify(addr, msg, sig_hex):
        try:
            return Keypair(ss58_address=addr).verify(msg, bytes.fromhex(sig_hex))
        except Exception:
            return False
    if not verify_principal(principal, verify=_verify):
        print("REFUSING: the principal does not self-verify (bad/forged co-signature)", file=sys.stderr)
        return 1
    if args.expect_address not in verified_addresses(principal, verify=_verify):
        print(f"REFUSING: {args.expect_address} is not a verified address of this principal", file=sys.stderr)
        return 1
    if not principal.get("enc_key"):
        print("WARNING: no enc_key — key AUTO-DELIVERY will defer to the human seal for this member",
              file=sys.stderr)

    rpc = os.environ["MNEM_RPC"]
    signer = Keypair.create_from_mnemonic(os.environ["MNEM_OPERATOR_MNEMONIC"], ss58_format=42)
    cloud_ref = os.environ.get("MNEM_CLOUD_STORE_REF")
    common = dict(index_db_path=os.environ.get("MNEM_INDEX_DB", "./index.db"),
                  inventory_channel_id=args.channel, inventory_book_uuid=args.book_uuid)
    cfg = (default_config("cloud", chain_url=rpc, cloud_store_ref=cloud_ref, **common) if cloud_ref
           else default_config("local", storage_dir=os.environ.get("MNEM_STORE_DIR", "./store"), **common))
    keyring_path = os.environ.get("MNEM_KEYRING_PATH")
    # MASTER-INDEX write-through: on a cloud-hosted deployment the ONE authoritative index lives on the
    # content node (MNEM_SHARED_INDEX_URL). Without this every write lands only in a LOCAL sqlite → a
    # divergent index the media server never sees → the joiner-read failure class. `pusher_from_env`
    # returns None when the env var is unset (local deployments), so this is a no-op there.
    from content.index_sync import pusher_from_env
    index_pusher = pusher_from_env(chain_sign=lambda m: signer.sign(m).hex(), address=signer.ss58_address)
    if keyring_path:
        stack = build_stack(cfg, chain_client=SubstrateInterface(url=rpc),
                            keyring=KeyRing.load(keyring_path), index_pusher=index_pusher)
    else:
        stack = build_stack(cfg, chain_client=SubstrateInterface(url=rpc),
                            content_key=bytes.fromhex(os.environ["MNEM_CONTENT_KEY_HEX"]),
                            index_pusher=index_pusher)

    book = stack.conversation_book(args.book_uuid, args.channel)   # a content.Databook
    path = f"/principals/{principal['uuid']}.yobj"
    book.file_record(principal, path, signer=signer, ytype="/ytypes/principal/")   # the single gate
    book.anchor(signer=signer, committed_at=_now())
    print(f"filed {path} into book {args.book_uuid} (channel {args.channel}); anchored.")
    print(f"root now: {stack.mnembook.channel_custodian_metadata(args.channel)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
