#!/usr/bin/env python3
"""File an operator's `whoami` yObj into their principal book — the CUSTODIAN side, at SEAT TIME.

The twin of `ops/file-principal.py`: after the custodian creates the operator's principal book and files their
principal, it ALSO files `/whoami.yobj` — the durable, self-serve identity + custodian-correspondence config
(skills/mnem-archivist-operator/references/operator-whoami.md). Without it a remote operator that loses its
local scratch cannot answer "who is my custodian / how do I reach them" and guesses a stale request book —
the exact `unknown book` / `403` failure the whoami exists to prevent.

The leaf is filed SEALED by default (`--public` is a discouraged opt-in): a world-readable whoami would let
anyone keylessly enumerate the operator's address/enc_key/endpoints/projects. The operator reads it with their
OWN book key (delivered on join in Packet 2); the endpoints they need before that ride Packet 2, not this leaf.

  MNEM_RPC=… MNEM_KEYRING_PATH=… MNEM_OPERATOR_MNEMONIC=<custodian>  ops/file-whoami.py \
      --book-uuid <operator principal book> --channel <n> --operator <their ss58> \
      --enc-key <their X25519 hex> \
      --custodian <custodian ss58> --custodian-request-book <uuid> --custodian-request-channel <n> \
      --custodian-principal-book <uuid> --index https://index.<domain> --media https://media.<domain> \
      --rpc wss://rpc.<domain> --genesis 0x… --name <deployment> \
      [--project <project_id>:<role,role> ...]   [--store-dir … | via MNEM_CLOUD_STORE_REF]

Set MNEM_SHARED_INDEX_URL so the write projects to the master index (the operator resolves /whoami.yobj
through the MASTER index, never a local one).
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


def _parse_projects(specs: list[str] | None) -> list[dict]:
    """--project owner:owner  or  --project loops:owner,editor → [{'project_id':'loops','roles':['owner','editor']}]."""
    out = []
    for spec in specs or []:
        spec, _, namespace = spec.partition("@")      # loops:owner@/team — the project's namespace (whoami 2.2.0)
        project_id, _, roles = spec.partition(":")
        out.append({"project_id": project_id, "roles": [r for r in roles.split(",") if r] or ["owner"],
                    **({"namespace": namespace} if namespace else {})})
    return out


def archive_for_run(name: str, env=None) -> str:
    """The archive this whoami is for. Under `ops/as-custodian.py` the vault-bound `MNEM_DEPLOYMENT` names it,
    and a `--name` that disagrees REFUSES (naming both) — it would file archive A's whoami under B's name and
    mint `https://B.local/…` for A. With no vault-bound name, `--name` stands, and only names a permalink host
    when the vault holds that folder (`content.permalink.chain_name_for`)."""
    from content.permalink import ArchiveNameConflict, bound_deployment
    try:
        return bound_deployment(name, flag="--name", env=env)
    except ArchiveNameConflict as e:
        raise SystemExit(f"refused: {e}") from None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="File an operator's whoami into their principal book (custodian side).")
    ap.add_argument("--book-uuid", required=True, help="the operator's principal book uuid")
    ap.add_argument("--channel", required=True, type=int, help="the operator's principal-book channel")
    ap.add_argument("--operator", required=True, help="the operator's ss58 address")
    ap.add_argument("--enc-key", required=True, help="the operator's X25519 enc_key hex (from their Packet 1)")
    ap.add_argument("--custodian", required=True, help="the custodian's ss58 address")
    ap.add_argument("--custodian-request-book", required=True, help="the CUSTODIAN's request book uuid (the pair whose loss strands the operator)")
    ap.add_argument("--custodian-request-channel", required=True, type=int)
    ap.add_argument("--custodian-principal-book", default="", help="the custodian's principal/inventory book uuid")
    ap.add_argument("--index", required=True, help="the index URL that SERVES the custodian request book (usually the deployment content index)")
    ap.add_argument("--media", required=True)
    ap.add_argument("--relay-url", default="", help="the PUBLIC keyless chain-relay — the operator's write/anchor path (the private --rpc is never a remote operator's path). Stamped into deployment.relay_url.")
    ap.add_argument("--rpc", required=True)
    ap.add_argument("--genesis", required=True)
    ap.add_argument("--name", required=True, help="the deployment name")
    ap.add_argument("--project", "--app", dest="project", action="append",
                    help="a project the operator works on: <project_id>[:role,role][@/namespace] (repeatable; --app is a deprecated alias)")
    ap.add_argument("--public", action="store_true", help="file PUBLIC (book-unsealed) instead of the default SEALED. NOT recommended for an operator whoami — a public whoami lets anyone keylessly enumerate the operator's address/enc_key/endpoints/projects. The operator reads their sealed whoami with their own book key; the endpoints they need before that are delivered in Packet 2 (join_response).")
    ap.add_argument("--move-request-book", action="store_true",
                    help="allow this whoami to name another request book than the one on file (else refused)")
    args = ap.parse_args(argv)
    archive = archive_for_run(args.name)

    from substrateinterface import Keypair, SubstrateInterface

    from bootstrap.plan import default_config
    from bootstrap.stack import build_stack
    from content.cascade import normalize_path
    from content.index_sync import pusher_from_env
    from content.joinpackets import build_whoami
    from content.keyring import KeyRing
    from content.schema import validate_yobj

    signer = Keypair.create_from_mnemonic(os.environ["MNEM_OPERATOR_MNEMONIC"], ss58_format=42)
    whoami = build_whoami(
        args.operator, principal_book_uuid=args.book_uuid, principal_channel=args.channel,
        enc_public_hex=args.enc_key, custodian_address=args.custodian,
        custodian_index_url=args.index, custodian_principal_book=args.custodian_principal_book,
        custodian_request_book=args.custodian_request_book,
        custodian_request_channel=args.custodian_request_channel,
        deployment_name=archive, genesis=args.genesis, rpc=args.rpc, media=args.media,
        content_index=args.index, relay_url=args.relay_url,
        projects=_parse_projects(args.project), updated_at=_now())
    # /ytypes/whoami/ is a bundled global type — the write-path gate every yObj must pass before sealing
    # (also stamps ytype_version/ytype_uri, base 4.0.0 / YIP-0026).
    validate_yobj(whoami, strict=True, require_schema=True)

    rpc = args.rpc
    cloud_ref = os.environ.get("MNEM_CLOUD_STORE_REF")
    common = dict(index_db_path=os.environ.get("MNEM_INDEX_DB", "./index.db"),
                  inventory_channel_id=args.channel, inventory_book_uuid=args.book_uuid,
                  # the archive this whoami is for: its vault folder names the `<name>.local` permalink host
                  deployment=archive, genesis=args.genesis)
    cfg = (default_config("cloud", chain_url=rpc, cloud_store_ref=cloud_ref, **common) if cloud_ref
           else default_config("local", storage_dir=os.environ.get("MNEM_STORE_DIR", "./store"), **common))
    # MASTER-INDEX write-through — the operator resolves /whoami.yobj through the MASTER index, never local.
    index_pusher = pusher_from_env(chain_sign=lambda m: signer.sign(m).hex(), address=signer.ss58_address)
    keyring_path = os.environ.get("MNEM_KEYRING_PATH")
    if keyring_path:
        stack = build_stack(cfg, chain_client=SubstrateInterface(url=rpc),
                            keyring=KeyRing.load(keyring_path), index_pusher=index_pusher)
    else:
        stack = build_stack(cfg, chain_client=SubstrateInterface(url=rpc),
                            content_key=bytes.fromhex(os.environ["MNEM_CONTENT_KEY_HEX"]),
                            index_pusher=index_pusher)

    book = stack.conversation_book(args.book_uuid, args.channel)   # a content.Databook
    root = stack.mnembook.channel_custodian_metadata(args.channel)
    if root:
        book.load(root)                 # the anchored book, never leftovers of a local projection
    if root and not args.move_request_book:
        from physical.request_books import whoami_move_refusal
        why = whoami_move_refusal(stack.book_store(args.book_uuid), root, lambda: book.retrieve("/whoami.yobj"), whoami)
        if why:
            raise SystemExit(f"refused: {why}. Nothing was written (--move-request-book if that is what you mean)")
    book.file_record(whoami, "/whoami.yobj", signer=signer, ytype="/ytypes/whoami/",
                     public=args.public)   # SEALED by default; the single validation gate + pending tracking
    book.anchor(signer=signer, committed_at=_now())
    print(f"filed /whoami.yobj into book {args.book_uuid} (channel {args.channel}); "
          f"{'PUBLIC' if args.public else 'sealed'}; anchored.")
    print(f"root now: {stack.mnembook.channel_custodian_metadata(args.channel)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
