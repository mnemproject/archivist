#!/usr/bin/env python3
"""Backfill a book's IX1b ROW FACTS in the index — type ancestry and created/changed commits — from its
commit chain (docs/oar-store-lane-and-timeline-plan.md, IX1b; the logic is `index.backfill`).

DRY RUN BY DEFAULT: it prints what it would restate and writes nothing. `--apply` writes. Idempotent — a
second `--apply` writes 0 rows. It never moves the book's root or touches a kuri: it replays the chain up
to the root the index already HOLDS and restates only rows still at the kuri the replay reached.

SAFE WITH A LIVE WRITER (the watcher, the push-watcher's adopt tasks): no need to pause them. Each row is
written CONDITIONALLY on its current kuri still being the one the replay reached, and only its fact
properties are written — on Datastore in a per-row transaction (`update_if`), on sqlite inside one
transaction that re-reads each row. A row a live refresh moved meanwhile is left alone (it is the live
refresh's to stamp; it shows in `rows_written` < `rows_differing`), and nothing is ever written back from
a stale copy. The output says so in `concurrent_writer_safe`.

  # the book's head from the chain (MNEM_RPC, or MNEM_RELAY_URL [+ MNEM_RELAY_TOKEN]):
  ops/backfill-index-facts.py --book <uuid> --channel 21 --datastore [--namespace NS]
  # or name the head commit yourself (no chain door at all):
  ops/backfill-index-facts.py --book <uuid> --head blake3://… --index-db /opt/mnem-content/index.db --apply

DOORS — each refused BY NAME when missing, before anything is dialled:
  the CONTENT door (keyless: folder + commit yObjs are cleartext)
      MNEM_CLOUD_STORE_REF=gs://bucket[/prefix]   the deployment's content bucket (the book is at
                                                   `<prefix><book_uuid>/`, as the index service reads it), OR
      MNEM_STORE_DIR=<dir>                          a local store (`<dir>/<book_uuid>/`)
  the INDEX door
      --index-db <path>        a sqlite index, OR
      --datastore              Cloud Datastore (application-default credentials; `--namespace` optional)
  the HEAD
      --head <commit kuri>     OR  --channel <n> with MNEM_RPC / MNEM_RELAY_URL (one read: the commit head)

REINDEX (IX2, Datastore): `--reindex` first gives every path row of the book the CURRENT index set
(`DatastoreRepository.reindex_paths`). IX2 indexed `is_folder`, and a row written before that keeps it
unindexed — so it is absent from `/recent` until it is rewritten. Only the index set changes, never a
value, one transaction per differing row; dry run by default like everything here. With `--reindex` and
no `--head`/`--channel`, only the reindex runs (the index door is the only one it needs):

  ops/backfill-index-facts.py --book <uuid> --datastore --reindex [--apply]

Exit 0 on success (dry run included), 2 when the backfill refuses (nothing written).
"""
from __future__ import annotations

import argparse
import json
import os
import sys

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _s in ("content", "index", "mnembook"):
    sys.path.insert(0, os.path.join(_REPO, "services", _s))


def _store(book_uuid: str):
    from content.store import ContentStore
    ref, local = os.environ.get("MNEM_CLOUD_STORE_REF"), os.environ.get("MNEM_STORE_DIR")
    if ref:
        if not ref.startswith("gs://"):
            raise SystemExit(f"MNEM_CLOUD_STORE_REF must be a gs:// bucket ref (got {ref!r}); the media "
                             f"gateway is not a door here")
        from content.cloud_store import CloudObjectStoreBackend, GcsObjectStoreClient
        bucket, _, prefix = ref.removeprefix("gs://").partition("/")
        prefix = (prefix + "/") if prefix and not prefix.endswith("/") else prefix
        return ContentStore(CloudObjectStoreBackend(GcsObjectStoreClient(bucket),
                                                    prefix=f"{prefix}{book_uuid}/"))
    if local:
        from content.store import LocalDirBackend
        return ContentStore(LocalDirBackend(os.path.join(local, book_uuid)))
    raise SystemExit("no content door: set MNEM_CLOUD_STORE_REF=gs://… or MNEM_STORE_DIR=<dir>")


def _repository(args):
    if args.index_db:
        from index.repository import SqliteRepository
        return SqliteRepository(args.index_db)
    if args.datastore:
        from index.datastore_repository import DatastoreRepository, GoogleDatastoreClient
        return DatastoreRepository(GoogleDatastoreClient(namespace=args.namespace))
    raise SystemExit("no index door: pass --index-db <path> or --datastore")


def _head(args) -> str:
    if args.head:
        return args.head
    if args.channel is None:
        raise SystemExit("no head: pass --head <commit kuri>, or --channel <n> with MNEM_RPC/MNEM_RELAY_URL")
    relay, rpc = os.environ.get("MNEM_RELAY_URL"), os.environ.get("MNEM_RPC")
    if relay:
        from mnembook.relay_client import RelayMnembook
        book = RelayMnembook(relay, token=os.environ.get("MNEM_RELAY_TOKEN"))
    elif rpc:
        from mnembook.client import connect
        book = connect([rpc])
    else:
        raise SystemExit("no chain door for --channel: set MNEM_RPC or MNEM_RELAY_URL (or pass --head)")
    head = book.channel_commit_head(int(args.channel))
    if not head:
        raise SystemExit(f"channel {args.channel} has no commit head")
    return head


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                 epilog="Safe to run while the watcher and push-watcher are live: each row "
                                        "is written only while it still holds the replayed kuri (Datastore: a "
                                        "per-row transaction), and only its fact properties are written.")
    ap.add_argument("--book", required=True, help="the book uuid")
    ap.add_argument("--head", help="the head commit kuri (else read from --channel)")
    ap.add_argument("--channel", type=int, help="the book's channel (to read its commit head)")
    ap.add_argument("--index-db", help="a sqlite index file")
    ap.add_argument("--datastore", action="store_true", help="Cloud Datastore (ADC credentials)")
    ap.add_argument("--namespace", default=None, help="Datastore namespace")
    ap.add_argument("--apply", action="store_true", help="write (default: dry run)")
    ap.add_argument("--max-commits", type=int, default=5000)
    ap.add_argument("--reindex", action="store_true",
                    help="first give every path row the current index set (IX2: is_folder); Datastore")
    args = ap.parse_args(argv)

    if args.reindex:
        repository = _repository(args)
        if not hasattr(repository, "reindex_paths"):
            print("reindex: this index backend has no index set to repair (sqlite) — skipped",
                  file=sys.stderr)
        else:
            n = repository.reindex_paths(args.book, dry_run=not args.apply)
            print(json.dumps({"book": args.book, "rows_reindex_differing": n, "dry_run": not args.apply}))
        if not (args.head or args.channel is not None):
            if not args.apply:
                print("dry run — nothing written; re-run with --apply", file=sys.stderr)
            return 0

    store = _store(args.book)             # the cheap doors first — nothing is dialled before they close
    repository = _repository(args)
    head = _head(args)
    from index.backfill import BackfillRefused, backfill_row_facts
    try:
        out = backfill_row_facts(store, repository, args.book, head, dry_run=not args.apply,
                                 max_commits=args.max_commits)
    except BackfillRefused as e:
        print(f"REFUSED: {e}", file=sys.stderr)
        return 2
    unmatched = out.pop("unmatched")
    out["unmatched"] = len(unmatched)
    out["concurrent_writer_safe"] = True     # conditional per-row writes; see the module docstring
    print(json.dumps({"book": args.book, "head": head, **out}, indent=2))
    if unmatched:
        print(f"{len(unmatched)} row(s) the replay did not reach at the same kuri were left alone "
              f"(first: {unmatched[0]})", file=sys.stderr)
    if not args.apply:
        print("dry run — nothing written; re-run with --apply", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
