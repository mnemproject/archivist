"""The archive's chain node sleeps while nobody uses it: the owner's side of it (docs/design/auto-pause.md).

`arann autopause <dep> [status|on|off|wake] [--hours N]`, and the "Sleep when not used" part of the Archivist's page.

WHO DECIDES is the keeper, a small service in the archive's own Google project (mnem cloud's services/node-keeper). It stops
the chain node after hours without use and starts it when somebody needs it. This computer never decides. It writes three
kinds of small files into the keeper's own bucket, with the person's own Google sign-in, and reads one:

    settings.json   {"on": bool, "idle_hours": 1..24}     the switch. Not there: off
    manual.json     the owner pressed Pause (gcppause): the keeper starts nothing while it is there
    holds/<name>    {"until": epoch, "why": words}        "keep awake", while something here needs the chain
    state.json      the keeper's own: what the node does now, and since when

A HOLD RUNS OUT BY ITSELF, half an hour after this computer last renewed it, so one that is switched off in the middle of an
update does not keep the node on for good. An archive without a keeper is asked nothing and told nothing.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from . import gcppause, gcpplace, installed as ins
from .gcprender import KEEPER_SA as KEEPER, names

Run = Callable[[list], "tuple[int, str]"]
STATE, SETTINGS, MANUAL, HOLDS = "state.json", "settings.json", "manual.json", "holds/"
DEFAULT_HOURS, MIN_HOURS, MAX_HOURS = 2, 1, 24
HOLD_FOR, RENEW = 30 * 60, 10 * 60
WAKE_WAIT, FALLING, START_AGAIN, LOOK = 15 * 60, 4 * 60, 60, 10
ASLEEP = ("stopping", "asleep")                    # the node is off, or about to be, and that is as it should be
PHASES = {"awake": "awake", "closing": "awake", "stopping": "asleep", "asleep": "asleep", "waking": "waking", "failed": "failed"}
#: the services that must know the keeper before the node may sleep: each would otherwise find a chain that does not answer
ASKERS = {"selfhost-relay": "Relay", "selfhost-toolbox": "Toolbox and session", "intake": "Intake",
          "processor": "Processor and watcher"}
FACT = "auto_pause"                                # what the last look found, in the checklist's own record
NOT_FOUND = re.compile(r"matched no objects|No such object|not found: 404|HTTPError 404", re.I)
NO_BUCKET = re.compile(r"bucket does not exist|not found: 404|HTTPError 404|NoSuchBucket", re.I)      # nothing else is missing when a file is written


class AutoPauseError(RuntimeError):
    """Said to the person as it is."""


class NoKeeper(AutoPauseError):
    """The keeper's bucket is gone. Without its notes it neither starts nor stops anything, so nothing need wait for it."""


def _object(out: Optional[str]) -> Optional[dict]:
    """The JSON object in what gcloud printed; a notice of its own may stand before it or after it."""
    for m in re.finditer(r"^\s*\{", out or "", re.M):
        with contextlib.suppress(ValueError):
            got = json.JSONDecoder().raw_decode(out[m.end() - 1:])[0]
            if isinstance(got, dict):
                return got
    return None


def there(data: Path) -> bool:
    """Has this archive a keeper? From this computer's own record, so an archive without one costs no question."""
    try:
        return KEEPER in ins.read(Path(data))["services"]
    except ins.InstalledError:
        return False


def bucket(project: str) -> str:
    return f"{project}-keeper"


def hours_of(settings: Optional[dict]) -> int:
    h = (settings or {}).get("idle_hours")
    return min(MAX_HOURS, max(MIN_HOURS, int(h))) if isinstance(h, (int, float)) and not isinstance(h, bool) else DEFAULT_HOURS


@dataclass
class Files:
    """The keeper's bucket, through the person's own gcloud."""
    project: str
    run: Run

    def _at(self, name: str) -> str:
        return f"gs://{bucket(self.project)}/{name}"

    def _gcloud(self, *argv: str) -> "tuple[int, str]":
        return self.run(["gcloud", "storage", *argv, "--project", self.project, "--quiet"])

    def _refused(self, what: str, out: str) -> AutoPauseError:
        if gcpplace.signin_hint(out):
            return AutoPauseError("Google asks you to sign in again: gcloud auth login")
        return AutoPauseError(f"{what}: {gcppause._last(out)}")

    def read(self, name: str) -> Optional[dict]:
        rc, out = self._gcloud("cat", self._at(name))
        if rc != 0:
            if NOT_FOUND.search(out or ""):
                return None
            raise self._refused(f"could not read {name} of auto-pause", out)
        got = _object(out)
        if got is None:
            raise AutoPauseError(f"{name} of auto-pause holds something this Archivist does not know")
        return got

    def write(self, name: str, body: dict) -> None:
        fd, at = tempfile.mkstemp(prefix="arann-keeper-", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(body, f)
            rc, out = self._gcloud("cp", at, self._at(name))
        finally:
            os.unlink(at)
        if rc != 0:
            if NO_BUCKET.search(out or ""):
                raise NoKeeper("the private bucket of auto-pause is gone. Choose Try again at Auto-pause, which makes it again")
            raise self._refused(f"could not write {name} of auto-pause", out)

    def drop(self, name: str) -> None:
        rc, out = self._gcloud("rm", self._at(name))
        if rc != 0 and not NOT_FOUND.search(out or ""):
            raise self._refused(f"could not remove {name} of auto-pause", out)


@dataclass
class Node:
    """One archive's chain node and its keeper, as this computer reaches them. `clock` is the time of day: a hold is
    written with it."""
    dep: str
    settings: Any                                             # gcprender.GcpSettings
    run: Run
    reports: Callable[[str], dict]                            # reads a status address of the index
    index_url: str
    say: Callable[[str], None] = print
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.time

    @property
    def files(self) -> Files:
        return Files(self.settings.project, self.run)

    def _vm(self, verb: str, *more: str) -> "tuple[int, str]":
        s = self.settings
        return self.run(["gcloud", "compute", "instances", verb, names(self.dep, s)["node"], "--zone", s.node_zone, "--project",
                         s.project, *more, "--quiet"])

    def machine(self) -> str:
        rc, out = self._vm("describe", "--format=value(status)")
        got = next((x.strip() for x in reversed((out or "").splitlines()) if re.fullmatch(r"[A-Z_]+", x.strip())), "")
        if rc != 0 or not got:
            if gcpplace.signin_hint(out):
                raise AutoPauseError("Google asks you to sign in again: gcloud auth login")
            raise AutoPauseError(f"Google did not say whether the chain node runs: {gcppause._last(out)}")
        return got

    def _follows(self) -> bool:
        """Does the index hear from the chain node again? Its watcher speaks only once the chain answers."""
        try:
            got = self.reports(self.index_url + "/acl/status")
            return got.get("ok") is True and not got.get("paused")
        except Exception:  # noqa: BLE001 - no answer yet
            return False

    def bring_up(self, *, wait: float = WAKE_WAIT, sure: bool = False) -> bool:
        """Start the chain node if it is off, and wait for the chain. True: it had to be started (or was just falling asleep).
        Whoever calls this has written a hold first. The keeper looks for holds after it says that it is closing, so a
        node it calls awake after that stays up; one it calls closing is waited for, whichever way it goes. `sure`: a chain
        that never answers is a failure, and not left to whatever comes next."""
        t0, asked, started, said = self.clock(), 0.0, False, ""
        while True:
            now = self.clock()
            phase, vm = (self.files.read(STATE) or {}).get("phase"), self.machine()
            falling = phase in ("closing", "stopping") and vm not in ("TERMINATED", "STOPPED", "SUSPENDED") and now - t0 < FALLING
            if vm in ("TERMINATED", "STOPPED", "SUSPENDED"):
                if not started:
                    self.say("The archive is asleep. Starting its chain node, which can take a few minutes")
                started = True
                if now - asked >= START_AGAIN:
                    asked = now
                    rc, out = self._vm("start")
                    said = "" if rc == 0 else gcppause._last(out)
            elif vm == "RUNNING" and not falling and (not (started or phase in ("asleep", "waking", "failed")) or self._follows()):
                return started
            if now - t0 >= wait:
                if vm == "RUNNING" and sure:
                    raise AutoPauseError("the chain node's machine is on, but its chain does not answer. Nothing is lost. Look at "
                                         "Chain node on this page in a few minutes, and choose Try again there if it says that it "
                                         "does not answer")
                if vm == "RUNNING":                          # what comes next says itself what it cannot do
                    self.say("The chain node was started, but its chain does not answer yet. Going on")
                    return True
                raise AutoPauseError("the chain node did not start" + (f": {said}" if said else "") + ". Nothing is lost. Try again "
                                     "in a few minutes")
            self.sleep(LOOK)

    @contextlib.contextmanager
    def awake(self, why: str, *, renew: float = RENEW):
        """Keep the node up while something here needs it, and start it first if it sleeps."""
        name, end = f"{HOLDS}arann-{secrets.token_hex(6)}", threading.Event()

        def hold() -> None:
            self.files.write(name, {"until": self.clock() + HOLD_FOR, "why": why})

        def keep() -> None:
            while not end.wait(renew):
                with contextlib.suppress(Exception):         # the one before lasts longer than two of these
                    hold()
        try:
            hold()
        except NoKeeper:                                     # it can stop nothing now, so there is nothing to hold off
            self.bring_up()
            yield
            return
        t = threading.Thread(target=keep, daemon=True, name="arann-keep-awake")
        t.start()
        try:
            self.bring_up()
            yield
        finally:
            end.set()
            t.join(60)
            with contextlib.suppress(Exception):             # left behind, it runs out by itself
                self.files.drop(name)

    def stay(self, why: str, hours: float) -> None:
        """Up for `hours` from now, whoever uses it or not. One such note at a time."""
        with contextlib.suppress(NoKeeper):                  # it can stop nothing now
            self.files.write(HOLDS + "owner", {"until": self.clock() + hours * 3600, "why": why})


def node_of(a: Any, *, run: Run, **over: Any) -> Node:
    """`a`: a checklist.Archive."""
    from .checklist import _index_url
    return Node(dep=a.name, settings=a.settings, run=run, reports=a.seams.reports, index_url=_index_url(a), **over)


def keep_awake(a: Any, why: str, *, run: Run, **over: Any):
    """`with keep_awake(...)`: nothing at all for an archive without a keeper, or one its owner paused: what asks for it then
    refuses by itself, and nothing here may start what the owner stopped."""
    if gcppause.state(a.data) or not there(a.data):
        return contextlib.nullcontext()
    return node_of(a, run=run, **over).awake(why)


# ---- the owner's own Pause (gcppause) wins ------------------------------------------------------------------------------

def owner_paused(data: Path, project: str, run: Run) -> None:
    """Before anything stops: from now on the keeper starts nothing."""
    if there(data):
        with contextlib.suppress(NoKeeper):
            Files(project, run).write(MANUAL, {"by": "arann pause", "at": _iso(time.time())})


def owner_resumed(data: Path, project: str, run: Run) -> None:
    """After everything started. The archive then stays up as long as it would after a use: nobody resumes it to see it sleep."""
    if there(data):
        f = Files(project, run)
        with contextlib.suppress(NoKeeper):
            f.write(HOLDS + "owner", {"until": time.time() + 3600 * hours_of(f.read(SETTINGS)), "why": "its owner has just resumed it"})
            f.drop(MANUAL)


# ---- what it says ----------------------------------------------------------------------------------------------------------

def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="seconds")


def slept_seconds(state: dict, now: float) -> float:
    """Asleep this month, the present sleep included: the keeper's own sum (node_keeper.core.slept)."""
    def num(v: Any) -> float:
        return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0.0
    d = datetime.fromtimestamp(now, timezone.utc)
    s = state.get("slept") if isinstance(state.get("slept"), dict) else {}
    done = num(s.get("seconds")) if s.get("month") == d.strftime("%Y-%m") else 0.0
    first = datetime(d.year, d.month, 1, tzinfo=timezone.utc).timestamp()
    return done + (max(0.0, now - max(num(state.get("since")), first)) if state.get("phase") == "asleep" else 0.0)


def look(a: Any, run: Run, *, now: Optional[float] = None) -> dict:
    """What the switch says and what the node does now, for the record. Two small reads of the keeper's bucket."""
    now, f = time.time() if now is None else now, Files(a.settings.project, run)
    settings, state = f.read(SETTINGS), f.read(STATE) or {}
    hour = gcppause.hourly(a.settings.machine_type)
    since = state.get("since")
    return {"at": _iso(now), "on": (settings or {}).get("on") is True, "hours": hours_of(settings),
            "phase": state.get("phase") if state.get("phase") in PHASES else None,
            "since": _iso(since) if isinstance(since, (int, float)) and not isinstance(since, bool) and since > 0 else None,
            "saved_usd": None if hour is None else round(slept_seconds(state, now) / 3600 * hour, 2),
            "error": str(state.get("wake_error") or "")[:300],
            "why_awake": [str(x)[:200] for x in state.get("why_awake") or [] if isinstance(x, str)][:5]}


def lacks(a: Any, run: Run) -> list:
    """The names of the services that do not know the keeper yet. While there is one, the node must not sleep: that service
    could neither wake it nor say that it sleeps."""
    s, out_ = a.settings, []

    def ask(kind: str, name: str) -> dict:
        rc, out = run(["gcloud", "run", kind, "describe", name, "--region", s.region, "--project", s.project, "--format=json", "--quiet"])
        got = _object(out) if rc == 0 else None
        if got is None:
            raise AutoPauseError(f"Google did not say how this archive's services are set up: {gcppause._last(out)}")
        return got
    try:
        for service, name in ASKERS.items():
            # the revision that has the traffic, and not the newest: after a step back, or an update that was put back, they differ
            serving = [t["revisionName"] for t in ask("services", service)["status"]["traffic"] if t.get("percent")]
            if not serving or not all(any(e.get("name") == "MNEM_KEEPER_URL" and e.get("value") for c in ask("revisions", x)["spec"]["containers"]
                                          for e in c.get("env") or []) for x in serving):
                out_.append(name)
    except (KeyError, TypeError):
        raise AutoPauseError("Google said something this Archivist does not know about how this archive's services are set up") from None
    try:
        from .checklist import _index_url
        if "paused" not in a.seams.reports(_index_url(a) + "/acl/status"):
            out_.append("Storage and index")
    except Exception:  # noqa: BLE001
        raise AutoPauseError("the index did not answer, so auto-pause was not turned on. Try again in a moment") from None
    return out_


def switch_on(a: Any, run: Run, hours: Optional[int] = None) -> int:
    """Write the switch. The hours it now has."""
    behind = lacks(a, run)
    if behind:
        raise AutoPauseError(f"these services are from before auto-pause: {', '.join(behind)}. Update them first, then turn it on")
    f = Files(a.settings.project, run)
    hours = hours_of(f.read(SETTINGS)) if hours is None else hours
    f.write(SETTINGS, {"on": True, "idle_hours": hours})
    return hours


def switch_off(node: Node) -> None:
    """Off, and awake: nothing would wake it any more."""
    f = node.files
    with contextlib.suppress(NoKeeper):                      # without its bucket it stops nothing, so it is off already
        f.write(SETTINGS, {"on": False, "idle_hours": hours_of(f.read(SETTINGS))})
    node.bring_up(sure=True)


def words(seen: Optional[dict]) -> str:
    """One line for a terminal."""
    if not seen:
        return "auto-pause: not looked at yet"
    if not seen["on"] and PHASES.get(str(seen.get("phase"))) in ("asleep", "failed"):
        return "auto-pause is off, and the chain node is off too: nothing starts it by itself"
    if not seen["on"]:
        return "auto-pause is off: the chain node stays on"
    n, at = seen["hours"], str(seen.get("since") or "")[:16].replace("T", " ")
    rule = f"after {n} hour{'' if n == 1 else 's'} without use"
    saved = f"; about ${seen['saved_usd']:,.2f} saved this month" if seen.get("saved_usd") else ""
    state = PHASES.get(str(seen.get("phase")))
    if state == "asleep":
        return f"asleep since {at} UTC, and wakes when it is used (it sleeps {rule}{saved})"
    if state == "waking":
        return "waking up now, which can take a few minutes"
    if state == "failed":
        return f"it did not wake up: {seen.get('error') or 'the reason is not known'}. Nothing is lost"
    why = f". Awake now because: {'; '.join(seen['why_awake'])}" if seen.get("why_awake") else ""
    return f"awake; it sleeps {rule}{saved}{why}"
