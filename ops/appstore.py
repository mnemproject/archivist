#!/usr/bin/env python3
"""The app-store catalog CLI (P0, docs/mnem-platform-plan.md) — the registry the store + mnem.com read.

  ops/appstore.py list                                   # the official catalog (offline, built-in)
  ops/appstore.py show APP-5                             # one card, all four questions + provocations
  ops/appstore.py seed --book-uuid B --channel N         # file the official catalog into a registry
                                                         # book (env stack, like ops/timeline.py)
  ops/appstore.py list --book-uuid B --channel N         # read the catalog FROM a book

Env for book-touching commands (mirrors ops/save-conversation.py): MNEM_RPC, MNEM_CONTENT_KEY_HEX
(or a per-book keyring), MNEM_OPERATOR_MNEMONIC, MNEM_STORE_DIR, MNEM_INDEX_DB.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _s in ("content", "physical", "index", "mnembook", "bootstrap"):
    sys.path.insert(0, os.path.join(ROOT, "services", _s))

from content import appstore, appstore_catalog  # noqa: E402


def _render(card: dict, *, full: bool = False) -> None:
    print(f"{card['app_id']:8} {card['name']:10} [{card['kind']}/{card['status']}]  {card['tagline']}")
    if full:
        for q, k in (("what", "what"), ("for who", "for_who")):
            print(f"  {q}: {card[k]}")
        if card.get("difficulty"):
            d = card["difficulty"]
            print(f"  how difficult: {d.get('setup')}  (requires: {', '.join(d.get('requires', []))})")
        if card.get("cost"):
            print(f"  how costly: {card['cost'].get('model')}")
        for p in card.get("provocations") or []:
            print(f"  provoke: {p}")
        if card.get("home"):
            print(f"  home: {card['home']}")


def cmd_list(cards, _args) -> int:
    for c in cards:
        _render(c)
    return 0


def cmd_show(cards, args) -> int:
    match = [c for c in cards if c["app_id"] == args.app_id or c["name"] == args.app_id]
    if not match:
        print(f"no card for {args.app_id!r}", file=sys.stderr)
        return 1
    _render(match[0], full=True)
    return 0


def cmd_seed(book, key, signer, _args) -> int:
    ids = appstore_catalog.seed_official(book, key=key, signer=signer)
    print(f"seeded {len(ids)} official cards: {', '.join(ids)}", file=sys.stderr)
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="The mnem app-store catalog.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("list", "show", "seed"):
        p = sub.add_parser(name)
        if name == "show":
            p.add_argument("app_id", help="APP-n / PLAT-n id, or the app name")
        p.add_argument("--book-uuid", default=None, help="read/seed a registry BOOK (env stack)")
        p.add_argument("--channel", type=int, default=None)
    return ap


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd == "seed" or args.book_uuid:
        if not (args.book_uuid and args.channel):
            raise SystemExit("--book-uuid and --channel are required for book-backed commands")
        book, key, signer = _build_book_from_env(args.book_uuid, args.channel)
        if args.cmd == "seed":
            return cmd_seed(book, key, signer, args)
        cards = appstore.list_apps(book, key=key)
    else:
        cards = appstore_catalog.OFFICIAL_CATALOG
    return cmd_list(cards, args) if args.cmd == "list" else cmd_show(cards, args)


def _build_book_from_env(book_uuid: str, channel_id: int):  # pragma: no cover — live wiring (ops/timeline.py's)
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
