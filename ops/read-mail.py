#!/usr/bin/env python3
"""Read your inbox — walk the sealed `mail` leaves, open the ones addressed to you, print them.

The RECIPIENT side of the post office (you hold the inbox book + its content key + your X25519 private
enc key). A message's body is END-TO-END sealed: the relay stored `sealed_body` + `wrapped_keys` but
never the per-message key. This walks the book's date-sharded `/mail/` subtree (the same `book.walk()`
scan the request loop uses over `requests/`), and for every leaf addressed to you it unwraps the
per-message key with your private enc key and decrypts the body (`content.mail.open_mail`). A message
NOT addressed to you (no wrapped key for your address) is skipped; a wrap/decrypt that doesn't verify is
skipped with a warning (never fatal).

  ops/read-mail.py --book-uuid B --channel N --keyfile ~/.mnem-archivist/<name>/join-keys.json [--mark-read]

`--mark-read` advances each opened message's status to `read` by re-filing the SAME leaf (a new version
at the same path — the version trail is the read audit). Env for the stack + signer (mirrors
ops/ingest.py): MNEM_RPC, MNEM_CONTENT_KEY_HEX, MNEM_OPERATOR_MNEMONIC, MNEM_STORE_DIR, MNEM_INDEX_DB.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys

_OPS = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_OPS)
for _s in ("content", "physical", "index", "mnembook", "bootstrap"):
    sys.path.insert(0, os.path.join(_ROOT, "services", _s))


def cmd_read(book, key, signer, args) -> int:
    from content import crypto, keywrap, mail
    from content.inspect import read_record

    from substrateinterface import Keypair
    with open(os.path.expanduser(args.keyfile), encoding="utf-8") as f:
        s = json.load(f)
    my_addr = Keypair.create_from_mnemonic(s["sr25519_mnemonic"], ss58_format=42).ss58_address
    priv_hex = s.get("enc_private_hex")
    if not priv_hex:
        raise SystemExit("join-keys.json has no enc_private_hex — you need your X25519 private key to open mail")
    if _OPS not in sys.path:
        sys.path.insert(0, _OPS)        # `_pq_publish` sits beside this script, however it was loaded
    from _pq_publish import ReaderRefused, reader_private
    try:
        my_priv = reader_private(s, keyfile=args.keyfile)
    except ReaderRefused as e:
        raise SystemExit(str(e))

    # walk the date-sharded /mail/ subtree — the same (path, kuri) leaf scan list_requests uses over requests/.
    paths = sorted(p for p, _kuri in book.walk() if p.startswith("/mail/") and p.endswith(".yobj"))
    shown = 0
    for path in paths:
        rec = read_record(book, path, key=key)
        if my_addr not in rec.get("recipients", []) or my_addr not in (rec.get("wrapped_keys") or {}):
            continue  # not addressed to you (or undeliverable to you) — skip
        ctx = mail.mail_context(rec["uuid"])
        try:
            plaintext = mail.open_mail(rec["sealed_body"], rec["wrapped_keys"][my_addr], my_priv, context=ctx,
                                   scheme=(rec.get("schemes") or {}).get(my_addr))   # mail 1.2.0 `schemes`
        except (keywrap.KeyUnwrapError, crypto.DecryptionError) as e:
            print(f"! could not open {path} ({type(e).__name__}) — skipping", file=sys.stderr)
            continue

        shown += 1
        print("=" * 78)
        print(f"from:       {rec['sender']}")
        if rec.get("subject"):
            print(f"subject:    {rec['subject']}")
        print(f"created_at: {rec['created_at']}")
        print(f"status:     {rec.get('status')}")
        print("-" * 78)
        try:
            print(plaintext.decode("utf-8"))
        except UnicodeDecodeError:
            print(f"[{len(plaintext)} bytes of non-text body]")

        if args.mark_read and rec.get("status") != "read":
            rec["status"] = "read"
            book.file(path, json.dumps(rec, sort_keys=True, separators=(",", ":")).encode(),
                      key=key, signer=signer, ytype=mail.MAIL_YTYPE)

    print("=" * 78)
    print(f"{shown} message(s) for {my_addr}"
          + (" (marked read)" if args.mark_read and shown else ""), file=sys.stderr)
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Read your inbox — open the sealed mail leaves addressed to you.")
    ap.add_argument("--book-uuid", required=True, help="your inbox book's uuid (you hold it)")
    ap.add_argument("--channel", required=True, type=int, help="the book's channel id")
    ap.add_argument("--keyfile", required=True,
                    help="your join-keys.json (your ss58 address + X25519 private enc key)")
    ap.add_argument("--mark-read", action="store_true",
                    help="advance each opened message's status to read (re-files the same leaf)")
    return ap


def _build_book_from_env(book_uuid: str, channel: int):  # pragma: no cover — live-chain wiring
    """Reuse ops/timeline.py's env wiring (loaded under a non-colliding name; ops/ is not a package)."""
    spec = importlib.util.spec_from_file_location("ops_timeline", os.path.join(_OPS, "timeline.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod._build_book_from_env(book_uuid, channel)


def main(argv=None) -> int:  # pragma: no cover — env-wired entrypoint
    args = build_parser().parse_args(argv)
    book, key, signer = _build_book_from_env(args.book_uuid, args.channel)
    return cmd_read(book, key, signer, args)


if __name__ == "__main__":
    raise SystemExit(main())
