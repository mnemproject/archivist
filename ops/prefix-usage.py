#!/usr/bin/env python3
"""Per-prefix usage monitor for the shared content bucket (content-plane-simplification.md §3 compensating
controls; §10 item 3 "per-prefix storage/request monitoring + cost alerting").

WHY: the two-bucket model pools AVAILABILITY and COST, not confidentiality (§3, review F10) — a buggy tenant
can write unbounded objects it can never delete (the custodian eats the storage bill), and a noisy neighbor's
requests are shared. This is the custodian-side control that makes that visible: list the bucket ONCE,
aggregate object count + total bytes per top-level prefix segment (depth 1 = per `<app>` or per `<book_uuid>`
under the configured prefix; depth 2 = `<app>/<book>`), print a table (or JSON), and with `--alert-gib` exit
non-zero if any prefix exceeds the threshold — cron/monitor friendly, the same 0-ok/1-alarm convention as
`ops/index-acl.py`. The lister is injected (same fake as orphan-gc), so the aggregation is unit-tested.

  table:  prefix-usage.py --store-ref gs://<bucket>
  json:   prefix-usage.py --store-ref gs://<bucket>/loops --depth 2 --json
  alert:  prefix-usage.py --store-ref gs://<bucket> --alert-gib 500   # exit 1 if any prefix > 500 GiB
"""
from __future__ import annotations

import argparse
import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)  # for the sibling _content_plane_gcs helper

from _content_plane_gcs import BlobLister, GcsBlobLister, parse_store_ref  # noqa: E402

_GIB = 1024 ** 3


def aggregate_usage(blobs, *, root_prefix: str, depth: int) -> list[dict]:
    """PURE aggregation (no GCS): fold an iterable of `BlobInfo` into per-prefix {prefix, objects, bytes},
    sorted by bytes desc. The grouping key is the first `depth` path segments AFTER `root_prefix` (so under
    a `gs://bucket/loops` store-ref, depth 1 groups by `<book_uuid>`; with no configured prefix, by `<app>`).
    An object with fewer than `depth` segments beyond the root is grouped under whatever segments it has."""
    totals: dict[str, list[int]] = {}          # prefix -> [objects, bytes]
    for info in blobs:
        rel = info.key[len(root_prefix):] if info.key.startswith(root_prefix) else info.key
        segs = rel.split("/")
        key = "/".join(segs[:depth]) if len(segs) >= depth else rel
        row = totals.setdefault(key, [0, 0])
        row[0] += 1
        row[1] += int(info.size)
    rows = [{"prefix": k, "objects": v[0], "bytes": v[1], "gib": v[1] / _GIB}
            for k, v in totals.items()]
    rows.sort(key=lambda r: r["bytes"], reverse=True)
    return rows


def _print_table(rows: list[dict], root_prefix: str) -> None:
    scope = f"gs://…/{root_prefix}" if root_prefix else "gs://…/"
    print(f"per-prefix usage under {scope}")
    print(f"{'PREFIX':<40} {'OBJECTS':>10} {'GiB':>12}")
    for r in rows:
        print(f"{r['prefix']:<40} {r['objects']:>10} {r['gib']:>12.3f}")
    total_objs = sum(r["objects"] for r in rows)
    total_gib = sum(r["gib"] for r in rows)
    print(f"{'TOTAL':<40} {total_objs:>10} {total_gib:>12.3f}")


def run(*, store_ref: str, depth: int, alert_gib: float | None, as_json: bool,
        lister: BlobLister) -> tuple[list[dict], list[str]]:
    """List once, aggregate, render, and compute alerts. Returns (rows, over_threshold_prefixes)."""
    _bucket, root_prefix = parse_store_ref(store_ref)
    rows = aggregate_usage(lister.list_blobs(root_prefix), root_prefix=root_prefix, depth=depth)
    over = [r["prefix"] for r in rows if alert_gib is not None and r["gib"] > alert_gib]
    if as_json:
        print(json.dumps({"store_ref": store_ref, "depth": depth, "alert_gib": alert_gib,
                          "prefixes": rows, "over_threshold": over}, indent=2))
    else:
        _print_table(rows, root_prefix)
        for p in over:
            print(f"ALERT: prefix '{p}' exceeds {alert_gib} GiB", file=sys.stderr)
    return rows, over


def main() -> int:
    ap = argparse.ArgumentParser(description="Per-prefix storage usage for the shared content bucket.")
    ap.add_argument("--store-ref", required=True, help="the content bucket — gs://bucket[/prefix]")
    ap.add_argument("--depth", type=int, default=1,
                    help="how many path segments (after the configured prefix) to group by; "
                         "1 = per <app>/<book_uuid>, 2 = per <app>/<book> (default 1)")
    ap.add_argument("--alert-gib", type=float, default=None,
                    help="exit 1 if any prefix's total exceeds this many GiB (cron/monitor)")
    ap.add_argument("--json", action="store_true", help="emit JSON instead of a table")
    args = ap.parse_args()

    if args.depth < 1:
        ap.error("--depth must be >= 1")
    if not args.store_ref.startswith("gs://"):
        ap.error("--store-ref must be gs://bucket[/prefix]")
    bucket, _prefix = parse_store_ref(args.store_ref)
    lister = GcsBlobLister(bucket)

    _rows, over = run(store_ref=args.store_ref, depth=args.depth, alert_gib=args.alert_gib,
                      as_json=args.json, lister=lister)
    return 1 if over else 0


if __name__ == "__main__":
    sys.exit(main())
