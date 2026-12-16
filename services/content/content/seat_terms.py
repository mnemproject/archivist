"""Seat terms: access that ends by itself (docs/seat-expiry-design.md in mnem-reading-room, §1, row X1).

A seat (an address as an `actant` or `listener` on a namespace's channel) may be given an END TIME. The chain has
no place for it (the pallet's seat calls take a channel and an address and nothing else), so the end time lives in
the custodian's DIRECTORY book, one leaf per address and channel:

    /seat-terms/<2 hex of address_key>/<address_key>/<channel>.json

keyed by `address_key` (the address's public key in hex, `content.directory_machine.address_key`), the same keyed
scheme as the cleanup ledger (`/cleanup/<aa>/<address_key>/…`, `custodian_toolbox.tools.key_cleanup`). So one key
spelled under two ss58 prefixes, or as `0x` + hex, has ONE term per channel. An address that does not decode to a
key has no term: the path helper refuses it rather than file it under a `raw:` key no seat would match.

**The record, `seat_term` (book-local 1.1.0, no YIP).** Who and where (`address`, `channel`, `namespace`, `tier`:
`actant` | `listener`), when it ends (`ends_at`, a UTC instant), its `status` (`open` | `ended` | `cleared`), a
`version` bumped on every change (the sweep enqueues a version and does nothing when it moved), who confirmed it
(`set_by`, the console account) and in which act (`set_in`: the ChainAction id, the invite id or the seat digest),
every change in `history`, the notices already sent (`notified`, e.g. `["7d", "1d"]`), and, once ended, `ended`:
how (`expired`, `already_off`, `retired`, `reseated`), when, and what was done (the removal's `tx`, whether the read-back showed
the seat gone, the cleanup command sent).

**The due reader.** `due_terms(terms, before)` lists the OPEN terms whose `ends_at` is at or before `before`,
earliest first; closed terms are never due. The sweep asks with `before = now - SWEEP_GRACE` (E4: a seat is
removed only when `now >= ends_at + 5 minutes`), the notices with `before = now + 7 days` and `now + 1 day`.
`read_terms(db)` reads every well-formed term out of a directory book (a misfiled or tampered leaf is skipped,
never trusted).

Writers (set, extend, clear, the sweep's outcome) are the custodian toolbox's (row X2,
`custodian_toolbox.tools.seat_terms`); the pure builders they use are here: `build_term` (set, continuing the version
on disk), `extend_term`, `clear_term` and `end_term`, each bumping `version` and refusing a term that is not open.
Every builder's output reads back through `read_term`, which also refuses an `ended` term whose `ended` does not say
how (one of `ENDED_HOW`) and when (an instant that parses). Pure but for `read_terms`, which only reads the book it
is handed."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Optional
from uuid import UUID, uuid5

from .directory_common import check_namespace_path
from .directory_machine import address_key, is_key_address

SEAT_TERM_YTYPE = "/ytypes/seat_term/"
SEAT_TERMS_FOLDER = "/seat-terms"
SEAT_TERM_SUFFIX = ".json"
TERM_STATUSES = ("open", "ended", "cleared")
#: The seat a term ends: the same two tiers an invite grants (`content.invites.NAMESPACE_SEATS`).
TERM_TIERS = ("actant", "listener")
#: What each history entry records: the term set, its end moved (extend, or an earlier date), or cleared.
HISTORY_ACTIONS = ("set", "extend", "clear")
#: How a term ended: the sweep removed the seat on time, the seat was already off when it looked, or the machine was
#: retired (or the person revoked) first, or the custodian seated the address again by hand (`reseated`: a seat added
#: after the term was set closes any open term, so a stale `expire_seat` finds a newer version and removes nothing).
#: 1.1.0 added `reseated`.
ENDED_HOW = ("expired", "already_off", "retired", "reseated")
#: E4: the sweeper's clock plus five minutes' grace. A seat is never removed before `ends_at + SWEEP_GRACE`.
SWEEP_GRACE = timedelta(minutes=5)
SET_IN_MAX = 200

_ISO = "%Y-%m-%dT%H:%M:%SZ"
_NS = UUID("5ea7e2a1-4c0d-4b8e-9f3a-7d21c6e8b0f4")

SEAT_TERM_LOCAL_TYPE: dict = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json",
    "$version": "1.1.0",
    "$role": "type-definition",
    "name": "seat_term",
    "label": "Seat term",
    "description": ("Book-local to the directory: when one address's seat (actant or listener) on one namespace "
                    "channel ends, as the custodian confirmed it, and how it ended. One leaf per address and "
                    "channel at /seat-terms/<2 hex>/<address_key>/<channel>.json. `version` moves on every "
                    "change; `history` keeps each one."),
    "kind": "concrete",
    "final": False,
    "singleton": False,
    "inherits_from": ["/ytypes/base/"],
    "definition": {"predicateGroups": {}},
    "schema": {
        "type": "object",
        "properties": {
            "address": {"type": "string"},
            "channel": {"type": "integer"},
            "namespace": {"type": "string"},
            "tier": {"type": "string", "enum": list(TERM_TIERS)},
            "ends_at": {"type": "string"},
            "status": {"type": "string", "enum": list(TERM_STATUSES)},
            "version": {"type": "integer"},
            "set_by": {"type": "string"},
            "set_in": {"type": "string"},
            "set_at": {"type": "string"},
            "history": {"type": "array", "items": {"type": "object", "properties": {
                "action": {"type": "string", "enum": list(HISTORY_ACTIONS)},
                "ends_at": {"type": "string"}, "by": {"type": "string"}, "in": {"type": "string"},
                "at": {"type": "string"}, "version": {"type": "integer"}},
                "required": ["action", "by", "in", "at", "version"]}},
            "notified": {"type": "array", "items": {"type": "string"}},
            "ended": {"type": "object", "properties": {
                "how": {"type": "string", "enum": list(ENDED_HOW)}, "at": {"type": "string"},
                "tx": {"type": "string"}, "read_back": {"type": "boolean"},
                "cleanup_command": {"type": "string"}},
                "required": ["how", "at"]},
        },
        "required": ["address", "channel", "namespace", "tier", "ends_at", "status", "version", "set_by",
                     "set_in", "set_at", "history"],
        # An ended term says how it ended. DECLARED here for any JSON Schema reader of the book's stored copy;
        # mnem-core's yObj validator (`mnem_core.schema._resolve`) merges only `properties` and `required`, so
        # `file_record` does not apply it today. `read_term` enforces it in code (and X2's writers must).
        "allOf": [{"if": {"properties": {"status": {"const": "ended"}}, "required": ["status"]},
                   "then": {"required": ["ended"]}}],
    },
}


def _utc(value: Any, field: str) -> datetime:
    """An ISO 8601 instant (any offset) as an aware UTC datetime; anything else is refused."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} is required (ISO 8601)")
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(f"{field} is not an ISO 8601 instant") from None
    if dt.tzinfo is None:
        raise ValueError(f"{field} must carry a timezone (Z or an offset)")
    return dt.astimezone(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime(_ISO)


def _ceil_second(dt: datetime) -> datetime:
    """`dt` rounded UP to the whole second: an end time is stored never earlier than the one confirmed."""
    return dt.replace(microsecond=0) + timedelta(seconds=1) if dt.microsecond else dt


def term_key(address: Any) -> str:
    """The address's key as the path spells it: lowercase hex of its public key, no `0x`. An address that does not
    decode to a key (a bad checksum, a padded spelling, free text) is refused: it could match no seat."""
    if not is_key_address(address):
        raise ValueError("a seat term is keyed by a chain address (ss58 with a valid checksum, or 0x + 64 hex)")
    key = str(address_key(address)).lower()
    return key[2:] if key.startswith("0x") else key


def _channel(channel: Any) -> int:
    if isinstance(channel, bool) or not isinstance(channel, int) or channel <= 0:
        raise ValueError("channel must be a real channel (a positive integer)")
    return channel


def term_folder(address: Any) -> str:
    """`/seat-terms/<2 hex>/<address_key>`: every term of one address (one leaf per channel it sits on)."""
    key = term_key(address)
    return f"{SEAT_TERMS_FOLDER}/{key[:2]}/{key}"


def term_path(address: Any, channel: Any) -> str:
    """`/seat-terms/<2 hex of address_key>/<address_key>/<channel>.json` in the directory book."""
    return f"{term_folder(address)}/{_channel(channel)}{SEAT_TERM_SUFFIX}"


def term_uuid(genesis: str, address: Any, channel: Any) -> str:
    """One uuid per (archive, key, channel): a re-set term is the same record at a new version."""
    return str(uuid5(_NS, f"{genesis}:seat_term:{term_key(address)}:{_channel(channel)}"))


def _text(value: Any, field: str, *, limit: int = SET_IN_MAX) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit or any(c in value for c in "\r\n\t"):
        raise ValueError(f"{field} is required (one line of at most {limit} characters)")
    return value.strip()


def build_term(*, genesis: str, address: str, channel: int, namespace: str, tier: str, ends_at: str,
               set_by: str, set_in: str, set_at: str, previous: Optional[dict] = None) -> dict:
    """An `open` seat term with a `set` history entry. `ends_at` must be after `set_at` (a term is never set in the
    past) and is rounded UP to the whole second (never earlier than confirmed). Errors name the field, never a
    value.

    `previous` is the term already on disk at this path, if any (it was `ended` or `cleared`): the new term
    CONTINUES its version (previous + 1) and its history, never restarting at 1, so a stale `expire_seat` that
    carries an old version can never match the new seat. An `open` previous term is extended, not set again."""
    if tier not in TERM_TIERS:
        raise ValueError(f"tier must be one of {list(TERM_TIERS)}")
    at, end = _utc(set_at, "set_at"), _ceil_second(_utc(ends_at, "ends_at"))
    if end <= at:
        raise ValueError("ends_at must be after set_at")
    key, ch, ns = term_key(address), _channel(channel), check_namespace_path(namespace)
    by, act = _text(set_by, "set_by"), _text(set_in, "set_in")
    version, history = 1, []
    if previous is not None:
        prev = read_term(term_bytes(previous)) if isinstance(previous, dict) else None
        if prev is None:
            raise ValueError("previous is not a readable seat term")
        if term_key(prev["address"]) != key or prev["channel"] != ch:
            raise ValueError("previous is the term of another address or channel")
        if prev["status"] == "open":
            raise ValueError("this seat already has an open term: extend or clear it, do not set it again")
        version, history = prev["version"] + 1, list(prev.get("history") or ())
    return {
        "ytype": SEAT_TERM_YTYPE, "ytype_label": "Seat term", "name": f"seat-term-{key[:8]}-{ch}",
        "label": f"seat term on {ns}", "description": f"when the {tier} seat on channel {ch} ends",
        "uuid": term_uuid(genesis, address, ch), "graph": [],
        "address": address, "channel": ch, "namespace": ns, "tier": tier, "ends_at": _iso(end),
        "status": "open", "version": version, "set_by": by, "set_in": act, "set_at": _iso(at),
        "history": history + [{"action": "set", "ends_at": _iso(end), "by": by, "in": act, "at": _iso(at),
                               "version": version}],
    }


def ended_refusal(doc: Any) -> Optional[str]:
    """None when `doc`'s `ended` agrees with its `status`, else why not (row X2's must-do (a), enforced in code
    because mnem-core's validator ignores the schema's `allOf`): an `ended` term carries an `ended` object whose
    `how` is one of `ENDED_HOW` and whose `at` parses as an instant, with `tx` and `cleanup_command` one-line
    strings and `read_back` a boolean when given; a term that is not `ended` carries no `ended` object."""
    if not isinstance(doc, dict):
        return "not a term"
    ended = doc.get("ended")
    if doc.get("status") != "ended":
        return None if ended is None else "only an ended term says how it ended"
    if not isinstance(ended, dict):
        return "an ended term must say how it ended"
    if ended.get("how") not in ENDED_HOW:
        return f"ended.how must be one of {list(ENDED_HOW)}"
    try:
        _utc(ended.get("at"), "ended.at")
    except ValueError:
        return "ended.at must be an ISO 8601 instant"
    for field in ("tx", "cleanup_command"):
        if field in ended:
            try:
                _text(ended[field], f"ended.{field}")
            except ValueError:
                return f"ended.{field} must be one line of text"
    if "read_back" in ended and not isinstance(ended["read_back"], bool):
        return "ended.read_back must be true or false"
    if set(ended) - {"how", "at", "tx", "read_back", "cleanup_command"}:
        return "ended carries a field the type does not have"
    return None


def _checked(doc: dict) -> dict:
    """`doc` if it reads back as a well-formed term (so a writer never files what `read_term` would skip)."""
    if read_term(term_bytes(doc)) is None:
        raise ValueError("the term would not read back as a seat term")
    return doc


def _open_term(term: Any) -> dict:
    prev = read_term(term_bytes(term)) if isinstance(term, dict) else None
    if prev is None:
        raise ValueError("term is not a readable seat term")
    if prev["status"] != "open":
        raise ValueError(f"this term is {prev['status']}, not open")
    return json.loads(term_bytes(prev))                               # a deep copy, never the caller's dict


def extend_term(term: dict, *, ends_at: str, by: str, in_: str, at: str) -> dict:
    """The OPEN `term` with its end moved to `ends_at` (later, or earlier: both are an `extend` in the history),
    `version` + 1, and its notices reset (a new date earns its own 7-day and 1-day notice). `ends_at` must be after
    `at` and is rounded up to the whole second, as `build_term` does. A term that is not open is refused: an ended
    seat is seated again with a new term, never extended back on."""
    t = _open_term(term)
    when, end = _utc(at, "at"), _ceil_second(_utc(ends_at, "ends_at"))
    if end <= when:
        raise ValueError("ends_at must be after now")
    by, act = _text(by, "by"), _text(in_, "in")
    t["version"] += 1
    t["ends_at"] = _iso(end)
    t.pop("notified", None)
    t["history"] = list(t.get("history") or ()) + [{"action": "extend", "ends_at": _iso(end), "by": by, "in": act,
                                                     "at": _iso(when), "version": t["version"]}]
    return _checked(t)


def clear_term(term: dict, *, by: str, in_: str, at: str) -> dict:
    """The OPEN `term`, `cleared` (no end: the seat stays until someone takes it off), `version` + 1."""
    t = _open_term(term)
    by, act, when = _text(by, "by"), _text(in_, "in"), _iso(_utc(at, "at"))
    t["version"] += 1
    t["status"] = "cleared"
    t["history"] = list(t.get("history") or ()) + [{"action": "clear", "ends_at": t["ends_at"], "by": by,
                                                     "in": act, "at": when, "version": t["version"]}]
    return _checked(t)


def end_term(term: dict, *, how: str, at: str, tx: Optional[str] = None, read_back: Optional[bool] = None,
             cleanup_command: Optional[str] = None) -> dict:
    """The OPEN `term`, `ended` (`how`: expired | already_off | retired | reseated), `version` + 1, with what was done: the
    removal's `tx`, whether the read-back showed the seat gone, the cleanup command sent."""
    t = _open_term(term)
    if how not in ENDED_HOW:
        raise ValueError(f"how must be one of {list(ENDED_HOW)}")
    ended: dict = {"how": how, "at": _iso(_utc(at, "at"))}
    if tx:
        ended["tx"] = _text(tx, "tx")
    if read_back is not None:
        ended["read_back"] = bool(read_back)
    if cleanup_command:
        ended["cleanup_command"] = _text(cleanup_command, "cleanup_command")
    t["version"] += 1
    t["status"] = "ended"
    t["ended"] = ended
    return _checked(t)


def term_bytes(doc: dict) -> bytes:
    return json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def read_term(raw: bytes, *, path: Optional[str] = None) -> Optional[dict]:
    """The term in `raw`, or None when it is not a well-formed seat term, or (with `path`) is not filed at the
    path its own address and channel give: a misfiled or tampered leaf is ignored, never trusted."""
    try:
        doc = json.loads(raw)
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(doc, dict) or doc.get("ytype") != SEAT_TERM_YTYPE:
        return None
    if doc.get("status") not in TERM_STATUSES or doc.get("tier") not in TERM_TIERS:
        return None
    v = doc.get("version")
    if isinstance(v, bool) or not isinstance(v, int) or v < 1:
        return None
    if ended_refusal(doc) is not None:
        return None
    try:
        where = term_path(doc.get("address"), doc.get("channel"))
        _utc(doc.get("ends_at"), "ends_at")
        check_namespace_path(doc.get("namespace"))
    except ValueError:
        return None
    if path is not None and path != where:
        return None
    return doc


def read_terms(db: Any) -> list:
    """Every well-formed term in the directory book `db` (anything with `leaf_map()` and `retrieve(path)`), in
    path order. An unreadable or misfiled leaf is skipped: one bad leaf never hides the rest."""
    out = []
    for path in sorted(db.leaf_map()):
        if not (path.startswith(SEAT_TERMS_FOLDER + "/") and path.endswith(SEAT_TERM_SUFFIX)):
            continue
        try:
            doc = read_term(db.retrieve(path), path=path)
        except Exception:  # noqa: BLE001
            doc = None
        if doc is not None:
            out.append(doc)
    return out


def due_terms(terms: Iterable[dict], before: str) -> list:
    """The OPEN terms whose `ends_at` is at or before `before` (a UTC instant), earliest first (then by key and
    channel, so the order is stable). A term that is `ended` or `cleared` is never due; one whose end cannot be
    read is skipped. The sweep passes `before = now - SWEEP_GRACE`."""
    cut = _utc(before, "before")
    due = []
    for t in terms:
        if not isinstance(t, dict) or t.get("status") != "open":
            continue
        try:
            end, key = _utc(t.get("ends_at"), "ends_at"), term_key(t.get("address"))
        except ValueError:
            continue
        if end <= cut:
            due.append((end, key, int(t.get("channel") or 0), t))
    return [t for *_, t in sorted(due, key=lambda r: r[:3])]


def sweep_cutoff(now: str) -> str:
    """The `before` the sweep asks `due_terms` with: `now` less the grace (E4)."""
    return _iso(_utc(now, "now") - SWEEP_GRACE)


__all__ = ["SEAT_TERM_YTYPE", "SEAT_TERM_LOCAL_TYPE", "SEAT_TERMS_FOLDER", "SEAT_TERM_SUFFIX", "TERM_STATUSES",
           "TERM_TIERS", "HISTORY_ACTIONS", "ENDED_HOW", "SWEEP_GRACE", "term_key", "term_folder", "term_path",
           "term_uuid", "build_term", "extend_term", "clear_term", "end_term", "ended_refusal", "term_bytes",
           "read_term", "read_terms", "due_terms", "sweep_cutoff"]
