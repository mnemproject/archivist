"""Safe migration (move content between storage nodes) — copy, VERIFY, then delete. The one rule that
makes it safe: **never delete a blob from the source until the destination is confirmed complete +
intact.** So a migration can never lose data: a partial/failed copy leaves the source untouched.

Bidirectional by construction — `safe_migrate(remote, local, ...)` brings data home for offline storage;
`safe_migrate(local, remote, ...)` pushes it back. Builds on `replicate` (content-addressed copy +
completeness verification).

No cross-book hazard: storage is namespaced PER BOOK (each book's content store is rooted at its
bookUUID), so a book's blobs are isolated — deleting/migrating one book never orphans another book's
content. (Within a book, content-addressing still dedups; across books there is no sharing, so no
reference-counting is needed — pass that book's store as `src`.)
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .replicate import (ReplicationReport, _valid_attested, attested_coverage_error, copy_missing,
                        manifest, sync_attested, verify_present)
from .store import ContentStore


@dataclass(frozen=True)
class MigrationReport:
    """The outcome of a migration. `done` is True only when the destination verified complete AND the
    source blobs were then deleted. If the destination was incomplete, `deleted` is empty and `blocked`
    holds the missing kuris — the source was left fully intact (no data loss)."""

    replicated: ReplicationReport
    deleted: list[str]
    blocked: list[str]
    # Why the migration REFUSED before copying anything (a content book whose attested set could not be
    # listed). Non-empty ⇒ nothing was copied or deleted.
    refused: str = ""
    # The attested pass (`safe_migrate(attested=...)`): kuris the source could not produce, entries that
    # were not content addresses (skipped unread), and how many attested kuris were verified at dest.
    attested_unavailable: list = field(default_factory=list)
    attested_invalid: list = field(default_factory=list)
    attested_verified: int = 0

    @property
    def done(self) -> bool:
        return not self.refused and not self.blocked and bool(self.replicated.complete)


def safe_migrate(src: ContentStore, dest: ContentStore, *, root_kuri: str | None = None,
                 history_head: str | None = None, arikuris=None,
                 home_book_uuid: str | None = None, attested=None,
                 require_attested: bool = False, attested_note: str = "") -> MigrationReport:
    """Move a book's content src -> dest: copy, verify the destination is complete + intact, then — and
    ONLY then — delete those kuris from the source. If the destination is not verifiably complete, delete
    NOTHING (the source stays whole). Returns what was deleted, or the missing set that blocked it.

    Pass `home_book_uuid` (a CONTENT book) so the manifest is **content-aware** — it includes the sealed
    media blobs, not just the tree. WITHOUT it a content-book migrate would copy only the structure, verify
    'complete', then DELETE the source — orphaning the blobs and split-braining the book (tree on the dest,
    bytes on the source, servable from neither). Omit it only for an index book of shortcuts.

    **`attested`** — the channel's chain-attested kuris (`replicate.list_attested`). A preservation-model
    record is SEALED, so the media and chunks it names by address are invisible to the manifest's walk:
    without this a move deleted the records from the source while their media stayed behind on a medium
    the caller then marks decommissioned. With it, BEFORE anything is deleted:
      1. the attested set is copied CHILD-FIRST (`sync_attested` — malformed entries skipped unread, an
         attested folder lands only with its closure, a source miss reported rather than raised);
      2. every well-formed attested kuri is VERIFIED at the destination by a full read-back;
      3. any one unverified — missing at dest, or unavailable at the source — BLOCKS EVERY DELETE.
    Only then is the delete set (the manifest plus the verified attested kuris) released, and it is
    asserted to be a subset of what was verified.

    **`require_attested=True` with `attested=None` REFUSES** — no copy, no delete — with `attested_note`
    as the reason: the caller (a content book) could not list what it must move. It also refuses a set
    that does not include `root_kuri` (`attested_coverage_error`): the anchored root is always an arikuri,
    so a set without it is an empty listing or another channel's, and "verifying" it proves nothing."""
    if require_attested and attested is None:
        return MigrationReport(replicated=ReplicationReport(expected=0, copied=0, missing=[]), deleted=[],
                               blocked=[], refused=attested_note or "the attested set is required and "
                               "was not supplied: a sealed record's media cannot be verified")
    if require_attested and not root_kuri:
        # The coverage check needs the anchored root: without one, a set cannot be shown to be this book's.
        return MigrationReport(replicated=ReplicationReport(expected=0, copied=0, missing=[]), deleted=[],
                               blocked=[], refused="refused to migrate: require_attested needs root_kuri — "
                               "without the anchored root the attested set cannot be shown to be this book's")
    cov = attested_coverage_error(attested, root_kuri) if require_attested else None
    if cov:   # a set that SUCCEEDED but is not this book's (empty, or the wrong channel): fail closed
        return MigrationReport(replicated=ReplicationReport(expected=0, copied=0, missing=[]), deleted=[],
                               blocked=[], refused=f"refused to migrate: {cov}")
    unavailable: list = []
    invalid: list = []
    wanted: list = []
    if attested is not None:
        att = sync_attested(src, dest, attested, home_book_uuid=home_book_uuid,
                            exclude=(), book=home_book_uuid)          # child-first, BEFORE any delete
        unavailable, invalid = list(att.unavailable), list(att.invalid)
        wanted = [k for k in dict.fromkeys(a for a in attested if isinstance(a, str)) if _valid_attested(k)]
    kuris = manifest(src, root_kuri=root_kuri, history_head=history_head, arikuris=arikuris,
                     home_book_uuid=home_book_uuid)
    copied = copy_missing(src, dest, kuris)
    missing = verify_present(dest, kuris)
    att_missing = verify_present(dest, wanted) | set(unavailable)    # a full read-back of each one
    report = ReplicationReport(expected=len(kuris), copied=len(copied), missing=sorted(missing))
    extra = dict(attested_unavailable=sorted(unavailable), attested_invalid=sorted(invalid),
                 attested_verified=len(set(wanted) - att_missing))
    if missing or att_missing:
        return MigrationReport(replicated=report, deleted=[], blocked=sorted(missing | att_missing),
                               **extra)                               # refuse to delete ANYTHING
    # Everything released was just verified at dest: the manifest (`missing` empty) and each attested kuri
    # (`att_missing` empty). Checked explicitly, not with `assert`, so it survives `python -O`.
    verified = (set(kuris) - missing) | (set(wanted) - att_missing)
    release = sorted(set(kuris) | set(wanted))
    if not set(release) <= verified:                                  # unreachable by construction
        raise RuntimeError("safe_migrate: refusing to release kuris not verified at the destination")
    for kuri in release:                    # destination verified complete -> safe to delete from source
        src.delete(kuri)
    return MigrationReport(replicated=report, deleted=release, blocked=[], **extra)
