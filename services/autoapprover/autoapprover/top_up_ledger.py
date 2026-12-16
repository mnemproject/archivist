"""The custodian's own ledger of top-up payments: what the automated lane counts its limits from.

The request book cannot be that record. Every seated machine holds the book's key and can re-stage any leaf in
it, its own paid `top_up` included (as `failed`, as `sent: 0`, under another uuid), so limits counted from the
book are limits the requester writes. This ledger is a SQLite file only the custodian's services open
(`TOP_UP_LEDGER_PATH`, one file shared by the autoapprover and arann's by-hand approval on the same host).

Every payment is RESERVED here, inside one write transaction that also re-reads every earlier payment and
re-plans against it, BEFORE the transfer is submitted; it is SETTLED (`paid`, with its block) after. A
reservation that never settles (the process died, the transfer raised, the status write was lost) stays counted
against every limit and blocks the same request from paying again: unknown spends are spent. Only a person
clears one (`clear`), after checking the chain.

Rows are keyed by the request's leaf PATH (`physical.requests.shard_path`), and a uuid already in the ledger under
any path is a duplicate too: one request is paid at most once, however often its status or its dates are rewritten.
A fresh uuid is a new request, held by the rule's cool-down or per-period limit, one of which every rule must set.
"""
from __future__ import annotations

import secrets
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

#: statuses that count against the limits: everything but a row a person cleared
COUNTED = ("reserved", "paid", "unknown")
#: a reservation younger than this may still have its transfer on the way: a person cannot clear it yet
CLEAR_AFTER = timedelta(minutes=15)


def _wall() -> datetime:
    return datetime.now(timezone.utc)


def _aware(v: str) -> datetime:
    d = datetime.fromisoformat(v)
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


class TopUpLedger:
    _SCHEMA = ("CREATE TABLE IF NOT EXISTS payments ("
               "key TEXT PRIMARY KEY, uuid TEXT, requester TEXT NOT NULL, rule TEXT, sent INTEGER NOT NULL, "
               "level INTEGER, status TEXT NOT NULL, reserved_at TEXT NOT NULL, paid_at TEXT, block TEXT, note TEXT)")

    def __init__(self, path: str) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=30)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute(self._SCHEMA)
        cols = {r[1] for r in self._conn.execute("PRAGMA table_info(payments)")}
        for col in ("token", "settled_at"):          # a ledger written before these columns: add them in place
            if col not in cols:
                self._conn.execute(f"ALTER TABLE payments ADD COLUMN {col} TEXT")
                if col == "settled_at":
                    # a paid row from before `settled_at` existed was settled long ago: its paid_at stands in for it
                    self._conn.execute("UPDATE payments SET settled_at = paid_at WHERE status = 'paid'")

    # ---- reads ---------------------------------------------------------------------------------------------
    def _rows(self, where: str = "", args: tuple = ()) -> list[dict]:
        cur = self._conn.execute(
            "SELECT key, uuid, requester, rule, sent, level, status, reserved_at, paid_at, block, note, token, "
            "settled_at FROM payments "
            + where, args)
        cols = [c[0] for c in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]

    def entry(self, key: str) -> Optional[dict]:
        rows = self._rows("WHERE key = ?", (key,))
        return rows[0] if rows else None

    def counted(self) -> list[dict]:
        """Every payment that counts against the limits, as `physical.top_up.plan_top_up` reads them:
        {key, requester, sent, paid_at (aware datetime: the settle time, else the reservation time), rule, status}."""
        out = []
        for r in self._rows(f"WHERE status IN ({','.join('?' * len(COUNTED))})", COUNTED):
            out.append({**r, "paid_at": _aware(r["paid_at"] or r["reserved_at"]),
                        "settled_at": _aware(r["settled_at"]) if r.get("settled_at") else None})
        return out

    # ---- writes --------------------------------------------------------------------------------------------
    def reserve(self, key: str, *, uuid: str, requester: str, rule: Optional[str], now: datetime,
                plan: Callable[[list[dict]], Any]) -> tuple[str, Any, Optional[str]]:
        """Atomically: refuse a key or uuid already in the ledger; else plan against every counted payment and, when
        the plan sends something, reserve it. Returns ("duplicate", entry, None) | ("planned", plan, None) |
        ("reserved", plan, token): the token names THIS reservation, and only it settles it.
        `plan(counted)` returns a TopUpPlan-like object with `route` and `send`. It must not block on the network:
        the ledger's write lock is held while it runs."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                # one payment per leaf PATH and per request UUID: the path is built from the leaf's own fields, so a
                # requester who rewrites a paid leaf's created_at gets a new path but keeps its uuid
                prior = next(iter(self._rows("WHERE (key = ? OR uuid = ?) AND status != 'cleared'", (key, uuid))), None)
                if prior is not None:
                    self._conn.execute("ROLLBACK")
                    return "duplicate", prior, None
                p = plan(self.counted())
                if getattr(p, "route", None) or not getattr(p, "send", 0):
                    self._conn.execute("ROLLBACK")
                    return "planned", p, None
                self._conn.execute("DELETE FROM payments WHERE key = ? AND status = 'cleared'", (key,))
                token = secrets.token_hex(16)
                self._conn.execute(
                    "INSERT INTO payments (key, uuid, requester, rule, sent, level, status, reserved_at, token) "
                    "VALUES (?, ?, ?, ?, ?, ?, 'reserved', ?, ?)",
                    (key, uuid, requester, rule, int(p.send), int(getattr(p, "level", 0) or 0), now.isoformat(),
                     token))
                self._conn.execute("COMMIT")
                return "reserved", p, token
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    def settle(self, key: str, token: str, *, paid_at: datetime, block: Optional[str],
               settled_at: Optional[datetime] = None) -> None:
        """The transfer of reservation `token` returned. `settled_at` is the wall-clock time it was recorded: a
        balance read before it does not yet show it (`execute.Executor._top_up`)."""
        with self._lock:
            self._conn.execute("UPDATE payments SET status = 'paid', paid_at = ?, block = ?, settled_at = ? "
                               "WHERE key = ? AND token = ? AND status IN ('reserved', 'unknown')",
                               (paid_at.isoformat(), block, (settled_at or _wall()).isoformat(), key, token))

    def mark_unknown(self, key: str, token: str, note: str) -> None:
        """The transfer raised: whether it landed is unknown, so the reservation stays counted."""
        with self._lock:
            self._conn.execute("UPDATE payments SET status = 'unknown', note = ? WHERE key = ? AND token = ? "
                               "AND status = 'reserved'", (note[:500], key, token))

    def _one_unsettled(self, key: str, token: Optional[str], note: str, now: Optional[datetime]) -> dict:
        """Inside BEGIN IMMEDIATE: the reserved or unknown row for `key` — the very reservation the person read
        (`token`, from `unsettled()`), never a newer one of the same key — old enough for a person to judge."""
        if not str(note or "").strip():
            raise ValueError("a person's step on a payment says why (what the chain showed)")
        row = self.entry(key)
        if row is None or row["status"] not in ("reserved", "unknown") or row["token"] != token:
            raise LookupError(key)
        if (now or _wall()) - _aware(row["reserved_at"]) < CLEAR_AFTER:
            raise ValueError(f"the payment for {key} was reserved less than {CLEAR_AFTER} ago and may still be "
                             f"landing: check the chain again later")
        return row

    def _judge(self, key: str, token: Optional[str], note: str, now: Optional[datetime], update: str,
               args: tuple) -> bool:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._one_unsettled(key, token, note, now)
                self._conn.execute(update + " WHERE key = ? AND status IN ('reserved', 'unknown')", (*args, key))
                self._conn.execute("COMMIT")
                return True
            except LookupError:
                self._conn.execute("ROLLBACK")
                return False
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    def clear(self, key: str, token: Optional[str], note: str, *, now: Optional[datetime] = None) -> bool:
        """A PERSON's step, after reading the chain: the reserved or unknown payment did NOT happen. The row stays
        (as `cleared`, with the note) and stops counting; the request may then be approved again. True if cleared.
        A reservation younger than `CLEAR_AFTER` is refused: its transfer may still be on its way. The check and
        the change are one transaction, on that reservation's own token."""
        return self._judge(key, token, note, now, "UPDATE payments SET status = 'cleared', note = ?",
                           (note[:500],))

    def confirm(self, key: str, token: Optional[str], note: str, *, block: Optional[str] = None,
                now: Optional[datetime] = None) -> bool:
        """A PERSON's step, after reading the chain: the reserved or unknown payment DID land (in `block`). It is
        marked paid and keeps counting against every limit; it landed around its reservation, so that is its
        settle time (a balance read now already shows it). True if confirmed."""
        return self._judge(key, token, note, now, "UPDATE payments SET status = 'paid', note = ?, block = ?, "
                                                   "settled_at = reserved_at, paid_at = COALESCE(paid_at, reserved_at)",
                           (note[:500], block))

    def unsettled(self) -> list[dict]:
        """The payments whose outcome is not known (reserved or unknown): what a person checks on the chain."""
        return self._rows("WHERE status IN ('reserved', 'unknown') ORDER BY reserved_at")


_OPEN: dict = {}
_OPEN_LOCK = threading.Lock()


def open_ledger(path: Optional[str]) -> Optional[TopUpLedger]:
    """The ledger at `path` (`TOP_UP_LEDGER_PATH`), one connection per path per process; None when unset: with no
    ledger every top_up routes."""
    if not path:
        return None
    with _OPEN_LOCK:
        if path not in _OPEN:
            _OPEN[path] = TopUpLedger(path)
        return _OPEN[path]


__all__ = ["COUNTED", "TopUpLedger", "open_ledger"]
