"""The `session` checkpoint record — the ONE small resumability leaf a session earns
(docs/naming-and-taxonomy.md §2; net-new).

A session owns nothing standing (books record existence; logs record occurrence; billing records
consumption). Ephemeral sessions are never recorded. A session earns exactly ONE small `session`
checkpoint — in the **operator's own principal book** (like `decision_policy`; portability: studio and
cloud both read it) — only when it must survive (it enters `waiting` on user input, or an explicit save).

The payoff: a `waiting` cloud session's compute DIES (scale to zero) and rehydrates from the checkpoint —
waiting costs one yObj, not an idle instance.

Shape (§2): `{uuid, status: active|waiting|closed, surface, binding, transcript{ypath,kuri,as_of},
waiting_on, resume{small cursor}}`. **One leaf per session, OVERWRITTEN** (keyed on the session uuid, like
whoami) — never per-turn appends; the transcript itself stays in `conversations/`, this only points at it.
`closed` is a prunable tombstone.
"""
from __future__ import annotations

import json
from typing import Any, Optional

from .book_local_types import book_local_resolver, define_local_type, local_type_path
from .inspect import read_record
from .navigate import NotInTree
from .schema import validate_yobj

SESSIONS_PREFIX = "/sessions/"
SESSION_YTYPE = "/ytypes/session/"
SESSION_STATUSES = ("active", "waiting", "closed")

_SESSION_TYPE_DOC = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json", "$version": "1.0.0",
    "$role": "type-definition", "name": "session", "label": "Session",
    "description": "Book-local: the ONE small resumability checkpoint a session earns, in the operator's "
                   "principal book. status active|waiting|closed; surface; binding; transcript pointer "
                   "{ypath,kuri,as_of} (the transcript stays in conversations/); waiting_on; resume cursor. "
                   "One leaf per session, overwritten — never per-turn appends.",
    "kind": "concrete", "final": False, "singleton": False, "inherits_from": ["/ytypes/base/"],
    "schema": {"type": "object",
               "properties": {"status": {"type": "string", "x:enum": list(SESSION_STATUSES)},
                              "surface": {"type": "string"}, "binding": {"type": "string"},
                              "transcript": {"type": "object",
                                             "properties": {"ypath": {"type": "string"},
                                                            "kuri": {"type": "string"},
                                                            "as_of": {"type": "string"}}},
                              "waiting_on": {"type": "string"}, "resume": {"type": "object"}},
               "required": ["status"]},
}


def _validate_transcript(transcript: Optional[dict]) -> Optional[dict]:
    """The transcript is a POINTER {ypath, kuri, as_of} into conversations/ — never the transcript itself
    (the checkpoint stays small). Returns a normalized copy, or None."""
    if transcript is None:
        return None
    if not isinstance(transcript, dict):
        raise ValueError("transcript must be a {ypath, kuri, as_of} pointer object")
    out = {k: transcript[k] for k in ("ypath", "kuri", "as_of") if transcript.get(k) is not None}
    return out or None


def build_session(session_uuid: str, *, status: str, surface: Optional[str] = None,
                  binding: Optional[str] = None, transcript: Optional[dict] = None,
                  waiting_on: Optional[str] = None, resume: Optional[dict] = None,
                  name: Optional[str] = None, label: Optional[str] = None,
                  description: Optional[str] = None) -> dict:
    """A schema-valid `session` checkpoint (docs/naming-and-taxonomy.md §2). The record's `uuid` IS the
    session uuid (one leaf per session, overwritten in place). `status` ∈ {active, waiting, closed} (closed
    prunes as a tombstone). `resume` is a SMALL cursor (a dict) — keep it small, this is not the state
    store."""
    if not str(session_uuid or "").strip():
        raise ValueError("a session checkpoint requires a session_uuid")
    if status not in SESSION_STATUSES:
        raise ValueError(f"status={status!r} not in {SESSION_STATUSES}")
    if resume is not None and not isinstance(resume, dict):
        raise ValueError("resume must be a small cursor object (dict)")
    transcript = _validate_transcript(transcript)
    yobj: dict = {
        "ytype": SESSION_YTYPE, "ytype_label": "Session",
        "name": name or f"session-{str(session_uuid)[:8]}",
        "label": label or f"session {str(session_uuid)[:8]}… ({status})",
        "description": description or f"session checkpoint {session_uuid} [{status}]",
        "uuid": str(session_uuid), "graph": [], "status": status,
    }
    for k, v in (("surface", surface), ("binding", binding), ("transcript", transcript),
                 ("waiting_on", waiting_on), ("resume", resume)):
        if v is not None:
            yobj[k] = v
    return yobj


def _ensure_type(book: Any, *, key: bytes, signer: Any) -> None:
    try:
        book.resolve(local_type_path("session"))
    except NotInTree:
        define_local_type(book, _SESSION_TYPE_DOC, key=key, signer=signer)


def session_path(session_uuid: str) -> str:
    return f"{SESSIONS_PREFIX}{session_uuid}.yobj"


def save_session(book: Any, session: dict, *, key: bytes, signer: Any) -> str:
    """Validate (base ⊕ session, book-local) + file the checkpoint at `/sessions/<uuid>.yobj` in the
    operator's principal book. Overwrites the SAME leaf (one per session). Returns the leaf kuri."""
    _ensure_type(book, key=key, signer=signer)
    validate_yobj(session, require_schema=True, load=book_local_resolver(book, key=key))
    if session.get("status") not in SESSION_STATUSES:      # the wall, re-checked
        raise ValueError("session has an unregistered status")
    return book.file(session_path(session["uuid"]), json.dumps(session).encode("utf-8"),
                     key=key, signer=signer, ytype=SESSION_YTYPE)


def list_sessions(book: Any, *, key: bytes, include_closed: bool = True) -> list:
    """Every session checkpoint in the book (uuid order). `include_closed=False` drops `closed` tombstones
    (the resumable sessions only)."""
    sessions = [read_record(book, path, key=key)
                for path, _k in book.walk() if path.startswith(SESSIONS_PREFIX) and path.endswith(".yobj")]
    if not include_closed:
        sessions = [s for s in sessions if s.get("status") != "closed"]
    return sorted(sessions, key=lambda s: s.get("uuid") or "")


def get_session(book: Any, session_uuid: str, *, key: bytes) -> dict:
    return read_record(book, session_path(session_uuid), key=key)
