"""The actions behind the local Archivist page: install, update and go back, one service of `checklist.ROWS` at a time.

    arann install <dep> <service> --yes     arann install <dep> --all --yes
    arann update  <dep> <service> --yes     arann update  <dep> --all --yes
    arann rollback <dep> <service> --yes

EXIT 0 done, 3 stopped at a step only the person can do, anything else a problem (its reason is in the checklist).

`--yes` SAYS THE PERSON CONFIRMED WHAT THEY WERE SHOWN. A service's items are rendered once at the start and again just
before they run; if they differ, or if `--expect` (the plan fingerprint the checklist shows) names another plan, nothing
runs. What runs is `gcpapply.Apply` itself on that service's items alone, so its agreement, its record of what it made,
its journal and its one-run lock hold as they do for `arann apply`.

NOTHING HERE PROMPTS under `--yes`, and nothing here ever asks for recovery words. The node's keys need them, so an
install stops before that item and the checklist gives the person the `arann apply` command that asks in their own
terminal. `arann install <dep> keys-backup` without `--yes` is the one conversation: it asks which disk to copy to.
"""
from __future__ import annotations

import contextlib
import dataclasses
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Optional

from . import checklist as cl
from . import autopause, gcpapply as ga
from . import gcpplace, installed as ins, upgrade as up
from .checklist import Archive, ChecklistError, Row, Seams, clean

DONE, FAILED, YOUR_TURN = 0, 1, 3
BUSY = 75                       # `arann update` alone: another action runs, so nothing was started (EX_TEMPFAIL)
LOCK_TRIES, LOCK_WAIT = 20, 0.1               # a reader holds the lock for a moment when it looks: try for two seconds
LOOK_WAIT, LOOKS = 10, 6                      # a first start can take a minute; more only while Google builds (BUILDING)
#: a line that says which of its steps a tool is on
_STEP = re.compile(r"\[(\d{1,3})/(\d{1,3})\] (.+)")
_INTERRUPTS = {"install": "Nothing is interrupted: this service is not in use yet.",
               "update": "The old version is still serving, so nothing is interrupted.",
               "rollback": "The version that is serving stays until the one before it takes over."}
_NO_CHAIN = ("google-project", "keys-backup", cl.ROOM, cl.AUTO_PAUSE)       # what is done to these asks nothing of the chain
_MENDING = "Nothing is interrupted: what already works keeps working while the rest is added."
_DOING = {"install": "installed", "update": "updated", "rollback": "went back a version"}


class Busy(ChecklistError):
    """Another action of this archive is running. Nothing was started and nothing was recorded."""


class YourTurn(Exception):
    """The next step is the person's; `turn` is what the checklist says about it."""

    def __init__(self, turn: dict):
        super().__init__(turn["why"])
        self.turn = turn


@contextlib.contextmanager
def one_action(rec: cl.Records):
    """One action of an archive at a time, whoever starts it. The kernel lets go of the lock if this process dies."""
    import fcntl
    rec.dir.mkdir(parents=True, exist_ok=True)
    fd = os.open(rec.lock, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        for i in range(LOCK_TRIES):
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if i + 1 == LOCK_TRIES:
                    raise Busy("another action is running for this archive; let it finish first") from None
                time.sleep(LOCK_WAIT)
        yield
    finally:
        os.close(fd)


def _starts(body: dict, now: dict) -> None:
    """Note what is done now. It holds the lock, so a copy to a disk that is still noted as running is over."""
    body["now"] = now
    if (body.get("copies") or {}).get("now"):
        body["copies"]["now"]["pid"] = None


class Pausing:
    """`arann pause|resume --target gcp` as the page sees it: one action of the archive, with its `now` and its line of
    activity, like any install. It holds the one-action lock from the yes until the end, a resume's last checks included."""
    INTERRUPTS = {"pause": "Nobody can open the archive while it is paused. Nothing is deleted.",
                  "resume": "The archive opens again when this is done. Nothing is deleted."}
    DOING = {("pause", "scheduler"): "Stopping the every-minute check for requests", ("pause", "appengine"): "Closing the website and the index",
             ("pause", "run"): "Closing {}", ("pause", "connector"): "Removing the private connection between services",
             ("pause", "vm"): "Stopping the chain node", ("resume", "vm"): "Starting the chain node",
             ("resume", "connector"): "Making the private connection between services again, which takes a few minutes",
             ("resume", "run"): "Opening {}", ("resume", "appengine"): "Opening the website and the index",
             ("resume", "scheduler"): "Starting the every-minute check for requests"}

    def __init__(self, rec: cl.Records, verb: str):
        self.rec, self.verb, self.started, self.t0 = rec, verb, cl._iso_now(), time.monotonic()
        self.changed, self.silent = False, False

    @contextlib.contextmanager
    def held(self):
        with one_action(self.rec):
            self.step("Getting ready", 1, 1)
            try:
                yield self
            except BaseException:
                self.end(False)
                raise

    def step(self, doing: str, n: int, of: int) -> None:
        now = {"service": cl.ARCHIVE, "verb": self.verb, "doing": cl._sentence(doing), "step": n, "of": max(n, of),
               "interrupts": self.INTERRUPTS[self.verb], "started_at": self.started}
        self.rec.change(lambda b: _starts(b, now))

    def on_part(self, part, n: int, of: int) -> None:
        self.changed = True
        self.step(self.DOING[(self.verb, part.kind)].format(clean(part.name, 60)), n, of + (self.verb == "resume"))

    def end(self, ok: bool) -> None:
        self.rec.change(lambda b: b.update(now=None))
        pause = self.verb == "pause"
        if ok:
            text = f"Archive {'paused' if pause else 'resumed'}, {took(time.monotonic() - self.t0)}"
        elif self.silent:
            text = "The archive was started again, but not all of it answers yet"
        elif self.changed:
            text = f"{'Pausing' if pause else 'Resuming'} the archive stopped before it finished. Nothing is deleted"
        else:
            text = f"{'Pausing' if pause else 'Resuming'} the archive did not start. Nothing was changed"
        self.rec.say(text, ok=ok)


def in_the_way(data: Path, verb: str, dep: str) -> Optional[str]:
    """Why the archive cannot be paused or resumed now, or None. A resume is never held up by an unfinished chain upgrade:
    that upgrade itself waits for the archive to run."""
    from . import chainupgrade as cu, journal as jr
    try:
        running = any(j.is_open and cl.held(j.path.parent / ".run.lock") for j in jr.journals(data))
    except jr.JournalError as e:
        return f"the record of what is being installed cannot be read ({clean(e, 200)})"
    if running:
        return "an install is running in a terminal for this archive; let it finish first"
    if verb == "pause":
        try:
            begun = cu.begun(Path(data) / "chain")
        except (cu.ChainUpgradeError, cu.cn.ChainNodeError) as e:
            return f"the record of your chain's upgrade cannot be read ({clean(e, 200)})"
        if begun:
            return "your chain's upgrade has begun and is not finished. Finish it first (Chain upgrade, Try again), then pause"
    return None


def answers_again(r: "Runner", on: Callable[[str, int, int], None], *, timeout: float, sleep=None, clock=None) -> list:
    """After a resume of a cloud archive: each installed service's own check, again and again until all answer or the time
    is up. Returns the names that do not answer; the page then says so on each of them."""
    sleep, clock = sleep or time.sleep, clock or time.monotonic
    deadline, done, entries = clock() + timeout, r.a.done(), ins.read(r.a.data)["services"]
    left, said_of = [row for row in r.a.rows(entries) if row.id != cl.ROOM and r.a.installed(row, done, entries)], {}    # a resume starts no room
    while True:
        still = []
        for row in left:
            on(f"Checking that {row.name} answers", 1, 1)
            try:
                ok, said = r.look(row)
            except (Exception, SystemExit) as e:  # noqa: BLE001 — not answering yet is the answer
                ok, said = False, clean(e, 200)
            lacks = not ok and cl.TRY_MAKES in said                # it runs, and waiting makes nothing: said, never waited for
            _heard(r, row, ok, said if lacks else None)
            said_of[row.id] = said
            if not ok:
                r.say_out(f"  {row.name}: {said}")
                still += [] if lacks else [row]
        left = still
        if not left or clock() >= deadline:
            for row in left:
                _heard(r, row, False, said_of[row.id])
            return [row.name for row in left]
        sleep(LOOK_WAIT)


def _left(before: dict, after: dict, parts) -> dict:
    """{service: fingerprint} of what a rollback really left: a part that is the same on both sides was not the trouble."""
    was, now = ({p: ((e.get(p) or {}).get("detail") or {}).get("print") for p in parts} for e in (before, after))
    return {p: was[p] for p in parts if was[p] and was[p] != now[p]}


def took(seconds: float) -> str:
    s = int(seconds)
    n, word = (s, "second") if s < 60 else (round(s / 60), "minute") if s < 5400 else (round(s / 3600), "hour")
    return f"took {n} {word}{'' if n == 1 else 's'}"


class RowApply(ga.Apply):
    """The apply engine on one row. It says which item is next, and stops before one that needs the person."""

    def __init__(self, *a, on_item: Callable[[int, object], None], **kw):
        super().__init__(*a, **kw)
        self._on_item = on_item

    def _prompt(self, n, it):                              # called once, just before an item is asked about
        self._on_item(n, it)
        return super()._prompt(n, it)

    def _run_item(self, j, it, name):
        out = super()._run_item(j, it, name)
        if it.id in ga.DEPLOYED and out.get("made"):
            cl.Records(self.data).put("made", it.id, out["made"])
        return out


class Runner:
    """One action. `run`/`run_stdin`/`fetch`/`sleep`/`doctor` are gcloud, HTTP and the clock (tests give doubles)."""

    def __init__(self, name: str, *, seams: Optional[Seams] = None, run=None, run_stdin=None, fetch=None, sleep=None,
                 doctor=None, say: Callable[[str], None] = print, code: Optional["Code"] = None):
        self.name, self.seams, self.say_out = name, seams or cl.default_seams(), say
        self.run, self.run_stdin = run or ga.gcloud, run_stdin or ga.gcpkeys.gcloud_stdin
        self.fetch = fetch or (lambda url: ga._http_status(url))
        self.sleep, self.doctor, self.code = sleep, doctor, code or Code()
        self.lines: list = []
        self.borne: Optional[dict] = None                      # what is wrong with the row, and not with what was just done
        self.mending = False                                   # an installed service is being given what it lacks
        self.interrupts, self.outcome = None, None             # said instead of the usual words, by an act that has its own
        self.a = self.open()

    def open(self) -> Archive:
        return Archive.open(self.name, self.seams)

    @property
    def rec(self) -> cl.Records:
        return self.a.records

    # -- what the page sees while it runs ------------------------------------------------------------------------------
    def say(self, text: str) -> None:
        for x in str(text).splitlines():
            if x.strip():
                self.lines.append(clean(x, 400))
        self.say_out(text)

    def step(self, row: Row, verb: str, doing: str, n: int, of: int, started: str) -> None:
        now = {"service": row.id, "verb": verb, "doing": cl._sentence(doing), "step": n, "of": max(n, of),
               "interrupts": self.interrupts or _INTERRUPTS[verb], "started_at": started}
        self.rec.change(lambda b: _starts(b, now))

    def _finish(self, row: Row, verb: str, trouble: Optional[dict]) -> None:
        kept = self.lines[-cl.MAX_LINES:]
        if cl.keyscan.scan_value(kept):                       # never kept, and never a reason to lose the ending itself
            kept = ["What was printed is not kept here, because it could have held a key"]
        if trouble and cl.keyscan.scan_value(list(trouble.values())):
            trouble = cl.problem(f"{row.name} stopped. The reason is not kept here, because it could have held a key.",
                                 cl.NOTHING_LOST, "Choose Try again.", code="other")

        if trouble and verb != "install" and cl.TRY_MAKES in str(trouble.get("what")):
            trouble = {**trouble, "mend": True, "verb": "install"}       # what it lacks is made by an install, not by this over again

        def edit(b):
            b["now"] = None
            b["problems"] = [r for r in b["problems"] if r["service"] != row.id]
            b["logs"] = [r for r in b["logs"] if r["service"] != row.id] + [{"service": row.id, "lines": kept}]
            if trouble:
                # a fault that is not this action's names its own (Try again is then what mends it, not this action over)
                b["problems"].append({"verb": verb, **trouble, "service": row.id, "at": cl._iso_now()})
        self.rec.change(edit)

    def _awake(self, why: str):
        """The chain node is up while this runs, and does not fall asleep in the middle (autopause.py)."""
        return autopause.keep_awake(self.a, why, run=self.run, say=self.say, sleep=self.sleep or time.sleep)

    def _act(self, row: Row, verb: str, work: Callable[[str], None]) -> int:
        """Do one row's work with its beginning and end recorded, whatever happens in between."""
        self.mending, self.borne = False, None
        self.lines, t0, started = [], time.monotonic(), cl._iso_now()
        self.step(row, verb, "Getting ready", 1, 1, started)
        try:
            with contextlib.nullcontext() if row.id in _NO_CHAIN else self._awake(f"{row.name} is being worked on"):
                if (row.id not in _NO_CHAIN or row.id == cl.AUTO_PAUSE) and way_changed(self.a):      # the keeper asks the chain too
                    raise ChecklistError(way_changed(self.a))
                work(started)
        except YourTurn as e:
            self._finish(row, verb, None)
            self.rec.say(f"{row.name} waits for you: {e.turn['why']}")
            self.say(f"{row.name}: your turn. {e.turn['why']}\n  $ {e.turn['command']}")
            return YOUR_TURN
        except KeyboardInterrupt:
            self._finish(row, verb, cl._interrupted(row, verb))
            self.rec.say(f"{row.name} was stopped before it finished", ok=False)
            raise
        except (Exception, SystemExit) as e:  # noqa: BLE001 — every failure becomes words on the page
            trouble = cl.explain(row, verb, str(e) or type(e).__name__, dep=self.name, log=self.lines)
            if self.mending:
                trouble["mend"] = True
            self.say(f"stopped: {e}")
            self._finish(row, verb, trouble)
            self.rec.say(f"{row.name}: {trouble['what']}", ok=False)
            return FAILED
        self._finish(row, verb, self.borne)
        self.rec.say(f"{self.outcome or row.name + ' ' + _DOING[verb]}, {took(time.monotonic() - t0)}")
        self.a = self.open()
        return DONE

    # -- looking --------------------------------------------------------------------------------------------------------
    def ask(self, row: Row) -> "tuple[bool, str]":
        """The row's live check: one read of Google or of its own address. Nothing is written."""
        ok, said = self.seams.kit.check(self.a, row) if row.kit else row.look(self.a, self.run, self.fetch)
        return bool(ok), clean(said)

    def look(self, row: Row) -> "tuple[bool, str]":
        """The row's live check, recorded. A row with none answers from its records."""
        if not self.a.can_look(row):
            return True, "nothing to check"
        ok, said = self.ask(row)
        self.heard(row, ok, said)
        return ok, said

    def heard(self, row: Row, ok: bool, said: str) -> None:
        self.rec.put("checks", row.id, {"ok": ok, "said": said, "at": cl._iso_now()})

    def _must_answer(self, row: Row, *, bear: Optional[str] = None) -> None:
        """`bear`: a fault that is not this action's: it does not fail it, and the row goes on saying it."""
        faults = 0
        for _ in range(cl.BUILT_LOOKS):
            ok, said = self.look(row)
            if ok:
                return
            faults += cl.BUILDING not in said
            if faults >= LOOKS:
                break
            (self.sleep or time.sleep)(LOOK_WAIT)
        if bear and bear in said:
            self.borne = {**cl.explain(row, "install", f"{cl.NOT_ANSWERING} ({said})", dep=self.name, log=[]), "mend": True, "verb": "install"}
            return self.say(f"Not because of this: {said}")
        raise ChecklistError(f"{cl.NOT_ANSWERING} ({said})")

    # -- install --------------------------------------------------------------------------------------------------------
    def _plan(self, row: Row):
        """This row's items as they are now, with the services' real addresses. None for a row with no items."""
        if row.id not in cl.BASE and row.items and self.a.facts() is None:
            full = self.seams.services(self.a, self.run)              # reads the node's address, once
            ip = _node_ip_of(full)
            if ip:
                self.rec.change(lambda b: b.update(facts={**(b["facts"] or {}), "node_ip": ip}))
            return cl.row_plan(full, row.id)
        return self.a.plan_for(row)[0]

    def _apply(self, row: Row, plan, started: str, extra: int) -> None:
        n_items = len(plan.items)
        stop: dict = {}

        def on_item(n: int, it) -> None:
            stop["at"] = it.id
            self.step(row, "install", it.title, n, n_items + extra, started)

        def yes(_text: str) -> bool:
            return stop.get("at") != cl.KEYSTORE              # its prompt would need the person's recovery words
        engine = RowApply(plan, data=self.a.data, chain_root=self.a.data / "chain", ask=yes, run=self.run,
                          run_stdin=self.run_stdin, phrase=None, say=self.say, doctor=self.doctor, fetch=self.fetch,
                          sleep=self.sleep, chain_where="gcp", system=self._system, on_item=on_item)
        try:
            engine.run_all()
        except ga.ApplyError:
            if stop.get("at") == cl.KEYSTORE:
                turn = self.a.turn(row, self.a.done())
                if turn:
                    raise YourTurn(turn) from None
            raise
        self._skipped = engine.skipped

    def _system(self) -> dict:
        return system_view(self.a)

    def _place(self, row: Row) -> None:
        """Every base item is on Google: record where each part now runs, as a whole `arann apply` does at its end."""
        full = dataclasses.replace(self.a.base, row=None)
        gcpplace.record(self.a.data, full, account=self.a.who["account"])
        engine = ga.Apply(full, data=self.a.data, chain_root=self.a.data / "chain", ask=lambda _t: False, run=self.run,
                          say=self.say, fetch=self.fetch, sleep=self.sleep, chain_where="gcp")
        engine.skipped, engine.made = getattr(self, "_skipped", set()), self._made()
        ga._record_installed_parts(engine)

    def _record_parts(self, row: Row) -> None:
        """installed.json for a service arann itself deployed after founding (the base's are recorded by `_place`)."""
        if row.id not in ("intake", "processor-watcher"):
            return
        rel, s = self.a.release, self.a.settings
        out = {}
        for name in row.parts:
            on_node = name == "watcher"
            detail = {"project": s.project, **({"zone": s.node_zone, "vm": cl.gr.names(self.name, s)["node"]} if on_node
                                               else {"region": s.region, "service": name})}
            out[name] = {"where": "gce" if on_node else "cloudrun", "source": "archivist", "version": rel.get("version"),
                         "commit": rel.get("commit"), "detail": detail}
        ins.record(self.a.data, self.name, out, by="arann install", made=self._made())

    def _made(self) -> dict:
        return {r["service"]: r for r in self.rec.read()["made"]}

    def _told(self, row: Row) -> None:
        given = self.a.given(row)
        self.rec.put("settings", row.id, {"given": given} if given else None)

    def install(self, row: Row, *, agreed: Optional[str] = None) -> int:
        """One row. `agreed`: the fingerprint of the items the person said yes to."""
        done = self.a.done()
        entries = ins.read(self.a.data)["services"]
        # only to be made: one that is there already is started or mended whatever else is not well
        waits = [] if self.a.installed(row, done, entries) else [
            cl.BY_ID[i].name for i in row.after if not self.a.installed(cl.BY_ID[i], done, entries)]
        if waits:
            raise ChecklistError(f"{row.name} needs {', '.join(waits)} first. Nothing was run")

        fresh = row.id == cl.AUTO_PAUSE and cl.KEEPER_SA not in entries and "console" not in entries

        def work(started: str) -> None:
            self._not_paused()
            self.mending = row.id == cl.ROOM and self.a.installed(row, self.a.done(), entries)     # one that is there: started again
            if row.id == cl.ROOM or not self.a.installed(row, self.a.done(), entries):    # a room that stopped is started
                with up.upgrade_lock(self.a.data):            # `arann upgrade` moves these same services
                    self._install(row, started, agreed)
            elif self._lacks(row):
                self.mending = True                           # whatever stops it from here on, the service still lacks it
                with up.upgrade_lock(self.a.data):
                    (self.sleep or time.sleep)(LOOK_WAIT)
                    said = self._lacks(row)                   # asked twice: one lost answer deploys nothing
                    if said:
                        self._mend(row, started, agreed, said)
            self.step(row, "install", f"Checking {row.name}", 1, 1, started)
            self._must_answer(row)
            if fresh:
                self._first_auto_pause()
            self._saving_still_works(row, "install", started)
        self.interrupts = _MENDING if self.a.installed(row, done, entries) else None
        try:
            return self._act(row, "install", work)
        finally:
            self.interrupts = None

    def _first_auto_pause(self) -> None:
        """A new archive has it on from the start; one that ran before keeps running as it did until its owner turns it on."""
        try:
            self.remember_switch(True, autopause.switch_on(self.a, self.run, autopause.DEFAULT_HOURS))
        except autopause.AutoPauseError as e:
            return self.say(f"Auto-pause is in place and stays off for now: {e}")
        self.note_auto_pause()

    def _sleeps_no_more_if_nobody_can_wake_it(self) -> None:
        """After a step back: a version from before the keeper could neither wake the node nor say that it sleeps, so auto-pause
        is turned off with it. The node is up now: this work holds it."""
        if not autopause.there(self.a.data):
            return
        try:
            f = autopause.Files(self.a.settings.project, self.run)
            settings = f.read(autopause.SETTINGS)
            if (settings or {}).get("on") is not True:
                return
            behind = autopause.lacks(self.a, self.run)
            if not behind:
                return
            f.write(autopause.SETTINGS, {**settings, "on": False})
            self.remember_switch(False)
            said, ok = f"Auto-pause was turned off: {', '.join(behind)} is now from before it. Turn it on again after an update", True
        except autopause.AutoPauseError as e:
            said, ok = f"Whether auto-pause still works with this version is not known ({clean(e, 160)}). Turn it off if you are in doubt", False
        self.say(said)
        self.rec.say(said, ok=ok)
        self.note_auto_pause()

    def remember_switch(self, on: bool, hours: Optional[int] = None) -> None:
        """The switch was written: the page says so even when the look that follows does not work."""
        def put(b: dict) -> None:
            was = (b["facts"] or {}).get(autopause.FACT)
            b["facts"] = {**(b["facts"] or {}), autopause.FACT: {**(was if isinstance(was, dict) else {}), "on": on,
                                                                 **({"hours": hours} if hours else {})}}
        self.rec.change(put)

    def note_auto_pause(self) -> Optional[dict]:
        """Ask how the chain node is, and keep it for the page. None: there is no keeper, or it could not be asked."""
        if not autopause.there(self.a.data):
            return None
        try:
            seen = autopause.look(self.a, self.run)
        except autopause.AutoPauseError:
            return None
        self.rec.change(lambda b: b.update(facts={**(b["facts"] or {}), autopause.FACT: seen}))
        return seen

    def _lacks(self, row: Row) -> Optional[str]:
        """What its check found missing, when that can be put right here. A service that is only silent is not deployed again."""
        ok, said = self.look(row)
        return None if ok or not (cl.TRY_MAKES in said or cl.TRY_STARTS in said) else said

    def _held_to(self, row: Row, plan, agreed: Optional[str]) -> None:
        if agreed is not None:
            now = cl.consent(plan, not agreed.startswith("shown-"), self.a.kit_says(row))
            if agreed != now:
                raise ChecklistError(f"what it would make {cl.SINCE_YOU_SAID_YES} (plan {agreed}, now {now})")

    def _google(self, what: str, *argv: str) -> None:
        rc, out = self.run([*argv, "--project", self.a.settings.project, "--quiet"])
        if rc != 0:
            raise ChecklistError(f"{what}: {clean(ga._last(out), 200)}")

    def _mend(self, row: Row, started: str, agreed: Optional[str], said: str) -> None:
        """An installed service that lacks something: what an install makes and can make again, and nothing else. The first is
        what came to the plan after this archive was installed."""
        entries, stranded = ins.read(self.a.data)["services"], self.a.would_strand(row)
        if stranded:
            raise ChecklistError(stranded)
        here, had = str(self.a.release.get("version")), {str(entries[p].get("version")) for p in row.parts if p in entries}
        if row.kit and had != {here}:                         # an install would move it, with no way back on record
            if any(not up._newer(here, v) and v != here for v in had):
                raise ChecklistError(f"it runs a newer version than this Archivist has. Update the Archivist first ({said})")
            if not self.a.unchanged(row, entries, self.rec.read()):
                raise ChecklistError(f"it runs an older version. Choose Update, which makes what it lacks ({said})")
        plan = self._plan(row)
        self._held_to(row, plan, agreed)
        no_uploads = cl.NO_UPLOADS in said
        late = [i for i in plan.items if i.id in cl.BY_UPDATE and i.id not in self.a.done()
                and not (no_uploads and i.id == cl.gr.INDEX_STORES_ITEM)] if plan else []
        # straight away, with no check of the whole project in its way: the right to store files, and what was made once and
        # taken off since (its record says done, Google says not)
        if no_uploads or (row.id == "chain-node" and not late):
            engine = ga.Apply(plan, data=self.a.data, chain_root=self.a.data / "chain", ask=lambda _t: False, run=self.run,
                              say=self.say, fetch=self.fetch, sleep=self.sleep, chain_where="gcp")
            for it in (i for i in plan.items if i.id in cl.BY_UPDATE and (row.id == "chain-node" or i.id == cl.gr.INDEX_STORES_ITEM)):
                for argv in it.argvs:
                    engine._gcloud(it, argv)
        if late:
            self._apply(row, dataclasses.replace(plan, items=late), started, 1)
        if row.id == "store-index":
            self.say("Making the database indexes that are missing")
            self._google("the database indexes could not be made", "gcloud", "datastore", "indexes", "create",
                         str(ga.REPO_ROOT / "services/index/deploy/index.yaml"))
        if row.id == "processor-watcher":
            if cl.WAKER in said:
                self.say("Starting the job that wakes the processor")
                self._google("the job could not be started", "gcloud", "scheduler", "jobs", "resume",
                             f"arann-{self.name}-processor", "--location", self.a.settings.region)
            else:                                             # a start sends one report for every book again
                self.say("Starting the watcher over, so that it reports every book again")
                self._google("the watcher could not be started", "gcloud", "compute", "ssh",
                             cl.gr.names(self.name, self.a.settings)["node"], "--zone", self.a.settings.node_zone,
                             "--tunnel-through-iap", "--command", f"sudo -n systemctl restart {cl.WATCHER_UNIT}")
        if row.kit:                                           # its tool makes what is not there and leaves the rest
            ins.record(self.a.data, self.name,
                       self.seams.kit.install(self.a, row, self._saying(row, "install", started)), by="arann install")
            self._told(row)

    def _install(self, row: Row, started: str, agreed: Optional[str]) -> None:
        """Runs with the upgrade lock held, so nothing in here may take it again."""
        turn = self.a.turn(row, self.a.done())
        if turn:
            raise YourTurn(turn)
        why = self.a.cannot(row)
        if why:
            raise ChecklistError(why)
        if row.id == "intake":
            declare_backup(self.a)
        plan = self._plan(row)
        extra = 1 + int(row.kit)
        self._held_to(row, plan, agreed)
        if plan is not None and not {i.id for i in plan.items} <= self.a.done():
            if row.id == "google-project":                    # before the GCP doctor, which refuses a project with no alert
                from . import gcpbudget
                gcpbudget.ensure(self.name, self.a.settings.project, run=self.run, say=self.say, sleep=self.sleep or time.sleep)
            self._apply(row, plan, started, extra)
            if row.id == "google-project":                    # after it turned Compute on, which is what opens them
                from . import gcpdefaultnet
                gcpdefaultnet.close(self.a.settings.project, run=self.run, say=self.say)
        if row.id == "media":
            self._place(row)
        if row.kit:
            n = len(plan.items) if plan else 0
            self.step(row, "install", f"Installing {row.name}", n + 1, n + extra, started)
            made = self.seams.kit.install(self.a, row, self._saying(row, "install", started, done=n))
            lost = [p for p in row.parts if p not in (made or {})]
            if lost:
                raise ChecklistError(f"the cloud kit did not say what it installed ({', '.join(lost)})")
            ins.record(self.a.data, self.name, made, by="arann install")
        if row.id == cl.CHAIN_RECORDS:
            filed = self.seams.records.install(self.a, self._saying(row, "install", started))
            self.rec.change(lambda b: b.update(facts={**(b["facts"] or {}), "chain_filed": filed}))
        if row.id == cl.SAVE_TEST:
            self._save_test(row, "install", started)
        if row.id == cl.ROOM:
            room = self.seams.room.install(self.a, self._saying(row, "install", started))
            self.rec.change(lambda b: b.update(facts={**(b["facts"] or {}), "reading_room": room}))
        self._record_parts(row)
        self.a = self.open()
        self._told(row)

    def _save_test(self, row: Row, verb: str, started: str) -> None:
        """A small file there and back. What it says is kept either way: a test that fails un-does the one that passed."""
        from .savetest import KeyAway

        def keep(fact: dict) -> None:
            self.rec.change(lambda b: b.update(facts={**(b["facts"] or {}), "save_test": fact}))
        try:
            fact = self.seams.saves.run(self.a, self._saying(row, verb, started), run=self.run)
        except KeyAway:                                       # nothing was tried, so what was known before still stands
            raise
        except Exception:
            keep({"genesis": self.a.founding.get("genesis"), "ok": False, "at": cl._iso_now()})
            raise
        keep({**fact, "at": cl._iso_now()})

    def _saving_still_works(self, row: Row, verb: str, started: str) -> None:
        """After anything was done to a service a saved file goes through, in an archive that had the test before: answering is
        not enough to be done."""
        from .savetest import ROWS, KeyAway
        if row.id not in ROWS or self.seams.saves is None or not (self.rec.read()["facts"] or {}).get("save_test"):
            return
        self.a = self.open()
        self.step(row, verb, "Saving a small file and reading it back", 1, 1, started)
        try:
            self._save_test(row, verb, started)
        except KeyAway as e:
            self.say(f"Saving a file was not tested: {e}")
        except Exception as e:  # noqa: BLE001 — said as this row's own, since it is what moved
            raise ChecklistError(f"{cl.NOT_ANSWERING} (saving a file does not work: {clean(e, 300)})") from None

    # -- update and back --------------------------------------------------------------------------------------------------
    def _movable(self, row: Row):
        mover, stranded = self.seams.mover(row), self.a.would_strand(row)
        if stranded:
            raise ChecklistError(stranded)
        if mover is None:
            raise ChecklistError(f"this version of the Archivist cannot update {row.name} by itself")
        return mover

    def update(self, row: Row) -> int:
        def work(started: str) -> None:
            self._not_paused()
            mover = self._movable(row)
            say = self._saying(row, "update", started)
            with up.upgrade_lock(self.a.data):
                given = (self.rec.of("settings", row.id) or {}).get("given")
                back = mover.update(self.a, row, say)
                for part in row.parts:                        # the record says what it runs from here on, not the first install
                    self.rec.put("made", part, None)
                if back is not None:                          # None: nothing moved, so the way back is what it was
                    self.rec.put("back", row.id, {"how": back, "given": given} if back else None)
                    self._told(row)
                up.went_back(self.a.data, row.id, row.name, None)
                self.rec.put("moving", row.id, None)          # only now: a cut before this line starts from it again
            self.step(row, "update", f"Checking {row.name}", 1, 1, started)
            self._must_answer(row, bear=cl.NOT_FILED)         # one book that cannot be read must not hold back every update
            self._saving_still_works(row, "update", started)
        return self._act(row, "update", work)

    def upgrade_chain(self, expect: Optional[str]) -> int:
        """The step the chain-upgrade row offers now, held to what the person was shown (`expect`)."""
        row = cl.UPGRADE_ROW
        offer = self.seams.chain.offer(self.a, (up.read_check(self.a.data) or {}).get("chain_upgrade"))
        if offer is None:
            raise ChecklistError("there is no chain upgrade to do now")
        if expect != offer["plan"]:
            raise ChecklistError(f"a chain upgrade is only done as it was shown to you. Look at it again (arann checklist "
                                 f"{self.name} --json), then confirm with --expect and its plan. Nothing was started")

        def work(started: str) -> None:
            self._not_paused()
            with up.upgrade_lock(self.a.data):
                self.outcome = self.seams.chain.update(self.a, row, self._saying(row, "update", started), offer=offer)
        self.interrupts, self.outcome = offer["interrupts"], None
        try:
            return self._act(row, "update", work)
        finally:
            self.interrupts, self.outcome = None, None

    def rollback(self, row: Row) -> int:
        def work(started: str) -> None:
            self._not_paused()
            mover = self._movable(row)
            back = self.rec.of("back", row.id)
            if not back:
                raise ChecklistError("there is no version before this one to go back to")
            with up.upgrade_lock(self.a.data):
                entries = ins.read(self.a.data)["services"]
                left = [str(entries[p]["version"]) for p in row.parts if (entries.get(p) or {}).get("version")]
                mover.rollback(self.a, row, back["how"], self._saying(row, "rollback", started))
                up.went_back(self.a.data, row.id, row.name, max(left, key=cl._version_order) if left else None,
                             build=_left(entries, ins.read(self.a.data)["services"], row.parts))
                self.rec.put("settings", row.id, {"given": back["given"]} if back.get("given") else None)
                self.rec.put("back", row.id, None)
                self.rec.put("moving", row.id, None)
            self.step(row, "rollback", f"Checking {row.name}", 1, 1, started)
            try:
                self._must_answer(row)
            finally:                       # the older version has the traffic already, whether it answers or not
                self._sleeps_no_more_if_nobody_can_wake_it()
            self._saving_still_works(row, "rollback", started)
        return self._act(row, "rollback", work)

    def _saying(self, row: Row, verb: str, started: str, *, done: int = 0) -> Callable[[str], None]:
        """Says each line, and shows it as the step it is on. A tool that numbers its steps ("[3/18] Build …") is counted by
        them, after the `done` steps before it; what else it prints is then kept in Details only."""
        counted = False

        def say(text: str) -> None:
            nonlocal counted
            step = _STEP.fullmatch(str(text).strip())
            self.say(step.group(3) if step else text)
            if step:
                counted = True
                self.step(row, verb, step.group(3), done + int(step.group(1)), done + int(step.group(2)), started)
            elif not counted and not done and str(text).strip():
                self.step(row, verb, str(text).strip().splitlines()[-1], 1, 1, started)     # how many there are is not known
        return say

    def _not_paused(self) -> None:
        from . import gcppause
        paused = gcppause.state(self.a.data)
        if paused:
            raise ChecklistError(f"this archive's cloud side is {paused['state']}. Start it first with: arann resume "
                                 f"{self.name} --target gcp")


def system_view(a: Archive) -> dict:
    """`upgrade.system_view`, for an archive whose toolbox is not on this computer, or that has none."""
    toolbox = next((s for s in a.manifest.services if s.name == "toolbox"), None)
    return up.system_view(a.manifest) if toolbox is not None else up.system_view(a.manifest, call=None)


def _node_ip_of(plan) -> Optional[str]:
    """The node's address, as the services' own plan holds it (the watcher and the processor dial it)."""
    import re
    for it in plan.items:
        for argv in it.argvs:
            for x in argv:
                m = re.search(r"MNEM_RPC=ws://(\d{1,3}(?:\.\d{1,3}){3}):9944", x)
                if m and m.group(1) != "127.0.0.1":
                    return m.group(1)
    return None


def declare_backup(a: Archive) -> None:
    """The custody keys go to Google only when `archconfig` records a key backup. The person said so at `keys-backup`,
    when an install was still open and the record could not be written; it is written here, from what they said."""
    from . import archconfig as ac
    said = (a.records.read()["facts"] or {}).get("backup_said")
    if ac.read(a.data) is None and said:
        want = ac.from_preset("3", a.name, key_backup=True, authenticator=True)
        ac.apply_setup(a.data, want, yes=True, expect=ac.plan(None, want)["digest"])


# ---- moving a service arann deploys itself -------------------------------------------------------------------------------

def serving_now(run: Callable, project: str, name: str, entry: dict) -> str:
    """The version or revision of a service that has the traffic now, from Google; "" when it does not say."""
    detail = entry.get("detail") or {}
    service, end = str(detail.get("service") or name), ["--project", project, "--quiet"]
    if entry.get("where") == "appengine":
        rc, out = run(["gcloud", "app", "versions", "list", f"--service={service}", "--filter=traffic_split>0",
                       "--sort-by=~traffic_split", "--format=value(id)", *end])
        return ((out or "").split() or [""])[0] if rc == 0 else ""
    rc, out = run(["gcloud", "run", "services", "describe", service, "--region", str(detail.get("region") or ""), *end,
                   "--format=json(status.traffic)"])
    return (up.serving_revision(out) or "") if rc == 0 else ""


def way_back(a: Archive, row: Row, here: dict, now: Callable[[], dict]) -> dict:
    """{part: {to, entry}}: what ran before this update began. It is written down BEFORE anything moves, so an update that
    is cut off and tried again still knows it; by then Google only says what the first try already moved. An earlier note
    counts while each part's record is as it was then, or already this release's; else something else moved it since."""
    entries = ins.read(a.data)["services"]
    had = (a.records.of("moving", row.id) or {}).get("parts")
    if isinstance(had, dict) and set(had) == set(row.parts) and all(
            up.e_fields(entries[n]) == had[n]["entry"]
            or (entries[n].get("version"), entries[n].get("commit")) == (here["version"], here["commit"]) for n in had):
        return had
    parts = now()
    a.records.put("moving", row.id, {"parts": parts})
    return parts


@cl.dataclass
class EngineMover:
    """The index and the media server, with the same steps `arann upgrade` takes (`upgrade.Converge`): the new version
    gets no traffic until it answers, and a step that fails puts the traffic back before it reports."""

    run: Optional[Callable] = None
    fetch: Optional[Callable] = None
    sleep: Callable[[float], None] = time.sleep
    checkout: Callable[[], dict] = up.checkout

    def _ours(self, a: Archive, row: Row) -> dict:
        """The installed.json entries of this row, once each is known to be arann's to move."""
        entries, view = ins.read(a.data)["services"], system_view(a)
        for name in row.parts:
            if not entries.get(name):
                raise ChecklistError(f"there is no record of which {row.name} runs, so it was not touched")
            if view["ledger"] is None or name in view["local"] or name in view["ledger"]:
                raise ChecklistError(f"{row.name} is kept in a code book of this archive (or that cannot be told now), so it "
                                     f"moves with: arann upgrade {a.name} --apply --yes. Nothing moved")
        return {name: entries[name] for name in row.parts}

    def _converge(self, a: Archive, say) -> up.Converge:
        from . import cli
        here = self.checkout()
        if here.get("dirty"):
            raise ChecklistError("this Archivist has changes that are in no release, so it cannot update a service. "
                                 "Nothing moved")
        return up.Converge(m=a.manifest, here=here, run=self.run or ga.gcloud, fetch=self.fetch or ga._http_status, say=say,
                           sleep=self.sleep, gcp_spec=cli._gcp_spec(a.name))

    def update(self, a: Archive, row: Row, say) -> Optional[dict]:
        name, how = {"store-index": ("index", "appengine_index"), "media": ("media", "cloudrun_media")}[row.id]
        entry = self._ours(a, row)[name]
        c = self._converge(a, say)
        project = a.settings.project

        def serving() -> str:
            got = serving_now(c.run, project, name, entry)
            if not got:                                      # never written down as the way back: it would not be one
                raise ChecklistError(f"Google named no {row.name} version that has the traffic, so there would be no way "
                                     f"back. Nothing moved")
            return got
        was = way_back(a, row, c.here, lambda: {name: {"to": serving(), "entry": up.e_fields(entry)}})[name]
        try:
            getattr(c, how)(entry)
        except Exception as e:  # noqa: BLE001 — put the traffic back, then say why
            back = c.put_back()
            raise ChecklistError(f"{e}" + (f"; put back: {', '.join(back)}" if back else "")) from None
        to = c.moved[-1]["to"] if c.moved else serving()
        if to == was["to"]:                                  # nothing moved, now or by a try that was cut off
            return None
        return {"kind": entry["where"], "service": name, "project": project, "to": to, "back": was["to"],
                "region": (entry.get("detail") or {}).get("region") or a.settings.region, "entry": was["entry"]}

    def rollback(self, a: Archive, row: Row, back: dict, say) -> None:
        c = self._converge(a, say)
        c.moved = [dict(back)]
        said = "; ".join(c.put_back())
        if "COULD NOT PUT BACK" in said:
            raise ChecklistError(said)
        say(said or "it is back")


def _command(plan, item: str, *words: str) -> list:
    """The one command of a plan's item that starts with these words."""
    return next(list(argv) for it in plan.items if it.id == item for argv in it.argvs if argv[:len(words)] == words)


def way_changed(a: Archive) -> Optional[str]:
    """In words, when `directVpc` in the settings is not how this archive's services were connected. The change itself is not
    offered: what lets them reach the node was made once, at install, and an update makes no such rule."""
    from .gcptenant import CONNECTOR, SUBNET_RULE
    for j in reversed(a.journals()):
        for s in j.steps:
            if s.get("item") == "connector" and j.state(s["name"]) == "done":
                ran = {x for c in (j._step(s["name"]).get("evidence") or {}).get("commands") or [] for x in c.get("command") or []}
                if (SUBNET_RULE if a.settings.direct_vpc else CONNECTOR) in ran or not {SUBNET_RULE, CONNECTOR} & ran:
                    return None
                return ("spec.gcp.directVpc in arann.yaml was changed after this archive was installed, and that is only for a new "
                        f"archive. Set it back to {'false' if a.settings.direct_vpc else 'true'}. Nothing was run")
    return None


def _watcher_command(a: Archive) -> Optional[list]:
    """The command that put the running watcher on the node, as the newest install recorded it: names and a sha256."""
    for j in reversed(a.journals()):
        for s in j.steps:
            if s.get("item") == "watcher" and j.state(s["name"]) == "done":
                did = (j._step(s["name"]).get("evidence") or {}).get("commands") or [{}]
                return did[-1].get("command")
    return None


@cl.dataclass
class TenantMover(EngineMover):
    """The intake, and the processor with the watcher. Everything is built first. A Cloud Run service gets a new revision
    with no traffic, which must be ready (and the intake must answer on its own address) before the traffic moves; the
    watcher's step on the node puts its own previous version back (`nodewatcher`). When one part fails, the parts that
    moved before it are put back. Only a build, a deploy and the watcher's step run: a deploy names the secrets it reads
    and none is ever sent again."""

    def update(self, a: Archive, row: Row, say) -> Optional[dict]:
        if a.seams.services is None:
            raise ChecklistError(f"this version of the Archivist cannot update {row.name}")
        was, c = self._ours(a, row), self._converge(a, say)
        old = {}
        if "watcher" in was:
            old = {"command": (was["watcher"].get("detail") or {}).get("command") or _watcher_command(a)}
            if not old["command"]:
                raise ChecklistError("there is no record of which watcher runs, so there would be no way back. Nothing moved")
        plan = cl.row_plan(a.seams.services(a, c.run), row.id)       # the node's address as it is now
        engine = ga.Apply(plan, data=a.data, chain_root=a.data / "chain", ask=lambda _t: False, run=c.run, say=say,
                          fetch=c.fetch, sleep=self.sleep, chain_where="gcp")
        cloudrun = [n for n in row.parts if n != "watcher"]
        start = way_back(a, row, c.here, lambda: {
            n: {"to": old["command"] if n == "watcher" else self._serving(c, a, n), "entry": up.e_fields(was[n])} for n in row.parts})
        ready = {n: self._built(c, engine, n) for n in cloudrun}
        watcher = self._packed(c, engine) if "watcher" in was else None
        now = {}
        try:
            for name in cloudrun:
                now[name] = self._revision(c, a, engine, name, ready[name], was[name])
            if watcher:
                now["watcher"] = self._watcher(c, a, watcher, was["watcher"], say)
        except Exception as e:  # noqa: BLE001 — put the traffic back, then say why
            put = c.put_back()
            raise ChecklistError(f"{e}" + (f"; put back: {', '.join(put)}" if put else "")) from None
        return start if any(now[n] != start[n]["to"] for n in now) else None

    def rollback(self, a: Archive, row: Row, back: dict, say) -> None:
        lost = [n for n in row.parts if not (back.get(n) or {}).get("to")]
        if lost:
            raise ChecklistError(f"which {', '.join(lost)} ran before is not recorded, so nothing moved")
        c = self._converge(a, say)
        if "watcher" in row.parts:                           # it can refuse, so it goes first
            from . import nodewatcher
            did = nodewatcher.step(list(back["watcher"]["to"]), run=c.run, say=say)
            self._put(a, "watcher", back["watcher"]["entry"], command=did["command"])
        s = a.settings
        c.moved = [{"kind": "cloudrun", "service": n, "project": s.project, "region": s.region, "to": "",
                    "back": back[n]["to"], "entry": back[n]["entry"]} for n in row.parts if n != "watcher"]
        said = "; ".join(c.put_back())
        if "COULD NOT PUT BACK" in said:
            raise ChecklistError(said)
        say(said)

    # -- one part ----------------------------------------------------------------------------------------------------
    def _put(self, a: Archive, name: str, entry: dict, **detail) -> None:
        entry = up.e_fields(entry)
        ins.record(a.data, a.name, {name: {**entry, "detail": {**(entry.get("detail") or {}), **detail}}}, by="arann update")

    def _new(self, a: Archive, name: str, entry: dict, c: up.Converge, **detail) -> None:
        self._put(a, name, {**up.e_fields(entry), "version": c.here["version"], "commit": c.here["commit"]}, **detail)

    def _built(self, c: up.Converge, engine: ga.Apply, name: str) -> str:
        """The image of this release, built unless it already is. Its name comes from its content."""
        build = engine._resolve(_command(engine.plan, f"image-{name}", "gcloud", "builds", "submit"))
        image = build[build.index("--tag") + 1]
        if c.run(["gcloud", "artifacts", "docker", "images", "describe", image, "--project", engine.plan.settings.project,
                  "--quiet"])[0] != 0:
            c.say(f"building the new {name}")
            c._gcloud([*build, "--quiet"], f"{name} build")
        return image

    def _packed(self, c: up.Converge, engine: ga.Apply) -> list:
        """The watcher's step for this release, its bundle packed first when it is not yet."""
        wanted = _command(engine.plan, "watcher", "arann", "node-watcher")
        try:
            return engine._resolve(wanted)
        except ga.ApplyError:
            c.say("packing the new watcher")
            c._gcloud([*engine._resolve(_command(engine.plan, "image-watcher", "gcloud", "builds", "submit")), "--quiet"],
                      "watcher build")
        return engine._resolve(wanted)

    def _serving(self, c: up.Converge, a: Archive, name: str) -> str:
        got = serving_now(c.run, a.settings.project, name, {"detail": {"region": a.settings.region}})
        if not got:
            raise ChecklistError(f"Cloud Run named no {name} revision serving traffic, so there would be no way back")
        return got

    def _revision(self, c: up.Converge, a: Archive, engine: ga.Apply, name: str, image: str, entry: dict) -> str:
        """Move one Cloud Run service to `image`, unless it runs it already. Returns the revision that serves now."""
        s = engine.plan.settings
        at = ["--region", s.region, "--project", s.project, "--quiet"]
        serving = self._serving(c, a, name)
        runs = c._gcloud(["gcloud", "run", "revisions", "describe", serving, *at, "--format=value(spec.containers[0].image)"],
                         f"{name} serving image")
        if runs.splitlines()[-1:] == [image]:                 # moved already, perhaps by an update that was cut off
            self._new(a, name, entry, c, revision=serving)
            return serving
        tag = "u" + image.rsplit(":", 1)[1]
        deploy = engine._resolve(_command(engine.plan, name, "gcloud", "run", "deploy", name))
        c.say(f"starting the new {name}; the old one still serves")
        c._gcloud([*deploy, "--no-traffic", "--tag", tag, "--quiet"], f"{name} deploy")
        new = c._gcloud(["gcloud", "run", "services", "describe", name, *at,
                         "--format=value(status.latestCreatedRevisionName)"], f"{name} new revision")
        ready = c._gcloud(["gcloud", "run", "revisions", "describe", new, *at,
                           "--format=value(status.conditions[0].status)"], f"{name} revision status")
        if ready.splitlines()[-1:] != ["True"] or new == serving:
            raise ChecklistError(f"the new {name} ({new}) is not ready ({ready}); it got no traffic")
        if name == "intake":                                  # the one public service: ask it, on its own address
            traffic = c._gcloud(["gcloud", "run", "services", "describe", name, *at, "--format=json(status.traffic)"],
                                f"{name} traffic")
            c._check(_tag_url(traffic, tag) + "/version", f"the new {name}")
        c.moved.append({"kind": "cloudrun", "service": name, "project": s.project, "region": s.region, "to": new,
                        "back": serving, "entry": up.e_fields(entry)})
        c._gcloud(["gcloud", "run", "services", "update-traffic", name, f"--to-revisions={new}=100", *at], f"{name} traffic")
        self._new(a, name, entry, c, revision=new)
        return new

    def _watcher(self, c: up.Converge, a: Archive, command: list, entry: dict, say) -> list:
        from . import nodewatcher
        say("putting the new watcher on the chain node")
        did = nodewatcher.step(command, run=c.run, say=say)   # raises with the version before it running again
        self._new(a, "watcher", entry, c, command=did["command"])
        return did["command"]


def _tag_url(traffic: str, tag: str) -> str:
    """The address of one tagged revision, from `--format=json(status.traffic)`."""
    import json
    import re
    try:
        url = next(r["url"] for r in json.loads(traffic)["status"]["traffic"] if r.get("tag") == tag)
    except (ValueError, KeyError, TypeError, StopIteration):
        url = ""
    if not re.fullmatch(r"https://[a-z0-9-]+(\.[a-z0-9-]+)*\.run\.app", url):
        raise ChecklistError("Cloud Run did not say where the new version answers; it got no traffic")
    return url


class Code:
    """Moving the Archivist itself to a newer release first, because a service is updated from the code that runs."""

    def ahead(self, a: Archive) -> Optional[str]:
        """The newer signed release an update would go to, or None when this Archivist is already it."""
        new = a.latest()
        return new if new and up._newer(new, a.release.get("version") or "") else None

    def move(self, a: Archive, to: str) -> None:
        """`ops/update.py`, as `arann upgrade` runs it: to exactly this release, rolled back by itself if it fails."""
        plan = up.plan_for(a.manifest)
        rel = plan.release or {}
        if not (plan.code["moves"] and rel.get("signed") and up._same(str(rel.get("tag")), to)):
            raise ChecklistError(f"release {to} could not be checked again, so nothing moved. Look for updates once more")
        # `code_cmd` when this arann can also be a downloaded copy, which moves another way than a git checkout
        code_cmd = getattr(up, "code_cmd", None)
        argv = (code_cmd("apply", to=rel["tag"], **up.feed_args(a.manifest)) if code_cmd else
                up.update_cmd("--apply", "--yes", "--to", rel["tag"]))
        with up.upgrade_lock(a.data):
            moved = up._call(argv) == 0
        if not moved:
            raise ChecklistError("the Archivist itself could not be updated and stayed as it was; no service was touched")

    def again(self, argv: list) -> int:
        """The same command, run by the new code."""
        return up._call([sys.executable, "-m", "arann", *argv])


# ---- the commands ----------------------------------------------------------------------------------------------------------

def _one(rows: list, sid: str, action: str) -> dict:
    s = next((x for x in rows if x["id"] == sid), None)
    if s is None:
        raise ChecklistError(f"there is no service called {clean(sid, 40)!r} here. One of: {', '.join(x['id'] for x in rows)}")
    if action not in s["actions"] and action != s["retry"]:
        raise ChecklistError(f"{s['name']} has no {action} to do: it is {cl.WORDS[s['status']].lower()}")
    return s


def _row(sid: str) -> Row:
    return cl.UPGRADE_ROW if sid == cl.CHAIN_UPGRADE else cl.BY_ID[sid]


def install(r: Runner, sid: Optional[str], *, expect: Optional[str] = None) -> int:
    """`sid` None: every service still to install, in order, until one fails or needs the person."""
    if sid is not None and sid not in cl.BY_ID:
        raise ChecklistError(f"there is no service called {clean(sid, 40)!r}. One of: {', '.join(cl.BY_ID)}")
    with one_action(r.rec):
        r.a = r.open()                                      # as it is now that nothing else can change it
        rows = [cl.BY_ID[sid]] if sid else r.a.rows(ins.read(r.a.data)["services"])
        if sid is None and expect is not None and expect != r.a.agreed_all():
            raise ChecklistError("what this would install changed since it was shown to you, so nothing was started. Look at it "
                                 "again, then confirm")
        agreed = {row.id: r.a.agreed(row) for row in rows}  # what the person said yes to, before anything runs
        if sid is not None and expect is not None:
            if agreed[sid] is None:
                raise ChecklistError(f"{rows[0].name} has no plan to compare with --expect, so nothing was started")
            agreed[sid] = expect
        for row in rows:
            entries = ins.read(r.a.data)["services"]
            if sid is None and r.a.installed(row, r.a.done(), entries) and not r.rec.of("problems", row.id):
                continue
            code = r.install(row, agreed=agreed[row.id])
            if code != DONE:
                return code
        _auto_settled(r)
    return DONE


def _auto_settled(r: Runner) -> None:
    """The person finished what an update by itself did not: updates install by themselves again (`upgrade.auto_allowed`)."""
    check = up.read_check(r.a.data)
    if cl.auto_failed(check) and not r.code.ahead(r.a) and not cl.unsettled(cl.services(r.open())[0]):
        up._write(up.check_file(r.a.data), {k: v for k, v in check.items() if k != "last_auto"})


def update(r: Runner, sid: Optional[str], argv: list, *, to: Optional[str] = None, expect: Optional[str] = None) -> int:
    """`to`: the release the person was shown; `expect`: the plan of the chain upgrade they were shown. Another one, found
    since, is not what they said yes to."""
    with one_action(r.rec):
        r.a = r.open()
        if to is not None and sid != cl.CHAIN_UPGRADE and to != r.a.latest():
            raise ChecklistError(f"the newest release is {r.a.latest() or 'not known'} now, not {to}, so nothing was started. "
                                 "Look at the update again, then confirm")
        rows, _, _ = cl.services(r.a)
        if sid is None:                                     # the chain upgrade is never part of "all": it is for good
            r._not_paused()
            # and one that needs attention with an update to do: a failed one, or a silent one. Left out, "all" would
            # end well with it still on the old version
            ids = [s["id"] for s in rows if s["id"] != cl.CHAIN_UPGRADE and (
                s["status"] == "update_ready" or s["retry"] == "update" or "update" in s["actions"])]
        else:
            ids = [_one(rows, sid, "update")["id"]]
            if sid == cl.CHAIN_UPGRADE:
                return r.upgrade_chain(expect)
            if expect is not None:
                raise ChecklistError("--expect goes with the chain upgrade only; for a service use --to")
        new = r.code.ahead(r.a)
        if new and not ids:                                 # every service is there already: only the Archivist is behind
            with up.upgrade_lock(r.a.data):
                pass                                        # Locked: said as it is, before anything is fetched
            r.code.move(r.a, new)
            r.rec.say(f"The Archivist moved to {new}")
        elif new:
            row = _row(ids[0])

            def work(started: str) -> None:
                r.step(row, "update", f"Getting release {new} of the Archivist", 1, 2, started)
                r.code.move(r.a, new)
            r.outcome = f"The Archivist moved to {new}"      # no service has moved yet, so none is named
            try:
                code = r._act(row, "update", work)
            finally:
                r.outcome = None
            if code != DONE:
                return code
        else:
            for i in ids:
                code = r.update(_row(i))
                if code != DONE:
                    return code
            _auto_settled(r)
            return DONE
    return r.code.again(argv)                               # the lock is let go first: the new code takes it


def rollback(r: Runner, sid: str) -> int:
    with one_action(r.rec):
        r.a = r.open()
        rows, _, _ = cl.services(r.a)
        return r.rollback(_row(_one(rows, sid, "rollback")["id"]))


def auto_pause(r: Runner, verb: str, hours: Optional[int] = None) -> int:
    """`arann autopause <dep> on|off|wake`: the switch, on the person's word. Turning it on puts the keeper in place first
    where there is none."""
    said = {"on": "Turning on auto-pause", "off": "Turning off auto-pause", "wake": "Waking the archive"}[verb]
    with one_action(r.rec):
        r.a = r.open()
        r._not_paused()
        row = cl.BY_ID[cl.AUTO_PAUSE]
        if not autopause.there(r.a.data):
            if verb != "on":
                raise ChecklistError("this archive has no auto-pause: its chain node stays on. Nothing was changed")
            if not r.a.has_keeper:
                raise ChecklistError("this version of the Archivist does not carry auto-pause. Look for a newer one")
            behind = autopause.lacks(r.a, r.run)             # asked first: a keeper nobody can ask is no use
            if behind:
                raise ChecklistError(f"these services are from before auto-pause: {', '.join(behind)}. Update them first, then "
                                     "turn it on")
            code = r.install(row)
            if code != DONE:
                return code
        now = {"service": cl.AUTO_PAUSE, "verb": "update", "doing": said, "step": 1, "of": 1,
               "interrupts": "Nothing is interrupted.", "started_at": cl._iso_now()}
        r.rec.change(lambda b: _starts(b, now))
        try:
            node = autopause.node_of(r.a, run=r.run, say=r.say, sleep=r.sleep or time.sleep)
            if verb == "on":
                n = autopause.switch_on(r.a, r.run, hours)
                r.remember_switch(True, n)
                done = f"Auto-pause is on: the chain node sleeps after {n} hour{'' if n == 1 else 's'} without use"
            elif verb == "off":
                autopause.switch_off(node)
                r.remember_switch(False)
                done = "Auto-pause is off: the chain node stays on"
            else:
                node.stay("its owner woke it", autopause.hours_of(node.files.read(autopause.SETTINGS)))
                node.bring_up(sure=True)
                done = "The archive was woken"
            r.note_auto_pause()
        except autopause.AutoPauseError as e:
            r.note_auto_pause()
            r.rec.say(f"{said} did not work: {clean(e, 200)}", ok=False)
            raise ChecklistError(str(e)) from None
        finally:
            r.rec.change(lambda b: b.update(now=None))
        r.rec.say(done)
        r.say(done)
    return DONE


def _heard(r: Runner, row: Row, ok: bool, said: Optional[str]) -> None:
    """What a look means for the row: one that answers again has no such problem any more, one that does not has one. With
    no `said` a silence is not held against it yet."""
    had = r.rec.of("problems", row.id)
    if ok and row.id == "chain-node" and ((r.rec.read().get("copies") or {}).get("problem") or {}).get("code") == "chain-down":
        r.rec.change(lambda b: b["copies"].update(problem=None))      # a copy said the chain may be stopped: it answers
    if ok and had and (had.get("mend") or had.get("code") == "quiet" or (had.get("code"), had.get("verb")) == ("signin", "install")):
        r.rec.put("problems", row.id, None)
    elif not ok and not had and said is not None:
        r.rec.put("problems", row.id, {**cl.explain(row, "install", f"{cl.NOT_ANSWERING} ({said})", dep=r.name),
                                       "verb": "install", "at": cl._iso_now()})


def _reaches_google(r: Runner) -> bool:
    """Does this computer reach Google at all? Any answer counts. Asked only when a service did not answer."""
    try:
        r.fetch("https://oauth2.googleapis.com/")
        return True
    except Exception:  # noqa: BLE001 — no network, no name, no answer
        return False


def finish(r: Runner, step: str, state: str) -> int:
    """A step after the services, on the person's word: done, skipped, or to do again. The chain's source is filed for real:
    it is done once it is in the code book, and never only said to be."""
    if step not in {x["id"] for x in cl.finish(r.a)} or state not in cl.FINISH_STATES:
        raise ChecklistError("there is no such step here")
    if (step, state) == (cl.SOURCE, "done"):
        r._not_paused()
        with one_action(r.rec), up.upgrade_lock(r.a.data):
            try:
                with r._awake("your chain's source is being filed"):
                    r.seams.records.file_source(r.a, r.say)
            except Exception as e:
                r.rec.say(f"Your chain's source code was not filed: {clean(e, 200)}", ok=False)
                raise ChecklistError(clean(e, 600)) from None
            r.rec.change(lambda b: b.update(facts={**b["facts"], "chain_filed": {**b["facts"]["chain_filed"], "source": True}}))
            r.rec.say("Your chain's source code is in its code book")
        return DONE
    with one_action(r.rec):                                   # the record is written only by whoever holds the archive's lock
        r.rec.change(lambda b: b.update(facts={**(b["facts"] or {}), "finish": {
            **((b["facts"] or {}).get("finish") or {}), step: state}}))
    return DONE


def look_all(r: Runner) -> None:
    """`arann checklist <dep> --check`: ask each installed service, and record what it said. A read of Google only.

    The page runs it by itself while it is open, so it never stands in the way and never blames a service for something
    else. It holds the archive's lock only while it writes, never while it asks, and stops when anything else was done to the
    archive meanwhile. A silence is asked about twice, and is no service's fault while this computer cannot reach Google, or
    while Google wants a new sign-in (said once, on the project). A paused archive is not asked at all."""
    from . import gcppause
    before = r.rec.read()
    if cl.held(r.rec.lock):
        raise Busy("something is being done to this archive now, so it was not checked")
    if gcppause.state(r.a.data):
        return
    entries, done = ins.read(r.a.data)["services"], r.a.done()
    seen = None
    if autopause.there(r.a.data):
        with one_action(r.rec):
            if r.rec.read() != before:
                raise Busy("something else was done to this archive meanwhile, so the check stopped")
            seen = r.note_auto_pause() or (before["facts"] or {}).get(autopause.FACT)
            before = r.rec.read()
    resting = bool(seen and seen["on"] and seen["phase"] in (*autopause.ASLEEP, "waking"))

    def ask(row: Row) -> "tuple[bool, str]":
        if resting and row.id in ("chain-node", "processor-watcher"):      # off, and that is as it should be: never started from here
            return True, f"the chain node sleeps while nobody uses it: {autopause.words(seen)}"
        try:
            return r.ask(row)
        except FileNotFoundError:
            raise ChecklistError("the check needs Google's gcloud program, and it was not found, so nothing was checked") from None
        except (Exception, SystemExit) as e:  # noqa: BLE001 — not answering is the answer
            return False, clean(e, 200) or type(e).__name__
    for row in r.a.rows(entries):
        if not (r.a.can_look(row) and r.a.installed(row, done, entries)):
            continue
        ok, said = ask(row)
        if not ok and not gcpplace.signin_hint(said):
            (r.sleep or time.sleep)(LOOK_WAIT)
            ok, said = ask(row)
        if not ok and row.id != cl.ROOM and not _reaches_google(r):
            raise ChecklistError("Google could not be reached from this computer, so the check stopped. Is it online?")
        expired = not ok and gcpplace.signin_hint(said)
        with one_action(r.rec):
            if r.rec.read() != before or gcppause.state(r.a.data):
                raise Busy("something else was done to this archive meanwhile, so the check stopped")
            if not expired:
                r.heard(row, ok, said)
            _heard(r, cl.BY_ID["google-project"] if expired else row, ok, said)
            before = r.rec.read()
        if expired:
            raise ChecklistError(f"Google asks you to sign in again, so the check stopped: {cl.SIGN_IN}")
        if row.id == cl.ROOM and ok:
            _ticks(r)


def _ticks(r: Runner) -> None:
    """The steps after the services that the Reading Room on this computer saw done, kept for the page. A tick stays: a room
    that is off or was replaced takes none back."""
    def add(b: dict) -> None:
        facts = b["facts"] or {}
        b["facts"] = {**facts, "finish_seen": sorted(new | set(facts.get("finish_seen") or []))}
    try:
        new = {i for i in r.seams.room.seen(r.a) if i in cl.FINISH and i != cl.SOURCE}
        if new - set((r.rec.read()["facts"] or {}).get("finish_seen") or []):
            with one_action(r.rec):
                r.rec.change(add)
    except Exception:  # noqa: BLE001 — a tick is a kindness, never a reason for the check to fail: the next one adds it
        return


# ---- the one conversation: where the key backup goes ---------------------------------------------------------------------------

def as_typed(text: str) -> str:
    """A folder as a person gives it: typed, in quotes, or dragged from Finder, which puts a backslash before each space."""
    text = text.strip()
    with contextlib.suppress(ValueError):
        parts = shlex.split(text)
        if len(parts) == 1:
            return parts[0]
    return text


def _hdiutil(argv: list, run) -> bool:
    try:
        return run(["hdiutil", *argv]).returncode == 0      # macOS asks for the password itself; it never passes through here
    except OSError:
        return False


def _open_box(image: Path, volume: Path, *, say: Callable[[str], None], run, is_open: Callable) -> bool:
    if is_open(image, volume):
        return True
    if volume.exists():
        say(f"Another disk called {volume.name} is attached. Eject it, then run this again.")
        return False
    if not _hdiutil(["attach", str(image)], run):
        say("The locked box was not opened, so nothing was copied. Run this again to try once more. If its password is lost, "
            f"nobody can open it: rename {image.name} in Finder, run this again, and a new box is made.")
        return False
    if not is_open(image, volume):
        say(f"The locked box opened, but under another name than {volume.name}. Rename it back in Finder, then run this again.")
        return False
    return True


def locked_box(name: str, folder: str, *, data: Path, ask: Callable[[str], str], say: Callable[[str], None], run=subprocess.run,
               volumes: Path = Path("/Volumes"), mac: bool = sys.platform == "darwin", encrypted=None, apart=None,
               is_open: Callable = cl.bk.box_open) -> Optional[str]:
    """The folder the backup goes to, or None when there is none yet. On a Mac, a folder on a disk that is not encrypted (most
    USB disks) is offered a locked box: an encrypted disk image in that folder, whose password macOS itself asks for. Whether
    the opened box may be the target is still `backup target`'s to say; what it would refuse anyway is refused before the
    person chooses a password."""
    at = Path(os.path.abspath(os.path.expanduser(folder)))
    if not mac or not at.is_dir() or (encrypted or cl.bk.os_probe)(at.resolve())[0]:
        return folder
    if cl.bk.icloud_synced(at) or cl.bk.icloud_synced(at.resolve()):
        return folder                                       # `backup target` refuses it, and says why
    try:
        (apart or cl.bk.apart)(at, at.resolve(), data=data)
    except cl.bk.BackupError as e:
        say(str(e))
        return None
    image, volume = at.resolve() / f"{name}-keys.sparseimage", volumes / f"{name}-keys"
    if not image.exists():
        if ask("That disk is not encrypted. A locked box can be made on it: one file, opened with a password you choose now. "
               "Write the password down with your 24 words; nobody can recover it. Make it? (yes/no) "
               ).strip().lower() not in ("y", "yes"):
            say("Your keys need an encrypted disk. Use another one, or make this one encrypted in Disk Utility.")
            return None
        if not _hdiutil(["create", "-size", "1g", "-type", "SPARSE", "-fs", "APFS", "-encryption", "AES-256", "-volname",
                         volume.name, str(image.with_suffix(""))], run):
            say("The locked box was not made, so nothing was copied.")
            return None
        say("The locked box is made. Type the same password once more to open it.")
    if not _open_box(image, volume, say=say, run=run, is_open=is_open):
        return None
    cl.bk.note_box(data, image, volume)
    return str(volume)


def reopen_box(data: Path, *, ask: Callable[[str], str], say: Callable[[str], None], run=subprocess.run,
               is_open: Callable = cl.bk.box_open) -> bool:
    """Before every later copy: the box the target is in, opened again. True when there is none to open."""
    box = cl.bk.read_box(data)
    if box is None:
        return True
    image, volume = Path(box["image"]), Path(box["volume"])
    if not image.is_file():
        folder = as_typed(ask(f"Attach the disk your locked box is on. If it is already attached, name the folder that holds "
                              f"{image.name}: "))
        if folder:
            image = Path(os.path.abspath(os.path.expanduser(folder))) / image.name
        if not image.is_file():
            say(f"{image.name} was not found, so nothing was copied. Attach its disk and run this again.")
            return False
    if not _open_box(image, volume, say=say, run=run, is_open=is_open):
        return False
    cl.bk.note_box(data, image, volume)
    return True


def guide_backup(r: Runner, *, ask: Callable[[str], str], arann: Callable[[list], int], box=locked_box, reopen=reopen_box,
                 run=subprocess.run) -> int:
    """`arann install <dep> keys-backup` in the person's terminal. It asks for a folder and for a yes, never for words."""
    a = r.a
    if not (a.data / "chain" / "spec.raw.json").exists():
        turn = cl._keys_turn(a)
        r.say(f"{turn['why']}\nRun this first, in this terminal:\n  $ {turn['command']}")
        return YOUR_TURN
    if not cl._one_key(a):
        raise ChecklistError("this archive's chain was made with a sudo key of its own, and a cloud archive uses one key for "
                             f"both. Nothing was changed. Start its keys over with: arann chain init {a.name} --one-key --new")
    another = cl.bk.read_target(a.data) is None
    if not another and not reopen(a.data, ask=ask, say=r.say):
        another = ask("Is that disk or its password gone? Your keys are still on this computer, so they can be copied to another "
                      "disk instead. Use another one? (yes/no) ").strip().lower() in ("y", "yes")
        if not another:
            return FAILED
    if another:
        given = as_typed(ask("A folder on a disk of yours that you keep elsewhere (for example a USB disk): "))
        folder = box(a.name, given, data=a.data, ask=ask, say=r.say) if given else None
        if not folder or arann(["backup", a.name, "target", folder]) != 0:
            if folder and folder != given and _hdiutil(["detach", folder], run):       # a box that may not be the target
                r.say("The locked box was closed again. Nothing was copied to it.")
            r.say("No folder was set, so nothing was copied. Run this again when the right disk is attached.")
            return FAILED
    if arann(["backup", a.name, "now"]) != 0:
        r.say("The copy was not made (the reason is above). Nothing is lost; run this again.")
        return FAILED
    held = cl.bk.read_box(a.data)
    away = f"\nBefore you unplug the disk, eject {Path(held['volume']).name} in Finder, then the disk itself." if held else ""
    if not (r.rec.read()["facts"] or {}).get("backup_said"):
        if ask("Are your 24 words written on paper, and can you unlock that disk without this computer? (yes/no) ") \
                .strip().lower() not in ("y", "yes"):
            r.say("Do that first, then run this again. The copy that was just made stays." + away)
            return YOUR_TURN
    with one_action(r.rec):
        r.rec.change(lambda b: b.update(facts={**(b["facts"] or {}), "backup_said": cl._iso_now()}))
        r.rec.say("Your archive's keys are copied to your encrypted disk")
    r.say("Done. Go back to the page, or carry on with: arann install " + a.name + " --all --yes" + away)
    return DONE


# ---- a new archive --------------------------------------------------------------------------------------------------------------

def new(name: str, project: str, region: str, *, root: Path) -> Path:
    """Write the settings of a new cloud archive on this computer. Nothing is made in Google Cloud, and Google is not
    asked anything: the project is looked at when its first service is installed. Returns the file it wrote."""
    import re
    from importlib import resources

    from . import cli, ports
    from .launch import LaunchError, capability_key
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,40}", name or ""):
        raise ChecklistError("the name is small letters, numbers and dashes, starts with a letter, and has at most 41 characters")
    if not re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]", project or ""):
        raise ChecklistError("the project ID is 6 to 30 small letters, numbers and dashes, and starts with a letter. It is on the "
                             "front page of the Google Cloud console")
    if not re.fullmatch(r"[a-z]+-[a-z]+[0-9]{1,2}", region or ""):
        raise ChecklistError("the region is a Google Cloud region, such as asia-southeast1")
    if (root / name).exists() and any((root / name).iterdir()):
        raise ChecklistError(f"there is already a deployment called {name} on this computer. Choose another name")
    try:
        cl.gr.names(name, cl.gr.GcpSettings(project=project, region=region))       # the names Google must accept
    except cl.gr.RenderError as e:
        raise ChecklistError(str(e)) from None
    for other in cl._names(root):
        spec = None
        with contextlib.suppress(Exception, SystemExit):    # one that cannot be read does not stop a new one
            spec = cli._gcp_spec(other)
        if (spec or {}).get("project") == project:
            raise ChecklistError(f"{other} already uses that Google project, and an archive needs a project of its own")
    text = resources.files("arann").joinpath("local.yaml").read_text()
    head, sep, rest = text.partition("\nspec:\n")
    if not sep or "\n  target: local\n" not in f"\n{rest}":
        raise ChecklistError("this Archivist's template is not one this command knows")
    rest = f"\n{rest}".replace("\n  target: local\n", "\n  target: gcp\n", 1)[1:]
    rest = rest.replace("\n      where: local\n", "\n      where: gcp\n")
    try:
        offset = ports.allocate(root, name)
    except ports.PortError as e:
        raise ChecklistError(str(e)) from None
    dest = root / name / "arann" / "arann.yaml"
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(f"{head}{sep}  # made by `arann new`: everything runs in this Google Cloud project, nothing here.\n"
                        f"  gcp:\n    project: {project}\n    region: {region}\n  portOffset: {offset}\n{rest}")
        Archive.open(name, Seams())                         # read back, and its plan rendered, before it counts
        capability_key(dest.parent)
    except (ChecklistError, LaunchError, OSError) as e:
        dest.unlink(missing_ok=True)
        ports.release(root, name)
        for d in (dest.parent, dest.parent.parent):
            with contextlib.suppress(OSError):
                d.rmdir()                                   # only when empty
        raise ChecklistError(f"the archive was not set up: {e}") from None
    cl.Records(dest.parent).say(f"{name} was set up on this computer, for the Google project {project}")
    return dest

