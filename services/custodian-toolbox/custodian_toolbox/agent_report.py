"""`agent_report`: the archivist half of AG7, the quiet DAILY REPORT an agent files with the custodian
(docs/design-machine-agents.md section 2.4, decided Q15). Not a tool (no `@tool`, no request kind, nothing in the registry): the
pure shape and the intake gate the filing path calls. NOTHING CALLS IT YET.

THE SHAPE (closed, no content). A request-shaped `message` whose `params` is exactly `{body}` and whose body is the CANONICAL JSON
(sorted keys, no spaces, ASCII) of exactly

    {agent, counts, day, items, links, report}

- `report`: the literal `"daily"` (it tells a report from a pointer note, which has `note`);
- `agent`: the filing agent's address (it must be the signer);
- `day`: a `YYYY-MM-DD` UTC day, today or one of the two days before it by the CUSTODIAN's clock;
- `counts`: exactly `runs`, `failed_runs`, `prs`, `issues`, each an integer 0 to 9999 (a bool is not an integer);
- `items`: at most `MAX_ITEMS` distinct touched PRs and issues, each exactly `{kind, codebook, number, state, link}` (design 2.4: number,
  codebook, state, link): `kind` is `pr` or `issue`; `number` an integer 1 to 999999; `codebook` a plain token of at most 120 characters
  (`A-Za-z0-9._:/@-`, no `..`); `state` one of `ITEM_STATES` (`open`, `merged`, `closed`; an issue is only `open` or `closed`); `link` a
  pointer as below. One entry per (kind, codebook, number). No title, no text.
- `links`: at most `MAX_LINKS` distinct pointers, each the same closed pointer as a pointer note (an `https://` URL with a DNS host or
  a `metarium://` URI, a plain path, at most 300 characters). Links name run records and PRs; the report never carries their content.

Anything else (free text, another field, a duplicate key, a non-canonical spelling, a body over `MAX_BODY`) is `not_a_report`.

THE GATE (`report_refusal`). A report is accepted only from an address the directory says is an ACTIVE AGENT (never a person, a
machine or an unknown address), and only when the message's requester, the verified signer and the body's `agent` are one address.
The answer is a fixed code from `REPORT_REFUSAL_CODES` or None; a directory that cannot be read is `unavailable`, never an accept.
Nothing is written, answered or approved here: a report is a message nobody answers (closed when read, or after 30 days, by the
console). Which request kind carries it is NOT decided here (see the PR: a new kind lives in mnem-core; this lane assumes the
existing `message` kind with a body of this shape).
"""
from __future__ import annotations

import json
import re
from typing import Any, Optional

from .route_message import _HTTPS, FileDailyCap, _METARIUM, MAX_POINTER, _canonical, _pairs, _today, _valid_address
from .tools.seat_keys import identity_refusal_coded

REPORT_COUNTS = ("runs", "failed_runs", "prs", "issues")
MAX_LINKS = 20
MAX_ITEMS = 20
ITEM_KINDS = ("pr", "issue")
ITEM_STATES = ("open", "merged", "closed")     # a codebook PR is open|merged|closed (codebook_pr.py), numbered only after the push
MAX_NUMBER = 999999
MAX_CODEBOOK = 120
MAX_BODY = 20480          # a cheap bound before parsing; the field bounds already keep every valid report below it
MAX_COUNT = 9999
DAYS_BACK = 2
REPORTS_PER_DAY = 1     # per agent and per BODY day (design 2.4: one short report a day)

REPORT_REFUSAL_CODES = (
    "bad_message",         # not a request-shaped message with exactly {body}
    "sender_mismatch",     # the requester is not the signer the caller verified
    "not_a_report",        # the body is not exactly one closed daily report
    "agent_mismatch",      # the body's agent is not the signer
    "bad_day",             # the day is not today or one of the two days before it (the custodian's clock)
    "sender_not_agent",    # the sender is a person or a machine, or the directory does not know it
    "not_active",          # the agent (its chain, host machine or person) is not active now
    "already_filed",       # the agent already has a report for that day (one a day, design 2.4)
    "unavailable",         # the directory could not be read
)

_CODEBOOK = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@-]{0,%d}" % (MAX_CODEBOOK - 1))
_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def _item_ok(it: Any) -> bool:
    """One touched PR or issue: exactly `{kind, codebook, number, state, link}`, all closed. A `merged` issue is not a
    thing, so it is refused. Pure, and safe on any value (nothing here hashes the item)."""
    if not isinstance(it, dict) or set(it) != {"kind", "codebook", "number", "state", "link"}:
        return False
    kind, state, number = it["kind"], it["state"], it["number"]
    if not (isinstance(kind, str) and kind in ITEM_KINDS and isinstance(state, str) and state in ITEM_STATES):
        return False
    if kind == "issue" and state not in ("open", "closed"):
        return False
    if isinstance(number, bool) or not isinstance(number, int) or not 1 <= number <= MAX_NUMBER:
        return False
    cb = it["codebook"]
    if not (isinstance(cb, str) and _CODEBOOK.fullmatch(cb) and ".." not in cb):
        return False
    return _link_ok(it["link"])


def _window(today: str) -> list:
    from datetime import date, timedelta  # noqa: PLC0415
    t = date.fromisoformat(today)
    return [(t - timedelta(days=n)).isoformat() for n in range(DAYS_BACK + 1)]


class FileReportLedger(FileDailyCap):
    """`FileDailyCap` for reports: the same file, lock and atomic write, but the days it keeps are the report window counted from the
    CUSTODIAN's clock (today and the `DAYS_BACK` days before), not from the day a call names. A report is keyed on its body `day`,
    which may be any day of that window, so an agent that filed today can still file yesterday's, and the plain cap's "later day than
    today" guard would otherwise turn every such report into `unavailable`. A day outside the window, a key later than the clock,
    or an unreadable file still raises (fail closed). The plain `FileDailyCap` is unchanged for every other caller.

    It needs its OWN file. Its `KIND` is `report`, recorded in the file: pointed at AG3's route counter (kind `route`) it raises, and
    so does the route counter pointed at this one (on a shared file the route cap would prune to {today, yesterday}, deleting the
    day-2 reports and letting a second one through)."""

    KIND = "report"

    def _clock(self, day: str) -> str:
        return _today()

    def _keep(self, day: str) -> set:
        keep = set(_window(_today()))
        if day not in keep:
            raise RuntimeError("the report ledger was asked about a day outside the report window")
        return keep


def _link_ok(pointer: Any) -> bool:
    return (isinstance(pointer, str) and len(pointer) <= MAX_POINTER
            and bool(_HTTPS.fullmatch(pointer) or _METARIUM.fullmatch(pointer)) and ".." not in pointer)


def parse_report(body: Any) -> Optional[dict]:
    """The daily report a body holds, or None when it is not EXACTLY one (see the module doc). Pure."""
    if not isinstance(body, str) or not body or len(body) > MAX_BODY:
        return None
    try:
        rep = json.loads(body, object_pairs_hook=_pairs)
        if not isinstance(rep, dict) or json.dumps(rep, sort_keys=True, separators=(",", ":")) != body:
            return None
    except (ValueError, RecursionError):
        return None
    if set(rep) != {"agent", "counts", "day", "items", "links", "report"} or rep["report"] != "daily":
        return None
    if not (isinstance(rep["agent"], str) and _valid_address(rep["agent"])):
        return None
    if not (isinstance(rep["day"], str) and _DAY.fullmatch(rep["day"])):
        return None
    counts = rep["counts"]
    if not isinstance(counts, dict) or set(counts) != set(REPORT_COUNTS):
        return None
    if any(isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= MAX_COUNT for v in counts.values()):
        return None
    links = rep["links"]
    # every link is checked BEFORE the de-duplication: a link that is a dict or a list is not hashable, and `set()` would raise
    if not isinstance(links, list) or len(links) > MAX_LINKS or not all(map(_link_ok, links)) or len(set(links)) != len(links):
        return None
    items = rep["items"]
    # every item is checked BEFORE the de-duplication (an unhashable value must not raise); one entry per (kind, codebook, number)
    if not isinstance(items, list) or len(items) > MAX_ITEMS or not all(map(_item_ok, items)):
        return None
    if len({(i["kind"], i["codebook"], i["number"]) for i in items}) != len(items):
        return None
    return rep


def _day_ok(day: str, today: str) -> bool:
    from datetime import date, timedelta  # noqa: PLC0415
    try:
        d, t = date.fromisoformat(day), date.fromisoformat(today)
    except ValueError:
        return False
    return t - timedelta(days=DAYS_BACK) <= d <= t


def report_shape_refusal(message: Any, sender: Any) -> Optional[str]:
    """PURE: the code that refuses this message's SHAPE (not the directory, not the clock), or None."""
    from content import directory_machine as dm  # noqa: PLC0415
    if not isinstance(message, dict) or message.get("kind") != "message":
        return "bad_message"
    params = message.get("params")
    if not isinstance(params, dict) or set(params) != {"body"}:
        return "bad_message"
    requester = message.get("requester")
    if not _valid_address(requester) or not _valid_address(sender) or not dm.same_address(requester, sender):
        return "sender_mismatch"
    rep = parse_report(params["body"])
    if rep is None:
        return "not_a_report"
    if not dm.same_address(rep["agent"], sender):
        return "agent_mismatch"
    return None


def _open(ctx: Any, deployment: dict, addresses: list) -> tuple:
    """`(people, records)` over the deployment's directory (a seam: tests swap it; raises when it cannot be read)."""
    from .route_message import _open as rm_open  # noqa: PLC0415
    return rm_open(ctx, deployment, addresses)


def confirm_report(ledger: Any, message: dict, sender: Any) -> None:
    """The report was taken: its slot stays for good. `message` is the one the gate accepted."""
    rep = parse_report(message["params"]["body"])
    ledger.confirm(_canonical(sender), rep["day"], message["uuid"])


def release_report(ledger: Any, message: dict, sender: Any) -> None:
    """The report was NOT taken after the gate accepted it (the filing failed): give the slot back."""
    rep = parse_report(message["params"]["body"])
    ledger.release(_canonical(sender), rep["day"], message["uuid"])


def report_refusal(ctx: Any, *, deployment: dict, message: Any, sender: Any, ledger: Any = None) -> Optional[str]:
    """None when the custodian may take this report, else one of `REPORT_REFUSAL_CODES`. TOTAL: whatever is passed, a code or
    None, never a traceback. `sender` is the address the caller VERIFIED the signature of.

    ONE A DAY: after every other wall, a slot is taken in `ledger` (AG3's `DailyCap` or `FileReportLedger`, one long-lived per
    custodian) keyed on (the agent, the body's `day`) with a limit of `REPORTS_PER_DAY`. A None answer means THIS call holds the
    slot (or the same message already did): the caller calls `confirm_report` when it has taken the report, or `release_report`
    when it could not. No ledger, or one that fails or answers anything but new / held / busy / False, is `unavailable`: never an
    unlimited accept. A refused report takes no slot."""
    try:
        code = report_shape_refusal(message, sender)
        if code:
            return code
        rep = parse_report(message["params"]["body"])
        if not _day_ok(rep["day"], _today()):
            return "bad_day"
        who = _canonical(sender)
        try:
            people, records = _open(ctx, deployment, [who])
            why, kind, _code = identity_refusal_coded(people, records, who)
        except Exception:  # noqa: BLE001 — never a traceback or a message that could carry a value
            return "unavailable"
        if kind != "agent":
            return "sender_not_agent"            # kind before activity: a person or machine is "not an agent", whatever its status
        if why:
            return "not_active"
        if ledger is None:
            return "unavailable"
        try:
            taken = ledger.reserve(who, rep["day"], message["uuid"], REPORTS_PER_DAY)
        except Exception:  # noqa: BLE001 — a counter that cannot answer is never an unlimited accept
            return "unavailable"
        if taken is False or taken == "busy":
            return "already_filed"           # the day is full, or another attempt on this uuid is in flight
        if taken in ("new", "held"):         # held: this very message already filed
            return None
        return "unavailable"
    except Exception:  # noqa: BLE001
        return "unavailable"


__all__ = ["ITEM_KINDS", "ITEM_STATES", "MAX_ITEMS", "FileReportLedger", "REPORTS_PER_DAY", "confirm_report", "release_report", "DAYS_BACK", "MAX_BODY", "MAX_COUNT", "MAX_LINKS", "REPORT_COUNTS", "REPORT_REFUSAL_CODES", "parse_report",
           "report_refusal", "report_shape_refusal"]
