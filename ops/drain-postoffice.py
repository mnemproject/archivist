#!/usr/bin/env python3
"""The postoffice DELIVERY DRAIN runner — spool → operator correspondence (docs/envelope-build-plan.md §"PR 3").

The postoffice endpoint (Cloud Run) only SPOOLS inbound mail; this is the custodian-side agent that
DELIVERS it. It runs in the SAME loop/identity as the request processor (arann-supervised) — the
single-writer constraint: the operator principal books have exactly one writer, this drain, serialized
with the request loop, never concurrent with another principal-book writer.

Each pass, `MailDrain.drain_once()` resolves every spooled packet against the custodian's `email_route`
registry, applies the recipient inbox's policy (organization build plan D2) BEFORE any filing, and either
delivers it (sealed to the operator's enc_key) into their correspondence surface, or moves it to `unrouted/` /
`dropped/` / `held/` (held = the policy held it or a person must approve it; never auto-filed) — a failing
packet is left in `inbound/` for the next pass.

  once:     ops/drain-postoffice.py --once            # a single catch-up pass (cron / manual)
  resident: ops/drain-postoffice.py --interval 30     # poll every 30s (arann runs it this way)

Env (mirrors ops/bootstrap_inventory.py for the stack + signer, plus the spool + verify):
  MNEM_RPC, MNEM_INVENTORY_CHANNEL, MNEM_CONTENT_KEY_HEX, MNEM_OPERATOR_MNEMONIC, MNEM_STORE_DIR,
  MNEM_INDEX_DB, MNEM_BOOK_REF     — the custodian stack + inventory book + signer
  POSTOFFICE_BUCKET, POSTOFFICE_PREFIX (default 'postoffice')   — the GCS spool the endpoint writes
  MNEM_REQUEST_BOOK_UUID, MNEM_REQUEST_CHANNEL (optional, D3)   — the custodian's request book: a message held
      for a person files a `deliver_message` request there (filed by this drain's own key, the post office's
      identity) for the console / the autoapprover's narrow rule. Unset → held messages are not offered.

  POSTOFFICE_SENDER_REF_SECRET (hex, 16+ bytes; the SAME value for the autoapprover and arann) — an email
      sender is named in a request only as an HMAC under it; unset → no request is filed for an email.
  POSTOFFICE_MAX_OPEN_PER_RECIPIENT (50) / POSTOFFICE_MAX_OPEN_PER_SENDER (10) — open deliver_message caps.

Agent sends (`POST /send`, D3) are re-verified here with sr25519 (`content.reqauth.sr25519_verifier`).
"""
from __future__ import annotations

import argparse
import os
import sys
import time

_OPS = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_OPS)
for _s in ("content", "physical", "index", "mnembook", "bootstrap", "postoffice"):
    sys.path.insert(0, os.path.join(_ROOT, "services", _s))


def run(drain, *, once: bool, interval: float, sleep=time.sleep) -> int:
    """Drive the drain: one pass (`once`), or poll every `interval` seconds until interrupted. Prints each
    pass's `{delivered, unrouted, dropped, held, failed, dead_lettered}` summary. Pure over an injected `drain` + `sleep` — the
    env wiring lives in `_build_from_env`, kept out of this loop so it stays testable."""
    def _one() -> dict:
        summary = drain.drain_once()
        print(f"delivered={summary['delivered']} unrouted={summary['unrouted']} "
              f"dropped={summary['dropped']} held={summary.get('held', 0)} failed={summary['failed']} "
              f"dead_lettered={summary.get('dead_lettered', 0)}", file=sys.stderr)
        return summary

    if once:
        summary = _one()
        return 0 if summary["failed"] == 0 else 1
    while True:  # pragma: no cover — resident loop
        _one()
        sleep(interval)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Deliver spooled inbound email into operator correspondence.")
    ap.add_argument("--once", action="store_true", help="a single catch-up pass, then exit (cron/manual)")
    ap.add_argument("--interval", type=float, default=30.0,
                    help="resident poll interval in seconds (ignored with --once; default 30)")
    return ap


def _build_from_env():  # pragma: no cover — live wiring, exercised by the operator, not in CI
    """Build the `MailDrain` from env: the custodian stack + inventory + signer (as
    ops/bootstrap_inventory.py), the GCS spool store, and an sr25519 verify (as intake.app.live_app)."""
    from substrateinterface import Keypair, SubstrateInterface  # noqa: PLC0415

    from bootstrap.plan import default_config
    from bootstrap.stack import build_stack
    from content.store import generate_key
    from postoffice.drain import MailDrain
    from postoffice.store import GcsStore

    rpc = os.environ["MNEM_RPC"]
    channel_id = int(os.environ["MNEM_INVENTORY_CHANNEL"])
    book_ref = os.environ.get("MNEM_BOOK_REF", "INV")
    key = bytes.fromhex(os.environ["MNEM_CONTENT_KEY_HEX"]) if os.environ.get("MNEM_CONTENT_KEY_HEX") \
        else generate_key()
    op_kp = Keypair.create_from_mnemonic(os.environ["MNEM_OPERATOR_MNEMONIC"], ss58_format=42)
    si = SubstrateInterface(url=rpc)
    cfg = default_config("local", storage_dir=os.environ.get("MNEM_STORE_DIR", "./inv-store"),
                         index_db_path=os.environ.get("MNEM_INDEX_DB", "./inv-index.db"),
                         inventory_channel_id=channel_id, inventory_book_uuid=book_ref)
    stack = build_stack(cfg, chain_client=si, content_key=key)
    store = GcsStore(os.environ["POSTOFFICE_BUCKET"],
                     prefix=os.environ.get("POSTOFFICE_PREFIX", "postoffice"))

    def _verify(address: str, msg: bytes, sig: str) -> bool:
        try:
            return Keypair(ss58_address=address).verify(msg, bytes.fromhex(sig.removeprefix("0x")))
        except Exception:
            return False

    requests = None
    if os.environ.get("MNEM_REQUEST_BOOK_UUID") and os.environ.get("MNEM_REQUEST_CHANNEL"):
        from content.archiver import Archiver
        from physical.inventory import PrincipalBook
        rb = os.environ["MNEM_REQUEST_BOOK_UUID"]
        requests = PrincipalBook(Archiver(stack.book_store(rb), stack.mnembook),
                                 channel_id=int(os.environ["MNEM_REQUEST_CHANNEL"]), book_uuid=rb,
                                 key=stack.key_for(rb))
    from content.reqauth import sr25519_verifier
    return MailDrain(store, stack, op_kp, verify=_verify, inventory=stack.inventory,
                     send_verify=sr25519_verifier(), requests=requests, postoffice_address=op_kp.ss58_address,
                     sender_ref_secret=bytes.fromhex(os.environ["POSTOFFICE_SENDER_REF_SECRET"])
                     if os.environ.get("POSTOFFICE_SENDER_REF_SECRET") else None,
                     max_open_per_recipient=int(os.environ.get("POSTOFFICE_MAX_OPEN_PER_RECIPIENT") or 50),
                     max_open_per_sender=int(os.environ.get("POSTOFFICE_MAX_OPEN_PER_SENDER") or 10))


def main(argv=None) -> int:  # pragma: no cover — env-wired entrypoint
    args = build_parser().parse_args(argv)
    return run(_build_from_env(), once=args.once, interval=args.interval)


if __name__ == "__main__":
    raise SystemExit(main())
