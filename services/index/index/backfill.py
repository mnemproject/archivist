"""The IX1b row-facts BACKFILL — restore every projected row's type ancestry and its created/changed
commits from the book's own commit chain (docs/oar-store-lane-and-timeline-plan.md, IX1b).

A row projected before IX1b carries none of the row facts, and a row projected without its commit (a
cold wholesale, a writer that did not know the commit) carries unknown or first-seen stamps. The live
refresh cannot recover history — it sees one transition at a time — so this walks the chain once:

  1. read the commit chain from the head (`content.commit.walk_commit_chain`), newest to oldest, skipping
     split intermediates (they hold the root and change no path);
  2. find the commit that landed the root the index HOLDS — the backfill restates the rows the index has,
     never a different state (a newer head is the watcher's to project, and it will);
  3. REPLAY the chain from the first commit to that one into a SCRATCH projection, through the same
     `content.index_refresh.refresh_tree` the live lanes use, one delta per commit stamped with its own
     commit — so the answer is, by construction, what an index refreshed at every commit would hold. It
     reads only folder yObjs and commit yObjs: cleartext, keyless, no leaf;
  4. compare with the index's rows, and — only when not a dry run — write the difference with
     `put_row_facts`, which touches a row only while it is still at the kuri the replay reached and only
     when a fact differs. Idempotent: a second run writes nothing. SAFE beside a live writer: the kuri
     check is made against the row's CURRENT state at write time (Datastore: `update_if`, a per-row
     transaction; sqlite: one transaction re-reading each row), and only the fact properties are written,
     so a row an adopt moved meanwhile is skipped and never reverted.

A commit whose tree cannot be read is SKIPPED and counted; the next readable commit's delta then covers
it (its paths are stamped with that later commit — an upper bound, never an invented earlier one).
`ops/backfill-index-facts.py` is the operator's entry point.
"""
from __future__ import annotations

from typing import Any, Optional

from content.commit import MAX_HISTORY_COMMITS, walk_commit_chain
from content.index_refresh import (RefreshIntegrityError, is_split_intermediate, commit_stamp,
                                   refresh_tree)

from .repository import STAMP_FIELDS, InMemoryRepository


class BackfillRefused(RuntimeError):
    """The backfill cannot restate this book's rows — nothing was written."""


class _Scratch:
    """The replay's projection: an in-memory repository with the row-facts write face and NOTHING ELSE.
    Deliberately without the public-feed surface, so `refresh_tree` derives no feed — that derivation
    reads LEAVES, which are sealed, and a backfill reads only what the keyless index can."""

    projects_row_facts = True
    supports_incremental_refresh = True

    def __init__(self) -> None:
        self._repo = InMemoryRepository()

    def put_book(self, *a: Any, **k: Any) -> None:
        self._repo.put_book(*a, **k)

    def refresh_paths(self, *a: Any, **k: Any) -> None:
        self._repo.refresh_paths(*a, **k)

    def root_kuri(self, book_uuid: str) -> Optional[str]:
        return self._repo.root_kuri(book_uuid)

    def book_facts(self, book_uuid: str) -> dict:
        return self._repo.book_facts(book_uuid)


def replay_chain(store: Any, book_uuid: str, history: list) -> tuple[dict, list]:
    """Replay `history` (`[(commit_kuri, commit)]`, OLDEST first) into a scratch projection; returns
    `(book_facts, skipped_commit_kuris)`."""
    scratch, skipped = _Scratch(), []
    for kuri, c in history:
        root = c.get("root_kuri")
        if not root or scratch.root_kuri(book_uuid) == root:
            continue
        try:
            refresh_tree(store, scratch, book_uuid, root, commit=commit_stamp(kuri, c))
        except RefreshIntegrityError:
            skipped.append(kuri)          # unreadable at this commit — the next readable delta covers it
    return scratch.book_facts(book_uuid), skipped


def _history_to(store: Any, head_commit_kuri: str, target_root: str, max_commits: int) -> tuple[list, int]:
    """The chain from its first commit to the one that landed `target_root`, OLDEST first, split
    intermediates dropped; plus how many commits were walked. Refuses when `target_root` is not on it."""
    newest_first, walked = [], 0
    for kuri, c in walk_commit_chain(store, head_commit_kuri):
        walked += 1
        if walked > max_commits:
            raise BackfillRefused(f"the commit chain is longer than {max_commits} commits; raise the bound")
        if not is_split_intermediate(c):
            newest_first.append((kuri, c))
    at = next((i for i, (_k, c) in enumerate(newest_first) if c.get("root_kuri") == target_root), None)
    if at is None:
        raise BackfillRefused(f"the index holds root {target_root}, which no commit on this chain landed "
                              f"(walked {walked} from {head_commit_kuri}); refresh the index first")
    return list(reversed(newest_first[at:])), walked


def _stamped(facts: dict) -> int:
    return sum(1 for f in facts.values() if f.get("changed_at"))


def backfill_row_facts(store: Any, repository: Any, book_uuid: str, head_commit_kuri: str, *,
                       dry_run: bool = True, max_commits: int = MAX_HISTORY_COMMITS) -> dict:
    """Restate `book_uuid`'s row facts in `repository` from the chain behind `head_commit_kuri` (see the
    module docstring). Returns the counts the tool prints:

    `{root, commits_walked, commits_replayed, commits_skipped, rows, rows_differing, rows_written,
      stamped_before, stamped_after, typed_before, typed_after, unmatched, dry_run}` — `stamped_*` = rows
    with a `changed_at`, `typed_*` = rows with a non-empty `ytypes`, `unmatched` = index rows the replay
    did not reach at the same kuri (left alone)."""
    target = repository.root_kuri(book_uuid)
    if not target:
        raise BackfillRefused(f"book {book_uuid} has no projection in this index — refresh it first")
    history, walked = _history_to(store, head_commit_kuri, target, max_commits)
    after, skipped = replay_chain(store, book_uuid, history)
    before = repository.book_facts(book_uuid)
    fields = ("ytypes",) + STAMP_FIELDS
    matched = {p: f for p, f in after.items() if p in before and before[p]["kuri"] == f["kuri"]}
    differing = {p: f for p, f in matched.items()
                 if any(before[p].get(k) != f.get(k) for k in fields + ("level1", "level2", "level3"))}
    written = 0 if dry_run else repository.put_row_facts(book_uuid, {
        p: {"kuri": f["kuri"], **{k: f.get(k) for k in fields}} for p, f in differing.items()})
    now = before if dry_run else repository.book_facts(book_uuid)
    return {"root": target, "commits_walked": walked, "commits_replayed": len(history),
            "commits_skipped": skipped, "rows": len(before), "rows_differing": len(differing),
            "rows_written": written,
            "stamped_before": _stamped(before), "stamped_after": _stamped(now),
            "typed_before": sum(1 for f in before.values() if f.get("ytypes")),
            "typed_after": sum(1 for f in now.values() if f.get("ytypes")),
            "unmatched": sorted(set(before) - set(matched)), "dry_run": dry_run}
