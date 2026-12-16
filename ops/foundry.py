#!/usr/bin/env python3
"""The platform-foundry CLI (SRV-5, docs/platform-foundry.md) — the propose-only agent's operator
surface. The foundry is a PROJECT book; its backlog of draft platforms lives in the SAME book, and
approving one graduates it into the catalog registry book.

  ops/foundry.py roadmap                                    # the built-in seed backlog (offline)
  ops/foundry.py seed    --book-uuid B --channel N          # stand the foundry up (north star +
                                                            # milestones + one proposal per medium)
  ops/foundry.py list    --book-uuid B --channel N          # the backlog, with each proposal's status
  ops/foundry.py propose --book-uuid B --channel N PLAT-3   # file ONE roadmap entry into the backlog
  ops/foundry.py approve --book-uuid B --channel N PLAT-3   # YES: graduate it into the catalog
                       [--catalog-book-uuid C --catalog-channel M]   # (defaults: the same book)
  ops/foundry.py reject  --book-uuid B --channel N PLAT-3   # decline it (nothing reaches the catalog)

Approve/reject are the operator's gated acts — the loop only ever drafts (seed/propose). Env for
book-touching commands mirrors ops/appstore.py: MNEM_RPC, MNEM_CONTENT_KEY_HEX (or a per-book
keyring), MNEM_OPERATOR_MNEMONIC, MNEM_STORE_DIR, MNEM_INDEX_DB.
"""
from __future__ import annotations

import argparse
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _s in ("content", "physical", "index", "mnembook", "bootstrap"):
    sys.path.insert(0, os.path.join(ROOT, "services", _s))

from content import foundry  # noqa: E402


def cmd_roadmap(_args) -> int:
    for e in foundry.PLAT_ROADMAP:
        print(f"{e['plat_id']:8} {e['name']:10} [{e['media']}]  → {e['distribution']}")
        print(f"  {e['tagline']}")
    return 0


def cmd_seed(book, key, signer, _args) -> int:
    ids = foundry.seed_foundry(book, key=key, signer=signer)
    print(f"foundry seeded: north star + {len(ids)} proposals ({', '.join(ids)})", file=sys.stderr)
    return 0


def cmd_list(book, key, _args) -> int:
    for p in foundry.list_proposals(book, key=key):
        print(f"{p['plat_id']:8} {p['name']:10} [{p['status']}]  → {p.get('distribution', '')}")
        print(f"  {p.get('tagline', '')}")
    return 0


def cmd_propose(book, key, signer, args) -> int:
    entry = next((e for e in foundry.PLAT_ROADMAP if e["plat_id"] == args.plat_id), None)
    if not entry:
        print(f"no roadmap entry for {args.plat_id!r}", file=sys.stderr)
        return 1
    foundry.propose_platform(book, foundry.build_platform_proposal(**entry), key=key, signer=signer)
    print(f"proposed {args.plat_id} into the backlog (pending approval)", file=sys.stderr)
    return 0


def cmd_approve(book, key, signer, catalog_book, catalog_key, catalog_signer, args) -> int:
    card = foundry.approve_proposal(book, args.plat_id, catalog_book, key=key, signer=signer,
                                    catalog_key=catalog_key, catalog_signer=catalog_signer)
    print(f"approved {card['app_id']} '{card['name']}' → registered in the catalog (kind=platform, "
          f"status=planned). Regenerate mnem.com to surface it.", file=sys.stderr)
    return 0


def cmd_reject(book, key, signer, args) -> int:
    p = foundry.reject_proposal(book, args.plat_id, key=key, signer=signer)
    print(f"rejected {p['plat_id']} — milestone superseded, catalog untouched", file=sys.stderr)
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="The mnem platform foundry (propose-only).")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("roadmap")
    for name in ("seed", "list", "propose", "approve", "reject"):
        p = sub.add_parser(name)
        if name in ("propose", "approve", "reject"):
            p.add_argument("plat_id", help="the PLAT-n id from the roadmap/backlog")
        p.add_argument("--book-uuid", required=True, help="the foundry BOOK (env stack)")
        p.add_argument("--channel", type=int, required=True)
        if name == "approve":
            p.add_argument("--catalog-book-uuid", default=None,
                           help="the catalog registry book (defaults to the foundry book)")
            p.add_argument("--catalog-channel", type=int, default=None)
    return ap


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd == "roadmap":
        return cmd_roadmap(args)
    book, key, signer = _build_book_from_env(args.book_uuid, args.channel)
    if args.cmd == "seed":
        return cmd_seed(book, key, signer, args)
    if args.cmd == "list":
        return cmd_list(book, key, args)
    if args.cmd == "propose":
        return cmd_propose(book, key, signer, args)
    if args.cmd == "reject":
        return cmd_reject(book, key, signer, args)
    # approve — the catalog book defaults to the foundry book unless a separate one is named
    if args.catalog_book_uuid:
        catalog_book, catalog_key, catalog_signer = _build_book_from_env(
            args.catalog_book_uuid, args.catalog_channel or args.channel)
    else:
        catalog_book, catalog_key, catalog_signer = book, key, signer
    return cmd_approve(book, key, signer, catalog_book, catalog_key, catalog_signer, args)


def _build_book_from_env(book_uuid: str, channel_id: int):  # pragma: no cover — live wiring (ops/appstore.py's)
    from substrateinterface import Keypair

    from bootstrap.plan import default_config
    from bootstrap.stack import build_stack
    from content.crypto import generate_key
    from mnembook.client import connect

    raw = connect(os.environ["MNEM_RPC"], auto_sign=True)._client
    key = bytes.fromhex(os.environ["MNEM_CONTENT_KEY_HEX"]) if os.environ.get("MNEM_CONTENT_KEY_HEX") \
        else generate_key()
    owner_kp = Keypair.create_from_mnemonic(os.environ["MNEM_OPERATOR_MNEMONIC"], ss58_format=42)
    cfg = default_config("local", storage_dir=os.environ.get("MNEM_STORE_DIR", "./inv-store"),
                         index_db_path=os.environ.get("MNEM_INDEX_DB", "./inv-index.db"),
                         inventory_channel_id=channel_id, inventory_book_uuid=book_uuid)
    stack = build_stack(cfg, chain_client=raw, content_key=key)
    return stack._book(book_uuid, channel_id), stack.key_for(book_uuid), owner_kp


if __name__ == "__main__":
    raise SystemExit(main())
