#!/usr/bin/env python3
"""Reconcile the inventory book against the ACTUAL cloud footprint — the commission/decommission/recurring eval.

The census's "accounted" verdict only checks the live facts you hand it; it never queries the cloud. This tool
does: it ENUMERATES the deployment's real footprint from the provider (read-only `list` calls, bounded by the
isolation project/account — the whole point of one-project-per-chain is that the project IS the boundary, so
listing it ≈ the full footprint) and diffs it against the book via `physical.footprint.reconcile_footprint`.
It flags **live-but-unfiled** resources (the gap that orphans infra on teardown) and **stale** records.

RUN IT: after COMMISSIONING cloud infra (did you file what you just created?), before DECOMMISSIONING (know
the full footprint so you don't orphan a bucket / IP / key — and prefer deleting the whole isolation boundary,
which catches everything regardless of the book), and on a RECURRING cadence in Maintain. Read-only — it lists
+ reports; FILING a gap is a signed extrinsic (the operator's decision), never done here.

  # discover + reconcile (GCP):
  MNEM_RPC=… MNEM_INVENTORY_CHANNEL=… MNEM_CONTENT_KEY_HEX=… \
    ops/cloud-footprint.py --provider gcp --project <isolation-project-id>
  # or reconcile a footprint you already listed (offline / other provider): --footprint footprint.json
  # run with a venv that has the content deps, e.g. services/bootstrap/.venv/bin/python

Honest limits: it enumerates cloud-API-visible resources (buckets, reserved IPs, instances, disks, service
accounts, firewall rules, Cloud Run services, App Engine services — NOT Cloud DNS zones, which are
not probed: this estate's domains live in Cloudflare, so the API is disabled and probing it made the
audit un-openable). Secrets created ON a host (a node key, a TLS privkey, the index↔media
capability key) are NOT provider-listable — those rely on the commission-time filing discipline (file every
key as a `credential` when you mint it). The reconcile still catches them if they were listed into --footprint.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _s in ("physical", "content", "bootstrap", "mnembook", "index"):
    sys.path.insert(0, os.path.join(_REPO, "services", _s))

# ---- the mechanics this script DRIVES, imported rather than defined -----------------------------------
#
# Discovery (`discover_gcp` / `normalize_gcp` / `appengine_app_absent`) and the book-side loaders
# (`book_records` / `scope_records_to_project` / `dedup_records`) used to be DEFINED here. They moved into
# the `physical` package when the custodian toolbox gained the ability to run this same audit live
# (`custodian_toolbox.tools.audit`): `ops/` has no `__init__.py` and is never staged into a deployed image,
# so the toolbox could not have imported them from here — it would have had to carry a COPY, and two copies
# of "what did the audit see" drift silently and disagree about what is filed. They are imported back under
# their original names, so this script reads exactly as it did and there is ONE derivation.
from physical.footprint import (book_records, coverage_gaps, reconcile_footprint,  # noqa: E402
                                scope_records_to_project)
from physical.footprint import dedup_records as _dedup  # noqa: E402
from physical.gcp_discovery import appengine_app_absent, discover_gcp, normalize_gcp  # noqa: E402,F401

# physical.externally_managed.EXTERNALLY_MANAGED_YTYPE, re-exported because this script's own tests pin it
# (the scoper's mark exemption is the behaviour it names). The by-VALUE mirror it used to hold went away
# with `scope_records_to_project` — `physical.footprint` imports the constant directly.
from physical.externally_managed import EXTERNALLY_MANAGED_YTYPE as _EXTERNALLY_MANAGED_YTYPE  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Reconcile the inventory book against the actual cloud footprint.")
    ap.add_argument("--provider", choices=("gcp",), default="gcp", help="cloud provider (gcp today)")
    ap.add_argument("--project", default=None, help="the deployment's ISOLATION project id (the footprint boundary)")
    ap.add_argument("--footprint", default=None,
                    help="a pre-listed footprint JSON (`[{kind,id}]`) — use instead of live discovery")
    args = ap.parse_args(argv)

    errors: list = []
    if args.footprint:
        discovered = json.load(open(os.path.expanduser(args.footprint)))
    elif args.provider == "gcp":
        if not args.project:
            ap.error("--project (the isolation project id) is required for live GCP discovery")
        discovered, errors = discover_gcp(args.project)
    else:
        ap.error(f"provider {args.provider} not supported")

    # A FAILED discovery must NOT be read as a clean reconcile — surface it loudly and refuse the verdict.
    if errors:
        print("⚠️  DISCOVERY INCOMPLETE — the reconcile is NOT authoritative. These resource types could not "
              "be listed (auth / disabled API / permission / project?):", file=sys.stderr)
        for kind, reason in errors:
            print(f"   - {kind}: {reason}", file=sys.stderr)
        print("Fix the listing (gcloud auth · enable the API · correct --project) and re-run — an empty-because-"
              "failed discovery must never pass as 'reconciled'.", file=sys.stderr)
        return 2

    records, out_of_scope = scope_records_to_project(_load_book_records_from_env(), args.project)
    if out_of_scope:
        print(f"# {len(out_of_scope)} book record(s) name a different project and are OUT OF SCOPE for "
              f"this run (not drift — re-run with their --project to audit them): "
              + ", ".join(sorted({str(r.get('project')) for r in out_of_scope})), file=sys.stderr)
    # `--project` is the audited scope, and it is what an `externally_managed` mark's own scope is checked
    # against: a mark is scoped to ONE project, so without this the reconcile cannot CONFIRM any mark's
    # scope and applies none of them (reporting each as unconfirmed rather than quietly honouring it). That
    # is the intended behaviour on the `--footprint` path when no project is named — an unknown scope is
    # not an all-clear.
    report = reconcile_footprint(discovered, records, project=args.project, provider=args.provider)

    # The reconcile runs the guard itself and carries the result (see `coverage_gaps` above), so the
    # verdict LINE names the gap and this block is the actionable detail rather than the only place the
    # run's authority is refused.
    gaps = report.coverage_gaps
    if gaps:
        # The book-side mirror of DISCOVERY INCOMPLETE. Zero records of a class the discovery can see is
        # almost never the real finding "all of these are unfiled" — it is the audit being blind to that
        # class (a loader that skips the folder, an unreadable subtree, the wrong book). The unfiled list
        # is still PRINTED below (suppressing it would hide a real gap if this one time it IS real), but
        # it is not a verdict, and the run does not get to exit 0/1 as though it were.
        print("⚠️  COVERAGE GAP — the reconcile is NOT authoritative for these resource classes. The "
              "discovery found live resources of a class for which the book side loaded ZERO records:",
              file=sys.stderr)
        for g in gaps:
            print(f"   - {g['label']}: {g['n_discovered']} discovered ({', '.join(g['kinds'])}), "
                  f"0 records loaded", file=sys.stderr)
        print("Treat these as UNKNOWN, not as unfiled. Zero records of a whole class usually means the "
              "audit cannot SEE the class (loader / book coordinates / read permission) — confirm the "
              "book really holds no such record before filing anything.", file=sys.stderr)

    print(f"# discovered {len(discovered)} live resources; book has {len(records)} infra records",
          file=sys.stderr)
    # ONE verdict line, from the report's own derivation. It used to be prefixed here with a hand-written
    # "NOT AUTHORITATIVE (coverage gap …)" because the report could not know about the gap; now it does,
    # and the prefix would restate what the line already says.
    print(report.summary())
    if not discovered:
        print("note: 0 live resources discovered — if you expected infra in this project, double-check the "
              "project id + gcloud auth before trusting this 'reconciled'.", file=sys.stderr)
    if report.unfiled:
        print("\n⚠️  FILE these before calling the inventory done (each is live but absent from the book):"
              if not gaps else
              "\n⚠️  Live and unmatched — but a COVERAGE GAP is open, so any entry in a gapped class is "
              "UNKNOWN, not established-unfiled. Do NOT file from this list until the gap is closed:",
              file=sys.stderr)
        for u in report.unfiled:
            print(f"   - {u['kind']} `{u['id']}` → a {u['folder']} record (put its canonical id in the record)",
                  file=sys.stderr)
    if report.expired_marks or report.inapplicable_marks or report.unmatched_marks:
        # A lapsed disposition is NOT the same finding as a never-examined resource, and the operator can
        # only tell them apart if the run says so. Silence here would re-raise the finding with no hint
        # that their own earlier decision is the thing that expired.
        print("\n⏳ external marks that did NOT explain their resource (an UNFILED resource above, or — "
              "for the last group — a mark pointing at nothing that was discovered):", file=sys.stderr)
        for e in (*report.expired_marks, *report.inapplicable_marks, *report.unmatched_marks):
            print(f"   - {e['kind']} `{e['id']}`: {e['why']}", file=sys.stderr)
    if report.externally_managed:
        print(f"\n🤝 {len(report.externally_managed)} resource(s) accounted for as EXTERNALLY MANAGED "
              f"(a recorded claim that somebody else runs them — not filed, and not a gap):", file=sys.stderr)
        for e in report.externally_managed:
            m = e["mark"]
            print(f"   - {e['kind']} `{e['id']}` — {m.get('reason')} (marked by {m.get('marked_by')} "
                  f"at {m.get('marked_at')}"
                  + (f", expires {m['expires_at']}" if m.get("expires_at") else ", NO expiry set")
                  + ")", file=sys.stderr)
    if report.retired_but_live:
        # The #437-review bucket. This one is MONEY, not bookkeeping: the book says the resource is gone, so
        # nothing and nobody is watching it, and it is still billing. Almost always a teardown that did not
        # finish — re-run the decommission rather than editing the record to match.
        print("\n🔥 RETIRED-BUT-LIVE — the book says these are gone; they are up and billing. Finish the "
              "teardown (do NOT just re-file the record):", file=sys.stderr)
        for z in report.retired_but_live:
            rec = z["record"]
            print(f"   - {rec.get('name') or rec.get('uuid')} (status={rec.get('status')!r}, "
                  f"project={rec.get('project') or '<not on the record>'}) still live as: "
                  f"{', '.join(sorted(z['ids']))}", file=sys.stderr)
    if gaps:
        return 2   # same class of answer as DISCOVERY INCOMPLETE: no verdict, not a pass and not a finding
    return 0 if report.ok else 1


def _load_book_records_from_env() -> list:  # pragma: no cover — live-chain wiring (read-only; no signing)
    """The book's infra records (a flat list of yObjs) from a READ-ONLY stack. Mirrors build-panel's env."""
    from substrateinterface import SubstrateInterface

    from bootstrap.plan import default_config
    from bootstrap.stack import build_stack

    rpc = os.environ["MNEM_RPC"]
    channel_id = int(os.environ["MNEM_INVENTORY_CHANNEL"])
    key = bytes.fromhex(os.environ["MNEM_CONTENT_KEY_HEX"])
    cfg = default_config("local", storage_dir=os.environ.get("MNEM_STORE_DIR", "./store"),
                         index_db_path=os.environ.get("MNEM_INDEX_DB", "./index.db"),
                         inventory_channel_id=channel_id,
                         inventory_book_uuid=os.environ.get("MNEM_BOOK_REF", "INV"))
    inv = build_stack(cfg, chain_client=SubstrateInterface(url=rpc), content_key=key).inventory
    # `book_records` freshens the book itself now. The `inv._ensure_current()` that used to sit on this
    # line was the loader's PRECONDITION, and keeping it at the call site is what let the toolbox inherit
    # the loader without it — an empty asset map reads as "nothing is filed", which is a definite negative
    # over an unknown. It moved INTO `book_records`; a second call here would only hide that it did.
    return book_records(inv)


if __name__ == "__main__":
    raise SystemExit(main())
