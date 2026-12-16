#!/usr/bin/env python3
"""Assert the custodian-scoped-completeness invariant for a master index.

THE INVARIANT (content-plane doctrine): EVERY channel whose on-chain custodian is one of *ours* must be
watched and projected-on-change by at least one index — not "every channel on the chain" (wrong on a
shared multi-custodian chain), and not a hand-curated subset (that's how a book silently falls out of the
index and an app degrades to a full chain rebuild per read — the loops 2026-07-13 incident).

The deployed watcher (ops/watch-channels.py `--custodian <ss58>`) already enforces this at write time:
its scope reads `Channels[cid].custodian` on-chain, so a new channel under the custodian is auto-covered.
This script is the READ-SIDE proof, and the thing that catches a genuine gap PROACTIVELY: the existing
integrity alarm only fires on refresh FAILURES, so it cannot see a channel that is simply out of the
watcher's scope (no refresh is ever attempted → no failure recorded). A completeness cross-check can.

For every channel whose custodian ∈ --custodian set:
  - anchored root is None  → SKIP (empty channel; nothing to project; correct to be absent)
  - index root == chain anchored root → OK
  - index 404 / mismatch   → GAP (fail)

IMPORTANT: the index projects the channel's ANCHORED root (state_finalized.root), NOT the latest
commit_kuri (which runs ahead between checkpoints under Minimal policy). We compare against the anchored
root on purpose.

Public reads only (chain RPC + index HTTP) — no keys, safe to run anywhere / on a cron. Exits non-zero if
any custodian channel with content is missing or stale in the index.

  ops/verify-index-completeness.py --index https://index.mnem.com --rpc ws://10.0.0.6:9944 \
      --custodian 5FpQgMWzPjjbijae7QDNHxjQoLpGDY6naWXQvrPke4tNuKBx \
      --custodian 5DhiQjDRRJzhdHafjtZTZe5ekTootupNqLYaGCbmDTRzVDsu
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _s in ("mnembook",):
    sys.path.insert(0, os.path.join(_REPO, "services", _s))


def _index_root(index: str, book_uuid: str, timeout: float) -> tuple[str | None, str]:
    """Return (root_kuri_or_None, status) for the index's view of a book. status ∈ {ok,404,ERR:*}."""
    try:
        with urllib.request.urlopen(f"{index}/books/{book_uuid}/root_kuri", timeout=timeout) as r:
            return json.load(r).get("root_kuri"), "ok"
    except urllib.error.HTTPError as e:
        return None, f"HTTP{e.code}"
    except Exception as e:  # noqa: BLE001 — a probe failure is a gap we want to surface, not raise
        return None, f"ERR:{type(e).__name__}"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--index", required=True, help="master index origin, e.g. https://index.mnem.com")
    ap.add_argument("--rpc", default=os.environ.get("MNEM_RPC", "ws://127.0.0.1:9944"),
                    help="chain RPC ws url (default $MNEM_RPC or ws://127.0.0.1:9944)")
    ap.add_argument("--custodian", action="append", default=[], metavar="SS58",
                    help="custodian ss58 to hold to the invariant (repeatable). If omitted, ALL "
                         "channels are checked — only correct on a single-custodian chain.")
    ap.add_argument("--timeout", type=float, default=15.0, help="per-book index HTTP timeout (s)")
    ap.add_argument("--quiet", action="store_true", help="print only gaps + the final verdict")
    args = ap.parse_args(argv)

    from mnembook.client import connect

    mb = connect(args.rpc, auto_sign=False)   # read-only; auto_sign off = never sign anything
    scope = set(args.custodian)
    snap = mb.channel_roots_snapshot()         # {channel_id: {"root": kuri|None, "custodian": ss58}}

    gaps, checked, skipped = [], 0, 0
    if not args.quiet:
        print(f"{'ch':>3}  {'custodian':10}  {'chain anchored root':24}  {'index root':24}  verdict")
    for cid in sorted(snap):
        row = snap[cid] or {}
        cu, root = row.get("custodian"), row.get("root")
        if scope and cu not in scope:
            continue
        uuid = mb.book_uuid_of(cid)
        if root is None:
            skipped += 1
            if not args.quiet:
                print(f"{cid:>3}  {str(cu)[:10]:10}  {'(empty / no root)':24}  {'-':24}  SKIP")
            continue
        checked += 1
        ir, status = _index_root(args.index, uuid, args.timeout)
        ok = (status == "ok" and ir == root)
        if not ok:
            gaps.append((cid, uuid, root, ir if ir else status))
        if not args.quiet:
            shown = (ir[8:32] if ir and ir.startswith("blake3") else (ir or status))
            print(f"{cid:>3}  {str(cu)[:10]:10}  {root[8:32]:24}  {shown:24}  {'OK' if ok else 'GAP'}")

    scope_desc = ", ".join(sorted(scope)) if scope else "ALL custodians (unscoped)"
    print()
    if gaps:
        print(f"INCOMPLETE — {len(gaps)} custodian channel(s) missing/stale in the index (scope: {scope_desc}):")
        for cid, uuid, root, got in gaps:
            print(f"  ch{cid} {uuid}: chain={root} index={got}")
        print(f"\n{checked - len(gaps)}/{checked} OK, {skipped} empty. Remediate: ops/sync-index-projection.py "
              "push --index <index> --book-uuid <uuid> --channel <cid>  (and check the watcher scope covers it).")
        return 1
    print(f"COMPLETE — every non-empty custodian channel is projected + fresh in the index "
          f"({checked} checked, {skipped} empty; scope: {scope_desc}).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
