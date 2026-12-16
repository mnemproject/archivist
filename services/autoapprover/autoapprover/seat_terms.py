"""The seat-terms lane: the expiry sweep on a self-hosted (arann) archive (mnem-reading-room
docs/seat-expiry-design.md §4, E6, build row X3). The record and its reader are `content.seat_terms` (X1); the act is
the toolbox's `expire_seat` (X2).

Each cycle (the processor's last step, beside the archive-entry sync), with the lane on and NOT PAUSED, it reads the
open terms in the directory book that are due (`due_terms(…, sweep_cutoff(now))`: past `ends_at` plus the 5 minutes'
grace) and calls `expire_seat(address, channel, version)` for each, ONE AT A TIME, each UNDER ARANN'S ONE-WRITER LOCK
(`custodian_toolbox.one_writer`, the file lock the toolbox takes for its own writes). The lock is taken without
waiting: when the toolbox holds it (a custodian's `set_seat_term` waiting on the wallet, say), the rest of the due
terms wait for the next cycle. `expire_seat` makes every check again itself (the version, the clock, the
never-expirable list, the chain's sets) and removes only what is due; this lane decides nothing on its own.

ONLY REMOVES, ONLY WHAT THE CUSTODIAN CONFIRMED. A term exists only where the custodian set an end on a preview that
showed it (§3). Nothing here extends, clears or re-seats; a seat that is not due, or never expirable, is left on.

EVERY DECISION IS LOGGED: each term it looks at is a `(seat, "seat_terms:<outcome>", reason)` entry in the cycle's
decisions, which the processor appends to the session log, and a change of decision for a term is also written to the
service log. Nothing secret is logged (addresses, channels and versions only).

A FAILURE RETRIES NEXT CYCLE: a term whose act failed is still open and still due, so the next cycle reads it again.
A seat STILL ON AN HOUR AFTER ITS END becomes an OVERDUE ITEM (§4: who, which namespace, when it should have ended,
the last error, and the two acts, Retry and Remove by hand). A self-hosted archive has no Inbox the processor can file
into (the archivist's pending view reads the request book and the intake's joins), so the item is kept in the lane's
ledger beside the cursor, recorded in the session log when it is raised, and served at `GET /seat-terms`, which the
toolbox's `seat_terms` read relays to the custodian's views (`/api/pending` included). It goes when the term is
closed, extended or cleared.

THE STOP SWITCH: `pause(by)` stops the lane (it reads nothing and removes nothing; `GET /seat-terms` and the
custodian's views say "sweeps paused"); `resume(by)` only turns the switch off. Turning it off removes nothing by
itself: the lane catches up on its NEXT cycle, through the same checks. The switch is kept in the ledger, so a restart
keeps it. Separately, `AUTOAPPROVER_SEAT_TERMS=0` (or `false`, `off`, `no`) turns the lane off at boot."""
from __future__ import annotations

import contextlib
import json
import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, ContextManager, Optional

#: terms looked at in one cycle; the rest wait for the next (each is a chain write under the one-writer lock)
MAX_PER_CYCLE = 20
#: a seat still on this long after its end becomes an overdue item (§4)
OVERDUE_AFTER = timedelta(hours=1)
#: the boot switch: `0` / `false` / `off` / `no` turns the lane off. Unset or anything else: on (it acts only on terms
#: the custodian confirmed, and only removes)
SEAT_TERMS_ENV = "AUTOAPPROVER_SEAT_TERMS"
PAUSED_NOTE = ("sweeps paused: no seat is removed until the switch is turned off; the lane then catches up on its "
               "next cycle, through the same checks")
_LOG = logging.getLogger("autoapprover")


def seat_terms_enabled(env: Any) -> bool:
    return str((env or {}).get(SEAT_TERMS_ENV, "")).strip().lower() not in ("0", "false", "off", "no")


def _utc(value: str) -> datetime:
    return datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def now_iso() -> str:  # pragma: no cover — trivial live clock
    return _iso(datetime.now(timezone.utc))


# ---- the ledger: the stop switch and the overdue items -------------------------------------------------------------

class InMemorySeatTermsLedger:
    """The switch and the overdue items (tests; a restart forgets them)."""

    def __init__(self) -> None:
        self._switch: dict = {"paused": False}
        self._overdue: dict = {}

    def switch(self) -> dict:
        return dict(self._switch)

    def set_switch(self, *, paused: bool, at: str, by: str, why: str = "") -> None:
        self._switch = {"paused": bool(paused), "at": at, "by": by, "why": why}

    def overdue(self) -> dict:
        return {k: dict(v) for k, v in self._overdue.items()}

    def put_overdue(self, seat: str, item: dict) -> None:
        self._overdue[seat] = dict(item)

    def drop_overdue(self, seat: str) -> None:
        self._overdue.pop(seat, None)


class SqliteSeatTermsLedger(InMemorySeatTermsLedger):
    """The same, in sqlite beside the loop's cursor, so the switch and the items survive a restart."""

    def __init__(self, path: str) -> None:
        super().__init__()
        self._path = path
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE IF NOT EXISTS seat_terms_switch "
                       "(id INTEGER PRIMARY KEY CHECK (id = 0), body TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS seat_terms_overdue (seat TEXT PRIMARY KEY, body TEXT NOT NULL)")

    def switch(self) -> dict:
        with sqlite3.connect(self._path) as db:
            row = db.execute("SELECT body FROM seat_terms_switch WHERE id = 0").fetchone()
        return json.loads(row[0]) if row else {"paused": False}

    def set_switch(self, *, paused: bool, at: str, by: str, why: str = "") -> None:
        body = json.dumps({"paused": bool(paused), "at": at, "by": by, "why": why}, sort_keys=True)
        with sqlite3.connect(self._path) as db:
            db.execute("INSERT OR REPLACE INTO seat_terms_switch VALUES (0, ?)", (body,))

    def overdue(self) -> dict:
        with sqlite3.connect(self._path) as db:
            return {s: json.loads(b) for s, b in db.execute("SELECT seat, body FROM seat_terms_overdue ORDER BY seat")}

    def put_overdue(self, seat: str, item: dict) -> None:
        with sqlite3.connect(self._path) as db:
            db.execute("INSERT OR REPLACE INTO seat_terms_overdue VALUES (?, ?)",
                       (seat, json.dumps(item, sort_keys=True)))

    def drop_overdue(self, seat: str) -> None:
        with sqlite3.connect(self._path) as db:
            db.execute("DELETE FROM seat_terms_overdue WHERE seat = ?", (seat,))


# ---- the lane --------------------------------------------------------------------------------------------------

class SeatTermsLane:
    """The cycle's seat-terms step. Injected:

      - `read_terms()` -> every term in the directory book (`content.seat_terms.read_terms`); [] when there is no
        directory yet;
      - `expire(address=, channel=, version=)` -> the toolbox's `expire_seat` result, bound to the deployment;
      - `lock()` -> a context manager holding arann's one-writer lock, taken WITHOUT waiting: it raises when another
        writer holds it (`custodian_toolbox.one_writer.WriterBusy`), and the rest wait for the next cycle;
      - `now()` -> this host's clock, UTC `Z`;
      - `enabled` / `why`: the boot switch and a line saying why it is on or off."""

    def __init__(self, *, read_terms: Callable[[], list], expire: Callable[..., dict],
                 lock: Callable[[], ContextManager], now: Callable[[], str], enabled: bool = True, why: str = "",
                 ledger: Any = None, log: Optional[Callable[[dict], None]] = None,
                 max_per_cycle: int = MAX_PER_CYCLE) -> None:
        self._read, self._expire, self._lock, self._now = read_terms, expire, lock, now
        self._enabled, self._why = enabled is True, why or ("on" if enabled is True else "off")
        self._ledger = ledger if ledger is not None else InMemorySeatTermsLedger()
        self._log = log or (lambda d: _LOG.warning("seat terms: %s", json.dumps(d, sort_keys=True)))
        self._max = int(max_per_cycle)
        self._last: dict = {}                    # seat -> (decision, reason): the service log says only a change
        self._last_cycle: Optional[dict] = None

    # ---- the stop switch ----

    def pause(self, *, by: str, why: str = "") -> dict:
        self._ledger.set_switch(paused=True, at=self._now(), by=str(by or "custodian")[:200], why=str(why)[:500])
        self._say({"switch": "paused", "by": by, "why": why})
        return self.status()

    def resume(self, *, by: str) -> dict:
        """Turn the switch off. Nothing is removed here: the next cycle catches up, through the same checks."""
        self._ledger.set_switch(paused=False, at=self._now(), by=str(by or "custodian")[:200])
        self._say({"switch": "resumed", "by": by})
        return self.status()

    def status(self) -> dict:
        sw = self._ledger.switch()
        paused = bool(sw.get("paused"))
        out = {"enabled": self._enabled, "why": self._why, "paused": paused,
               "switch": {k: sw.get(k) for k in ("at", "by", "why") if sw.get(k)},
               "last_cycle": self._last_cycle,
               "overdue": sorted(self._ledger.overdue().values(), key=lambda i: (i.get("ends_at") or "", i["id"]))}
        if paused:
            out["note"] = PAUSED_NOTE
        elif not self._enabled:
            out["note"] = f"the seat-terms lane is off: {self._why}"
        return out

    # ---- one cycle ----

    def drain(self) -> dict:
        report: dict = {"evaluated": 0, "expired": 0, "already_off": 0, "paused": False, "overdue_raised": [], "decisions": [],
                        "errors": []}
        if not self._enabled:
            return report
        if self._ledger.switch().get("paused"):
            report["paused"] = True
            report["decisions"].append((None, "seat_terms:paused", PAUSED_NOTE))
            return report
        from content import seat_terms as st  # noqa: PLC0415

        now = self._now()
        try:
            terms = list(self._read() or ())
        except Exception as exc:  # noqa: BLE001 — the directory may be unreadable now; the next cycle reads again
            report["errors"].append({"uuid": None, "error": f"seat terms: the directory could not be read "
                                                            f"({type(exc).__name__})"})
            return report
        due = st.due_terms(terms, st.sweep_cutoff(now))
        looked = due[: self._max]
        busy = False
        resolved: set = set()
        for term in looked:
            # THE STOP SWITCH, again before every term: a pause that lands mid-cycle stops the next act, not the next
            # cycle (an emergency stop). What is left is read again on the cycle after the switch is turned off.
            if self._ledger.switch().get("paused"):
                report["paused"] = True
                report["decisions"].append((None, "seat_terms:paused", PAUSED_NOTE))
                break
            seat = _seat(term)
            report["evaluated"] += 1
            if busy:
                out = _waiting()
            else:
                out = self._one(term, report)
                busy = out.get("status") == "waiting"
            self._record(seat, term, out, report)
            if out.get("status") == "done":
                resolved.add(seat)
                if out.get("outcome") in ("expired", "already_off"):
                    report[out["outcome"]] += 1        # removed now / found already off: counted apart
                self._ledger.drop_overdue(seat)
            else:
                self._overdue(seat, term, out, now, report)
        # an item goes when its term is no longer due and open (closed, extended, cleared since); terms past this
        # cycle's limit were not looked at, so theirs stay
        still = {_seat(t) for t in due}
        for seat in list(self._ledger.overdue()):
            if seat in resolved or seat not in still:
                self._ledger.drop_overdue(seat)
        self._last_cycle = {"at": now, "due": len(due), "evaluated": report["evaluated"],
                            "expired": report["expired"], "already_off": report["already_off"],
                            "paused": report["paused"], "waiting": max(0, len(due) - report["evaluated"])}
        return report

    def _one(self, term: dict, report: dict) -> dict:
        from custodian_toolbox.one_writer import WriterBusy  # noqa: PLC0415
        held = contextlib.ExitStack()
        try:
            held.enter_context(self._lock())
        except WriterBusy:
            return _waiting()
        except Exception as exc:  # noqa: BLE001 — no lock, no write: never run expire_seat without it
            report["errors"].append({"uuid": None, "error": f"seat terms: the one-writer lock could not be taken "
                                                            f"({type(exc).__name__})"})
            return {"status": "waiting", "reason": f"the one-writer lock could not be taken ({type(exc).__name__}); "
                                                   f"the next cycle tries again"}
        with held:
            try:
                out = self._expire(address=term["address"], channel=int(term["channel"]),
                                   version=int(term["version"]))
                out = dict(out or {"status": "failed", "reason": "expire_seat answered nothing"})
            except Exception as exc:  # noqa: BLE001 — one term's fault never stops the others; it retries next cycle
                out = {"status": "failed", "reason": f"expire_seat could not run ({type(exc).__name__}); the next "
                                                     f"cycle tries again"}
        if out.get("status") == "failed":
            report["errors"].append({"uuid": None, "error": f"seat terms {_seat(term)}: {out.get('reason')}"})
        return out

    def _record(self, seat: str, term: dict, out: dict, report: dict) -> None:
        what = str(out.get("outcome") if out.get("status") == "done" else out.get("status") or "failed")
        why = str(out.get("reason") or {"expired": "the seat was removed at its end; the term is closed",
                                        "already_off": "the seat was already off; the term is closed"}.get(what, ""))
        report["decisions"].append((seat, f"seat_terms:{what}", why))
        if self._last.get(seat) != (what, why):
            self._last[seat] = (what, why)
            self._say({"seat": seat, "namespace": term.get("namespace"), "version": term.get("version"),
                       "ends_at": term.get("ends_at"), "decision": what, "reason": why})

    def _overdue(self, seat: str, term: dict, out: dict, now: str, report: dict) -> None:
        try:
            late = _utc(now) >= _utc(term["ends_at"]) + OVERDUE_AFTER
        except (KeyError, ValueError):
            late = False
        if not late:
            return
        had = self._ledger.overdue().get(seat)
        item = {"id": f"seat-term:{seat}:v{term.get('version')}", "seat": seat, "address": term.get("address"),
                "channel": term.get("channel"), "namespace": term.get("namespace"), "tier": term.get("tier"),
                "ends_at": term.get("ends_at"), "version": term.get("version"),
                "raised_at": (had or {}).get("raised_at") if (had or {}).get("version") == term.get("version")
                else now,
                "last_error": str(out.get("reason") or out.get("status") or "")[:500],
                "title": f"Access for {term.get('address')} on {term.get('namespace')} should have ended at "
                         f"{term.get('ends_at')} and is still on",
                "actions": ["retry", "remove_by_hand"]}
        self._ledger.put_overdue(seat, item)
        if item["raised_at"] == now:
            report["overdue_raised"].append(item)
            report["decisions"].append((seat, "seat_terms:overdue", f"still on an hour after its end "
                                                                    f"({term.get('ends_at')}): {item['last_error']}"))

    def _say(self, d: dict) -> None:
        try:
            self._log(d)
        except Exception:  # noqa: BLE001, S110 — the session log still has it
            pass


def _seat(term: dict) -> str:
    """One seat's name in the log and the ledger: the address and its channel (no key material)."""
    return f"{term.get('address')}@{term.get('channel')}"


def _waiting() -> dict:
    return {"status": "waiting", "reason": "arann's one-writer lock is held by another write; the next cycle tries "
                                           "again"}


__all__ = ["SeatTermsLane", "InMemorySeatTermsLedger", "SqliteSeatTermsLedger", "seat_terms_enabled",
           "SEAT_TERMS_ENV", "MAX_PER_CYCLE", "OVERDUE_AFTER", "PAUSED_NOTE", "now_iso"]
