#!/usr/bin/env python3
"""Upgrade a book's LOCAL `book_registration` yType doc to the repo's current version — the
PRECONDITION `ops/migrate-book-registrations.py` needs but does not perform itself.

WHY THIS EXISTS. The grouped-layout migration NORMALIZES each legacy flat registration, adding
`project_id` + `project_uuid`, then validates the result against the BOOK'S OWN `/.ytypes/` registry
(deliberately — a repo constant would be a weaker gate than the write path's). But a book founded
before `BOOK_REGISTRATION_LOCAL_TYPE` reached $version 1.1.0 carries a doc that declares neither
field, so every normalized record is refused:

    YObjValidationError: book_registration: Additional properties are not allowed
                         ('project_id', 'project_uuid' were unexpected)

and the migration correctly REFUSES TO PUSH. The migration never calls
`ensure_book_registration_type`, so nothing in that path ever upgrades the doc — every tenant whose
book predates 1.1.0 hits this wall. Run this first, then re-run the migration.

`ensure_book_registration_type` is register-or-UPGRADE and version-aware: it writes only when the book
has no doc or one OLDER than the repo's, so a second run is a no-op (prints "already current").

ENV — same as the migration, except the anchor here takes the DIRECT chain door (this is one small
leaf, not a bulk re-file, and the channel must therefore permit the write; on an AdHoc channel it
does). Use MNEM_RPC for a public node.
  MNEM_RPC / MNEM_RELAY_URL(+TOKEN)   the chain door
  MNEM_CLOUD_STORE_REF                gs:// bucket or the media gateway
  MNEM_INDEX_URL                      required by bootstrap.kilai.build_stacks
  MNEM_KEYRING_PATH | MNEM_CONTENT_KEY_HEX   the book key
  MNEM_OPERATOR_MNEMONIC              the signer (an actant on the book)

  ops/upgrade-book-registration-type.py --book-uuid <inventory book> --channel <n> [--dry-run]
"""
from __future__ import annotations

import argparse
import os
import shutil
import sys
import tempfile
from datetime import datetime, timezone

_OPS = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(_OPS)
for _s in ("content", "physical", "index", "mnembook", "bootstrap"):
    sys.path.insert(0, os.path.join(_REPO, "services", _s))
sys.path.insert(0, _OPS)


def main() -> int:
    ap = argparse.ArgumentParser(description="upgrade a book's local book_registration yType doc")
    ap.add_argument("--book-uuid", required=True)
    ap.add_argument("--channel", type=int, required=True)
    ap.add_argument("--deployment", default=None, help="label for the report only")
    ap.add_argument("--dry-run", action="store_true",
                    help="REPORT the book's current type state and exit; writes nothing")
    args = ap.parse_args()

    from bootstrap.kilai import build_stacks
    from content.archiver import Archiver
    from content.book_local_types import (TYPE_ABSENT, TYPE_AHEAD, TYPE_CURRENT,
                                          TYPE_MAJOR_MISMATCH, TYPE_STALE, local_type_state)
    from physical.app_registry import BOOK_REGISTRATION_LOCAL_TYPE
    from physical.inventory import PrincipalBook

    repo_version = BOOK_REGISTRATION_LOCAL_TYPE.get("$version")
    tag = f"[{args.deployment}] " if args.deployment else ""
    dep_dir = tempfile.mkdtemp(prefix="mnem-typeupgrade-")
    try:
        # A stack built on a gs:// store defaults its projection db to ./inv-index.db in the CWD, and
        # `Databook._ensure_current` prefers a successful `resume()` over the chain — so a leftover db
        # from an earlier session would load a STALE root, and anchoring onto it REGRESSES the book.
        # Force a fresh db inside this run's throwaway dir so the tree can only come from the chain.
        os.environ["MNEM_INDEX_DB"] = os.path.join(dep_dir, "origin-index.db")
        origin_stack, _local, key, signer = build_stacks(
            dep_dir, args.book_uuid, args.channel, shallow=True)
        inv = PrincipalBook(Archiver(origin_stack.book_store(args.book_uuid), origin_stack.mnembook),
                            channel_id=int(args.channel), book_uuid=args.book_uuid, key=key,
                            deployment=args.deployment or None)

        inv._ensure_current()                    # load from the chain root before reading OR writing
        state = local_type_state(inv._tree, BOOK_REGISTRATION_LOCAL_TYPE, key=key)
        print(f"# {tag}repo $version={repo_version}  book state={state}")

        if state in (TYPE_CURRENT, TYPE_AHEAD):
            # NOT "already current" for both: AHEAD means the book is NEWER than this build and is
            # deliberately never downgraded. Saying "current" there would assert a version the book
            # does not have.
            print(f"# {tag}nothing to do ({state}) — no write")
            return 0
        if state == TYPE_MAJOR_MISMATCH:
            # Refuse LOUDLY and non-zero. Reporting "already current" here (the earlier behaviour) sent
            # the operator back to a migration that then failed with the very validation error this tool
            # exists to clear.
            print(f"# {tag}REFUSING: the book's copy differs in MAJOR version from {repo_version} — "
                  f"non-additive, hands off. Reconcile the type doc deliberately.")
            return 2
        assert state in (TYPE_ABSENT, TYPE_STALE)

        if args.dry_run:
            print(f"# {tag}DRY-RUN: would upgrade the book-local type to {repo_version}. Nothing written.")
            return 0

        # A standalone `add_arikuri` (which filing the type leaf submits) is REJECTED at dispatch on a
        # non-AdHoc channel, so check the policy rather than discovering it as a mid-run ChainError.
        try:
            policy = origin_stack.mnembook.channel_commit_policy(int(args.channel))
            gran = (policy or {}).get("granularity")
            if gran and str(gran) != "AdHoc":
                print(f"# {tag}REFUSING: channel {args.channel} commit policy is {gran}; filing a type "
                      f"leaf submits a standalone add_arikuri, which that policy rejects at dispatch. "
                      f"Route this write through kilai (see ops/migrate-book-registrations.py).")
                return 2
        except Exception as exc:  # noqa: BLE001 — an unreadable policy must not block; say so and continue
            print(f"# {tag}note: could not read the channel commit policy ({type(exc).__name__}); "
                  f"proceeding — a non-AdHoc channel will fail at dispatch.")

        # PIN THE CAS BASE to the root we actually loaded and validated against. `anchor()`'s default
        # re-reads the live root at CAS time, which can never halt — so an interleaved writer (this is
        # the deployment's busiest book: health probes, request filing, the watcher) would be silently
        # clobbered, dropping every leaf anchored while we were loading.
        base_root = inv._tree.root_kuri
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        record = inv.define_type(BOOK_REGISTRATION_LOCAL_TYPE, signer=signer, if_absent=True)
        if record is None:
            print(f"# {tag}nothing to do (no leaf filed) — no write")
            return 0
        inv.anchor(signer=signer, committed_at=now, from_root=base_root)
        print(f"# {tag}UPGRADED the book-local book_registration type to {repo_version} -> {record['kuri']}")
        print(f"#   CAS base pinned at {base_root}")
        print("# now re-run: ops/migrate-book-registrations.py --book-uuid ... --channel ... --dry-run")
        return 0
    finally:
        shutil.rmtree(dep_dir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
