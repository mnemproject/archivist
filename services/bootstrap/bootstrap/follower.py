"""F1 (arch §7) — the follower loop: a permanent node tracking a channel.

On a channel's root change, the follower **syncs the content delta** (`sync_tree`, Merkle-pruned O(delta))
from a source host and **refreshes its lookup-path index** (loading the new root write-throughs the
projection), then advances its **watermark** — the repository's recorded root — so an unchanged channel is
`skip-if-current` (O(1)).

This composes with push-on-write (W2): when the writer already pushed the delta, the source store *is* the
local store, so `sync_tree` finds nothing to copy and the follower's job collapses to the index refresh —
exactly "confirm + index" rather than "fetch + index". For receivers the push didn't reach, the same path
pulls the delta. The cross-node source is a remote-backed store (the R2 read-through cache); the chain read
+ the source selection are injected, so this stays decoupled + unit-testable.
"""
from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Callable, Optional


@dataclass
class FollowOutcome:
    book_uuid: str
    root: Any            # the on-chain root after this poll (None if the channel has none)
    synced: int          # kuris copied by sync_tree (0 if already-present / pushed)
    skipped: bool        # True when already current (watermark hit) or no root on chain
    reason: str = ""
    unavailable: tuple = ()   # attested kuris the source could not produce (the missing node, logged)
    invalid: tuple = ()       # attested entries that were not content addresses (skipped unread)
    attested_error: str = ""  # why the attested pass did not run (no / failing listing); "" when it ran


class Follower:
    """Tracks channels and brings the local node up to each channel's on-chain root.

    Injected seams (keep this decoupled from the chain + content layers):
      - `current_root_for(channel_id) -> root_kuri|None` — e.g. `mnembook.channel_custodian_metadata`.
      - `source_for(book_uuid) -> store-like` — where to pull the delta from (a candidate host's
        remote-backed store; for a pushed delta this can be the local store → sync_tree is a no-op).
      - `store_for(book_uuid) -> ContentStore` — the local per-book store (the sync destination).
      - `repository` — the lookup-path index (its `root_kuri(book)` is the watermark).
      - `make_book(book_uuid, channel_id) -> TreeBook` — a TreeBook wired to `store_for`+`repository`;
        `load(root)` refreshes the projection.
      - `arikuris_for(channel_id) -> [kuri]` (optional) — e.g. `mnembook.list_arikuris`: the channel's
        ATTESTED kuris, which `sync_tree` copies when the local store lacks them. A sealed preservation-model
        record hides the names of the media and chunks it holds by address, so without this seam a follow
        brings the record and not its bytes. Omitted, the follower syncs the tree alone, as before.
    """

    def __init__(self, *, current_root_for: Callable[[int], Any], source_for: Callable[[str], Any],
                 store_for: Callable[[str], Any], repository: Any, make_book: Callable[[str, int], Any],
                 arikuris_for: Optional[Callable[[int], Any]] = None):
        self.current_root_for = current_root_for
        self.source_for = source_for
        self.store_for = store_for
        self.repository = repository
        self.make_book = make_book
        self.arikuris_for = arikuris_for
        # books followed WITHOUT the attested pass: owed it while current, retried with a capped backoff
        self._degraded = DegradedListings()

    def sync_once(self, book_uuid: str, channel_id: int) -> FollowOutcome:
        current = self.current_root_for(channel_id)
        if not current:
            return FollowOutcome(book_uuid, root=None, synced=0, skipped=True, reason="no root on chain")
        watermark = self.repository.root_kuri(book_uuid)
        if watermark == current:                              # watermark: already at this root
            if self.arikuris_for is not None and self._degraded.due(book_uuid):
                return self._retry_attested(book_uuid, channel_id, current)
            return FollowOutcome(book_uuid, root=current, synced=0, skipped=True, reason="already current")
        store = self.store_for(book_uuid)
        # The follower is DELTA-driven: it wakes on a root change and usually already holds the previous
        # root, where the serial walk's subtree short-circuit is the whole design (one `has()` per
        # unchanged subtree, never a read from a possibly-remote source). Only a follow that has nothing
        # to prune against — a book we have never synced — takes `sync_tree`'s parallel default.
        arikuris, attested_error = None, ""
        if self.arikuris_for is not None:
            # Wrapped: a listing that fails (a relay client holds no node) degrades to the tree-only
            # follow — recorded on the outcome and logged — and never costs the tree sync.
            arikuris, err = list_attested(SimpleNamespace(list_arikuris=self.arikuris_for), channel_id,
                                          book=book_uuid, covers=current, quiet=True)
            attested_error = err or ""
            if err:
                self._degraded.failed(book_uuid, err, book=book_uuid)
            else:
                self._degraded.ok(book_uuid)
        report = sync_tree(self.source_for(book_uuid), store, current,
                           concurrency=concurrency_for_delta(store, watermark), arikuris=arikuris,
                           book=book_uuid)
        self.make_book(book_uuid, channel_id).load(current)   # write-throughs the projection (index refresh)
        return FollowOutcome(book_uuid, root=current, synced=report.copied, skipped=False,
                             unavailable=report.unavailable, invalid=report.invalid,
                             attested_error=attested_error)

    def _retry_attested(self, book_uuid: str, channel_id: int, current: Any) -> FollowOutcome:
        """The owed attested pass for a book whose last follow landed the root without it (the listing
        was unavailable). The watermark would otherwise skip it with media missing until the root moved."""
        arikuris, err = list_attested(SimpleNamespace(list_arikuris=self.arikuris_for), channel_id,
                                      book=book_uuid, covers=current, quiet=True)
        if arikuris is None:
            self._degraded.failed(book_uuid, err or "", book=book_uuid)
            return FollowOutcome(book_uuid, root=current, synced=0, skipped=True, reason="already current",
                                 attested_error=err or "")
        rep = sync_attested(self.source_for(book_uuid), self.store_for(book_uuid), arikuris,
                            exclude=(current,), book=book_uuid)
        self._degraded.ok(book_uuid)
        return FollowOutcome(book_uuid, root=current, synced=rep.copied, skipped=False,
                             reason="attested retry", unavailable=rep.unavailable, invalid=rep.invalid)

    def sync_all(self, targets) -> list[FollowOutcome]:
        """Poll each `(book_uuid, channel_id)` once. A failing target doesn't stop the others."""
        out = []
        for book_uuid, channel_id in targets:
            try:
                out.append(self.sync_once(book_uuid, channel_id))
            except Exception as e:  # noqa: BLE001 — one bad channel shouldn't wedge the follower
                out.append(FollowOutcome(book_uuid, root=None, synced=0, skipped=True, reason=f"error: {e}"))
        return out


# late import keeps import cheap
from content.replicate import (DegradedListings, concurrency_for_delta, list_attested,  # noqa: E402
                               sync_attested, sync_tree)
