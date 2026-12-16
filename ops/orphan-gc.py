#!/usr/bin/env python3
"""The custodian's orphan reaper — reachability-computing GC for the shared content bucket
(content-plane-simplification.md §3, §6).

WHY this is a program and NOT a GCS lifecycle age-rule (§3, review F4): a lifecycle predicate cannot express
"reachable from the live chain root". An anchored folder object untouched for a year is age-identical to
rebase litter, and during a commit the freshly-pushed closure is by definition UNANCHORED until the CAS — so
an age rule would eventually reap live content and race in-flight commits. The custodian is the SOLE reaper:
tenants hold create+get only (no delete), so nothing else can. This program tree-walks each channel's live
root (+ the native blobs it fills + the recent commit-summary chain), and deletes only what is BOTH
unreachable AND older than a grace window that must EXCEED the maximum anchor latency including
optimistic-ACK retry horizons (§8) — never anything younger, regardless of reachability, because an in-flight
commit's freshly-pushed closure is unanchored (hence "unreachable") until the CAS lands.

THE DRIVE'S RESUMABLE SEALS NEED THE GRACE TOO. A long mnemdrive seal keeps its progress beside its draft and,
after a restart, resumes on chunks it already wrote — chunks nothing references until its commit. The drive
resumes only progress younger than `mnembyte.app.SEAL_PROGRESS_MAX_AGE` (24 hours), and the longest seal
after that is ~9 hours (1 TB), so its oldest unreferenced chunk is under ~33 hours old: keep `--grace-hours`
at 48 (the default) or more on a bucket a drive writes to.

  dry-run (default):  orphan-gc.py --store-ref gs://<bucket>/loops --rpc ws://127.0.0.1:9944 --all-channels
  one channel:        orphan-gc.py --store-ref gs://<bucket> --rpc wss://rpc.example.net --channel 7
  reap for real:      orphan-gc.py --store-ref gs://<bucket> --rpc … --channel 7 --grace-hours 72 --apply

DRY-RUN BY DEFAULT — reports the plan (per book: listed / live / orphaned / skipped-by-grace / bytes) as JSON
to stdout; deletes ONLY with --apply. Exit 0. The pure planner (`plan_book_deletions`) is separated from all
gcloud/chain wiring so the reachability decision is unit-tested with fakes (see tests/test_orphan_gc.py).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

_HERE = os.path.dirname(os.path.abspath(__file__))
for _svc in ("mnembook", "content"):
    _p = os.path.join(_HERE, "..", "services", _svc)
    if os.path.isdir(_p) and _p not in sys.path:
        sys.path.insert(0, _p)

sys.path.insert(0, _HERE)  # for the sibling _content_plane_gcs helper

from _content_plane_gcs import (BlobLister, GcsBlobLister, key_to_kuri,  # noqa: E402
                                parse_store_ref, store_for_book)


# ---- the PURE planner (no GCS, no chain) — the reachability decision, unit-tested with fakes ---------------

@dataclass(frozen=True)
class BookPlan:
    """The reaper's decision for ONE book's physical prefix. `orphan_keys` is what --apply would delete."""

    listed: int = 0
    live: int = 0
    orphaned: int = 0
    skipped_by_grace: int = 0
    bytes_reclaimable: int = 0
    orphan_keys: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {"listed": self.listed, "live": self.live, "orphaned": self.orphaned,
                "skipped_by_grace": self.skipped_by_grace, "bytes_reclaimable": self.bytes_reclaimable,
                "orphan_keys": list(self.orphan_keys)}


def plan_book_deletions(candidates, live_set, *, book_prefix: str, now: datetime,
                        grace: timedelta) -> BookPlan:
    """Decide, PURELY, which of a book's listed objects to reap.

    `candidates`: an iterable of `BlobInfo` (key, size, updated) — every object under `<prefix><book>/`.
    `live_set`:   the set of kuris reachable from the live root + native blobs + the commit-summary chain.
    A candidate is an ORPHAN iff its key maps to a kuri NOT in `live_set`. It is DELETED iff it is an
    orphan AND `now - updated >= grace`. An orphan younger than the grace window is SKIPPED (an in-flight
    commit's just-pushed, not-yet-anchored closure — §3: never delete anything younger regardless of
    reachability). A key that doesn't map to a kuri (foreign/stray) is counted listed but never reaped.
    """
    listed = live = orphaned = skipped = reclaim = 0
    to_delete: list[str] = []
    for info in candidates:
        listed += 1
        kuri = key_to_kuri(info.key, book_prefix)
        if kuri is not None and kuri in live_set:
            live += 1
            continue
        if kuri is None:
            # unmappable key: not a content-addressed object of this book — never reaped by this reaper.
            continue
        orphaned += 1
        if now - info.updated >= grace:
            to_delete.append(info.key)
            reclaim += info.size
        else:
            skipped += 1                      # too young: unanchored-in-flight, not litter (§3)
    return BookPlan(listed=listed, live=live, orphaned=orphaned, skipped_by_grace=skipped,
                    bytes_reclaimable=reclaim, orphan_keys=to_delete)


# ---- live-set computation (real tree_closure + native blobs + commit-summary chain) -----------------------

def compute_live_set(store, root: str | None, *, book_uuid: str, commit_head: str | None,
                     walk_commit_chain=None, tree_closure=None) -> set[str]:
    """The LIVE SET for one book: `tree_closure(store, root, home_book_uuid=book, _blobs=blobs)` UNION the
    native `_blobs` it fills (the sealed media the leaves point at — the 530MB→23KB trap, replicate.py)
    UNION every commit-summary kuri on the channel's commit chain (walk from `commit_head` via
    `previous_commit_kuri`; the chain must never attest a commit the store can't hold — history stays
    walkable, §6). `walk_commit_chain`/`tree_closure` are injectable so a test can stub them; production
    passes the real `content.replicate.tree_closure` and `content.commit.walk_commit_chain`."""
    live: set[str] = set()
    if root:
        blobs: set[str] = set()
        live |= tree_closure(store, root, home_book_uuid=book_uuid, _blobs=blobs)
        live |= blobs
    if commit_head:
        for commit_kuri, _commit in walk_commit_chain(store, commit_head):
            live.add(commit_kuri)
    return live


# ---- the wiring: iterate channels, build stores, plan, (optionally) delete --------------------------------

def _store_for(store_ref: str, book_uuid: str):
    """The canonical per-book store — ONE copy of the physical layout (`_content_plane_gcs.
    store_for_book`), so the reaper's live-set walk can never drift from the layout the runtime wrote
    (a drift here reads as an empty tree ⇒ everything looks orphaned ⇒ a data-deletion hazard)."""
    return store_for_book(store_ref, book_uuid)


def run(*, store_ref: str, rpc_urls, channels, all_channels: bool, grace: timedelta,
        apply: bool, lister: BlobLister, book_client, now: datetime | None = None) -> dict:
    """Orchestrate the reaper across channels. Returns the JSON-able report. `lister`/`book_client` are
    injected so the whole run is testable end-to-end with fakes; production wires `GcsBlobLister` + a live
    `MnembookClient`."""
    from content.commit import walk_commit_chain
    from content.replicate import tree_closure

    now = now or datetime.now(timezone.utc)
    _bucket, root_prefix = parse_store_ref(store_ref) if store_ref.startswith("gs://") else ("", "")

    if all_channels:
        # enumerate from the CHAIN (channel ids are sequential from 1) — never a silent [] fallback:
        # a reaper that quietly resolves zero channels prints a false all-clear (the ingest-drain
        # false-all-clear class), so an empty enumeration is an ERROR the caller must see.
        chan_ids = list(range(1, int(book_client.total_channels()) + 1))
        if not chan_ids:
            raise RuntimeError("--all-channels resolved ZERO channels from the chain — wrong RPC / "
                               "unsynced node? Refusing to print a false all-clear.")
    else:
        chan_ids = list(channels)

    report: dict = {"store_ref": store_ref, "grace_hours": grace.total_seconds() / 3600.0,
                    "apply": apply, "books": {}, "skipped_channels": {}}
    total_deleted = 0
    for channel_id in chan_ids:
        book_uuid = book_client.book_uuid_of(int(channel_id))
        root = book_client.channel_custodian_metadata(int(channel_id))
        if not book_uuid or not root:
            report["skipped_channels"][str(channel_id)] = (
                "no bound book" if not book_uuid else "no anchored root")
            continue
        commit_head = book_client.channel_commit_head(int(channel_id))
        store = _store_for(store_ref, book_uuid)
        live = compute_live_set(store, root, book_uuid=book_uuid, commit_head=commit_head,
                                walk_commit_chain=walk_commit_chain, tree_closure=tree_closure)
        book_prefix = f"{root_prefix}{book_uuid}/"
        candidates = list(lister.list_blobs(book_prefix))
        plan = plan_book_deletions(candidates, live, book_prefix=book_prefix, now=now, grace=grace)

        deleted = 0
        if apply and plan.orphan_keys:
            for key in plan.orphan_keys:
                lister.delete_blob(key)
                deleted += 1
        total_deleted += deleted
        entry = plan.as_dict()
        entry["channel"] = int(channel_id)
        entry["deleted"] = deleted
        if not apply:
            entry.pop("orphan_keys", None)     # in dry-run the plan is a count; keys are noise on stdout
        report["books"][book_uuid] = entry
    report["total_deleted"] = total_deleted
    return report


def main() -> int:
    ap = argparse.ArgumentParser(description="Custodian orphan GC — reachability-computing, dry-run by default.")
    ap.add_argument("--store-ref", required=True,
                    help="the content bucket — gs://bucket[/prefix] (a local dir also works for testing)")
    ap.add_argument("--rpc", action="append", default=None,
                    help="RPC endpoint, repeatable in fallback order; default ws://127.0.0.1:9944")
    ap.add_argument("--channel", action="append", type=int, default=None,
                    help="a channel to GC (repeatable); or use --all-channels")
    ap.add_argument("--all-channels", action="store_true",
                    help="GC every channel the client is watching (needs a client that enumerates them)")
    ap.add_argument("--grace-hours", type=float, default=48.0,
                    help="never delete an unreachable object younger than this — MUST exceed the max anchor "
                         "latency incl. optimistic-ACK retry horizons (§3/§8); default 48h")
    ap.add_argument("--apply", action="store_true",
                    help="actually delete the planned orphans (default: dry-run, delete nothing)")
    args = ap.parse_args()

    if not args.channel and not args.all_channels:
        ap.error("pass --channel N (repeatable) or --all-channels")

    if not args.store_ref.startswith("gs://"):
        ap.error("--store-ref must be gs://bucket[/prefix] for a real run")
    bucket, _prefix = parse_store_ref(args.store_ref)
    lister = GcsBlobLister(bucket)

    from mnembook.client import connect  # noqa: PLC0415 — live-only (.[live] extra)
    book_client = connect(args.rpc or ["ws://127.0.0.1:9944"])

    report = run(store_ref=args.store_ref, rpc_urls=args.rpc, channels=args.channel or [],
                 all_channels=args.all_channels, grace=timedelta(hours=args.grace_hours),
                 apply=args.apply, lister=lister, book_client=book_client)
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
