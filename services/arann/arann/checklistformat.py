"""The answers the Archivist page reads, checked field by field: `arann-home/1`, `arann-checklist/1` and
`arann-disk-copies/1`.

`problems_of(answer)` returns what is wrong with an answer, in words ([] when it is right). arann's own tests and the
page's use this one check, so the two sides cannot drift apart. Standard library only, and nothing from arann.
"""
from __future__ import annotations

import re
from typing import Any

HOME, CHECKLIST, COPIES = "arann-home/1", "arann-checklist/1", "arann-disk-copies/1"
DISK_STATES = ("connected", "locked", "away")
STATUSES = ("not_installed", "waiting", "your_turn", "installing", "running", "update_ready", "updating",
            "needs_attention", "paused")
STATES = ("setting_up", "well", "needs_attention", "paused")
ACTIONS = ("install", "update", "rollback", "retry", "open")
CHAIN_UPGRADE = "chain-upgrade"
AUTO_PAUSE = "auto-pause"                                    # not in every archive: one from before it has it as a switch only
AUTO_STATES = ("off", "awake", "asleep", "waking", "failed", "unknown")
ARCHIVE = "archive"                                          # what `now` names while the whole archive pauses or resumes
PAUSE_STATES = ("running", "pausing", "paused", "resuming", "unknown")
SERVICE_IDS = ("google-project", "keys-backup", "chain-node", "store-index", "media", "founding", "intake", "relay",
               "processor-watcher", "toolbox-session", "console", "chain-records", "save-test", "reading-room")
MAX_ACTIVITY, MAX_COMMAND = 50, 600

_ISO = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d{1,9})?(Z|[+-]\d\d:?\d\d)")
_CONTROL = re.compile("[\u0000-\u001f\u007f-\u009f\u200b-\u200f\u2028-\u202e\u2066-\u2069]")


def _text(v: Any) -> bool:
    return isinstance(v, str) and bool(v.strip()) and not _CONTROL.search(v)


def _opt(v: Any) -> bool:
    return v is None or _text(v)


def _iso(v: Any) -> bool:
    return isinstance(v, str) and bool(_ISO.fullmatch(v))


def _usd(v: Any) -> bool:
    return v is None or (isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0)


def _count(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def _command(v: Any) -> bool:
    return _text(v) and len(v) <= MAX_COMMAND


def _url(v: Any) -> bool:
    return isinstance(v, str) and bool(re.fullmatch(r"(https://|http://(127\.0\.0\.1|localhost)[:/])[^\s\"'<>\\]*", v))


def _lines(v: Any) -> bool:
    return isinstance(v, list) and all(_text(x) for x in v)


def _is_problem(v: Any) -> bool:
    return (isinstance(v, dict) and set(v) == {"what", "lost", "next", "command"}
            and all(_text(v[k]) for k in ("what", "lost", "next")) and (v["command"] is None or _command(v["command"])))


def _is_plan(v: Any) -> bool:
    return isinstance(v, str) and bool(re.fullmatch(r"(shown-)?[0-9a-f]{16}", v))


def _is_turn(v: Any) -> bool:
    return isinstance(v, dict) and set(v) == {"why", "command"} and _text(v["why"]) and _command(v["command"])


def _fields(body: Any, where: str, spec: dict) -> list:
    if not isinstance(body, dict):
        return [f"{where} is not a record"]
    out = [f"{where} lacks {k}" for k in spec if k not in body]
    out += [f"{where} has an unknown field {k}" for k in body if k not in spec]
    return out + [f"{where}.{k} is not right: {body[k]!r}"[:200] for k, ok in spec.items() if k in body and not ok(body[k])]


_SERVICE = {
    "id": lambda v: v in SERVICE_IDS or v in (CHAIN_UPGRADE, AUTO_PAUSE), "name": _text, "what": _text,
    "status": lambda v: v in STATUSES, "version": _opt, "latest": _opt, "waits_on": _lines, "monthly_usd": _usd,
    "reversible": lambda v: isinstance(v, bool), "makes": _lines, "url": lambda v: v is None or _url(v),
    "your_turn": lambda v: v is None or _is_turn(v), "problem": lambda v: v is None or _is_problem(v),
    "actions": lambda v: isinstance(v, list) and all(a in ACTIONS for a in v) and len(set(v)) == len(v),
    "details": _lines,
}
_SERVICE |= {
    # only the chain upgrade has one: built and tried first, then put on the chain; or its owner's own to sign
    "stage": lambda v: v in (None, "prepare", "upgrade", "words"),
    "plan": lambda v: v is None or _is_plan(v), "retry": lambda v: v in (None, "install", "update", "rollback"),
    "update": lambda v: v is None or not _fields(v, "update", _UPDATE),
}
_UPDATE = {"archivist": lambda v: v is None or not _fields(v, "archivist", {"from": _text, "to": _text}),
           **{k: lambda v: isinstance(v, bool) for k in ("breaking", "chain_write", "migrations", "reversible")}}
_NOW = {"service": lambda v: v in SERVICE_IDS or v in (CHAIN_UPGRADE, AUTO_PAUSE, ARCHIVE), "doing": _text, "step": _count, "of": _count,
        "interrupts": _text, "started_at": _iso}
_PAUSE = {"state": lambda v: v in PAUSE_STATES, "since": lambda v: v is None or _iso(v), "running_usd": _usd, "paused_usd": _usd,
          "actions": lambda v: v in ([], ["pause"], ["resume"])}
_UPDATES = {"automatic": lambda v: isinstance(v, bool), "timer": lambda v: isinstance(v, bool),
            "problem": lambda v: v is None or _is_problem(v)}  # the last update that ran by itself and did not finish
_AUTO_PAUSE = {"on": lambda v: isinstance(v, bool), "installed": lambda v: isinstance(v, bool),
               "hours": lambda v: _count(v) and 1 <= v <= 24, "state": lambda v: v in AUTO_STATES,
               "since": lambda v: v is None or _iso(v), "saved_usd": _usd,       # this month, so far
               "looked_at": lambda v: v is None or _iso(v),   # when the node was last asked about; None: never
               "why_awake": lambda v: isinstance(v, list) and all(_text(x) for x in v),   # what keeps it from sleeping now
               "problem": lambda v: v is None or _is_problem(v),
               "actions": lambda v: isinstance(v, list) and set(v) <= {"on", "off", "hours", "wake"} and len(set(v)) == len(v)}
_ACTIVITY = {"at": _iso, "text": _text, "ok": lambda v: isinstance(v, bool)}
_DEPLOYMENT = {"name": _text, "project": _opt, "region": _opt, "where": lambda v: v in ("gcp", "local"),
               "state": lambda v: v in STATES, "services_well": _count, "services_total": _count, "updates": _count,
               "to_do": _count,                              # what a running archive still asks of its owner
               "checked_at": lambda v: v is None or _iso(v),  # as the checklist's; None too for one on this computer
               "monthly_usd": _usd}


def _service_problems(s: Any, i: int) -> list:
    name = s.get("id") if isinstance(s, dict) else None
    where = f"services[{i}] ({name})"
    out = _fields(s, where, _SERVICE)
    if out:
        return out
    if (s["your_turn"] is not None) != (s["status"] == "your_turn"):
        out.append(f"{where}: your_turn is given exactly when the status is your_turn")
    if s["status"] == "needs_attention" and s["problem"] is None:
        out.append(f"{where} needs attention but does not say why")
    if s["status"] == "waiting" and not s["waits_on"]:
        out.append(f"{where} waits but does not say on what")
    if "open" in s["actions"] and s["url"] is None:
        out.append(f"{where} can be opened but has no address")
    if s["status"] == "update_ready" and "update" not in s["actions"]:
        out.append(f"{where} has an update that cannot be started")
    if ("retry" in s["actions"]) != (s["retry"] is not None):
        out.append(f"{where}: retry says what is tried again exactly when it can be")
    if ("update" in s["actions"] or s["retry"] == "update") and s["update"] is None:
        out.append(f"{where} can be updated but does not say what that moves")
    if s["status"] in ("waiting", "installing", "updating", "paused") and set(s["actions"]) - {"open"}:
        out.append(f"{where} offers an action while it is {s['status']}")
    return out


def _pause_problems(body: dict) -> list:
    """The pause agrees with the rows and with what runs now. None: there is no chain node to stop yet."""
    p, rows = body["pause"], [s for s in body["services"] if isinstance(s, dict)]
    out = [] if p is None else _fields(p, "pause", _PAUSE)
    if out:
        return out
    state = p["state"] if p else "running"
    if p and p["actions"] and body["now"] is not None:
        out.append("pause offers an action while another one runs")
    if p and p["actions"] and (p["actions"] == ["pause"]) != (state == "running"):
        out.append(f"pause offers {p['actions'][0]} while the archive is {state}")
    if p and state == "unknown" and p["actions"]:
        out.append("pause offers an action though its state cannot be read")
    if p and state == "running" and p["since"] is not None:
        out.append("pause says since when, but the archive runs")
    for s in rows:
        if state == "running" and s.get("status") == "paused":
            out.append(f"{s.get('id')} is paused while the archive runs")
        if state != "running" and (s.get("status") not in ("paused", "waiting") or s.get("problem") is not None
                                   or s.get("actions")):
            out.append(f"{s.get('id')} is not held back while the archive is {state}")
    return out


def home_problems(body: Any) -> list:
    out = _fields(body, "home", {"format": lambda v: v == HOME, "google": lambda v: isinstance(v, dict),
                                 "archivist": lambda v: isinstance(v, dict), "deployments": lambda v: isinstance(v, list)})
    if out:
        return out
    out += _fields(body["google"], "google", {"account": _opt, "signed_in": lambda v: isinstance(v, bool),
                                              "problem": lambda v: v is None or _is_problem(v)})
    out += _fields(body["archivist"], "archivist", {"version": _text, "latest": _opt,
                                                    "checked_at": lambda v: v is None or _iso(v)})
    for i, d in enumerate(body["deployments"]):
        bad = _fields(d, f"deployments[{i}]", _DEPLOYMENT)
        out += bad
        if not bad and d["services_well"] > d["services_total"]:
            out.append(f"deployments[{i}] has more services running than it has")
    return out


def checklist_problems(body: Any) -> list:
    out = _fields(body, "checklist", {
        "format": lambda v: v == CHECKLIST, "deployment": _text, "project": _text, "region": _text, "account": _opt,
        "monthly_usd": _usd, "plan": _is_plan, "console_url": lambda v: v is None or _url(v),
        "first_steps": lambda v: v is None or _url(v),       # the Reading Room's page where a chat goes through `finish` with them
        "now": lambda v: v is None or isinstance(v, dict), "services": lambda v: isinstance(v, list),
        "pause": lambda v: v is None or isinstance(v, dict),
        "finish": lambda v: isinstance(v, list) and all(isinstance(x, dict) and set(x) == {"id", "state", "optional"}
                                                        and x["state"] in ("to_do", "done", "skipped") for x in v),
        "checked_at": lambda v: v is None or _iso(v),        # since when every installed service is known to answer, or not
        # a release that changes the Archivist and none of the services here; None: there is none, or a row offers it
        "archivist": lambda v: v is None or not _fields(v, "archivist", _UPDATE) and v["archivist"] is not None,
        "updates": lambda v: v is None or isinstance(v, dict),   # None: updates cannot install by themselves here
        "auto_pause": lambda v: v is None or isinstance(v, dict),   # None: this archive cannot have it
        "activity": lambda v: isinstance(v, list) and len(v) <= MAX_ACTIVITY})
    if out:
        return out
    for i, s in enumerate(body["services"]):
        out += _service_problems(s, i)
    ids = [s.get("id") for s in body["services"] if isinstance(s, dict)]
    if [i for i in ids if i not in (CHAIN_UPGRADE, AUTO_PAUSE)] != list(SERVICE_IDS):
        out.append("the services are not the ones of the contract, in install order")
    if AUTO_PAUSE in ids and ids.index(AUTO_PAUSE) != ids.index("toolbox-session") + 1:
        out.append("auto-pause does not follow the toolbox and session")
    if CHAIN_UPGRADE in ids and ids.index(CHAIN_UPGRADE) != ids.index("chain-node") + 1:
        out.append("the chain upgrade does not follow the chain node")
    if body["now"] is not None:
        out += _fields(body["now"], "now", _NOW)
    if body["updates"] is not None:
        out += _fields(body["updates"], "updates", _UPDATES)
        if body["updates"].get("timer") and not body["updates"].get("automatic"):
            out.append("the timer of automatic updates is only told while they are on")
    if body["auto_pause"] is not None:
        p = body["auto_pause"]
        bad = _fields(p, "auto_pause", _AUTO_PAUSE)
        out += bad
        if not bad and p["on"] != (p["state"] != "off"):
            out.append("auto_pause is off exactly when its state says so")
        if not bad and p["on"] and not p["installed"]:
            out.append("auto_pause is on, but there is no keeper")
        if not bad and p["actions"] and body["now"] is not None:
            out.append("auto_pause offers an action while another one runs")
    out += _pause_problems(body)
    for i, a in enumerate(body["activity"]):
        out += _fields(a, f"activity[{i}]", _ACTIVITY)
    times = [a["at"] for a in body["activity"] if isinstance(a, dict) and _iso(a.get("at"))]
    if times != sorted(times, reverse=True):
        out.append("the activity is not newest first")
    return out


_COPIES = {
    "format": lambda v: v == COPIES, "deployment": _text,
    "ready": lambda v: isinstance(v, bool),                  # this computer knows where to copy the archive from
    "disks": lambda v: isinstance(v, list), "now": lambda v: v is None or isinstance(v, dict),
    "problem": lambda v: v is None or _is_problem(v), "your_turn": lambda v: v is None or _is_turn(v), "note": _text,
    "before_yes": lambda v: v is None or _text(v),           # shown before the yes to any copy; None: none can start
    "cost_usd_estimate": _usd,                               # what Google charges for the first copy; None: not known, or made
}
_DISK = {
    "volume": lambda v: isinstance(v, str) and bool(re.fullmatch(r"[A-Z]{3}-S[1-9][0-9]*-V[0-9]{3,}", v)), "label": _text,
    "state": lambda v: v in DISK_STATES, "last_copy": lambda v: v is None or _iso(v),
    "complete": lambda v: isinstance(v, bool),               # the last copy ended, with every file and the chain's history
    "behind_blocks": lambda v: v is None or _count(v),       # since the last look at the chain; None: not known
    "free_gb": _usd, "used_gb": _usd,                        # None unless it is connected
    "actions": lambda v: v in ([], ["copy"]),
}
_COPYING = {"volume": _text, "doing": _text, "done": _count, "of": _count,       # bytes; `of` is 0 while it is not known
            "started_at": _iso}


def copies_problems(body: Any) -> list:
    out = _fields(body, "copies", _COPIES)
    if out:
        return out
    for i, d in enumerate(body["disks"]):
        bad = _fields(d, f"disks[{i}]", _DISK)
        out += bad
        if bad:
            continue
        if d["actions"] and (d["state"] != "connected" or body["now"] is not None or not body["ready"]):
            out.append(f"disks[{i}] offers a copy that cannot be started")
        if d["complete"] and d["last_copy"] is None:
            out.append(f"disks[{i}] is complete but was never copied to")
        if d["state"] != "connected" and (d["free_gb"], d["used_gb"]) != (None, None):
            out.append(f"disks[{i}] is not connected, so its room cannot be known")
    if any(d.get("actions") for d in body["disks"] if isinstance(d, dict)) != (body["before_yes"] is not None):
        out.append("before_yes goes with a copy that can be started, and only with one")
    if body["now"] is not None:
        bad = _fields(body["now"], "now", _COPYING)
        out += bad
        if not bad and body["now"]["volume"] not in [d.get("volume") for d in body["disks"] if isinstance(d, dict)]:
            out.append("the copy that is running is onto a disk that is not listed")
        if not bad and body["now"]["of"] and body["now"]["done"] > body["now"]["of"]:
            out.append("more is copied than there is")
    return out


def problems_of(body: Any) -> list:
    """What is wrong with an answer of any kind; [] when it is what the contract says."""
    fmt = body.get("format") if isinstance(body, dict) else None
    if fmt == HOME:
        return home_problems(body)
    if fmt == CHECKLIST:
        return checklist_problems(body)
    if fmt == COPIES:
        return copies_problems(body)
    return [f"not an answer this check knows: format {fmt!r}"]
