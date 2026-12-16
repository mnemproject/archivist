#!/usr/bin/env python3
"""MOVE a custodian's surviving pre-shard FLAT record leaves into their uuid-SHARDED homes — VIA KILAI.

The sibling of `ops/migrate-book-registrations.py`, one folder class over. That script migrates
`book_registrations/<reg_uuid>.yobj` into the project-GROUPED layout; this one migrates every OTHER
uuid-sharded record folder (`SHARDED_RECORD_FOLDERS` — projects, applications, domain_mappings, …) from
`<folder>/<uuid>.yobj` to `<folder>/<aa>/<bb>/<uuid>.yobj`.

WHY IT EXISTS. `sweep_flat_record_leaves` retires a flat leaf only when a sharded twin already shadows
it, and KEEPS one that has no twin — retiring that would drop the record. Correct for a sweep, and
exactly why the readers carry a flat fallback forever. That fallback is not free: it is why a ledger read
had to consider the whole folder rather than the one deterministic path a uuid names. Live mnembyte holds
exactly one such leaf — `projects/3c1cfc61-….yobj`, the `mnembyte` project — and it is the last thing
standing between `_split_leaves_by_layout` and a plain grouped read.

WHY KILAI AND NOT THE IN-BOOK METHOD. `PrincipalBook.migrate_flat_record_leaves` re-files each record
through `_file_sharded_record`, which is the DIRECT node-attached path. It is the right shape for a local
or offline book and it is what the tests exercise, but it is the wrong shape for a live cloud tenant, for
the three reasons `migrate-book-registrations.py` sets out at length: `TreeBook.file` defaults
`file_arikuri=True` so it submits ONE extrinsic per record; each `file()` re-cascades the whole tree
(O(N²) hashing); and on a `Minimal` (commit+root-only) channel a standalone `add_arikuri` is REJECTED at
dispatch, so that path cannot run there at all. `KilaiLocal.stage` archives with NO chain call, and one
`push_shallow` is a single `cascade_delta` + one custodian-metadata call with no riders.

THE FLAT TWIN IS RETIRED, and that is the difference from the book_registrations migration, which
deliberately LEAVES its flat leaves in place. Here the whole point is to let the flat fallback go, and a
flat leaf left behind is one the reader must keep considering — worse, `_dedup_records` would let the
stale twin outvote nothing but would still be read. `stage_delete` retires it (tree membership only: the
sealed bytes and every prior anchored root still reach the leaf — deleting content is deaccession, a
separate deliberate act), in the SAME push, so the two land in one commit.

RE-FILING IS A WRITE, NOT A BYTE MOVE. The record is validated against the BOOK'S OWN type registry and
`ytype_version`-stamped, exactly as `Databook.file_record` would. A leaf filed before its schema tightened
may therefore be REFUSED by the migration meant to relocate it. That is deliberate — a record this book
cannot validate is not one to silently re-commit — and it FAILS CLOSED: no push at all unless every
planned record passes, or `--skip-invalid` says otherwise.

⚠ RUNNING THIS IS A LIVE CHAIN-WRITE — a HUMAN GATE. No auto-run: an importable `plan_migration()` /
  `migrate_via_kilai()` for tests, and a CLI a human invokes deliberately. Per the operator: mnembyte
  FIRST, other tenants one at a time. The flat fallbacks in `_split_leaves_by_layout` come out only after
  EVERY tenant has been migrated — do not remove the dual-read until then.

ENV (no MNEM_RPC required — the anchor rides the relay); identical to `migrate-book-registrations.py`,
because both delegate the wiring to `bootstrap.kilai.build_stacks`:
  MNEM_RELAY_URL          the keyless chain-relay (+ MNEM_RELAY_TOKEN if bearer-gated)
  MNEM_CLOUD_STORE_REF    the media GATEWAY origin (https://…), not a bucket
  MNEM_KEYRING_PATH       the custodian keyring holding this book's content key

USAGE
  ops/migrate-flat-records.py --book-uuid <inventory-uuid> --channel <n> [--folders projects,applications]
                             [--deployment mnembyte] [--dry-run] [--skip-invalid]
"""
from __future__ import annotations

import argparse
import os
import sys
import tempfile
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def plan_migration(inv, *, folders=None, sample_size: int = 5, validate: bool = True) -> tuple:
    """Decide WHAT to migrate — chain-free, write-free. Returns `(actions, counts)`:

      * `actions` — `(sharded_path, flat_path, record, ytype)` per record to move, already validated and
        `ytype_version`-stamped;
      * `counts`  — `{migrated, skipped, invalid, flat_left, samples, reasons}`.

    Idempotent by construction: a uuid whose SHARDED leaf already exists yields no action, so a second run
    plans zero writes. `inv` is a `physical.inventory.PrincipalBook`, already loaded.
    """
    from content.book_local_types import book_local_resolver
    from content.schema import validate_yobj
    from physical.inventory import SHARDED_RECORD_FOLDERS, _flat_path, _uuid_shard

    # THE resolver `Databook.file_record` itself uses — the BOOK'S OWN `/.ytypes/…`, never a repo
    # constant. A repo constant would make this gate WEAKER than the direct path's: on a book carrying an
    # older type doc it accepts records the book's own registry rejects, and kilai would then stage leaves
    # the book considers invalid. `inv` is fully loaded here, so the real resolver costs nothing.
    resolver = book_local_resolver(inv._tree, key=inv.key) if validate else None

    actions: list = []
    counts = {"migrated": 0, "skipped": 0, "invalid": 0, "flat_left": 0,
              "samples": [], "reasons": {}}

    for folder in (folders if folders is not None else SHARDED_RECORD_FOLDERS):
        try:
            flat = inv._split_record_leaves(folder)[1]
        except Exception as exc:  # noqa: BLE001 — an unreadable folder is reported, never fatal
            counts["reasons"][f"/{folder}/"] = f"unreadable: {type(exc).__name__}: {exc}"
            continue
        counts["flat_left"] += len(flat)
        for rec in flat:
            uuid, ytype = rec.get("uuid"), rec.get("ytype")
            if not uuid or not ytype:
                # Not addressable, or not a record this understands. Guessing the ytype from the folder
                # would re-file it under a type it may not validate against. Left exactly where it is.
                counts["skipped"] += 1
                counts["reasons"][_flat_path(folder, uuid or "<no uuid>")] = (
                    "no uuid" if not uuid else "no ytype")
                continue
            sharded = _uuid_shard(folder, uuid)
            if inv._tree.has_path(sharded):
                counts["skipped"] += 1      # already migrated — the idempotency check
                continue
            record = dict(rec)
            if validate:
                try:
                    validate_yobj(record, strict=True, require_schema=True, load=resolver)
                except Exception as exc:  # noqa: BLE001 — collected, so one bad record can't abort the plan
                    counts["invalid"] += 1
                    counts["reasons"][_flat_path(folder, uuid)] = f"{type(exc).__name__}: {exc}"
                    continue
            actions.append((sharded, _flat_path(folder, uuid), record, ytype))
            if len(counts["samples"]) < sample_size:
                counts["samples"].append((folder, uuid))
    counts["migrated"] = len(actions)
    return actions, counts


def _report(counts: dict, *, deployment: str = "", dry_run: bool = False) -> None:
    where = f" [{deployment}]" if deployment else ""
    print(f"# flat record leaves{where}{' (DRY-RUN)' if dry_run else ''}: "
          f"{counts['migrated']} to move, {counts['skipped']} skipped, {counts['invalid']} invalid, "
          f"{counts['flat_left']} flat leaves seen", file=sys.stderr)
    for folder, uuid in counts["samples"]:
        print(f"#   {folder}/{uuid}", file=sys.stderr)
    for path, why in counts["reasons"].items():
        print(f"#   ! {path}: {why}", file=sys.stderr)


def migrate_via_kilai(*, book_uuid: str, channel: int, actions, origin_stack, local_stack,
                      key: bytes, signer, dep_dir: str, now: str, project_path: str = None):
    """SHALLOW-clone the inventory book, `stage` every sharded leaf AND `stage_delete` its flat twin, then
    ONE `push_shallow`. Returns `(KilaiLocal, PushResult)`.

    The sharded leaf is staged BEFORE its flat twin is retired, mirroring `_file_sharded_record`'s
    ordering, so a failure between them leaves BOTH present (readable, and the reader prefers the sharded
    one) rather than neither. Stored bytes are `canonical_json(record)` sealed with the book key —
    byte-identical to what `Databook.file_record` writes on the direct path, so the readers read them back
    unchanged.
    """
    from content.kilai import KilaiLocal
    from content.schema import YObjValidationError
    from content.tree import canonical_json

    kl = KilaiLocal.clone(origin_book_uuid=book_uuid, origin_channel_id=channel,
                          origin_stack=origin_stack, local_stack=local_stack, key=key,
                          project_path=project_path or os.path.join(dep_dir, "clone-project.json"),
                          signer=signer, shallow=True)
    # A legacy record whose type has since GAINED a required field is refused by kilai's gate. Collect those
    # rather than letting the first one escape: everything staged before it is already sealed and written
    # through to origin (stage's push-before-anchor contract) but not yet pushed, so an escaping exception
    # abandons those blobs and makes the whole migration hostage to one un-migratable leaf.
    refused: list = []
    for sharded, flat, record, ytype in actions:
        try:
            kl.stage(sharded, canonical_json(record).encode(), recorded_at=now, ytype=ytype)
        except YObjValidationError as e:
            refused.append((flat, str(e)))
            continue          # leave the flat leaf in place — a record we cannot re-file must not be deleted
        if flat != sharded:
            kl.stage_delete(flat, recorded_at=now)
    for flat, why in refused:
        print(f"REFUSED (left in place) {flat}: {why}", file=sys.stderr)
    res = kl.push_shallow(signer=signer, committed_at=now)
    return kl, res, refused


def build_stacks_from_env(dep_dir: str, book_uuid: str, channel: int):
    """The (origin, local, key, signer) tuple for the SHALLOW remote-actant worktree — delegated to
    `bootstrap.kilai.build_stacks`, so the relay/gateway/keyring wiring (and the no-node isolation invariant:
    MNEM_RELAY_URL set ⇒ NO `SubstrateInterface`) is shared with the kilai CLI, never re-implemented."""
    import kilai
    return kilai.build_stacks(dep_dir, book_uuid, channel, shallow=True)


def open_inventory(stack, book_uuid: str, channel: int, key: bytes, *, deployment: "str | None" = None):
    """The custodian's inventory book as a `PrincipalBook` over the ORIGIN stack — the read side. Same
    recipe the custodian toolbox uses (`governance._live_request_book`)."""
    from content.archiver import Archiver
    from physical.inventory import PrincipalBook

    # `deployment` names the archive, so the `<name>.local` permalink host is read from its vault folder
    return PrincipalBook(Archiver(stack.book_store(book_uuid), stack.mnembook),
                         channel_id=int(channel), book_uuid=book_uuid, key=key, deployment=deployment or None)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--book-uuid", required=True, help="the custodian's INVENTORY book uuid")
    ap.add_argument("--channel", required=True, type=int, help="the inventory book's channel")
    ap.add_argument("--folders", default="",
                    help="comma-separated record folders to migrate (default: every sharded folder)")
    ap.add_argument("--deployment", default="", help="deployment label for logging (e.g. mnembyte)")
    ap.add_argument("--dry-run", action="store_true",
                    help="plan and report, write nothing — reports the SAME verdicts a real run reaches")
    ap.add_argument("--sample-size", type=int, default=5, help="how many planned moves to log as samples")
    ap.add_argument("--skip-invalid", action="store_true",
                    help="migrate the valid remainder instead of refusing when a record fails validation")
    ap.add_argument("--as", dest="dep_dir", default="",
                    help="working dir for the shallow clone (default: a fresh temp dir)")
    return ap


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    folders = tuple(f.strip() for f in args.folders.split(",") if f.strip()) or None

    dep_dir = args.dep_dir or tempfile.mkdtemp(prefix="migrate-flat-records-")
    os.makedirs(dep_dir, exist_ok=True)
    origin_stack, local_stack, key, signer = build_stacks_from_env(dep_dir, args.book_uuid, args.channel)
    inv = open_inventory(origin_stack, args.book_uuid, args.channel, key, deployment=args.deployment)

    actions, counts = plan_migration(inv, folders=folders, sample_size=args.sample_size)
    _report(counts, deployment=args.deployment, dry_run=args.dry_run)

    if counts["invalid"] and not args.skip_invalid:
        # FAIL CLOSED before any chain write. A record the book's own registry rejects usually means the
        # book's type doc predates the record shape (or vice versa) — a schema problem to resolve
        # deliberately, not to half-migrate around.
        print(f"REFUSING to push: {counts['invalid']} flat record(s) failed the book's schema gate "
              f"(listed above). Fix the record(s) or the book's type doc, or re-run with --skip-invalid "
              f"to move only the {counts['migrated']} valid one(s).", file=sys.stderr)
        return 2

    if args.dry_run or not actions:
        return 0

    now = _now()
    _kl, res, refused = migrate_via_kilai(book_uuid=args.book_uuid, channel=args.channel, actions=actions,
                                          origin_stack=origin_stack, local_stack=local_stack, key=key,
                                          signer=signer, dep_dir=dep_dir, now=now)
    ok = res.kind in ("fast_forward", "up_to_date")
    print(f"moved {len(actions) - len(refused)} record(s) into their sharded homes in book "
          f"{args.book_uuid} (channel {args.channel}) and pushed via kilai over the relay: {res.kind}; "
          f"origin root now {res.origin_root}", file=sys.stderr)
    if refused:
        print(f"{len(refused)} record(s) were REFUSED by the ytype gate and left in their flat homes "
              f"(listed above) — fix or grandfather them, then re-run.", file=sys.stderr)
    if not ok:
        print(f"push did not land cleanly ({res.kind}); conflicts={getattr(res, 'conflicts', None)}",
              file=sys.stderr)
        return 1
    # The SHALLOW push does not sync the master-index projection itself; the deployment's chain-watcher
    # refreshes it off the `ChannelCustodianMetadataUpdated` event this anchor emits. See the same note in
    # `migrate-book-registrations.py` for why `ops/sync-index-projection.py` cannot run in THIS shell —
    # the CONTENT door (this tool's gateway store ref), no longer the chain door.
    print("NOTE: the index projection is refreshed by the deployment's chain-watcher off this anchor.",
          file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
