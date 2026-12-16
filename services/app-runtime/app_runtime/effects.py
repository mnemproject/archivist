"""The effect outbox — docs/mnem-application-runtime.md §6. The treebook gives crash-safe STATE (a root
advances iff all arikuris landed), but NOT exactly-once external EFFECTS (send email, charge a card, call a
webhook). The messenger `/send` fires its webhook inline on the success branch — neither exactly-once nor
restart-safe (a crash between anchor and fire loses the effect). This is the pattern to REPLACE.

Two mandatory disciplines, both structural here:

  1. **Effect-after-anchor ordering.** Never fire an effect before the anchor that authorizes it. The runtime
     `enqueue`s the intended effect only on the anchor's success branch, then returns; nothing fires inline.
  2. **At-least-once delivery, idempotency-keyed.** A separate worker (`deliver_pending`) drives the queue;
     each task carries a caller-meaningful `idempotency_key` so a redelivery (worker retry, instance restart)
     is a no-op at the receiver. `enqueue` is itself idempotent on `effect_id`, so re-enqueuing the same
     intended effect never doubles it.

Distinct from `index.outbox` (the CHAIN-write outbox): that dedupes by `commit_kuri` (a content-addressed
state change); this dedupes by `effect_id`/`idempotency_key` (a request-scoped external action). A harness
request_id is NOT a commit_kuri — the two outboxes are separate on purpose. Same Protocol + in-memory/sqlite
impls shape as `index.outbox`."""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from typing import Callable, Optional, Protocol, runtime_checkable

PENDING, DELIVERED, FAILED = "pending", "delivered", "failed"


@dataclass(frozen=True)
class EffectTask:
    """One intended external effect. `effect_id` is the outbox's dedup key (enqueue is idempotent on it);
    `idempotency_key` is what the RECEIVER dedupes on (so a redelivery is a no-op end-to-end). `kind` selects
    the deliverer; `payload` is the effect's data. `after_root_kuri` records the anchor this effect trails —
    the effect-after-anchor evidence (an effect with no anchor behind it is a bug)."""
    effect_id: str
    kind: str
    idempotency_key: str
    payload: dict = field(default_factory=dict)
    after_root_kuri: Optional[str] = None
    status: str = PENDING
    attempts: int = 0
    last_error: Optional[str] = None


@runtime_checkable
class EffectOutbox(Protocol):
    def enqueue(self, task: EffectTask) -> None: ...              # idempotent on effect_id
    def get(self, effect_id: str) -> Optional[EffectTask]: ...
    def pending(self) -> list: ...                               # open tasks (pending/failed), FIFO
    def mark_delivered(self, effect_id: str) -> None: ...
    def mark_failed(self, effect_id: str, error: str) -> None: ...  # bumps attempts, stays retryable


class InMemoryEffectOutbox:
    """Volatile effect queue — tests / single instance. Insertion-ordered."""

    def __init__(self) -> None:
        self._rows: dict = {}   # effect_id -> EffectTask

    def enqueue(self, task: EffectTask) -> None:
        self._rows.setdefault(task.effect_id, task)   # idempotent: first enqueue wins

    def get(self, effect_id: str) -> Optional[EffectTask]:
        return self._rows.get(effect_id)

    def pending(self) -> list:
        return [t for t in self._rows.values() if t.status in (PENDING, FAILED)]

    def mark_delivered(self, effect_id: str) -> None:
        t = self._rows.get(effect_id)
        if t is not None:
            self._rows[effect_id] = EffectTask(**{**t.__dict__, "status": DELIVERED, "last_error": None})

    def mark_failed(self, effect_id: str, error: str) -> None:
        t = self._rows.get(effect_id)
        if t is not None:
            self._rows[effect_id] = EffectTask(**{**t.__dict__, "status": FAILED,
                                                  "attempts": t.attempts + 1, "last_error": error})


class SqliteEffectOutbox:
    """Durable effect queue (a file beside the instance, or `:memory:`). `enqueue` is idempotent via the
    effect_id PK (INSERT OR IGNORE). Call `close()` on shutdown."""

    def __init__(self, db_path: str = ":memory:") -> None:
        self._db = sqlite3.connect(db_path)
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS effects ("
            "effect_id TEXT PRIMARY KEY, kind TEXT NOT NULL, idempotency_key TEXT NOT NULL, "
            "payload TEXT NOT NULL, after_root_kuri TEXT, status TEXT NOT NULL, "
            "attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT)")
        self._db.commit()

    def _row(self, r) -> EffectTask:
        return EffectTask(effect_id=r[0], kind=r[1], idempotency_key=r[2], payload=json.loads(r[3]),
                          after_root_kuri=r[4], status=r[5], attempts=r[6], last_error=r[7])

    def enqueue(self, task: EffectTask) -> None:
        self._db.execute(
            "INSERT OR IGNORE INTO effects(effect_id, kind, idempotency_key, payload, after_root_kuri, "
            "status, attempts, last_error) VALUES(?,?,?,?,?,?,?,?)",
            (task.effect_id, task.kind, task.idempotency_key, json.dumps(task.payload),
             task.after_root_kuri, task.status, task.attempts, task.last_error))
        self._db.commit()

    def get(self, effect_id: str) -> Optional[EffectTask]:
        r = self._db.execute("SELECT * FROM effects WHERE effect_id=?", (effect_id,)).fetchone()
        return self._row(r) if r else None

    def pending(self) -> list:
        rows = self._db.execute("SELECT * FROM effects WHERE status IN (?,?) ORDER BY rowid",
                                (PENDING, FAILED)).fetchall()
        return [self._row(r) for r in rows]

    def mark_delivered(self, effect_id: str) -> None:
        self._db.execute("UPDATE effects SET status=?, last_error=NULL WHERE effect_id=?",
                         (DELIVERED, effect_id))
        self._db.commit()

    def mark_failed(self, effect_id: str, error: str) -> None:
        self._db.execute("UPDATE effects SET status=?, attempts=attempts+1, last_error=? WHERE effect_id=?",
                         (FAILED, error, effect_id))
        self._db.commit()

    def close(self) -> None:
        self._db.close()


def deliver_pending(outbox: EffectOutbox, deliver: Callable[[EffectTask], None]) -> dict:
    """Drive the queue once: for each open task, call `deliver(task)` (which MUST be idempotent at the
    receiver, keyed by `task.idempotency_key`) and mark delivered; on error, mark failed (retryable, stays
    in the queue). Returns {delivered, failed}. Run this from a separate at-least-once worker — NEVER inline
    on the request's success branch (that is the messenger anti-pattern §6). Safe to re-run: a redelivered
    effect is a no-op at the receiver, a delivered task is skipped (not in `pending`)."""
    delivered = failed = 0
    for task in outbox.pending():
        try:
            deliver(task)
            outbox.mark_delivered(task.effect_id)
            delivered += 1
        except Exception as e:   # noqa: BLE001 — a failing effect must not stop the queue
            outbox.mark_failed(task.effect_id, str(e))
            failed += 1
    return {"delivered": delivered, "failed": failed}
