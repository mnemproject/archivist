"""Continuous storage sync (the sync worker) — keep a set of storage nodes converged for the long term.

Lives in `bootstrap` (the assembly layer that already wires content + mnembook + the per-book stores,
like `Stack`); extractable to a standalone `services/sync` deployable when a node needs to run it alone.

For each target `(book, channel, src_store, dest_store)` a cycle: read the book's CURRENT root from the
chain, and `sync_tree(src, dest, root)` — EXCEPT it skips entirely when the destination already holds the
root. That skip is the elegant part: by content-addressing + `sync_tree`'s bottom-up writes, a
destination that has the root has the WHOLE tree — so the root's presence at the dest IS the watermark,
and an unchanged book costs one `has()` (O(1)), a changed one costs O(delta). No separate watermark store.

`run_forever` is the daemon loop (a cron firing `sync_once` works just as well); injected `sleep` +
`should_stop` keep it testable. Bidirectional — a target's src/dest can point either way.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

from content.replicate import DegradedListings, SyncReport, list_attested, sync_attested, sync_tree

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class SyncTarget:
    """One replication edge: keep `dest` holding `book`'s content, pulled from `src`.

    `backfill_attested`: run the attested pass ONCE (per `Replicator`) even when `dest` already holds the
    root. The root watermark otherwise skips such a replica forever — and an archival book's root never
    moves — so a replica made before attested copying existed never receives the media its sealed records
    name. One cycle with the flag heals it; later cycles are the ordinary O(1) watermark skip.

    "Once" is per `Replicator` INSTANCE (held in memory): a restarted worker runs the pass once more, and a
    backfill that found `unavailable` kuris is still marked done — they are reported and logged, and are
    retried only by the next restart (or a root change)."""

    book_uuid: str
    channel_id: int
    src: Any   # ContentStore (source node)
    dest: Any  # ContentStore (node to keep converged)
    backfill_attested: bool = False


@dataclass(frozen=True)
class SyncOutcome:
    book_uuid: str
    root: Optional[str]
    skipped: bool                 # dest already held the root (the content-addressed watermark) / nothing filed
    report: Optional[SyncReport]  # the Merkle-pruned sync result when a sync ran (`unavailable` / `invalid` on it)
    # Why the ATTESTED pass did not run on a sync that did (the arikuri listing was unavailable: no read on
    # this chain client, or it raised) — the tree alone replicated. None when it ran, or no sync ran.
    attested_error: Optional[str] = None
    error: Optional[str] = None   # the exception a target raised (recorded as skipped, retried next cycle)


class Replicator:
    """Keeps storage nodes converged. `mnembook` is duck-typed (`channel_custodian_metadata(channel_id)`
    → the current root, and `list_arikuris(channel_id)` → the attested kuris, when it can). O(delta) tree
    work per changed cycle and O(1) when a book is unchanged — plus, on a changed cycle, one listing of the
    channel's whole arikuri set and a (batched where the store can) presence check per entry.

    A replica synced before the attested pass existed holds its root but may lack sealed records' media;
    the watermark skips it until the root next moves. `SyncTarget(backfill_attested=True)` heals it on the
    next cycle without waiting for one."""

    def __init__(self, mnembook: Any, targets: list[SyncTarget]):
        self.mnembook = mnembook
        self.targets = list(targets)
        self._backfilled: set = set()
        # Targets whose last sync landed the root WITHOUT the attested pass (the listing was unavailable):
        # the root watermark would skip them from now on with media missing, so they are OWED the attested
        # pass alone — retried with a capped exponential backoff, and warned about once per reason.
        self._degraded = DegradedListings()

    def _attested(self, t: SyncTarget, root: str):
        # quiet: a failure is logged by `_degraded`, once per reason, not on every cycle
        return list_attested(self.mnembook, t.channel_id, book=t.book_uuid, covers=root, quiet=True)

    @staticmethod
    def _key(t: SyncTarget) -> tuple:
        return (t.book_uuid, t.channel_id, id(t.src), id(t.dest))

    def sync_target(self, t: SyncTarget) -> SyncOutcome:
        root = self.mnembook.channel_custodian_metadata(t.channel_id)
        if not root:
            return SyncOutcome(t.book_uuid, None, skipped=True, report=None)   # nothing filed yet
        key = self._key(t)
        if t.dest.has(root):
            backfill = t.backfill_attested and key not in self._backfilled
            if backfill or self._degraded.due(key):
                # THE ONE-SHOT HEAL (a backfill, or a due retry of a degraded sync): the root is here, the
                # attested blobs may not be. A listing that fails again leaves the target owed (backed off).
                arikuris, err = self._attested(t, root)
                if arikuris is None:
                    self._degraded.failed(key, err or "", book=t.book_uuid)
                    return SyncOutcome(t.book_uuid, root, skipped=True, report=None, attested_error=err)
                rep = sync_attested(t.src, t.dest, arikuris, exclude=(root,), book=t.book_uuid)
                self._backfilled.add(key)
                self._degraded.ok(key)
                return SyncOutcome(t.book_uuid, root, skipped=False, report=rep)
            return SyncOutcome(t.book_uuid, root, skipped=True, report=None)   # already converged (watermark)
        # EXPLICITLY serial. `sync_tree`'s default is now a worker pool, which pays when a full closure
        # crosses a network; this worker instead runs EVERY cycle over EVERY target to converge a delta,
        # and it holds no prior root to prune against — the parallel coordinator would plan (and read from
        # `src`) the whole tree each cycle, turning an O(delta) converger into an O(total) one. A deliberate
        # full copy has its own tool (`Stack.replicate_book` → `ReplicationProject`, which does run the
        # pool). Give this worker a prior-root watermark on `SyncTarget` and it could decide per cycle
        # (`replicate.concurrency_for_delta`); until it has one, the safe default here is the old one.
        # The ATTESTED kuris too: a preservation-model record is sealed, so the media and chunk kuris it
        # names are invisible to the tree walk and only the chain's arikuri set lists them. `sync_tree`
        # copies the ones `dest` lacks BEFORE the root, so the root-present watermark above still means
        # "everything attested is here". A listing that is UNAVAILABLE (a relay client holds no node and
        # raises for it) degrades to the tree-only sync main always ran — recorded and logged, never a skip.
        arikuris, err = self._attested(t, root)
        report = sync_tree(t.src, t.dest, root, concurrency=1, arikuris=arikuris, book=t.book_uuid)
        if err:
            self._degraded.failed(key, err, book=t.book_uuid)   # owed: retried alone, backed off
        else:
            self._degraded.ok(key)
        return SyncOutcome(t.book_uuid, root, skipped=False, report=report, attested_error=err)

    def sync_once(self) -> list[SyncOutcome]:
        """One pass over every target. A target that raises is isolated (recorded as skipped) so one bad
        node doesn't stall the rest."""
        out: list[SyncOutcome] = []
        for t in self.targets:
            try:
                out.append(self.sync_target(t))
            except Exception as e:  # noqa: BLE001 — keep the worker alive; this node retries next cycle
                log.warning("replicator: book %s: sync failed, retrying next cycle: %s: %s",
                            t.book_uuid, type(e).__name__, e)
                out.append(SyncOutcome(t.book_uuid, None, skipped=True, report=None,
                                       error=f"{type(e).__name__}: {e}"))
        return out

    def run_forever(self, interval_seconds: float, *, sleep: Callable[[float], None] = time.sleep,
                    should_stop: Callable[[], bool] = lambda: False) -> int:
        """Loop `sync_once` every `interval_seconds` until `should_stop()`. Returns the number of cycles
        run. (A cron firing `sync_once` is an equivalent deployment.)"""
        cycles = 0
        while not should_stop():
            self.sync_once()
            cycles += 1
            if should_stop():
                break
            sleep(interval_seconds)
        return cycles
