"""The ARCHIVE-ENTRY sync lane: `sync_archive_entries` run on a schedule, inside the ordinary tick (O17 R3b).

An `archive` / `activate` writes the ledger first and the namespace-book copies second. A second write that
fails leaves the act done with `children_entry: "pending"`, and anything archived before R3b has no copy at all.
`sync_archive_entries` (custodian-toolbox) rewrites every copy that disagrees with the ledger; it is idempotent.

OFF BY DEFAULT. The backfill of an entry archived before R3b copies the state's `reason` from the custodian's
private ch1 ledger into a namespace book every member reads. Turning this on is the person's decision:
`AUTOAPPROVER_ARCHIVE_SYNC_SECONDS=<seconds>` (at least MIN_INTERVAL_SECONDS). Unset, `0`, `false`, `off`, `no`
→ off. The person should read `sync_archive_entries` with `dry_run` first.

It is NOT `deliver_seated_keys`: keys travel on request (`request_keys`), and that tool stays a manual bulk tool.

The lane runs at the END of the cycle (processor step 0e), so a slow run never holds requests. The tool is injected
(`run`, called as `run(dry_run=False)`), so the lane stays import-light and the tests drive it with a fake.
A fault or refusal is reported, never stops the cycle, and is retried with an exponential backoff (60 s, 120 s, …)
capped at the interval: a permanent configuration refusal does not hit the chain every minute.
"""
from __future__ import annotations

import logging
import re
import time
from typing import Any, Callable, Optional

log = logging.getLogger("autoapprover.archive_sync")

MIN_INTERVAL_SECONDS = 300
RETRY_SECONDS = 60
ENV = "AUTOAPPROVER_ARCHIVE_SYNC_SECONDS"
_OFF_WORDS = {"0", "false", "off", "no"}


def interval_from_env(environ: Any) -> tuple[int, str]:
    """`(seconds, why)` from `AUTOAPPROVER_ARCHIVE_SYNC_SECONDS`. 0 means off, and `why` says so. A number below
    MIN_INTERVAL_SECONDS is raised to it."""
    raw = (environ.get(ENV) or "").strip().lower()
    if not raw:
        return 0, f"off: {ENV} is not set (opt-in)"
    if raw in _OFF_WORDS:
        return 0, f"off: {ENV}={raw}"
    if not re.fullmatch(r"[0-9]+", raw):
        return 0, f"off: {ENV} is not a whole number of seconds"
    return max(int(raw), MIN_INTERVAL_SECONDS), "on"


def archive_sync_lane_from_env(environ: Any, seat_registry: Optional[dict], dispatch: Callable, ctx: Any,
                               clock: Optional[Callable[[], float]] = None) -> tuple[Optional["ArchiveSyncLane"], str]:
    """The live wiring: `(lane or None, why)`. Needs the opt-in interval AND the ch1 seating record (the ledger it
    compares the namespace books with). The only tool it ever dispatches is `sync_archive_entries`."""
    seconds, why = interval_from_env(environ)
    if seconds <= 0:
        return None, why
    if not seat_registry:
        return None, "off: no ch1 seating record (AUTOAPPROVER_SEAT_REGISTRY)"
    deployment = {k: seat_registry[k] for k in ("custodian_principal_book", "custodian_principal_channel")
                  if seat_registry.get(k)}

    def run(*, dry_run: bool) -> dict:
        return dispatch("sync_archive_entries", ctx, {"dry_run": dry_run, "deployment": dict(deployment)})
    return ArchiveSyncLane(run=run, interval_seconds=seconds, clock=clock), f"on, every {seconds}s"


class ArchiveSyncLane:
    def __init__(self, *, run: Callable[..., dict], interval_seconds: int,
                 clock: Optional[Callable[[], float]] = None) -> None:
        self._run = run
        self._interval = int(interval_seconds)
        self._clock = clock or time.monotonic
        self._due: Optional[float] = None             # None → due at the first tick (a restart runs once)
        self._failures = 0

    def _back_off(self, now: float) -> None:
        self._failures += 1
        wait = min(RETRY_SECONDS * 2 ** (self._failures - 1), self._interval)
        self._due = now + wait

    def drain(self) -> dict:
        """One tick's share: run the sync when it is due. → `{"ran", "written", "written_channels", "errors"}`;
        `written` counts the namespace books rewritten. Writes (dry_run=False) with the loop's custodian key."""
        out: dict = {"ran": False, "skipped": 0, "written": 0, "written_channels": [], "errors": []}
        if self._interval <= 0:
            return out
        now = self._clock()
        if self._due is not None and now < self._due:
            return out
        out["ran"] = True
        try:
            res = self._run(dry_run=False) or {}
        except Exception as exc:  # noqa: BLE001 — a fault must not stop the cycle
            msg = f"archive sync: {type(exc).__name__}: {exc}"
            out["errors"].append({"uuid": None, "error": msg})
            log.warning(msg)
            self._back_off(now)
            return out
        if res.get("status") == "routed":
            msg = f"archive sync routed: {res.get('reason')}"
            out["errors"].append({"uuid": None, "error": msg})
            log.warning(msg)
            self._back_off(now)
            return out
        skipped = res.get("skipped") or []
        if skipped:
            # the tool stays `done` when it left something for the next run (a ledger moved under it, a book it
            # could not pin): NOT finished. Run again soon, on the same backoff as a refusal.
            self._back_off(now)
        else:
            self._failures = 0
            self._due = now + self._interval          # a finished run (even with failed books) waits an interval
        written = res.get("written") or []
        out["written"] = len(written)
        out["written_channels"] = [{"namespace_channel": w.get("namespace_channel"), "anchor": w.get("anchor")}
                                   for w in written]
        for w in out["written_channels"]:
            log.warning("archive sync wrote %s (anchor %s)", w["namespace_channel"], w["anchor"])
        for f in res.get("failed") or []:
            msg = f"archive sync failed on {f.get('namespace_channel')}: {f.get('reason')}"
            out["errors"].append({"uuid": None, "error": msg})
            log.warning(msg)
        if skipped:
            log.warning("archive sync skipped %d item(s); running again soon", len(skipped))
            out["skipped"] = len(skipped)
        return out
