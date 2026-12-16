"""Replay defense — the `seen_nonce` store docs/mnem-application-runtime.md §4 makes REQUIRED (not
optional) on any public write ingress. A signed request is immutable: replaying the identical bytes passes
signature verification again, so the nonce store is the ONLY wall preventing a spent request from writing
twice (and, with idempotency across the leash, a day-shifted re-ask from silently redrawing a quota).

The contract is one method — `record_if_new(nonce, now)` — which MUST be **atomic** (check-and-record as one
indivisible step): returns True iff the nonce is FRESH (and records it); False iff already seen within
retention (a replay → the gate rejects). A SELECT-then-write is a TOCTOU (two concurrent requests both see
"absent" and both record → both accepted); the impls below are atomic — sqlite via a SINGLE conditional
upsert under its write lock, in-memory under a lock.

Retention MUST be ≥ the max request age (§4): a nonce may be forgotten only once a request bearing it can no
longer be fresh (its timestamp would fail the freshness window anyway), so forgetting it cannot reopen a
replay. Same Protocol + two impls as the chain-write outbox: InMemory (tests / a SINGLE instance) and Sqlite
(a file beside ONE instance).

⚠️ **MULTI-INSTANCE:** neither impl is shared across a fleet — each Cloud Run instance has its own in-memory
set / its own sqlite file, so a replay routed to a DIFFERENT instance is NOT caught. A multi-instance
deployment MUST wire a **shared, atomic** backend (Datastore/Redis) behind this SAME `record_if_new` contract
(an atomic put-if-absent / conditional-write). Per-instance stores defend replay only within one instance."""
from __future__ import annotations

import sqlite3
import threading
import time
from typing import Optional, Protocol, runtime_checkable


@runtime_checkable
class NonceStore(Protocol):
    def record_if_new(self, nonce: str, *, now: int) -> bool: ...   # True = fresh (recorded); False = replay
    def purge(self, *, now: int) -> int: ...                        # drop expired rows; returns count purged


class InMemoryNonceStore:
    """Volatile nonce set with per-entry expiry — for tests and a single ephemeral instance. `record_if_new`
    is atomic under a lock (the check + record cannot interleave). NOT shared across a fleet. Bounds its own
    growth: `record_if_new` opportunistically sweeps expired entries once per purge window (see `_maybe_purge`),
    so on a long-lived instance the set never grows past roughly one window's inserts."""

    def __init__(self, ttl_seconds: int) -> None:
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be > 0 (retention ≥ max request age)")
        self._ttl = ttl_seconds
        self._seen: dict = {}   # nonce -> expiry (unix seconds)
        self._lock = threading.Lock()
        self._purge_bucket: Optional[int] = None   # last window in which we swept (now // ttl)

    def record_if_new(self, nonce: str, *, now: int) -> bool:
        if not nonce:
            raise ValueError("nonce is required (empty nonce cannot be replay-defended)")
        with self._lock:                          # atomic: check + record cannot interleave
            self._maybe_purge_locked(now)         # cheap: sweeps at most once per window
            exp = self._seen.get(nonce)
            if exp is not None and exp > now:
                return False                      # still-live nonce → replay
            self._seen[nonce] = now + self._ttl   # fresh (or expired-and-reused): record
            return True

    def _purge_locked(self, now: int) -> int:
        dead = [n for n, exp in self._seen.items() if exp <= now]
        for n in dead:
            del self._seen[n]
        return len(dead)

    def _maybe_purge_locked(self, now: int) -> None:
        # Sweep only when `now` crosses into a new TTL-wide window — amortizes the O(n) scan to at most once
        # per window regardless of insert rate. Removes only already-expired entries, so it can never evict a
        # live nonce (exactly-once is preserved); the just-to-be-recorded nonce isn't in the set yet.
        bucket = now // self._ttl
        if self._purge_bucket is None or bucket > self._purge_bucket:
            self._purge_bucket = bucket
            self._purge_locked(now)

    def purge(self, *, now: int) -> int:
        with self._lock:
            return self._purge_locked(now)


class SqliteNonceStore:
    """Durable nonce store (a file beside ONE instance, or `:memory:`). `record_if_new` is a SINGLE atomic
    statement — an INSERT that, on the nonce's PK conflict, updates the expiry ONLY IF the existing entry is
    already expired. Fresh (or expired-and-reused) → one row written → True; a still-live nonce → the
    conditional update matches nothing → zero rows written → False (replay). No SELECT-then-write, so no
    TOCTOU under concurrent requests (SQLite serializes writers). Bounds its own growth: `record_if_new`
    opportunistically fires a `DELETE WHERE expiry <= now` once per purge window (see `_maybe_purge`), so on a
    long-lived instance the table never grows past roughly one window's inserts. Call `close()` on shutdown."""

    def __init__(self, db_path: str = ":memory:", *, ttl_seconds: int) -> None:
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be > 0 (retention ≥ max request age)")
        self._ttl = ttl_seconds
        self._db = sqlite3.connect(db_path)
        self._db.execute("CREATE TABLE IF NOT EXISTS nonces (nonce TEXT PRIMARY KEY, expiry INTEGER NOT NULL)")
        self._db.commit()
        self._purge_bucket: Optional[int] = None   # last window in which we swept (now // ttl)

    def record_if_new(self, nonce: str, *, now: int) -> bool:
        if not nonce:
            raise ValueError("nonce is required (empty nonce cannot be replay-defended)")
        self._maybe_purge(now)   # cheap: a single DELETE at most once per window, before the insert
        before = self._db.total_changes
        # ONE atomic statement: insert the nonce; on PK conflict, refresh the expiry ONLY IF the existing
        # entry is expired (reuse). A still-live entry matches the WHERE nowhere → zero rows changed → replay.
        self._db.execute(
            "INSERT INTO nonces(nonce, expiry) VALUES(?, ?) "
            "ON CONFLICT(nonce) DO UPDATE SET expiry=excluded.expiry WHERE nonces.expiry <= ?",
            (nonce, now + self._ttl, now))
        self._db.commit()
        return (self._db.total_changes - before) == 1   # exactly one row written ⇒ fresh; zero ⇒ replay

    def _maybe_purge(self, now: int) -> None:
        # Sweep only when `now` crosses into a new TTL-wide window — amortizes the DELETE to at most once per
        # window regardless of insert rate. Removes only already-expired rows, so it can never evict a live
        # nonce (exactly-once is preserved). Runs BEFORE the insert, so it never touches the fresh nonce.
        bucket = now // self._ttl
        if self._purge_bucket is None or bucket > self._purge_bucket:
            self._purge_bucket = bucket
            self.purge(now=now)

    def purge(self, *, now: int) -> int:
        cur = self._db.execute("DELETE FROM nonces WHERE expiry <= ?", (now,))
        self._db.commit()
        return cur.rowcount

    def close(self) -> None:
        self._db.close()


def now_seconds() -> int:
    """Unix seconds — the clock the freshness window + retention share. Injected so tests can pin time."""
    return int(time.time())
