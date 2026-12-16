#!/usr/bin/env python3
"""The onboarding step of the custodian's intelligence loop — drain the PUBLIC intake, present joiners.

Runs every ~30 min alongside the ch4 request loop (docs/onboarding-plan.md). Per cycle:

  1. PULL the deployment's pending Packet 1s from the intake (`IntakeClient.list_pending`, capability-gated).
  2. VERIFY each packet's self-signature on the trusted side (sr25519) — the intake's word is never
     load-bearing. Tampered/forged packets partition out.
  3. PRESENT the verified joiners for the operator's admit decision. Admitting a new principal is a
     human/intelligence call (no decision_policy for onboarding) — this NEVER auto-admits.
  4. On the operator's yes, seating is the EXISTING `ops/join-accept.py` flow (sudo scribe-add + the
     custodian creating the principal book + the bootstrap seal — each an approved extrinsic), then post
     the accepted join_response back with `IntakeClient.respond`.

This CLI does the safe, non-chain parts: pull, verify, present, and (opt-in) post a rejection for a
tampered packet. It contacts NO chain and signs NO extrinsic. Seating stays operator-driven.

  INTAKE_URL=https://intake…  INTAKE_CUSTODIAN_TOKEN=…  ops/onboarding.py pending  --deployment <name>
  INTAKE_URL=…  INTAKE_CUSTODIAN_TOKEN=…  ops/onboarding.py reject-unverified --deployment <name>
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, timezone

_OPS = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_OPS)
for _s in ("content", "intake"):
    sys.path.insert(0, os.path.join(_ROOT, "services", _s))


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sr25519_verify(address: str, msg: bytes, sig: str) -> bool:
    from substrateinterface import Keypair  # live-only
    try:
        return Keypair(ss58_address=address).verify(msg, bytes.fromhex(sig.removeprefix("0x")))
    except Exception:
        return False


def _client():
    from intake.client import IntakeClient
    url = os.environ["INTAKE_URL"]
    token = os.environ["INTAKE_CUSTODIAN_TOKEN"]
    return IntakeClient(url, token)


def _triage(deployment: str):
    from intake.onboarding import triage
    pending = _client().list_pending(deployment)
    return pending, triage(pending, verify=_sr25519_verify)


def cmd_pending(args) -> int:
    pending, t = _triage(args.deployment)
    print(f"# {len(pending)} pending · {len(t['verified'])} verified · {len(t['unverified'])} unverified\n")
    for r in t["verified"]:
        prof = r.get("profile") or {}
        who = prof.get("full_name") or prof.get("email") or "—"
        print(f"✓ VERIFIED  {r['address']}  ({who}; role={prof.get('role','—')}, org={prof.get('organization','—')})")
        print(f"            enc_key={r['enc_key'][:16]}…  uuid={r['uuid']}  at={r.get('created_at')}")
    for r in t["unverified"]:
        print(f"✗ UNVERIFIED {r.get('address')}  uuid={r.get('uuid')} — self-signature FAILED (tampered/forged); do NOT seat")
    if t["verified"]:
        print("\nTo admit a verified joiner (each an approved extrinsic), run the existing accept flow:")
        print("  DEP=~/.mnem-archivist/<name> ops/join-accept.py --packet <their Packet 1> --rpc <wss> \\")
        print("      --genesis 0x… --media <https> --books <chans>   # then post the accepted response back")
    return 0


def cmd_reject_unverified(args) -> int:
    """Post a hard-reject join_response for every tampered/forged packet (no chain — just a status the
    joiner's poll will see). Verified packets are untouched (they await the operator's admit decision)."""
    from intake.onboarding import rejection_response
    client = _client()
    _pending, t = _triage(args.deployment)
    n = 0
    for r in t["unverified"]:
        resp = rejection_response(r, "self-signature did not verify (tampered or forged packet)", now=_now())
        client.respond(args.deployment, resp)
        print(f"rejected {r.get('uuid')} ({r.get('address')})")
        n += 1
    print(f"# rejected {n} unverified packet(s)")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Onboarding intake drain (the intelligence loop's Packet-1 step).")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, fn, help_ in (("pending", cmd_pending, "pull + verify + present pending joiners"),
                            ("reject-unverified", cmd_reject_unverified, "post rejections for tampered packets")):
        p = sub.add_parser(name, help=help_)
        p.add_argument("--deployment", required=True)
        p.set_defaults(fn=fn)
    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
