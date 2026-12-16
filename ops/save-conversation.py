#!/usr/bin/env python3
"""Save a conversation transcript into an agent's OWN book — the permanent conversation-archiving step.

**Every agent saves to its OWN book** (design: `docs/two-level-authority-and-per-book-keys.md`): at minimum
its conversations live there, sealed. A person-operator files into the `conversations/` area of their
inventory book; an autonomous agent (the chat_triage_agent, a governor running mnem-request-loop, …) files
its analysis/processing sessions into its OWN conversation book. Either way it is `file_conversation` on a
book the caller CONFIGURES (the pallet requires `channel.configurator == signer`, so the book owner signs with
its OWN key — never the operator key for someone else's book).

This is PERMANENT infrastructure inside the subnet boundary, not a temporary measure — conversation-saving is
a core feature, and the triage/administrator + request loops that read these transcripts are permanent.

  DEP=~/.mnem-archivist/<name>  ops/save-conversation.py \
      --book-uuid <bookUUID> --channel <id> --session-uuid <uuid> --transcript <path-or-'-'> \
      --date YYYY-MM-DD  [--rating 1-5] [--notes "…"]
  # env for the stack + signer (mirrors ops/bootstrap_inventory.py): MNEM_RPC, MNEM_CONTENT_KEY_HEX (or a
  # per-book keyring), MNEM_OPERATOR_MNEMONIC (the BOOK OWNER's key), MNEM_STORE_DIR, MNEM_INDEX_DB.
  # run with a venv that has the content deps + substrate-interface, e.g. services/bootstrap/.venv/bin/python
"""
from __future__ import annotations

import argparse
import os
import sys


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Save a conversation transcript into an agent's own book.")
    ap.add_argument("--book-uuid", required=True, help="the owner's conversation/inventory bookUUID")
    ap.add_argument("--channel", required=True, type=int, help="that book's channel id")
    ap.add_argument("--session-uuid", required=True, help="a stable id for this conversation/session")
    ap.add_argument("--transcript", required=True, help="path to the transcript markdown, or '-' for stdin")
    ap.add_argument("--date", required=True, help="the conversation's date, ISO YYYY-MM-DD (the caller's clock)")
    ap.add_argument("--committed-at", default=None, help="anchor timestamp (defaults to <date>T00:00:00Z)")
    ap.add_argument("--rating", type=int, default=None, help="optional operator rating of the session (1-5)")
    ap.add_argument("--notes", default=None, help="optional operator notes on the session")
    args = ap.parse_args(argv)

    text = sys.stdin.read() if args.transcript == "-" else open(os.path.expanduser(args.transcript)).read()
    committed_at = args.committed_at or f"{args.date}T00:00:00Z"
    book, signer = _build_book_from_env(args.book_uuid, args.channel)
    kuri, path = book.file_conversation(args.session_uuid, text, signer=signer, committed_at=committed_at,
                                        date=args.date, rating=args.rating, notes=args.notes)
    print(f"saved conversation {args.session_uuid} → {path}\n  content kuri: {kuri}", file=sys.stderr)
    print(path)
    return 0


def _build_book_from_env(book_uuid: str, channel_id: int):  # pragma: no cover — live-chain wiring, run by the operator
    """Open the owner's book (`stack.conversation_book`) + its signing key from env. Mirrors
    ops/bootstrap_inventory.py's Stack assembly; kept out of the unit-tested path so this module imports
    without substrate-interface. The signer MUST be the BOOK OWNER's key (configurator == signer)."""
    from substrateinterface import Keypair, SubstrateInterface

    from bootstrap.plan import default_config
    from bootstrap.stack import build_stack
    from content.crypto import generate_key

    rpc = os.environ["MNEM_RPC"]
    key = bytes.fromhex(os.environ["MNEM_CONTENT_KEY_HEX"]) if os.environ.get("MNEM_CONTENT_KEY_HEX") \
        else generate_key()
    owner_kp = Keypair.create_from_mnemonic(os.environ["MNEM_OPERATOR_MNEMONIC"], ss58_format=42)
    si = SubstrateInterface(url=rpc)
    cloud_ref = os.environ.get("MNEM_CLOUD_STORE_REF")   # cloud-authoritative deployment: bytes in GCS
    if cloud_ref:
        cfg = default_config("cloud", chain_url=rpc, cloud_store_ref=cloud_ref,
                             index_db_path=os.environ.get("MNEM_INDEX_DB", "./inv-index.db"),
                             inventory_channel_id=channel_id, inventory_book_uuid=book_uuid)
    else:
        cfg = default_config("local", storage_dir=os.environ.get("MNEM_STORE_DIR", "./inv-store"),
                             index_db_path=os.environ.get("MNEM_INDEX_DB", "./inv-index.db"),
                             inventory_channel_id=channel_id, inventory_book_uuid=book_uuid)
    stack = build_stack(cfg, chain_client=si, content_key=key)
    return stack.conversation_book(book_uuid, channel_id), owner_kp


if __name__ == "__main__":
    raise SystemExit(main())
