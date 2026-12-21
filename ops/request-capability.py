#!/usr/bin/env python3
"""Self-serve a media-server PUSH capability for a stream book — the STREAMER side.

Closes the gap where a joiner who is the on-chain ACTANT of a media/stream book (e.g. loops) had no way
to get a media-server push capability without the custodian hand-minting one over the shared, never-to-be-
shared deployment key (`INDEX_CAPABILITY_KEY`). Instead of holding that key (what ops/stream.py's
`MNEM_MS_CAPABILITY_KEY` shortcut assumes), the streamer:

  1. FILEs a `stream_capability` request into the custodian's request book over the generic ingress
     (R3-signed, exactly like ops/file-request.py). target = the stream book_uuid; requester = you.
  2. The custodian's request loop VERIFIES you are an actant of that book, MINTS a scoped, short-lived
     token custodian-side, and DELIVERS it SEALED to your enc_key into YOUR principal book at
     `capabilities/<book>.yobj` (a cleartext yObj; only the token inside is sealed to you).
  3. You POLL your principal book for that grant, UNWRAP the token with your X25519 private enc key, and
     write it to a 0600 file. Point ops/stream.py at it (MNEM_MS_CAPABILITY_FILE, below) and go live —
     the deployment master key never touched your machine.

  # 1. file the ask (over the custodian's index ingress):
  ops/request-capability.py file --index https://index.example \\
      --request-book <request-book-uuid> --book <stream-book-uuid> \\
      --keyfile ~/.mnem-archivist/<name>/join-keys.json [--ttl 3600]

  # 2. collect + unwrap it (reads YOUR principal book from env; writes the token file):
  MNEM_RPC=… MNEM_CONTENT_KEY_HEX=… MNEM_OPERATOR_MNEMONIC=… MNEM_STORE_DIR=… MNEM_INDEX_DB=… \\
  ops/request-capability.py poll --principal-book <your-principal-book-uuid> --principal-channel <N> \\
      --book <stream-book-uuid> --keyfile ~/.mnem-archivist/<name>/join-keys.json \\
      --out ~/.mnem-archivist/<name>/stream-cap-<book>.token

Then: MNEM_MS_CAPABILITY_FILE=<that token file> ops/stream.py go-live --book-uuid <book> --channel <N> …
(ops/stream.py reads the token from the file instead of minting one from the shared key.)

The `poll` step reuses ops/timeline.py's env wiring to open YOUR principal book (the surface whose key was
sealed to you at onboarding — MNEM_CONTENT_KEY_HEX / a keyring), exactly like ops/read-mail.py opens your
inbox. Run both with a venv that has the content deps + substrate-interface (any service venv from
ops/setup.sh).
"""
from __future__ import annotations

import argparse
import base64
import importlib.util
import json
import os
import sys
import time
import urllib.request

_OPS = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_OPS)
for _s in ("content", "physical", "index", "mnembook", "bootstrap"):
    sys.path.insert(0, os.path.join(_ROOT, "services", _s))


# ---- step 1: file the stream_capability request over the generic ingress (R3-signed) ---------------

def _post(url: str, body: dict) -> "tuple[int, dict]":
    req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                 headers={"content-type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req) as r:  # noqa: S310 — the operator-provided index URL
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, {"detail": e.read().decode(errors="replace")}


def _misdirect_hint(out: dict) -> None:
    """The index's 421 (misdirected — this index does not serve the book's channel) carries the endpoint
    that DOES, in its body. This is a keyless box: print the operator the one-line fix (retry against the
    advertised index). The 421 body arrives as raw text in `detail`."""
    body = out
    if isinstance(out.get("detail"), str):
        try:
            body = json.loads(out["detail"])
        except (ValueError, TypeError):
            body = out
    endpoint = body.get("index_endpoint") if isinstance(body, dict) else None
    print(f"this index does not serve this book — its channel is published to {endpoint}; "
          f"retry with --index {endpoint}", file=sys.stderr)


def cmd_file(args) -> int:
    """Build + R3-sign a `filer="request"` envelope carrying a stream_capability request and POST it to
    the custodian's index ingress. Mirrors ops/file-request.py verbatim (a fresh device key + 1h
    delegation per run); the ONLY differences are kind=stream_capability and the {ttl_seconds} param."""
    from content import reqauth
    from content.store import blake3_kuri
    from content.tree import canonical_json
    from substrateinterface import Keypair

    with open(os.path.expanduser(args.keyfile), encoding="utf-8") as fh:
        mnemonic = json.load(fh)["sr25519_mnemonic"]
    chain_kp = Keypair.create_from_mnemonic(mnemonic, ss58_format=42)
    requester = chain_kp.ss58_address

    device = reqauth.new_device_key()
    delegation = reqauth.make_delegation(requester, reqauth.device_pub_hex(device),
                                         int(time.time()) + 3600,
                                         chain_sign=lambda m: chain_kp.sign(m).hex())

    created_at = args.created_at or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    params = {"ttl_seconds": int(args.ttl)} if args.ttl is not None else None
    fields = {"kind": "stream_capability", "target": args.book, "requester": requester,
              "created_at": created_at, **({"params": params} if params is not None else {})}
    items = [{"b64": base64.b64encode(json.dumps(fields).encode()).decode(),
              "mime_type": "application/json"}]

    kuri = blake3_kuri(canonical_json({"filer": "request", "params": {}, "items": items}).encode("utf-8"))
    tok = reqauth.sign_request(device, args.request_book, kuri, int(time.time()), os.urandom(8).hex())
    body = {"token": {"book": tok.book, "kuri": tok.kuri, "ts": tok.ts, "nonce": tok.nonce,
                      "signature": tok.signature},
            "delegation": {"address": delegation.address, "device_pub": delegation.device_pub,
                           "expiry": delegation.expiry, "signature": delegation.signature},
            "filer": "request", "params": {}, "items": items}

    print(f"filing stream_capability for book {args.book!r} as {requester}", file=sys.stderr)
    status, out = _post(f"{args.index.rstrip('/')}/books/{args.request_book}/ingest", body)
    if status == 421:
        _misdirect_hint(out)
        return 1
    if status != 202:
        print(f"REJECTED ({status}): {out.get('detail')}", file=sys.stderr)
        return 1
    ticket = out["ticket"]
    print(f"spooled — ticket {ticket}. The custodian's loop verifies you're an actant, mints a scoped "
          f"token, and seals it into YOUR principal book. Collect it with `poll`.", file=sys.stderr)
    print(ticket)
    return 0


# ---- step 2: poll YOUR principal book for the sealed grant, unwrap it, write the token file ---------

def _build_book_from_env(book_uuid: str, channel: int):  # pragma: no cover — live-chain wiring
    """Reuse ops/timeline.py's env wiring (loaded under a non-colliding name; ops/ is not a package) to
    open YOUR principal book — the surface whose content key was sealed to you at onboarding."""
    spec = importlib.util.spec_from_file_location("ops_timeline", os.path.join(_OPS, "timeline.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod._build_book_from_env(book_uuid, channel)


def _read_grant(book, key, book_uuid: str) -> "dict | None":
    """The `stream_capability_grant` yObj at capabilities/<book>.yobj in the principal book, or None if the
    custodian hasn't delivered it yet. Cleartext (the token is sealed INSIDE it), so a plain read decodes."""
    from content.capdelivery import grant_path
    path = grant_path(book_uuid)              # /capabilities/<book>.yobj
    try:
        return json.loads(book.retrieve(path, key=key))
    except Exception:  # noqa: BLE001 — not delivered yet (or unreachable) → poll again
        return None


def cmd_poll(args) -> int:  # pragma: no cover — env-wired live read
    from content.capdelivery import unwrap_capability
    from content.keywrap import KeyUnwrapError

    with open(os.path.expanduser(args.keyfile), encoding="utf-8") as f:
        s = json.load(f)
    priv_hex = s.get("enc_private_hex")
    if not priv_hex:
        raise SystemExit("join-keys.json has no enc_private_hex — you need your X25519 private key to "
                         "unwrap the sealed capability")
    _ops = os.path.dirname(os.path.abspath(__file__))
    if _ops not in sys.path:
        sys.path.insert(0, _ops)
    from _pq_publish import ReaderRefused, reader_private
    try:
        enc_priv = reader_private(s, keyfile=args.keyfile)
    except ReaderRefused as e:
        raise SystemExit(str(e))

    book, key, _signer = _build_book_from_env(args.principal_book, args.principal_channel)

    deadline = time.time() + max(0, args.poll)
    while True:
        # refresh to the latest anchored root so a just-delivered grant is visible (mirrors the loop's
        # reader refresh); best-effort.
        refresh = getattr(book, "refresh", None)
        if refresh:
            try:
                refresh()
            except Exception:  # noqa: BLE001 — a transient chain read must not abort the poll
                pass
        grant = _read_grant(book, key, args.book)
        if grant is not None:
            break
        if time.time() >= deadline:
            print("no capability grant yet — the custodian's loop hasn't delivered it (or you're not an "
                  "actant of the book, so it was routed to a human). Try again later.", file=sys.stderr)
            return 2
        time.sleep(max(1, args.interval))

    exp = int(grant.get("exp") or 0)
    if exp and exp <= int(time.time()):
        print(f"! the delivered capability already EXPIRED (exp={exp}); re-file with `file` for a fresh "
              f"one.", file=sys.stderr)
        return 3
    try:
        token = unwrap_capability(grant, enc_priv)
    except KeyUnwrapError as e:
        raise SystemExit(f"could not unwrap the sealed capability ({e}) — is this the enc key the grant "
                         f"was sealed to? (the grant's recipient_public is {grant.get('recipient_public')})")

    from content.artifact_naming import require_locatable_name
    out_path = require_locatable_name(os.path.expanduser(args.out), kind="capability token")
    old = os.umask(0o077)                      # the token is a bearer secret — 0600
    try:
        with open(out_path, "w", encoding="utf-8") as f:
            f.write(token)
    finally:
        os.umask(old)
    os.chmod(out_path, 0o600)
    print(f"# capability written to {out_path} (0600)"
          + (f", expires at unix {exp}" if exp else "") + ".", file=sys.stderr)
    print(f"# go live with:\n#   MNEM_MS_CAPABILITY_FILE={out_path} ops/stream.py go-live "
          f"--book-uuid {args.book} --channel <N> --title '…'", file=sys.stderr)
    print(out_path)
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Self-serve a media-server push capability for a stream book (file the ask, then "
                    "collect + unwrap the sealed token).")
    sub = ap.add_subparsers(dest="cmd", required=True)

    f = sub.add_parser("file", help="file a stream_capability request into the custodian's request book")
    f.add_argument("--index", required=True, help="the custodian's index origin, e.g. https://…:8067")
    f.add_argument("--request-book", required=True, help="the custodian's request book uuid")
    f.add_argument("--book", required=True, help="the stream book_uuid you want to push to")
    f.add_argument("--ttl", type=int, default=None,
                   help="requested token lifetime in seconds (the custodian CLAMPS it to a bounded max; "
                        "default 3600)")
    f.add_argument("--created-at", default=None, help="ISO created_at (defaults to now, UTC)")
    f.add_argument("--keyfile", required=True,
                   help="your join-keys.json ({sr25519_mnemonic}); requester is derived from it")

    p = sub.add_parser("poll", help="read your principal book for the sealed grant, unwrap it, write the token")
    p.add_argument("--principal-book", required=True, help="YOUR principal book uuid (you hold its key)")
    p.add_argument("--principal-channel", required=True, type=int, help="your principal book's channel id")
    p.add_argument("--book", required=True, help="the stream book_uuid the capability is for")
    p.add_argument("--keyfile", required=True,
                   help="your join-keys.json ({enc_private_hex} — your X25519 private enc key)")
    p.add_argument("--out", required=True, help="where to write the token file (chmod 600)")
    p.add_argument("--poll", type=int, default=0,
                   help="seconds to keep polling for delivery (0 = check once and exit)")
    p.add_argument("--interval", type=int, default=3, help="poll interval in seconds")
    return ap


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd == "file":
        return cmd_file(args)
    if args.cmd == "poll":
        return cmd_poll(args)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
