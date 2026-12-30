"""The one list of services a self-hosted archive installs in Google Cloud, and what each one's state is.

`ROWS` is that list, in install order. The terminal (`arann checklist`, `arann install`), the local Archivist page and
the tests read it; nothing else keeps a list of its own. A row names the plan items it covers (`gcprender`'s before
founding, `gcptenant`'s after it), so its cost, what it makes and whether it can be undone come from the plan, never
from a second table. The JSON the page reads is described field by field in `checklistformat.py`.

READING IS READ-ONLY. `Archive.open`, `checklist` and `home` write nothing, call nobody and ask Google nothing: a
status comes from what arann recorded when it acted (the apply journal, the placement, the founding record, the backup
record, installed.json, and `<data>/checklist/` below). What is not recorded is not claimed.

`<data>/checklist/record.json` holds what an action found: what is running now, the last problem of each service, the
last live check of each, and how to put an update back. `activity.jsonl` says in plain words what happened, newest
last, trimmed to `KEEP_ACTIVITY` lines. Both pass arann's key scan before they are written. `run.lock` is held for the
whole of an action (`checklistrun.py`), so a reader can tell a run in progress from one that was cut off.

WHAT THIS ARANN DOES NOT DO ITSELF is behind `Seams`: the services after founding, the node build, the cloud kit
(relay, toolbox, session, console), the update of each service, and the chain upgrade. A seam that is missing makes
its row say so; it is never pretended.
"""
from __future__ import annotations

import configparser
import contextlib
import dataclasses
import hashlib
import importlib.util
import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional, Protocol

from . import autopause, backup as bk
from . import chain, custody, gcpdoctor, gcpplace, gcprender as gr, gcptenant, installed as ins, journal as jr, keyscan
from . import upgrade as up
from .checklistformat import ARCHIVE, AUTO_PAUSE, CHAIN_UPGRADE, CHECKLIST, HOME, MAX_ACTIVITY, MAX_COMMAND
from .found import Places, needs_directory, needs_runtime, seat_complete
from .gcpapply import DIRECTION, agreement
from .gcprender import KEEPER_SA

NOTHING_LOST = "Nothing is lost."
TO_BE_RESUMED = "the archive to be resumed"                    # what a service that is not installed waits for while it is paused
NOT_ANSWERING = "it does not answer as it should yet"
SINCE_YOU_SAID_YES = "has changed since you confirmed it"
SIGN_IN = "gcloud auth login --update-adc"
CHAIN_RECORDS = "chain-records"
SAVE_TEST = "save-test"
ROOM = "reading-room"
#: what is left for the person once every service runs: each is done or skipped, on their word. The source is optional
#: and its own word: it is done when it was filed (chainrecords.Records.file_source)
SOURCE = "chain-source"
FINISH = ("first-file", "namespace", "another-computer", "invite-person", SOURCE)
FINISH_STATES = ("to_do", "done", "skipped")
KEYSTORE = "secret-node-keystore"            # needs the recovery words at a hidden prompt: never run by the page
KEEP_ACTIVITY = 200
MAX_TEXT, MAX_LINES = 300, 60


class ChecklistError(RuntimeError):
    """The checklist cannot answer; the message says why in plain words."""


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def clean(text: Any, n: int = MAX_TEXT) -> str:
    """One plain line: control and direction-changing characters become spaces, and it is cut at `n`."""
    s = re.sub("[\u0000-\u001f\u007f-\u009f\u200b-\u200f\u2028-\u202e\u2066-\u2069]+", " ", str(text))
    s = re.sub(r" {2,}", " ", s).strip()
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


# ---- the table ------------------------------------------------------------------------------------------------------

Look = Callable[["Archive", Callable, Callable], "tuple[bool, str]"]


@dataclass(frozen=True)
class Row:
    id: str
    name: str
    what: str
    items: tuple = ()                        # the plan items it covers, in the order they run
    after: tuple = ()                        # the rows that must be installed first
    parts: tuple = ()                        # its entries in installed.json, which say what version it runs
    kit: bool = False                        # (part of) it is installed by the cloud kit, through `Seams.kit`
    look: Optional[Look] = None              # the live check: one read of Google or of its health address
    updated: str = ""                        # how a new version reaches it


WATCHER_UNIT = "mnem-index-push"
UNIT_STATES = ("active", "inactive", "failed", "activating", "deactivating", "reloading", "unknown")


def _gcloud_says(argv: Callable[["Archive"], list], want: str, what: str) -> Look:
    def look(a: "Archive", run, fetch):
        rc, out = run(["gcloud", *argv(a), "--project", a.settings.project, "--quiet"])
        got = clean((out or "").strip().splitlines()[-1] if (out or "").strip() else "no answer")
        if rc != 0 and gcpplace.signin_hint(out):            # said whole: the last line alone may not name it
            return False, "Google did not say, because its sign-in has expired (gcloud auth login)"
        return (rc == 0 and got == want), f"Google says {what} is {got}"
    return look


def _node_and_copies(a: "Archive", run, fetch):
    """The machine runs, and its chain disk is copied every day (an archive made before that was does without, silently)."""
    n = gr.names(a.name, a.settings)
    ok, said = _gcloud_says(lambda a: ["compute", "instances", "describe", n["node"], "--zone", a.settings.node_zone,
                                       "--format=value(status)"], "RUNNING", "the machine")(a, run, fetch)
    if not ok:
        return ok, said
    rc, out = run(["gcloud", "compute", "disks", "describe", n["chain_disk"], "--zone", a.settings.node_zone, "--project",
                   a.settings.project, "--format=value(resourcePolicies)", "--quiet"])
    if rc != 0:
        return False, "Google did not say whether the chain's disk is copied every day"
    if not re.search(re.escape(gr.snapshot_policy(a.name)) + r"(?![\w-])", out or ""):
        return False, "the chain's disk is not copied every day yet: " + TRY_MAKES + " the copies (about US$1 a month)"
    return True, f"{said}, and its disk is copied every day"


def _run_ready(service: str) -> Look:
    return _gcloud_says(lambda a: ["run", "services", "describe", service, "--region", a.settings.region,
                                   "--format=value(status.conditions[0].status)"], "True", f"{service} (ready)")


def _intake_and_door(a: "Archive", run, fetch):
    """The intake, and the public address of the media server, which is opened with it."""
    ok, said = _run_ready("intake")(a, run, fetch)
    if not ok:
        return ok, said
    rc, out = run(["gcloud", "run", "services", "get-iam-policy", "media", "--region", a.settings.region, "--project",
                   a.settings.project, "--format=json", "--quiet"])
    try:
        rows = json.loads(out)["bindings"] if rc == 0 else []
        is_open = any(b.get("role") == "roles/run.invoker" and "allUsers" in b.get("members", []) and not b.get("condition")
                      for b in rows)
    except (ValueError, KeyError, TypeError, AttributeError):
        is_open = False
    return is_open, said if is_open else ("the people you let in cannot reach your files: Google does not say that the media "
                                          "server has a public address")


def _processor_and_watcher(a: "Archive", run, fetch):
    """Both halves, and what each is for: the job that wakes the processor, and the watcher's reports reaching the index."""
    ok, said = _run_ready("processor")(a, run, fetch)
    if not ok:
        return ok, said
    rc, out = run(["gcloud", "compute", "ssh", gr.names(a.name, a.settings)["node"], "--zone", a.settings.node_zone,
                   "--project", a.settings.project, "--tunnel-through-iap", "--quiet", "--command",
                   f"systemctl is-active {WATCHER_UNIT} || true"])
    state = next((x.strip() for x in reversed((out or "").splitlines()) if x.strip() in UNIT_STATES), "no answer")
    if rc != 0 or state != "active":
        return False, f"{said}; the watcher on the chain node is {state}. {TRY_STARTS} it"
    rc, out = run(["gcloud", "scheduler", "jobs", "describe", f"arann-{a.name}-processor", "--location", a.settings.region,
                   "--project", a.settings.project, "--format=value(state)", "--quiet"])
    job = ((out or "").strip().splitlines() or ["no answer"])[-1]
    if rc != 0 or job != "ENABLED":
        return False, f"{WAKER} every minute is not running (Google says {clean(job, 60)}). {TRY_STARTS} it"
    try:
        got = a.seams.reports(_index_url(a) + "/acl/status")
        heard, why = got.get("ok") is True, clean(str(got.get("reason")), 80)
    except Exception as e:  # noqa: BLE001 — no answer is an answer
        heard, why = False, type(e).__name__
    if not heard:
        return False, f"the watcher runs, but the index is not getting its reports ({why})"
    try:                                             # it takes a report in one step and files it in another
        got = a.seams.reports(_index_url(a) + "/projection/status")
        filed, why = got.get("ok") is True, clean(str(got.get("reason")), 120)
    except Exception as e:  # noqa: BLE001
        if getattr(e, "code", None) != 404:
            return False, f"the index did not say whether it files what the watcher reports ({type(e).__name__})"
        return True, f"{said}; the watcher runs, and its reports reach the index (an older index does not say whether it files them)"
    return filed, (f"{said}; the watcher runs, and the index files what it reports" if filed else
                   f"the watcher's reports reach the index, but it {NOT_FILED} ({why}). {TRY_STARTS} them over")


def reports(url: str) -> dict:                       # pragma: no cover - the real thing
    """What a status address of the index says. It always answers 200, so its words are the check."""
    import urllib.request
    with urllib.request.urlopen(url, timeout=20) as r:
        return json.loads(r.read(65536))


#: how many lists Google must have built for each kind of record (services/index/deploy/index.yaml, and the session's in the kit)
INDEXES = {"ArchivistPath": 11, "ChainAction": 3}
BUILDING = "Google is still building"                # takes minutes, and only time helps: asked about for longer than a fault
BUILT_LOOKS = 60
INCOMPLETE = "is not complete yet"                    # an installed service that runs and lacks something: the page's sheet looks for it
TRY_MAKES, TRY_STARTS = "Try again makes", "Try again starts"       # said by a check that found something `checklistrun._mend` can put right
NOT_FILED = "does not file them"
NO_UPLOADS = "nobody can add files yet"
WAKER = "the job that wakes the processor"


def indexes_built(a: "Archive", run, kind: str) -> "tuple[bool, str]":
    """Has Google built the lists that the service's questions need? A service is up without them, and then fails the people
    who ask: a console that could not list its requests kept Approve off."""
    rc, out = run(["gcloud", "datastore", "indexes", "list", "--project", a.settings.project, "--format=json(kind,state)",
                   "--quiet"])
    try:
        states = [r["state"] for r in json.loads(out) if r["kind"] == kind] if rc == 0 else None
    except (ValueError, KeyError, TypeError):
        states = None
    if states is None:
        return False, "Google did not say whether the database's indexes are ready"
    ready = states.count("READY")
    if ready >= INDEXES[kind]:
        return True, "its database indexes are ready"
    if len(states) < INDEXES[kind]:
        return False, f"{INDEXES[kind] - len(states)} of its {INDEXES[kind]} database indexes are missing: {TRY_MAKES} them"
    return False, f"{BUILDING} its database indexes ({ready} of {INDEXES[kind]} ready)"


def _index_url(a: "Archive") -> str:
    return (a.placement or {}).get("index_url") or f"https://index-dot-{a.settings.project}.appspot.com"


def _index_answers(a: "Archive", run, fetch):
    url = _index_url(a) + "/health"
    try:
        got = fetch(url)
    except Exception as e:  # noqa: BLE001 — no answer is an answer
        got = type(e).__name__
    if got != 200:
        return False, f"{url} answered {got}"
    may = gcpdoctor.index_may_store(a.name, a.settings, run)
    if not may:
        return False, ("Google did not say whether people can add files" if may is None else
                       f"{NO_UPLOADS}, because the index may only read your storage. {TRY_MAKES} that right")
    built, said = indexes_built(a, run, "ArchivistPath")
    return built, f"{url} answered 200, and {said}" if built else said


ROWS = (
    Row("google-project", "Google project", "The Google Cloud project your archive lives in, prepared for it.",
        items=("apis", "default-accounts", "sa-node", "sa-index", "sa-media", "sa-build"),
        look=_gcloud_says(lambda a: ["projects", "describe", a.settings.project, "--format=value(lifecycleState)"],
                          "ACTIVE", "the project"),
        updated="nothing to update"),
    Row("keys-backup", "Keys and backup", "Your recovery words, on paper, and an encrypted copy of your archive's keys.",
        after=("google-project",), updated="nothing to update; back up again when arann says the copy is old"),
    Row("chain-node", "Chain node", "Keeps the permanent record.",
        items=("artifacts", gr.EXPORTS_ITEM, "network", "firewall", KEYSTORE, "node", gr.SNAPSHOTS_ITEM), after=("google-project", "keys-backup"),
        parts=("chain",),
        look=_node_and_copies,
        updated="by its own chain upgrade, which cannot be undone"),
    Row("store-index", "Storage and index", "Keeps your encrypted files, and the list that finds them.",
        items=("bucket", "index-signer", gr.INDEX_STORES_ITEM, "datastore", "secret-capability-key", "appengine", "appengine-account",
               "appengine-build", "appengine-default", gr.INDEX_QUEUE_ITEM, "index"),
        after=("chain-node",), parts=("index",), look=_index_answers,
        updated="a new App Engine version, checked before it gets any traffic"),
    Row("media", "Media server", "Hands your files to the people you let in.", items=("registry", "media"),
        after=("store-index",), parts=("media",), look=_run_ready("media"),
        updated="a new Cloud Run revision, ready before it gets any traffic"),
    Row("founding", "Founding", "Writes your archive's first records on its own chain, signed by you.",
        after=("media",), updated="nothing to update; it happens once"),
    Row("intake", "Intake", "Where people ask to join.",
        items=("services-apis", "services-accounts", "media-public", "custody-intake-custodian-token", "image-intake",
               "intake"),
        after=("founding",), parts=("intake",), look=_intake_and_door,
        updated="a new Cloud Run revision, ready before it gets any traffic"),
    Row("relay", "Relay", "Carries signed requests to your chain, which has no public address.", items=("connector",),
        after=("intake",), parts=("selfhost-relay",), kit=True, updated="by the cloud kit"),
    Row("processor-watcher", "Processor and watcher",
        "Answers the requests your rules allow, and keeps the index up to date.",
        items=("custody-session-runtime-key", "custody-book-keyring", "image-processor", "processor", "image-watcher",
               "watcher"),
        after=("relay",), parts=("processor", "watcher"), look=_processor_and_watcher,
        updated="a new Cloud Run revision, and the watcher's new package on the chain node"),
    Row("toolbox-session", "Toolbox and session", "Does what you approve in the console, with your archive's own key.",
        items=("custody-custodian-key", "custody-custodian-pq-words", "custody-custodian-pq-native-since"),
        after=("processor-watcher",), parts=("selfhost-toolbox", "custodian-session"), kit=True,
        updated="by the cloud kit"),
    Row(AUTO_PAUSE, "Auto-pause", "Lets the chain node sleep while nobody uses your archive, so that it costs less. You can also keep it on all the time.",
        after=("toolbox-session",), parts=(KEEPER_SA,), kit=True, updated="by the cloud kit"),
    Row("console", "Console", "The website where you run your archive.", after=("toolbox-session",),
        parts=("auth", "console"), kit=True, updated="by the cloud kit"),
    Row("chain-records", "Chain records", "Your chain's genesis and spec files, kept in your archive's own books.",
        after=("console",), updated="nothing to update; a chain upgrade files its own records"),
    Row(SAVE_TEST, "Save test", "Saves a small file the way people will, and reads it back.", after=("chain-records",),
        updated="done again by itself whenever a service it goes through is updated"),
    Row("reading-room", "Reading Room", "Where you read your archive and add to it, on this computer.",
        after=(SAVE_TEST,), look=lambda a, run, fetch: a.seams.room.look(a), updated="by itself, when you say so in it"),
)
BY_ID = {r.id: r for r in ROWS}
#: items that came later than some archives (the row's own update makes them, or one more apply): a row is not "not
#: installed" for want of one
BY_UPDATE = {gr.INDEX_QUEUE_ITEM, gr.INDEX_STORES_ITEM, gr.EXPORTS_ITEM, gr.SNAPSHOTS_ITEM}
BASE = ("google-project", "keys-backup", "chain-node", "store-index", "media")      # everything before founding
UPGRADE_ROW = Row(CHAIN_UPGRADE, "Chain upgrade", "Moves your chain to a new version of its rules.",
                  after=("chain-node",), updated="once, for good")


def row_of(item_id: str) -> Optional[Row]:
    return next((r for r in ROWS if item_id in r.items), None)


def row_plan(plan: gr.GcpPlan, row_id: str) -> gr.GcpPlan:
    """The items of one row, as a plan of their own: what `arann install` and `arann apply --only` run. The apply's
    agreement then covers exactly what the person was shown for that row, and nothing after it."""
    row = BY_ID.get(row_id)
    if row is None:
        raise ChecklistError(f"there is no service called {clean(row_id, 40)!r}")
    by = {it.id: it for it in plan.items}
    lost = [i for i in by if row_of(i) is None]
    if lost:
        raise ChecklistError(f"the plan has {', '.join(lost)}, which no service of the list covers")
    items = [by[i] for i in row.items if i in by]
    if not items:
        raise ChecklistError(f"{row.name} has nothing of its own to install in this plan")
    return dataclasses.replace(plan, items=items, row=row.id, notes=[])


def fingerprint(plan: gr.GcpPlan) -> str:
    """What `--expect` compares: the commands of a row, the project and the region. A reworded title does not count."""
    return jr.fingerprint(agreement(plan))[:16]


def shown(plan: gr.GcpPlan) -> str:
    """What the person saw of a plan whose commands were not final yet: what each item makes, its cost, its undo."""
    return "shown-" + jr.fingerprint([[i.id, i.creates, i.monthly_usd, i.reversible] for i in plan.items])[:16]


def consent(plan: Optional[gr.GcpPlan], final: bool, kit: Optional[dict] = None) -> Optional[str]:
    """What a yes to a row is held to: its commands when they are final, else what the person is shown; and, for a row
    the cloud kit installs, what the kit says it makes. None: there is nothing to compare."""
    base = None if plan is None else fingerprint(plan) if final else shown(plan)
    if kit is None:
        return base
    return ("shown-" if (base or "").startswith("shown-") else "") + jr.fingerprint([base, kit])[:16]


# ---- what other parts supply ----------------------------------------------------------------------------------------

class Mover(Protocol):
    """Moves one installed service to the version of this Archivist, and back. Neither may prompt, print a secret, or
    write the checklist's records; both raise with a plain sentence when nothing moved or it was put back."""

    def update(self, a: "Archive", row: Row, say: Callable[[str], None]) -> Optional[dict]:
        """Move it, check it, record it in installed.json. Returns what `rollback` needs (names only), {} when there is
        no way back, or None when nothing had to move (the way back from the update before then stays)."""

    def rollback(self, a: "Archive", row: Row, back: dict, say: Callable[[str], None]) -> None:
        """Undo the last update with what it returned, and record what runs now in installed.json."""


class Kit(Mover, Protocol):
    """The cloud kit (mnem-cloud `ops/selfhost/deploy.py`): the relay, the toolbox and session, and the console."""

    def describe(self, a: "Archive", row: Row) -> dict:
        """{"makes": [lines], "monthly_usd": number or None}. Quick: no network, no write."""

    def install(self, a: "Archive", row: Row, say: Callable[[str], None]) -> dict:
        """Install this row's part, safe to run again after an interruption. Returns the installed.json entries
        ({name: {where, source, version, commit, detail}}) for every name in `row.parts`."""

    def check(self, a: "Archive", row: Row) -> "tuple[bool, str]":
        """One live read: does it answer? (whether, what it said)"""


@dataclass
class Seams:
    """`services(a, run) -> GcpPlan`: the plan after founding, from the archive's records and the node's address.
    `node_build(a) -> str | None`: the command the person runs to have the chain's node program built in their project,
    while it has not been; None once it has. It comes before `chain init`, because the genesis is made from the build.
    `movers`: {row id: Mover}. `kit`: a `Kit`. `chain`: chainupgrade.Upgrade, behind the chain-upgrade row."""
    services: Optional[Callable[["Archive", Callable], gr.GcpPlan]] = None
    watcher: bool = False                    # can this arann pack and start the watcher on the chain node?
    node_build: Optional[Callable[["Archive"], Optional[str]]] = None
    kit: Optional[Kit] = None
    movers: dict = field(default_factory=dict)
    chain: Any = None
    records: Any = None                      # chainrecords.Records, behind the chain-records row
    saves: Any = None                        # savetest.Test, behind the save-test row
    room: Any = None                         # readingroom.Step, behind the reading-room row
    reports: Callable[[str], dict] = reports  # reads a status address of the index

    def mover(self, row: Row) -> Optional[Mover]:
        if row.id == CHAIN_UPGRADE:
            return self.chain
        return self.movers.get(row.id) or (self.kit if row.kit else None)


def _has(module: str) -> bool:
    return importlib.util.find_spec(f"{__package__}.{module}") is not None


def default_seams() -> Seams:
    """What this arann has. The modules named here are built beside this one; each switches its rows on by arriving."""
    from .checklistrun import EngineMover, TenantMover
    s = Seams(movers={"store-index": EngineMover(), "media": EngineMover()})
    if _has("tenantrun"):
        def services(a: "Archive", run):
            from . import tenantrun  # type: ignore[attr-defined]
            return tenantrun.plan(a.data, a.settings, run=run, keeper=a.has_keeper)
        s.services, s.watcher = services, _has("nodewatcher")
        s.movers.update({"intake": TenantMover(), "processor-watcher": TenantMover()})
    if _has("nodebuild"):
        def node_build(a: "Archive"):
            from . import nodebuild  # type: ignore[attr-defined]
            done = any(j.state == "done" for j in nodebuild.jobs(a.data))
            return None if done else f"arann chain build {a.name}"
        s.node_build = node_build
    if _has("chainupgrade"):
        from .chainrecords import Records as ChainRecords
        from .chainupgrade import Upgrade
        s.chain, s.records = Upgrade(), ChainRecords()
    if _has("savetest"):
        from .savetest import Test
        s.saves = Test()
    if _has("readingroom"):
        from .readingroom import Step
        s.room = Step()
    if _has("consolekit"):
        from . import cloudkit, consolekit
        if cloudkit.find(consolekit.REPO_ROOT) is not None:         # a release carries it; a developer's checkout does not
            s.kit = consolekit.ConsoleKit()
    return s


# ---- problems, in plain words ---------------------------------------------------------------------------------------

_DOCTOR = (
    ("billing", "This Google project has no billing account, so nothing can be made in it.",
     "Link a billing account to the project, then try again."),
    ("budget", "This Google project has no budget alert, so a surprise cost would go unnoticed.",
     "Make a budget for the project, then try again."),
    ("isolated", "This Google project holds something that is not part of this archive.",
     "An archive needs a project of its own. Look at what is there, then try again."),
)


def problem(what: str, lost: str, next_: str, command: Optional[str] = None, code: str = "") -> dict:
    return {"what": clean(what), "lost": clean(lost), "next": clean(next_), "command": command, "code": code}


def explain(row: Row, verb: str, error: Any, *, dep: str, log: Optional[list] = None) -> dict:
    """A failure as the person should read it: what happened, whether anything was lost, and the next step."""
    text = clean(error, 2000)
    kept = {"install": "Nothing is lost. What was already made is kept, and trying again carries on from there.",
            "update": "Nothing is lost. The version from before is still serving.",
            "rollback": "Nothing is lost. Your records and files are not touched by this."}[verb]
    if row.id == CHAIN_UPGRADE:                              # its own messages say what the chain runs now
        kept = "Nothing is lost. Your chain's records stay as they are."
    again = "Choose Try again."
    if gcpplace.signin_hint(text) and "MAY BE STOPPED" not in text:
        return problem("Google asks you to sign in again.", kept, "Sign in, then choose Try again.", SIGN_IN, "signin")
    if row.id == CHAIN_UPGRADE:                              # in its own words, never one of the guesses below
        lost = ("Your records are safe, but nobody can add to them until the chain runs again."
                if "MAY BE STOPPED" in text else kept)
        said = problem("", lost, again, code="other")
        return {**said, "what": clean(f"The chain upgrade stopped: {text}", 1200)}      # whole: it may name a snapshot
    if row.id == CHAIN_RECORDS:                              # likewise: it talks to the chain, not only to Google
        up_ = f"arann up {dep}"
        off = up_ in text
        what = clean(text.replace(f" Start the connection with: {up_}", ""), 900)
        return problem(f"{row.name} were not filed: {what}", kept, "Start the connection to your chain, then choose Try again."
                       if off else again, up_ if off else None, "chain" if off else "other")
    if row.id == SAVE_TEST:                                  # what did not work, never a guess at Google's reasons
        return problem(f"Saving a file does not work yet: {text}", kept, "Look at Storage and index and at Media server "
                       "above, then choose Try again.", code="other")
    if row.id == ROOM and NOT_ANSWERING not in text:         # and it is this computer's: its own words, never Google's
        return problem(text, "Nothing is lost. Your archive is not touched by this.", again, code="other")
    if "COULD NOT PUT BACK" in text or "STATE UNKNOWN" in text or "DID NOT FINISH" in text:
        return problem(f"{row.name} did not update, and the version from before could not be put back.",
                       "Your records and files are safe, but the service may not be answering.",
                       "Look at the details below, then choose Try again.", code="stuck")
    if "GCP doctor found problems" in text:
        fails = [m.group(1) for m in (re.match(r"\s*FAIL\s+(.*)", str(x)) for x in log or []) if m]
        if any(gcpdoctor.OFFLINE.search(f) for f in fails):     # not known is not "missing"
            return problem("This computer could not reach Google for a moment.", kept, f"Check your internet connection. {again}",
                           code="net")
        if any(f.startswith("budget") and "could not read budgets" in f for f in fails):
            return problem("Google would not show the budget alerts of this project's billing account.", kept,
                           "Check that your Google account may manage that billing account, then try again.",
                           f"arann doctor {dep} --target gcp", "doctor")
        for name, what, then in _DOCTOR:
            if any(f.startswith(name) for f in fails):
                return problem(what, kept, then, f"arann doctor {dep} --target gcp", "doctor")
        first = clean(fails[0], 160) if fails else "the check did not say more"
        return problem(f"A safety check of the Google project did not pass: {first}", kept,
                       "Read the full check, fix what it names, then try again.",
                       f"arann doctor {dep} --target gcp", "doctor")
    if NOT_ANSWERING in text:
        then = {"install": again, "update": "Choose Try again, or go back to the version before."}.get(verb, again)
        found = text.split(NOT_ANSWERING, 1)[1]
        what = INCOMPLETE if TRY_MAKES in found else "is in place, but it did not answer when it was checked"
        return problem(f"{row.name} {what}{found}",
                       "Nothing is lost. Your records and files are not touched by this.", then, code="quiet")
    if SINCE_YOU_SAID_YES in text:
        return problem(f"What {row.name} would make {SINCE_YOU_SAID_YES}.", "Nothing is lost. Nothing was run.",
                       "Look at what it makes now, and confirm once more.", code="changed-first")
    if re.search(r"was agreed for a different plan", text):
        return problem(f"What {row.name} would make has changed since it was started.", kept,
                       "Close the unfinished one (what it made stays), then choose Try again.",
                       f"arann apply {dep} --abandon", "changed")
    if re.search(r"PERMISSION_DENIED|does not have permission|HTTPError 403|forbidden", text, re.I):
        return problem("Google says your account may not do this in the project.", kept,
                       "Sign in with the account that owns the project, then try again.", SIGN_IN, "permission")
    if re.search(r"QUOTA|RESOURCE_EXHAUSTED|ZONE_RESOURCE_POOL_EXHAUSTED", text):
        return problem("Google has no room for this in your region right now.", kept,
                       "Wait a little, then choose Try again.", code="room")
    if re.search(r"UNAVAILABLE|DEADLINE_EXCEEDED|timed? ?out|Connection (reset|aborted|refused)|Name or service not "
                 r"known|Temporary failure|nodename nor servname|TimeoutExpired", text, re.I):
        return problem("Google did not answer in time.", kept, f"Check your internet connection. {again}", code="net")
    did = {"install": "was not installed", "update": "was not updated", "rollback": "did not go back"}[verb]
    return problem(f"{row.name} {did}: {clean(text, 220)}", kept, again, code="other")


# ---- the records an action leaves -----------------------------------------------------------------------------------

RECORD = "arann-checklist-record/1"
#: `made`: what a service was deployed from (installed.made_now); `settings`: a fingerprint of the archive's own facts it was given
_LISTS = ("problems", "checks", "back", "moving", "logs", "made", "settings")


class Records:
    """`<data>/checklist/`. Read by anyone; written only by an action that holds `run.lock`."""

    def __init__(self, data: Path):
        self.dir = Path(data) / "checklist"
        self.file, self.log, self.lock = (self.dir / n for n in ("record.json", "activity.jsonl", "run.lock"))

    def read(self) -> dict:
        try:
            body = json.loads(self.file.read_text())
        except (OSError, ValueError):
            body = {}
        if not isinstance(body, dict) or body.get("format") != RECORD:
            body = {}
        for k in _LISTS:
            rows = body.get(k)
            body[k] = [r for r in rows if isinstance(r, dict) and r.get("service")] if isinstance(rows, list) else []
        for k in ("now", "facts"):
            body[k] = body.get(k) if isinstance(body.get(k), dict) else None
        return {**body, "format": RECORD}

    def of(self, kind: str, service: str, body: Optional[dict] = None) -> Optional[dict]:
        return next((r for r in (body or self.read())[kind] if r["service"] == service), None)

    def change(self, edit: Callable[[dict], None]) -> None:
        body = self.read()
        edit(body)
        found = keyscan.scan_value(body)
        if found:
            raise ChecklistError("refusing to write the checklist's record: it would hold key material at "
                                 + "; ".join(str(f) for f in found))
        jr._write_atomic(self.file, body)

    def put(self, kind: str, service: str, value: Optional[dict]) -> None:
        """Replace this service's row in one of the lists; None takes it away."""
        def edit(b):
            b[kind] = [r for r in b[kind] if r["service"] != service] + ([{**value, "service": service}] if value else [])
        self.change(edit)

    def say(self, text: str, ok: bool = True) -> None:
        """One line of activity. A line that could hold a key is not written, and says so."""
        line = {"at": _iso_now(), "text": clean(text), "ok": bool(ok)}
        if keyscan.scan_value(line):
            line["text"] = "Something happened that is not shown here, because the line could have held a key"
        rows = [*self._lines(), json.dumps(line, ensure_ascii=False)]
        self.dir.mkdir(parents=True, exist_ok=True)
        if len(rows) > KEEP_ACTIVITY + 50:                   # trimmed now and then, by a rename: a reader never sees half
            tmp = self.log.with_name(f".{self.log.name}.{os.getpid()}.tmp")
            tmp.write_text("\n".join(rows[-KEEP_ACTIVITY:]) + "\n")
            os.replace(tmp, self.log)
            return
        fd = os.open(self.log, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, (rows[-1] + "\n").encode())
        finally:
            os.close(fd)

    def _lines(self) -> list:
        try:
            return [x for x in self.log.read_text(errors="replace").splitlines() if x.strip()]
        except OSError:
            return []

    def activity(self, n: int = MAX_ACTIVITY) -> list:
        """The newest `n`, newest first. A line that cannot be read is left out."""
        out = []
        for x in self._lines():
            with contextlib.suppress(ValueError, KeyError, TypeError):
                r = json.loads(x)
                datetime.fromisoformat(r["at"])
                out.append({"at": r["at"], "text": clean(r["text"]) or "(no words)", "ok": bool(r["ok"])})
        out.reverse()
        return sorted(out, key=lambda r: r["at"], reverse=True)[:n]      # a clock set back never breaks the order


def held(lock: Path) -> bool:
    """Is another process holding this lock now? Opens it read-only and never makes it, so asking writes nothing."""
    import fcntl
    try:
        fd = os.open(lock, os.O_RDONLY)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return False
    except BlockingIOError:
        return True
    finally:
        os.close(fd)


# ---- Google sign-in, without asking Google ---------------------------------------------------------------------------

def signin() -> dict:
    """{account, signed_in, adc, at}: from gcloud's own settings on this machine. A credential file is looked for,
    never opened; whether Google still accepts it is only known once a command is refused (`explain`)."""
    root = Path(os.environ.get("CLOUDSDK_CONFIG") or Path.home() / ".config" / "gcloud")
    account = os.environ.get("CLOUDSDK_CORE_ACCOUNT")
    with contextlib.suppress(OSError, configparser.Error, UnicodeDecodeError):
        if not account:
            name = os.environ.get("CLOUDSDK_ACTIVE_CONFIG_NAME") or (root / "active_config").read_text().strip()
            ini = configparser.ConfigParser(interpolation=None)
            ini.read(root / "configurations" / f"config_{name}")
            account = ini.get("core", "account", fallback=None)
    account = clean(account, 120) if account else None
    there = bool(account) and "/" not in account and (root / "legacy_credentials" / account).exists()
    at = 0.0
    with contextlib.suppress(OSError):
        at = (root / "credentials.db").stat().st_mtime
    return {"account": account or None, "signed_in": there, "at": at,
            "adc": (root / "application_default_credentials.json").exists()}


def _signin_again(rec: dict, who: dict) -> Optional[dict]:
    """The recorded "sign in again", unless the person has signed in since."""
    for p in rec["problems"]:
        if p.get("code") == "signin":
            with contextlib.suppress(ValueError, TypeError):
                if datetime.fromisoformat(p["at"]).timestamp() < int(who["at"]):       # both in whole seconds
                    continue
            return p
    return None


# ---- one archive ----------------------------------------------------------------------------------------------------

def _public(p: Optional[dict]) -> Optional[dict]:
    return {k: p.get(k) for k in ("what", "lost", "next", "command")} if p else None


#: stands in for the facts founding makes, so that the services after it can be named and priced before it. Never shown
#: as a command, and never run
_SHAPE = dict(genesis="0x" + "0" * 64, custodian="5" + "C" * 47, inventory_book="0" * 8 + "-0000-0000-0000-" + "0" * 12,
              inventory_channel=1, request_book="0" * 8 + "-0000-0000-0000-" + "0" * 12, request_channel=1,
              node_ip="0.0.0.0", index_url="https://index.example.org")


#: the rows whose services are told where the keeper is, when there is one
TOLD_KEEPER = ("intake", "relay", "processor-watcher", "toolbox-session")


@dataclass
class Archive:
    """One cloud archive, as arann's records describe it."""
    name: str
    data: Path
    settings: gr.GcpSettings
    manifest: Any
    seams: Seams
    base: gr.GcpPlan
    placement: Optional[dict]
    founding: dict
    who: dict
    release: dict = field(default_factory=dict)
    _prints: Optional[dict] = None

    @classmethod
    def open(cls, name: str, seams: Optional[Seams] = None) -> "Archive":
        from . import cli
        try:
            written = cli.open_written(name)
            m = cli.open_manifest(name)
            if not is_cloud(written):
                raise ChecklistError(f"{name} runs on this computer, so there is nothing to install in Google Cloud")
            settings = cli._gcp_settings(_Args(deployment=name))
            base = gr.render(m, settings, all_to_gcp=True)
        except SystemExit as e:
            raise ChecklistError(clean(e)) from None
        except (ValueError, OSError) as e:                   # ManifestError, RenderError, PlacementError
            raise ChecklistError(f"{name}'s settings cannot be read: {clean(e)}") from None
        return cls(name=name, data=Path(m.data), settings=settings, manifest=m, seams=seams or default_seams(),
                   base=base, placement=gcpplace.read(m.data), founding=Places(m.data).record(), who=signin(),
                   release=running_release())

    # -- the plan ------------------------------------------------------------------------------------------------------
    @property
    def records(self) -> Records:
        return Records(self.data)

    def facts(self) -> Optional[gcptenant.Facts]:
        """What founding recorded and the node's address, once an install has read it; None before that."""
        ip = (self.records.read()["facts"] or {}).get("node_ip")
        try:
            return gcptenant.Facts.read(self.founding, self.placement or {}, node_ip=ip) if ip else None
        except (gr.RenderError, AttributeError):
            return None

    def services_plan(self) -> "tuple[gr.GcpPlan, bool]":
        """(the plan after founding, whether it is the real one). Without the facts it is the right shape and cost only."""
        f = self.facts()
        return (gcptenant.render_services(self.name, self.settings, f or gcptenant.Facts(**_SHAPE),
                                          keeper=self.has_keeper), f is not None)

    def plan_for(self, row: Row) -> "tuple[Optional[gr.GcpPlan], bool]":
        """(this row's items as a plan of their own, whether its commands are final). (None, True): it has none."""
        full, real = (self.base, True) if row.id in BASE else self.services_plan()
        return (row_plan(full, row.id), real) if any(i.id in row.items for i in full.items) else (None, True)

    def agreed(self, row: Row) -> Optional[str]:
        """What `--expect` compares for a row: its commands when they are final, else what the person is shown."""
        return consent(*self.plan_for(row), self.kit_says(row))

    def kit_says(self, row: Row) -> Optional[dict]:
        return self.seams.kit.describe(self, row) if row.kit and self.seams.kit is not None else None

    def agreed_all(self) -> str:
        """What `arann install <dep> --all --expect` compares: every row's own."""
        return jr.fingerprint([[r.id, self.agreed(r)] for r in self.rows(ins.read(self.data)["services"])])[:16]

    # -- what is done ----------------------------------------------------------------------------------------------------
    def journals(self) -> list:
        """The applies of this archive's own plan (not a second node's, not a build's), from the journal."""
        try:
            rows = [j for j in jr.journals(self.data) if j.body.get("direction") == DIRECTION and not j.retired]
        except jr.JournalError as e:
            raise ChecklistError(f"the record of what was installed cannot be read: {clean(e)}") from None
        return [j for j in rows if {"chain", gcptenant.PART} & set(j.body["agreement"].get("to_gcp") or [])]

    def done(self, journals: Optional[list] = None) -> set:
        """Every item some apply finished. One that was closed early still made what it finished."""
        return {s.get("item") for j in (self.journals() if journals is None else journals) for s in j.steps
                if j.state(s["name"]) == "done"}

    def rows(self, entries: dict) -> list:
        """The services this archive has or is set up with. Auto-pause came later than some archives: one whose console runs
        without it is complete as it is, and is offered it as a switch (`auto_pause`), not as something it lacks."""
        return [r for r in ROWS if r.id != AUTO_PAUSE or KEEPER_SA in entries or (self.has_keeper and "console" not in entries)]

    @property
    def has_keeper(self) -> bool:
        """Can this Archivist install the keeper?"""
        return bool(getattr(self.seams.kit, "keeper", False))

    def would_strand(self, row: Row) -> Optional[str]:
        """Why this Archivist must not deploy the row here, or None. Without the keeper in its kit it would deploy a service that
        no longer knows it, and a sleeping chain node would have nobody left to wake it."""
        if row.id in TOLD_KEEPER and not self.has_keeper and KEEPER_SA in ins.read(self.data)["services"]:
            return (f"this version of the Archivist does not carry auto-pause, which this archive has, so {row.name} would no longer "
                    "wake the chain node. Update the Archivist first")
        return None

    def installed(self, row: Row, done: set, entries: dict) -> bool:
        if row.id == "keys-backup":
            return _keys_kept(self)
        if row.id == "founding":
            return _founded(self) and _backup_lacks(self) is None
        if row.id == CHAIN_RECORDS:
            return self.seams.records is not None and self.seams.records.filed(self)
        if row.id == SAVE_TEST:
            return self.seams.saves is not None and self.seams.saves.passed(self)
        if row.id == ROOM:
            return self.seams.room is not None and self.seams.room.url(self) is not None
        plan, _ = self.plan_for(row)
        if plan is not None and not {i.id for i in plan.items} - BY_UPDATE <= done:
            return False
        if row.id == "media" and self.placement is None:
            return False                                    # the last base row also records where each part now runs
        return not row.kit or set(row.parts) <= set(entries)

    def can_look(self, row: Row) -> bool:
        """Has this row a live check at all?"""
        return self.seams.kit is not None if row.kit else row.look is not None

    def checked_at(self, rec: dict, well: dict) -> Optional[str]:
        """Since when every installed service is known to answer or not: the oldest of their last checks. None: one of
        them was never asked, or there is nothing to ask."""
        at = [(self.records.of("checks", row.id, rec) or {}).get("at") for row in ROWS if well.get(row.id) and self.can_look(row)]
        return min(at) if at and all(isinstance(x, str) for x in at) else None

    def cannot(self, row: Row) -> Optional[str]:
        """Why this arann cannot install the row at all, or None."""
        if row.id not in BASE and row.items and self.seams.services is None:
            return f"This version of the Archivist cannot install {row.name} yet"
        if row.id == "processor-watcher" and not self.seams.watcher:
            return f"This version of the Archivist cannot install {row.name} yet"
        if row.id == AUTO_PAUSE and not self.has_keeper:
            return "This version of the Archivist does not carry auto-pause. Look for a newer one"
        if row.kit and self.seams.kit is None:
            return f"This version of the Archivist cannot install {row.name} yet"
        if {CHAIN_RECORDS: self.seams.records, SAVE_TEST: self.seams.saves, ROOM: self.seams.room}.get(row.id, row) is None:
            return f"This version of the Archivist cannot install {row.name} yet"
        if row.id == "chain-node" and any(i.waits_on for i in self.base.items if i.id in row.items):
            return ("The program the chain node runs is not set: name it with spec.gcp.node.binary in arann.yaml, then look "
                    "again")
        return None

    def turn(self, row: Row, done: set) -> Optional[dict]:
        """The step only the person can do, in their own terminal: why, and the one command."""
        if row.id == "google-project" and not self.who["signed_in"]:
            return _turn("Sign in to the Google account that owns the project. Google asks for your password itself; "
                         "arann never sees it.", SIGN_IN)
        if row.id == "keys-backup":
            return _keys_turn(self)
        if row.id == "founding":
            return _founding_turn(self)
        if row.id == "chain-node" and KEYSTORE not in done:
            before = row.items[: row.items.index(KEYSTORE)]
            if set(before) <= done and not self.cannot(row):
                return _turn("Your chain node signs with keys made from your recovery words. You type the words at a "
                             "hidden prompt in your own terminal, never in this page." + self._last_try(KEYSTORE),
                             f"arann apply {self.name} --only chain-node")
        return None

    def _last_try(self, item: str) -> str:
        for j in reversed(self.journals()):
            for s in j.steps:
                if s.get("item") == item and j.is_open and j.state(s["name"]) == "failed":
                    return f" Last time it stopped: {clean(j._step(s['name']).get('error') or 'no reason given', 160)}"
        return ""

    # -- versions -------------------------------------------------------------------------------------------------------
    def latest(self) -> Optional[str]:
        """The newest release known here: the running one, or a newer SIGNED one the last check found."""
        check = up.read_check(self.data) or {}
        here, new = self.release.get("version"), check.get("latest")
        if isinstance(new, str) and (check.get("release") or {}).get("signed") and up._newer(new, here or ""):
            return new
        return here if here and here != "unknown" else None

    def prints(self) -> dict:
        """The fingerprint of each service in the newest release known here (ops/_service_prints.py): from the files here, or
        from the SIGNED record of one that is not here yet. {}: not known, and then a version alone decides."""
        if self._prints is None:
            new = self.latest()
            if new and new == self.release.get("version"):
                self._prints = ins.prints_tool().of_folder(ins.REPO_ROOT)
            else:
                from . import feed
                pin = feed.kept_release(self.data) or {}
                self._prints = (pin.get("prints") or {}) if pin.get("version") == new else {}
        return self._prints

    def given(self, row: Row) -> Optional[str]:
        """A fingerprint of the archive's own facts (its books, the node's address) that a row's services are told when they
        are deployed. None for a row that is told none, or before they are known."""
        facts = self.facts() if row.parts and row.id not in BASE else None
        if not facts:
            return None
        told = {**dataclasses.asdict(facts), **({"keeper": True} if row.id in TOLD_KEEPER and self.has_keeper else {})}
        return hashlib.sha256(json.dumps(told, sort_keys=True, default=str).encode()).hexdigest()[:16]

    def unchanged(self, row: Row, entries: dict, rec: Optional[dict] = None) -> bool:
        """Does the newest release hold nothing new for this row? Then it is up to date, whatever its version says. Not when
        the archive's facts changed since: the next release then brings them, as any update does. The keeper's address is one of
        them, also for a row installed before what it was told was written down."""
        same, had = ins.prints_tool().same, self.records.of("settings", row.id, rec)
        if had and had.get("given") != self.given(row):
            return False
        if not had and row.id in TOLD_KEEPER and self.has_keeper and self.given(row):
            return False
        return bool(row.parts) and all(same(entries.get(p), self.prints(), p) for p in row.parts)


@dataclass
class _Args:
    """What `cli._gcp_settings` reads: the deployment, and no command-line override."""
    deployment: str
    project: Any = None
    region: Any = None
    zone: Any = None


def is_cloud(written: Any) -> bool:
    """An archive made for Google Cloud: its manifest itself puts the chain there."""
    return any(s.name == "chain" and s.where == "gcp" for s in written.services)


def running_release() -> dict:
    """The version of the Archivist that is running. git is told not to refresh its index: reading writes nothing."""
    had = os.environ.get("GIT_OPTIONAL_LOCKS")
    os.environ["GIT_OPTIONAL_LOCKS"] = "0"
    try:
        return ins.archivist_release()
    finally:
        if had is None:
            os.environ.pop("GIT_OPTIONAL_LOCKS", None)
        else:
            os.environ["GIT_OPTIONAL_LOCKS"] = had


def _turn(why: str, command: str) -> dict:
    return {"why": clean(why, 480), "command": command[:MAX_COMMAND]}


def _last_backup(a: Archive) -> dict:
    return bk._read_json(a.data / "backup" / "last.json") or {}


def _keys_kept(a: Archive) -> bool:
    said = (a.records.read()["facts"] or {}).get("backup_said")
    return bool((a.data / "chain" / "spec.raw.json").exists() and _last_backup(a).get("at") and said
                and _one_key(a))


def _one_key(a: Archive) -> bool:
    with contextlib.suppress(Exception):
        return chain.public_record(chain.Paths(a.data / "chain")).get("authority") == "single"
    return False


def _keys_turn(a: Archive) -> Optional[dict]:
    if not (a.data / "chain" / "spec.raw.json").exists():
        build = a.seams.node_build(a) if a.seams.node_build else None
        if build:
            return _turn("First, the program your chain runs is built from its public source, on a machine in your own "
                         "project that is removed when it is done. It shows the price and asks for your yes. Your keys come "
                         "next.", build)
        return _turn("Make your archive's keys from your 24 recovery words. Have pen and paper ready: the words are the only "
                     "way back if this computer is lost, and nobody else has them.", f"arann chain init {a.name} --one-key --new")
    if not _keys_kept(a):
        return _turn("Copy your archive's keys to an encrypted disk of yours. A key lost with this computer has no other "
                     "copy.", f"arann install {a.name} keys-backup")
    return None


def _founded(a: Archive) -> bool:
    return bool(a.founding.get("committed_at")) and seat_complete(a.data) and not (
        needs_runtime(a.founding) or needs_directory(a.founding))


def _backup_lacks(a: Archive) -> Optional[str]:
    """Why the last backup is not one of this archive's keys as they are now, or None: `custody.require_backup`, the same
    rule that decides whether a key may go to Google. It compares hashes of the key files; it keeps and shows none."""
    try:
        custody.require_backup(a.data)
    except custody.CustodyError as e:
        return clean(str(e).split(" Make one first:")[0].removesuffix("; nothing was sent"), 200)
    except (OSError, ValueError, KeyError) as e:
        return f"its record cannot be read ({type(e).__name__})"
    return None


def _founding_turn(a: Archive) -> Optional[dict]:
    if not a.founding.get("committed_at"):
        adc = "" if a.who["adc"] else "gcloud auth application-default login && "
        return _turn("Found your archive. You sign its first records with your recovery words, typed at a hidden prompt in your "
                     "own terminal.", f"{adc}arann up {a.name} && arann found {a.name}")
    if not seat_complete(a.data):
        return _turn("Your archive is founded, but its keys were not all put away on this computer. This finishes it, and "
                     "asks for your recovery words at a hidden prompt.", f"arann begin {a.name} --existing")
    if needs_runtime(a.founding):
        return _turn("Your archive is founded, but the key its services sign with is not allowed to write yet. This finishes "
                     "it, and asks for your recovery words at a hidden prompt.", f"arann begin {a.name} --existing")
    if needs_directory(a.founding):
        return _turn("Your archive is founded, but its people directory, where invites keep names, is not made yet. This "
                     "finishes it, and asks for your recovery words at a hidden prompt.", f"arann begin {a.name} --existing")
    lacks = _backup_lacks(a)
    if lacks:
        return _turn("Founding made new keys for your archive. Attach your backup disk and copy them: the services after this "
                     f"need a backup that holds them. What arann found: {lacks}",
                     f"arann install {a.name} keys-backup" if _one_key(a) else f"arann backup {a.name} now")
    return None


# ---- the checklist ----------------------------------------------------------------------------------------------------

def _interrupted(row: Row, verb: str) -> dict:
    word = {"install": "Installing", "update": "Updating", "rollback": "Going back a version of"}.get(verb, "Installing")
    lost = (NOTHING_LOST if verb == "install" else
            "Nothing is lost: your records and files are not touched by this. Which version is serving was not recorded.")
    return problem(f"{word} {row.name} was cut off before it finished.", lost,
                   "Choose Try again. It carries on from where it stopped.", code="interrupted")


def copying(rec: dict) -> bool:
    """Is a copy onto a disk (`diskcopies`) what holds the lock now? It says so in its own part of the record."""
    return _alive(((rec.get("copies") or {}).get("now") or {}).get("pid"))


def running_now(a: Archive, rec: dict, journals: list) -> Optional[dict]:
    """What is happening at this moment: an action of the page's, or an apply in the person's own terminal."""
    if rec["now"] and held(a.records.lock) and not copying(rec):
        return rec["now"]
    for j in journals:
        if j.is_open and held(j.path.parent / ".run.lock"):
            names, step = j.step_names(), j.next_step()
            s = next((x for x in j.steps if x["name"] == step), None)
            row = row_of(s["item"]) if s else None
            if row:
                return {"service": row.id, "verb": "install", "doing": _sentence(s["title"]), "step": names.index(step) + 1,
                        "of": len(names), "interrupts": "It is running in your own terminal.",
                        "started_at": j._step(step).get("started") or j.body["created"]}
    return None


def _sentence(title: str) -> str:
    t = clean(title, 160)
    return t[:1].upper() + t[1:]


def _journal_problem(a: Archive, row: Row, journals: list) -> Optional[dict]:
    """What an apply left behind in this row when no action of ours recorded it (a terminal closed, a failure there)."""
    for j in reversed(journals):
        if not j.is_open:
            continue
        for s in j.steps:
            if row_of(s.get("item")) is row and s["item"] != KEYSTORE:
                st = j._step(s["name"])
                if st["state"] == "failed":
                    p = explain(row, "install", st.get("error") or "no reason was recorded", dep=a.name)
                    old = p["code"] == "signin" and _signin_again({"problems": [{**p, "at": j.body["updated"]}]}, a.who) is None
                    return None if old else p
                if st["state"] == "running":
                    return _interrupted(row, "install")
    return None


def _details(a: Archive, row: Row, rec: dict) -> list:
    out = []
    plan, real = a.plan_for(row)
    why = a.cannot(row)
    if why:
        out.append(why + ".")
    if row.id == CHAIN_RECORDS and a.seams.records is not None:
        out += a.seams.records.details(a)
    if plan is not None:
        if real:
            out.append(f"plan {fingerprint(plan)}")
            out += ["$ " + " ".join(argv) for it in plan.items for argv in it.argvs]
        else:
            out.append("The exact commands are known once your archive is founded. In order:")
            out += [_sentence(it.title) for it in plan.items]
    seen = Records(a.data).of("checks", row.id, rec)
    if seen:
        out.append(f"checked {seen.get('at')}: {seen.get('said')}")
    log = Records(a.data).of("logs", row.id, rec)
    room = max(0, MAX_LINES - len(out))
    lines = (log or {}).get("lines") or []
    return [clean(x, 400) for x in out[:MAX_LINES] + (lines[-room:] if room else []) if clean(x)]


def _service(a: Archive, row: Row, *, rec: dict, now: Optional[dict], done: set, entries: dict, well: dict,
             journals: list) -> dict:
    plan, _ = a.plan_for(row)
    items = plan.items if plan else []
    makes, cost = [clean(i.creates) for i in items], (round(sum(i.monthly_usd for i in items), 2) if items else None)
    if row.id == "google-project":
        from . import gcpbudget, gcpdefaultnet
        makes += [clean(gcpbudget.WORDS), clean(gcpdefaultnet.WORDS)]
    if row.kit and a.seams.kit is not None:
        d = a.seams.kit.describe(a, row)
        makes += [clean(x) for x in d.get("makes") or []]
        if d.get("monthly_usd") is not None:
            cost = round((cost or 0) + d["monthly_usd"], 2)
    elif row.id in ("keys-backup", "founding", CHAIN_RECORDS, SAVE_TEST, ROOM):
        cost = 0.0
    if row.id == CHAIN_RECORDS:
        from .chainrecords import MAKES
        why = a.seams.records.not_kept(a) if a.seams.records is not None else None
        makes += [clean(x) for x in ([why] if why else MAKES)]
    if row.id == SAVE_TEST:
        from .savetest import MAKES as SAVE_MAKES
        why = a.seams.saves.not_possible(a) if a.seams.saves is not None else None
        makes += [clean(x) for x in ([why] if why else SAVE_MAKES)]
    if row.id == ROOM:
        from .readingroom import MAKES as ROOM_MAKES
        makes += [clean(x) for x in ROOM_MAKES]
    versions = [str(entries[p]["version"]) for p in row.parts if entries.get(p, {}).get("version") not in (None, "unknown")]
    version = min(versions, key=_version_order) if versions else None
    mover = a.seams.mover(row)
    out = {"id": row.id, "name": row.name, "what": row.what, "status": "not_installed", "version": version, "latest": None,
           "waits_on": [], "monthly_usd": cost, "reversible": all(i.reversible for i in items) and row.id not in ("founding", CHAIN_RECORDS),
           "makes": makes, "url": None, "your_turn": None, "problem": None, "actions": [], "details": _details(a, row, rec),
           "plan": a.agreed(row), "retry": None, "update": None, "stage": None}
    is_in, trouble = well[row.id], a.records.of("problems", row.id, rec)
    if trouble and trouble.get("code") == "signin" and _signin_again({"problems": [trouble]}, a.who) is None:
        trouble = None                                       # they signed in since
    if trouble and is_in and trouble.get("verb") == "install" and not trouble.get("mend") \
            and trouble.get("code") not in ("quiet", "signin"):
        trouble = None                                       # it was finished since, in the person's own terminal
    if is_in:
        if row.id == "console":
            out["url"], out["actions"] = console_url(a), ["open"]
        if row.id == ROOM:
            out["url"], out["actions"] = a.seams.room.url(a), ["open"]
        if mover is not None:
            out["latest"] = a.latest()
            if a.records.of("back", row.id, rec):
                out["actions"].append("rollback")
    if now and now["service"] == row.id:
        out["status"] = "installing" if now.get("verb") == "install" else "updating"
        out["actions"] = [x for x in out["actions"] if x == "open"]
        return out
    if rec["now"] and rec["now"].get("service") == row.id and (copying(rec) or not held(a.records.lock)):
        trouble = _interrupted(row, rec["now"].get("verb", "install"))
    if is_in:
        if mover is not None and version and out["latest"] and up._newer(out["latest"], version) \
                and not (trouble and trouble.get("verb") == "update") and a.unchanged(row, entries, rec):
            out["latest"] = version                          # it runs the release in which it last changed
        if trouble:
            behind = mover is not None and version and out["latest"] and up._newer(out["latest"], version)
            verb = trouble.get("verb") or "install"
            if verb == "update" and trouble.get("code") in ("interrupted", "stuck"):
                # it may have moved, and the way back on record is the one of the update BEFORE it: only finishing it (Try
                # again) says what ran before
                out["actions"] = [x for x in out["actions"] if x != "rollback"]
            if verb == "rollback" and "rollback" not in out["actions"]:
                verb = "install"                             # it did go back, and then did not answer: look again
            out["status"], out["problem"], out["retry"] = "needs_attention", _public(trouble), verb
            out["actions"] = ["retry", *(x for x in out["actions"] if x != verb)]
            if verb != "update" and behind:
                out["actions"].insert(1, "update")
            if verb == "update" or behind:
                out["update"] = _what_moves(a, row)
        elif mover is not None and version and out["latest"] and up._newer(out["latest"], version):
            out["status"], out["update"] = "update_ready", _what_moves(a, row)
            out["actions"].insert(0, "update")
        else:
            out["status"] = "running"
        return out
    out["waits_on"] = [BY_ID[i].name for i in row.after if not well[i]]
    if out["waits_on"]:
        out["status"] = "waiting"
        return out
    trouble = trouble or _journal_problem(a, row, journals)
    if trouble and not a.cannot(row):
        out.update(status="needs_attention", problem=_public(trouble), actions=["retry"], retry="install")
        return out
    turn = a.turn(row, done)
    if turn:
        out.update(status="your_turn", your_turn=turn)
    elif not a.cannot(row):
        out["actions"] = ["install"]
    else:                                                    # said on the row itself: no button is there to try
        out["problem"] = _public(problem(a.cannot(row) + ".", "Nothing is lost.",
                                         "Look for a newer Archivist, or follow the reason above. What comes before it still installs."))
    return out


def _what_moves(a: Archive, row: Row) -> dict:
    """What an update does besides the service itself, and whether it can be taken back afterwards."""
    here, new, rel = a.release.get("version"), a.latest(), (up.read_check(a.data) or {}).get("release") or {}
    first = bool(new and up._newer(new, here or ""))
    return {"archivist": {"from": clean(here or "unknown"), "to": clean(new)} if first else None,
            "breaking": bool(first and rel.get("breaking")), "chain_write": bool(first and rel.get("chain_write")),
            "migrations": bool(first and rel.get("migrations")), "reversible": row.id != CHAIN_UPGRADE}


def _archivist_alone(a: Archive, rows: list, pause: Optional[dict]) -> Optional[dict]:
    """What moves when a new release changes the Archivist and none of the services here; None when there is no such release,
    or a service moves with it (its own row says so)."""
    if pause and pause["state"] != "running":                # nothing is updated then
        return None
    if any("update" in s["actions"] or s["retry"] == "update" for s in rows if s["id"] != CHAIN_UPGRADE):
        return None
    out = _what_moves(a, ROWS[0])
    return out if out["archivist"] else None


def _version_order(v: str):
    try:
        return (1, ins.version_tool().parse(v))
    except Exception:  # noqa: BLE001 — a version that is not a release sorts first
        return (0, (0,))


def console_url(a: Archive) -> str:
    url = ((ins.read(a.data)["services"].get("console") or {}).get("detail") or {}).get("url")
    return url if isinstance(url, str) and url.startswith("https://") else f"https://console-dot-{a.settings.project}.appspot.com/"


def _upgrade_row(a: Archive, rec: dict, now: Optional[dict]) -> Optional[dict]:
    """The chain upgrade: `prepare` and then `upgrade`, when this archive's key is here to sign it (chainupgrade.py);
    `words` when its owner signs with their own. None: nothing to do."""
    cu = (up.read_check(a.data) or {}).get("chain_upgrade")
    if a.seams.chain is None:
        return None
    try:
        offer = a.seams.chain.offer(a, cu)
    except Exception as e:  # noqa: BLE001 — one unreadable note must not take the whole page away
        offer, unread = None, problem(f"The record of your chain's upgrade cannot be read ({clean(e, 160)}).",
                                      "Your chain is not touched.", "Look at the details, or ask for help with this message.")
    else:
        unread = None
    if offer is None and unread is None:
        if not (isinstance(cu, dict) and cu.get("from") and cu.get("to")) or a.seams.chain.can(a):
            return None
    trouble = unread or a.records.of("problems", CHAIN_UPGRADE, rec)
    busy = bool(now and now["service"] == CHAIN_UPGRADE)
    if not busy and rec["now"] and rec["now"].get("service") == CHAIN_UPGRADE and not held(a.records.lock):
        trouble = _interrupted(UPGRADE_ROW, "update")
    out = {"id": CHAIN_UPGRADE, "name": UPGRADE_ROW.name, "what": UPGRADE_ROW.what, "waits_on": [], "url": None,
           "your_turn": None, "problem": None, "actions": [], "details": [clean(cu["note"])] if (cu or {}).get("note") else [],
           "retry": None, "update": None}
    if offer is None and unread is None:                     # its owner holds the sudo key: said, never run from here
        turn = {"why": "Your chain's sudo key is yours alone, so this page cannot upgrade it. Build the new version first. "
                       "Then, in this order: move the node to it, file it in your chain's books, and sign it in your terminal.", "command": f"arann chain build {a.name}"}
        return {**out, "stage": "words", "status": "your_turn", "version": clean(cu["from"], 12), "latest": clean(cu["to"], 12),
                "monthly_usd": 0.0, "reversible": False, "makes": [], "plan": None, "your_turn": turn}
    if offer is None:
        return {**out, "stage": None, "status": "needs_attention", "version": None, "latest": None, "monthly_usd": None,
                "reversible": False, "makes": [], "plan": None, "problem": _public(trouble)}
    out.update(stage=offer["stage"], version=clean(offer["version"], 40), latest=clean(offer["latest"], 40), plan=offer["plan"],
               makes=[clean(x) for x in offer["makes"]], reversible=offer["reversible"],
               monthly_usd=None if offer["stage"] == "prepare" else 0.0)
    if busy:
        return {**out, "status": "updating"}
    return {**out, "status": "needs_attention" if trouble else "update_ready", "problem": _public(trouble),
            "actions": ["retry" if trouble else "update"], "retry": "update" if trouble else None,
            "update": {**_what_moves(a, UPGRADE_ROW), "archivist": None, "breaking": False, "migrations": False,
                       "chain_write": True, "reversible": offer["reversible"]}}


def pause_of(a: Archive, now: Optional[dict], chain_in: bool) -> Optional[dict]:
    """Whether the archive runs or is paused, since when, and what each costs a month: from this computer's records only.
    A pause or a resume that was cut off offers the way back, which always ends with an archive that runs."""
    from . import gcppause
    if not chain_in:
        return None
    held_back, cost = gcppause.state(a.data), gcppause.read_estimate(a.data) or {}
    state = "running" if held_back is None else held_back["state"] if held_back["state"] in ("pausing", "paused", "resuming") \
        else "unknown"
    since = (held_back or {}).get("since")
    if now and now["service"] == ARCHIVE:                    # still resuming while its last checks run
        state, since = "pausing" if now.get("verb") == "pause" else "resuming", since or now["started_at"]
    can = [] if now or state == "unknown" or a.placement is None else ["pause"] if state == "running" else ["resume"]
    return {"state": state, "since": since, "running_usd": cost.get("running_usd"), "paused_usd": cost.get("paused_usd"),
            "actions": can}


def _held_back(s: dict, is_in: bool) -> dict:
    """A row while the archive is not running: nothing of it can be used, installed or moved, and that is not a problem."""
    return {**s, "status": "paused" if is_in else "waiting", "waits_on": [] if is_in else [TO_BE_RESUMED], "actions": [],
            "problem": None, "retry": None, "your_turn": None, "update": None}


def services(a: Archive) -> "tuple[list, Optional[dict], dict]":
    """(every service as the contract describes it, what is running now, the record they were read from)."""
    rows, now, rec, _, _ = _read(a)
    return rows, now, rec


def _read(a: Archive) -> "tuple[list, Optional[dict], dict, Optional[dict], Optional[str]]":
    """What `services` says, the pause, and when the services were last checked."""
    rec, journals = a.records.read(), a.journals()
    done, now = a.done(journals), running_now(a, rec, journals)
    try:
        entries = ins.read(a.data)["services"]
    except ins.InstalledError as e:
        raise ChecklistError(clean(e)) from None
    shown = a.rows(entries)
    well = {row.id: a.installed(row, done, entries) for row in shown}
    out = [_service(a, row, rec=rec, now=now, done=done, entries=entries, well=well, journals=journals) for row in shown]
    extra = _upgrade_row(a, rec, now) if well["chain-node"] else None
    if extra:
        out.insert(3, extra)
    pause = pause_of(a, now, well["chain-node"])
    if pause and pause["state"] != "running":
        out = [_held_back(s, s["id"] == CHAIN_UPGRADE or well[s["id"]]) for s in out]
    return out, now, rec, pause, a.checked_at(rec, well)


def _total(rows: list) -> Optional[float]:
    known = [s["monthly_usd"] for s in rows if s["monthly_usd"] is not None]
    return round(sum(known), 2) if known else None


def auto_failed(check: Optional[dict]) -> bool:
    return isinstance(check, dict) and isinstance(check.get("last_auto"), dict) and check["last_auto"].get("outcome") == "failed"


def unsettled(rows: list) -> bool:
    """Is there still an update to make, or a service that needs attention? The chain upgrade is never part of it."""
    return any(s["status"] in ("update_ready", "needs_attention") for s in rows if s["id"] != CHAIN_UPGRADE)


def automatic(a: Archive, rows: list) -> Optional[dict]:
    """Do updates install by themselves (`arann upgrade <dep> --auto`)? `timer`: what does it is loaded on this computer;
    only asked while they are on. None: this archive's services cannot be updated that way."""
    if not up.on_google(a.manifest):
        return None
    on, timer = up.auto_mode(a.data) == "nightly", False
    if on:
        from .cli import keeper_for
        try:
            timer = bool(keeper_for(a.manifest).is_on())
        except Exception:  # noqa: BLE001 — a timer that cannot be read is not one to count on
            timer = False
    check, said = up.read_check(a.data), None
    if auto_failed(check) and not any(s["status"] == "paused" for s in rows):
        held = " Until then, updates do not install by themselves." if on else ""
        if any(s["status"] == "needs_attention" for s in rows if s["id"] != CHAIN_UPGRADE):
            do = f"See the service that needs attention, and try again there.{held}"
        elif unsettled(rows):
            do = f"Choose Update all to try again.{held}"
        else:
            do = f"Choose Check for updates on Home, so that it is looked at again.{held}"
        said = problem(f"The automatic update{_to(check['last_auto'])} did not finish.",
                       "Nothing is lost. A service that was not updated still runs its old version.", do)
    return {"automatic": on, "timer": timer, "problem": _public(said)}


def auto_pause(a: Archive, rec: dict, now: Optional[dict], pause: Optional[dict]) -> Optional[dict]:
    """Does the chain node sleep while nobody uses the archive, and what does it do now? From this computer's records: what the
    last look found. None: this Archivist cannot do it, or the archive is not that far yet."""
    entries = ins.read(a.data)["services"]
    there = KEEPER_SA in entries
    if not (there or a.has_keeper) or not {"selfhost-relay", "selfhost-toolbox"} <= set(entries):
        return None
    if not there and "console" not in entries:               # still being set up: it is a row of the list
        return None
    seen = (rec["facts"] or {}).get(autopause.FACT) if there else None
    seen = seen if isinstance(seen, dict) else {}
    on, state = seen.get("on") is True, autopause.PHASES.get(str(seen.get("phase")), "unknown")
    trouble = None
    if on and state == "failed":
        trouble = problem(f"The chain node did not wake up: {seen.get('error') or 'the reason is not known'}.",
                          "Nothing is lost. What was asked waits.", "Choose Wake now. If it fails again, wait a little: Google may "
                          "have no machine of this kind free at the moment.")
    down = there and not on and state in ("asleep", "failed") and not (pause and pause["state"] != "running")
    if down:
        trouble = problem("The chain node is off, and auto-pause is off, so nothing starts it by itself.",
                          "Nothing is lost.", "Choose Wake now.")
    can = [] if now or (pause and pause["state"] != "running") else \
        ["on", *(["wake"] if down else [])] if not on else ["hours", "off", *(["wake"] if state in ("asleep", "failed") else [])]
    return {"on": on, "installed": there, "hours": seen.get("hours") or autopause.DEFAULT_HOURS, "state": state if on else "off",
            "since": seen.get("since") if on else None, "saved_usd": seen.get("saved_usd"), "looked_at": seen.get("at"),
            "why_awake": seen.get("why_awake") or [] if on and state == "awake" else [],
            "problem": _public(trouble), "actions": can}


def _to(last: dict) -> str:
    v = last.get("to")
    return f" to {clean(v, 40)}" if isinstance(v, str) and v.strip() else ""


def finish(a: Archive) -> list:
    """The steps after the services, in order, and where each is. What the person said of a step wins; one they said nothing of
    is done once their Reading Room saw it done, by their chat or by hand (`checklistrun._ticks`)."""
    facts = a.records.read()["facts"] or {}
    said, seen = facts.get("finish"), facts.get("finish_seen")
    said, seen, out = said if isinstance(said, dict) else {}, seen if isinstance(seen, list) else [], []
    for i in FINISH:
        state = said.get(i) if said.get(i) in FINISH_STATES else "done" if i in seen else "to_do"
        if i == SOURCE:
            filed = a.seams.records.source(a) if a.seams.records is not None else None
            if filed is None:
                continue
            state = "done" if filed == "done" else "skipped" if state == "skipped" else "to_do"
        out.append({"id": i, "state": state, "optional": i == SOURCE})
    return out


def checklist(a: Archive) -> dict:
    """The `arann-checklist/1` answer."""
    rows, now, rec, pause, checked_at = _read(a)
    console = next(s for s in rows if s["id"] == "console")
    return {"format": CHECKLIST, "deployment": a.name, "project": a.settings.project, "region": a.settings.region,
            "account": a.who["account"] or (a.placement or {}).get("account"), "monthly_usd": _total(rows),
            "console_url": console["url"], "plan": a.agreed_all(),
            "now": {k: now[k] for k in ("service", "doing", "step", "of", "interrupts", "started_at")} if now else None,
            "first_steps": a.seams.room.first_steps(a) if a.seams.room is not None else None,
            "finish": finish(a), "pause": pause, "checked_at": checked_at, "updates": automatic(a, rows),
            "auto_pause": auto_pause(a, rec, now, pause),
            "archivist": _archivist_alone(a, rows, pause), "services": rows,
            "activity": a.records.activity()}


# ---- home -------------------------------------------------------------------------------------------------------------

WELL = ("running", "update_ready", "updating", "paused")       # in place, whether or not it can be used now


def _cloud_line(a: Archive) -> dict:
    rows, now, _, pause, checked_at = _read(a)
    held_back = pause if pause and pause["state"] != "running" else None
    # cut off half way, or a record that cannot be read: the person has something to do
    stuck = held_back and (held_back["state"] == "unknown" or held_back["state"] != "paused" and now is None)
    mine = [s for s in rows if s["id"] != CHAIN_UPGRADE]
    n = sum(s["status"] in WELL for s in mine)
    # new key files wait for a backup: that is the person's to do, and the archive runs all the same
    to_do = [s["id"] for s in mine if s["status"] == "your_turn"] if n < len(mine) else []
    if to_do == ["founding"] and n == len(mine) - 1 and _founded(a):
        n = len(mine)
    else:
        to_do = []
    bad = stuck or any(s["status"] == "needs_attention" for s in rows)
    return {"name": a.name, "project": a.settings.project, "region": a.settings.region, "where": "gcp",
            "state": "needs_attention" if bad else "paused" if held_back else "well" if n == len(mine) else "setting_up", "services_well": n,
            "services_total": len(mine), "updates": sum(s["status"] == "update_ready" for s in rows) + bool(_archivist_alone(a, rows, pause)), "to_do": len(to_do),
            "checked_at": checked_at,
            # half way it costs neither the one nor the other, and an unknown state has an unknown cost
            "monthly_usd": _total(rows) if not held_back else held_back["paused_usd"] if held_back["state"] == "paused" else None}


def _alive(pid: Any) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1:
        return False
    try:
        os.kill(pid, 0)                                    # signal 0 only asks whether the process exists
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def _local_line(name: str, m: Any) -> dict:
    """An archive on this computer: the processes `arann launch` recorded, and whether each is still there."""
    from . import controller
    from .cli import _state, backend_for
    pids = [(ins.read_build(m.data, s.name) or {}).get("pid") for s in m.services if s.where == "local"]
    started = [p for p in pids if p is not None]
    n, total, is_up = sum(_alive(p) for p in started), len(started) or len(pids), bool(_state(m).get("up"))
    if is_up and n < total:                                  # started again since (a restart): what runs them knows
        with contextlib.suppress(Exception):
            rows = [r for r in controller.status(m, backend_for(m)) if not r.off]
            n, total = sum(r.ok for r in rows), len(rows)
    founded = bool(Places(m.data).record())
    check = up.read_check(m.data) or {}
    placed = gcpplace.read(m.data) or {}
    state = "setting_up" if not founded else "well" if is_up and n and n == total else "needs_attention"
    return {"name": name, "project": placed.get("project"), "region": placed.get("region"), "where": "local",
            "state": state, "services_well": n, "services_total": total,
            "updates": len(check.get("behind") or []) if check.get("available") else 0, "to_do": 0, "checked_at": None,
            "monthly_usd": None if placed else 0.0}


def _names(root: Path) -> list:
    from .manifest import valid_deployment
    try:
        return sorted(d.name for d in root.iterdir() if valid_deployment(d.name) and (d / "arann" / "arann.yaml").is_file())
    except OSError:
        return []


def _verified_latest(check: dict, release: dict) -> Optional[str]:
    """The newest release a check found: a newer one only when its signature was verified. None: nothing to name."""
    here, new = str(release.get("version") or ""), check.get("latest")
    if not isinstance(new, str) or not new:
        return None
    if not up._newer(new, here):                             # found before this Archivist moved past it, or the one that runs
        return here if here and here != "unknown" else None
    return new if (check.get("release") or {}).get("signed") else None


def home(seams: Optional[Seams] = None) -> dict:
    """The `arann-home/1` answer. One archive whose records cannot be read needs attention; it never hides the others."""
    from . import cli
    who, release, lines, checked, again = signin(), running_release(), [], [], None
    for name in _names(cli.home()):
        data, where = cli.data_dir(name), "local"
        try:
            written = cli.open_written(name)
            if is_cloud(written):
                where = "gcp"
                lines.append(_cloud_line(Archive.open(name, seams)))
            else:
                lines.append(_local_line(name, cli.open_manifest(name)))
        except (Exception, SystemExit):  # noqa: BLE001 — `arann checklist` says why
            lines.append({"name": name, "project": None, "region": None, "where": where, "state": "needs_attention",
                          "services_well": 0, "services_total": 0, "updates": 0, "to_do": 0, "checked_at": None,
                          "monthly_usd": None})
        c = up.read_check(data)
        if c and c.get("checked_at") and not c.get("error") and not c.get("fetch_error"):       # one that found out
            checked.append(c)
        again = again or _signin_again(Records(data).read(), who)
    newest = max(checked, key=lambda c: str(c["checked_at"]), default={})
    return {"format": HOME,
            "google": {"account": who["account"], "signed_in": who["signed_in"] and again is None,
                       "problem": _public(again)},
            "archivist": {"version": release.get("version") or "unknown", "latest": _verified_latest(newest, release),
                          "checked_at": newest.get("checked_at")},
            "deployments": lines}


# ---- the terminal's view ------------------------------------------------------------------------------------------------

WORDS = {"not_installed": "Not installed", "waiting": "Waiting", "your_turn": "Your turn", "installing": "Installing",
         "running": "Running", "update_ready": "Update ready", "updating": "Updating", "needs_attention": "Needs attention",
         "paused": "Paused"}
_PAUSE_WORDS = {"pausing": "The archive is being paused.", "paused": "The archive is paused. Resume it to use it.",
                "resuming": "The archive is being resumed.",
                "unknown": "Whether the archive is paused cannot be read from this computer's record of it."}


def money(v: Optional[float]) -> str:
    return "not known yet" if v is None else "no monthly cost" if v == 0 else f"about US${v:,.2f} a month"


def render(c: dict) -> str:
    """The checklist for a terminal: the same answer the page gets."""
    out = [f"{c['deployment']}: Google project {c['project']}, {c['region']} ({money(c['monthly_usd'])})", ""]
    p = c["pause"]
    if p and p["state"] != "running":
        out[1:1] = [_PAUSE_WORDS[p["state"]] + (f" Since {p['since']}." if p["since"] else "")
                    + ("" if p["paused_usd"] is None else f" It costs {money(p['paused_usd'])} like this.")]
        out[2:2] = [f"  $ arann resume {c['deployment']} --target gcp"] if p["actions"] == ["resume"] else []
    for s in c["services"]:
        state = f"Waiting for {', '.join(s['waits_on'])}" if s["status"] == "waiting" else WORDS[s["status"]]
        out.append(f"  {s['name']:<22} {state}" + (f"  {s['version']}" if s["version"] else ""))
        for p in (s["your_turn"], s["problem"]):
            if p:
                out += [f"      {p.get('why') or p['what']}"] + ([f"      {p['lost']} {p['next']}"] if "lost" in p else [])
                out += [f"      $ {p['command']}"] if p["command"] else []
    u = c["updates"]
    if u and u["automatic"]:
        out += ["", "Updates install by themselves, once a day while this computer is on." if u["timer"] else
                "Updates should install by themselves, but their timer is not running on this computer. Turn it on again:\n"
                f"  $ arann upgrade {c['deployment']} --auto nightly --yes"]
    if u and u["problem"]:
        out += ["", " ".join(u["problem"][k] for k in ("what", "lost", "next"))]
    z = c["auto_pause"]
    if z and z["on"]:
        out += ["", f"The chain node sleeps after {z['hours']} hour{'' if z['hours'] == 1 else 's'} without use. Now: "
                + {"unknown": "not looked at yet"}.get(z["state"], z["state"])
                + (f" since {z['since']}" if z["since"] and z["state"] == "asleep" else "")
                + (f". Saved this month: about ${z['saved_usd']:,.2f}" if z["saved_usd"] else "")]
        out += [f"  {' '.join(z['problem'][k] for k in ('what', 'lost', 'next'))}"] if z["problem"] else []
    if c["now"]:
        out += ["", f"Now: {c['now']['doing']} (step {c['now']['step']} of {c['now']['of']})"]
    return "\n".join(out)
