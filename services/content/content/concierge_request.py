"""Tracked requests — one `concierge_request` per ask, in either direction, superseded in place as it moves
(Part 8 §P2, §P3, docs/project-concierge-build-plan.md).

    <project folder>/requests/<YYYY-MM>/<uuid>.yobj

The status machine is the whole point, and it is closed: the ONLY legal moves are

    open      → asked | cancelled | escalated
    asked     → asked (a follow-up, still unanswered) | waiting | received | cancelled | escalated
    waiting   → received | asked (a follow-up) | cancelled | escalated
    received  → done | waiting (it was not what was wanted)
    escalated → asked | cancelled | done
    done, cancelled                                    terminal

`transition` returns a NEW record (it never mutates its input), refuses an illegal move naming both states,
refuses a `now` before the record's own `updated_at`, and needs a reason to close (done | cancelled). Every
move into `asked` records the Gmail id of the mail that asked:

  * open → asked and escalated → asked are ASKS — appended to `asks[]`; they neither count toward nor reset
    the follow-ups (after a re-ask, `escalation_due` fires again once the next follow-up time passes: the operator
    already holds it);
  * waiting → asked and asked → asked are FOLLOW-UPS — appended to `follow_ups[]`, and only these count
    toward `max_follow_ups`; one beyond it is refused — the caller escalates instead.

Any move may carry `evidence=[…]` (appended, de-duplicated, capped): the arrival proof that closes a request,
The operator's approving reply.

Money rides the same machine (§P3): an invoice is `kind: invoice`; "approved by the operator" is NOT a status —
it is evidence (his reply's Gmail id), recorded, never inferred. The concierge never pays, approves or signs.
"""
from __future__ import annotations

import copy
import re
from datetime import timedelta
from typing import Optional
from uuid import uuid4

from . import project_folder as pf
from .custodian_memory import parse_instant
from .schema import validate_yobj_strict

REQUEST_YTYPE = "/ytypes/concierge_request/"

DIRECTIONS = ("out", "in")
KINDS = ("file", "info", "quote", "invoice", "payment", "contract", "approval", "question")
STATUSES = ("open", "asked", "waiting", "received", "done", "cancelled", "escalated")
TERMINAL = ("done", "cancelled")
CLOSING = TERMINAL
TRANSITIONS: dict = {
    "open": ("asked", "cancelled", "escalated"),
    "asked": ("asked", "waiting", "received", "cancelled", "escalated"),
    "waiting": ("received", "asked", "cancelled", "escalated"),
    "received": ("done", "waiting"),
    "escalated": ("asked", "cancelled", "done"),
    "done": (),
    "cancelled": (),
}

SUBJECT_CHARS = 200
WANTED_WORDS = 60
WHY_WORDS = 60
CLOSED_WORDS = 60
EVIDENCE_ITEMS = 20
EVIDENCE_CHARS = 300
FOLLOW_UPS = 20
ASKS = 10
MAX_FOLLOW_UPS = 3
FOLLOW_UP_DAYS = 3                 # spaced three days, then escalate (§P2)

_CURRENCY_RE = re.compile(r"[A-Z]{3}")      # fullmatch only

_s, _obj, _strings = pf._s, pf._obj, pf._strings

REQUEST_LOCAL_TYPE: dict = pf._doc(
    "concierge_request", "Concierge request",
    "One tracked ask in a project — the concierge asking someone (out) or someone asking the concierge (in): "
    "what is wanted and why, the evidence, its status on a closed machine, its follow-ups, and why it closed. "
    "Superseded in place. Book-local, in the team book.",
    {"project_id": _s("the project", 512),
     "direction": {"type": "string", "enum": list(DIRECTIONS)},
     "kind": {"type": "string", "enum": list(KINDS)},
     "party": _s("the other side: the actant's ss58 directory address, or contact:<email> of the project", 330),
     "subject": _s("what it is about", SUBJECT_CHARS),
     "wanted": _s(f"what is wanted, at most {WANTED_WORDS} words", WANTED_WORDS * pf.CHARS_PER_WORD),
     "why": _s(f"why, at most {WHY_WORDS} words", WHY_WORDS * pf.CHARS_PER_WORD),
     "evidence": _strings("Gmail ids, file paths, the sentence that shows it", EVIDENCE_ITEMS, EVIDENCE_CHARS),
     "status": {"type": "string", "enum": list(STATUSES)},
     "amount": _obj({"value": {"type": "number", "minimum": 0}, "currency": _s("ISO 4217, three letters", 3)},
                    ["value", "currency"]),
     "due_at": _s("ISO 8601 or empty"),
     "asks": {"type": "array", "maxItems": ASKS, "items": _obj(
         {"at": _s("ISO 8601"), "gmail": _s("the asking mail's Gmail id", 128)}, ["at", "gmail"])},
     "follow_ups": {"type": "array", "maxItems": FOLLOW_UPS, "items": _obj(
         {"at": _s("ISO 8601"), "gmail": _s("the follow-up mail's Gmail id", 128)}, ["at", "gmail"])},
     "next_follow_up_at": _s("ISO 8601 or empty"),
     "max_follow_ups": {"type": "integer", "minimum": 0, "maximum": 10},
     "closed_at": _s("ISO 8601 or empty"),
     "closed_because": _s(f"why it closed, at most {CLOSED_WORDS} words", CLOSED_WORDS * pf.CHARS_PER_WORD),
     "by": _s("the model id that filed it", 200),
     "created_at": _s("ISO 8601"), "updated_at": _s("ISO 8601")},
    ["project_id", "direction", "kind", "party", "subject", "wanted", "why", "evidence", "status", "due_at",
     "asks", "follow_ups", "next_follow_up_at", "max_follow_ups", "closed_at", "closed_because", "by", "created_at",
     "updated_at"])

# 1.1.0 — a party may be `contact:<email>`, one of the project's contacts (Part 11 Z4).
REQUEST_LOCAL_TYPE["$version"] = "1.1.0"

LOCAL_TYPES: tuple = (REQUEST_LOCAL_TYPE,)

CONTACT_PREFIX = "contact:"


def valid_party(value) -> str:
    """An actant's ss58, or `contact:<email>` (normalized) — which project it belongs to is the caller's check."""
    if isinstance(value, str) and value.startswith(CONTACT_PREFIX):
        return CONTACT_PREFIX + pf.email(value[len(CONTACT_PREFIX):], "the party's email")
    return pf.ss58(value, "party")


def resolver(fallback=None):
    from .schema import _load as _load_global, ytype_name
    own = {d["name"]: d for d in LOCAL_TYPES}

    def load(name: str) -> dict:
        doc = own.get(ytype_name(name))
        if doc is not None:
            return doc
        return fallback(name) if fallback is not None else _load_global(ytype_name(name))
    return load


def _uuid(value) -> str:
    return pf.canonical_uuid(value, "uuid")


def _amount(amount) -> Optional[dict]:
    if amount is None:
        return None
    pf.known_keys(amount, ("value", "currency"), "amount")
    value, cur = amount.get("value"), amount.get("currency")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value or value < 0 \
            or value == float("inf"):
        raise ValueError(f"amount.value is a number ≥ 0, got {value!r}")
    if not isinstance(cur, str) or not _CURRENCY_RE.fullmatch(cur):
        raise ValueError(f"amount.currency is three capital letters (ISO 4217), got {cur!r}")
    return {"value": value, "currency": cur}


def request_path(folder: str, created_at: str, uuid: str) -> str:
    """`<folder>/requests/<YYYY-MM>/<uuid>.yobj` — sharded by the month it was filed."""
    at = parse_instant(pf.instant(created_at, "created_at"))
    return f"{pf.folder_path(folder)}/requests/{at:%Y-%m}/{_uuid(uuid)}.yobj"


def _validated(rec: dict) -> dict:
    validate_yobj_strict(rec, load=resolver())
    return rec


def build_request(*, project_id: str, direction: str, kind: str, party: str, subject: str, wanted: str,
                  why: str, created_at: str, by: str = "", evidence=None, amount=None, due_at: str = "",
                  max_follow_ups: int = MAX_FOLLOW_UPS, uuid: Optional[str] = None) -> dict:
    """A NEW request, status open. `uuid` is a fresh uuid4 unless given (re-filing the same ask idempotently)."""
    u = _uuid(uuid) if uuid is not None else str(uuid4())
    pid = pf.valid_project_id(project_id)
    subj = pf.chars(subject, SUBJECT_CHARS, "subject")
    k = pf.choice(kind, KINDS, "kind")
    rec = {**pf._envelope(REQUEST_YTYPE, "Concierge request", u, subj, f"a {k} request in {pid}", u),
           "project_id": pid, "direction": pf.choice(direction, DIRECTIONS, "direction"), "kind": k,
           "party": valid_party(party), "subject": subj,
           "wanted": pf.bounded(wanted, WANTED_WORDS, "wanted"), "why": pf.bounded(why, WHY_WORDS, "why"),
           "evidence": pf.string_list(evidence, "evidence", max_items=EVIDENCE_ITEMS, max_chars=EVIDENCE_CHARS),
           "status": "open", "due_at": pf.instant(due_at, "due_at", required=False), "asks": [], "follow_ups": [],
           "next_follow_up_at": "", "max_follow_ups": pf.integer(max_follow_ups, "max_follow_ups", lo=0, hi=10),
           "closed_at": "", "closed_because": "", "by": pf.chars(by, 200, "by", required=False),
           "created_at": pf.instant(created_at, "created_at"), "updated_at": pf.instant(created_at, "created_at")}
    amt = _amount(amount)
    if amt is not None:
        rec["amount"] = amt
    return _validated(rec)


def _after(now: str, days: int) -> str:
    return (parse_instant(now) + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def transition(req: dict, to: str, *, now: str, because: Optional[str] = None, gmail: Optional[str] = None,
               evidence=None) -> dict:
    """`req` moved to `to`, as a NEW record. Refused: an illegal move (naming both states); a `now` before the
    record's `updated_at`; closing (done | cancelled) without `because`; a move into asked without `gmail`; a
    follow-up beyond `max_follow_ups`; `because` or `gmail` where the move would not record them (they are
    never silently dropped). `evidence` is allowed on any move: appended, de-duplicated, at most
    EVIDENCE_ITEMS in all."""
    if not isinstance(req, dict) or req.get("ytype") != REQUEST_YTYPE:
        raise ValueError("transition takes a concierge_request (build_request)")
    frm = req.get("status")
    if frm not in TRANSITIONS:
        raise ValueError(f"the request's status {frm!r} is not a status")
    pf.choice(to, STATUSES, "the new status")
    if to not in TRANSITIONS[frm]:
        raise ValueError(f"a request does not move from {frm} to {to}"
                         + (f" ({frm} is terminal)" if frm in TERMINAL else ""))
    now = pf.instant(now, "now")
    if req.get("updated_at") and parse_instant(now) < parse_instant(req["updated_at"]):
        raise ValueError(f"now ({now}) is before the request was last updated ({req['updated_at']})")
    if because is not None and to not in CLOSING:
        raise ValueError(f"because is recorded only on closing (done | cancelled), not on {frm} → {to}")
    if gmail is not None and to != "asked":
        raise ValueError(f"gmail is recorded only on a move into asked, not on {frm} → {to}")
    out = copy.deepcopy(req)
    out["status"], out["updated_at"] = to, now
    if evidence is not None:
        added = pf.string_list(evidence, "evidence", max_items=EVIDENCE_ITEMS, max_chars=EVIDENCE_CHARS)
        merged = list(out["evidence"])
        merged += [e for e in dict.fromkeys(added) if e not in merged]
        if len(merged) > EVIDENCE_ITEMS:
            raise ValueError(f"a request holds at most {EVIDENCE_ITEMS} items of evidence")
        out["evidence"] = merged
    if to in CLOSING:
        out["closed_at"] = now
        out["closed_because"] = pf.bounded(because if because is not None else "", CLOSED_WORDS,
                                           f"why it is {to} (because)")
        out["next_follow_up_at"] = ""
    elif to == "asked":
        if gmail is None:
            raise ValueError(f"a move into asked ({frm} → asked) records the Gmail id of the mail that asked")
        entry = {"at": now, "gmail": pf.valid_gmail_id(gmail, "gmail")}
        if frm in ("waiting", "asked"):                       # a follow-up: counted, capped
            if len(out["follow_ups"]) >= out["max_follow_ups"]:
                raise ValueError(f"{len(out['follow_ups'])} of {out['max_follow_ups']} follow-ups are spent — "
                                 "escalate instead")
            out["follow_ups"].append(entry)
        else:                                                 # an ask (open, escalated): recorded, not counted
            if len(out["asks"]) >= ASKS:
                raise ValueError(f"a request is asked at most {ASKS} times — cancel it or close it")
            out["asks"].append(entry)
        out["next_follow_up_at"] = _after(now, FOLLOW_UP_DAYS)
    elif frm == "received" and to == "waiting":
        out["next_follow_up_at"] = _after(now, FOLLOW_UP_DAYS)
    elif to in ("received", "escalated"):
        out["next_follow_up_at"] = ""
    return _validated(out)


def is_open(req: dict) -> bool:
    return req.get("status") not in TERMINAL


def follow_up_due(req: dict, now: str) -> bool:
    """Asked or waiting, its next follow-up time reached, and a follow-up left to spend."""
    nxt = req.get("next_follow_up_at")
    return (req.get("status") in ("asked", "waiting") and bool(nxt)
            and parse_instant(nxt) <= parse_instant(pf.instant(now, "now"))
            and len(req.get("follow_ups") or []) < req.get("max_follow_ups", MAX_FOLLOW_UPS))


def escalation_due(req: dict, now: str) -> bool:
    """Asked or waiting, its next follow-up time reached, and every follow-up spent: escalate to the operator."""
    nxt = req.get("next_follow_up_at")
    return (req.get("status") in ("asked", "waiting") and bool(nxt)
            and parse_instant(nxt) <= parse_instant(pf.instant(now, "now"))
            and len(req.get("follow_ups") or []) >= req.get("max_follow_ups", MAX_FOLLOW_UPS))
