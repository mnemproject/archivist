#!/usr/bin/env python3
"""Seal ONE book's content key to a joiner's X25519 enc_key — the HUMAN-RUN half of the join handshake.

This is a DELIBERATE HUMAN STEP, split out of `join-accept.py` on purpose. Sealing a real deployment/book
content key to an inbound public key is exactly the read-a-secret-then-encrypt-it-to-a-stranger shape a data-
exfiltration guard blocks in-process — and rightly so. So the AGENT never seals: it assembles everything else
(the grant checklist, the Packet-2 skeleton with keyring placeholders) and hands YOU the exact commands; YOU
run this yourself, per granted book, where the book keys actually live, and paste each entry into Packet 2.

Per-book keys (the per-book-key model): a deployment has a KEYRING, not one master key — you seal each granted
book's OWN key. Revoking one reader later = rotate + re-seal THAT book only.

  ops/seal-content-key.py --book-uuid <bookUUID> --channel <id> --enc-key <joiner X25519 hex> \
      --key-file <path-or-hex of THAT book's content key>  [--book-label <friendly name>]
  # run with a venv that has the content deps, e.g. services/bootstrap/.venv/bin/python

It prints ONE keyring entry (JSON) — `{bookUUID, channel, book_label, sealed_key_b64, sha256}` — to paste into
the Packet-2 keyring. The joiner unseals it with their enc-PRIVATE (from their join-keys.json) and recovers the
exact key. The sealed blob + its sha256 are all that leave this machine; the raw key never does.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import sys

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(_REPO, "services", "content"))


def _load_key(spec: str) -> bytes:
    """A 32-byte content key from a file (raw 32 bytes OR 64 hex chars) or a literal hex string."""
    if os.path.exists(os.path.expanduser(spec)):
        raw = open(os.path.expanduser(spec), "rb").read().strip()
        return raw if len(raw) == 32 else bytes.fromhex(raw.decode("ascii").strip())
    return bytes.fromhex(spec.strip())


def seal_book_key_entry(book_uuid: str, channel: str, enc_key_hex: str, content_key: bytes,
                        *, book_label: str | None = None,
                        hybrid_public_hex: str | None = None) -> dict:
    """Seal `content_key` to the joiner's X25519 `enc_key_hex` and return the Packet-2 keyring entry:
    `{bookUUID, channel, book_label, sealed_key_b64, sha256}`. The raw key never appears in the entry.

    BOUND TO THE BOOK: sealed with the SAME per-book AAD/context the canonical grant path uses
    (`content.keygrants._context(book_uuid)` = `mnem-content-key:<bookUUID>`), so (1) a key sealed for book A
    cannot be unwrapped as book B (domain separation — the per-book-key model's whole point), and (2) the
    joiner unwraps it through the canonical read path (`content.keygrants` / the P0a KeyRing) without a context
    mismatch. Reusing `_context` (not re-deriving the string) means the two paths can't silently drift."""
    from content.keygrants import _context
    from content.keywrap import PUB_V2_LEN, WRAP_SCHEME_V2, seal_key_to, seal_key_to_v2
    if len(content_key) != 32:
        raise ValueError(f"content key must be 32 bytes, got {len(content_key)}")
    scheme = None
    if hybrid_public_hex is not None:     # v2 (post-quantum): the joiner's published hybrid key, X25519 half == enc_key_hex
        hybrid = bytes.fromhex(hybrid_public_hex)
        if len(hybrid) != PUB_V2_LEN or hybrid[:32] != bytes.fromhex(enc_key_hex):
            raise ValueError("hybrid_public_hex must be the 1600-byte hybrid key whose X25519 half is enc_key_hex")
        sealed = seal_key_to_v2(content_key, hybrid, context=_context(book_uuid))
        scheme = WRAP_SCHEME_V2
    else:
        sealed = seal_key_to(content_key, bytes.fromhex(enc_key_hex), context=_context(book_uuid))
    return {"bookUUID": book_uuid, "channel": str(channel), "book_label": book_label or book_uuid,
            "sealed_key_b64": base64.b64encode(sealed).decode("ascii"),
            "sha256": hashlib.sha256(sealed).hexdigest(),
            **({"scheme": scheme} if scheme else {})}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Seal ONE book's content key to a joiner (HUMAN-RUN).")
    ap.add_argument("--book-uuid", required=True, help="the granted book's bookUUID")
    ap.add_argument("--channel", required=True, help="the granted book's channel id")
    ap.add_argument("--enc-key", required=True, help="the joiner's X25519 enc_key (hex, from their Packet 1)")
    ap.add_argument("--key-file", required=True,
                    help="THAT book's content key (file: raw 32B / hex, or a literal hex string)")
    ap.add_argument("--book-label", default=None, help="a friendly label for the book (optional)")
    args = ap.parse_args(argv)

    print(f"# HUMAN STEP — sealing book {args.book_uuid} (ch {args.channel}) to enc_key "
          f"{args.enc_key[:12]}…  (the raw key never leaves this machine)", file=sys.stderr)
    entry = seal_book_key_entry(args.book_uuid, args.channel, args.enc_key, _load_key(args.key_file),
                                book_label=args.book_label)
    print("# paste this entry into the Packet-2 keyring (one per granted book):", file=sys.stderr)
    print(json.dumps(entry, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
