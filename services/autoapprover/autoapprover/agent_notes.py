"""The agent-notes lane (WK6): the request loop's call into `route_message` (AG3). OFF by default, behind `MNEM_AGENT_NOTES`.
Design: mnem-reading-room `docs/design-machine-agents.md` sections 2.4 and 3.7; `docs/route-message.md`.

THE SWITCH (`agent_notes_mode`): unset, empty, `0` or anything else is OFF; `dry-run` decides and audits but routes nothing;
`1` is live. No other spelling counts. Off, `drain` calls NO collaborator, and the processor without the lane is byte for byte
what it was.

WHAT ONE TICK DOES (cycle step 0i, before the request book is read). For each pending `message` request that carries a `target`
and whose body is EXACTLY a closed pointer note (`route_message.note_refusal`, the same pure check the router applies):

  1. the request is proven to be filed by its `requester` (`bind_requester`, the executor's own proof). No proof, no routing.
  2. the namespace the two agents share is read (`namespace_of`). None: nothing is routed.
  3. `route(...)` is called: `route_message` with a long-lived `FileDailyCap`, the `RelayDeliverer`, and the verified signer.
     Its answer is final here. `routed`: the message request is CLOSED (`close`), so the human sees nothing to answer.
     `refused` (any code): the request is left pending for the person, who reads it as an ordinary message; it is not retried.
     `deferred`, or `refused` with code `unavailable` (a failed read): the claim is given back and the next tick tries again (the cap holds one slot per uuid).

A message that is not a pointer note, or has no target, or is any other kind, is not read further and not touched: it is the
custodian's human lane exactly as today. ROUTING IS DELIVERY, NOT APPROVAL: this lane approves, seats and grants nothing, and
the only thing it writes besides the relay leaf is the `closed` status of the message it carried.

FAIL CLOSED. A pending read that fails, a binding that raises, a namespace that cannot be read, a router that raises: nothing is
routed. IDEMPOTENT: a ledger claims a uuid BEFORE `route` runs, so a second tick (or a restart after a crash mid-route) never routes
it twice; a claim a previous process began and never finished is said once, loudly, and left to the person.

NO SECRET IS LOGGED, AND NO POINTER. The audit record carries the request uuid, the outcome, the refusal code and the note kind,
never the pointer, the subject or the body.
"""
from __future__ import annotations

import json
import logging
import sqlite3
from typing import Any, Callable, Mapping, Optional

from custodian_toolbox.route_message import NOTES, note_refusal, parse_note

AGENT_NOTES_ENV = "MNEM_AGENT_NOTES"
MODE_LIVE = "1"
MODE_DRY = "dry-run"
#: messages looked at in one cycle; the rest wait for the next (the lane runs inside the cycle lock)
MAX_PER_CYCLE = 20
_LOG = logging.getLogger("autoapprover")


def now_iso() -> str:
    from datetime import datetime, timezone  # noqa: PLC0415
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def agent_notes_mode(env: Optional[Mapping[str, str]]) -> str:
    """`live`, `dry-run` or `off`. Exact values only: unset, `0`, `on`, `true`, ` 1`, `DRY-RUN` are all `off`."""
    raw = env.get(AGENT_NOTES_ENV) if isinstance(env, Mapping) else None
    if raw == MODE_LIVE:
        return "live"
    if raw == MODE_DRY:
        return "dry-run"
    return "off"


def agent_notes_setting(env: Optional[Mapping[str, str]]) -> str:
    """One line for the service log."""
    mode = agent_notes_mode(env)
    if mode == "live":
        return (f"ON ({AGENT_NOTES_ENV}={MODE_LIVE}): a pointer note between two agents of one person is routed into the "
                f"target's relay; every other message stays the custodian's")
    if mode == "dry-run":
        return f"DRY RUN ({AGENT_NOTES_ENV}={MODE_DRY}): pointer notes are audited as 'would route'; nothing is routed"
    raw = env.get(AGENT_NOTES_ENV) if isinstance(env, Mapping) else None
    if raw is None or not str(raw).strip():
        return "off (every message waits for the custodian)"
    return f"off: {AGENT_NOTES_ENV} is set, but only the exact values {MODE_LIVE!r} and {MODE_DRY!r} turn it on"


class InMemoryNoteLedger:
    """Which message uuids the lane has claimed (tests; a restart forgets it)."""

    def __init__(self) -> None:
        self._rows: dict = {}

    def claim(self, ref: str, at: str) -> bool:
        """True when `ref` was free and is now claimed (`begun`); False when it already was. Atomic."""
        if ref in self._rows:
            return False
        self._rows[ref] = {"state": "begun", "at": at}
        return True

    def finish(self, ref: str, state: str) -> None:
        if ref in self._rows:
            self._rows[ref]["state"] = state

    def release(self, ref: str) -> None:
        """Give a claim back (only a deferred delivery does): the next tick may take it again."""
        if self._rows.get(ref, {}).get("state") == "begun":
            self._rows.pop(ref)

    def state(self, ref: str) -> Optional[str]:
        row = self._rows.get(ref)
        return row["state"] if row else None


class SqliteNoteLedger(InMemoryNoteLedger):
    """The same, in sqlite beside the loop's cursor: a restart never routes a uuid twice."""

    def __init__(self, path: str) -> None:
        super().__init__()
        self._path = path
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE IF NOT EXISTS agent_notes "
                       "(ref TEXT PRIMARY KEY, state TEXT NOT NULL, at TEXT NOT NULL)")

    def claim(self, ref: str, at: str) -> bool:
        with sqlite3.connect(self._path) as db:
            cur = db.execute("INSERT OR IGNORE INTO agent_notes VALUES (?, 'begun', ?)", (ref, at))
            return cur.rowcount == 1

    def finish(self, ref: str, state: str) -> None:
        with sqlite3.connect(self._path) as db:
            db.execute("UPDATE agent_notes SET state = ? WHERE ref = ?", (state, ref))

    def release(self, ref: str) -> None:
        with sqlite3.connect(self._path) as db:
            db.execute("DELETE FROM agent_notes WHERE ref = ? AND state = 'begun'", (ref,))

    def state(self, ref: str) -> Optional[str]:
        with sqlite3.connect(self._path) as db:
            row = db.execute("SELECT state FROM agent_notes WHERE ref = ?", (ref,)).fetchone()
        return row[0] if row else None


class AgentNotesLane:
    """Cycle step 0i. Every collaborator is injected (duck-typed), so the lane runs offline:

      - `pending_messages()`          -> the pending request leaves (real requests; `message` with a `target` is the one looked at)
      - `bind_requester(request)`     -> raises unless the leaf's `requester` is proven to have filed it
      - `namespace_of(sender, target)`-> the channel (int or digits) both agents are seated on, or None
      - `route(message, *, sender, target, namespace_channel)` -> the `route_message` result dict
                                         (`outcome` `routed` | `deferred` | `refused`, `code`, `audit`)
      - `close(request, result)`      -> advances the carried message to `closed`
      - `audit(record)`               -> the durable audit sink (the session log gets `decisions` regardless)
      - `now()`                       -> `YYYY-MM-DDTHH:MM:SSZ`
    """

    def __init__(self, *, mode: str, pending_messages: Callable[[], Any], route: Callable[..., Any],
                 namespace_of: Callable[[str, str], Any], close: Callable[[dict, dict], Any], now: Callable[[], str],
                 bind_requester: Optional[Callable[[dict], Any]] = None, audit: Optional[Callable[[dict], None]] = None,
                 ledger: Any = None, max_per_cycle: int = MAX_PER_CYCLE) -> None:
        self._mode = mode if mode in ("live", "dry-run") else "off"
        self._pending, self._route, self._ns, self._close, self._now = pending_messages, route, namespace_of, close, now
        self._bind = bind_requester
        self._audit = audit or (lambda rec: _LOG.warning("agent note: %s", json.dumps(rec, sort_keys=True)))
        self._ledger = ledger if ledger is not None else InMemoryNoteLedger()
        self._max = int(max_per_cycle)
        self._last: dict = {}                      # uuid -> (outcome, reason): the service log says only a change

    @property
    def mode(self) -> str:
        return self._mode

    def drain(self) -> dict:
        report: dict = {"mode": self._mode, "evaluated": 0, "routed": 0, "decisions": [], "errors": []}
        if self._mode == "off":
            return report
        try:
            items = list(self._pending() or ())
        except Exception as exc:  # noqa: BLE001 — no read, nothing routed
            report["errors"].append({"uuid": None, "error": f"agent notes: pending {type(exc).__name__}"})
            return report
        candidates = [m for m in items if self._candidate(m)]
        # a claim a PREVIOUS process began and never finished (a crash between claim and finish) is the person's now, said
        # once per process, loudly
        for m in candidates:
            ref = m["uuid"]
            if self._ledger.state(ref) == "begun" and ref not in self._last:
                self._record(m, "failed", "an earlier routing was interrupted; check before answering by hand", report)
                report["errors"].append({"uuid": ref, "error": "agent note: an earlier routing was interrupted"})
        # a claimed message (routed, refused or interrupted) is settled for this lane: it must not hold a place in the window
        fresh = [m for m in candidates if self._ledger.state(m["uuid"]) is None][: self._max]
        for m in fresh:
            report["evaluated"] += 1
            try:
                self._one(m, report)
            except Exception as exc:  # noqa: BLE001 — one message's fault never stops the others, nor routes it
                self._record(m, "failed", f"could not run ({type(exc).__name__}); the custodian decides by hand", report)
                report["errors"].append({"uuid": m["uuid"], "error": f"agent note: {type(exc).__name__}"})
        return report

    # ---- the candidates ------------------------------------------------------------------------------------------

    @staticmethod
    def _candidate(item: Any) -> bool:
        """THE KIND WALL, before anything is read: a pending `message` with a target and a body that is exactly a pointer
        note. Anything else is the human lane's, untouched and unaudited."""
        if not isinstance(item, dict) or item.get("kind") != "message" or item.get("status") != "pending":
            return False
        if not isinstance(item.get("uuid"), str) or not item["uuid"]:
            return False
        if not isinstance(item.get("target"), str) or not item["target"]:
            return False
        params = item.get("params")
        if not isinstance(params, dict) or set(params) != {"body"}:
            return False
        return note_refusal(params["body"]) is None

    # ---- one message ---------------------------------------------------------------------------------------------

    def _one(self, m: dict, report: dict) -> None:
        if self._bind is None:
            self._record(m, "left", "no requester binding is wired, so who filed this message cannot be proven", report)
            return
        try:
            self._bind(m)
        except Exception as exc:  # noqa: BLE001 — a binding that cannot prove anything proves nothing
            self._record(m, "left", f"requester not bound to the filing ({type(exc).__name__})", report)
            return
        sender, target = m.get("requester"), m["target"]
        if not isinstance(sender, str) or not sender:
            self._record(m, "left", "the message names no requester", report)
            return
        try:
            channel = self._ns(sender, target)
        except Exception as exc:  # noqa: BLE001
            self._record(m, "left", f"the shared namespace could not be read ({type(exc).__name__})", report)
            return
        if channel is None:
            self._record(m, "left", "the two agents share no namespace the custodian can name", report)
            return
        if self._mode == "dry-run":
            self._record(m, "would_route", "dry run: nothing was routed", report)
            return
        ref = m["uuid"]
        if not self._ledger.claim(ref, self._now()):
            return
        try:
            result = self._route(m, sender=sender, target=target, namespace_channel=channel)
        except Exception as exc:  # noqa: BLE001 — claimed and not finished: the person sees it, it is never retried
            self._finish(ref, "failed")
            self._record(m, "failed", f"the route did not complete ({type(exc).__name__}); left for the custodian", report)
            report["errors"].append({"uuid": ref, "error": f"agent note route: {type(exc).__name__}"})
            return
        outcome = result.get("outcome") if isinstance(result, dict) else None
        # `unavailable` is a read that failed (the chain, the directory or the cap counter), which the router reports as a refusal
        # (its catch-all included): a brief failure costs delay, never the note (design 3.7), so it is tried again like a deferral
        if outcome == "deferred" or (outcome == "refused" and result.get("code") == "unavailable"):
            # not final: the relay did not complete. Give the claim back, try next tick
            try:
                self._ledger.release(ref)
            except Exception:  # noqa: BLE001, S110 — the claim stands as `begun`, which is the safe side (said next process)
                pass
            self._record(m, "deferred", "not routed yet (the relay or a read was not available); tried again next tick", report)
            return
        if outcome == "refused":
            self._finish(ref, "refused")
            code = result.get("code") if isinstance(result.get("code"), str) else "refused"
            self._record(m, "refused", f"not routed: {code}", report)
            return
        if outcome != "routed":
            self._finish(ref, "failed")
            self._record(m, "failed", "the router gave no usable answer; left for the custodian", report)
            return
        report["routed"] += 1                       # it WAS delivered: a close that fails does not unsay it
        self._finish(ref, "delivered")
        try:
            self._close(m, result)
        except Exception as exc:  # noqa: BLE001 — delivered, not closed: said, never re-routed (the ledger holds it)
            report["errors"].append({"uuid": ref, "error": f"agent note: delivered but not closed ({type(exc).__name__})"})
            self._record(m, "failed", "delivered, but the request could not be closed; close it by hand", report)
            return
        self._record(m, "routed", "delivered into the target's relay", report)

    def _finish(self, ref: str, state: str) -> None:
        try:
            self._ledger.finish(ref, state)
        except Exception:  # noqa: BLE001, S110 — the claim stands as `begun`, which is the safe side
            pass

    def _record(self, m: dict, outcome: str, reason: str, report: dict) -> None:
        ref = m["uuid"]
        report["decisions"].append((ref, f"agent_note:{outcome}", reason))
        if self._last.get(ref) == (outcome, reason):
            return
        self._last[ref] = (outcome, reason)
        note = parse_note(m["params"]["body"])
        kind = note["note"] if isinstance(note, dict) and note.get("note") in NOTES else None
        try:
            self._audit({"at": self._now(), "mode": self._mode, "ref": ref, "note": kind, "outcome": outcome,
                         "reason": reason})
        except Exception:  # noqa: BLE001, S110 — the session log still has it
            pass


def lane_from_env(env: Optional[Mapping[str, str]], *, ledger: Any = None) -> Optional["AgentNotesLane"]:
    """The lane `api.live_app` wires: None when the flag is off; otherwise a lane of the flag's own mode whose live readers
    are NOT wired yet (each raises, so each tick reports it and routes nothing)."""
    mode = agent_notes_mode(env)
    if mode == "off":
        return None

    def unwired(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("the live readers and the router are not wired yet")
    return AgentNotesLane(mode=mode, pending_messages=unwired, route=unwired, namespace_of=unwired, close=unwired,
                          now=now_iso, ledger=ledger)


__all__ = ["AGENT_NOTES_ENV", "AgentNotesLane", "InMemoryNoteLedger", "MAX_PER_CYCLE", "MODE_DRY", "MODE_LIVE",
           "SqliteNoteLedger", "agent_notes_mode", "agent_notes_setting", "lane_from_env", "now_iso"]
