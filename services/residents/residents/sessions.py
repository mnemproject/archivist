"""Server-side sessions for the residents portal (docs/residents-build-plan.md §1.8, R1).

THE COOKIE CARRIES ONLY A RANDOM SESSION ID; THE SESSION LIVES HERE. OAR's cookie was a signed claim any instance
could honour on its own, so a sign-out or a retired person could only be stopped by the instance that saw it, and a
stolen cookie stayed good for its whole twelve hours. Residents keeps the session on the server instead, so that:

- **sign-out ends the session everywhere** (the record is revoked, not just forgotten by one process);
- **retiring a resident ends all their sessions** (`revoke_resident`);
- **a session is short**: an absolute lifetime (8 h) and an idle timeout (1 h), both judged on every request.

The id is 256 random bits. It is never stored: the record is keyed by HMAC(secret, id), so reading the store does
not hand out live session ids. Permissions are NOT in the session: the app reads them from the directory on every
request (§1.8), so a removed right stops at the next click.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time
from dataclasses import dataclass, replace
from typing import Any, Optional, Protocol

ABSOLUTE_SECONDS = 8 * 3600
IDLE_SECONDS = 3600
#: last_seen is written at most this often (a write per click would be a write per click)
TOUCH_EVERY_SECONDS = 300
SESSION_DATABASE_DEFAULT = "residents-login"
_KIND = "ResidentsSession"


@dataclass(frozen=True)
class Session:
    resident_id: str
    email: str
    created_at: float
    last_seen: float
    revoked: bool = False


class SessionStore(Protocol):
    def put(self, key: str, s: Session) -> None: ...
    def get(self, key: str) -> Optional[Session]: ...
    def keys_for(self, resident_id: str) -> list: ...

    def update(self, key: str, change: Any) -> Optional[Session]:
        """Re-read the record and apply `change(current) -> new | None` as ONE atomic step; return what is
        stored after. A refresh written from a copy read earlier could otherwise undo a revoke made by
        another instance in between — the reason this exists. `change` never clears `revoked`."""


class MemorySessionStore:
    """In-process: tests, local mode, a single instance."""

    def __init__(self) -> None:
        self._s: dict = {}
        self._lock = threading.Lock()

    def put(self, key: str, s: Session) -> None:
        with self._lock:
            self._s[key] = s

    def get(self, key: str) -> Optional[Session]:
        return self._s.get(key)

    def keys_for(self, resident_id: str) -> list:
        return [k for k, s in list(self._s.items()) if s.resident_id == resident_id]

    def update(self, key: str, change: Any) -> Optional[Session]:
        with self._lock:
            cur = self._s.get(key)
            new = change(cur)
            if new is not None:
                self._s[key] = new
            return self._s.get(key)


class DatastoreSessionStore:
    """The shared store (Cloud Run may run several instances). Only `resident_id` is indexed, for
    `revoke_resident`; an `expires_at` lets the database's TTL policy delete dead sessions."""

    def __init__(self, client: Any, entity: Any = None) -> None:
        self.client = client
        if entity is None:
            from google.cloud import datastore
            entity = datastore.Entity
        self._entity = entity

    @classmethod
    def for_project(cls, project: str, database: str = SESSION_DATABASE_DEFAULT) -> "DatastoreSessionStore":
        from google.cloud import datastore
        return cls(datastore.Client(project=project, database=database))

    def _ent(self, key: str, s: Session) -> Any:
        import datetime as _dt
        ent = self._entity(key=self.client.key(_KIND, key),
                           exclude_from_indexes=("email", "created_at", "last_seen", "revoked", "expires_at"))
        ent.update({"resident_id": s.resident_id, "email": s.email, "created_at": s.created_at,
                    "last_seen": s.last_seen, "revoked": s.revoked,
                    "expires_at": _dt.datetime.fromtimestamp(s.created_at + ABSOLUTE_SECONDS, tz=_dt.timezone.utc)})
        return ent

    def put(self, key: str, s: Session) -> None:
        self.client.put(self._ent(key, s))

    @staticmethod
    def _session(ent: Any) -> Optional[Session]:
        if ent is None:
            return None
        return Session(resident_id=str(ent.get("resident_id") or ""), email=str(ent.get("email") or ""),
                       created_at=float(ent.get("created_at") or 0), last_seen=float(ent.get("last_seen") or 0),
                       revoked=bool(ent.get("revoked")))

    def get(self, key: str) -> Optional[Session]:
        return self._session(self.client.get(self.client.key(_KIND, key)))

    def update(self, key: str, change: Any) -> Optional[Session]:
        with self.client.transaction():
            cur = self._session(self.client.get(self.client.key(_KIND, key)))
            new = change(cur)
            if new is not None:
                self.client.put(self._ent(key, new))
            return new if new is not None else cur

    def keys_for(self, resident_id: str) -> list:
        q = self.client.query(kind=_KIND)
        q.add_filter("resident_id", "=", resident_id)
        q.keys_only()
        return [e.key.name for e in q.fetch()]


class Sessions:
    def __init__(self, store: SessionStore, secret: bytes, *, now: Any = None) -> None:
        if not secret or len(secret) < 32:
            raise ValueError("Sessions needs a secret of at least 32 bytes")
        self.store = store
        self._secret = secret
        self._now = now or time.time

    def _key(self, sid: str) -> str:
        return hmac.new(self._secret, sid.encode(), hashlib.sha256).hexdigest()

    def create(self, resident_id: str, email: str) -> str:
        if not resident_id:
            raise ValueError("a session needs a resident")
        sid = secrets.token_urlsafe(32)
        now = self._now()
        self.store.put(self._key(sid), Session(resident_id, email, now, now))
        return sid

    def get(self, sid: Optional[str]) -> Optional[Session]:
        """The live session for this id, or None: unknown, revoked, past its absolute life, or idle too long. A
        live session's last_seen is refreshed (at most every TOUCH_EVERY_SECONDS)."""
        if not sid or len(sid) > 128:
            return None
        key = self._key(sid)
        s = self.store.get(key)
        now = self._now()
        if s is None or s.revoked or now - s.created_at >= ABSOLUTE_SECONDS or now - s.last_seen >= IDLE_SECONDS:
            return None
        if now - s.last_seen >= TOUCH_EVERY_SECONDS:
            def touch(cur: Optional[Session]) -> Optional[Session]:
                # re-read inside the store's atomic step: a revoke that landed since stays revoked
                if cur is None or cur.revoked:
                    return None
                return replace(cur, last_seen=max(cur.last_seen, now))
            try:
                s = self.store.update(key, touch)
            except Exception:  # noqa: BLE001 — a lost transaction: serve the session as read, refresh next time
                s = self.store.get(key)
            if s is None or s.revoked:
                return None
        return s

    def revoke(self, sid: Optional[str]) -> None:
        if not sid or len(sid) > 128:
            return
        self.store.update(self._key(sid), _revoked)

    def revoke_resident(self, resident_id: str) -> int:
        """End every session of one resident (retired, or a right removed that the custodian wants to stop now)."""
        n = 0
        for key in self.store.keys_for(resident_id):
            before = self.store.get(key)
            if before is not None and not before.revoked:
                self.store.update(key, _revoked)
                n += 1
        return n


def _revoked(cur: Optional[Session]) -> Optional[Session]:
    return None if cur is None or cur.revoked else replace(cur, revoked=True)
