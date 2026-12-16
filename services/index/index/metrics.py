"""Per-channel request metrics (Stage 3 observability): a monotonic-since-start count of every
book-scoped verdict the index computes, bucketed by the book's CHANNEL — the raw input the custodian's
hotspot detector diffs across two `/metrics` scrapes.

Design invariants this module holds:

- **It counts the verdicts THIS index computes, nothing else.** A request rejected by the routing
  421 pre-gate (`routing.py`) raises BEFORE the handler reaches its `metrics.record(...)`
  call — so a misdirected book is never counted here. That is deliberate: a 421 says "not my
  channel", so its traffic belongs to whichever index the channel is published to, not this one. Only
  the ok/deny that pass the pre-gate and reach the ACL verdict land in these counters.
- **`record()` never raises.** A metrics bug must never turn a successful authorize into a 500 — the
  whole body is wrapped, and a failure is silently dropped (an uncounted request is a lost data point,
  never a lost read).
- **Single-worker by design.** The runtime serves `uvicorn.run(app_object)` — one process, one set of
  in-process counters (it also shares one SQLite connection). FastAPI runs the sync `def` handlers on
  an AnyIO threadpool, so increments race across threads; one `threading.Lock` around `record`/`drain`
  serializes them (a dict bump under a lock is nanoseconds against a request that mints + signs a
  capability — no measurable contention). If the index ever grows to workers>1, per-process counters
  stop being the whole picture and the flush table (repository.py `request_metrics`) becomes the merge
  point — but `uvicorn.run` with an app OBJECT cannot spawn workers, so that is a future change, not a
  live gap.
- **Unresolved book→channel counts under `channel_id = None`.** When `channel_of` returns `None` (an
  ACL fail-closed window, or a book the index can't yet map) the traffic still counts — bucketed under
  the null channel. That bucket is exactly what the custodian wants to SEE during an outage (a flood of
  denies against a channel the projection can't resolve), not silently discard.
"""
from __future__ import annotations

import threading
import time
from typing import Callable, Optional

ENDPOINT_CLASSES = ("read", "write", "list", "list_unsigned", "resolve", "resolve_unsigned",
                    "recent", "recent_unsigned")   # read=capability mints; write=PUT mints/ingest/projection; list=navigation (incl. GET /folders); list_unsigned=accept-both legacy /list (B1 transition, watch it drain to 0); resolve/resolve_unsigned=the same gate on POST /resolve; recent/recent_unsigned=the same gate on GET /recent (INDEX_REQUIRE_LIST_AUTH refuses every unsigned class)
OUTCOMES = ("ok", "deny")


class MetricsRecorder:
    """In-process per-channel request counters. `channel_of` is the SAME memoizing wrapper the
    authorizer/resolver hold (built once in `runtime.build_index_app`), so bucketing a request by its
    channel adds ZERO chain reads — the binding was already resolved to serve the request."""

    def __init__(self, *, channel_of: Callable[[str], Optional[int]],
                 clock: Callable[[], float] = time.time) -> None:
        self._channel_of = channel_of
        self._clock = clock
        self._lock = threading.Lock()
        # (channel_id | None, book_uuid, endpoint_class, outcome) -> count. Monotonic since start —
        # NEVER reset, because the hotspot detector's contract is "diff two scrapes of
        # requests.channels[cid].total"; a reset mid-window would hand it a negative diff. The flusher
        # persists DELTAS against `_flushed` (the high-water mark of what already reached the durable
        # table) instead of resetting (see drain()).
        self._counters: dict[tuple[Optional[int], str, str, str], int] = {}
        self._flushed: dict[tuple[Optional[int], str, str, str], int] = {}
        self._started_at = self._clock()

    @property
    def started_at(self) -> float:
        return self._started_at

    def record(self, book_uuid: str, endpoint_class: str, ok: bool) -> None:
        """Count one verdict. NEVER raises — a metrics failure drops the data point, never the request."""
        try:
            channel_id = self._channel_of(book_uuid)
            outcome = "ok" if ok else "deny"
            key = (channel_id, str(book_uuid), str(endpoint_class), outcome)
            with self._lock:
                self._counters[key] = self._counters.get(key, 0) + 1
        except Exception:  # noqa: BLE001 — an instrumentation bug must not 500 an authorize
            pass

    def snapshot(self) -> dict:
        """The `/metrics` `requests` section: since-start counters rolled up by channel then book. The
        null channel renders under the JSON key "null" (a dict key must be a string) — the hotspot
        detector reads it back as the unresolved-book bucket."""
        with self._lock:
            rows = list(self._counters.items())
        channels: dict[str, dict] = {}
        total = 0
        for (channel_id, book_uuid, endpoint_class, outcome), count in rows:
            ckey = "null" if channel_id is None else str(channel_id)
            ch = channels.setdefault(ckey, {
                "book_uuids": set(),
                "read": {"ok": 0, "deny": 0}, "write": {"ok": 0, "deny": 0},
                "list": {"ok": 0, "deny": 0}, "list_unsigned": {"ok": 0, "deny": 0}, "total": 0})
            ch["book_uuids"].add(book_uuid)
            ch.setdefault(endpoint_class, {"ok": 0, "deny": 0})[outcome] += count   # tolerate any class → never 500 /metrics
            ch["total"] += count
            total += count
        # freeze the book_uuid sets to sorted lists (deterministic render; the caller may drop them per
        # INDEX_METRICS_PUBLIC — see runtime.py's /metrics assembly, design risk #4)
        for ch in channels.values():
            ch["book_uuids"] = sorted(ch["book_uuids"])
        return {"total": total, "channels": channels}

    def _delta_rows(self) -> list[dict]:
        """Delta rows (counters above the flushed high-water mark). Caller holds the lock."""
        return [{"channel_id": cid, "book_uuid": book, "endpoint_class": ec,
                 "outcome": outcome, "count": count - self._flushed.get((cid, book, ec, outcome), 0)}
                for (cid, book, ec, outcome), count in self._counters.items()
                if count > self._flushed.get((cid, book, ec, outcome), 0)]

    def drain(self) -> list[dict]:
        """Atomically return the NOT-YET-PERSISTED delta rows for the flusher and advance the flushed
        high-water mark — the counters themselves are never reset (snapshot() stays monotonic since
        start, the detector contract). Advance-under-lock means no increment between the read and the
        mark is lost (a `record()` that beats the lock lands in this drain; one that loses it lands in
        the next). If the flusher's durable write then FAILS, that interval's delta is lost from the
        `persisted` table (the design's accepted loss) — but never from the live snapshot."""
        with self._lock:
            rows = self._delta_rows()
            self._flushed = dict(self._counters)
        return rows

    def pending(self) -> list[dict]:
        """The unflushed tail — same rows drain() would return, WITHOUT advancing the mark. The
        /metrics `persisted` section adds this to the durable table's totals so 'totals across
        restarts' is live to the second, not stale by up to one flush interval."""
        with self._lock:
            return self._delta_rows()
