#!/usr/bin/env python3
"""Regenerate the watcher daemon's watchlist file from the principal book — the PROJECTION step.

The book is the control plane: agent records (`agents/`, `trigger="chain_watch"`) and watch subscriptions
(`subscriptions/`, `/ytypes/watch_subscription/`) say WHO wants to be woken on WHICH channel's root
change; the watchlist file the daemon (`ops/watch-channels.py`) reads is just this projection —
`watchlist_from_agents(list_agents())` ∪ `watchlist_from_subscriptions(list_subscriptions(active))`.
Re-run this whenever either changes (the daemon re-reads the file on every reconnect/heartbeat), so
adding a service = filing a record + regenerating, never a new daemon.

Agent rows carry NO hook: there is no ops-level hook template today — the request-loop skill hand-writes
each agent's argv into the file. They are emitted verbatim (with a warning) so the operator edits the
`"hook"` in place; the daemon's `load_watchlist` SKIPS hookless rows, so an unedited row is inert.
Subscription rows arrive complete (`webhook`/`hook` straight from the record) — nothing to edit.

  ops/regen-watchlist.py --book-uuid <principal book> --channel <cid> --out watchlist.json [--no-agents]

Env for the stack + signer (mirrors ops/save-conversation.py): MNEM_RPC, MNEM_CONTENT_KEY_HEX (or a
per-book keyring), MNEM_OPERATOR_MNEMONIC, MNEM_STORE_DIR, MNEM_INDEX_DB.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

_OPS = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_OPS)
for _s in ("content", "physical", "index", "mnembook", "bootstrap"):
    sys.path.insert(0, os.path.join(_ROOT, "services", _s))


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Project the principal book's agent records + watch "
                                             "subscriptions into the watcher daemon's watchlist file.")
    ap.add_argument("--book-uuid", required=True, help="the custodian's principal-book UUID")
    ap.add_argument("--channel", required=True, type=int, help="that book's channel id")
    ap.add_argument("--out", required=True, help="the watchlist JSON path the daemon reads")
    ap.add_argument("--agents", action=argparse.BooleanOptionalAction, default=True,
                    help="include the chain_watch agent rows (hookless — edit the hook in; --no-agents "
                         "for a subscriptions-only file)")
    return ap


def project(agents: list, subs: list, *, include_agents: bool = True) -> list[dict]:
    """The watchlist rows for (agent records, subscription records) — PURE, the daemon-file shape.
    Agent rows first (hookless, for the operator to complete), then subscription rows (complete)."""
    from physical.agents import watchlist_from_agents
    from physical.subscriptions import watchlist_from_subscriptions

    rows: list[dict] = list(watchlist_from_agents(agents)) if include_agents else []
    rows.extend(watchlist_from_subscriptions(subs))
    return rows


def _build_book_from_env(book_uuid: str, channel_id: int):  # pragma: no cover — live-chain wiring
    """Open the principal book from env — `stack.conversation_book`, the general (book_uuid, channel)
    PrincipalBook opener (mirrors ops/save-conversation.py). Read-only here (list_agents /
    list_subscriptions), but the stack still freshens to the anchored root before walking."""
    from substrateinterface import Keypair, SubstrateInterface

    from bootstrap.plan import default_config
    from bootstrap.stack import build_stack
    from content.crypto import generate_key

    rpc = os.environ["MNEM_RPC"]
    key = bytes.fromhex(os.environ["MNEM_CONTENT_KEY_HEX"]) if os.environ.get("MNEM_CONTENT_KEY_HEX") \
        else generate_key()
    Keypair.create_from_mnemonic(os.environ["MNEM_OPERATOR_MNEMONIC"], ss58_format=42)  # fail fast on env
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
    return stack.conversation_book(book_uuid, channel_id)


def main(argv=None) -> int:  # pragma: no cover — env-wired entrypoint
    args = build_parser().parse_args(argv)
    book = _build_book_from_env(args.book_uuid, args.channel)
    rows = project(book.list_agents(), book.list_subscriptions(status="active"),
                   include_agents=args.agents)
    for r in rows:
        if not (r.get("hook") or r.get("webhook")):
            print(f"warning: agent row {r.get('label', '?')} has no hook — add its argv to {args.out}, "
                  f"or the daemon skips it", file=sys.stderr)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(rows, f, indent=2)
        f.write("\n")
    print(f"wrote {len(rows)} row(s) → {args.out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
