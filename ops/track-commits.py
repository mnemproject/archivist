#!/usr/bin/env python3
"""Local commit tracking — "is my draft or the chain newer?" without a network call (B6).

Two acts, deliberately separate:

  poll    — the "once in a while" refresh of BOTH clocks. Asks the index for each book's current root
            (`GET {index}/books/{uuid}/root_kuri`) and reads each kilai worktree's own lineage off disk,
            then updates `~/.mnem-archivist/commits/<archive>/commit.yobj` in one atomic write. Safe to
            re-run; an unreachable index degrades freshness but never corrupts the record.
  status  — the answer. NO network, so it is instant and works offline. The local half is re-read from the
            worktrees (free, and a draft moves between polls); `--no-local` gives the as-stored view.

The record is a CACHE. Delete `commits/` freely: `poll` rebuilds it from an index URL + a book list, both
of which come from the archive's `deployment.json` (whose own truth is the operator's whoami leaf). Nothing
in `commits/` is the only copy of anything.

  ops/track-commits.py poll                          # every local archive, books from deployment.json
  ops/track-commits.py poll --archive mnembyte
  ops/track-commits.py poll --archive draft --index https://… --book <uuid> --book <uuid>
  ops/track-commits.py status                        # all archives
  ops/track-commits.py status --archive mnembyte --book <uuid>

`--archive`/`--book` are SUBCOMMAND options (they sit on `poll` and `status`, not before them) so every
invocation above parses as written — pinned by tests/test_track_commits_cli.py.

Public reads only (index HTTP) — no keys, no chain, safe on a cron.
Exit codes: 0 = every tracked book is IN SYNC and nothing is unknown; 1 = at least one book NEEDS ATTENTION
— an action owed (push / fetch / reconcile) or an ignorance to resolve (never polled, no local tree, no
orderable lineage, an index outage, or no archives/books tracked at all). The gate is "needs attention",
NOT "was comparable": a DIVERGED book needs a merge and must alarm, while comparability alone would call it
green. Total ignorance (no archives, no books) also exits 1 — a cron must never read silence as health.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _s in ("content",):
    sys.path.insert(0, os.path.join(_REPO, "services", _s))

from content import commit_tracking as ct  # noqa: E402


def _archives(args) -> list:
    if args.archive:
        return [args.archive]
    return ct.archive_dirs(base=args.base)


def cmd_poll(args) -> int:
    archives = _archives(args)
    if not archives:
        print("no local archives found (nothing with a deployment.json / kilai.json)", file=sys.stderr)
        return 1
    failed = False
    for name in archives:
        dep = ct.load_deployment(name, base=args.base) or {}
        index_url, books = ct.discover_books(dep)
        index_url = args.index or index_url
        book_list = list(args.book) or list(books)
        if not index_url or not book_list:
            print(f"{name}: skipped — no {'index url' if not index_url else 'books'} known "
                  f"(pass --index / --book, or register the deployment)")
            failed = True
            continue
        rep = ct.poll_archive(name, index_url=index_url, book_uuids=book_list,
                              base=args.base, timeout=args.timeout, budget=args.budget)
        print(f"{name}: asked={len(rep.asked)} advanced={len(rep.advanced)} "
              f"unchanged={len(rep.unchanged)} unknown={len(rep.unknown)} "
              f"unreachable={len(rep.unreachable)} skipped={len(rep.skipped)} "
              f"local={len(rep.local)} → {rep.record_path}")
        for book, err in rep.unreachable:
            print(f"    ! {book}: {err} (previous observation preserved)")
        failed = failed or not rep.ok
    return 1 if failed else 0


def cmd_status(args) -> int:
    archives = _archives(args)
    if args.json:
        for name in archives:
            print(json.dumps(ct.current_record(name, base=args.base, local=not args.no_local),
                             indent=2, sort_keys=True))
        return 0 if archives else 1
    if not archives:
        # Total ignorance is NOT health: a cron that reads an empty box as green is exactly the alarm that
        # never fires. (`poll` already exits 1 here; the two used to disagree.)
        print("no local archives found (nothing with a deployment.json / kilai.json)", file=sys.stderr)
        return 1
    attention = False
    for name in archives:
        record = ct.current_record(name, base=args.base, local=not args.no_local)
        verdicts = ([ct.compare(record, b) for b in args.book] if args.book
                    else ct.compare_all(record))
        print(f"\n{name}  (updated_at={record.get('updated_at')}, index={record.get('index_url')})")
        if not verdicts:
            print("  (no books tracked — run `poll`)")
            attention = True
            continue
        for v in verdicts:
            print(f"  {v.line()}")
            if args.verbose:
                print(f"      local={v.local_root} base={v.base_root} chain={v.chain_root}")
                print(f"      chain_seen_at={v.chain_seen_at} checked_at={v.chain_checked_at} "
                      f"status={v.chain_status} comparable={v.comparable}")
            # The gate is NEEDS-ATTENTION, not comparability: DIVERGED is comparable and must still alarm.
            attention = attention or v.needs_attention
    return 1 if attention else 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="track-commits", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--base", default=None, help=f"local store root (default {ct.DEFAULT_BASE})")
    sub = p.add_subparsers(dest="cmd", required=True)

    def _common(sp):
        # These belong on the SUBPARSERS. On the top-level parser argparse only accepts them BEFORE the
        # subcommand, so every documented `poll --archive X` / `status --archive X --book Y` invocation
        # died with "unrecognized arguments" (exit 2).
        sp.add_argument("--archive", default=None, help="one archive label (default: every local archive)")
        sp.add_argument("--book", action="append", default=[], help="book uuid (repeatable)")
        return sp

    q = _common(sub.add_parser("poll", help="refresh the record from the index + the local worktrees"))
    q.add_argument("--index", default=None, help="index url (default: the archive's deployment.json)")
    q.add_argument("--timeout", type=float, default=ct.DEFAULT_TIMEOUT, help="per-request timeout (s)")
    q.add_argument("--budget", type=float, default=None, help="whole-run time budget (s)")
    q.set_defaults(func=cmd_poll)

    s = _common(sub.add_parser("status", help="answer draft-vs-chain locally (no network)"))
    s.add_argument("-v", "--verbose", action="store_true")
    s.add_argument("--json", action="store_true", help="emit the raw record instead of verdict lines")
    s.add_argument("--no-local", action="store_true",
                   help="do not re-read the worktrees; compare the record exactly as stored")
    s.set_defaults(func=cmd_status)
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
