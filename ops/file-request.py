#!/usr/bin/env python3
"""File a governance request into a custodian's request book over HTTP — the JOINER side.

The remote-member trial of the generic ingress (docs/generic-ingress-plan.md): R3-sign a
`filer="request"` envelope with your device key + a chain-key delegation, POST it to the custodian's
index, and poll the ticket. You must be an ACTANT of the request book's channel (a writer joiner is —
their seat in ch4 is their mailbox up). No infra, no content key — the custodian's drain rebuilds,
validates, and files the ask; their request loop fulfils it.

  ops/file-request.py --index https://index.example.org \\
      --book <request-book-uuid> --kind create_book --target "field-notes" \\
      --keyfile ~/.mnem-archivist/<deployment>/join-keys.json [--amount <plancks>] \\
      [--created-at 2026-07-04T09:00:00Z] [--poll 0]

A project or a book names the namespace it goes under with --namespace (params.namespace):

  ops/file-request.py --index … --book … --kind new_project --target team --namespace /team \\
      --params '{"project_id":"team-a","display":"Team A"}'

A book that belongs to NO project names only its namespace (NS1c). The custodian approves it by hand; no
standing rule ever does (Q-A3):

  ops/file-request.py --index … --book … --kind create_book --target entities-volume --namespace /entities \\
      --params '{"purpose":"data"}'

A new namespace is its own kind; the target is its path and the params are exactly display, sealed, admin:

  ops/file-request.py --index … --book … --kind create_namespace --target /entities \\
      --params '{"display":"Entities","sealed":false,"admin":true}'

The keyfile is the join packet's `join-keys.json` ({"sr25519_mnemonic": …}); `requester` is derived
from it (the delegation address IS the requester — the server enforces you file in your own name).
A fresh device key + 1h delegation are minted per run (stateless; a real client persists both).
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
sys.path.insert(0, os.path.join(ROOT, "services", "mnembook"))

from content import reqauth  # noqa: E402
# The generic-ingress filing is ALREADY a keyless HTTP relay (R3-signed envelope over the custodian's
# index — no node RPC, so no private-ws hang); it needs no RPC-vs-relayer choice. We DO route its POST
# through the transport's shared `http_post_json` so it gets the SAME bounded timeout the chain-submit
# transport uses — the old `urlopen` had NO timeout and could hang indefinitely (task #72).
from mnembook.transport import http_post_json  # noqa: E402

INGEST_TIMEOUT = 60.0  # bounded — a custodian index that never answers must not wedge the filer forever


def _post(url: str, body: dict) -> "tuple[int, dict]":
    return http_post_json(url, body, timeout=INGEST_TIMEOUT)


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


#: the kinds that carry a parent `params.namespace` (NS1a)
NAMESPACE_KINDS = ("new_project", "create_book")


def with_namespace(params, namespace, kind):
    """Fold `--namespace` into the request params: the parent namespace path a `new_project` or
    `create_book` is placed under (`/team`). Optional for now (NS1a); the custodian validates it at
    filing. Only those two kinds carry it: any other kind is refused (a `create_namespace` names its path
    in `--target`)."""
    if not namespace:
        return params
    if kind not in NAMESPACE_KINDS:
        hint = " (create_namespace names its path in --target)" if kind == "create_namespace" else ""
        raise SystemExit(f"--namespace is only for {' and '.join(NAMESPACE_KINDS)}, not {kind}{hint}")
    merged = dict(params or {})
    if merged.get("namespace") not in (None, namespace):
        raise SystemExit("--namespace and --params.namespace disagree; name it once")
    merged["namespace"] = namespace
    return merged


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="File a governance request over the generic ingress (R3-signed).")
    ap.add_argument("--index", required=True, help="the custodian's index origin, e.g. https://…:8067")
    ap.add_argument("--book", required=True, help="the request book's uuid")
    ap.add_argument("--kind", required=True, help="request kind (create_book, new_project, create_namespace, grant_balance, …)")
    ap.add_argument("--target", required=True, help="the subject — per-kind (create_book: the book label; "
                         "create_namespace: the new namespace path, e.g. /entities)")
    ap.add_argument("--amount", type=int, default=None, help="plancks (grant_balance only)")
    ap.add_argument("--params", default=None,
                    help='JSON object for kinds that carry params, e.g. publish_application: '
                         '\'{"subdomain":"tv","service_kind":"media-server","ingress":"public"}\'')
    ap.add_argument("--namespace", default=None,
                    help="the parent namespace path for new_project / create_book, e.g. /team "
                         "(sets params.namespace; optional for now)")
    ap.add_argument("--created-at", default=None, help="ISO created_at (defaults to now, UTC)")
    ap.add_argument("--in-reply-to", default=None,
                    help="uuid of a prior request this one continues (a threaded `message` follow-up)")
    ap.add_argument("--keyfile", required=True, help="your join packet's join-keys.json ({sr25519_mnemonic})")
    ap.add_argument("--poll", type=int, default=0, help="seconds to poll the ticket (0 = don't wait)")
    args = ap.parse_args(argv)

    from substrateinterface import Keypair  # lazy: the only heavyweight dep
    keyfile = os.path.expanduser(args.keyfile)
    with open(keyfile) as fh:
        mnemonic = json.load(fh)["sr25519_mnemonic"]
    chain_kp = Keypair.create_from_mnemonic(mnemonic, ss58_format=42)
    requester = chain_kp.ss58_address

    # a fresh device key + a chain-key delegation for it (the R3 write-auth pair)
    device = reqauth.new_device_key()
    delegation = reqauth.make_delegation(requester, reqauth.device_pub_hex(device),
                                         int(time.time()) + 3600,
                                         chain_sign=lambda m: chain_kp.sign(m).hex())

    created_at = args.created_at or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    params = None
    if args.params is not None:
        params = json.loads(args.params)
        if not isinstance(params, dict):
            raise SystemExit("--params must be a JSON object")
    params = with_namespace(params, args.namespace, args.kind)
    fields = {"kind": args.kind, "target": args.target, "requester": requester,
              "created_at": created_at,
              **({"amount": args.amount} if args.amount is not None else {}),
              **({"params": params} if params is not None else {}),
              **({"in_reply_to": args.in_reply_to} if args.in_reply_to else {})}
    items = [{"b64": base64.b64encode(json.dumps(fields).encode()).decode(),
              "mime_type": "application/json"}]

    # the content-binding digest — same derivation as index.uploads.ingest_payload_kuri, computed
    # via `content` only (a joiner machine needs no fastapi)
    from content.store import blake3_kuri
    from content.tree import canonical_json
    kuri = blake3_kuri(canonical_json({"filer": "request", "params": {}, "items": items})
                       .encode("utf-8"))
    tok = reqauth.sign_request(device, args.book, kuri, int(time.time()), os.urandom(8).hex())
    body = {"token": {"book": tok.book, "kuri": tok.kuri, "ts": tok.ts, "nonce": tok.nonce,
                      "signature": tok.signature},
            "delegation": {"address": delegation.address, "device_pub": delegation.device_pub,
                           "expiry": delegation.expiry, "signature": delegation.signature},
            "filer": "request", "params": {}, "items": items}

    print(f"filing {args.kind} target={args.target!r} as {requester}", file=sys.stderr)
    status, out = _post(f"{args.index.rstrip('/')}/books/{args.book}/ingest", body)
    if status == 421:
        _misdirect_hint(out)
        return 1
    if status == 404:
        # This index does not mount the generic ingress (BY DESIGN on a stateless index, e.g. App Engine —
        # it can't host the spool+drain). The ingress is the legacy / keyless-sender lane; a SEATED operator
        # files node-lessly over kilai+relay instead. Point there rather than failing bare.
        print("REJECTED (404): this index does not mount the generic ingress (expected on a stateless / "
              "App-Engine index — it is the legacy/keyless-sender lane). As a SEATED operator, file over "
              "kilai+relay instead — the primary write path, no ingress needed:\n"
              "  MNEM_RELAY_URL=<relay_url> MNEM_RELAY_TOKEN=<relay_token> MNEM_CLOUD_STORE_REF=<media> \\\n"
              "  MNEM_INDEX_URL=<index> MNEM_OPERATOR_MNEMONIC=<sr25519> MNEM_CONTENT_KEY_HEX=<request-book key> \\\n"
              f"    ops/file-request-kilai.py --book {args.book} --channel <request_channel> "
              f"--kind {args.kind} --target '<subject>' --params '<json>'\n"
              "(relay_token + request-book key both ride Packet 2; see mnem-correspondence.)", file=sys.stderr)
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
        with urllib.request.urlopen(f"{args.index.rstrip('/')}/books/{args.book}/ingest/{ticket}",
                                    timeout=INGEST_TIMEOUT) as r:
            st = json.loads(r.read())
        if st["status"] != "pending":
            print(json.dumps(st, indent=2), file=sys.stderr)
            return 0 if st["status"] == "done" else 1
    if args.poll:
        print("still pending (the custodian's drain hasn't run yet — publish-first, you're done)",
              file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
