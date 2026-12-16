#!/usr/bin/env python3
"""Send an encrypted message — deposit a sealed `mail` yObj into a recipient's inbox book over HTTP.

The SENDER side of the post office (the twin of `ops/file-request.py`). A message is CORRESPONDENCE, not
a public ask: the body is END-TO-END sealed to the recipients BEFORE it ever touches the book (a fresh
per-message key seals the body; that key is wrapped to each recipient's X25519 enc_key — `content.mail`).
The relay hosts what it CANNOT read. It rides the same generic ingress wire a governance `request` uses
(`filer="mail"`), with two authenticated lanes:

  - SUBSTRATE lane (`--keyfile`): R3-sign the envelope with a fresh device key + a 1h chain-key delegation,
    exactly like file-request.py. `--sender` MUST equal your delegation ss58 address (filed in your own name).
  - API lane (`--api-key KEY_ID:SECRET`): a book-level deposit-only participant. `--sender` MUST be
    `api:<participant-id>` (the identity the book owner minted; the ingest edge stamps it).

  # substrate lane
  ops/send-mail.py --index https://index…:8067 --inbox-book <uuid> --sender <your-ss58> \
      --to <recipient-addr>:<their-x25519-pub-hex> [--to …] [--subject "hi"] --body "hello" \
      --keyfile ~/.mnem-archivist/<name>/join-keys.json [--poll 0]
  # API lane
  ops/send-mail.py --index … --inbox-book <uuid> --sender api:newsletter-bot \
      --to <addr>:<hex> --body-file note.txt --api-key <key_id>:<secret>

POST OFFICE lane (`--post-office URL`, organization plan D3): a message to a PERSON's inbox, through the
post office, where the recipient's inbox policy applies (deliver, hold for the custodian, or drop). The send is
SIGNED with your chain key — the post office takes the signer as the sender and refuses an unsigned, mis-signed,
stale (±5 min) or replayed send before it spools anything. Exactly one `--to` (the person). The key comes from the
operator vault (`--deployment` / `--identity`, or the machine's active identity — `ops/_vault_cli.py`) or from
`--keyfile`; it is held in memory to sign, never printed or copied:

  ops/send-mail.py --post-office https://postoffice…/ --post-office-deployment <name> \
      --to <recipient-ss58>:<their-x25519-pub-hex> --subject "hi" --body "hello" [--deployment D --identity I]

The book lanes below deposit into a MAILBOX book whose own ACL (an on-chain actant seat, or a book-level API key
the owner minted) admits the sender; they do not pass any inbox policy, and are left as they were.

`--to ADDR:ENCKEYHEX` is repeatable (ADDR = recipient address; ENCKEYHEX = its X25519 public key hex,
from that recipient's principal `enc_key`). No infra, no content key on this side — the recipient's
custodian drain rebuilds + files the sealed leaf; only a recipient can open it.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "services", "content"))

from content import mail, reqauth  # noqa: E402

sys.path.insert(0, os.path.join(ROOT, "services", "postoffice"))
sys.path.insert(0, os.path.join(ROOT, "services", "physical"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def _post(url: str, body: dict) -> tuple[int, dict]:
    req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                 headers={"content-type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req) as r:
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


def _parse_recipients(to_args: list) -> dict:
    """`--to ADDR:ENCKEYHEX` (repeatable) → {addr: x25519_pub_bytes}. The last ':' splits addr from hex
    (an ss58 address has no ':'; be lenient anyway and split once from the right)."""
    out: dict = {}
    for spec in to_args:
        if ":" not in spec:
            raise SystemExit(f"--to {spec!r} must be ADDR:ENCKEYHEX (recipient address : X25519 public key hex)")
        addr, hexkey = spec.rsplit(":", 1)
        if not addr or not hexkey:
            raise SystemExit(f"--to {spec!r} must be ADDR:ENCKEYHEX")
        try:
            out[addr] = bytes.fromhex(hexkey)
        except ValueError:
            raise SystemExit(f"--to {spec!r}: {hexkey!r} is not valid hex")
    return out


def _read_body(args) -> bytes:
    if args.body_file:
        with open(os.path.expanduser(args.body_file), "rb") as fh:
            return fh.read()
    if args.body is not None:
        return args.body.encode("utf-8")
    raise SystemExit("pass --body <text> or --body-file <path> (the message body)")


def _signing_mnemonic(args, ap) -> str:
    """The sender's sr25519 mnemonic for the post-office lane: `--keyfile`, else the operator vault's bound
    identity (the ONE door, `_vault_cli.bind`). Returned to sign in memory; never printed."""
    if args.keyfile:
        path = os.path.expanduser(args.keyfile)
        if os.stat(path).st_mode & 0o077:
            ap.error(f"{path} is readable by others (chmod 600 it): refusing to sign with a key that is not private")
        with open(path) as fh:
            return json.load(fh)["sr25519_mnemonic"]
    import _vault_cli as vcli
    from content import operator_vault as ov
    ctx = vcli.bind(args)
    keys = ov.read_join_keys(ctx.root, ctx.deployment, ctx.identity) or {}
    if not keys.get("sr25519_mnemonic"):
        ap.error(f"the vault holds no chain key for {ctx.deployment}/{ctx.identity}")
    return keys["sr25519_mnemonic"]


def _post_office_send(args, ap, recipient_enc_keys: dict, body_bytes: bytes) -> int:
    """D3: sign one message and POST it to the post office's `/send/<deployment>`."""
    from substrateinterface import Keypair

    from postoffice.agent import build_send
    if len(recipient_enc_keys) != 1:
        ap.error("the post-office lane sends to exactly ONE recipient (--to ADDR:ENCKEYHEX)")
    if args.created_at:
        ap.error("--created-at has no meaning on the post-office lane: a send is signed at the current time (the "
                 "post office refuses one more than 5 minutes off)")
    if not args.post_office_deployment:
        ap.error("--post-office-deployment names the post office's deployment (it is part of what you sign)")
    (recipient, enc_key), = recipient_enc_keys.items()
    kp = Keypair.create_from_mnemonic(_signing_mnemonic(args, ap), ss58_format=42)
    if args.sender and args.sender != kp.ss58_address:
        ap.error(f"--sender {args.sender!r} is not the signing key's address {kp.ss58_address!r}")
    wire = build_send(deployment=args.post_office_deployment, sender=kp.ss58_address, recipient=recipient,
                      recipient_enc_key=enc_key, body=body_bytes, subject=args.subject,
                      sign=lambda b: "0x" + kp.sign(b).hex(), nonce=os.urandom(16).hex(),
                      sent_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    status, out = _post(f"{args.post_office.rstrip('/')}/send/{args.post_office_deployment}", wire)
    if status != 202:
        print(f"REFUSED ({status}): {out.get('detail')}", file=sys.stderr)
        return 1
    print(f"spooled at the post office as {kp.ss58_address} — {out.get('uuid')}; the recipient's inbox policy "
          f"decides (delivered, held for the custodian, or dropped)", file=sys.stderr)
    print(out.get("uuid"))
    return 0


def main(argv=None) -> int:  # pragma: no cover — env-wired entrypoint (POSTs to a live index)
    ap = argparse.ArgumentParser(description="Send an E2E-sealed message over the generic ingress (filer=mail).")
    ap.add_argument("--index", default=None, help="the recipient's index origin, e.g. https://…:8067 (book lanes)")
    ap.add_argument("--inbox-book", default=None, help="the recipient's inbox book uuid (book lanes)")
    ap.add_argument("--post-office", default=None, metavar="URL",
                    help="D3: send through the post office (signed; the recipient's inbox policy applies)")
    ap.add_argument("--post-office-deployment", default=None, help="the post office's deployment name")
    ap.add_argument("--sender", default=None,
                    help="the sender identity stamped on the message — your ss58 (substrate lane) "
                         "or api:<participant-id> (API lane)")
    ap.add_argument("--to", action="append", required=True, metavar="ADDR:ENCKEYHEX",
                    help="a recipient as ADDR:X25519PUBHEX (repeatable)")
    ap.add_argument("--subject", default=None, help="optional cleartext subject line")
    ap.add_argument("--body", default=None, help="the message body (plaintext)")
    ap.add_argument("--body-file", default=None, help="read the body bytes from this file instead")
    ap.add_argument("--created-at", default=None, help="ISO created_at (defaults to now, UTC)")
    ap.add_argument("--keyfile", default=None,
                    help="substrate lane: your join-keys.json (R3-sign with a device key + delegation)")
    ap.add_argument("--api-key", default=None, metavar="KEY_ID:SECRET",
                    help="API lane: a book-level participant credential")
    ap.add_argument("--poll", type=int, default=0, help="seconds to poll the ticket (0 = don't wait)")
    import _vault_cli as vcli
    vcli.add_vault_args(ap)
    args = ap.parse_args(argv)

    if args.post_office:
        if args.api_key or args.index or args.inbox_book:
            ap.error("--post-office is its own lane: no --api-key, --index or --inbox-book")
        return _post_office_send(args, ap, _parse_recipients(args.to), _read_body(args))
    if not (args.index and args.inbox_book and args.sender):
        ap.error("the book lanes need --index, --inbox-book and --sender")
    if bool(args.keyfile) == bool(args.api_key):
        ap.error("pass EXACTLY one auth lane: --keyfile (substrate) OR --api-key KEY_ID:SECRET (book-level)")

    recipient_enc_keys = _parse_recipients(args.to)
    recipients = list(recipient_enc_keys.keys())
    body_bytes = _read_body(args)
    created_at = args.created_at or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    # seal client-side, BEFORE it touches any book: the message uuid is the AAD binding body + every wrap.
    # a fresh random nonce goes into the uuid seed (and on the wire) so two messages with the same
    # sender/recipients/created_at/subject get DISTINCT ids/paths — the filer re-derives the same uuid.
    nonce = os.urandom(16).hex()
    uuid = mail.mail_uuid(args.sender, recipients, created_at, args.subject, nonce)
    ctx = mail.mail_context(uuid)
    env = mail.seal_mail(body_bytes, recipient_enc_keys, context=ctx)   # {sealed_body, wrapped_keys}, base64

    fields = {"sender": args.sender, "recipients": recipients, "created_at": created_at, "nonce": nonce,
              **({"subject": args.subject} if args.subject else {}), **env}
    items = [{"b64": base64.b64encode(json.dumps(fields).encode()).decode(),
              "mime_type": "application/json"}]

    if args.api_key:
        # --- API lane: the book-level deposit credential (no chain identity) ---
        if ":" not in args.api_key:
            ap.error("--api-key must be KEY_ID:SECRET")
        key_id, secret = args.api_key.split(":", 1)
        body = {"api_key": {"key_id": key_id, "secret": secret},
                "filer": "mail", "params": {}, "items": items}
        print(f"sending message to {len(recipients)} recipient(s) as {args.sender} (API lane)", file=sys.stderr)
    else:
        # --- substrate lane: R3-sign with a device key + a 1h chain-key delegation (file-request.py's flow) ---
        from substrateinterface import Keypair
        with open(os.path.expanduser(args.keyfile)) as fh:
            mnemonic = json.load(fh)["sr25519_mnemonic"]
        chain_kp = Keypair.create_from_mnemonic(mnemonic, ss58_format=42)
        if args.sender != chain_kp.ss58_address:
            ap.error(f"--sender {args.sender!r} must equal your delegation address {chain_kp.ss58_address!r} "
                     f"on the substrate lane (a message is filed in your own name)")
        device = reqauth.new_device_key()
        delegation = reqauth.make_delegation(chain_kp.ss58_address, reqauth.device_pub_hex(device),
                                             int(time.time()) + 3600,
                                             chain_sign=lambda m: chain_kp.sign(m).hex())
        # the content-binding digest — same derivation as index.uploads, via `content` only (no fastapi)
        from content.store import blake3_kuri
        from content.tree import canonical_json
        kuri = blake3_kuri(canonical_json({"filer": "mail", "params": {}, "items": items}).encode("utf-8"))
        tok = reqauth.sign_request(device, args.inbox_book, kuri, int(time.time()), os.urandom(8).hex())
        body = {"token": {"book": tok.book, "kuri": tok.kuri, "ts": tok.ts, "nonce": tok.nonce,
                          "signature": tok.signature},
                "delegation": {"address": delegation.address, "device_pub": delegation.device_pub,
                               "expiry": delegation.expiry, "signature": delegation.signature},
                "filer": "mail", "params": {}, "items": items}
        print(f"sending message to {len(recipients)} recipient(s) as {args.sender} (substrate lane)",
              file=sys.stderr)

    status, out = _post(f"{args.index.rstrip('/')}/books/{args.inbox_book}/ingest", body)
    if status == 421:
        _misdirect_hint(out)
        return 1
    if status != 202:
        print(f"REJECTED ({status}): {out.get('detail')}", file=sys.stderr)
        return 1
    ticket = out["ticket"]
    print(f"spooled — ticket {ticket}", file=sys.stderr)
    print(ticket)

    deadline = time.time() + args.poll
    while time.time() < deadline:
        time.sleep(2)
        with urllib.request.urlopen(f"{args.index.rstrip('/')}/books/{args.inbox_book}/ingest/{ticket}") as r:
            st = json.loads(r.read())
        if st["status"] != "pending":
            print(json.dumps(st, indent=2), file=sys.stderr)
            return 0 if st["status"] == "done" else 1
    if args.poll:
        print("still pending (the recipient's drain hasn't run yet — publish-first, you're done)",
              file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
