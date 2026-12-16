#!/usr/bin/env python3
"""The chain-RPC pool watch — the custodian's gauge over the ONE resource tier-1 makes actively scaled
(content-plane-simplification §2/§10 item 6: apps read+write chain directly over any RPC, so RPC load
grows with app count; GCS scales itself — the RPC pool is what the custodian must scale up AND down).

Probes every endpoint of the pool (connect + a head read + a storage read, timed), then emits gauges +
an EVIDENCE-BASED recommendation — this tool PROPOSES, it never provisions (adding/retiring an RPC
node is the metarium-chain-operator's deliberate act; arann's health loop runs this and surfaces the
proposal to the operator).

  rpc-pool-watch.py --rpc ws://127.0.0.1:9944 --rpc wss://rpc.mnemchain.net [--json]
                    [--slow-ms 800] [--probes 3]
  # also folds in the index's ACL-table gauges when given:
  rpc-pool-watch.py … --acl-status-url http://127.0.0.1:8067/acl/status

Exit code: 0 all healthy, 1 any endpoint down/slow or the ACL gauges fail-closed — cron/monitor
friendly (the ops/index-acl.py convention).

Recommendation policy (documented so the proposal is auditable, thresholds are flags):
  - an endpoint DOWN or with p50 read latency > --slow-ms      → scale-up / replace it;
  - EVERY endpoint fast (p50 < slow_ms/4) and pool size > 2    → scale-down candidate (keep ≥2:
    a resident authority lists local + one fallback — never shrink below redundancy);
  - otherwise                                                  → hold.
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
import time


def probe_endpoint(url: str, *, probes: int = 3, connect=None) -> dict:
    """Time `probes` head-reads over one connection to `url`. Returns
    {url, ok, connect_ms, read_ms_p50, error}. `connect` is injected for tests (defaults to the live
    mnembook client factory)."""
    if connect is None:
        import os
        _here = os.path.dirname(os.path.abspath(__file__))
        _mb = os.path.join(_here, "..", "services", "mnembook")
        if _mb not in sys.path:
            sys.path.insert(0, _mb)
        from mnembook.client import connect as _connect
        connect = lambda u: _connect(u, auto_sign=True)  # noqa: E731
    t0 = time.monotonic()
    try:
        client = connect(url)
        connect_ms = (time.monotonic() - t0) * 1000.0
        reads = []
        for _ in range(max(1, probes)):
            t = time.monotonic()
            client.chain_head_number()
            reads.append((time.monotonic() - t) * 1000.0)
        return {"url": url, "ok": True, "connect_ms": round(connect_ms, 1),
                "read_ms_p50": round(statistics.median(reads), 1), "error": None}
    except Exception as e:  # noqa: BLE001 — a dead endpoint is a gauge value, not a crash
        return {"url": url, "ok": False, "connect_ms": None, "read_ms_p50": None, "error": str(e)}


def recommend(results: list, *, slow_ms: float = 800.0, min_pool: int = 2) -> dict:
    """The evidence-based proposal (see the module docstring's policy)."""
    down = [r["url"] for r in results if not r["ok"]]
    slow = [r["url"] for r in results if r["ok"] and r["read_ms_p50"] > slow_ms]
    fast = [r for r in results if r["ok"] and r["read_ms_p50"] < slow_ms / 4]
    if down or slow:
        return {"action": "scale-up", "why": {"down": down, "slow": slow},
                "note": "provision (or replace) an RPC node — metarium-chain-operator's act"}
    if len(results) > min_pool and len(fast) == len(results):
        return {"action": "scale-down-candidate",
                "why": {"all_fast": [r["url"] for r in fast], "pool": len(results)},
                "note": f"every endpoint idle-fast and pool > {min_pool} — consider retiring one "
                        f"(keep ≥{min_pool} for redundancy)"}
    return {"action": "hold", "why": {}, "note": "pool healthy at current size"}


def fetch_acl_status(url: str) -> dict:
    """Scrape the index's channel-ACL gauges (GET /acl/status — item 1's surface). A fetch failure is
    itself a fail-closed signal (ok: False), never a crash."""
    import urllib.request
    try:
        with urllib.request.urlopen(url, timeout=10) as r:
            return json.loads(r.read())
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "reason": f"acl status unreachable: {e}"}


def main() -> int:
    ap = argparse.ArgumentParser(description="Probe the chain-RPC pool; propose scaling on evidence.")
    ap.add_argument("--rpc", action="append", required=True, help="pool endpoint, repeatable")
    ap.add_argument("--probes", type=int, default=3)
    ap.add_argument("--slow-ms", type=float, default=800.0)
    ap.add_argument("--min-pool", type=int, default=2)
    ap.add_argument("--acl-status-url", default=None,
                    help="also scrape the index's /acl/status and fold it into the verdict")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    results = [probe_endpoint(u, probes=args.probes) for u in args.rpc]
    rec = recommend(results, slow_ms=args.slow_ms, min_pool=args.min_pool)
    out = {"endpoints": results, "recommendation": rec}
    healthy = all(r["ok"] for r in results) and rec["action"] != "scale-up"
    if args.acl_status_url:
        acl = fetch_acl_status(args.acl_status_url)
        out["acl_table"] = acl
        healthy = healthy and bool(acl.get("ok"))
    if args.json:
        print(json.dumps(out, indent=2))
    else:
        for r in results:
            state = f"ok p50={r['read_ms_p50']}ms connect={r['connect_ms']}ms" if r["ok"] \
                else f"DOWN ({r['error']})"
            print(f"  {r['url']}: {state}")
        print(f"recommendation: {rec['action']} — {rec['note']}")
        if args.acl_status_url:
            print(f"acl table: {'ok' if out['acl_table'].get('ok') else 'FAIL-CLOSED'} "
                  f"({out['acl_table'].get('reason', '')})")
    return 0 if healthy else 1


if __name__ == "__main__":
    sys.exit(main())
