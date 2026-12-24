"""Durable loop state — the resume cursor, the seal-queue, the routed list, the session log.

The process keeps NO durable state of its own: all durable state lives EITHER in the service's state
book (the seal-queue / routed lists / session log — content that a human or the intelligence service
reads) OR in a tiny sqlite watermark file beside the process (the resume cursor — a private
operational watermark, mirrors `bootstrap/watcher.py` SqliteWatchState). On a restart the cursor
rebuilds from the state book if the sqlite file is gone (see `live_app` in api.py). This module is
import-light (stdlib + sqlite only) so the unit tests never touch substrate.

`CursorStore` and `StateBook` are Protocols; `live_app` injects `SqliteCursorStore` + a real
`BookStateStore` over the state book, and tests inject in-memory fakes.
"""
from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import dataclass
from typing import Optional, Protocol


@dataclass(frozen=True)
class Cursor:
    """The loop's resume state: a HIGH-WATER MARK plus the requests it already handled near it.

    `uuid`/`created_at` name the newest request (by leaf path) the loop has handled. The loop does NOT
    resume strictly after it: a request leaf is `requests/<YYYY-MM>/<DD>/<uuid>.yobj`, so a request filed
    later on the same day with a lower uuid — or created before midnight and anchored the next day — lands
    BEHIND that path and a strictly-greater compare never lists it. Instead each tick re-reads from one day
    before the mark (`processor.LOOKBACK_DAYS`), and `seen` — `(day, uuid)` pairs, pruned to that window —
    is what keeps a request it already handled (a routed one stays `pending`) from being handled twice.

    Empty (all None / ()) means "start from the beginning"."""
    uuid: Optional[str] = None
    created_at: Optional[str] = None
    seen: tuple = ()

    def to_json(self) -> str:
        return json.dumps({"uuid": self.uuid, "created_at": self.created_at,
                           "seen": [list(p) for p in self.seen]}, sort_keys=True)

    @classmethod
    def from_json(cls, text: str) -> "Cursor":
        d = json.loads(text)
        return cls(uuid=d.get("uuid"), created_at=d.get("created_at"),
                   seen=tuple(tuple(p) for p in (d.get("seen") or ())))


class CursorStore(Protocol):
    def load(self) -> Cursor: ...
    def save(self, cursor: Cursor) -> None: ...


class StateBook(Protocol):
    """The durable, human/intelligence-readable areas of the service's state book. Kept duck-typed so
    tests inject an in-memory fake; `BookStateStore` (live_app) writes each as a small yObj/dict into
    the state book's own areas (seal-queue/ , routed/ , sessions/)."""
    def append_seal_task(self, task: dict) -> None: ...
    def list_seal_tasks(self) -> list: ...
    def append_routed(self, entry: dict) -> None: ...
    def list_routed(self) -> list: ...
    def append_session_log(self, entry: dict) -> None: ...


class SqliteCursorStore:
    """Persistent single-row cursor (a file beside the process, like the outbox / watch state). A
    restarted container resumes from what it already processed; if the file is gone the cursor is
    empty and the loop re-reads from the book (idempotent — advancing status re-files the same leaf)."""

    _SCHEMA = ("CREATE TABLE IF NOT EXISTS cursor "
               "(id INTEGER PRIMARY KEY CHECK (id = 0), uuid TEXT, created_at TEXT, seen TEXT)")

    def __init__(self, db_path: str = ":memory:") -> None:
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.execute(self._SCHEMA)
        # a cursor file written before the read window has no `seen` column: add it in place. The old
        # watermark is kept; an empty `seen` means the first tick re-reads the window once.
        cols = {r[1] for r in self._conn.execute("PRAGMA table_info(cursor)")}
        if "seen" not in cols:
            self._conn.execute("ALTER TABLE cursor ADD COLUMN seen TEXT")
        self._conn.commit()

    def load(self) -> Cursor:
        row = self._conn.execute("SELECT uuid, created_at, seen FROM cursor WHERE id = 0").fetchone()
        if not row:
            return Cursor()
        seen = tuple(tuple(p) for p in json.loads(row[2])) if row[2] else ()
        return Cursor(uuid=row[0], created_at=row[1], seen=seen)

    def save(self, cursor: Cursor) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO cursor (id, uuid, created_at, seen) VALUES (0, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET uuid = excluded.uuid, created_at = excluded.created_at, "
                "seen = excluded.seen",
                (cursor.uuid, cursor.created_at, json.dumps([list(p) for p in cursor.seen])))


class SqliteBookCursorStore:
    """The same, for ONE of several request books, in a table of its own in the same file. The shared book keeps the
    single-row table above, so a build that knows only that one still resumes from it."""

    _SCHEMA = ("CREATE TABLE IF NOT EXISTS book_cursor "
               "(book_uuid TEXT PRIMARY KEY, uuid TEXT, created_at TEXT, seen TEXT)")

    def __init__(self, db_path: str, book_uuid: str) -> None:
        if not book_uuid:
            raise ValueError("a book's cursor names its book")
        self._book = str(book_uuid)
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        with self._conn:
            self._conn.execute(self._SCHEMA)

    def load(self) -> Cursor:
        row = self._conn.execute("SELECT uuid, created_at, seen FROM book_cursor WHERE book_uuid = ?",
                                 (self._book,)).fetchone()
        if not row:
            return Cursor()
        return Cursor(uuid=row[0], created_at=row[1], seen=tuple(tuple(p) for p in json.loads(row[2] or "[]")))

    def save(self, cursor: Cursor) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO book_cursor (book_uuid, uuid, created_at, seen) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(book_uuid) DO UPDATE SET uuid = excluded.uuid, created_at = excluded.created_at, "
                "seen = excluded.seen",
                (self._book, cursor.uuid, cursor.created_at, json.dumps([list(p) for p in cursor.seen])))


class InMemoryCursorStore:
    """A fake cursor store for tests (and a cold-start default when no sqlite path is configured)."""

    def __init__(self, cursor: Optional[Cursor] = None) -> None:
        self._cursor = cursor or Cursor()

    def load(self) -> Cursor:
        return self._cursor

    def save(self, cursor: Cursor) -> None:
        self._cursor = cursor


class InMemoryStateBook:
    """A fake state book for tests — collects the seal-queue / routed / session-log entries in RAM."""

    def __init__(self) -> None:
        self.seal_tasks: list = []
        self.routed: list = []
        self.session_log: list = []

    def append_seal_task(self, task: dict) -> None:
        self.seal_tasks.append(task)

    def list_seal_tasks(self) -> list:
        return list(self.seal_tasks)

    def append_routed(self, entry: dict) -> None:
        self.routed.append(entry)

    def list_routed(self) -> list:
        return list(self.routed)

    def append_session_log(self, entry: dict) -> None:
        self.session_log.append(entry)


class JsonlStateBook:
    """A durable, append-only StateBook backed by three local .jsonl files (one JSON object per line)
    under `state_dir` — the live default. Crash-safe by construction (appends only), rebuildable by
    reading the files back; the session log here is the processor's LOCAL operational trail (the
    auditable trail stays on-chain: request statuses + the policy rules' version trails). Import-light
    (stdlib), so it lives here rather than in the `.live` seam."""

    def __init__(self, state_dir: str) -> None:
        self._dir = os.path.expanduser(state_dir)
        os.makedirs(self._dir, exist_ok=True)

    def _append(self, name: str, entry: dict) -> None:
        with open(os.path.join(self._dir, name), "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, sort_keys=True) + "\n")

    def _read(self, name: str) -> list:
        path = os.path.join(self._dir, name)
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as f:
            return [json.loads(ln) for ln in f if ln.strip()]

    def append_seal_task(self, task: dict) -> None:
        self._append("seal-queue.jsonl", task)

    def list_seal_tasks(self) -> list:
        return self._read("seal-queue.jsonl")

    def append_routed(self, entry: dict) -> None:
        self._append("routed.jsonl", entry)

    def list_routed(self) -> list:
        return self._read("routed.jsonl")

    def append_session_log(self, entry: dict) -> None:
        self._append("session-log.jsonl", entry)


def build_seal_task(request: dict, *, book_uuid: str, tier: str, grant_block: Optional[str],
                    key_custody_ref: Optional[str], at: str, seat_channel: Optional[int] = None,
                    request_book: Optional[str] = None) -> dict:
    """The `seal_task` record filed into `seal-queue/` after a book grant — everything a human needs
    to run `ops/seal-content-key.py` and finish the grant (then flip the request to `done`). It never
    carries key bytes: `key_custody_ref` is the custody POINTER registered on-chain, not the material.
    `seat_channel` is the custodian's REAL ch1 (its seating record, from AUTOAPPROVER_SEAT_REGISTRY), printed in
    the note so the human never types one; unknown, the note says the CLI's default (MNEM_INVENTORY_CHANNEL)."""
    ch1 = int(seat_channel) if seat_channel else None
    seat = (f"--seat-channel {ch1}" if ch1 else
            "(no --seat-channel: it defaults to MNEM_INVENTORY_CHANNEL, the custodian's own principal channel)")
    return {
        **({"request_book": request_book} if request_book else {}),      # an operator's own; absent = the shared one
        "kind": "seal_task",
        "request_uuid": request.get("uuid"),
        "request_kind": request.get("kind"),
        "requester": request.get("requester"),
        "book_uuid": book_uuid,
        "tier": tier,
        "grant_block": grant_block,
        "key_custody_ref": key_custody_ref,
        "status": "awaiting_seal",
        "created_at": at,
        "seat_channel": ch1,
        "note": f"human runs ops/seal-content-key.py --principal-of <requester> {seat} (the "
                "principal the custodian's seating record vouches for, by the key deliverer's own checks; a "
                "delivery the deliverer HELD is refused there too, never sealed; never a file the requester hands "
                "over), which seals the per-book key v2 to a post-quantum recipient and refuses to seal one v1, "
                "then flips the request status pending in_progress -> done. NEVER automated.",
    }
