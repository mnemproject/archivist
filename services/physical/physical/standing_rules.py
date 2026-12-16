"""The standing rule: one person's pre-approved asks under one approved parent namespace (ST1).

INERT. This module files nothing, signs nothing and reads no chain: it is a record shape, a builder that refuses
everything outside the envelope, and a PURE matcher. Nothing calls the matcher yet (the autoapprover branch is
ST3, behind `MNEM_DELEGATED_ASKS`, default off). Design: mnem-reading-room `docs/design-machine-agents.md` Part 4
(§4.2 to §4.4), on top of the open design `docs/design/delegated-namespace-and-book-asks.md` (#1443, DN2), amended
by decision Q7 (13 Dec 2026): a rule's `may` is a subset of {create_book, join_seat}, and `create_namespace` is
refused by the builder AND by the matcher.

A SEPARATE DOOR, NOT A LOOSENED WALL. `NON_DELEGABLE_KINDS`, `is_non_delegable` and `is_projectless_namespace_book`
(`physical.policy`) are unchanged: every existing reader keeps refusing the asks this door covers. The record is its
own yType (`/ytypes/book_delegation/`, never a `decision_policy`), so an older reader meeting one ignores it and
the ask goes to a human: a downgrade is SLOWER, never LOOSER. The allowed set is a constant of the matcher
(`STANDING_MAY`), not data in the record: a record naming any other kind is refused when built and IGNORED when
read.

What the rule removes is a click, never power: the requester must already be an actant of the parent's own channel,
a person the directory lists as active, and every field of the ask must sit inside the envelope, which the matcher
re-derives itself from structured fields (kind, target, the closed `params`, the requester resolved from the
signature) and from facts the CALLER read (directory standing, the parent's actant set, usage counts derived from
the answered requests, the namespaces that exist). A missing or unreadable fact is a refusal, never a pass.

`join_seat` (ST2: the invite-bound, listener-only seat for a PERSON's machine, see `_join_seat_refusal`) is matched
here too, on the REAL invite record; its facts are `people`, `joiner`, `invites`, `confirmation_verified`, `declined`.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, NamedTuple, Optional
from uuid import UUID, uuid5

from .policy import NON_DELEGABLE_KINDS, NON_DELEGABLE_PARAMS, SEATED_PRINCIPAL, actant_placement_refusal
from .requests import canonical_kind

STANDING_RULE_YTYPE = "/ytypes/book_delegation/"
_STANDING_UUID_NAMESPACE = UUID("5b1d3e7a-92c4-4f08-8a6d-0e3c7f1a9b24")

#: THE ALLOW-LIST, closed in code (design §4.3): the only kinds a standing rule may ever cover.
STANDING_MAY = ("create_book", "join_seat")
STANDING_STATUSES = ("active", "paused", "revoked")
STANDING_PURPOSES = ("code", "data")

#: Hard ceilings (#1443 §3.2). The console may offer lower defaults, never higher.
MAX_PER_DAY = 50
MAX_TOTAL = 500
MAX_DEPTH_CAP = 3
DEFAULT_MAX_DEPTH = 2                      # decided 2026-12-13 (#1443 §9, Q3); the ceiling stays 3
MAX_VALID_DAYS = 365
#: The cool-off between creating a rule and its first possible match (design §4.4: 24 hours from creation).
COOL_OFF = timedelta(hours=24)
NAME_PATTERN_MAX = 64
MAX_PATTERN_STARS = 4
BOOK_NAME_MAX = 63
#: Book names nobody may auto-create. Decided 2026-12-13 (#1443 §9, Q5): the existing list plus `security`,
#: `directory` and `entities`: always a human click. The console may only ADD to it. The structure names the directory and request books use.
RESERVED_BOOK_NAMES = ("admin", "agent", "arann", "custody", "directory", "drive", "entities", "inventory", "keys",
                       "operator", "people", "policy", "principal", "relay", "requests", "security", "whoami")

#: Grantee spellings that are wildcards or kinds, never "a named identity".
_WILDCARD_GRANTEES = ("*", "any", "all", "everyone", SEATED_PRINCIPAL)

_SEGMENT_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}\Z")
_BOOK_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}\Z")
# A name pattern is a GLOB over lowercase book names: literals `[a-z0-9-]` and `*` (any run of those, possibly
# empty), matched against the WHOLE name. It is translated to a regex whose only repeat is `[a-z0-9-]*` over a
# name of at most 63 characters, so the match is polynomial and cannot be made to blow up (a regex pattern could:
# `(a*)*b` style input took seconds). No other metacharacter exists.
_PATTERN_CHARS_RE = re.compile(r"^[a-z0-9\-*]+\Z")
_ISO_DATETIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z\Z")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\Z")

_RECORD_KEYS = {"ytype", "ytype_label", "name", "label", "description", "uuid", "graph", "parent", "grantee", "may",
                "max_depth", "name_pattern", "purposes", "limits", "effective_at", "valid_until", "status",
                "paused_reason", "created_by", "created_at", "confirmed_with"}
_REQUIRED_KEYS = {"ytype", "uuid", "parent", "grantee", "may", "limits", "effective_at", "valid_until", "status",
                  "created_by", "created_at", "confirmed_with"}
_BOOK_ONLY_KEYS = ("max_depth", "name_pattern", "purposes")


# ---- the type ------------------------------------------------------------------------------------------------------
#
# 1.0.0, new. Book-local like `decision_policy`: filed in the custodian's ch3 policy book, leaf per uuid, a
# supersede re-files the same uuid. `x:enum` is advisory (jsonschema ignores it), so the vocabularies are enforced
# by `check_standing_rule` below, exactly as `build_policy` does for `decision_policy`.
STANDING_RULE_LOCAL_TYPE: dict = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json",
    "$version": "1.0.0",
    "$role": "type-definition",
    "name": "book_delegation",
    "label": "Standing Rule",
    "description": (
        "A standing rule in the custodian's policy book: ONE named person may have the custodian's asks of the "
        "listed kinds approved by code, under ONE approved parent namespace, inside hard limits and an expiry. "
        "`may` is a subset of {create_book, join_seat}: create_namespace and every other kind are refused when the "
        "rule is built and ignored when it is read. Created by a human with the authenticator code, effective "
        "after a 24-hour cool-off; only a human resumes a paused rule. A separate door from `decision_policy`: an "
        "older reader ignores this type and the ask goes to a human."
    ),
    "kind": "concrete",
    "final": False,
    "singleton": False,
    "inherits_from": ["/ytypes/base/"],
    "definition": {"predicateGroups": {}},
    "schema": {
        "type": "object",
        "properties": {
            "parent": {"type": "string",
                       "description": "The approved parent namespace path, e.g. /kilai/mnembyte. Never the root, "
                                      "never a top-level (one-segment) path."},
            "grantee": {"type": "string",
                        "description": "The ONE person the rule covers, a named address. Never a wildcard; "
                                       "resolved against the directory at decision time (a person, active)."},
            "may": {"type": "array", "items": {"type": "string", "x:enum": list(STANDING_MAY)},
                    "description": "The allow-list: a subset of {create_book, join_seat}. Closed in code."},
            "max_depth": {"type": "integer",
                          "description": "create_book: how many levels below `parent` an EXISTING namespace a new "
                                         "book goes into may sit (0 = parent itself). Default 2, cap 3."},
            "name_pattern": {"type": "string",
                             "description": "create_book: a glob the new book's name must match IN FULL "
                                            "(anchored at both ends): allowed characters a-z 0-9 - and *, "
                                            "at most 4 stars, at most 64 characters, no regex. Reserved names "
                                            "are refused regardless."},
            "purposes": {"type": "array", "items": {"type": "string", "x:enum": list(STANDING_PURPOSES)},
                         "description": "create_book: the book purposes allowed (code and/or data)."},
            "limits": {"type": "object",
                       "properties": {"per_day": {"type": "integer"}, "total": {"type": "integer"}},
                       "description": "Required. At most 50 a day and 500 in all, counted from the answered "
                                      "requests, never from a counter on the rule."},
            "effective_at": {"type": "string",
                             "description": "UTC datetime (…Z) from which the rule may match: created_at plus the "
                                            "24-hour cool-off at least."},
            "valid_until": {"type": "string",
                            "description": "ISO date the rule expires (inclusive), at most 365 days after creation."},
            "status": {"type": "string", "x:enum": list(STANDING_STATUSES),
                       "description": "active / paused / revoked. The circuit breaker writes paused; only a human "
                                      "writes active or revoked."},
            "paused_reason": {"type": "string", "description": "Required with status paused, absent otherwise."},
            "created_by": {"type": "string", "description": "The address that signed the creation."},
            "created_at": {"type": "string", "description": "UTC datetime (…Z) the rule was created."},
            "confirmed_with": {"type": "object",
                               "properties": {"method": {"type": "string", "x:enum": ["authenticator"]},
                                              "verified_at": {"type": "string"}},
                               "description": "That an authenticator code was verified at creation."},
        },
        "required": sorted(_REQUIRED_KEYS - {"ytype", "uuid"}),
    },
}


# ---- the builder ---------------------------------------------------------------------------------------------------

def _is_address(value: Any) -> bool:
    try:
        from content.directory_machine import is_key_address  # noqa: PLC0415
        return bool(is_key_address(value))
    except Exception:  # noqa: BLE001 — an address that cannot be checked is not one
        return False


def _datetime(value: Any, what: str) -> datetime:
    if not isinstance(value, str) or not _ISO_DATETIME_RE.match(value):
        raise ValueError(f"{what} must be a UTC datetime like 2026-12-14T09:00:00Z")
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        raise ValueError(f"{what} is not a real date and time: {value!r}") from None


def _day(value: Any, what: str) -> date:
    if not isinstance(value, str) or not _ISO_DATE_RE.match(value):
        raise ValueError(f"{what} must be an ISO date like 2027-03-01")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ValueError(f"{what} is not a real date: {value!r}") from None


def _int(value: Any, what: str, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise ValueError(f"{what} must be a whole number from {lo} to {hi}")
    return value


def namespace_segments(path: Any, what: str = "parent") -> list:
    """The segments of a namespace path, or ValueError. Lowercase `[a-z0-9-]` segments, one leading slash, no
    trailing slash, no empty or dotted segment. The root (`/`) has no segments and is refused by the caller."""
    if not isinstance(path, str) or not path.startswith("/") or path.endswith("/") or len(path) > 200:
        raise ValueError(f"{what} must be a namespace path like /team/project (no trailing slash)")
    segments = path[1:].split("/")
    if not all(_SEGMENT_RE.match(s) and not s.isdigit() for s in segments):
        raise ValueError(f"{what} {path!r}: each segment is lowercase letters, digits and dashes, and not all digits "
                         f"(an all-digit segment reads as a channel)")
    return segments


def name_matches(pattern: str, name: str) -> bool:
    """Whether the glob `pattern` matches the WHOLE of `name`. No regex and no backtracking: the pieces between the
    stars are found left to right, the first as a prefix and the last as a suffix, so it is linear in practice
    whatever the pattern (the name is already limited to `[a-z0-9-]`, which is what `*` stands for)."""
    if not isinstance(pattern, str) or not isinstance(name, str):
        return False
    parts = pattern.split("*")
    if len(parts) == 1:
        return name == pattern
    head, tail, middle = parts[0], parts[-1], parts[1:-1]
    if len(name) < len(head) + len(tail) or not name.startswith(head) or not name.endswith(tail):
        return False
    pos, end = len(head), len(name) - len(tail)
    for piece in middle:
        found = name.find(piece, pos, end)
        if found < 0:
            return False
        pos = found + len(piece)
    return True


def check_name_pattern(pattern: Any) -> str:
    """A rule's `name_pattern`, or ValueError: a glob of `a-z 0-9 -` and `*`, at most 64 characters, no `**` (it
    adds nothing)."""
    if not isinstance(pattern, str) or not pattern or len(pattern) > NAME_PATTERN_MAX:
        raise ValueError(f"name_pattern must be 1 to {NAME_PATTERN_MAX} characters")
    if not _PATTERN_CHARS_RE.match(pattern):
        raise ValueError("name_pattern is a glob: a-z 0-9 - and * only (no regex, no dot, no escapes)")
    if "**" in pattern:
        raise ValueError("name_pattern: ** adds nothing, write *")
    if pattern.count("*") > MAX_PATTERN_STARS:
        raise ValueError(f"name_pattern has at most {MAX_PATTERN_STARS} stars")
    return pattern


def standing_rule_problem(record: Any) -> Optional[str]:
    """Why `record` is not a valid standing rule, or None. THE ONE VALIDATOR: the builder runs it on what it builds
    and the matcher runs it on every record it reads, so a hand-written or corrupted record gets the same answer
    on both sides. Unknown fields are refused. PURE."""
    try:
        _check(record)
    except ValueError as exc:
        return str(exc)
    return None


def _check(record: Any) -> None:
    if not isinstance(record, dict):
        raise ValueError("a standing rule is an object")
    if record.get("ytype") != STANDING_RULE_YTYPE:
        raise ValueError(f"not a {STANDING_RULE_YTYPE} record")
    unknown = set(record) - _RECORD_KEYS
    if unknown:
        raise ValueError(f"unknown field(s) {sorted(unknown)}: a standing rule has a closed shape")
    missing = _REQUIRED_KEYS - set(record)
    if missing:
        raise ValueError(f"missing field(s) {sorted(missing)}")
    if not isinstance(record["uuid"], str) or not record["uuid"]:
        raise ValueError("uuid must be a string")

    segments = namespace_segments(record["parent"])
    if len(segments) < 2:
        raise ValueError("parent must be an approved namespace of two or more segments: never the root, never a "
                         "top-level path")

    grantee = record["grantee"]
    if (not isinstance(grantee, str) or grantee.lower() in _WILDCARD_GRANTEES or not _is_address(grantee)):
        raise ValueError("grantee must be ONE person's address (an ss58 address or 0x key), never a wildcard, a "
                         "kind or a name")

    may = record["may"]
    if not isinstance(may, list) or not may or not all(isinstance(k, str) for k in may) or len(set(may)) != len(may):
        raise ValueError("may must be a non-empty list of distinct kinds")
    for kind in may:
        if kind not in STANDING_MAY:
            why = ("create_namespace is never delegable: the custodian approves every namespace by hand"
                   if canonical_kind(kind) in NON_DELEGABLE_KINDS else "it is not on the allow-list")
            raise ValueError(f"may names {kind!r}: {why} (allowed: {list(STANDING_MAY)})")

    if "create_book" in may:
        if "name_pattern" not in record or "purposes" not in record:
            raise ValueError("a create_book rule needs name_pattern and purposes")
        check_name_pattern(record["name_pattern"])
        purposes = record["purposes"]
        if (not isinstance(purposes, list) or not purposes or not all(isinstance(p, str) for p in purposes)
                or len(set(purposes)) != len(purposes) or not all(p in STANDING_PURPOSES for p in purposes)):
            raise ValueError(f"purposes must be a non-empty subset of {list(STANDING_PURPOSES)}")
        _int(record.get("max_depth", DEFAULT_MAX_DEPTH), "max_depth", 0, MAX_DEPTH_CAP)
    else:
        stray = [k for k in _BOOK_ONLY_KEYS if k in record]
        if stray:
            raise ValueError(f"{stray} belong to a create_book rule; this rule does not cover create_book")

    limits = record["limits"]
    if not isinstance(limits, dict) or set(limits) != {"per_day", "total"}:
        raise ValueError("limits must be exactly {per_day, total}")
    per_day = _int(limits["per_day"], "limits.per_day", 1, MAX_PER_DAY)
    total = _int(limits["total"], "limits.total", 1, MAX_TOTAL)
    if per_day > total:
        raise ValueError("limits.per_day cannot exceed limits.total")

    created = _datetime(record["created_at"], "created_at")
    effective = _datetime(record["effective_at"], "effective_at")
    if effective < created + COOL_OFF:
        raise ValueError("effective_at must be at least 24 hours after created_at (the cool-off)")
    until = _day(record["valid_until"], "valid_until")
    if until < effective.date():
        raise ValueError("valid_until is before the rule takes effect")
    if until > (created + timedelta(days=MAX_VALID_DAYS)).date():
        raise ValueError(f"valid_until is more than {MAX_VALID_DAYS} days after created_at")

    status = record["status"]
    if status not in STANDING_STATUSES:
        raise ValueError(f"status must be one of {list(STANDING_STATUSES)}")
    if status == "paused":
        if not isinstance(record.get("paused_reason"), str) or not record["paused_reason"].strip():
            raise ValueError("a paused rule needs a paused_reason")
    elif "paused_reason" in record:
        raise ValueError("paused_reason belongs to a paused rule only")

    if not _is_address(record["created_by"]):
        raise ValueError("created_by is the signing address")
    confirmed = record["confirmed_with"]
    if not isinstance(confirmed, dict) or set(confirmed) != {"method", "verified_at"} \
            or confirmed["method"] != "authenticator":
        raise ValueError("confirmed_with must be {method: authenticator, verified_at}: a rule is created with the "
                         "authenticator code")
    verified = _datetime(confirmed["verified_at"], "confirmed_with.verified_at")
    if verified > created:
        raise ValueError("confirmed_with.verified_at is after created_at")


def build_book_delegation(*, parent: str, grantee: str, may: list, limits: dict, effective_at: str, valid_until: str,
                        created_by: str, created_at: str, confirmed_with: dict, max_depth: Optional[int] = None,
                        name_pattern: Optional[str] = None, purposes: Optional[list] = None,
                        status: str = "active", paused_reason: Optional[str] = None,
                        name: Optional[str] = None, uuid: Optional[str] = None) -> dict:
    """Build a `/ytypes/book_delegation/` yObj, or raise ValueError. Refuses: `create_namespace` or any kind
    outside `STANDING_MAY`; the root or a top-level parent; a wildcard grantee; a missing or over-cap limit, expiry
    or cool-off; a `create_book` rule without a name pattern and purposes; unknown shapes. The caller's clock
    (`created_at`) and the authenticator confirmation are inputs, never read here. Building files nothing."""
    book = isinstance(may, list) and "create_book" in may
    record: dict = {
        "ytype": STANDING_RULE_YTYPE,
        "ytype_label": "Standing Rule",
        "name": name or f"standing-{grantee[:12] if isinstance(grantee, str) else 'rule'}",
        "label": f"standing rule for {grantee} under {parent}",
        "description": "standing rule: the listed asks are approved by code inside the envelope",
        "uuid": uuid or str(uuid5(_STANDING_UUID_NAMESPACE, f"standing:{grantee}:{parent}:{created_at}")),
        "parent": parent,
        "grantee": grantee,
        "may": list(may) if isinstance(may, list) else may,
        "limits": dict(limits) if isinstance(limits, dict) else limits,
        "effective_at": effective_at,
        "valid_until": valid_until,
        "status": status,
        "created_by": created_by,
        "created_at": created_at,
        "confirmed_with": dict(confirmed_with) if isinstance(confirmed_with, dict) else confirmed_with,
        "graph": [],
    }
    if book and max_depth is None:
        max_depth = DEFAULT_MAX_DEPTH
    for key, value in (("max_depth", max_depth), ("name_pattern", name_pattern), ("purposes", purposes)):
        if value is not None:                   # on a rule without create_book the validator says they do not belong
            record[key] = list(value) if isinstance(value, list) else value
    if paused_reason is not None:
        record["paused_reason"] = paused_reason
    _check(record)
    return record


# ---- the matcher ---------------------------------------------------------------------------------------------------

class StandingMatch(NamedTuple):
    """`rule` is the matched rule (or None); `reason` is why nothing matched (None on a match); `by_rule` is each
    rule's own refusal, `(uuid, reason)`, for the audit line and the plain refusal the Inbox shows."""
    rule: Optional[dict]
    reason: Optional[str]
    by_rule: tuple


def _same_address(a: Any, b: Any) -> bool:
    try:
        from content.directory_machine import address_key  # noqa: PLC0415 — compare by public key, lazily
        return isinstance(a, str) and isinstance(b, str) and bool(a) and address_key(a) == address_key(b)
    except Exception:  # noqa: BLE001 — a comparison that cannot be made is not a match
        return False


def _count(facts: dict, key: str) -> Optional[int]:
    value = facts.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def standing_wall(request: Any) -> Optional[str]:
    """The kind-level and params-level walls, for the standing door: the reason `request` can NEVER be covered, or
    None. It is `is_non_delegable` WITHOUT the projectless-namespace-book floor (that floor is exactly what a
    matching rule lifts, for `create_book` inside its parent; `policy.is_projectless_namespace_book` is unchanged
    for every other reader). PURE."""
    if not isinstance(request, dict):
        return "no request to read"
    raw = request.get("kind")
    if not isinstance(raw, str) or not raw:
        return "the request names no kind"
    kind = canonical_kind(raw)
    if raw in NON_DELEGABLE_KINDS or kind in NON_DELEGABLE_KINDS:
        return f"{raw!r} is never delegable: a human decides it, always"
    if kind not in STANDING_MAY:
        return f"{raw!r} is not on the standing allow-list {list(STANDING_MAY)}"
    params = request.get("params")
    if isinstance(params, dict):
        for param, refused in (NON_DELEGABLE_PARAMS.get(kind) or {}).items():
            if params.get(param) in refused:
                return f"params.{param}={params.get(param)!r} on {kind!r} is never delegable"
    return None


def _create_book_refusal(rule: dict, request: dict, facts: dict) -> Optional[str]:
    params = request.get("params")
    if not isinstance(params, dict):
        return "the ask has no params"
    extra = set(params) - {"namespace", "purpose"}
    if extra:
        return (f"params carry {sorted(extra)}: a standing rule covers only a book under a namespace with a "
                f"purpose (no project, no writer, no drive)")
    namespace, purpose, name = params.get("namespace"), params.get("purpose"), request.get("target")
    try:
        parent = namespace_segments(rule["parent"])
        placed = namespace_segments(namespace, "params.namespace")
    except ValueError as exc:
        return str(exc)
    if placed[:len(parent)] != parent:
        return f"namespace {namespace} is not under {rule['parent']}"
    depth = len(placed) - len(parent)
    if depth > rule.get("max_depth", DEFAULT_MAX_DEPTH):
        return f"namespace {namespace} is {depth} level(s) below {rule['parent']}; the rule allows {rule.get('max_depth', DEFAULT_MAX_DEPTH)}"
    # Placement needs BOTH: an actant of the rule's parent channel (design §4.3: the person already governs the
    # subtree) AND of the target namespace's OWN channel (D13, `own_namespace_only`): `covered` alone is never
    # enough. Each namespace must exist and be active (an archived parent with an active child is refused); each is
    # read by path from `facts["namespaces"]`, so one request can be judged against several rules.
    requester = request.get("requester")
    for path in dict.fromkeys((rule["parent"], namespace)):
        refused = _namespace_refusal(path, facts, requester)
        if refused:
            return refused
    if purpose not in rule["purposes"]:
        return f"purpose {purpose!r} is not one of {rule['purposes']}"
    if not isinstance(name, str) or not _BOOK_NAME_RE.match(name) or name in RESERVED_BOOK_NAMES:
        return f"book name {name!r} is not an allowed name (lowercase letters, digits, dashes; not reserved)"
    if not name_matches(rule["name_pattern"], name):
        return f"book name {name!r} does not match the rule's pattern"
    return None


def _namespace_refusal(path: str, facts: dict, requester: Any) -> Optional[str]:
    known = facts.get("namespaces")
    entry = known.get(path) if isinstance(known, dict) else None
    if not isinstance(entry, dict) or entry.get("status") != "active":
        return f"namespace {path} is not a known active namespace (a rule never creates one)"
    return actant_placement_refusal(entry.get("channel"), requester, holder_kind=facts.get("holder_kind"),
                                    actants=entry.get("actants"))


def _rule_refusal(rule: dict, request: dict, now: datetime, facts: dict) -> Optional[str]:
    problem = standing_rule_problem(rule)
    if problem:
        return f"the record is not a valid standing rule ({problem}); ignored"
    wall = standing_wall(request)
    if wall:
        return wall
    kind = canonical_kind(request["kind"])
    if kind not in rule["may"]:
        return f"the rule does not cover {kind!r}"
    if request.get("status") != "pending":
        return f"the request is {request.get('status')!r}, not pending (a decided ask is never re-decided by a rule)"
    if rule["status"] != "active":
        return f"the rule is {rule['status']}; a human decides"
    if now < _datetime(rule["effective_at"], "effective_at"):
        return "the rule's cool-off has not run yet"
    if now.date() > _day(rule["valid_until"], "valid_until"):
        return "the rule has expired"
    if kind == "join_seat":
        # the person, the joiner and the invite are read BY THEIR OWN facts (`people`, `joiner`, `invites`); the
        # requester-level `directory_status` / `holder_kind` belong to create_book and are never consulted here
        return _join_seat_refusal(rule, request, now, facts)
    requester = request.get("requester")
    if not _same_address(requester, rule["grantee"]):
        return "the requester is not the person the rule names"
    # The requester is a person the directory lists as active. An agent, a department machine or a machine is never
    # covered (design Q6): `holder_kind` is the directory's answer. Where it must be an actant is judged per
    # namespace by `_create_book_refusal`.
    standing = facts.get("directory_status")
    if standing != "active":
        return f"the requester's directory standing is {standing!r}, not active"
    if facts.get("holder_kind") != "person":
        return f"the requester is not a person the directory lists ({facts.get('holder_kind')!r})"
    refused = _limit_refusal(rule, facts)
    if refused:
        return refused
    return _create_book_refusal(rule, request, facts)


def _limit_refusal(rule: dict, facts: dict) -> Optional[str]:
    usage = facts.get("usage")
    used = usage.get(rule["uuid"]) if isinstance(usage, dict) else None
    used_today = _count(used, "today") if isinstance(used, dict) else None
    used_total = _count(used, "total") if isinstance(used, dict) else None
    if used_today is None or used_total is None:
        return "usage counts for this rule could not be read; never allow on a count that cannot be read"
    if used_today >= rule["limits"]["per_day"]:
        return "the daily limit is used up"
    if used_total >= rule["limits"]["total"]:
        return "the total limit is used up"
    return None


# ---- join_seat (ST2) -------------------------------------------------------------------------------------------------
#
# WHAT THIS DECIDES, AND WHAT STAYS HUMAN. `join_seat` is NOT a request kind (`mnem_core` REQUEST_KINDS has none): a
# machine really joins by DEPOSIT at the intake, and the toolbox's `join_accept` / `apply_invite_grants` seat it from
# the INVITE. So the "ask" here is the matcher's own name for that seat decision, built by the caller (ST3) from the
# deposit; the matcher reads ONLY these fields, anything else on the ask is ignored and a future fulfilment must read
# only `params` and the invite, never a top-level field of the ask:
#   ask = {kind: "join_seat", status: "pending", requester: <the joining address, resolved from the packet's
#          signature>, params: {invite: <invite id>, nickname: <the packet's nickname>}}
# and the REAL invite record (`content.invites.build_invite`, still `open`) as `facts["invites"][invite_id]`.
#
# What a rule may pre-approve: the SEAT GRANT (one LISTENER seat on exactly the rule's parent) for ONE `unclassified`
# machine of the rule's person, when the person's own machine made the invite and the machine's CONFIRMATION already
# exists. It does not decide the confirmation: `confirm_machine` is non-delegable, the first machine is vouched for by a
# human, and a rule only matches a machine whose confirmation record exists (`facts["confirmation_verified"]`, the
# caller's verdict from `content.machine_confirm`). It never seats an actant, an agent, a department machine, a
# person's root address, a namespace of its own, or anything outside the parent.
#
# Facts (each a refusal when absent or unreadable):
#   people[grantee]       {handle, status, holder_kind, addresses}   KEYED BY THE RULE'S PERSON; the directory's
#                         handle for the grantee, active, a `person`, and the person's ACTIVE addresses
#   joiner                {address, nickname, in_directory}           the joining address as the packet names it;
#                         `in_directory` False = no identity, machine or agent record lists it (an agent's or a
#                         department machine's own join is therefore refused)
#   confirmation_verified {invite_id, address}                        the caller's verdict that the confirmation
#                         STORED ON THE INVITE (`invite["confirmation"]`, saved by `confirm_machine`) verifies
#                         (`content.machine_confirm`); the matcher also checks that object names this invite and address
#   invites, declined, namespaces, usage                              as above
JOIN_PARAMS = ("invite", "nickname")
JOIN_SEAT_KIND = "listener"
JOIN_MACHINE_KIND = "unclassified"                 # a headless or agent kind is the custodian's by hand (Q10, Q6)
#: An invite a rule may seat through lives at most this long (a requested machine invite already lives 72 hours).
MAX_JOIN_INVITE_DAYS = 7
_INVITE_KEYS = {"ytype", "ytype_label", "name", "label", "description", "uuid", "graph", "invite_id", "state",
                "genesis", "deployment", "invited_by", "invited_at", "expires_at", "grants", "kind", "machine_of",
                "machine_kind", "request_uuid", "cool_off_until", "first_name", "last_name", "email", "confirmation"}
_INVITE_REQUIRED = {"invite_id", "state", "invited_by", "invited_at", "expires_at", "grants", "kind", "machine_of",
                    "machine_kind", "confirmation"}
_GRANT_NS_KEYS = {"path", "seat", "channel", "book_uuid", "ends_at"}


def _canonical_nickname(value: Any) -> Optional[str]:
    try:
        from mnem_core.nickname import check_nickname  # noqa: PLC0415 — THE nickname rule, not a copy of it
        return check_nickname(value)
    except Exception:  # noqa: BLE001 — a nickname that cannot be checked is not valid
        return None


def _is_listed_address(value: Any) -> bool:
    return isinstance(value, str) and _is_address(value)


def _in_addresses(address: Any, addresses: Any) -> Optional[bool]:
    """Whether `address` is one of `addresses` BY KEY; None when the list cannot be read (an entry that is not an
    address is unreadable, never skipped)."""
    if not isinstance(addresses, (list, tuple)) or not all(_is_listed_address(a) for a in addresses):
        return None
    return any(_same_address(address, a) for a in addresses)


def _join_seat_refusal(rule: dict, request: dict, now: datetime, facts: dict) -> Optional[str]:
    """PURE. None only when every wall of the join_seat shape holds, else the first refusal."""
    if request.get("status") != "pending":      # also checked by the caller; a wall is cheap to say twice
        return "the request is not pending"
    params = request.get("params")
    if not isinstance(params, dict) or set(params) != set(JOIN_PARAMS):
        return (f"params must be exactly {list(JOIN_PARAMS)}: a standing rule covers only the listener seat of an "
                f"invited machine (no extra field)")
    invite_id, nickname = params["invite"], params["nickname"]
    try:
        from content.invite_prefill import check_invite_id  # noqa: PLC0415 — the real 8 to 64 character id
        check_invite_id(invite_id)
    except Exception:  # noqa: BLE001
        return "the invite id is not valid"
    nick = _canonical_nickname(nickname)
    if nick is None:
        return "the machine nickname is not valid (the canonical nickname rule)"
    requester = request.get("requester")
    if not _is_listed_address(requester):
        return "the joining address is not an address"
    grantee = rule["grantee"]
    # the person: the rule's grantee, read BY GRANTEE (one fact per person, never one value per call)
    people = facts.get("people")
    person = people.get(grantee) if isinstance(people, dict) else None
    if not isinstance(person, dict):
        return "the rule's person could not be read from the directory; never allow without it"
    if person.get("status") != "active":
        return f"the rule's person has directory standing {person.get('status')!r}, not active"
    if person.get("holder_kind") != "person":
        return f"the rule's grantee is not a person the directory lists ({person.get('holder_kind')!r})"
    # the invite: the real record, closed shape
    invites = facts.get("invites")
    invite = invites.get(invite_id) if isinstance(invites, dict) else None
    if not isinstance(invite, dict):
        return "the invite could not be read; never allow without it"
    if not _INVITE_REQUIRED <= set(invite) or set(invite) - _INVITE_KEYS:
        return "the invite has an unknown or missing field; never allow on a shape not understood"
    if invite["invite_id"] != invite_id:
        return "the invite read is not the invite named"
    try:
        from content import invites as invite_mod, machine_invite  # noqa: PLC0415
        status = invite_mod.status_of(invite, now.strftime("%Y-%m-%dT%H:%M:%SZ"))
        held = machine_invite.hold_refusal(invite, now.strftime("%Y-%m-%dT%H:%M:%SZ"))
    except Exception:  # noqa: BLE001
        return "the invite's status could not be read"
    if status != "open":
        return f"the invite is {status!r}, not open (used, revoked or expired invites seat nothing)"
    if held:
        return held
    try:
        lived = _datetime(invite["expires_at"], "expires_at") - _datetime(invite["invited_at"], "invited_at")
    except ValueError:
        return "the invite's dates could not be read"
    if _datetime(invite["invited_at"], "invited_at") > now:
        return "the invite is dated in the future"
    if lived > timedelta(days=MAX_JOIN_INVITE_DAYS):
        return f"the invite lives more than {MAX_JOIN_INVITE_DAYS} days: a rule seats through short invites only"
    if invite["kind"] != "machine" or invite["machine_of"] != person.get("handle") or not person.get("handle"):
        return "the invite is not a machine invite for the rule's person"
    if invite["machine_kind"] != JOIN_MACHINE_KIND:
        return (f"the invite's machine kind is {invite['machine_kind']!r}: only {JOIN_MACHINE_KIND!r} is covered "
                f"(a headless or agent machine is seated by the custodian by hand)")
    actives = person.get("addresses")
    if _in_addresses(grantee, actives) is not True:
        return "the rule's person is not among the person's own active addresses (or they could not be read)"
    made_by = _in_addresses(invite["invited_by"], actives)
    if not made_by:
        return "the invite was not made by an active address of the rule's person"
    grants = invite["grants"]
    if (not isinstance(grants, dict) or set(grants) - {"projects", "books", "namespaces"}
            or grants.get("projects") or grants.get("books")):
        return "the invite grants more than namespaces (a project or a book is the custodian's)"
    seats = grants.get("namespaces")
    if not isinstance(seats, list) or len(seats) != 1 or not isinstance(seats[0], dict):
        return "the invite must grant exactly one namespace seat"
    grant = seats[0]
    if set(grant) - _GRANT_NS_KEYS:
        return "the invite's namespace grant has an unknown field"
    if grant.get("seat") != JOIN_SEAT_KIND:
        return f"the invite's seat is {grant.get('seat')!r}: an actant seat is the custodian's hand only"
    if grant.get("path") != rule["parent"]:
        return f"the invite's namespace {grant.get('path')!r} is not the rule's parent {rule['parent']}"
    known_ns = facts.get("namespaces")
    parent_entry = known_ns.get(rule["parent"]) if isinstance(known_ns, dict) else None
    if "channel" in grant and (not isinstance(parent_entry, dict) or grant["channel"] != parent_entry.get("channel")):
        return "the invite's namespace grant names a channel other than the parent's own"
    # the joiner: a NEW address, never the person's own, never one a record already lists (an agent, a department
    # machine, a contested address); the packet's nickname is the one asked for
    joiner = facts.get("joiner")
    if not isinstance(joiner, dict) or set(joiner) != {"address", "nickname", "in_directory"}:
        return "the joining packet's facts could not be read; never allow without them"
    if not _same_address(joiner["address"], requester):
        return "the joiner fact is about another address"
    if joiner["in_directory"] is not False:
        return "the joining address is already listed in the directory (or that could not be read): not a new machine"
    if _canonical_nickname(joiner["nickname"]) != nick:
        return "the join does not match the packet's nickname"
    if _in_addresses(requester, actives):
        return "the joining address is the person's own: a person's own address is never a new machine"
    stored = invite["confirmation"]
    if (not isinstance(stored, dict) or set(stored) != {"invite_id", "address", "confirmer", "signature"}
            or stored["invite_id"] != invite_id or not _same_address(stored["address"], requester)):
        return ("the invite carries no machine confirmation for this invite and this address (the one "
                "`confirm_machine` stored on it)")
    # who vouched: another ACTIVE address of the person, never the joining address itself (read from the stored object)
    vouched = _in_addresses(stored["confirmer"], actives)
    # (the joiner is never among the person's addresses, the wall above, so "not the joiner itself" follows)
    if vouched is not True:
        return "the stored confirmation was not made by another active address of the person (never the joiner itself)"
    confirmed = facts.get("confirmation_verified")
    if (not isinstance(confirmed, dict) or set(confirmed) != {"invite_id", "address"}
            or confirmed["invite_id"] != invite_id or not _same_address(confirmed["address"], requester)):
        return ("no valid machine confirmation names this invite and this address: vouching for the first machine "
                "is a human act (confirm_machine is never delegable)")
    declined = facts.get("declined")
    seen = _in_addresses(requester, declined)
    if seen is None:
        return "the declined addresses could not be read; never allow without them"
    if seen:
        return "a human already declined this address: a re-request is a human's call"
    known = facts.get("namespaces")
    entry = known.get(rule["parent"]) if isinstance(known, dict) else None
    if not isinstance(entry, dict) or entry.get("status") != "active":
        return f"namespace {rule['parent']} is not a known active namespace"
    return _limit_refusal(rule, facts)


def match_book_delegation(rules: Any, request: Any, *, now: str, facts: Any) -> StandingMatch:
    """The standing rule that covers `request`, if any. PURE: no I/O, no clock (`now` is the caller's UTC datetime
    like `2026-12-14T09:00:00Z`), the same answer every run.

    Reads STRUCTURED fields only: `kind`, `target` (the new book's name), the closed `params`, and `requester` (the
    address as resolved from the signature, never from text). `facts` is what the caller read from outside the ask:
    `directory_status` and `holder_kind` (create_book: about the requester, the directory's person-or-agent answer),
    `namespaces` ({path: {"status", "channel", "actants"}}: each namespace's own channel and its actants, or the
    exception the read raised; the rule's parent AND the target are both read from here), `usage` ({rule uuid:
    {"today", "total"}}; for create_book derived from the answered requests, for join_seat ST3 must count the seats made
    or the invites used under that rule, never a counter on the rule). join_seat facts: `people` ({grantee: {handle,
    status, holder_kind, addresses}}), `joiner` ({address, nickname, in_directory}), `invites` ({id: the real invite
    record, still open, with its stored `confirmation`}), `confirmation_verified` ({invite_id, address}) and
    `declined` (addresses a human declined). Facts are keyed by namespace and by rule, never one
    value per call, so several rules for one person cannot borrow each other's facts. A missing fact is a
    refusal. A walled kind (`create_namespace` and every other `NON_DELEGABLE_KINDS` member) never matches, whatever
    a record says, and a record outside the closed shape is ignored. Several rules may match; the first by uuid
    wins (deterministic). A request text saying "approve" changes nothing: no text is read."""
    try:
        when = _datetime(now, "now")
    except ValueError as exc:
        return StandingMatch(None, f"no usable clock ({exc}); never allow without one", ())
    if not isinstance(facts, dict):
        return StandingMatch(None, "no facts were read; never allow without them", ())
    wall = standing_wall(request)
    if wall:
        return StandingMatch(None, wall, ())
    if not isinstance(rules, (list, tuple)) or not rules:
        return StandingMatch(None, "no standing rule is on file", ())
    ordered = sorted((r for r in rules if isinstance(r, dict)), key=lambda r: str(r.get("uuid")))
    refusals = []
    for rule in ordered:
        try:
            why = _rule_refusal(rule, request, when, facts)
        except Exception as exc:  # noqa: BLE001 — anything the matcher cannot read is a refusal, not a crash
            why = f"could not be evaluated ({type(exc).__name__})"
        if why is None:
            return StandingMatch(rule, None, tuple(refusals))
        refusals.append((str(rule.get("uuid")), why))
    return StandingMatch(None, refusals[0][1] if len(refusals) == 1 else
                         "no standing rule covers this ask: " + "; ".join(r for _, r in refusals), tuple(refusals))


# The wall is structural, so it is asserted where it is defined (an edit that loosens it fails at import, not in
# production): the allow-list never overlaps the walled kinds, and the namespace kinds are walled.
if set(STANDING_MAY) & set(NON_DELEGABLE_KINDS) or "create_namespace" not in NON_DELEGABLE_KINDS:
    raise ImportError("a standing rule may never cover a non-delegable kind, and create_namespace stays walled")
