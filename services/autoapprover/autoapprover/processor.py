"""The request-loop cycle — one tick of the auto-approver.

Per cycle (`run_cycle`):
  0. DRAIN the remote ingest spool (an injected `drain()` callable — spool mechanics stay injectable;
     the live wiring passes ops/ingest.py's drain, tests pass a no-op / counting fake).
  1. READ pending ch4 requests in the WINDOW: from one day before the high-water mark, minus the ones
     already handled there — `request_book.list_requests(status="pending", since=<day>,
     exclude_uuids=<handled>)`. (Not strictly after the last leaf: see `Cursor`.)
  2. For each request run the PURE DECISION (decision.decide, reusing physical.policy.match_policy).
  3. EXECUTE (AUTO) via execute.Executor, ROUTE via intelligence.IntelligenceRouter, or REJECT.
  4. ADVANCE the request status (pending -> done / in_progress / rejected). ROUTE leaves it pending
     (the intelligence/human loop owns it) — it is NOT advanced.
  5. APPEND to the session log (state book).
  6. Advance the high-water mark and record what was handled (so the next tick reads O(window + new),
     not O(total), and never handles a request twice).

All collaborators are duck-typed → `test_processor` drives a full cycle with fakes, offline. The
decision + policy layer is substrate-free; the executor's chain/stack seams are the only live parts.
"""
from __future__ import annotations

import threading

from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Callable, Optional

from physical.inventory import RequestChangedConcurrently

from .decision import Decision, Outcome, decide
from .execute import NARROW_AUTO_KINDS, SUPPORTED_KINDS, ExecStatus, Executor
from .intelligence import IntelligenceRouter
from .state import Cursor, CursorStore, StateBook

# How far behind its high-water mark the loop re-reads. A request leaf is `requests/<YYYY-MM>/<DD>/<uuid>.yobj`
# and `list_requests` orders by that path, so arrival order is NOT path order: a request filed later on the
# mark's day with a lower uuid, or created before midnight and anchored after the loop moved into the next
# day, sits BEHIND the mark. Re-reading the mark's day and the day before catches both. A request anchored
# more than a day after a NEWER one is still outside the window (docs: finding a stuck request).
LOOKBACK_DAYS = 1


def _day(created_at: Optional[str]) -> Optional[str]:
    """The shard day `YYYY-MM-DD` of a request's `created_at` (the leaf's date key), or None."""
    return created_at[:10] if created_at and len(created_at) >= 10 else None


def _window_start(day: Optional[str]) -> Optional[str]:
    """The first shard day the loop re-reads for a high-water mark on `day` (None → read everything)."""
    if day is None:
        return None
    return (date.fromisoformat(day) - timedelta(days=LOOKBACK_DAYS)).isoformat()


@dataclass
class CycleReport:
    drained: int = 0
    restores_filed: int = 0       # restore requests drained from the intake and filed (step 0c)
    archive_entries_written: int = 0   # namespace books the archive-entry sync rewrote (step 0e)
    archive_entries_books: list = field(default_factory=list)   # [{namespace_channel, anchor}] for the session log
    listeners_seated: int = 0     # self-invited machines the narrow listener rule seated as listeners (step 0f)
    addresses_seated: int = 0     # addresses the custodian had approved by hand, let in without a second approval (0f2)
    seat_terms_expired: int = 0   # seats the seat-terms lane removed at their term (step 0g)
    seat_terms_already_off: int = 0   # due terms it closed because the seat was already off (nothing removed)
    seat_terms_paused: bool = False   # the custodian's stop switch held the seat-terms lane this tick
    seat_terms_overdue: list = field(default_factory=list)   # overdue items RAISED this tick (still on 1 h after)
    delegated: Optional[dict] = None   # the delegated-asks lane's tick ({mode, evaluated, approved}); None = lane off
    agent_notes: Optional[dict] = None  # the agent-notes lane's tick ({mode, evaluated, routed}); None = lane off
    seen: int = 0
    auto_done: int = 0            # grant_balance fully fulfilled
    auto_delivered: int = 0       # book grant + key auto-delivered to a verified principal (done)
    auto_in_progress: int = 0     # book grants -> in_progress + seal_task (delivery deferred)
    routed: int = 0
    rejected: int = 0
    deferred: int = 0             # pending-but-not-yet-FINALIZED: held back this tick (retried next cycle)
    superseded: int = 0           # decided elsewhere while this tick worked on it: the other decision stands
    errors: list = field(default_factory=list)
    decisions: list = field(default_factory=list)   # [(uuid, outcome, reason)] for the session log
    left_to_a_person: list = field(default_factory=list)   # request books this loop may not write to, so did not read

    def as_dict(self) -> dict:
        out = self._as_dict()
        if self.delegated is not None:            # only when the lane ran: off, the report is what it always was
            out["delegated_asks"] = self.delegated
        if self.agent_notes is not None:          # likewise: only when the lane ran
            out["agent_notes"] = self.agent_notes
        if self.left_to_a_person:                 # likewise: only when there is one
            out["left_to_a_person"] = self.left_to_a_person
        return out

    def _as_dict(self) -> dict:
        return {"drained": self.drained, "restores_filed": self.restores_filed,
                "archive_entries_written": self.archive_entries_written,
                "archive_entries_books": self.archive_entries_books, "listeners_seated": self.listeners_seated,
                "addresses_seated": self.addresses_seated,
                "seat_terms_expired": self.seat_terms_expired, "seat_terms_already_off": self.seat_terms_already_off,
                "seat_terms_paused": self.seat_terms_paused,
                "seat_terms_overdue": self.seat_terms_overdue,
                "seen": self.seen, "auto_done": self.auto_done,
                "auto_delivered": self.auto_delivered, "auto_in_progress": self.auto_in_progress,
                "routed": self.routed, "rejected": self.rejected, "deferred": self.deferred,
                "superseded": self.superseded,
                "errors": self.errors}


@dataclass(frozen=True)
class RequestLane:
    """One request book, and what is particular to it: the `executor` built over THIS book (it proves who filed an ask
    by this book's commits, and settles leaves in it), and the cursor of what was handled in it. A cursor is a place in
    one book's paths, so two books never share one."""
    book: Any
    executor: Executor
    cursor_store: CursorStore
    requester_ids_for: Optional[Callable[[dict], set]] = None

    @property
    def uuid(self) -> Optional[str]:
        return getattr(self.book, "book_uuid", None)


class RequestProcessor:
    """Runs the request-loop cycle. Injected collaborators (all duck-typed):

      - `request_book` — a `physical.inventory.PrincipalBook` (list_requests / update_request_status).
      - `policy_book`  — the OPERATOR's principal book (list_policies) — the allowlist source. May be
                         the same object as request_book, or a distinct book; kept separate as a seam.
      - `executor`     — execute.Executor (the AUTO actuator over the custodian's local key).
      - `router`       — intelligence.IntelligenceRouter (the ROUTE actuator).
      - `cursor_store` — state.CursorStore (durable resume watermark).
      - `state`        — state.StateBook (session log lives here).
      - `drain`        — a callable that drains the ingest spool; returns an int count (default no-op).
      - `now`          — a callable -> ISO 'today' string (the caller owns the clock; tests pin it).
      - `signer`       — the custodian's local key passed to update_request_status (advancing status is
                         a content commit signed by the custodian's own key).
      - `more_lanes`   — a callable -> the OTHER request books (`RequestLane`s: an operator's own book), asked every
                         cycle. They run after the shared book, in the same cycle and under the same lock: one writer.
                         One that cannot be read is reported and skipped; its cursor and the other books are untouched.
    """

    def __init__(self, *, request_book: Any, policy_book: Any, executor: Executor,
                 router: IntelligenceRouter, cursor_store: CursorStore, state: StateBook,
                 signer: Any, now: Callable[[], str],
                 drain: Optional[Callable[[], int]] = None,
                 restore_drain: Optional[Callable[[], int]] = None,
                 address_kind_drain: Optional[Callable[[], Any]] = None,
                 machine_requests_drain: Optional[Callable[[], Any]] = None,
                 deposit_push_drain: Optional[Callable[[], Any]] = None,
                 archive_sync_drain: Optional[Callable[[], Any]] = None,
                 machine_listener_drain: Optional[Callable[[], Any]] = None,
                 address_invite_drain: Optional[Callable[[], Any]] = None,
                 seat_terms_drain: Optional[Callable[[], Any]] = None,
                 delegated_asks_drain: Optional[Callable[[], Any]] = None,
                 agent_notes_drain: Optional[Callable[[], Any]] = None,
                 requester_ids_for: Optional[Callable[[dict], set]] = None,
                 more_lanes: Optional[Callable[[], Any]] = None,
                 supported_kinds: frozenset = SUPPORTED_KINDS) -> None:
        self._acted: Optional[str] = None            # uuid the executor carried out this tick (see run loop)
        self._requests = request_book
        self._shared = RequestLane(request_book, executor, cursor_store, requester_ids_for)
        self._more_lanes = more_lanes
        self._request_books: frozenset = frozenset({self._shared.uuid} - {None})     # every one known so far
        self._book_cursors: dict = {}
        self._all_books_known = more_lanes is None   # the list was read in full at least once
        self._policies = policy_book
        self._router = router
        self._state = state
        self._signer = signer
        self._now = now
        self._drain = drain or (lambda: 0)
        self._restore_drain = restore_drain or (lambda: 0)
        self._address_kind_drain = address_kind_drain
        self._machine_requests_drain = machine_requests_drain
        self._deposit_push_drain = deposit_push_drain
        self._archive_sync_drain = archive_sync_drain
        self._machine_listener_drain = machine_listener_drain
        self._address_invite_drain = address_invite_drain
        self._seat_terms_drain = seat_terms_drain
        self._delegated_asks_drain = delegated_asks_drain
        self._agent_notes_drain = agent_notes_drain
        self._supported = supported_kinds
        self._lock = threading.Lock()

    def run_cycle(self) -> CycleReport:
        # SERIALIZE: only one cycle at a time. A cycle fulfils a request as a SEQUENCE of extrinsics from
        # ONE signing account (create_book, grant, deliver, status) — two overlapping cycles race the
        # account's nonce ("Priority too low to replace" / "Transaction is outdated") and can even create
        # DUPLICATE books. The trigger cadence (ticker / webhook) can fire faster than a fulfilment takes,
        # so a non-blocking lock DROPS the overlapping tick (the next tick resumes any still-pending work).
        if not self._lock.acquire(blocking=False):
            report = CycleReport()
            report.errors.append({"uuid": None, "error": "cycle already in progress — tick skipped"})
            return report
        try:
            return self._run_cycle_locked()
        finally:
            self._lock.release()

    def _run_cycle_locked(self) -> CycleReport:
        report = CycleReport()
        at = self._now()

        # (0) drain the remote ingest spool (mechanics injected).
        report.drained = int(self._drain() or 0)

        # (0c) the RESTORE lane (docs/intake-restore-lane-plan.md): pull signed restore requests from the public
        # intake, re-verify them, and FILE each into the request book, so this same cycle decides it below.
        # A fault here must not stop the cycle (the intake may be down; the book's own requests still run).
        try:
            drained = self._restore_drain() or 0
            if isinstance(drained, dict):        # RestoreLane.drain → {filed, errors}
                report.restores_filed = int(drained.get("filed") or 0)
                report.errors.extend(drained.get("errors") or [])
            else:
                report.restores_filed = int(drained)
        except Exception as exc:  # noqa: BLE001
            report.errors.append({"uuid": None, "error": f"restore drain: {type(exc).__name__}"})

        # (0d) the ADDRESS-KIND lane (docs/directory.md): answer signed asks pulled from the public intake. A READ: it
        # files nothing in the book. A fault here must not stop the cycle either.
        if self._address_kind_drain is not None:
            try:
                report.errors.extend((self._address_kind_drain() or {}).get("errors") or [])
            except Exception as exc:  # noqa: BLE001
                report.errors.append({"uuid": None, "error": f"address_kind drain: {type(exc).__name__}"})

        # (0e) the MACHINE-REQUESTS lane (docs/design/admit-this-address.md §3): the same shape as the address-kind
        # lane, answered signed and sealed. A READ: it files nothing in the book. A fault must not stop the cycle.
        if self._machine_requests_drain is not None:
            try:
                report.errors.extend((self._machine_requests_drain() or {}).get("errors") or [])
            except Exception as exc:  # noqa: BLE001
                report.errors.append({"uuid": None, "error": f"machine_requests drain: {type(exc).__name__}"})

        # (0g) the DEPOSIT PUSH (docs/design/admit-this-address.md §3.6): tell a person's other interactive machines that a
        # machine deposited through one of their machine invites. Sealed notices only; a fault must not stop the cycle.
        if self._deposit_push_drain is not None:
            try:
                report.errors.extend((self._deposit_push_drain() or {}).get("errors") or [])
            except Exception as exc:  # noqa: BLE001
                report.errors.append({"uuid": None, "error": f"machine_push drain: {type(exc).__name__}"})

        # (0f) the MACHINE-LISTENER lane (machine_listeners.py; Actants PR G), OFF unless the custodian turned it on:
        # a self-invited, unclassified machine seated as a LISTENER when every check of the narrow rule holds. It files
        # nothing in the book; each decision goes to the session log below. A fault here must not stop the cycle.
        if self._machine_listener_drain is not None:
            try:
                ml = self._machine_listener_drain() or {}
                report.listeners_seated = int(ml.get("seated") or 0)
                report.decisions.extend(ml.get("decisions") or [])
                report.errors.extend(ml.get("errors") or [])
            except Exception as exc:  # noqa: BLE001
                report.errors.append({"uuid": None, "error": f"machine listener drain: {type(exc).__name__}"})

        # (0f2) the ADDRESS-INVITE lane (address_invites.py), OFF unless the custodian turned it on: an address they already
        # approved by hand, with the tick that says so, is let in. As above: decisions to the log, faults never stop the cycle.
        if self._address_invite_drain is not None:
            try:
                ai = self._address_invite_drain() or {}
                report.addresses_seated = int(ai.get("seated") or 0)
                report.decisions.extend(ai.get("decisions") or [])
                report.errors.extend(ai.get("errors") or [])
            except Exception as exc:  # noqa: BLE001
                report.errors.append({"uuid": None, "error": f"address invite drain: {type(exc).__name__}"})

        # (0b) RE-FRESHEN to the latest anchored root BEFORE reading. The drain writes requests into the
        # book via a SEPARATE writer (a subprocess / the index), so this long-lived reader's in-memory
        # tree is stale — without this it files a request on-chain then reads seen:0 (blind to its own
        # drain). refresh() reloads only if the chain root moved (cheap).
        for _bk in (self._requests, self._policies):
            _refresh = getattr(_bk, "refresh", None)
            if _refresh:
                try:
                    _refresh()
                except Exception:  # noqa: BLE001 — a transient chain read must not kill the cycle
                    pass

        # (0h) the DELEGATED-ASKS lane (delegated_asks.py; ST3), OFF unless MNEM_DELEGATED_ASKS says otherwise: a standing
        # rule answers the asks it covers, BEFORE the book is read, so an ask it approved is no longer pending below. An
        # off lane reports nothing here. A fault must not stop the cycle, and approves nothing.
        lane_claimed: set = set()
        hold_all = False
        lane_unknown = False                       # H2: the lane could not say what it holds: no create_book is decided
        if self._delegated_asks_drain is not None:
            try:
                da = self._delegated_asks_drain() or {}
                # a uuid claims an ask of the shared book, a (book, uuid) pair one of another book
                claims = list(da.get("claimed") or ())
                lane_claimed = {u for u in claims if (isinstance(u, str) and u) or (
                    isinstance(u, tuple) and len(u) == 2 and all(isinstance(x, str) and x for x in u))}
                if len(set(map(repr, claims))) != len(lane_claimed):
                    # an ask it may have answered already, and which one is not known: decide nothing this cycle
                    hold_all = True
                    report.errors.append({"uuid": None, "error": "the delegated-asks lane claimed an ask in a form that "
                                                                 "could not be read: no ask is decided this cycle"})
                lane_unknown = da.get("claimed_unknown") is True
                if da.get("mode") in ("live", "dry-run"):
                    report.delegated = {"mode": da["mode"], "evaluated": int(da.get("evaluated") or 0),
                                        "approved": int(da.get("approved") or 0)}
                report.decisions.extend(da.get("decisions") or [])
                report.errors.extend(da.get("errors") or [])
            except Exception as exc:  # noqa: BLE001
                report.errors.append({"uuid": None, "error": f"delegated asks drain: {type(exc).__name__}"})
                lane_unknown = True     # round 2: a drain that raised lost its list of held asks: step 1 decides no create_book
            if lane_claimed:
                # W1: the lane CLAIMED asks (approved, failed or interrupted: each is the lane's or the human's now). The
                # request reader's tree is older than the approval it just filed, so refresh it again before step 1 reads it.
                _refresh = getattr(self._requests, "refresh", None)
                if _refresh:
                    try:
                        _refresh()
                    except Exception:  # noqa: BLE001 — step 1 drops the claimed refs by name either way
                        pass

        # (0i) the AGENT-NOTES lane (agent_notes.py; WK6), OFF unless MNEM_AGENT_NOTES says otherwise: a pointer note one agent
        # filed for another agent of the same person is routed into the target's relay and the message closed, BEFORE the book is
        # read, so a routed note is no longer pending below. Delivery, not approval. A fault must not stop the cycle.
        if self._agent_notes_drain is not None:
            try:
                an = self._agent_notes_drain() or {}
                if an.get("mode") in ("live", "dry-run"):
                    report.agent_notes = {"mode": an["mode"], "evaluated": int(an.get("evaluated") or 0),
                                          "routed": int(an.get("routed") or 0)}
                report.decisions.extend(an.get("decisions") or [])
                report.errors.extend(an.get("errors") or [])
            except Exception as exc:  # noqa: BLE001
                report.errors.append({"uuid": None, "error": f"agent notes drain: {type(exc).__name__}"})

        # (1)-(4) every request book in turn, the shared one first. Its own read failing is still the cycle's failure, as
        # it always was, but only after the other books had their turn.
        active_policies = self._policies.list_policies(status="active")
        shared_fault: Optional[Exception] = None
        lanes = self._lanes(report)
        for lane in lanes:
            decided = len(report.decisions)
            try:
                if lane is not self._shared:
                    _refresh = getattr(lane.book, "refresh", None)        # the shared one was refreshed above
                    if _refresh:
                        _refresh()
                self._run_lane(lane, active_policies, at, report, lane_claimed, lane_unknown, hold_all)
            except Exception as exc:  # noqa: BLE001 — one book's fault is that book's
                if lane is self._shared:
                    shared_fault = exc
                acted = len(report.decisions) - decided
                report.errors.append({"uuid": None, "error": (
                    f"request book {lane.uuid} failed after {acted} of its asks were decided "
                    f"({type(exc).__name__}): that was not recorded, so they may be decided again" if acted else
                    f"request book {lane.uuid} could not be read this cycle ({type(exc).__name__}): its asks wait")})
        listed = {x.uuid for x in lanes}
        self._book_cursors = {b: c for b, c in self._book_cursors.items() if b in listed}
        if shared_fault is not None:
            if len(lanes) > 1:            # what the other books' asks came to must not be lost with this cycle
                self._state.append_session_log({"at": at, "report": report.as_dict(), "decisions": report.decisions})
            raise shared_fault

        # (0e) the ARCHIVE-ENTRY sync (archive_sync.py), LAST: `sync_archive_entries` on a schedule, so a namespace-book
        # copy of an archive state that missed its write is repaired. It runs after the requests, so a slow run never
        # holds them. The lane gates itself by the clock; a fault here must not stop the cycle either.
        if self._archive_sync_drain is not None:
            try:
                synced = self._archive_sync_drain() or {}
                report.archive_entries_written = int(synced.get("written") or 0)
                report.archive_entries_books = list(synced.get("written_channels") or [])
                report.errors.extend(synced.get("errors") or [])
            except Exception as exc:  # noqa: BLE001
                report.errors.append({"uuid": None, "error": f"archive sync drain: {type(exc).__name__}"})

        # (0g) the SEAT-TERMS lane (seat_terms.py; seat-expiry X3), LAST with the sync: each due term's `expire_seat`
        # under arann's one-writer lock, unless the custodian's stop switch is on. It files nothing in the request book;
        # each decision goes to the session log below. A fault here must not stop the cycle either.
        if self._seat_terms_drain is not None:
            try:
                sw = self._seat_terms_drain() or {}
                report.seat_terms_expired = int(sw.get("expired") or 0)
                report.seat_terms_already_off = int(sw.get("already_off") or 0)
                report.seat_terms_paused = bool(sw.get("paused"))
                report.seat_terms_overdue = list(sw.get("overdue_raised") or [])
                report.decisions.extend(sw.get("decisions") or [])
                report.errors.extend(sw.get("errors") or [])
            except Exception as exc:  # noqa: BLE001
                report.errors.append({"uuid": None, "error": f"seat terms drain: {type(exc).__name__}"})

        # (5) session log for the whole tick.
        self._state.append_session_log({"at": at, "report": report.as_dict(),
                                         "decisions": report.decisions})
        return report

    def _lanes(self, report: CycleReport) -> list:
        """The shared request book, then the others there are now. The list not being readable leaves the shared book."""
        lanes, nameless = [self._shared], False
        try:
            for lane in (self._more_lanes() if self._more_lanes else ()):
                if lane.uuid is None:
                    nameless = True
                    report.errors.append({"uuid": None, "error": "a request book with no uuid was listed: skipped"})
                elif lane.uuid not in {x.uuid for x in lanes}:
                    lanes.append(lane)
                    if getattr(lane.book, "left_to_a_person", False):
                        report.left_to_a_person.append(lane.uuid)
            self._all_books_known = self._all_books_known or not nameless
        except Exception as exc:  # noqa: BLE001
            report.errors.append({"uuid": None, "error": f"the list of request books could not be read "
                                                         f"({type(exc).__name__}): only {len(lanes)} read this cycle"})
        # what was ever known stays known: a list that fails one cycle must not make a request book look like another kind
        self._request_books = self._request_books | {x.uuid for x in lanes if x.uuid is not None}
        return lanes

    def _own(self, lane: RequestLane) -> Optional[str]:
        """The lane's book when it is not the shared one. Records of an ask name it then; without it, a uuid is looked up
        in the shared book, as every record written before there was a second one is."""
        return None if lane is self._shared else lane.uuid

    def book_cursors(self) -> dict:
        """`{book uuid: cursor}` of the other request books read in the last cycle."""
        return dict(self._book_cursors)

    def _run_lane(self, lane: RequestLane, active_policies: list, at: str, report: CycleReport,
                  lane_claimed: set, lane_unknown: bool, hold_all: bool = False) -> None:
        """Steps 1 to 4 and 6 for one request book: read what is pending, decide each, record what was handled."""
        # (1) read the pending requests in the window (see LOOKBACK_DAYS), minus the ones already handled.
        # `exclude_uuids` spares the book decrypting them; the filter below is the guard either way.
        own = self._own(lane)
        where = {} if own is None else {"request_book": own}
        cursor = lane.cursor_store.load()
        handled = {u: d for d, u in cursor.seen}
        pending = lane.book.list_requests(status="pending", since=_window_start(_day(cursor.created_at)),
                                                exclude_uuids=frozenset(handled))
        pending = [r for r in pending if r.get("uuid") not in handled
                   and (r.get("uuid") if own is None else (own, r.get("uuid"))) not in lane_claimed]
        if lane_unknown:        # H2: a lane that cannot say what it holds may have half-done a create_book: leave them all
            from physical.requests import canonical_kind as _canon  # noqa: PLC0415
            pending = [r for r in pending if _canon(r.get("kind") or "") != "create_book"]
        report.seen += len(pending)
        if hold_all:                            # not marked handled: read again next cycle
            report.deferred += len(pending)
            pending = []

        # (1b) FINALITY GATE (governance safety): act only on requests the chain has FINALIZED, so the loop
        # never grants/executes against a best-head request a reorg could still revoke. We read at the BEST
        # head (the write tree must track best or an anchor orphans the unfinalized tail), so the gate lives
        # HERE, on the decision — not on the tree load. Process the contiguous FINALIZED PREFIX and STOP at
        # the first not-yet-finalized request: it, and everything after, are not marked handled, so they
        # are read again next cycle once finalized. No finalized surface → `finalized_root()` is None
        # → the gate is skipped entirely (unchanged best-head behavior on a pre-finality client / a fake).
        finalized_root = None
        _fr = getattr(lane.book, "finalized_root", None)
        if _fr is not None:
            try:
                finalized_root = _fr()
            except Exception:  # noqa: BLE001 — a transient read must not stall the cycle; act at best
                finalized_root = None
        if finalized_root is not None:
            actionable: list = []
            for request in pending:
                try:
                    ok = lane.book.request_finalized(request, finalized_root)
                except Exception:  # noqa: BLE001 — can't classify → act at best (liveness over the guard)
                    ok = True
                if not ok:
                    break                                   # first unfinalized → hold the prefix + cursor
                actionable.append(request)
            report.deferred += len(pending) - len(actionable)
            pending = actionable

        done_now: list = []

        for request in pending:
            try:
                self._process_one(request, active_policies, at, report, lane)
            except RequestChangedConcurrently as exc:
                # (When the executor had ALREADY acted — funds sent, a book made — the report says so below.)
                # A decision (the custodian's, say) landed on this leaf after the cycle read it and before its
                # advance: the advance was REFUSED and wrote nothing, so that decision stands. The request is no
                # longer the one this tick decided on, so it is not retried; whatever the next tick finds on the leaf
                # (it re-reads the window) is what it decides from.
                report.superseded += 1
                if self._acted == request.get("uuid"):
                    # The executor carried the request out and THEN the advance was refused: the leaf holds the other
                    # decision, but the act happened. Not "nothing written": the custodian must reconcile.
                    report.errors.append({"uuid": request.get("uuid"), **where, "error": (
                        f"EXECUTED, but the leaf was decided elsewhere before it could be advanced ({exc}); the "
                        f"act stands, its result is not on the leaf: reconcile by hand")})
                else:
                    report.errors.append({"uuid": request.get("uuid"), **where, "error": str(exc)})
                self._acted = None
            except Exception as exc:                        # noqa: BLE001 — isolate per-request faults
                report.errors.append({"uuid": request.get("uuid"), **where, "error": str(exc)})
            done_now.append(request)

        # (6) record every request handled this tick (regardless of outcome — a routed request stays
        # pending but must not be routed again on every tick; the routed/ list is the record that it was
        # handed off) and advance the high-water mark to the newest leaf handled. The mark never moves
        # backwards: a late request behind it is handled without dragging the window back.
        if done_now:
            mark = (_day(cursor.created_at) or "", cursor.uuid or "", cursor.created_at)
            for r in done_now:
                key = (_day(r.get("created_at")) or "", str(r.get("uuid")), r.get("created_at"))
                if key[:2] > mark[:2]:
                    mark = key
            floor = _window_start(mark[0] or None) or ""
            for r in done_now:
                handled[str(r.get("uuid"))] = _day(r.get("created_at")) or ""
            seen = tuple(sorted((d, u) for u, d in handled.items() if d >= floor))
            cursor = Cursor(uuid=mark[1] or None, created_at=mark[2], seen=seen)
            lane.cursor_store.save(cursor)
        if own is not None:
            self._book_cursors[own] = cursor

    def _process_one(self, request: dict, active_policies: list, at: str,
                     report: CycleReport, lane: RequestLane) -> None:
        self._acted = None              # per request: the same uuid may be in another book too
        ids = lane.requester_ids_for(request) if lane.requester_ids_for else None
        kind = request.get("kind", "")
        if kind == "top_up":
            # the `seated` principal covers a top_up: only a seated actant of this request book can file into it,
            # and the Executor proves that filing (the requester binding) before anything is sent
            from physical.policy import SEATED_PRINCIPAL  # noqa: PLC0415
            ids = set(ids or {request.get("requester")}) | {SEATED_PRINCIPAL}
        if kind in NARROW_AUTO_KINDS and kind in self._supported:
            # D3: no decision_policy applies (the kind is non-delegable); the Executor's hard-coded narrow rule
            # decides, and ROUTES to the custodian whenever it does not hold.
            d = Decision(Outcome.AUTO, kind, None, f"{kind}: the hard-coded narrow rule decides (no standing rule)")
        else:
            d = decide(request, active_policies, today=at, supported_kinds=self._supported,
                       requester_ids=ids)
        own = self._own(lane)
        where = {} if own is None else {"request_book": own}
        report.decisions.append((request.get("uuid"), d.outcome.value, d.reason, *where.values()))

        if d.outcome is Outcome.REJECT:
            self._advance(lane, request, "rejected", at)
            report.rejected += 1
            return

        if d.outcome is Outcome.ROUTE:
            self._router.route(request, reason=d.reason, at=at, **where)   # leaves the request pending
            report.routed += 1
            return

        # AUTO — execute against the custodian's local signing key.
        if kind == "top_up":
            result = lane.executor.execute(request, at=at, top_up=self._top_up_context(d, active_policies))
        else:
            result = lane.executor.execute(request, at=at)
        if result.status in (ExecStatus.DONE, ExecStatus.DELIVERED, ExecStatus.IN_PROGRESS, ExecStatus.REFUSED):
            self._acted = request.get("uuid")            # carried out: a refused advance must say so
        if result.status is ExecStatus.DONE:
            # a top_up's `result` ({sent, paid_at, rule, …}) is shown on its leaf; its limits are counted from the
            # custodian's ledger, not from here
            self._advance(lane, request, "done", at, result=result.result)
            report.auto_done += 1
        elif result.status is ExecStatus.DELIVERED:
            # Book grant + key (or stream capability) auto-delivered to a verified principal — fully
            # fulfilled, no human step. `result.result` (if any) is the NON-secret window the requester sees
            # (e.g. stream_capability's {book_uuid, exp}); the sealed grant carries the secret, this only
            # records what was produced.
            self._advance(lane, request, "done", at, result=result.result)
            report.auto_delivered += 1
        elif result.status is ExecStatus.IN_PROGRESS:
            # Book grant / stream capability: on-chain (or mint) part done, seal queued for a human. NOT done.
            self._advance(lane, request, "in_progress", at, result=result.result)
            report.auto_in_progress += 1
        elif result.status is ExecStatus.ROUTE:
            # Execution could not proceed cleanly (e.g. wrong configurator, not an actant) -> route instead.
            if result.result:
                # A sentence for the requester (a self-published profile the narrow rule declined: "a name or email
                # change goes to your custodian"), noted on the leaf, which STAYS pending for the custodian. A note
                # that cannot be written is surfaced; the request is routed all the same.
                try:
                    self._advance(lane, request, "pending", at, result=result.result)
                except RequestChangedConcurrently:
                    raise                       # decided elsewhere: do not hand the custodian a decided request
                except Exception as exc:  # noqa: BLE001
                    report.errors.append({"uuid": request.get("uuid"), **where,
                                          "error": f"route note not written: {type(exc).__name__}"})
            self._router.route(request, reason=result.reason, at=at, **where)
            report.routed += 1
        elif result.status is ExecStatus.SETTLED:
            # The fulfilment settled the leaf itself (update_whoami's toolbox tool writes in_progress, then done or
            # failed, as on the custodian path): nothing to advance here.
            # A machine-invite fulfilment (Actants PR C) says how it settled the leaf: `settled: done`.
            if (result.result or {}).get("outcome") == "updated" or (result.result or {}).get("settled") == "done":
                report.auto_done += 1
            else:
                report.errors.append({"uuid": request.get("uuid"), **where, "error": result.reason})
        elif result.status is ExecStatus.REFUSED:
            # Fulfilled AS A REFUSAL (a restore for an address the chain does not seat): the answer went out,
            # the record says so — `rejected` with the non-secret outcome.
            self._advance(lane, request, "rejected", at, result=result.result)
            report.rejected += 1
        else:  # FAILED
            report.errors.append({"uuid": request.get("uuid"), **where, "error": result.reason})

    def _top_up_context(self, d: Decision, active_policies: list) -> dict:
        """The allow rule that matched a top_up. Its limits are counted by the Executor from the custodian's own
        payment ledger, never from the request book's leaves (which the requester can rewrite)."""
        rule = next((r for r in active_policies if str(r.get("uuid")) == str(d.rule_uuid)), None)
        if rule is None:
            return {}
        # A rule that SENDS MONEY is honoured only from a policy book apart from the request book. Every seated
        # actant of the request book holds its key and can stage any leaf at any path in it — a `policy/` leaf
        # included — so a rule read from there could be one a machine wrote for itself. The Executor routes a
        # top_up that reaches it with no rule.
        # ANY request book, not only the one this ask was filed in: an ask in an operator's own book must not be paid
        # under a rule read from the shared one, or the other way round.
        if not self._all_books_known:
            return {"refused": "the list of request books has not been read yet, so it is not known that the top_up "
                               "rule is in a book only the custodian writes"}
        if getattr(self._policies, "book_uuid", None) in self._request_books:
            return {"refused": "the top_up rule is read from the request book itself, which every seated machine "
                               "can write: set AUTOAPPROVER_POLICY_BOOK_UUID / _CHANNEL to a book only the "
                               "custodian writes (its principal book)"}
        return {"rule": rule}

    def _advance(self, lane: RequestLane, request: dict, status: str, at: str, *,
                 result: Optional[dict] = None) -> None:
        lane.book.update_request_status(
            request["uuid"], status, created_at=request["created_at"],
            signer=self._signer, committed_at=at, result=result, expect_status=request.get("status"))
