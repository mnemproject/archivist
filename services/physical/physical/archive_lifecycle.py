"""A BOOK's or a NAMESPACE's lifecycle: `active` | `archived` (organization build plan O17, R3; O10 as amended,
O11). PURE: no chain, no book.

Archiving moved from projects (C1, `project_lifecycle`) to a book or a namespace. The state lives on the
custodian's LEDGER record of the thing: a book's `book_registration`, a namespace's `namespace_registration`. It
is carried as `lifecycle` (absent = active), NOT as the registration's `status`: that field is the registration's
own state (active | retired | pooled), which every ledger read filters on, and an archived book or namespace must
stay an ACTIVE registration that the seat tools, the pool, the origin-request dedup and the namespace tree all
still find. Archiving or activating changes `lifecycle` and adds one `history` entry (when, by whom, why, which
request); that is ALL. It changes NO seat and deletes nothing, so activating has nothing to put back. The room
hides archived ones by default behind an Archived tab (O11).

`authority_refusal` is the rule for WHO may file, decided from chain seats read by the caller.

THE NAMESPACE BOOK'S COPY (R3b). The ledger is the custodian's ch1 book, which a namespace's members cannot
read. So the state is also copied into the `children/<channel>.yobj` entry the HOLDING namespace's own book keeps
for the thing (a book: the namespace holding it; a namespace: its parent; a top-level namespace has none, its
parent being the root, which is the custodian). `child_state` is that copy: `lifecycle` and the latest history
entry as `{status, at, reason}`, never `by`. `child_agrees` is the test `sync_archive_entries` repairs by.
"""
from __future__ import annotations

import copy
from typing import Any, Iterable, Optional

from .app_registry import CHILD_CHANGE_FIELDS, LIFECYCLES

ACTIVE, ARCHIVED = "active", "archived"
REASON_MAX = 500
SCOPES = ("book", "namespace")
# the request kind → the lifecycle it moves to
TARGET = {"archive": ARCHIVED, "activate": ACTIVE}


def lifecycle_of(reg: Any) -> str:
    """A registration's lifecycle: its `lifecycle`, or `active` when it carries none (every record before R3)."""
    return (reg.get("lifecycle") if isinstance(reg, dict) else None) or ACTIVE


def is_archived(reg: Any) -> bool:
    return lifecycle_of(reg) == ARCHIVED


def check_reason(reason: Any) -> str:
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("an archive/activate needs a reason (a non-empty string)")
    if len(reason) > REASON_MAX:
        raise ValueError(f"a reason is at most {REASON_MAX} characters (got {len(reason)})")
    return reason


def transition(reg: dict, to: str, *, at: str, by: str, reason: str, request: Optional[str] = None) -> dict:
    """A NEW registration dict at lifecycle `to`, its history extended by one entry `{status, at, by, reason,
    request}` (`request` left out when none). Every other field is kept as it is (the registration's `status`
    included), and the stored `ytype_version` stamp is dropped (the ledger stamps it again on filing). Never
    mutates `reg`.

    Refuses (ValueError) an unknown lifecycle, a no-op (`to` is already the lifecycle), an empty or over-long
    reason, and an entry with no `at` or `by`."""
    if to not in LIFECYCLES:
        raise ValueError(f"lifecycle {to!r} is not one of {LIFECYCLES}")
    current = lifecycle_of(reg)
    if to == current:
        raise ValueError(f"it is already {current}")
    reason = check_reason(reason)
    if not at or not by:
        raise ValueError("a lifecycle change needs `at` (when) and `by` (who)")
    entry: dict = {"status": to, "at": at, "by": by, "reason": reason}
    if request:
        entry["request"] = request
    out = {k: copy.deepcopy(v) for k, v in reg.items() if k != "ytype_version"}
    out["lifecycle"] = to
    out["history"] = list(out.get("history") or []) + [entry]
    return out


def child_state(reg: Any) -> dict:
    """The archive state a `children/` entry carries for `reg` (a book's or a namespace's registration):
    `{"lifecycle", "lifecycle_change": {status, at, reason}}`, the change being the registration's LATEST history
    entry (left out when it has none). `{}` for a registration never archived or activated (no lifecycle, no
    history): its entry carries nothing, which reads as active. `by` and `request` are never copied; the
    `reason` IS copied, so it becomes readable by every member seated on the namespace book."""
    if not isinstance(reg, dict):
        return {}
    hist = [h for h in (reg.get("history") or []) if isinstance(h, dict)]
    if not reg.get("lifecycle") and not hist:
        return {}
    out: dict = {"lifecycle": lifecycle_of(reg)}
    if hist:
        out["lifecycle_change"] = {k: hist[-1][k] for k in CHILD_CHANGE_FIELDS if hist[-1].get(k) is not None}
    return out


def _entry_state(entry: Any) -> tuple:
    entry = entry if isinstance(entry, dict) else {}
    return lifecycle_of(entry), entry.get("lifecycle_change") or None


def child_agrees(entry: Any, reg: Any) -> bool:
    """Does the `children/` entry say what the ledger registration says? Compared as (lifecycle, latest change),
    with an absent lifecycle read as active — so an entry with no state agrees with a registration never
    archived."""
    want = child_state(reg)
    return _entry_state(entry) == (want.get("lifecycle", ACTIVE), want.get("lifecycle_change"))


def with_child_state(entry: dict, reg: Any) -> dict:
    """A NEW `children/` entry: `entry` with its archive state replaced by the registration's. The lifecycle is
    always written explicitly (`active` for a registration never archived), so `namespace_book.write_records`
    files this entry as it is: `carry_child_state` only fills in an entry that names no lifecycle. Drops the
    `ytype_version` stamp."""
    out = {k: copy.deepcopy(v) for k, v in entry.items()
           if k not in ("ytype_version", "lifecycle", "lifecycle_change")}
    state = child_state(reg)
    out["lifecycle"] = state.get("lifecycle", ACTIVE)
    if state.get("lifecycle_change"):
        out["lifecycle_change"] = state["lifecycle_change"]
    return out


def authority_channels(scope: str, reg: dict) -> list:
    """The namespace channels whose ACTANTS may archive or activate `reg` (custodian aside, who always may):
      * a BOOK: the namespace that holds it (`namespace_channel`); none when the book sits in no namespace;
      * a NAMESPACE: its own channel and, when it has one, its parent's (a top-level namespace's parent is the
        root, which is the custodian).
    Ints only; anything unusable is left out (and so authorises no one)."""
    def ch(v: Any) -> Optional[int]:
        return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else None
    if scope == "book":
        out = [ch(reg.get("namespace_channel"))]
    elif scope == "namespace":
        out = [ch(reg.get("channel_id")), ch(reg.get("parent_channel"))]
    else:
        raise ValueError(f"scope {scope!r} is not one of {SCOPES}")
    return [c for c in out if c is not None]


def authority_refusal(requester: Any, channels: Iterable[int], *, holder_kind: Any, actants: dict) -> Optional[str]:
    """None ONLY when `requester` is a PERSON (`holder_kind == "person"`, from the directory) and an ACTANT of at
    least one of `channels`; otherwise the reason it is refused. `actants` maps each channel to its actant set as
    read from the chain, or to the exception its read raised.
      * no channel to read (a book in no namespace): only the custodian may — refused;
      * an AGENT (or a requester whose kind could not be established) is refused: an agent is never an actant of a
        namespace channel (plan Q2);
      * ANY channel whose read failed refuses the whole ask, before membership is considered (fail-closed: never
        allow on a failed read, even if another channel would have answered yes);
      * a LISTENER, or someone with no seat on any of them, is refused.
    Addresses compare by public key (`content.directory_machine.address_key`); a comparison that cannot be made
    refuses. PURE."""
    channels = list(channels)
    need = "only an actant of the namespace (or the custodian) may archive or activate it"
    if not channels:
        return f"it sits in no namespace, so only the custodian may archive or activate it"
    if not isinstance(requester, str) or not requester:
        return f"no requester to look up; {need}"
    for c in channels:
        got = actants.get(c) if isinstance(actants, dict) else None
        if isinstance(got, BaseException) or not isinstance(got, (list, tuple, set, frozenset)):
            why = f" ({got})" if isinstance(got, BaseException) else ""
            return f"the actants of ch{c} could not be read from the chain{why}; {need}"
    if holder_kind != "person":
        return (f"the requester {requester} is not a person the directory lists (an agent is never an actant of a "
                f"namespace channel, plan Q2); {need}")
    try:
        from content.directory_machine import address_key  # noqa: PLC0415 — compare by public key, lazily
        want = address_key(requester)
        for c in channels:
            if any(isinstance(a, str) and address_key(a) == want for a in actants[c]):
                return None
    except Exception as exc:  # noqa: BLE001 — a comparison that cannot be made authorises nothing
        return f"the actants could not be compared ({type(exc).__name__}); {need}"
    named = ", ".join(f"ch{c}" for c in channels)
    return f"requester {requester} is not an actant of {named}; {need}"
