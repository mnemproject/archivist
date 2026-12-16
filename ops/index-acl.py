#!/usr/bin/env python3
"""Operate the index's channel-ACL projection (content-plane-simplification §5) — the operator's
break-glass + gauges CLI for the table `ops/watch-channels.py --index-db` maintains.

  status:  index-acl.py status --index-db index.db
           → the cursor, both lag gauges, heartbeat age, and the fail-closed verdict (what the index's
             GET /acl/status serves, read straight off the db — works with the index down).
  resync:  index-acl.py resync --index-db index.db --rpc wss://rpc.example.net
           → force_resync: DROP the projection (brokered authorize fails closed for the duration),
             then deterministically re-derive it from CURRENT finalized head state. Cold-start and
             break-glass (a halted cursor, a suspected corrupt table) — never scheduled.

Exit code: 0 healthy/applied, 1 fail-closed/halted — cron/monitor friendly.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
for _svc in ("mnembook", "index"):
    _p = os.path.join(_HERE, "..", "services", _svc)
    if os.path.isdir(_p) and _p not in sys.path:
        sys.path.insert(0, _p)

from index.acl_projection import AclProjectionHalted, AclProjector, AclTableView  # noqa: E402
from index.repository import SqliteRepository  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description="Inspect / force-resync the index's channel-ACL projection.")
    ap.add_argument("command", choices=("status", "resync"))
    ap.add_argument("--index-db", default=None, help="the master index's sqlite db (--backend sqlite)")
    ap.add_argument("--backend", choices=("sqlite", "datastore"), default="sqlite",
                    help="projection store to inspect/resync: sqlite (--index-db) or datastore "
                         "(the App Engine index's store — must match the index's INDEX_BACKEND)")
    ap.add_argument("--datastore-namespace", default=None,
                    help="Datastore namespace when --backend datastore (default: the default namespace)")
    ap.add_argument("--rpc", action="append", default=None,
                    help="RPC endpoint (resync only), repeatable in fallback order; "
                         "default ws://127.0.0.1:9944")
    ap.add_argument("--max-cursor-lag-blocks", type=int, default=30)
    ap.add_argument("--max-finality-lag-blocks", type=int, default=20)
    ap.add_argument("--max-heartbeat-age-seconds", type=float, default=90.0)
    args = ap.parse_args()

    if args.backend == "datastore":
        from index.datastore_repository import DatastoreRepository, GoogleDatastoreClient  # noqa: E402
        repo = DatastoreRepository(GoogleDatastoreClient(namespace=args.datastore_namespace))
    else:
        if not args.index_db:
            ap.error("--index-db is required for --backend sqlite")
        repo = SqliteRepository(args.index_db)
    view = AclTableView(repo, max_cursor_lag_blocks=args.max_cursor_lag_blocks,
                        max_finality_lag_blocks=args.max_finality_lag_blocks,
                        max_heartbeat_age_seconds=args.max_heartbeat_age_seconds)

    if args.command == "status":
        status = view.status()
        print(json.dumps(status, indent=2))
        return 0 if status["ok"] else 1

    from mnembook.client import connect  # noqa: PLC0415 — live-only (.[live] extra)
    client = connect(args.rpc or ["ws://127.0.0.1:9944"], auto_sign=True)
    projector = AclProjector(client, repo, alarm=lambda m: print(f"[index-acl] ALARM: {m}", flush=True))
    try:
        out = projector.force_resync()
    except AclProjectionHalted as e:
        print(f"[index-acl] resync HALTED: {e} — table left authoritative-empty; "
              f"brokered authorize fails closed until a clean resync", flush=True)
        return 1
    print(json.dumps({**out, "status": view.status()}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
