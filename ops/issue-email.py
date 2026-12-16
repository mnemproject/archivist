#!/usr/bin/env python3
"""issue-email — the custodian's convenience CLI over the `email_route` registry (envelope PR 3).

Three subcommands, all custodian-side (they write / read the custodian's inventory book):

  issue   address principal [--action file|drop] [--root-domain apex]
          Custodian-DIRECT issuance (no request) — `physical.commission.commission_email_route`. Resolves
          the held apex the address sits under (from the active held_domain records) unless --root-domain
          is given. The redirection wall applies: re-mapping a LIVE address to a DIFFERENT principal is
          refused (retire it first).

          THIS AND THE GOVERNED PATH SHARE ONE AUTHOR. An operator's `issue_email_address` request is
          fulfilled by `physical.email_route.fulfil_issue_email_address` (the `issue_email_address` toolbox
          tool), and that fulfilment calls THIS SAME `commission_email_route` — it decides only whose
          principal and which request settles, never how the record is resolved, built or filed. What
          remains different is deliberate and is the whole of the difference: this entry point takes NO
          request, so nothing is governed, nothing advances a leaf, and `--root-domain` can name an apex
          directly rather than deriving it. It is the custodian acting on their own estate, the same class
          as `ops/bootstrap_inventory.py`; an operator ASKING for an address goes through the request book.

  list    [--include-retired]
          List the email routes (address → principal, action, status).

  retire  address
          Retire an address — re-file its record with status=retired, carrying its EXISTING (current)
          principal (retiring to the SAME principal is always allowed; the wall only guards a live re-map).
          Re-pointing a LIVE address to a new principal is a two-step: retire, THEN issue to the new one.

Env (mirrors ops/bootstrap_inventory.py): MNEM_RPC, MNEM_INVENTORY_CHANNEL, MNEM_CONTENT_KEY_HEX,
MNEM_OPERATOR_MNEMONIC, MNEM_STORE_DIR, MNEM_INDEX_DB, MNEM_BOOK_REF.
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, timezone

_OPS = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_OPS)
for _s in ("content", "physical", "index", "mnembook", "bootstrap"):
    sys.path.insert(0, os.path.join(_ROOT, "services", _s))


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def cmd_issue(inventory, signer, args, *, committed_at: str) -> int:
    from physical.commission import commission_email_route
    route = commission_email_route(inventory, address=args.address, principal=args.principal,
                                   root_domain=args.root_domain, signer=signer,
                                   committed_at=committed_at, action=args.action)
    print(f"issued {route['address']} → {route['principal']} "
          f"(action={route['action']}, root={route['root_domain']}, status={route['status']})")
    return 0


def cmd_list(inventory, signer, args, *, committed_at: str) -> int:
    routes = inventory.list_email_routes(include_retired=args.include_retired)
    if not routes:
        print("no email routes.", file=sys.stderr)
        return 1
    for r in sorted(routes, key=lambda r: r.get("address", "")):
        who = r.get("principal") or f"namespace {r.get('namespace')}"   # D2: a route may target a namespace
        print(f"{r['address']:<40} → {who:<50} {r['action']:<6} {r['status']}")
    return 0


def cmd_retire(inventory, signer, args, *, committed_at: str) -> int:
    from physical.email_route import build_email_route, normalize_address, route_target_kind

    norm = normalize_address(args.address)
    existing = next((r for r in inventory.list_email_routes(include_retired=True)
                     if r.get("address") == norm), None)
    if existing is None:
        print(f"no email route for {norm!r} to retire.", file=sys.stderr)
        return 1
    if existing.get("status") == "retired":
        print(f"{norm} is already retired.", file=sys.stderr)
        return 0
    # Carry the EXISTING target (principal, or namespace since D2) — retiring to the SAME target is allowed;
    # changing it is the wall.
    retired = build_email_route(norm, existing.get("principal"), root_domain=existing["root_domain"],
                                action=existing.get("action", "file"), status="retired",
                                target_kind=route_target_kind(existing), namespace=existing.get("namespace"),
                                issued_via=existing.get("issued_via"), created_at=committed_at)
    inventory.file_email_route(retired, signer=signer, committed_at=committed_at)
    print(f"retired {norm} (was → {existing.get('principal') or existing.get('namespace')}).")
    print("hint: re-pointing a live address is a TWO-STEP — retire (done), then `issue` it to the new "
          "principal. The redirection wall refuses a one-step re-point of a live address.", file=sys.stderr)
    return 0


_COMMANDS = {"issue": cmd_issue, "list": cmd_list, "retire": cmd_retire}


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Custodian convenience over the email_route registry.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_issue = sub.add_parser("issue", help="issue an address → principal route (custodian-direct)")
    p_issue.add_argument("address")
    p_issue.add_argument("principal")
    p_issue.add_argument("--action", choices=("file", "drop"), default="file")
    p_issue.add_argument("--root-domain", default=None, help="the held apex (else resolved from held_domain)")

    p_list = sub.add_parser("list", help="list email routes")
    p_list.add_argument("--include-retired", action="store_true")

    p_retire = sub.add_parser("retire", help="retire an address (carries its current principal)")
    p_retire.add_argument("address")
    return ap


def _build_stack_from_env():  # pragma: no cover — live-chain wiring, exercised by the operator, not in CI
    """The custodian inventory book + signer from env (identical to ops/bootstrap_inventory.py)."""
    from substrateinterface import Keypair, SubstrateInterface  # noqa: PLC0415

    from bootstrap.plan import default_config
    from bootstrap.stack import build_stack
    from content.store import generate_key

    channel_id = int(os.environ["MNEM_INVENTORY_CHANNEL"])
    book_ref = os.environ.get("MNEM_BOOK_REF", "INV")
    key = bytes.fromhex(os.environ["MNEM_CONTENT_KEY_HEX"]) if os.environ.get("MNEM_CONTENT_KEY_HEX") \
        else generate_key()
    op_kp = Keypair.create_from_mnemonic(os.environ["MNEM_OPERATOR_MNEMONIC"], ss58_format=42)
    si = SubstrateInterface(url=os.environ["MNEM_RPC"])
    cfg = default_config("local", storage_dir=os.environ.get("MNEM_STORE_DIR", "./inv-store"),
                         index_db_path=os.environ.get("MNEM_INDEX_DB", "./inv-index.db"),
                         inventory_channel_id=channel_id, inventory_book_uuid=book_ref)
    stack = build_stack(cfg, chain_client=si, content_key=key)
    return stack.inventory, op_kp


def main(argv=None) -> int:  # pragma: no cover — env-wired entrypoint
    args = build_parser().parse_args(argv)
    inventory, signer = _build_stack_from_env()
    return _COMMANDS[args.cmd](inventory, signer, args, committed_at=_now())


if __name__ == "__main__":
    raise SystemExit(main())
