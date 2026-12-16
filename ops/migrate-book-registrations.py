#!/usr/bin/env python3
"""Re-file a custodian's FLAT book_registration leaves into the GROUPED layout — VIA KILAI, no node.

PR 4 of the book_registration project-keyed shard restructure
(docs/book-registration-project-shard-plan.md). PR 2 switched `file_book_registration` to write the
GROUPED layout — `book_registrations/<pp>/<qq>/<project_uuid>/<book_uuid>.yobj` — so a per-project read
is O(project) instead of an O(all-books) scan. This migrates a tenant's PRE-EXISTING flat leaves —
`book_registrations/<reg_uuid>.yobj` — into that grouped layout, so PR 5 can later drop the dual-read
flat fallback.

WHY KILAI AND NOT THE DIRECT NODE PATH (the rewrite, 2026-07-27)
  The first cut built a stack over `SubstrateInterface(MNEM_RPC)` and called `file_book_registration`
  per record. That is wrong here for three compounding reasons:
    1. `file_book_registration(..., anchor=False)` batches the ANCHOR but not the arikuris —
       `TreeBook.file` defaults `file_arikuri=True`, so it submits ONE `add_arikuri` extrinsic PER
       RECORD. A tenant with thousands of registrations means thousands of extrinsics.
    2. Each `file()` re-cascades the WHOLE tree (`TreeBook.file_many`'s own docstring calls the loop
       "discontinued for bulk": O(N²) hashing + a fresh version of every ancestor folder per insert).
    3. On a `Minimal` (commit+root-only) channel a standalone `add_arikuri` is REJECTED at dispatch,
       so that path cannot run there at all.
  The kilai SHALLOW path has none of those properties: `stage()` archives with NO chain call
  (`Archiver.archive`), and N stages then ONE `push_shallow` produce ONE `cascade_delta` + ONE
  custodian-metadata call, with NO riders — so it lands on a Minimal channel too. The anchor rides the
  keyless chain RELAY (`RelayMnembook`), so no node RPC is needed.

  Precisely, per channel policy (`Stack.anchor_actions_delta` leaf routing):
    * BATCH-CAPABLE chain (v6 `supports_batch_commit`, which `RelayMnembook` declares by default — so
      this is the live relay path): the leaf kuris ride the single
      `update_custodian_metadata_with_arikuris` call. NO standalone `add_arikuri` per record.
    * MINIMAL channel: no leaf attestation at all — one plain `update_custodian_metadata`.
    * legacy non-batch AdHoc chain: falls back to one `add_arikuri` per leaf. Not the relay path, but
      the branch the in-repo chain double takes — so the tests prove the ONE-root-advance property,
      not the zero-standalone-arikuris one (gate finding F3 on #400).
  And one scale caveat that BITES at the size this migration targets: a batch carrying more than 2046
  leaves auto-splits into chained commits (`_split_commit_root`), so "one call" is really one call per
  ≤2046-leaf chunk. Still one logical push with the CAS base pinned — but a tenant with thousands of
  registrations WILL take that path, so don't read the single-extrinsic claim too literally.

  This is the SAME node-less write path the operator-side correspondence filer uses
  (`ops/file-request-kilai.py`) and its closest twin `ops/refile-whoami.py`: content over the media
  GATEWAY, anchor over the relay, the signing key never leaving the machine.

  What it does, per tenant, over the custodian's inventory book:
    1. PLAN (`plan_migration`, chain-free): read the OLD flat leaves (`_split_book_registrations()[1]`),
       NORMALIZE each (a legacy app_id-only record gains project_id + project_uuid), RE-KEY the group to
       the NEW-seed `project_uuid` the readers query, validate/stamp, and SKIP any book already present
       in its project's grouped dir (idempotent: a second full run plans zero writes).
    2. WRITE: SHALLOW-clone the inventory book over the relay+gateway origin (copies nothing), `stage`
       every grouped leaf, then ONE `push_shallow` — a single delta anchor for the whole batch.
  The OLD flat leaves are LEFT in place (content books supersede, never hard-delete). The dual-read
  fallback in `list_book_registrations` covers them until PR 5 removes it once ALL tenants have migrated.

⚠ RUNNING THIS IS A LIVE CHAIN-WRITE — a HUMAN GATE. This module does NOT auto-run; it exposes an
  importable `plan_migration()` / `migrate_via_kilai()` for tests and a CLI a human invokes deliberately.
  Per the operator: run for ONE tenant first (the other tenants later, one at a time).
  PR 5 drops the flat fallback ONLY after every tenant has been migrated — do not remove the dual-read
  until then.

ENV (no MNEM_RPC required — the anchor rides the relay)
  MNEM_RELAY_URL          the keyless chain-relay (+ MNEM_RELAY_TOKEN if bearer-gated)
  MNEM_CLOUD_STORE_REF    the media GATEWAY (https://media…) or a gs:// bucket — the content path, which is
                          INDEPENDENT of the anchor path: `bootstrap.kilai.build_stacks` honours
                          MNEM_RELAY_URL with ANY store since #611 (the coupling this note used to warn
                          about — "a gs:// ref silently falls back to requiring MNEM_RPC" — is gone).
  MNEM_INDEX_URL          the index that mints per-object write/read authorizations for the gateway
  MNEM_OPERATOR_MNEMONIC  the SIGNER — the custodian (an actant on its own inventory book)
  the BOOK KEY            via MNEM_KEYRING_PATH (key_for(book)) or MNEM_CONTENT_KEY_HEX

  MNEM_RELAY_URL=… MNEM_RELAY_TOKEN=… MNEM_CLOUD_STORE_REF=https://media.<domain> \
      MNEM_INDEX_URL=https://index.<domain> MNEM_OPERATOR_MNEMONIC=… MNEM_KEYRING_PATH=… \
      ops/migrate-book-registrations.py --book-uuid <inventory book> --channel <n> \
          --deployment mnembyte [--dry-run]
  # run with the custodian venv, e.g. ~/.mnem-archivist/mnem-archives/.venv/bin/python
"""
from __future__ import annotations

import argparse
import os
import sys
import tempfile
from datetime import datetime, timezone

_OPS = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(_OPS)
for _s in ("content", "physical", "index", "mnembook", "bootstrap"):
    sys.path.insert(0, os.path.join(_REPO, "services", _s))
sys.path.insert(0, _OPS)   # so `import kilai` resolves ops/kilai.py (the shared stack wiring)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def plan_migration(inv, *, sample_size: int = 5, validate: bool = True) -> tuple:
    """Decide WHAT to migrate — chain-free, write-free, shared by both write paths.

    Reads `inv`'s FLAT book_registration leaves and returns `(actions, counts)`:
      * `actions` — a list of `(grouped_path, record)` to stage/file, already normalized, re-keyed and
        (by default) validated + `ytype_version`-stamped;
      * `counts`  — `{migrated, skipped, invalid, flat_left, samples}`: `migrated` = len(actions),
        `skipped` = already-grouped or unmigratable, `invalid` = failed the book's own schema gate (see
        below), `flat_left` = flat leaves left in place (dual-read), `samples` = a few
        `(project_uuid, book_uuid)` pairs (for logging).

    Idempotent by construction: a book already present in its project's GROUPED dir yields no action, so
    a second full run plans zero writes. `inv` is a `physical.inventory.PrincipalBook`."""
    from content.book_local_types import book_local_resolver
    from content.schema import validate_yobj
    from physical.app_registry import (BOOK_REGISTRATION_FOLDER, normalize_project, project_id_of,
                                       project_uuid as _project_uuid_of_id)
    from physical.inventory import _TAXONOMY

    flat = inv._split_book_registrations()[1]
    actions: list = []
    counts = {"migrated": 0, "skipped": 0, "invalid": 0, "flat_left": len(flat), "samples": []}

    # Per-project cache of book_uuids ALREADY in the grouped dir — the idempotency check. NB: we read the
    # GROUPED layout directly (`_read_grouped_registrations`), NOT `list_book_registrations`, which unions
    # in the very flat leaf we're migrating and would make every book look "already present".
    grouped_seen: dict = {}
    # THE resolver `Databook.file_record` itself uses (`databook.py:132`) — the BOOK'S OWN
    # `/.ytypes/book_registration.ytype`, NOT the repo's `BOOK_REGISTRATION_LOCAL_TYPE` constant. Using
    # the constant would make this gate WEAKER than the direct path's: on a book still carrying a
    # pre-#255 type doc (no project_id/project_uuid), the constant accepts a re-keyed record that the
    # book's own registry REJECTS, and kilai would silently stage leaves the book considers invalid.
    # `inv` is a fully-loaded origin book here (`_split_book_registrations` → `_ensure_current`), so the
    # real resolver costs nothing — there is no shallow-clone `/.ytypes/` fetch to avoid. (Gate finding
    # F2 on #400; the earlier repo-constant resolver was copied from `file-request-kilai`, where the
    # book genuinely may not be loaded.)
    resolver = book_local_resolver(inv._tree, key=inv.key) if validate else None

    for rec in flat:
        norm = normalize_project(rec)   # legacy app_id-only → gains project_id + project_uuid; else a copy
        book_uuid = norm.get("book_uuid")
        # GROUP KEY = the NEW-seed project_uuid the per-project READERS use (app_decommission / join_flow
        # query `project_uuid(app_id)`; the F1 flat fallback resolves the same). `normalize_project`
        # surfaces a LEGACY-seed project_uuid (app_uuid) for a legacy record, so we RE-KEY to the new seed
        # here — else a migrated legacy book lands under a group key NO reader queries and goes unreachable
        # once PR 5 drops the flat fallback (silent decommission data loss; gate finding on #397).
        pid = project_id_of(norm)
        group_key = _project_uuid_of_id(pid) if pid else None
        if not group_key or not book_uuid:
            # a flat leaf that names no owning project (nor a resolvable legacy one) can't be grouped —
            # leave it flat, count it skipped, and say so loudly rather than misfile.
            print(f"  SKIP unmigratable flat reg (project_id={pid!r}, book_uuid={book_uuid!r})",
                  file=sys.stderr)
            counts["skipped"] += 1
            continue
        norm["project_uuid"] = group_key   # the grouped path keys on the record's project_uuid → new seed
        if group_key not in grouped_seen:
            grouped_seen[group_key] = {
                r.get("book_uuid") for r in inv._read_grouped_registrations(group_key)}
        if book_uuid in grouped_seen[group_key]:
            counts["skipped"] += 1
            continue
        if validate:
            # the SAME gate `Databook.file_record` runs — MUTATES `norm` in place to stamp ytype_version.
            # One malformed record must not abort the whole tenant's plan with a bare traceback (gate
            # finding F6): name it, count it, keep planning. The CLI then FAILS CLOSED — it refuses to
            # push while any record is invalid unless the operator passes --skip-invalid, so a partial
            # migration is always a deliberate choice rather than an accident.
            try:
                validate_yobj(norm, strict=True, require_schema=True, load=resolver)
            except Exception as exc:   # noqa: BLE001 — any schema/resolver failure is a skip, not a crash
                print(f"  INVALID book_registration (book_uuid={book_uuid!r}, project_id={pid!r}): "
                      f"{type(exc).__name__}: {exc}", file=sys.stderr)
                counts["invalid"] += 1
                continue
        path = _TAXONOMY.grouped_path(BOOK_REGISTRATION_FOLDER, group_key=group_key, leaf_key=book_uuid)
        if len(counts["samples"]) < sample_size:
            counts["samples"].append((group_key, book_uuid))
        grouped_seen[group_key].add(book_uuid)   # so a duplicate flat leaf in this run isn't re-staged
        actions.append((path, norm))
        counts["migrated"] += 1

    return actions, counts


def _report(counts: dict, *, deployment: str = "", dry_run: bool = False) -> None:
    tag = deployment or "(unnamed)"
    verb = "would migrate" if dry_run else "migrated"
    print(f"# [{tag}] {verb}={counts['migrated']} skipped-already-grouped={counts['skipped']} "
          f"invalid={counts.get('invalid', 0)} "
          f"flat-leaves-left(dual-read)={counts['flat_left']}"
          f"{' (dry-run — wrote nothing)' if dry_run else ''}", file=sys.stderr)
    for pu, bu in counts["samples"]:
        print(f"    e.g. book {bu} -> project group {pu}", file=sys.stderr)


def migrate_via_kilai(*, book_uuid: str, channel: int, actions, origin_stack, local_stack,
                      key: bytes, signer, dep_dir: str, now: str, project_path: str = None):
    """SHALLOW-clone the inventory book over the (relay+gateway) origin, `stage` EVERY grouped leaf, then
    ONE `push_shallow`. Returns `(KilaiLocal, PushResult)`.

    This is the point of the rewrite: N stages cost NO chain calls (`KilaiLocal.stage` →
    `Archiver.archive`, which stores without any extrinsic), and the single `push_shallow` is one
    `cascade_delta` + one custodian-metadata call with no riders — so it lands on a `Minimal`
    (commit+root-only) channel as well as an AdHoc one. On the live relay path the leaves ride that same
    batch call rather than per-leaf `add_arikuri`s (see the module docstring for the exact routing per
    channel policy). Stored bytes = `canonical_json(record)`
    sealed with the book key — byte-identical to what `Databook.file_record` writes on the direct path,
    so `_read_grouped_registrations` reads them back unchanged."""
    from content.kilai import KilaiLocal
    from content.tree import canonical_json
    from physical.app_registry import BOOK_REGISTRATION_YTYPE

    kl = KilaiLocal.clone(origin_book_uuid=book_uuid, origin_channel_id=channel,
                          origin_stack=origin_stack, local_stack=local_stack, key=key,
                          project_path=project_path or os.path.join(dep_dir, "clone-project.json"),
                          signer=signer, shallow=True)
    for path, record in actions:
        kl.stage(path, canonical_json(record).encode(), recorded_at=now, ytype=BOOK_REGISTRATION_YTYPE)
    res = kl.push_shallow(signer=signer, committed_at=now)
    return kl, res


def migrate_book_registrations(inv, signer, *, committed_at: str, dry_run: bool = False,
                               deployment: str = "", sample_size: int = 5,
                               skip_invalid: bool = False) -> dict:
    """The DIRECT (node-attached) write path — retained for LOCAL/offline deployments that have no relay
    or gateway, and exercised by `services/physical/tests/test_migrate_book_registrations.py` over a chain
    double. The CLI does NOT use this: see the module docstring for why the kilai path is the correct one
    for a live cloud tenant (per-record arikuris, O(N²) cascade, and outright rejection on a Minimal
    channel).

    Files each planned action via `file_book_registration(anchor=False)` and anchors ONCE at the end.
    Returns the same counts dict `plan_migration` produces.

    FAILS CLOSED on an invalid record, matching the CLI: `plan_migration` catches a record the book's own
    schema gate rejects (so one bad record can't abort the whole plan with a traceback), which would
    otherwise leave THIS path quietly migrating the valid remainder and anchoring — where it previously
    raised and landed nothing. That is a behaviour regression on a documented offline path, so the refusal
    is restored here explicitly; pass `skip_invalid=True` to migrate the valid remainder deliberately.
    (Gate finding F6 on #400.)"""
    actions, counts = plan_migration(inv, sample_size=sample_size)

    if counts["invalid"] and not skip_invalid:
        _report(counts, deployment=deployment, dry_run=dry_run)
        raise ValueError(
            f"{counts['invalid']} flat book_registration record(s) failed the book's own schema gate "
            f"(listed above); refusing to migrate the remaining {counts['migrated']}. Fix the record(s) "
            f"or the book's book_registration type, or pass skip_invalid=True to migrate only the valid.")

    if not dry_run:
        for _path, record in actions:
            # anchor=False: batch the grouped writes, anchor ONCE below (file N, anchor once).
            inv.file_book_registration(record, signer=signer, committed_at=committed_at, anchor=False)
        if counts["migrated"]:
            # ONE anchor for the whole batch; the wired index repository (TeeRepository → index_pusher)
            # write-through pushes the new grouped leaves' projection to the master index on anchor.
            inv.anchor(signer=signer, committed_at=committed_at)

    _report(counts, deployment=deployment, dry_run=dry_run)
    return counts


def build_stacks_from_env(dep_dir: str, book_uuid: str, channel: int):
    """The (origin, local, key, signer) tuple for the SHALLOW remote-actant worktree — delegated to
    `bootstrap.kilai.build_stacks` so the relay/gateway/keyring wiring (and the no-node isolation invariant:
    MNEM_RELAY_URL set ⇒ NO `SubstrateInterface`) is shared with the kilai CLI, never re-implemented."""
    import kilai
    return kilai.build_stacks(dep_dir, book_uuid, channel, shallow=True)


def open_inventory(stack, book_uuid: str, channel: int, key: bytes, *, deployment: "str | None" = None):
    """The custodian's inventory book as a `PrincipalBook` over the ORIGIN stack — the read side (the flat
    leaves + the grouped idempotency check). The same recipe the custodian toolbox uses
    (`governance._live_request_book`): a bookUUID-namespaced `Archiver` over the stack's store + chain."""
    from content.archiver import Archiver
    from physical.inventory import PrincipalBook

    # `deployment` names the archive, so the `<name>.local` permalink host is read from its vault folder
    return PrincipalBook(Archiver(stack.book_store(book_uuid), stack.mnembook),
                         channel_id=int(channel), book_uuid=book_uuid, key=key, deployment=deployment or None)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Re-file a tenant's flat book_registration leaves into the grouped (project-keyed) "
                    "layout via kilai over the chain relay (LIVE CHAIN-WRITE — a human gate; run per "
                    "tenant, mnembyte first).")
    ap.add_argument("--book-uuid", required=True, help="the custodian's INVENTORY book uuid")
    ap.add_argument("--channel", required=True, type=int, help="the inventory book's channel")
    ap.add_argument("--deployment", default="", help="deployment label for logging (e.g. mnembyte)")
    ap.add_argument("--dry-run", action="store_true",
                    help="PLAN only: report what WOULD migrate (counts + a sample); no clone, no stage, "
                         "no push — no chain write of any kind")
    ap.add_argument("--sample-size", type=int, default=5, help="how many migrated books to log as samples")
    ap.add_argument("--skip-invalid", action="store_true",
                    help="push the VALID records even when some flat record fails the book's own schema "
                         "gate. Default is FAIL-CLOSED: any invalid record aborts before any write, so a "
                         "partial migration is always deliberate.")
    ap.add_argument("--as", dest="dep_dir", default="",
                    help="the throwaway worktree dir (default: a fresh temp dir; nothing here is "
                         "authoritative — delete it freely)")
    return ap


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)

    dep_dir = args.dep_dir or tempfile.mkdtemp(prefix="migrate-book-regs-")
    os.makedirs(dep_dir, exist_ok=True)
    origin_stack, local_stack, key, signer = build_stacks_from_env(dep_dir, args.book_uuid, args.channel)
    inv = open_inventory(origin_stack, args.book_uuid, args.channel, key, deployment=args.deployment)

    print(f"# planning flat book_registration leaves -> grouped layout"
          f"{f' for {args.deployment}' if args.deployment else ''}"
          f"{' (DRY-RUN)' if args.dry_run else ''}:", file=sys.stderr)
    actions, counts = plan_migration(inv, sample_size=args.sample_size)
    _report(counts, deployment=args.deployment, dry_run=args.dry_run)

    if counts["invalid"] and not args.skip_invalid:
        # FAIL CLOSED before any chain write: a record the book's OWN type registry rejects usually means
        # the book's `/.ytypes/book_registration.ytype` predates the record shape (or vice versa), which
        # is a schema problem to resolve deliberately — not something to half-migrate around.
        print(f"REFUSING to push: {counts['invalid']} flat record(s) failed the book's schema gate "
              f"(listed above). Fix the record(s) or the book's book_registration type, or re-run with "
              f"--skip-invalid to migrate only the {counts['migrated']} valid one(s).", file=sys.stderr)
        return 2

    if args.dry_run or not actions:
        return 0

    now = _now()
    _kl, res = migrate_via_kilai(book_uuid=args.book_uuid, channel=args.channel, actions=actions,
                                 origin_stack=origin_stack, local_stack=local_stack, key=key,
                                 signer=signer, dep_dir=dep_dir, now=now)
    ok = res.kind in ("fast_forward", "up_to_date")
    print(f"staged {len(actions)} grouped leaf/leaves into book {args.book_uuid} "
          f"(channel {args.channel}) and pushed via kilai over the relay: {res.kind}; "
          f"origin root now {res.origin_root}", file=sys.stderr)
    if not ok:
        print(f"push did not land cleanly ({res.kind}); conflicts={getattr(res, 'conflicts', None)}",
              file=sys.stderr)
        return 1
    # The SHALLOW push does NOT sync the master-index projection itself (only the full-clone path does),
    # but it does not normally need to: the chain-watcher is installed WITH the chain node, and
    # `watch-channels`' `_IndexRefresher` is the designed backstop for exactly this writer class
    # ("tier-1 runtimes, one-off custodian tooling") — it refreshes the projection off the
    # `ChannelCustodianMetadataUpdated` event this anchor emits, with a roots sweep as reconnect catch-up.
    # ⚠ The manual fallback is NODE-LESS NOW, but still not runnable in THIS tool's shell — and the
    # reason changed, so it is worth stating precisely rather than carrying the old sentence forward.
    # `ops/sync-index-projection.py` used to open with `rpc = os.environ["MNEM_RPC"]`; it takes
    # MNEM_RELAY_URL as the chain door now (`_chain_door`), so the ANCHOR half is no longer the blocker.
    # What blocks it here is the CONTENT half: this tool mandates the `https://media…` gateway ref, and
    # that store is wired only in `bootstrap.kilai.build_stacks` — the sync tool reads the store directly
    # and REFUSES a gateway ref by name. It is also a full keyed walk + wholesale `put_book`, not a cheap
    # diff. So: with bucket creds (`gs://…`) that command runs today with no node; with only the gateway,
    # it is the custodian's re-sync. (Gate finding F1 on #400, twice.)
    print("NOTE: the index projection is normally refreshed by the deployment's chain-watcher (installed "
          "with the node) off this anchor — no action needed. If it is genuinely stale, re-sync with "
          "`ops/sync-index-projection.py push`: it no longer needs a node (MNEM_RELAY_URL is a chain "
          "door), but it reads the store DIRECTLY — so point MNEM_CLOUD_STORE_REF at the gs:// bucket "
          "rather than the media gateway this tool uses, or ask the custodian to re-sync.",
          file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
