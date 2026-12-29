"""mnembyte.net spaces (plan row A4b, docs/mnembyte-net-plan.md; decision 11).

A SPACE is where one person's, or one organisation's, files live: its OWN book, with its OWN content key (its own
keyring), written by the drive's ONE seat. The operator, 2026-11-20: "one seat for all the space but each space gets
its separate keyring" — so no seat is minted or registered per space; the drive's seat, already registered on
mnemchain, asks for each space's book itself.

Provisioning a space is one governance request and one registry record:

1. The drive's seat files `create_book` into the custodian's request book — requester = the drive's seat, owning
   project = mnembyte's, `target` = `space-<id>`, and a request uuid DERIVED from the space id, so filing twice
   converges on one request and the custodian's own dedup (the book registration's `origin_request`) on one book.
   A `decision_policy` rule naming the drive's seat lets the custodian fulfil it unattended (G3).
2. The custodian creates the book, seats the drive's seat as its writer, and seals the new book's key to the
   drive's seat — the delivery the drive already collects (`deploy.GrantedBooks`, A2). The request's `result`
   says where the book is (`{book_uuid, channel_id, writer}`, A4a).
3. The registry book (one book, the drive's own) records `space id → book, channel, owner`:
   `requested` while the custodian works, `ready` once the request's result names the book — and only when that
   book's writer is the drive's seat.

The rules, each pinned by a test in tests/test_spaces.py:

- **One space per owner, one request per space.** The space id and the request uuid are both derived (a hash
  of the owner, never the owner itself in a path); every write happens under the registry book's lease.
- **Only the owner's own sign-in makes a personal space; only an organisation's owner or admin makes its space**
  (roles as mnem.com said at sign-in).
- **A space is `ready` only when the custodian said so**: the request is `in_progress`/`done` AND its result names
  a book written by the drive's seat. A rejected request makes the space `refused`; nothing is guessed.
- **The registry never holds a key or an email address** — an owner is the signed-in subject (`mb:<account id>`
  for mnembyte.net's own accounts, plan row N6 — an id minted at sign-up, so a space stays put when an address
  changes; a mnem.com subject under sign-in with mnem.com) or an org id.
"""

from __future__ import annotations

import hashlib
import json
import time
import uuid as _uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Optional, Protocol

SPACE_YTYPE = "/ytypes/drive_space/"
SPACES_FOLDER = ".spaces"
PERSONAL, ORG = "personal", "org"
REQUESTED, SEALING, READY, REFUSED = "requested", "sealing", "ready", "refused"
ORG_MAKERS = ("owner", "admin")
_NAMESPACE = _uuid.UUID("6f3c2b1e-6a0d-5b8e-9a51-6d6e656d6279")      # mnembyte spaces


def _s(description: str) -> dict:
    return {"type": "string", "description": description}


SPACE_LOCAL_TYPE: dict = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json",
    "$version": "1.1.0",
    "$role": "type-definition",
    "name": "drive_space",
    "label": "Drive space",
    "description": ("A mnembyte space: one person's or one organisation's own book, with its own key, written by the "
                    "drive's seat. The record says which book, for whom, and how far its making has come. Book-local "
                    "— the drive's registry, not a shared vocabulary."),
    "kind": "concrete",
    "final": False,
    "singleton": False,
    "inherits_from": ["/ytypes/base/"],
    "definition": {"predicateGroups": {}},
    "schema": {
        "type": "object",
        "properties": {
            "space_id": _s("p-… (a person) or o-… (an organisation): a keyed hash of the owner, never the owner"),
            "kind": {"type": "string", "enum": [PERSONAL, ORG]},
            "owner": _s("the mnem.com subject (a person) or org id (an organisation) — never an email"),
            "state": {"type": "string", "enum": [REQUESTED, SEALING, READY, REFUSED]},
            "attempt": {"type": "integer", "description": "1 for the first ask; a refused space asked again is the next"},
            "request_uuid": _s("the create_book request that makes this space's book"),
            "requested_at": _s("ISO 8601"),
            "requested_by": _s("the mnem.com subject who asked for the space"),
            "book_uuid": _s("the space's book, once the custodian has made it"),
            "channel": {"type": "integer"},
            "ready_at": _s("ISO 8601"),
            "refused_reason": _s("why the custodian refused the request, as it said"),
        },
        "required": ["space_id", "kind", "owner", "state", "request_uuid", "requested_at"],
    },
}

LOCAL_TYPES: tuple = (SPACE_LOCAL_TYPE,)


def resolver(fallback=None):
    from content.schema import _load as _load_global
    from content.schema import ytype_name
    own = {d["name"]: d for d in LOCAL_TYPES}

    def load(name: str) -> dict:
        doc = own.get(ytype_name(name))
        if doc is not None:
            return doc
        return fallback(name) if fallback is not None else _load_global(ytype_name(name))
    return load


@dataclass(frozen=True)
class SpacesConfig:
    """Where spaces live: the registry book and the custodian's request book (each `(uuid, channel)`), the drive's
    seat that asks for every space's book, and the project those books belong to. Both books are the drive's
    OWN bookkeeping: opened by an internal opener, never by the one that serves links."""
    registry: tuple
    requests: tuple
    seat: str
    project_id: str
    id_secret: bytes = b""      # keys the space ids; its OWN secret, never rotated (rotating it orphans every space)
    # NS7 (Q-A9): the namespace every space's book is placed in (`/mnembyte`), named by the tenant's config
    # (`MNEMBYTE_SPACES_NAMESPACE`). None files with no namespace: no standing rule makes
    # such a space (the custodian does, by hand), and NS1b will refuse it.
    namespace: Optional[str] = None


class SpaceError(Exception):
    """A space that may not be made (not the owner's, not an org maker)."""


def space_id(kind: str, owner: str, *, secret: bytes) -> str:
    """`p-…`/`o-…` + an HMAC of (kind, owner) under the drive's secret: the request book is readable by every
    actant of it, so an unkeyed hash would let anyone who knows a subject or org id confirm it has a space."""
    if kind not in (PERSONAL, ORG) or not isinstance(owner, str) or not owner:
        raise SpaceError("a space belongs to a person or an organisation")
    import hmac as _hmac
    digest = _hmac.new(secret, f"mnembyte.space.v1\0{kind}\0{owner}".encode(), hashlib.sha256).hexdigest()[:32]
    return ("p-" if kind == PERSONAL else "o-") + digest


def request_uuid(sid: str, *, seat: str, project_id: str, attempt: int = 1) -> str:
    """The create_book request's uuid: derived from the space, the asking seat, the project and the attempt, so
    filing twice converges on one request, and nobody else's ask can take the space's uuid."""
    return str(_uuid.uuid5(_NAMESPACE, f"{sid}|{seat}|{project_id}|{attempt}"))


def space_path(sid: str) -> str:
    return f"/{SPACES_FOLDER}/{sid[2:4]}/{sid}.yobj"


def iso(t: float) -> str:
    return datetime.fromtimestamp(int(t), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class RequestDesk(Protocol):
    """Where the drive files a governance request and reads it back (the custodian's request book)."""

    def file(self, request: dict) -> None: ...

    def read(self, request: dict) -> Optional[dict]: ...


class BookDesk:
    """A `RequestDesk` over the custodian's request book, opened as a drive book (the drive's seat is an actant
    on it). A request lands at its date shard (`physical.requests.shard_path`), validated against the book-local
    `request` type, and is read back from the same path. Filing never overwrites a leaf the custodian has moved
    past `pending` (the ingest filer's rule): that would erase its answer."""

    def __init__(self, open_book: Callable[[], Any], *, clock: Callable[[], float] = time.time):
        self._open, self._clock = open_book, clock

    @staticmethod
    def _path(request: dict) -> str:
        from physical.requests import shard_path
        return shard_path(request["created_at"], request["uuid"])

    def file(self, request: dict) -> None:
        from physical.requests import REQUEST_LOCAL_TYPE, REQUEST_YTYPE
        from content.schema import ytype_name
        book = self._open()

        def load(name: str) -> dict:
            if ytype_name(name) == REQUEST_LOCAL_TYPE["name"]:
                return REQUEST_LOCAL_TYPE
            from content.schema import _load as _load_global
            return _load_global(ytype_name(name))
        with book.lock:
            have = book.record(self._path(request))
            if isinstance(have, dict) and have.get("status") not in (None, "pending"):
                return                                     # answered already: never regress it to pending
            try:
                book.kl.stage(self._path(request), json.dumps(request, sort_keys=True).encode("utf-8"),
                              recorded_at=iso(self._clock()), ytype=REQUEST_YTYPE, load=load)
                book.push(now=self._clock(), message=f"mnembyte: create_book for {request['target']}")
            except Exception:
                book.discard()
                raise

    def read(self, request: dict) -> Optional[dict]:
        return self._open().record(self._path(request))


# What the custodian's answer means for a space. `in_progress` = book made and writer seated, the key still to be
# sealed by a human (SEALING); `done` = keyed (READY). `rejected`/`failed`/`closed` end the attempt (REFUSED, and
# the person may ask again); `pending`/`routed` mean nobody has answered yet.
_ENDED = ("rejected", "failed", "closed")


@dataclass
class Spaces:
    """The registry (a drive book) plus the desk. `seat` is the drive's own seat — the requester, and the only
    writer a space's book may have. `lease(book)` is `state.LocalState/SharedState.lease`, taken ONLY to write:
    a page view that changes nothing never touches it. `secret` keys the space ids."""

    registry: Callable[[], Any]
    desk: Any
    seat: str
    project_id: str
    lease: Callable[[Any], Any]
    secret: bytes
    clock: Callable[[], float] = time.time
    # NS7: the namespace path carried on every create_book (`params.namespace`); None → none is filed, and the custodian approves by hand.
    # The standing rule that auto-approves these asks places a book only in the project's OWN namespace (D13,
    # `physical.policy.namespace_is_projects_own`): name any other and each space is routed to the custodian.
    namespace: Optional[str] = None
    # `book_ready(uuid, channel)`: can the drive open this book now (its key collected)? Moves a SEALING space to
    # READY when the human seal lands — nothing advances the request leaf from in_progress to done after a seal.
    book_ready: Optional[Callable[[str, int], bool]] = None

    def sid(self, kind: str, owner: str) -> str:
        return space_id(kind, owner, secret=self.secret)

    def get(self, kind: str, owner: str) -> Optional[dict]:
        rec = self.registry().record(space_path(self.sid(kind, owner)))
        return rec if isinstance(rec, dict) else None

    def _request(self, rec: dict) -> dict:
        from physical.requests import build_request
        sid = rec["space_id"]
        params = {"project_id": self.project_id, "purpose": f"mnembyte {rec['kind']} space {sid}"}
        if self.namespace is not None:
            params["namespace"] = self.namespace
        # the uuid does NOT cover the namespace: a space asked for before the namespace was configured re-files
        # under the uuid it already recorded (`request_uuid` on the space), never as a second request
        return build_request("create_book", f"space-{sid}", self.seat, created_at=rec["requested_at"],
                             params=params,
                             uuid=request_uuid(sid, seat=self.seat, project_id=self.project_id,
                                               attempt=int(rec.get("attempt") or 1)))

    def _leaf(self, rec: dict) -> Optional[dict]:
        return self.desk.read({"uuid": rec["request_uuid"], "created_at": rec["requested_at"],
                               "target": f"space-{rec['space_id']}"})

    # ---- making ----------------------------------------------------------------------------------------------

    def ensure(self, kind: str, owner: str, *, by: str, role: Optional[str] = None) -> dict:
        """The space for (`kind`, `owner`), asked for by the signed-in subject `by`: requested if there is none
        (or the last attempt was refused), advanced if the custodian has answered. Returns the record."""
        if kind == PERSONAL and owner != by:
            raise SpaceError("a personal space is made only by its own person")
        if kind == ORG and role not in ORG_MAKERS:
            raise SpaceError("an organisation's space is made by its owner or an admin")
        sid = self.sid(kind, owner)
        book = self.registry()
        with self.lease(book):
            rec = book.record(space_path(sid))
            if isinstance(rec, dict) and rec.get("state") != REFUSED:
                return self._advance(book, rec)
            attempt = int((rec or {}).get("attempt") or 0) + 1
            rec = {"ytype": SPACE_YTYPE, "ytype_label": "Drive space", "name": sid,
                   "label": f"{kind} space {sid}", "description": f"a mnembyte {kind} space",
                   "uuid": str(_uuid.uuid5(_NAMESPACE, "record:" + sid)), "graph": [],
                   "space_id": sid, "kind": kind, "owner": owner, "state": REQUESTED, "attempt": attempt,
                   "requested_at": iso(self.clock()), "requested_by": by}
            rec["request_uuid"] = self._request(rec)["uuid"]
            # The record FIRST, then the request: a crash between them leaves a `requested` space with no request,
            # which `_advance` files later — at a FRESH date (the custodian's loop reads forward from a cursor;
            # a leaf filed at an old date would sit behind it, unseen).
            rec = self._stage(book, rec, f"mnembyte: space {sid} requested (attempt {attempt})")
            self.desk.file(self._request(rec))
            return rec

    def refresh(self, kind: str, owner: str) -> Optional[dict]:
        """The space, advanced if the custodian has answered; None when there is none. Reads WITHOUT the lease and
        takes it only when the record would change (then re-reads under it)."""
        book = self.registry()
        rec = book.record(space_path(self.sid(kind, owner)))
        if not isinstance(rec, dict):
            return None
        if self._next(rec, self._leaf(rec) if rec.get("state") in (REQUESTED, SEALING) else None) is None:
            return rec
        with self.lease(book):
            rec = book.record(space_path(self.sid(kind, owner)))
            return self._advance(book, rec) if isinstance(rec, dict) else None

    def _next(self, rec: dict, leaf: Optional[dict]) -> Optional[dict]:
        """The record the custodian's answer turns `rec` into, or None when nothing changes. Pure."""
        state = rec.get("state")
        if state not in (REQUESTED, SEALING):
            return None
        if not isinstance(leaf, dict):
            # recorded but never filed (the drive stopped between the two): re-ask at a FRESH date
            return dict(rec, requested_at=iso(self.clock()), _refile=True) if state == REQUESTED else None
        status, result = leaf.get("status"), leaf.get("result")
        if state == SEALING:
            # the book exists and the seat writes it: only the key is awaited. A request closed AFTER the book was
            # made never makes the space "could not be made" (asking again would make a second book).
            if status == "done" or (self.book_ready is not None and self._opens(rec)):
                return dict(rec, state=READY, ready_at=iso(self.clock()))
            return None
        if status in _ENDED:
            said = leaf.get("response") or leaf.get("reason") or "the custodian refused it"
            return dict(rec, state=REFUSED, refused_reason=str(said)[:200])
        if status not in ("in_progress", "done") or not isinstance(result, dict):
            return None
        book_uuid, channel, writer = result.get("book_uuid"), result.get("channel_id"), result.get("writer")
        if not isinstance(book_uuid, str) or not book_uuid or not isinstance(channel, int) \
                or isinstance(channel, bool):
            return None
        if writer is None:
            return None                                    # a result that does not say who writes it: wait
        if writer != self.seat:
            return dict(rec, state=REFUSED, refused_reason="the book was made with another writer")
        new_state = READY if status == "done" else SEALING
        if state == new_state and rec.get("book_uuid") == book_uuid:
            return None
        out = dict(rec, state=new_state, book_uuid=book_uuid, channel=channel)
        if new_state == READY:
            out["ready_at"] = iso(self.clock())
        return out

    def _opens(self, rec: dict) -> bool:
        try:
            return bool(self.book_ready(rec["book_uuid"], int(rec["channel"])))
        except Exception:  # noqa: BLE001 — a book the drive cannot open yet is simply not ready
            return False

    def _advance(self, book: Any, rec: dict) -> dict:
        nxt = self._next(rec, self._leaf(rec) if rec.get("state") in (REQUESTED, SEALING) else None)
        if nxt is None:
            return rec
        refile = nxt.pop("_refile", False)
        out = self._stage(book, nxt, f"mnembyte: space {rec['space_id']} {nxt['state']}")
        if refile:
            self.desk.file(self._request(out))
        return out

    def _stage(self, book: Any, rec: dict, message: str) -> dict:
        """Stage + push `rec`; returns the record as the book now holds it."""
        from content.book_local_types import local_type_path
        try:
            type_path = local_type_path(SPACE_LOCAL_TYPE["name"])
            have = book.record(type_path)
            if not isinstance(have, dict) or have.get("$version") != SPACE_LOCAL_TYPE["$version"]:
                # the registry book's own type, beside its records (only this book carries it)
                book.kl.stage(type_path, json.dumps(SPACE_LOCAL_TYPE).encode("utf-8"),
                              recorded_at=iso(self.clock()), ytype="/ytypes/ytype/")
            book.kl.stage(space_path(rec["space_id"]), json.dumps(rec, sort_keys=True).encode("utf-8"),
                          recorded_at=iso(self.clock()), ytype=SPACE_YTYPE, load=resolver(book._book_types()))
            book.push(now=self.clock(), message=message)
        except Exception:
            book.discard()
            raise
        stored = book.record(space_path(rec["space_id"]))
        return stored if isinstance(stored, dict) else rec
