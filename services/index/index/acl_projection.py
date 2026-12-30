"""The channel-ACL projection : the chain watcher's SECOND duty, and
the local table `authorize` consults instead of a per-request chain query — the measured bottleneck of
a live-streaming launch's 500s (an uncached chain ACL read per object over a cold RPC connection).

Two halves, deliberately separated because their failure semantics are OPPOSITE:

- **`AclProjector`** (watcher-side, FAIL-STOP): read the membership STATE (`channels_snapshot` —
  storage, never call/event shapes, so batch/proxy/sudo/new-call-path grants all land identically)
  plus the book→channel bindings, and apply table + cursor in ONE repository transaction. Anything
  undecodable HALTS the cursor and alarms — the cursor never moves past a block it did not fully
  apply — while the observed heads keep being recorded so the lag gauges stay honest. The block-digest
  listener (`bootstrap.block_events` + `ops/watch-channels.py`) drives it EVENT-GATED: `apply_once`
  when a digested block carries a membership-relevant event (or as the (re)connect catch-up),
  `advance_quiet` for a digested range with none — so a quiet chain costs no snapshot fetch, and the
  events are only ever the trigger, never the data (a spurious trigger is a redundant idempotent
  apply; a wrong table is impossible). Contrast the path→kuri refresh duty, which is best-effort +
  self-healing; the two duties must never share a swallow-and-continue error path.

- **`AclTableView`** (index-side, FAIL-CLOSED): the duck-typed ACL surface `AuthorizingResolver`
  already speaks (`channel_actants` / `channel_listeners` / `is_listener` / `channel_for_book`), backed
  by the local table and gated on three staleness guards — past any bound every read DENIES (empty/
  False/None), full stop; there is deliberately NO fallback chain read (it would reintroduce the §1
  bottleneck under precisely the conditions where it would stampede):

    1. `finalized_head − cursor`  — the projector is behind (or halted on an undecodable block);
    2. `chain_head − finalized_head` — finality itself is stalling (a revoke can be
       included-but-unfinalized and invisible to a finalized projection);
    3. heartbeat age — the projector stopped observing entirely (a dead watcher freezes both heads,
       so the two block gauges alone would read healthy forever).

The projection applies FULL SNAPSHOTS of finalized state, not per-block deltas: reading the membership
maps wholesale at each finalized hash is set-idempotent, cannot skip a transition's net effect, and
makes `force_resync` the same operation as a normal apply (clear first → authoritative-empty →
authorize fails closed during the re-derivation). It can only ever be BEHIND, never wrong.
"""
from __future__ import annotations

import logging
import time
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

# Defaults for the three fail-closed guards. Block time is ~6s: 30 blocks ≈ 3 minutes of projector
# lag, 20 blocks ≈ 2 minutes of finality stall, 90s of heartbeat silence. Override per deployment via
# IndexConfig / the daemon flags; the bounds are a policy trade between revocation latency and
# availability of the brokered (tier-2) path — tiers 1 and 3 are untouched either way.
DEFAULT_MAX_CURSOR_LAG_BLOCKS = 30
DEFAULT_MAX_FINALITY_LAG_BLOCKS = 20
DEFAULT_MAX_HEARTBEAT_AGE_SECONDS = 90.0
# While the view is failing closed, repeat the WARNING at most this often (the first one is immediate).
FAIL_CLOSED_LOG_INTERVAL_SECONDS = 60.0


class AclProjectionHalted(RuntimeError):
    """The projector could not fully decode/apply finalized state — the cursor was NOT advanced.
    The caller keeps the process alive (heads keep being recorded, so authorize fails closed via the
    lag gauges) and the operator resolves via `force_resync` after fixing the cause."""


class AclProjector:
    """Projects finalized chain membership state into the index repository, fail-stop.

    `mnembook` needs `finalized_head()`, `chain_head_number()`, `channels_snapshot(block_hash=)` and
    `books_snapshot(block_hash=)` (the `MnembookClient` live surface); `repo` needs the ACL methods of
    `index.repository.Repository`. `alarm(message)` is the operator signal on a halt (a log line at
    minimum — an infra watch can tail it); it must never raise."""

    def __init__(self, mnembook: Any, repo: Any, *, alarm: Optional[Callable[[str], Any]] = None,
                 custodians: Optional[Any] = None, clock: Callable[[], float] = time.time):
        self._mnembook = mnembook
        self._repo = repo
        self._alarm = alarm
        # SCOPE: when set, the projection covers ONLY channels whose on-chain `custodian` is in this
        # set — this index serves one custodian's channels, and on a shared chain other custodians'
        # membership is not its concern (their rows would be inert but grow the table + rewrites).
        # None/empty = unscoped (a single-custodian chain). Filtering happens post-fetch, BEFORE the
        # implausibly-empty guard and the shape dedup, so a custodian-transfer that moves a channel
        # in/out of scope changes the filtered shape and gets applied.
        self._custodians = frozenset(str(c) for c in custodians) if custodians else None
        self._clock = clock
        # the last APPLIED snapshot's shape — the unchanged-snapshot fast path (advance the cursor,
        # skip the table rewrite). In-memory only: a restarted projector wholesale-applies once
        # (set-idempotent) and then dedupes again. None = nothing applied by THIS process yet.
        self._last_applied: Optional[tuple] = None
        # latched on a halt, cleared only by a successful apply — `advance_quiet` consults it so the
        # block-digest fast path can never walk the cursor past state a failed apply left unapplied.
        self._halted = False

    def _alarm_safe(self, message: str) -> None:
        if self._alarm is None:
            return
        try:
            self._alarm(message)
        except Exception:  # noqa: BLE001 — an alarm channel failure must not mask the halt itself
            pass

    def apply_once(self) -> dict:
        """One projection pass: read heads; if the finalized head moved past the cursor, snapshot the
        membership + book maps AT the finalized hash and apply table+cursor in one transaction. Always
        records the observed heads + heartbeat (even on a halt — that is what keeps the gauges honest).
        Returns `{"applied": bool, "block_number": int, "channels": int, "reason": str}`; raises
        `AclProjectionHalted` on undecodable state (the cursor stays put)."""
        fin_number, fin_hash = self._mnembook.finalized_head()
        chain_head = self._mnembook.chain_head_number()
        now = self._clock()
        cur = self._repo.acl_cursor()
        if cur is not None and int(cur.get("block_number", -1)) >= fin_number >= 0:
            # nothing new finalized — heartbeat only (keeps the age + head gauges current)
            self._repo.record_acl_heads(finalized_head=fin_number, chain_head=chain_head,
                                        updated_at=now)
            return {"applied": False, "block_number": int(cur["block_number"]),
                    "channels": 0, "reason": "cursor is current"}
        try:
            channels = self._mnembook.channels_snapshot(block_hash=fin_hash)
            books = self._mnembook.books_snapshot(block_hash=fin_hash)
            if self._custodians is not None:
                # scope BEFORE the guard + dedup. Strict like the rest of the decode: with scoping
                # on, a channel whose custodian can't be read can't be classified — fail-stop.
                for cid, m in channels.items():
                    if not m.get("custodian"):
                        raise RuntimeError(f"Channels[{cid}] carries no custodian — cannot scope; "
                                           f"halting the ACL projection rather than guessing")
                channels = {cid: m for cid, m in channels.items()
                            if m["custodian"] in self._custodians}
                books = {b: ch for b, ch in books.items() if int(ch) in channels}
        except Exception as e:
            # FAIL-STOP: never advance the cursor past state we could not fully decode. Record the
            # heads so `finalized_head − cursor` grows and authorize fails closed, then halt + alarm.
            self._repo.record_acl_heads(finalized_head=fin_number, chain_head=chain_head,
                                        updated_at=now)
            self._alarm_safe(f"ACL projection HALTED at finalized block {fin_number}: {e} — "
                             f"cursor frozen; brokered authorize will fail closed as lag grows; "
                             f"fix the cause then force_resync")
            self._halted = True
            raise AclProjectionHalted(str(e)) from e
        # IMPLAUSIBLY-EMPTY GUARD: a snapshot of ZERO channels over a previously-populated table is
        # far more likely a broken storage view (a node still syncing, the wrong chain) than a real
        # mass-retirement — and applying it would be a SILENT global deny that every gauge reports as
        # healthy (the one place deny-by-empty masks a bug). Halt instead; a deliberate wipe goes
        # through force_resync (whose clear_acl empties the table first, making the guard pass).
        if not channels and self._repo.acl_channel_count() > 0:
            self._repo.record_acl_heads(finalized_head=fin_number, chain_head=chain_head,
                                        updated_at=now)
            msg = (f"ACL projection HALTED at finalized block {fin_number}: the fetched snapshot has "
                   f"ZERO channels while the applied table holds {self._repo.acl_channel_count()} — "
                   f"an implausibly-empty storage view (syncing node? wrong chain?), never applied. "
                   f"Verify the RPC endpoint; a deliberate wipe is force_resync.")
            self._alarm_safe(msg)
            self._halted = True
            raise AclProjectionHalted(msg)
        cursor = {"block_number": fin_number, "block_hash": fin_hash,
                  "finalized_head": fin_number, "chain_head": chain_head, "updated_at": now}
        # UNCHANGED-SNAPSHOT FAST PATH: membership rarely changes; when the fetched snapshot equals
        # what this process last applied, only the CURSOR advances (it must — else finalized−cursor
        # false-trips) and the wholesale table rewrite (plus its writer-lock churn on the shared
        # WAL file the index is reading) is skipped.
        shape = (tuple(sorted((cid, tuple(m["actants"]), tuple(m["listeners"]))
                              for cid, m in channels.items())),
                 tuple(sorted(books.items())))
        if shape == self._last_applied:
            self._repo.advance_acl_cursor(cursor=cursor)
            self._halted = False
            return {"applied": False, "block_number": fin_number, "channels": len(channels),
                    "reason": "snapshot unchanged — cursor advanced"}
        self._repo.apply_acl_snapshot(channels=channels, books=books, cursor=cursor)
        self._last_applied = shape
        self._halted = False
        return {"applied": True, "block_number": fin_number, "channels": len(channels),
                "reason": "snapshot applied"}

    def advance_quiet(self, *, fin_number: int, fin_hash: str, chain_head: int) -> dict:
        """The block-digest fast path: advance the cursor WITHOUT a snapshot fetch, for a finalized
        range the listener digested and found NO membership-relevant events in (bootstrap.block_events
        — the event is the trigger; absence of the trigger means the maps at `fin_number` equal the
        maps at the cursor, which a prior apply already holds). ONLY correct under that guarantee, so
        it refuses — recording heads only, keeping the gauges honest and authorize fail-closed —
        while halted or before this process has a successfully-applied base (callers run `apply_once`
        as their (re)connect catch-up, which is what clears both)."""
        now = self._clock()
        cur = self._repo.acl_cursor()
        if self._halted or self._last_applied is None or cur is None \
                or int(cur.get("block_number", -1)) < 0:
            # `needs_apply` tells the caller to retry `apply_once` NOW rather than record heads and
            # wait — else a transient halt on a membership-quiet chain would fail closed until the
            # next relevant event or reconnect, instead of healing on the very next head.
            self._repo.record_acl_heads(finalized_head=fin_number, chain_head=chain_head,
                                        updated_at=now)
            return {"applied": False, "advanced": False, "needs_apply": True,
                    "reason": "no applied base (halted or pre-first-apply) — heads recorded only"}
        if fin_number <= int(cur["block_number"]):
            self._repo.record_acl_heads(finalized_head=fin_number, chain_head=chain_head,
                                        updated_at=now)
            return {"applied": False, "advanced": False, "needs_apply": False,
                    "reason": "cursor is current"}
        self._repo.advance_acl_cursor(cursor={"block_number": fin_number, "block_hash": fin_hash,
                                              "finalized_head": fin_number, "chain_head": chain_head,
                                              "updated_at": now})
        return {"applied": False, "advanced": True, "needs_apply": False,
                "reason": "quiet range — cursor advanced"}

    def force_resync(self) -> dict:
        """Break-glass + cold-start: drop the projection (authoritative-empty — authorize fails closed
        for the duration), then deterministically re-derive it from current finalized head state. The
        same snapshot apply as a normal pass; there is deliberately no scheduled variant of this."""
        self._repo.clear_acl()
        self._last_applied = None   # the table is empty — the fast path MUST NOT skip the re-apply
        return self.apply_once()


class AclTableView:
    """The fail-closed, duck-typed ACL surface for the index broker — a drop-in for the `mnembook`
    object `AuthorizingResolver` and the write-side actant gates consult, backed by the LOCAL table.
    Reads deny (empty / False / None) whenever the projection is absent, behind, stalled, or silent;
    `status()` exposes the gauges for `/acl/status` and the custodian's infra watch."""

    def __init__(self, repo: Any, *,
                 max_cursor_lag_blocks: int = DEFAULT_MAX_CURSOR_LAG_BLOCKS,
                 max_finality_lag_blocks: int = DEFAULT_MAX_FINALITY_LAG_BLOCKS,
                 max_heartbeat_age_seconds: float = DEFAULT_MAX_HEARTBEAT_AGE_SECONDS,
                 clock: Callable[[], float] = time.time):
        self._repo = repo
        self._max_cursor_lag = int(max_cursor_lag_blocks)
        self._max_finality_lag = int(max_finality_lag_blocks)
        self._max_age = float(max_heartbeat_age_seconds)
        self._clock = clock
        self._health_memo: tuple = (None, -1.0)   # (verdict triple, computed-at) — see _health
        self._was_ok: Optional[bool] = None        # last verdict, for the fail-closed / recovered log
        self._fail_logged_at = -1.0

    def _health(self) -> tuple[bool, str, Optional[dict]]:
        # One authorize touches this 2–4× (actants + per-address listener checks); the gauges are
        # second-scale, so memoize the verdict for 1s — the cursor SELECT drops off the hot path
        # without losing fail-closed precision (every bound is ≥ tens of seconds).
        verdict, at = self._health_memo
        now = self._clock()
        if verdict is not None and (now - at) < 1.0:
            return verdict
        verdict = self._health_uncached()
        self._health_memo = (verdict, now)
        self._log_transition(verdict, now)
        return verdict

    def _log_transition(self, verdict: tuple, now: float) -> None:
        """Make a fail-closed index SAY so: a WARNING the moment the view starts denying every
        authorization (then at most once per FAIL_CLOSED_LOG_INTERVAL_SECONDS while it lasts), and one
        when it recovers. Before this the only trace was 403s — a deployment could refuse every read
        for an hour with nothing in the index log. A log-based alert / grep keys on `ACL fail-closed`.
        A fresh process that comes up healthy logs nothing."""
        ok, reason, _ = verdict
        try:
            if not ok:
                if self._was_ok is not False or now - self._fail_logged_at >= FAIL_CLOSED_LOG_INTERVAL_SECONDS:
                    logger.warning("ACL fail-closed: %s — every authorization is denied until the "
                                   "projection recovers (GET /acl/status)", reason)
                    self._fail_logged_at = now
            elif self._was_ok is False:
                logger.warning("ACL recovered: %s — authorizations admitted again", reason)
        except Exception:   # noqa: BLE001 — logging must never change an authorization verdict
            pass
        self._was_ok = ok

    def _health_uncached(self) -> tuple[bool, str, Optional[dict]]:
        cur = self._repo.acl_cursor()
        if cur is None:
            return False, "no ACL cursor (projection never ran, or resync in progress)", None
        if int(cur.get("block_number", -1)) < 0:
            return False, "no applied snapshot (projector halted before first apply, or resyncing)", cur
        # PAUSE-AWARE (dynamic chain): a paused node emits no heartbeat, but its chain is FROZEN so the
        # last-applied ACL is still authoritative — serve it. The pauser sets this before stopping the node;
        # any subsequent heartbeat/apply (on wake) clears it. This is the ONLY case where a stale heartbeat
        # is safe: a genuinely-dead watcher on a LIVE chain is not paused, so it still fails closed below.
        if cur.get("paused"):
            return True, f"paused (chain idle at block {cur.get('block_number')} — last-good ACL)", cur
        age = self._clock() - float(cur.get("updated_at", 0.0))
        if age > self._max_age:
            return False, f"stale heartbeat ({age:.0f}s > {self._max_age:.0f}s — watcher down?)", cur
        cursor_lag = int(cur["finalized_head"]) - int(cur["block_number"])
        if cursor_lag > self._max_cursor_lag:
            return False, f"cursor lag ({cursor_lag} > {self._max_cursor_lag} blocks — projector behind/halted)", cur
        finality_lag = int(cur["chain_head"]) - int(cur["finalized_head"])
        if finality_lag > self._max_finality_lag:
            return False, f"finality stall ({finality_lag} > {self._max_finality_lag} blocks)", cur
        return True, "ok", cur

    @property
    def healthy(self) -> bool:
        return self._health()[0]

    def status(self) -> dict:
        """The gauges, for `/acl/status` + monitoring: cursor/head numbers, both lags, heartbeat age,
        and the fail-closed verdict with its reason."""
        ok, reason, cur = self._health()
        out = {"ok": ok, "reason": reason,
               "max_cursor_lag_blocks": self._max_cursor_lag,
               "max_finality_lag_blocks": self._max_finality_lag,
               "max_heartbeat_age_seconds": self._max_age}
        if cur is not None:
            out.update(paused=bool(cur.get("paused")), block_number=int(cur.get("block_number", -1)),
                       finalized_head=int(cur.get("finalized_head", 0)),
                       chain_head=int(cur.get("chain_head", 0)),
                       cursor_lag=int(cur.get("finalized_head", 0)) - int(cur.get("block_number", -1)),
                       finality_lag=int(cur.get("chain_head", 0)) - int(cur.get("finalized_head", 0)),
                       heartbeat_age_seconds=round(self._clock() - float(cur.get("updated_at", 0.0)), 1))
        return out

    # -- the duck-typed surface authz/runtime consume (same shapes as MnembookClient) --
    def channel_actants(self, channel_id: int) -> list[str]:
        ok, _, _ = self._health()
        if not ok:
            return []                                   # fail closed — deny, never a fallback chain read
        acl = self._repo.channel_acl(int(channel_id))
        return list(acl["actants"]) if acl else []

    def channel_listeners(self, channel_id: int) -> list[str]:
        ok, _, _ = self._health()
        if not ok:
            return []
        acl = self._repo.channel_acl(int(channel_id))
        return list(acl["listeners"]) if acl else []

    def is_listener(self, channel_id: int, address: str) -> bool:
        return str(address) in self.channel_listeners(channel_id)

    def channel_for_book(self, book_uuid: str) -> Optional[int]:
        ok, _, _ = self._health()
        if not ok:
            return None                                 # unresolved = deny (matches _channel_of contract)
        return self._repo.acl_channel_for_book(str(book_uuid))
