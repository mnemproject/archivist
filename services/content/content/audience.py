"""The audience-edge ingress lanes — the `follow` and `rsvp` FILERS (docs/naming-and-taxonomy.md §3/§7;
net-new).

The settlement rule (the design's spine, §3): *discovery belongs to the venue; the relationship belongs
to the creator.* However someone finds you, the resulting record settles in YOUR archive's books,
delivered by the venue THROUGH YOUR INGRESS. These two filers are the venue → creator hand-off lanes —
the intake/post-office deposit pattern (`content.mail`, `physical.requests`) reused:

  • `follow` — a human FOLLOW deposited into the creator's book (the audience edge, "you follow me"). It
    settles as a small `follow` record; the follow relationship then reads as a `watch_subscription` with
    `watcher_kind="principal"` (docs §3 — the facet added in sub-PR #5) when the creator wires delivery.
  • `rsvp`   — an attendance deposited into the EVENT's book (§3: rsvp = a deposit into the event's book
    via the generic ingress). Public event = a directory listing too; private = an invitation venue —
    same record, the venue choice differs.

Both are book-local yTypes filed through the one gate, keyed on the depositor so a re-deposit SUPERSEDES
(change your mind: unfollow flips status; change your rsvp response). The filer rebuilds the yObj
server-side and FORCES the depositor identity to the authenticated `by` (an R3 delegation address, or
`api:<principal>`) — no filing a follow/rsvp in another's name (mirrors `mail_filer`).
"""
from __future__ import annotations

import json
from typing import Any, Optional
from uuid import UUID, uuid5

FOLLOW_YTYPE = "/ytypes/follow/"
FOLLOWS_PREFIX = "/follows/"
FOLLOW_STATUSES = ("active", "unfollowed")
_FOLLOW_NS = UUID("2a7c9e14-6b83-4d0f-9e21-3c4d5e6f7a80")

RSVP_YTYPE = "/ytypes/rsvp/"
RSVPS_PREFIX = "/rsvps/"
RSVP_RESPONSES = ("going", "maybe", "declined")
_RSVP_NS = UUID("3b8daf25-7c94-4e10-8f32-4d5e6f7a8b91")


FOLLOW_LOCAL_TYPE = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json", "$version": "1.0.0",
    "$role": "type-definition", "name": "follow", "label": "Follow",
    "description": "Book-local: an audience FOLLOW deposited into the creator's book (docs naming §3) — the "
                   "relationship settles creator-side. follower (who follows) / followed (the creator, "
                   "optional — implied by the book) / via (the venue) / status active|unfollowed. Keyed on "
                   "the depositor: a re-follow supersedes, an unfollow flips status.",
    "kind": "concrete", "final": False, "singleton": False, "inherits_from": ["/ytypes/base/"],
    "schema": {"type": "object",
               "properties": {"follower": {"type": "string"}, "followed": {"type": "string"},
                              "via": {"type": "string"}, "status": {"type": "string",
                                                                    "x:enum": list(FOLLOW_STATUSES)},
                              "created_at": {"type": "string"}},
               "required": ["follower", "status", "created_at"]},
}

RSVP_LOCAL_TYPE = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json", "$version": "1.0.0",
    "$role": "type-definition", "name": "rsvp", "label": "RSVP",
    "description": "Book-local: an attendance deposited into the EVENT's book (docs naming §3) via the "
                   "generic ingress. attendee / event (the listing/event ref) / response going|maybe|"
                   "declined. Keyed on (attendee, event): re-rsvp supersedes (change your response).",
    "kind": "concrete", "final": False, "singleton": False, "inherits_from": ["/ytypes/base/"],
    "schema": {"type": "object",
               "properties": {"attendee": {"type": "string"}, "event": {"type": "string"},
                              "response": {"type": "string", "x:enum": list(RSVP_RESPONSES)},
                              "created_at": {"type": "string"}},
               "required": ["attendee", "event", "response", "created_at"]},
}


def _shard(prefix: str, uuid: str) -> str:
    """Two-level shard on the record's own uuid (stable — a follow/rsvp is a standing edge, not an event,
    so the leaf never moves and a re-deposit supersedes in place), mirroring subscriptions/."""
    return f"{prefix}{uuid[:2]}/{uuid[2:4]}/{uuid}.yobj"


def build_follow(follower: str, *, followed: Optional[str] = None, via: Optional[str] = None,
                 status: str = "active", created_at: str, name: Optional[str] = None,
                 label: Optional[str] = None, description: Optional[str] = None) -> dict:
    """A schema-valid `follow` record (docs/naming-and-taxonomy.md §3). `uuid` is deterministic on
    (follower, followed) — one follow per follower per creator, so a re-follow supersedes and an unfollow
    (status='unfollowed') flips the same leaf. Closed `status` vocab checked HERE."""
    if not str(follower or "").strip():
        raise ValueError("a follow requires a follower")
    if status not in FOLLOW_STATUSES:
        raise ValueError(f"status={status!r} not in {FOLLOW_STATUSES}")
    if not created_at or len(created_at) < 10:
        raise ValueError("created_at is required — an ISO date (YYYY-MM-DD…)")
    yobj: dict = {
        "ytype": FOLLOW_YTYPE, "ytype_label": "Follow",
        "name": name or f"follow-{follower[:8]}",
        "label": label or f"{follower[:8]}… follows ({status})",
        "description": description or f"follow by {follower} [{status}]",
        "uuid": str(uuid5(_FOLLOW_NS, f"follow:{follower}:{followed or ''}")), "graph": [],
        "follower": follower, "status": status, "created_at": created_at,
    }
    for k, v in (("followed", followed), ("via", via)):
        if v is not None:
            yobj[k] = v
    return yobj


def build_rsvp(attendee: str, event: str, *, response: str = "going", created_at: str,
               name: Optional[str] = None, label: Optional[str] = None,
               description: Optional[str] = None) -> dict:
    """A schema-valid `rsvp` record (docs/naming-and-taxonomy.md §3). `uuid` is deterministic on
    (attendee, event) — one rsvp per attendee per event, so changing your response supersedes the same
    leaf. Closed `response` vocab checked HERE."""
    if not str(attendee or "").strip():
        raise ValueError("an rsvp requires an attendee")
    if not str(event or "").strip():
        raise ValueError("an rsvp requires an event (the listing/event ref)")
    if response not in RSVP_RESPONSES:
        raise ValueError(f"response={response!r} not in {RSVP_RESPONSES}")
    if not created_at or len(created_at) < 10:
        raise ValueError("created_at is required — an ISO date (YYYY-MM-DD…)")
    return {
        "ytype": RSVP_YTYPE, "ytype_label": "RSVP",
        "name": name or f"rsvp-{attendee[:8]}",
        "label": label or f"{attendee[:8]}… rsvp {response}",
        "description": description or f"rsvp by {attendee} to {event} [{response}]",
        "uuid": str(uuid5(_RSVP_NS, f"rsvp:{attendee}:{event}")), "graph": [],
        "attendee": attendee, "event": event, "response": response, "created_at": created_at,
    }


def _ensure_type(book: Any, type_doc: dict, type_name: str, *, key: bytes, signer: Any) -> None:
    """Define the book-local type once (idempotent) — the deposit target (a creator's or event's book)
    may not carry it yet, so the lane is self-provisioning, like appstore's `_ensure_type`."""
    from content.book_local_types import define_local_type, local_type_path
    from content.navigate import NotInTree
    try:
        book.resolve(local_type_path(type_name))
    except NotInTree:
        define_local_type(book, type_doc, key=key, signer=signer)


def _deposit(book: Any, yobj: dict, ytype: str, prefix: str, type_doc: dict, type_name: str, *,
             key: bytes, signer: Any, file_arikuri: bool) -> dict:
    """Ensure the book-local type is defined, validate against the book-local resolver, and file at the
    sharded path. Shared by both filers."""
    from content.book_local_types import book_local_resolver   # lazy: keep the import graph loose
    from content.schema import validate_yobj
    _ensure_type(book, type_doc, type_name, key=key, signer=signer)
    validate_yobj(yobj, strict=True, require_schema=True, load=book_local_resolver(book, key=key))
    path = _shard(prefix, yobj["uuid"])
    kuri = book.file(path, json.dumps(yobj, sort_keys=True, separators=(",", ":")).encode(),
                     key=key, signer=signer, ytype=ytype, file_arikuri=file_arikuri)
    return {"path": path, "kuri": kuri, "uuid": yobj["uuid"], "root_kuri": book.root_kuri}


def follow_filer(book, items: list, params: dict, *, key: bytes, signer, file_arikuri: bool = True,
                 by: Optional[str] = None) -> dict:
    """File ONE follow from a spooled ingest envelope — how a venue hands a follow off into the creator's
    book. One `application/json` item carrying the follow fields. The walls, all at drain time (mirroring
    `mail_filer`): the yObj is REBUILT server-side via `build_follow` (closed status vocab, deterministic
    uuid), and `follower` MUST equal the authenticated depositor `by` — no following in another's name."""
    fields = _one_json_item(items, "follow")
    if by is not None and fields.get("follower") != by:
        raise ValueError(f"follower {fields.get('follower')!r} is not the authenticated depositor {by!r} "
                         f"— a follow is filed in one's own name")
    yobj = build_follow(fields["follower"], followed=fields.get("followed"), via=fields.get("via"),
                        status=fields.get("status", "active"), created_at=fields["created_at"],
                        name=fields.get("name"), label=fields.get("label"),
                        description=fields.get("description"))
    return _deposit(book, yobj, FOLLOW_YTYPE, FOLLOWS_PREFIX, FOLLOW_LOCAL_TYPE, "follow",
                    key=key, signer=signer, file_arikuri=file_arikuri)


def rsvp_filer(book, items: list, params: dict, *, key: bytes, signer, file_arikuri: bool = True,
               by: Optional[str] = None) -> dict:
    """File ONE rsvp from a spooled ingest envelope — a deposit into the event's book. One
    `application/json` item carrying the rsvp fields. Rebuilt server-side via `build_rsvp` (closed
    response vocab, deterministic uuid); `attendee` MUST equal the authenticated depositor `by`."""
    fields = _one_json_item(items, "rsvp")
    if by is not None and fields.get("attendee") != by:
        raise ValueError(f"attendee {fields.get('attendee')!r} is not the authenticated depositor {by!r} "
                         f"— an rsvp is filed in one's own name")
    yobj = build_rsvp(fields["attendee"], fields["event"], response=fields.get("response", "going"),
                      created_at=fields["created_at"], name=fields.get("name"),
                      label=fields.get("label"), description=fields.get("description"))
    return _deposit(book, yobj, RSVP_YTYPE, RSVPS_PREFIX, RSVP_LOCAL_TYPE, "rsvp",
                    key=key, signer=signer, file_arikuri=file_arikuri)


def _one_json_item(items: list, lane: str) -> dict:
    if len(items) != 1:
        raise ValueError(f"{lane} filer: exactly one item (the {lane} fields as JSON)")
    if items[0].get("mime_type") != "application/json":
        raise ValueError(f"{lane} filer: the item must be application/json")
    return json.loads(items[0]["data"])


def register_audience_filers() -> None:
    """Register `follow` + `rsvp` in the generic ingest FILERS registry (idempotent). Called by the ingress
    wire-ups — membership in the registry is the drain's closed-vocab wall, checked at decision time."""
    from content import inbox
    inbox.FILERS["follow"] = follow_filer
    inbox.FILERS["rsvp"] = rsvp_filer
