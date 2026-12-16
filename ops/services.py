#!/usr/bin/env python3
"""The services & applications window (docs/cloud-orchestration-plan.md §4) — the fleet CLI.

  ops/services.py fleet --book-uuid <custodian inv> --channel <N> [--status running]
      the CUSTODIAN's window: every cloud-run service/application they run (cloudrun/ records)

  ops/services.py mine --book-uuid <request book> --channel <N> --requester <ss58>
      an OPERATOR's window: what THEY initiated, with status + endpoints (from the request book)

  ops/services.py stop --book-uuid <request book> --channel <N> --requester <ss58> --target <ref>
      the operator's STOP control — files a stop_service request the custodian's loop fulfils

  ops/services.py resume --book-uuid <request book> --channel <N> --requester <ss58> --target <ref>
      the operator's RESUME control — files a resume_service request (the inverse of stop)

  ops/services.py retire-domain --book-uuid <request book> --channel <N> --requester <ss58> --target <host>
      the operator's UNMAP control — files a retire_domain request (--target = the host FQDN)

Env (mirrors ops/timeline.py): MNEM_RPC, MNEM_CONTENT_KEY_HEX or keyring, MNEM_OPERATOR_MNEMONIC,
MNEM_STORE_DIR, MNEM_INDEX_DB. A remote member without a stack files any of these via the `request`
ingest filer instead (`ops/file-request.py --kind stop_service|resume_service|retire_domain`).
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _s in ("content", "physical", "index", "mnembook", "bootstrap"):
    sys.path.insert(0, os.path.join(ROOT, "services", _s))

from physical.fleet import (custodian_fleet, fleet_summary, member_services,  # noqa: E402
                            resume_request, stop_request)
from physical.requests import build_request  # noqa: E402


def cmd_fleet(pb, args) -> int:
    recs = custodian_fleet(pb, status=args.status)
    s = fleet_summary(recs)
    print(f"fleet: {s['total']} total · {s['applications']} application(s) · "
          f"status {s['by_status']} · ingress {s['by_ingress']}", file=sys.stderr)
    for r in recs:
        host = r.get("public_host") or r.get("endpoint") or "-"
        print(f"{r['provider_ref']:24} {r['service_kind']:10} {r['status']:8} {r['ingress']:8} "
              f"owner={r.get('owner') or '-':14} {host}")
    return 0


def cmd_mine(pb, args) -> int:
    for e in member_services(pb, args.requester):
        host = e["result"].get("public_host") or e["result"].get("endpoint") or "-"
        print(f"{e['target']:24} {e['kind']:20} {e['status']:12} {host}   (req {e['request_uuid'][:8]}…)")
    return 0


def _file_control(pb, build) -> int:
    # a FULL ISO timestamp (not a bare date) so member_services can order same-day transitions on a
    # target correctly; the date-shard path uses only [:7]/[8:10], unaffected by the time suffix. The
    # SAME `now` is the request's created_at (shard key + ordering) and its committed_at.
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    req = build(now)
    _kuri, path = pb.file_request(req, signer=_signer(), committed_at=now)
    print(f"{req['kind']} filed → {path} (the custodian's loop fulfils it)", file=sys.stderr)
    print(req["uuid"])
    return 0


def cmd_stop(pb, args) -> int:
    return _file_control(pb, lambda now: stop_request(args.target, args.requester, created_at=now))


def cmd_resume(pb, args) -> int:
    return _file_control(pb, lambda now: resume_request(args.target, args.requester, created_at=now))


def cmd_retire_domain(pb, args) -> int:
    # target is the host FQDN to unmap (not a provider_ref); build_request enforces the closed kind vocab.
    return _file_control(pb, lambda now: build_request("retire_domain", args.target, args.requester,
                                                       created_at=now))


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="The services & applications window.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    # the control commands and what their --target means (retire-domain unmaps a host, not a service)
    target_help = {"stop": "the service's provider_ref", "resume": "the service's provider_ref",
                   "retire-domain": "the host FQDN to unmap"}
    for name in ("fleet", "mine", "stop", "resume", "retire-domain"):
        p = sub.add_parser(name)
        p.add_argument("--book-uuid", required=True)
        p.add_argument("--channel", required=True, type=int)
        if name == "fleet":
            p.add_argument("--status", default=None)
        else:
            p.add_argument("--requester", required=True)
        if name in target_help:
            p.add_argument("--target", required=True, help=target_help[name])
    return ap


_KP = None


def _signer():
    return _KP


def main(argv=None) -> int:  # pragma: no cover — live wiring (the pure views are physical.fleet)
    global _KP
    args = build_parser().parse_args(argv)
    from substrateinterface import Keypair

    from bootstrap.plan import default_config
    from bootstrap.stack import build_stack
    from content.crypto import generate_key
    from mnembook.client import connect

    raw = connect(os.environ["MNEM_RPC"], auto_sign=True)._client
    key = bytes.fromhex(os.environ["MNEM_CONTENT_KEY_HEX"]) if os.environ.get("MNEM_CONTENT_KEY_HEX") \
        else generate_key()
    _KP = Keypair.create_from_mnemonic(os.environ["MNEM_OPERATOR_MNEMONIC"], ss58_format=42)
    cfg = default_config("local", storage_dir=os.environ.get("MNEM_STORE_DIR", "./inv-store"),
                         index_db_path=os.environ.get("MNEM_INDEX_DB", "./inv-index.db"),
                         inventory_channel_id=args.channel, inventory_book_uuid=args.book_uuid)
    stack = build_stack(cfg, chain_client=raw, content_key=key)
    pb = stack.conversation_book(args.book_uuid, args.channel)
    return {"fleet": cmd_fleet, "mine": cmd_mine, "stop": cmd_stop, "resume": cmd_resume,
            "retire-domain": cmd_retire_domain}[args.cmd](pb, args)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
