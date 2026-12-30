"""The installer's two answers, and the commands the Archivist page may start (arann-checklist/1).

    arann home --json               the Google account, the Archivist's version, the deployments
    arann checklist <dep> --json    one deployment: its services in install order, what is happening, what happened
    arann copies <dep> status --json    its copies on the person's own hard disks (an older arann has no such command)

The page works nothing out by itself: it shows these answers, checked field by field here, and starts only the
commands `argv()` builds. A field that is missing or odd is None or dropped, never a broken page. Text is cleaned of
control and bidirectional characters here and escaped by the page.
"""
from __future__ import annotations

import contextlib
import json
import re
import subprocess
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Optional
from urllib.parse import urlsplit

from . import services as svcmod

HOME_FORMAT, CHECKLIST_FORMAT, COPIES_FORMAT = "arann-home/1", "arann-checklist/1", "arann-disk-copies/1"
STATUSES = ("not_installed", "waiting", "your_turn", "installing", "running", "update_ready", "updating",
            "needs_attention", "paused")
STATES = ("setting_up", "well", "needs_attention", "paused")
ACTIONS = ("install", "update", "rollback", "retry", "open")
#: every service the local link may install, update or roll back (the contract's ids). An id that is neither here nor the
#: chain upgrade needs a wallet sign-in as one of the archive's identities: a new id never becomes reachable from the
#: link by appearing in a record.
SERVICE_IDS = ("google-project", "keys-backup", "chain-node", "store-index", "media", "founding", "intake", "relay",
               "processor-watcher", "toolbox-session", "auto-pause", "console", "chain-records", "save-test", "reading-room")
CHAIN_UPGRADE = "chain-upgrade"
#: the whole archive, in `now` and in the address of its two actions
ARCHIVE = "archive"
PAUSE_STATES = ("running", "pausing", "paused", "resuming", "unknown")
#: a disk as arann names it. It goes on a command line, so nothing that could be an option or a path
VOLUME = re.compile(r"[A-Z][A-Z0-9]{0,7}(-[A-Z0-9]{1,8}){1,3}")
DISK_STATES = ("connected", "locked", "away")
#: the chain upgrade's steps this page can start: "prepare" builds and tries the new version and leaves the chain alone,
#: "upgrade" puts it on the chain for good. "words" is the person's own to do: their terminal, no button here.
STAGES = ("prepare", "upgrade")
#: done once, then over: they are never updated and there is no version before to go back to
STEPS = ("google-project", "keys-backup", "founding", "chain-records", "save-test", "reading-room")
#: a step that is done and can still be opened: the program it put on this computer
ROOM = "reading-room"
#: what is left for the person once every service runs, in order. SOURCE files the chain's code: optional, on a sheet
SOURCE = "chain-source"
FINISH = ("first-file", "namespace", "another-computer", "invite-person", SOURCE)
FINISH_STATES = ("to_do", "done", "skipped")
#: writes the archive's first records, signed by its owner: only in their own terminal, whatever a record offers here
FOUNDING = "founding"
RETRIES = ("install", "update", "rollback")
_PLAN = re.compile(r"(shown-)?[0-9a-f]{16}")
_RELEASE = re.compile(r"[0-9A-Za-z][0-9A-Za-z.+-]{0,39}")
READY = ("running", "update_ready")

#: where a new deployment can live. App Engine and the disks are tied to it for good.
REGIONS = (("asia-southeast1", "Singapore"), ("asia-south1", "Mumbai"), ("asia-east1", "Taiwan"),
           ("asia-northeast1", "Tokyo"), ("australia-southeast1", "Sydney"), ("europe-west1", "Belgium"),
           ("europe-west2", "London"), ("europe-west3", "Frankfurt"), ("us-central1", "Iowa"),
           ("us-east1", "South Carolina"), ("us-west1", "Oregon"), ("southamerica-east1", "São Paulo"))
PROJECT = re.compile(r"[a-z][a-z0-9-]{4,28}[a-z0-9]")

NAP_HOURS = 2                    # what a new archive starts with (arann/autopause.py, DEFAULT_HOURS)
HOURS = range(1, 25)             # how long without use before the chain node sleeps
READ_TIMEOUT = 45.0
_UNSAFE = re.compile("[\u0000-\u001f\u007f-\u009f\u200b-\u200f\u2028-\u202e\u2066-\u2069\ud800-\udfff]")      # and half a character, which no page can send
_ISO = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d{1,9})?(Z|[+-]\d\d:?\d\d)")


def _t(v, n: int = 300) -> str:
    """One line of text: control and direction-changing characters become spaces."""
    return _UNSAFE.sub(" ", v)[:n].strip() if isinstance(v, str) else ""


def _opt(v, n: int = 300) -> Optional[str]:
    return _t(v, n) or None


def _count(v) -> int:
    return v if isinstance(v, int) and not isinstance(v, bool) and 0 <= v < 10_000 else 0


def _usd(v) -> Optional[float]:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v < 1e6 else None


def _iso(v) -> Optional[str]:
    """A date the page can show: the year is checked because the edges of the calendar cannot be moved to local time."""
    if not isinstance(v, str) or not _ISO.fullmatch(v) or not 2000 <= int(v[:4]) <= 2200:
        return None
    try:
        datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None
    return v


def _command(v) -> Optional[str]:
    """A command the person may copy: exactly one printable line, or nothing (a hidden line break would run it)."""
    return v.strip() if isinstance(v, str) and 0 < len(v.strip()) <= 600 and not _UNSAFE.search(v.strip()) else None


def _link(v) -> Optional[str]:
    """An https address with a plain host, or this computer's own http address."""
    if not isinstance(v, str) or len(v) > 400 or _UNSAFE.search(v) or re.search(r"[\s\"'<>\\]", v):
        return None
    try:
        u = urlsplit(v)
        host, _ = u.hostname or "", u.port
    except ValueError:
        return None
    if u.username is not None or u.password is not None or not re.fullmatch(r"[a-z0-9.-]{1,253}", host):
        return None
    return v if u.scheme == "https" or (u.scheme == "http" and host in ("127.0.0.1", "localhost")) else None


def _problem(v) -> Optional[dict]:
    if not isinstance(v, dict) or not _t(v.get("what")):
        return None
    return {"what": _t(v.get("what")), "lost": _t(v.get("lost")), "next": _t(v.get("next")),
            "command": _command(v.get("command"))}


def _list(v) -> list:
    return v if isinstance(v, list) else []


def clean_home(raw: object) -> dict:
    if not isinstance(raw, dict) or raw.get("format") != HOME_FORMAT:
        raise svcmod.ServicesError("arann home printed something this page does not know")
    g = raw.get("google") if isinstance(raw.get("google"), dict) else {}
    a = raw.get("archivist") if isinstance(raw.get("archivist"), dict) else {}
    deps = []
    for d in _list(raw.get("deployments"))[:200]:
        if not isinstance(d, dict) or not isinstance(d.get("name"), str) \
                or not svcmod.DEPLOYMENT.fullmatch(d["name"]):
            continue
        deps.append({"name": d["name"], "project": _opt(d.get("project"), 60), "region": _opt(d.get("region"), 40),
                     "where": "local" if d.get("where") == "local" else "gcp",
                     "state": d["state"] if d.get("state") in STATES else "needs_attention",
                     "services_well": _count(d.get("services_well")), "services_total": _count(d.get("services_total")),
                     "updates": _count(d.get("updates")), "to_do": _count(d.get("to_do")),
                     "checked_at": _iso(d.get("checked_at")), "monthly_usd": _usd(d.get("monthly_usd"))})
    return {"google": {"account": _opt(g.get("account"), 200), "signed_in": g.get("signed_in") is True,
                       "problem": _problem(g.get("problem"))},
            "archivist": {"version": _opt(a.get("version"), 40), "latest": _opt(a.get("latest"), 40),
                          "checked_at": _iso(a.get("checked_at"))},
            "deployments": deps}


def _plan(v) -> Optional[str]:
    """What an install was agreed as; it goes back to arann, which refuses if it is another by then."""
    return v if isinstance(v, str) and _PLAN.fullmatch(v) else None


def _update(v) -> Optional[dict]:
    """What an update moves besides the service. Anything unclear is None, and then no update can be started."""
    if not isinstance(v, dict) or any(not isinstance(v.get(k), bool) for k in ("breaking", "chain_write", "migrations",
                                                                              "reversible")):
        return None
    a = v.get("archivist")
    if a is not None and not (isinstance(a, dict) and _t(a.get("from"), 40) and _t(a.get("to"), 40)):
        return None
    return {**{k: v[k] for k in ("breaking", "chain_write", "migrations", "reversible")},
            "archivist": a and {"from": _t(a["from"], 40), "to": _t(a["to"], 40)}}


def _archivist(v) -> Optional[dict]:
    """A release that changes the Archivist and none of the services here."""
    u = _update(v)
    return u if u and u["archivist"] and _RELEASE.fullmatch(u["archivist"]["to"]) else None


def _actions(sid: str, status: str, offered: list, retry: Optional[str]) -> list[str]:
    if sid == ROOM and status in READY:
        return ["open"] if "open" in offered else []
    if status == "unknown" or sid == FOUNDING or (sid in STEPS and status in READY):
        return []
    return [x for x in ACTIONS if x in offered and (x != "retry" or retry)
            and not (sid in STEPS and (retry if x == "retry" else x) in ("update", "rollback"))]


def _service(s: dict) -> dict:
    turn = s.get("your_turn") if isinstance(s.get("your_turn"), dict) else None
    status = s.get("status") if s.get("status") in STATUSES else "unknown"
    retry = s.get("retry") if s.get("retry") in RETRIES else None
    offered = _list(s.get("actions"))
    if s.get("plan") is not None and not _plan(s["plan"]):       # a plan nobody can hand back cannot be agreed to
        offered = [x for x in offered if x != "install" and (x, retry) != ("retry", "install")]
    stage = s.get("stage") if s["id"] == CHAIN_UPGRADE and s.get("stage") in (*STAGES, "words") else None
    if s["id"] == CHAIN_UPGRADE:         # only a step this page can say in full, with the plan it was agreed as
        known = stage in STAGES and _plan(s.get("plan"))
        offered = [x for x in offered if known and (x == "update" or (x, retry) == ("retry", "update"))]
    return {"id": s["id"], "name": _t(s.get("name"), 80) or s["id"], "what": _t(s.get("what"), 200), "status": status,
            "version": _opt(s.get("version"), 40), "latest": _opt(s.get("latest"), 40),
            "waits_on": [_t(w, 80) for w in _list(s.get("waits_on"))[:12] if _t(w, 80)],
            "monthly_usd": _usd(s.get("monthly_usd")), "reversible": s.get("reversible") is True,
            "makes": [_t(m) for m in _list(s.get("makes"))[:30] if _t(m)], "url": _link(s.get("url")),
            "your_turn": ({"why": _t(turn.get("why"), 500), "command": _command(turn.get("command"))}
                          if turn else None),
            "problem": _problem(s.get("problem")),
            "actions": _actions(s["id"], status, offered, retry),
            "retry": retry, "update": _update(s.get("update")), "plan": _plan(s.get("plan")), "stage": stage,
            "details": [_t(x, 500) for x in _list(s.get("details"))[-200:] if _t(x)]}


def _finish(v) -> list[dict]:
    """The steps after the services. Empty: an arann from before them."""
    at = {x["id"]: x["state"] for x in _list(v) if isinstance(x, dict) and x.get("id") in FINISH and x.get("state") in FINISH_STATES}
    return [{"id": i, "state": at[i], "optional": i == SOURCE} for i in FINISH if i in at]


def finish_step(c: dict, sid: str) -> Optional[dict]:
    return next((x for x in c["finish"] if x["id"] == sid), None)


def complete(c: dict) -> bool:
    """Does every service run? Not while the archive is paused."""
    rows = [s for s in c["services"] if s["id"] != CHAIN_UPGRADE]
    return not held_back(c) and bool(rows) and all(s["status"] in (*READY, "updating") for s in rows)


def finishing(c: dict) -> list[dict]:
    """The steps to show: only once every service runs."""
    return c["finish"] if complete(c) else []


def _pause(v) -> Optional[dict]:
    """Whether the archive runs. None: nothing to pause yet, or an arann that does not say."""
    if not isinstance(v, dict):
        return None
    state = v["state"] if v.get("state") in PAUSE_STATES else "unknown"
    fits = {"running": "pause", "pausing": "resume", "paused": "resume", "resuming": "resume"}.get(state)
    return {"state": state, "since": _iso(v.get("since")), "running_usd": _usd(v.get("running_usd")),
            "paused_usd": _usd(v.get("paused_usd")), "actions": [fits] if fits in _list(v.get("actions")) else []}


def held_back(c: Optional[dict]) -> bool:
    """Is the archive anything but running? Then nothing of it can be installed, updated or opened."""
    return bool(c and c["pause"] and c["pause"]["state"] != "running")


def _bytes(v) -> int:
    return v if isinstance(v, int) and not isinstance(v, bool) and 0 <= v < 1 << 60 else 0


def clean_copies(raw: object, dep: str) -> dict:
    """The copies on the person's own disks. Fields it does not know are left out; odd ones are None."""
    if not isinstance(raw, dict) or raw.get("format") != COPIES_FORMAT or raw.get("deployment") != dep:
        raise svcmod.ServicesError("arann copies printed something this page does not know")
    n = raw.get("now") if isinstance(raw.get("now"), dict) else None
    before_yes = _opt(raw.get("before_yes"), 500)            # what a copy does to the chain: unsaid, no copy is offered
    disks, seen = [], set()
    for d in _list(raw.get("disks"))[:60]:
        if not isinstance(d, dict) or not isinstance(d.get("volume"), str) or not VOLUME.fullmatch(d["volume"]) \
                or d["volume"] in seen:
            continue
        seen.add(d["volume"])
        state = d["state"] if d.get("state") in DISK_STATES else "away"
        behind = d.get("behind_blocks")
        disks.append({"volume": d["volume"], "label": _t(d.get("label"), 80) or d["volume"], "state": state,
                      "last_copy": _iso(d.get("last_copy")), "complete": d.get("complete") is True,
                      "behind_blocks": behind if isinstance(behind, int) and not isinstance(behind, bool)
                      and 0 <= behind < 10 ** 12 else None,
                      "free_gb": _usd(d.get("free_gb")), "used_gb": _usd(d.get("used_gb")),
                      "actions": ["copy"] if state == "connected" and "copy" in _list(d.get("actions")) and n is None
                      and before_yes else []})
    turn = raw.get("your_turn") if isinstance(raw.get("your_turn"), dict) else None
    return {"deployment": dep, "ready": raw.get("ready") is True, "disks": disks, "problem": _problem(raw.get("problem")),
            "now": None if n is None else {"volume": n["volume"] if n.get("volume") in seen else None, "doing": _t(n.get("doing")),
                                           "done": _bytes(n.get("done")), "of": _bytes(n.get("of")),
                                           "started_at": _iso(n.get("started_at"))},
            "your_turn": {"why": _t(turn.get("why"), 500), "command": _command(turn.get("command"))}
            if turn and _t(turn.get("why")) else None,
            "before_yes": before_yes, "cost_usd_estimate": _usd(raw.get("cost_usd_estimate")), "note": _t(raw.get("note"), 500)}


def _updates(raw: object) -> Optional[dict]:
    """Do updates install by themselves, and does the timer that does it run? None: this archive has no such setting."""
    if not isinstance(raw, dict) or not isinstance(raw.get("automatic"), bool):
        return None
    return {"automatic": raw["automatic"], "timer": raw.get("timer") is True, "problem": _problem(raw.get("problem"))}


NAP_STATES = ("off", "awake", "asleep", "waking", "failed", "unknown")


def _nap(raw: object) -> Optional[dict]:
    """Does the chain node sleep while nobody uses the archive, and does it sleep now? None: this archive cannot have it."""
    if not isinstance(raw, dict) or not isinstance(raw.get("on"), bool) or raw.get("state") not in NAP_STATES:
        return None
    hours = _count(raw.get("hours"))
    return {"on": raw["on"], "installed": raw.get("installed") is True, "hours": hours if hours in HOURS else NAP_HOURS, "state": raw["state"],
            "since": _iso(raw.get("since")), "saved_usd": _usd(raw.get("saved_usd")), "looked_at": _iso(raw.get("looked_at")),
            "problem": _problem(raw.get("problem")),
            "why_awake": [" ".join(x.split())[:200] for x in _list(raw.get("why_awake"))[:5] if isinstance(x, str) and x.strip()],
            "actions": [x for x in ("on", "hours", "off", "wake") if x in _list(raw.get("actions"))]}


def clean_checklist(raw: object, dep: str) -> dict:
    if not isinstance(raw, dict) or raw.get("format") != CHECKLIST_FORMAT or raw.get("deployment") != dep:
        raise svcmod.ServicesError("arann checklist printed something this page does not know")
    rows, seen = [], set()
    for s in _list(raw.get("services"))[:40]:
        if isinstance(s, dict) and isinstance(s.get("id"), str) and svcmod.SERVICE.fullmatch(s["id"]) \
                and s["id"] not in seen:
            seen.add(s["id"])
            rows.append(_service(s))
    console_url = _link(raw.get("console_url"))
    for s in rows:                       # one address for the console, the record's own: never a second one
        if s["id"] == "console":
            s["url"] = console_url
    n = raw.get("now") if isinstance(raw.get("now"), dict) else None
    now = None if n is None else {
        "service": n["service"] if isinstance(n.get("service"), str) and n["service"] in {*seen, ARCHIVE} else None, "doing": _t(n.get("doing")),
        "step": _count(n.get("step")), "of": _count(n.get("of")), "interrupts": _t(n.get("interrupts")),
        "started_at": _iso(n.get("started_at"))}
    return {"deployment": dep, "project": _opt(raw.get("project"), 60), "region": _opt(raw.get("region"), 40),
            "account": _opt(raw.get("account"), 200), "monthly_usd": _usd(raw.get("monthly_usd")),
            "plan": _plan(raw.get("plan")), "checked_at": _iso(raw.get("checked_at")),
            "archivist": _archivist(raw.get("archivist")),
            "updates": _updates(raw.get("updates")), "auto_pause": _nap(raw.get("auto_pause")), "console_url": console_url, "first_steps": _link(raw.get("first_steps")),
            "finish": _finish(raw.get("finish")), "now": now, "pause": _pause(raw.get("pause")), "services": rows,
            "activity": [{"at": _iso(x.get("at")), "text": _t(x.get("text")), "ok": x.get("ok") is not False}
                         for x in _list(raw.get("activity"))[:50] if isinstance(x, dict) and _t(x.get("text"))]}


@dataclass
class Reading:
    record: Optional[dict]       # the last good answer, if there ever was one
    error: Optional[str]         # why the latest try failed; the record is then an older one
    at: float                    # when `record` was read (time.time)
    missing: bool = False        # this arann does not have the command at all (an older one)


class NoSuchCommand(svcmod.ServicesError):
    """The arann here is from before the checklist."""


class Installer:
    """Reads the two answers through the Arann runner (its fake in tests), shared for a moment and one read at a time
    per question, so any number of open pages start one `arann`, not one each."""

    def __init__(self, arann: svcmod.Arann, *, clock: Callable[[], float] = time.monotonic,
                 wall: Callable[[], float] = time.time):
        self.arann, self.clock, self.wall = arann, clock, wall
        self._hit: dict[str, tuple[float, Reading]] = {}
        self._locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()

    def home(self, *, max_age: float = 10.0) -> Reading:
        return self._read("", ("home", "--json"), clean_home, max_age)

    def checklist(self, dep: str, *, max_age: float = 10.0) -> Reading:
        self.arann.check(dep)
        return self._read(dep, ("checklist", dep, "--json"), lambda raw: clean_checklist(raw, dep), max_age)

    def copies(self, dep: str, *, max_age: float = 10.0) -> Reading:
        """An arann without the command is not asked again for a while: this page then has no such section."""
        self.arann.check(dep)
        hit = self._hit.get("copies " + dep)
        return self._read("copies " + dep, ("copies", dep, "status", "--json"), lambda raw: clean_copies(raw, dep),
                          300.0 if hit and hit[1].missing else max_age)

    def forget_copies(self, dep: str) -> None:
        self._hit.pop("copies " + dep, None)

    def forget(self, dep: str) -> None:
        """Something about it was found out: the next look reads it again, and Home with it."""
        self._hit.pop(dep, None)
        self._hit.pop("", None)

    def _read(self, key: str, args: tuple, clean: Callable, max_age: float) -> Reading:
        asked = self.clock()
        with self._guard:
            lock = self._locks.setdefault(key, threading.Lock())
        with lock:
            hit = self._hit.get(key)
            # `>= asked`: another request read it while this one waited, which is as fresh as asking again
            if hit and (hit[0] >= asked or self.clock() - hit[0] < max_age):
                return hit[1]
            try:
                got = Reading(clean(self._run(args)), None, self.wall())
            except svcmod.ServicesError as ex:
                old = hit[1] if hit else None
                got = Reading(old.record if old else None, str(ex), old.at if old else self.wall(),
                              isinstance(ex, NoSuchCommand))
            self._hit[key] = (self.clock(), got)
            return got

    def _run(self, args: tuple) -> object:
        a = self.arann
        try:
            r = a.run(a._argv(*args), env=a.env, capture_output=True, text=True, timeout=READ_TIMEOUT)
        except subprocess.TimeoutExpired:
            raise svcmod.ServicesError(f"arann {args[0]} did not answer within {int(READ_TIMEOUT)} seconds") from None
        except OSError as e:
            raise svcmod.ServicesError(f"arann could not be run ({type(e).__name__})") from None
        except ValueError:                                   # it printed something that is not text
            raise svcmod.ServicesError(f"arann {args[0]} did not print its JSON record") from None
        if r.returncode != 0:
            why = (r.stderr or r.stdout or "").strip().splitlines()
            if r.returncode == 2 and f"invalid choice: '{args[0]}'" in (r.stderr or ""):
                raise NoSuchCommand(f"this arann has no {args[0]} command")
            raise svcmod.ServicesError(f"arann {args[0]}: {_t(why[-1] if why else 'exit ' + str(r.returncode))}")
        try:
            return json.loads(r.stdout or "")
        except ValueError:
            raise svcmod.ServicesError(f"arann {args[0]} did not print its JSON record") from None


#: while a page is open: how old the last check of the services, and of the releases, may be before one is made
INCOMPLETE = "is not complete yet"                    # arann's checklist.INCOMPLETE, as its records say it
LOOK_EVERY, UPDATES_EVERY, RETRY_UPDATES = 600.0, 24 * 3600.0, 3600.0
CHECK_TIMEOUT = 900.0
LOOK, UPDATES = "look", "updates"
AUTO_ON, AUTO_OFF = "automatic-on", "automatic-off"          # the switch on the deployment's page
NAP_ON, NAP_OFF, NAP_WAKE = "auto-pause-on", "auto-pause-off", "auto-pause-wake"    # the chain node sleeps while nobody uses the archive


def age(iso: Optional[str], now: float) -> float:
    """Seconds since `iso`; endless when it is not known, or lies in the future (a clock that was set back)."""
    t = datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() if _iso(iso) else None
    return now - t if t is not None and t <= now + 60 else float("inf")


class Checks:
    """The two checks a page starts by itself: does every service answer (`arann checklist <dep> --check`), and is there a
    newer release (`arann upgrade <dep> --check`). They read Google and the release feed and change nothing, so they need
    no sheet and are not a job: they hold nothing up. One of a kind runs per deployment, however many pages are open. One
    that fails says nothing, unless a person asked for it (`missed`)."""

    def __init__(self, arann: svcmod.Arann, *, clock: Callable[[], float] = time.monotonic):
        self.arann, self.clock = arann, clock
        self._running: set[tuple[str, str]] = set()
        self._missed: set[tuple[str, str]] = set()
        self._tried: dict[tuple[str, str], float] = {}
        self._guard = threading.Lock()
        self._feed = threading.Lock()                        # two archives share one checkout: one fetch at a time

    def running(self, kind: str, dep: str) -> bool:
        return (kind, dep) in self._running

    def missed(self, kind: str, dep: str) -> bool:
        return (kind, dep) in self._missed

    def since(self, kind: str, dep: str) -> float:
        """Seconds since this page last started one, however it ended."""
        at = self._tried.get((kind, dep))
        return float("inf") if at is None else self.clock() - at

    def start(self, kind: str, dep: str, done: Callable[[], None], *, by_hand: bool = False) -> bool:
        """Start one, unless one runs. False: it was not started."""
        self.arann.check(dep)
        argv = (self.arann._argv("checklist", dep, "--check", "--json") if kind == LOOK
                else self.arann.upgrade_argv(dep, "check") + ([] if by_hand else ["--unattended"]))    # it keeps a failed automatic update on record
        key = (kind, dep)
        with self._guard:
            if key in self._running:
                return False
            self._running.add(key)
            self._tried[key] = self.clock()
            self._missed.discard(key)

        def work() -> None:
            ok = False
            try:
                with self._feed if kind == UPDATES else contextlib.nullcontext():
                    ok = self.arann.run(argv, env=self.arann.env, capture_output=True, text=True, timeout=CHECK_TIMEOUT,
                                        start_new_session=True).returncode == 0
                if ok and kind == UPDATES:                   # it ends well without a network too, and says so in its record
                    found = self.arann.update_check(dep)
                    ok = bool(found) and not (found["error"] or found["fetch_error"])
            except Exception:  # noqa: BLE001 — a check that could not run found nothing out
                ok = False
            finally:
                done()
                with self._guard:
                    if by_hand and not ok:
                        self._missed.add(key)
                    self._running.discard(key)
        try:
            threading.Thread(target=work, daemon=True, name=f"arann-{kind}-{dep}").start()
        except RuntimeError:                                 # no thread: it never ran
            with self._guard:
                self._running.discard(key)
            return False
        return True


# ── the commands ───────────────────────────────────────────────────────────────────────────────────────

def service(c: dict, sid: str) -> Optional[dict]:
    return next((s for s in c["services"] if s["id"] == sid), None)


def can_look(c: dict) -> bool:
    """Is there an installed service to ask, and is the archive one that can answer?"""
    return not c["now"] and not held_back(c) and any(
        s["id"] in SERVICE_IDS and s["id"] not in STEPS and s["status"] in (*READY, "needs_attention") for s in c["services"])


def ready(c: dict) -> tuple[int, int]:
    """How many rows are ready, of how many. The chain upgrade is an offer, not a part of the archive: not counted."""
    rows = [s for s in c["services"] if s["id"] != CHAIN_UPGRADE]
    n = sum(s["status"] in (*READY, "updating", "paused") for s in rows)                    # the old version serves meanwhile
    return n + backup_due(c), len(rows)


def backup_due(c: dict) -> bool:
    """Only founding is the person's turn and all the rest is in place: it was founded, and its new keys wait for a backup."""
    rest = [s for s in c["services"] if s["id"] != CHAIN_UPGRADE and s["status"] not in (*READY, "updating")]
    return [(s["id"], s["status"]) for s in rest] == [(FOUNDING, "your_turn")]


def updates(c: dict) -> list[dict]:
    """What Update all moves: every service with an update, in order. Never the chain upgrade (for good, so it has its
    own click), nor an id this page does not know."""
    return [s for s in c["services"] if s["id"] in SERVICE_IDS and "update" in s["actions"]
            and s["status"] == "update_ready"]


def blocked(c: dict) -> list[dict]:
    """Rows this Archivist cannot install (their `problem` says why), and the rows that wait for one of those."""
    out: list[dict] = []
    for s in c["services"]:
        if s["id"] == CHAIN_UPGRADE:
            continue
        if (s["status"] == "not_installed" and "install" not in s["actions"] and s["id"] != FOUNDING) or (
                s["status"] == "waiting" and {b["name"] for b in out} & set(s["waits_on"])):
            out.append(s)
    return out


def installs(c: dict) -> list[dict]:
    """What Install all still has to do, in order."""
    no = [s["id"] for s in blocked(c)]
    return [s for s in c["services"] if s["id"] in SERVICE_IDS and s["id"] not in no and not s["version"]
            and (s["status"] in ("not_installed", "waiting", "your_turn") or can_start(s))]


def can_start(s: dict) -> bool:
    return "install" in s["actions"] or ("retry" in s["actions"] and s["retry"] == "install")


def argv(arann: svcmod.Arann, dep: str, verb: str, sid: str, c: dict) -> list[str]:
    """The command for one confirmed action. `sid` is a service id or "all". It carries what the sheet was made from (the
    plan, or the release), and arann refuses if that is no longer so. One command does all of an "all", so it carries on
    when this page's server stops; arann's own `--all` never includes the chain upgrade."""
    arann.check(dep)
    if sid == "all":
        if verb == "install":
            if not c["plan"]:
                raise svcmod.ServicesError("what this would install could not be read")
            return arann._argv("install", dep, "--all", "--expect", c["plan"], "--yes")
        rows = updates(c)
        to = release(rows) if rows or not c["archivist"] else c["archivist"]["archivist"]["to"]
        return arann._argv("update", dep, "--all", "--to", to, "--yes")
    arann.check(dep, sid)
    s = service(c, sid)
    if s is not None and verb == "retry":
        verb = s["retry"]
    if s is None or sid == FOUNDING or verb not in RETRIES:
        raise svcmod.ServicesError("that is not something this page can start")
    if verb == "install":
        return arann._argv("install", dep, sid, *(("--expect", s["plan"]) if s["plan"] else ()), "--yes")
    if sid == CHAIN_UPGRADE:
        if s["stage"] not in STAGES or not s["plan"]:
            raise svcmod.ServicesError("what this upgrade would do could not be read")
        return arann._argv("update", dep, sid, "--yes", "--expect", s["plan"])
    if verb == "update":
        return arann._argv("update", dep, sid, "--to", release([s]), "--yes")
    return arann._argv(verb, dep, sid, "--yes")


def copy_argv(arann: svcmod.Arann, dep: str, volume: str) -> list[str]:
    arann.check(dep)
    if not VOLUME.fullmatch(volume or ""):
        raise svcmod.ServicesError("that is not the name of a disk")
    return arann._argv("copies", dep, "copy", volume, "--yes")


def finish_argv(arann: svcmod.Arann, dep: str, step: str, state: str) -> list[str]:
    arann.check(dep)
    if step not in FINISH or state not in FINISH_STATES:
        raise svcmod.ServicesError("there is no such step here")
    return arann._argv("finish", dep, step, state, "--yes")


def automatic_argv(arann: svcmod.Arann, dep: str, on: bool) -> list[str]:
    arann.check(dep)
    return arann._argv("upgrade", dep, "--auto", "nightly" if on else "off", "--yes")


def nap_argv(arann: svcmod.Arann, dep: str, verb: str, hours: Optional[int] = None) -> list[str]:
    arann.check(dep)
    if verb not in (NAP_ON, NAP_OFF, NAP_WAKE) or (verb == NAP_ON) != (hours in HOURS):
        raise svcmod.ServicesError("choose 1 to 24 hours")
    return arann._argv("autopause", dep, verb.rsplit("-", 1)[1], *(["--hours", str(hours)] if hours else []), "--yes")


def release(rows: list[dict]) -> str:
    """The one release these updates go to."""
    to = {s["latest"] for s in rows}
    if len(to) != 1 or not _RELEASE.fullmatch(next(iter(to)) or ""):
        raise svcmod.ServicesError("which release this goes to could not be read; try again in a moment")
    return to.pop()


def new_argv(arann: svcmod.Arann, name: str, project: str, region: str) -> list[str]:
    if not svcmod.DEPLOYMENT.fullmatch(name or ""):
        raise svcmod.ServicesError("a name is small letters, numbers and dashes, and starts with a letter "
                                   "(up to 41 characters)")
    if not PROJECT.fullmatch(project or ""):
        raise svcmod.ServicesError("a Google project ID is 6 to 30 small letters, numbers and dashes, and starts with "
                                   "a letter. It is the ID, not the project's display name")
    if region not in dict(REGIONS):
        raise svcmod.ServicesError("choose a region from the list")
    return arann._argv("new", name, "--project", project, "--region", region, "--yes")
