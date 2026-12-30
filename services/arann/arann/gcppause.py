"""`arann pause|resume <dep> --target gcp`: stop the archive's cloud side, chain included, and bring it back.

A deployment placed on GCP (`gcp/placement.json`, A7.5) runs in its own project: the chain node VM, the private
media server on Cloud Run, the index on App Engine and, when mnem cloud's self-host console shares the project
(`ops/selfhost/deploy.py`), the console's App Engine services (default, console, auth) and its Cloud Run
services (custodian-session, the toolbox). A pause stops what bills by the hour and keeps every byte:

  App Engine   the application is switched off (servingStatus USER_DISABLED): every service and version stops
               serving at once. `gcloud app versions stop` cannot do this: it refuses versions that scale
               automatically, which is how the index and the console are deployed.
  Cloud Run    each service is closed to outside traffic (`--ingress internal`), and a service-level minimum
               of instances, if one is set, goes to 0. With nothing reaching it, it runs no instances.
  the VPC connector
               DELETED. A Serverless VPC Access connector cannot be stopped: it runs its minimum of instances (two
               small VMs) for as long as it exists. Its settings (network, range or subnet, machine type, min and max
               instances) are recorded first, and Start creates it again with the same name and the same settings,
               which is what mnem cloud's `ops/selfhost/deploy.py` checks for (by name). A connector another project
               also uses is never deleted.
  the node VM  stopped (`gcloud compute instances stop`). That is the chain: it makes no blocks while paused.

Kept, and still billed (the plan prices each from what the project holds): persistent disks, buckets, Datastore,
container images (Artifact Registry), secret versions, and any reserved static IP (releasing one loses the address,
so a pause never does). The goal while paused: storage only.

Start (`resume`) runs the steps in reverse (VM, connector, Cloud Run, App Engine), restoring each value the pause
recorded, checks that each Cloud Run service that uses the connector is ready again, then waits until the archive
answers.

The record `$data/gcp/paused.json` (names and settings, never a key) is written BEFORE the first change, so
`arann where`, `arann status` and `arann doctor` say "paused", not "broken", and an interrupted pause or start
picks up where it stopped. It is removed once every part is started again.

Every gcloud call is the person's own login (the same gcloud the apply used). The one call gcloud has no
command for (switching the App Engine application off and on) uses an access token from that login, held in
this process only for the request: never printed, logged or written.

With more than one validator, stopping this node halts finality for the whole chain (each validator must be
online); the plan says so before anything runs.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from . import journal as jr
from .gcpdoctor import ConsoleNames

FORMAT = "arann-gcp-pause/1"
RECORD = Path("gcp") / "paused.json"
#: the last plan's month, running and paused (two numbers and when): what the Archivist home shows beside its
#: Pause / Resume button without reading the project again
ESTIMATE = Path("gcp") / "pause-estimate.json"
HOURS = 730

Run = Callable[[list], "tuple[int, str]"]
#: (project, "SERVING" | "USER_DISABLED") -> None; raises PauseError
AppServing = Callable[[str, str], None]

#: Hourly list prices (US$, asia-southeast1, 2026-12) for what a pause stops or what keeps billing. Estimates;
#: the project's billing is the truth. The node's machine types come from gcprender's table (one source).
_EXTRA_HOURLY = {"e2-micro": 0.0105, "e2-small": 0.0209, "f1-micro": 0.0095}
_DISK_GB = {"pd-balanced": 0.11, "pd-standard": 0.048, "pd-ssd": 0.187}
_GCS_GB, _AR_GB, _AR_FREE_GB, _SECRET_VERSION, _STATIC_IP_H = 0.020, 0.10, 0.5, 0.06, 0.010
_SCHEDULER_JOB, _SCHEDULER_FREE = 0.10, 3
_DATASTORE_GB = 0.18
_STOPPED = ("TERMINATED", "STOPPED", "SUSPENDED", "STOPPING", "SUSPENDING")


class PauseError(RuntimeError):
    """The pause or start stopped; the message says why and what to do."""


def path(data: Path) -> Path:
    return Path(data) / RECORD


def hourly(machine_type: str) -> Optional[float]:
    from .gcprender import PRICE
    return PRICE.get(f"{machine_type}/h", _EXTRA_HOURLY.get(machine_type))


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _last(out: str) -> str:
    lines = [x for x in (out or "").strip().splitlines() if x.strip()]
    return (lines[-1] if lines else "no output")[:300]


def _json(run: Run, argv: list, what: str):
    rc, out = run(argv)
    if rc != 0:
        raise PauseError(f"could not read {what}: {_last(out)}")
    try:
        return json.loads(out or "null")
    except ValueError:
        raise PauseError(f"gcloud printed no JSON for {what}") from None


# ── the record ───────────────────────────────────────────────────────────────────────────────────────

def read(data: Path) -> Optional[dict]:
    """The pause record, or None. A record that cannot be read is an error, never "not paused"."""
    p = path(data)
    if not p.exists():
        return None
    try:
        body = json.loads(p.read_text())
    except (OSError, ValueError) as e:
        raise PauseError(f"cannot read {p}: {e}") from None
    if not isinstance(body, dict) or body.get("format") != FORMAT or not isinstance(body.get("parts"), list):
        raise PauseError(f"{p} is not arann's pause record")
    return body


def state(data: Path) -> Optional[dict]:
    """What `where`, `status` and `doctor` show: {state, since, project} or None when not paused. A record that
    cannot be read says so in `state`."""
    try:
        rec = read(data)
    except PauseError as e:
        return {"state": "unreadable", "since": None, "project": None, "error": str(e)}
    if rec is None:
        return None
    return {"state": rec.get("state"), "since": rec.get("since"), "project": rec.get("project")}


def _write(data: Path, rec: dict) -> None:
    from . import keyscan
    if keyscan.scan_value(rec):
        raise PauseError("refusing to write the pause record: it would hold key material")
    jr._write_atomic(path(data), rec)
    try:
        (Path(data) / DRIFT).unlink()          # a reading of the project from before this change is stale
    except OSError:
        pass


# ── the survey (read-only) ───────────────────────────────────────────────────────────────────────────

@dataclass
class Part:
    kind: str                         # "scheduler" | "appengine" | "run" | "connector" | "vm"
    name: str
    now: str                          # its state as read
    paused: bool                      # already in its paused state
    before: dict                      # what Start restores
    pause_does: str
    start_does: str
    saves_usd: Optional[float]        # a month, while paused; None when it depends on use
    uses: str = ""                    # run: the VPC connector its revision egresses through, if any
    live: dict = field(default_factory=dict)   # connector: its settings as read now (never in the fingerprint)

    def pause_argv(self, s: "Survey") -> Optional[list]:
        P = ["--project", s.project]
        if self.kind == "scheduler":
            return ["gcloud", "scheduler", "jobs", "pause", self.name, "--location", s.region, *P, "--quiet"]
        if self.kind == "vm":
            return ["gcloud", "compute", "instances", "stop", self.name, "--zone", s.zone, *P, "--quiet"]
        if self.kind == "run":
            extra = ["--min", "0"] if self.before.get("min") not in (None, "", "0") else []
            return ["gcloud", "run", "services", "update", self.name, "--region", s.region, *P,
                    "--ingress", "internal", *extra, "--quiet"]
        if self.kind == "connector":
            return ["gcloud", "compute", "networks", "vpc-access", "connectors", "delete", self.name,
                    "--region", s.region, *P, "--quiet"]
        return None                    # appengine: no gcloud command; see app_serving

    def start_argv(self, s: "Survey") -> Optional[list]:
        P = ["--project", s.project]
        if self.kind == "scheduler":
            return ["gcloud", "scheduler", "jobs", "resume", self.name, "--location", s.region, *P, "--quiet"]
        if self.kind == "vm":
            return ["gcloud", "compute", "instances", "start", self.name, "--zone", s.zone, *P, "--quiet"]
        if self.kind == "run":
            extra = ["--min", str(self.before["min"])] if self.before.get("min") not in (None, "", "0") else []
            return ["gcloud", "run", "services", "update", self.name, "--region", s.region, *P,
                    "--ingress", str(self.before.get("ingress") or "all"), *extra, "--quiet"]
        if self.kind == "connector":
            return connector_create_argv(self.name, self.before, s.region, s.project)
        return None

    def as_json(self) -> dict:
        return {"kind": self.kind, "name": self.name, "now": self.now, "paused": self.paused,
                "before": self.before, "pause_does": self.pause_does, "start_does": self.start_does,
                "saves_usd": None if self.saves_usd is None else round(self.saves_usd, 2)}


def connector_before(c: dict) -> dict:
    """What Start needs to create a connector again exactly as it was (deploy.py's create: --network --range
    --min-instances 2 --max-instances 3, the default e2-micro)."""
    sub = c.get("subnet") or {}
    return {"network": str(c.get("network") or ""), "range": str(c.get("ipCidrRange") or ""),
            "subnet": str(sub.get("name") or "") if isinstance(sub, dict) else "",
            "subnet_project": str(sub.get("projectId") or "") if isinstance(sub, dict) else "",
            "machine_type": str(c.get("machineType") or "e2-micro"),
            # gcloud's own defaults when the API names no instance counts (min 2, max 10)
            "min": int(c.get("minInstances") or 2), "max": int(c.get("maxInstances") or 10)}


def _live_settings(c: dict) -> dict:
    """A connector's settings as the API states them now: what it does not state (instance counts) is left out, not
    filled with gcloud's defaults, so a record is never said to differ in a setting nobody read."""
    b = connector_before(c)
    for k, api in (("min", "minInstances"), ("max", "maxInstances")):
        if not c.get(api):
            b.pop(k)
    return b


def connector_create_argv(name: str, b: dict, region: str, project: str) -> list:
    where = (["--subnet", b["subnet"], *(["--subnet-project", b["subnet_project"]] if b.get("subnet_project") else [])]
             if b.get("subnet") else ["--network", b["network"], "--range", b["range"]])
    return ["gcloud", "compute", "networks", "vpc-access", "connectors", "create", name, "--region", region,
            "--project", project, *where, "--machine-type", b["machine_type"],
            "--min-instances", str(b["min"]), "--max-instances", str(b["max"]), "--quiet"]


@dataclass
class Survey:
    deployment: str
    project: str
    region: str
    zone: str
    parts: list = field(default_factory=list)          # in PAUSE order
    keeps: list = field(default_factory=list)          # [(what, usd a month or None)]
    warnings: list = field(default_factory=list)
    validators: Optional[int] = None
    record: Optional[dict] = None
    audited: bool = False                              # keeps were priced (`_audit` ran)
    partial: bool = False                              # some of them could not be read or sized

    @property
    def saves_usd(self) -> float:
        return round(sum(p.saves_usd or 0.0 for p in self.parts), 2)

    @property
    def keeps_usd(self) -> float:
        return round(sum(u or 0.0 for _, u in self.keeps), 2)

    def paused(self) -> bool:
        return all(p.paused for p in self.parts)

    def fingerprint(self) -> str:
        """What a yes agrees to: each part, whether it is already done, and what Start would restore. The
        console's sheet carries it to the job (`--expect`), so the job refuses if the project changed since."""
        return jr.fingerprint([[p.kind, p.name, p.paused, p.before] for p in self.parts]
                              + [self.project, (self.record or {}).get("state")])

    def as_json(self) -> dict:
        return {"format": "arann-gcp-pause-plan/1", "deployment": self.deployment, "project": self.project,
                "region": self.region, "zone": self.zone, "parts": [p.as_json() for p in self.parts],
                "keeps": [{"what": w, "usd": None if u is None else round(u, 2)} for w, u in self.keeps],
                "saves_usd": self.saves_usd, "keeps_usd": self.keeps_usd, "warnings": self.warnings,
                "validators": self.validators, "fingerprint": self.fingerprint(),
                "paused": state_of(self.record), "all_paused": self.paused(),
                # what the Archivist UI's sheet shows, word for word as this terminal would
                "sheet": {v: {"lines": self.lines(v), "todo": [p.name for p in self.todo(v)]}
                          for v in ("pause", "resume")}}

    def todo(self, verb: str) -> list:
        """The parts this verb changes, in the order it changes them. Start touches only what the pause record
        says arann stopped (with no record: a stopped VM or App Engine, which have one running state; never a
        Cloud Run service, whose earlier ingress is not known, or a job, which may have been paused on purpose)."""
        if verb == "pause":       # a connector that exists is deleted whatever its state (an ERROR one may bill)
            return [p for p in self.parts if not p.paused or (p.kind == "connector" and p.now != "deleted")]
        if self.record is not None:
            ours = {(x.get("kind"), x.get("name")) for x in self.record.get("parts") or [] if isinstance(x, dict)}
            return [p for p in reversed(self.parts) if p.paused and _key(p) in ours]
        return [p for p in reversed(self.parts) if p.paused and p.kind not in ("run", "scheduler")]

    def lines(self, verb: str) -> list[str]:
        """What the person reads before saying yes: each part, then what it saves or costs, then the limits."""
        out, todo = [], self.todo(verb)
        for p in (self.parts if verb == "pause" else list(reversed(self.parts))):
            if p in todo:
                what = p.pause_does if verb == "pause" else p.start_does
                money = ("" if p.saves_usd is None else
                         f" ({'saves' if verb == 'pause' else 'costs'} about ${p.saves_usd:,.2f} a month)")
                out.append(f"{p.name} ({p.now}): {what}{money}")
            elif verb == "pause" or not p.paused:
                out.append(f"{p.name} ({p.now}): already {'stopped' if verb == 'pause' else 'running'}, left as it is")
            else:
                out.append(f"{p.name} ({p.now}): stopped, but not by arann's pause: left as it is")
        usd = round(sum(p.saves_usd or 0.0 for p in todo), 2)
        if verb == "pause":
            out.append(f"Saves about ${usd:,.2f} a month while paused (estimate at list prices; App Engine and "
                       "Cloud Run bill by use, so they save what they would have billed).")
            out.append(f"A month: about ${self.saves_usd + self.keeps_usd:,.2f} running (plus App Engine and Cloud "
                       f"Run use) → about ${self.keeps_usd:,.2f} paused.")
            out.append("This machine's half (the IAP tunnel, the media proxy, the processor) keeps running, pointed at "
                       "the stopped cloud side; keep-healthy skips its ticks, and no update is applied, until Start.")
            if any(p.kind == "connector" and p in todo for p in self.parts):
                out.append("The VPC connector is deleted while Cloud Run still names it (Google's guidance is to "
                           "detach it first): while paused, the archive's VPC network cannot be deleted. To retire the "
                           "archive, Start it first. Start makes the connector again with the original settings, which is "
                           "Google's own way back.")
            if self.keeps:
                out.append(f"Keeps billing while paused, about ${self.keeps_usd:,.2f} a month: "
                           + "; ".join(w + ("" if u is None else f" (about ${u:,.2f})") for w, u in self.keeps)
                           + ".")
        else:
            out.append(f"Costs about ${usd:,.2f} a month again once started (estimate at list prices), on top of "
                       f"what kept billing while paused (about ${self.keeps_usd:,.2f}).")
        out.extend(self.warnings if verb == "pause" else [w for w in self.warnings if "validator" not in w])
        return out

    def render(self, verb: str) -> str:
        import shlex
        head = (f"{'Pause' if verb == 'pause' else 'Start'} {self.deployment}'s cloud side "
                f"(project {self.project}, {self.region}):")
        body = [head, ""] + [f"  - {x}" for x in self.lines(verb)]
        todo = self.todo(verb)
        if not todo:
            return "\n".join(body + ["", "Nothing to change."])
        rest = "USER_DISABLED" if verb == "pause" else "SERVING"
        cmds = [shlex.join(a) if a else f"App Engine API: PATCH apps/{self.project} servingStatus={rest} "
                "(your gcloud login's token; gcloud has no command for it)"
                for a in ((p.pause_argv(self) if verb == "pause" else p.start_argv(self)) for p in todo)]
        return "\n".join(body + ["", "Commands, in order:"] + [f"  {c}" for c in cmds])


def state_of(rec: Optional[dict]) -> Optional[dict]:
    return None if rec is None else {"state": rec.get("state"), "since": rec.get("since")}


def survey(placement: dict, run: Run, *, validators: Optional[int] = None,
           record: Optional[dict] = None, audit: bool = True) -> Survey:
    """Read what the project runs now (gcloud reads only; nothing changes). `record` is the pause record, if
    one exists: its recorded values are what Start restores, not whatever a half-done pause left."""
    project, region, zone = placement["project"], placement["region"], placement["zone"]
    s = Survey(deployment=placement["deployment"], project=project, region=region, zone=zone,
               validators=validators, record=record)
    rec_before = {(p.get("kind"), p.get("name")): p.get("before") or {} for p in (record or {}).get("parts", [])
                  if isinstance(p, dict)}
    P = ["--project", project, "--format", "json"]
    on = set(placement.get("to_gcp") or [])
    _survey_jobs(s, run, rec_before)

    # App Engine: the whole application (the index, intake, and the console's default/console/auth)
    rc, out = run(["gcloud", "app", "describe", *P])
    if rc == 0:
        try:
            app = json.loads(out or "{}")
        except ValueError:
            raise PauseError("gcloud printed no JSON for the App Engine application") from None
        st = str(app.get("servingStatus") or "SERVING")
        svcs = _json(run, ["gcloud", "app", "services", "list", *P], "the App Engine services") or []
        names = sorted(str(x.get("id")) for x in svcs if isinstance(x, dict) and x.get("id"))
        s.parts.append(Part(
            kind="appengine", name="App Engine (" + (", ".join(names) or "no services") + ")",
            now="serving" if st == "SERVING" else st.lower().replace("_", " "),
            paused=st == "USER_DISABLED", before=rec_before.get(("appengine", "app")) or {"servingStatus": "SERVING"},
            pause_does="switch the application off: every service stops serving (code, versions and Datastore "
                       "are kept)",
            start_does="switch the application back on: each service serves its current version again",
            saves_usd=None))
    elif "does not contain an App Engine application" not in out and "NOT_FOUND" not in out:
        raise PauseError(f"could not read the App Engine application: {_last(out)}")

    # Cloud Run: media, and the console's custodian-session and toolbox when the console shares the project
    items = _json(run, ["gcloud", "run", "services", "list", "--region", region, *P], "the Cloud Run services") or []
    for it in items:
        if not isinstance(it, dict):
            continue
        meta = it.get("metadata") or {}
        name = str(meta.get("name") or "")
        if not name:
            continue
        ann = meta.get("annotations") or {}
        ingress = str(ann.get("run.googleapis.com/ingress") or "all")
        smin = str(ann.get("run.googleapis.com/minScale") or "")
        tmpl = (((it.get("spec") or {}).get("template") or {}).get("metadata") or {}).get("annotations") or {}
        rmin = str(tmpl.get("autoscaling.knative.dev/minScale") or "")
        before = rec_before.get(("run", name)) or {"ingress": ingress, "min": smin}
        uses = str(tmpl.get("run.googleapis.com/vpc-access-connector") or "").rsplit("/", 1)[-1]
        paused = ingress == "internal" and smin in ("", "0")
        if before.get("ingress") == "internal" and before.get("min") in (None, "", "0"):
            paused = True             # it was already closed before any pause: nothing to do, nothing to undo
        s.parts.append(Part(
            kind="run", name=name, now=f"ingress {ingress}" + (f", min {smin}" if smin else ""), paused=paused,
            before=before,
            pause_does="close it to outside traffic (ingress internal)"
                       + (f" and set its minimum instances from {before['min']} to 0" if before.get("min") not in
                          (None, "", "0") else "") + ": with nothing reaching it, it runs no instances",
            start_does=f"open it again (ingress {before.get('ingress') or 'all'}"
                       + (f", min {before['min']}" if before.get("min") not in (None, "", "0") else "") + ")",
            saves_usd=None, uses=uses))
        if rmin not in ("", "0"):
            s.warnings.append(f"Cloud Run {name}'s revision keeps {rmin} instance(s) warm (min-instances on the "
                              f"revision): closing it does not stop those billing; a new revision would.")

    # the node VM (the chain), last to stop, first to start
    if "chain" in on:
        node = placement["node"]
        vm = _json(run, ["gcloud", "compute", "instances", "describe", node, "--zone", zone, *P], f"the VM {node}")
        st = str((vm or {}).get("status") or "UNKNOWN")
        mt = str((vm or {}).get("machineType") or "").rsplit("/", 1)[-1]
        h = hourly(mt)
        s.parts.append(Part(
            kind="vm", name=node, now=st.lower(), paused=st in _STOPPED, before={"status": "RUNNING"},
            pause_does=f"stop the chain node VM ({mt or 'machine type unknown'}): the chain makes no blocks "
                       "and no write can be anchored until it starts again; its disks are kept",
            start_does=f"start the chain node VM ({mt}); it boots, then the chain catches up from its disk",
            saves_usd=None if h is None else h * HOURS))
        links = {str(d.get("source") or "").rsplit("/", 1)[-1] for d in (vm or {}).get("disks") or []
                 if isinstance(d, dict)}
        disks = _json(run, ["gcloud", "compute", "disks", "list", "--project", project, "--filter",
                            f"zone:({zone})", "--format", "json"], "the disks") or []
        for d in disks:
            if not isinstance(d, dict) or str(d.get("name")) not in links:
                continue
            gb = float(d.get("sizeGb") or 0)
            per = _DISK_GB.get(str(d.get("type") or "").rsplit("/", 1)[-1])
            s.keeps.append((f"disk {d['name']} ({gb:.0f} GB)", None if per is None else gb * per))
        if validators is None:
            s.warnings.append("The chain's validator set could not be read. If this chain has more than one "
                              "validator, stopping this node halts finality for the whole chain until it is "
                              "started again.")
        elif validators > 1:
            from .chain import finality
            f = finality(validators)
            if f["can_be_away"] == 0:
                s.warnings.append(f"WARNING: this chain has {validators} validators. Stopping this node halts "
                                  "FINALITY for the whole chain, on every machine, until it is started again: "
                                  f"each validator must be online for blocks to finalize ({f['line']}).")
            else:
                s.warnings.append(f"This chain has {validators} validators ({f['line']}): finality goes on while "
                                  f"at most {f['can_be_away']} of them {'is' if f['can_be_away'] == 1 else 'are'} away, and "
                                  "stopping this node makes one if it is a validator (not safe if another is already away).")

    # the VPC connector: deleted (it cannot be stopped), then made again with the same settings
    users: dict = {}
    for p in s.parts:
        if p.kind == "run" and p.uses:
            users.setdefault(p.uses, []).append(p.name)
    rc, out = run(["gcloud", "compute", "networks", "vpc-access", "connectors", "list", "--region", region, *P])
    if rc == 0:
        try:
            conns = json.loads(out or "[]") or []
        except ValueError:
            raise PauseError("gcloud printed no JSON for the VPC connectors") from None
    elif "SERVICE_DISABLED" in out or "has not been used" in out:
        conns = []
    else:
        raise PauseError(f"could not read the VPC connectors: {_last(out)}")
    seen = set()
    for c in conns:
        if not isinstance(c, dict):
            continue
        n = str(c.get("name") or "").rsplit("/", 1)[-1]
        seen.add(n)
        connected = [x for x in c.get("connectedProjects") or [] if x != project]
        b = rec_before.get(("connector", n)) or connector_before(c)
        h = hourly(b["machine_type"])
        cost = None if h is None else int(b["min"]) * h * HOURS
        if connected:
            s.keeps.append(((f"VPC connector {n} ({b['min']} x {b['machine_type']}): also used by "
                             f"{', '.join(connected)}, so a pause leaves it"), cost))
            continue
        used_by = ", ".join(sorted(users.get(n, [])))
        st = str(c.get("state") or "?").upper()
        # a connector the pause deleted that exists again but is not READY (a Start cut short mid-create, or a
        # create that failed): still Start's to finish, never "running"
        unfinished = ("connector", n) in rec_before and st != "READY"
        s.parts.insert(_before_vm(s), Part(
            kind="connector", name=n, now=st.lower(), paused=unfinished, before=b, live=_live_settings(c),
            pause_does=f"delete the VPC connector ({b['min']} x {b['machine_type']}, network {b['network']}"
                       + (f", range {b['range']}" if b.get("range") else f", subnet {b['subnet']}")
                       + "): it cannot be stopped, only deleted; its settings are recorded so Start makes it again"
                       + (f" (used by {used_by})" if used_by else ""),
            start_does=(f"wait until the VPC connector is READY (it is {st.lower()} now), then check "
                        f"{used_by or 'what uses it'}" if st == "CREATING" else
                        f"the VPC connector is {st.lower()}: Start stops here; delete it (gcloud compute networks "
                        f"vpc-access connectors delete {n} --region {region} --project {project}) and Start again, "
                        f"which makes it from the record" if unfinished else
                        "create the VPC connector again with the same settings (a few minutes), then check "
                        + (used_by or "what uses it") + " is ready"),
            saves_usd=cost))
    for (kind, n), b in rec_before.items():          # deleted by the pause: Start makes it again
        if kind == "connector" and n not in seen:
            h = hourly(str(b.get("machine_type") or "e2-micro"))
            used_by = ", ".join(sorted(users.get(n, [])))
            s.parts.insert(_before_vm(s), Part(
                kind="connector", name=n, now="deleted", paused=True, before=b, pause_does="(deleted)",
                start_does=f"create the VPC connector {n} again with its recorded settings (network "
                           f"{b.get('network')}, {b.get('range') or b.get('subnet')}, {b.get('min')} x "
                           f"{b.get('machine_type')}; a few minutes), then check {used_by or 'what uses it'} is ready",
                saves_usd=None if h is None else int(b.get("min") or 2) * h * HOURS))

    known = seen | {n for (k, n) in rec_before if k == "connector"}
    for n, svcs in sorted(users.items()):
        if n not in known:
            s.warnings.append(
                f"Cloud Run {', '.join(sorted(svcs))} egress through the VPC connector {n}, which does not exist and "
                f"which arann has no record of: Start cannot make it again. Make it the way mnem cloud's "
                f"ops/selfhost/deploy.py does: gcloud compute networks vpc-access connectors create {n} --region "
                # ship-scan: allow private-ip (a default connector range in code, not an address of ours)
                f"{region} --project {project} --network <the archive's network> --range 10.8.0.0/28 "
                f"--min-instances 2 --max-instances 3")
    if audit:
        _audit(s, run)
        s.audited = True
    if not s.parts:
        raise PauseError(f"{s.deployment} has nothing on GCP that a pause stops")
    return s


def _survey_jobs(s: Survey, run: Run, rec_before: dict) -> None:
    """The Cloud Scheduler jobs that call this archive's services (gcptenant and the cloud kit make them): they would go on
    calling, or waking, a service that is closed. First to stop, last to start. Only the ones of these names are ours."""
    mine = {f"arann-{s.deployment}-processor": ("the job that wakes the request processor every minute",
                                                "let the job wake the request processor every minute again"),
            ConsoleNames().sweep_job: ("the job that looks every 15 minutes for seats whose end date has come",
                                       "let the job end the seats whose end date has come again"),
            ConsoleNames().keeper_job: ("the job that asks every ten minutes whether the chain node may sleep",
                                        "let the job look whether the chain node may sleep again")}
    recorded = {n for (k, n) in rec_before if k == "scheduler"}
    rc, out = run(["gcloud", "scheduler", "jobs", "list", "--location", s.region, "--project", s.project, "--format", "json"])
    if rc != 0:
        if "SERVICE_DISABLED" in out or "has not been used" in out:
            return                                    # the API is off: there are no jobs
        if recorded:                                  # forgetting it would leave the processor asleep after a Start
            raise PauseError(f"could not read the Cloud Scheduler jobs: {_last(out)}")
        s.warnings.append(f"Could not read the Cloud Scheduler jobs ({_last(out)}): if one calls this archive, its calls "
                          "fail while it is paused.")
        return
    try:
        jobs = json.loads(out or "[]") or []
    except ValueError:
        raise PauseError("gcloud printed no JSON for the Cloud Scheduler jobs") from None
    for j in jobs:
        name = str(j.get("name") or "").rsplit("/", 1)[-1] if isinstance(j, dict) else ""
        if name not in mine:
            continue
        st = str(j.get("state") or "ENABLED").upper()
        s.parts.append(Part(
            kind="scheduler", name=name, now=st.lower(), paused=st in ("PAUSED", "DISABLED"),
            before=rec_before.get(("scheduler", name)) or {"state": "ENABLED"},
            pause_does=f"pause {mine[name][0]} (it is kept)", start_does=mine[name][1],
            saves_usd=None))


def _before_vm(s: Survey) -> int:
    return next((i for i, p in enumerate(s.parts) if p.kind == "vm"), len(s.parts))


def _gb(n) -> float:
    try:
        return float(n or 0) / 1e9
    except (TypeError, ValueError):
        return 0.0


def _timed(run: Run, argv: list, timeout: float):
    """A read that may be slow (sizing a bucket lists its objects): with a short timeout when the runner takes one."""
    import inspect
    try:
        takes = "timeout" in inspect.signature(run).parameters
    except (TypeError, ValueError):
        takes = False
    return run(argv, timeout=timeout) if takes else run(argv)


def _audit(s: Survey, run: Run) -> None:
    """Everything else that bills while paused, each priced from what the project holds (reads only). What a
    pause cannot stop without losing something is said, never done."""
    from concurrent.futures import ThreadPoolExecutor
    project, region = s.project, s.region
    P = ["--project", project, "--format", "json"]

    def read(argv: list, what: str):
        rc, out = run(argv)
        if rc != 0:
            if "SERVICE_DISABLED" in out or "has not been used" in out:
                return []                               # the API is off: nothing of it exists, nothing bills
            s.partial = True
            s.warnings.append(f"Could not read {what} ({_last(out)}); it is not in the estimate.")
            return []
        try:
            got = json.loads(out or "[]")
        except ValueError:
            return []
        return got if isinstance(got, list) else []

    # static external addresses: a reserved one bills while it is not in use (a stopped VM's included)
    for a in read(["gcloud", "compute", "addresses", "list", *P], "the reserved IP addresses"):
        if isinstance(a, dict) and a.get("addressType", "EXTERNAL") == "EXTERNAL":
            s.keeps.append(((f"reserved IP {a.get('name')} ({a.get('address')}): releasing it would lose the "
                             f"address, so a pause keeps it"), _STATIC_IP_H * HOURS))
    # Cloud NAT: billed per VM using it, so nothing while the VM is stopped; the router itself is free
    for r in read(["gcloud", "compute", "routers", "list", *P], "the Cloud Routers"):
        if isinstance(r, dict) and r.get("nats"):
            s.keeps.append((f"Cloud NAT on router {r.get('name')}: no charge while no VM uses it", 0.0))

    def du(b: str) -> Optional[float]:
        rc, out = _timed(run, ["gcloud", "storage", "du", "--summarize", f"gs://{b}", "--project", project], 45)
        try:
            return float(out.split()[0]) if rc == 0 and out.split() else None
        except ValueError:
            return None

    def versions(n: str) -> Optional[int]:
        rc, out = run(["gcloud", "secrets", "versions", "list", n, "--filter", "state:ENABLED", *P])
        try:
            return len(json.loads(out or "[]")) if rc == 0 else None
        except ValueError:
            return None
    buckets = [str(b["name"]) for b in read(["gcloud", "storage", "buckets", "list", *P], "the buckets")
               if isinstance(b, dict) and b.get("name")]
    secrets = [str(x.get("name", "")).rsplit("/", 1)[-1] for x in read(["gcloud", "secrets", "list", *P],
                                                                        "the secrets") if isinstance(x, dict)]
    with ThreadPoolExecutor(max_workers=8) as pool:      # a few dozen reads: side by side, so a plan stays quick
        sizes = list(pool.map(du, buckets))
        counts = list(pool.map(versions, secrets))
    if buckets:
        known = [n for n in sizes if n is not None]
        s.partial |= len(known) != len(sizes)
        gb = sum(known) / 1e9
        s.keeps.append((f"{len(buckets)} buckets, {gb:,.2f} GB" + ("" if len(known) == len(sizes) else
                        " (some could not be sized)"), gb * _GCS_GB))
    s.keeps.append((f"Datastore, by what it holds (${_DATASTORE_GB}/GB a month after 1 GB free)", None))
    repos = read(["gcloud", "artifacts", "repositories", "list", *P], "the container images")
    if repos:
        gb = sum(_gb(r.get("sizeBytes")) for r in repos if isinstance(r, dict))
        s.keeps.append((f"container images (Artifact Registry), {gb:,.2f} GB in {len(repos)} repositories",
                        max(0.0, gb - _AR_FREE_GB) * _AR_GB))
    if secrets:
        n = sum(c for c in counts if c)
        s.partial |= any(c is None for c in counts)
        s.keeps.append((f"{n} secret versions in {len(secrets)} secrets"
                        + ("" if all(c is not None for c in counts) else " (some could not be counted)"),
                        n * _SECRET_VERSION))
    jobs = read(["gcloud", "scheduler", "jobs", "list", "--location", region, *P], "the Cloud Scheduler jobs")
    if jobs:
        ours = {p.name for p in s.parts if p.kind == "scheduler"}
        others = sum(str(j.get("name") or "").rsplit("/", 1)[-1] not in ours for j in jobs if isinstance(j, dict))
        calls = ("their calls fail while paused" if not ours else "a paused job costs what a running one does"
                 + (f"; if any of the {others} not made by arann calls this archive, that call fails while paused" if others else ""))
        s.keeps.append((f"{len(jobs)} Cloud Scheduler job{'' if len(jobs) == 1 else 's'} ({calls})",
                        max(0, len(jobs) - _SCHEDULER_FREE) * _SCHEDULER_JOB))
    queues = read(["gcloud", "tasks", "queues", "list", "--location", region, *P], "the Cloud Tasks queues")
    if queues:
        s.keeps.append((f"{len(queues)} Cloud Tasks queues: billed per task, nothing while idle", 0.0))


# ── doing it ─────────────────────────────────────────────────────────────────────────────────────────

def _new_record(s: Survey, by: str) -> dict:
    return {"format": FORMAT, "deployment": s.deployment, "project": s.project, "state": "pausing",
            "since": _now(), "by": by,
            "parts": [{"kind": p.kind, "name": _key(p)[1], "before": p.before}
                      for p in s.parts if not p.paused]}


def _key(p: Part) -> tuple:
    return (p.kind, "app" if p.kind == "appengine" else p.name)


OnPart = Callable[[Part, int, int], None]                # called just before each part: (part, its number, of how many)


def pause(data: Path, s: Survey, *, run: Run, app_serving: AppServing, say: Callable[[str], None] = print,
          by: str = "arann pause", on_part: OnPart = lambda p, n, of: None) -> dict:
    """Stop each part not yet stopped, App Engine first, the VM last. The record is written before the first
    change; a failure leaves it ("pausing"), so running pause again continues and resume brings back what
    stopped."""
    from . import autopause
    rec, keeper = s.record, autopause.there(data)
    if rec is None:
        if s.paused():
            say(f"{s.deployment}'s cloud side is already stopped, and arann did not stop it: nothing to do.")
            return {"state": "not-paused-by-arann"}
        rec = _new_record(s, by)
    else:
        known = {(x.get("kind"), x.get("name")) for x in rec["parts"]}
        rec["parts"] += [{"kind": p.kind, "name": _key(p)[1], "before": p.before}
                         for p in s.parts if _key(p) not in known and not p.paused]
        rec["state"] = "pausing"
    todo = s.todo("pause")
    if keeper:                                   # it may be asleep now, and may be starting: either way the pause is its owner's
        for p in s.parts:
            if p.kind == "vm" and p not in todo:
                todo.append(p)
                if _key(p) not in {(x.get("kind"), x.get("name")) for x in rec["parts"]}:
                    rec["parts"].append({"kind": p.kind, "name": _key(p)[1], "before": p.before})
    # Recorded here first: a pause cut off right after it told the keeper is then seen, and Resume takes both back
    _write(data, rec)
    try:
        _tell_keeper(autopause.owner_paused, data, s, run)      # before the first change, so that it wakes nothing after it
    except PauseError:
        if s.record is None:                                    # nothing was stopped and nobody was told: no pause
            path(data).unlink(missing_ok=True)
        raise
    for n, p in enumerate(todo, 1):
        on_part(p, n, len(todo))
        say(f"  {p.name}: {p.pause_does}…")
        _do(p, p.pause_argv(s), "USER_DISABLED", s, run, app_serving, data, rec, verb="pause")
    rec["state"], rec["paused_at"] = "paused", _now()
    _write(data, rec)
    say(f"{s.deployment}'s cloud side is paused. Start it with: arann resume {s.deployment} --target gcp")
    return {"state": "paused"}


def _tell_keeper(tell: Callable, data: Path, s: Survey, run: Run) -> None:
    from .autopause import AutoPauseError
    try:
        tell(data, s.project, run)
    except AutoPauseError as e:
        raise PauseError(str(e)) from None


def resume(data: Path, s: Survey, *, run: Run, app_serving: AppServing, say: Callable[[str], None] = print,
           on_part: OnPart = lambda p, n, of: None) -> dict:
    """Start each part the pause stopped (Survey.todo), the VM first, App Engine last, restoring the recorded
    values. The record goes once all have started (health is then the caller's to wait for)."""
    todo = s.todo("resume")
    rec = s.record
    if rec is None:
        if not todo:
            from . import autopause
            _tell_keeper(autopause.owner_resumed, data, s, run)      # a pause cut off right after it told the keeper
            say(f"{s.deployment}'s cloud side is not paused: nothing to start.")
            return {"state": "running"}
        rec = {"format": FORMAT, "deployment": s.deployment, "project": s.project, "state": "resuming",
               "since": _now(), "by": "found stopped",
               "parts": [{"kind": p.kind, "name": _key(p)[1], "before": p.before} for p in todo]}
    left = [p.name for p in s.parts if p.kind == "run" and s.record is None and p.now.startswith("ingress internal")]
    rec["state"] = "resuming"
    _write(data, rec)
    for n, p in enumerate(todo, 1):
        on_part(p, n, len(todo))
        say(f"  {p.name}: {p.start_does}…")
        _do(p, p.start_argv(s), str(p.before.get("servingStatus") or "SERVING"), s, run, app_serving, data, rec,
            verb="start")
    _check_connector_users(s, run, say)
    from . import autopause
    _tell_keeper(autopause.owner_resumed, data, s, run)
    path(data).unlink(missing_ok=True)
    (Path(data) / DRIFT).unlink(missing_ok=True)
    say(f"{s.deployment}'s cloud side is started.")
    if left:
        say(f"Still closed (ingress internal), and arann has no record of whether they were before: {', '.join(left)}. "
            f"If they should answer from outside, open each with `gcloud run services update <name> --region "
            f"{s.region} --project {s.project} --ingress all`.")
    return {"state": "started"}


def _wait_connector(s: Survey, name: str, run: Run, *, wait: float = 600.0,
                    sleep: Optional[Callable[[float], None]] = None, clock: Optional[Callable[[], float]] = None) -> None:
    """Until the connector is READY (CREATING is waited for, up to `wait`); anything else stops Start, the record
    kept."""
    sleep, clock = sleep or time.sleep, clock or time.monotonic
    deadline = clock() + wait
    while True:
        rc, out = run(["gcloud", "compute", "networks", "vpc-access", "connectors", "describe", name, "--region",
                       s.region, "--project", s.project, "--format", "value(state)"])
        st = out.strip() if rc == 0 else ""
        if st == "READY":
            return
        if st != "CREATING" or clock() >= deadline:
            raise PauseError(f"the VPC connector {name} is not READY ({st.lower() or _last(out)}); its settings stay "
                             f"recorded: run `arann resume {s.deployment} --target gcp` again")
        sleep(10)


def _check_connector_users(s: Survey, run: Run, say: Callable[[str], None], *, wait: float = 600.0,
                           sleep: Optional[Callable[[float], None]] = None,
                           clock: Optional[Callable[[], float]] = None) -> None:
    """Every connector the pause record holds is READY (waited for, up to `wait`), and each Cloud Run service that
    names it reports Ready. Anything else is an error: the record stays, so nothing is forgotten, and Start can be
    run again. (A service's Ready is its last reconcile, not a test of egress: the health wait after Start is what
    shows the archive answering.)"""
    sleep, clock = sleep or time.sleep, clock or time.monotonic
    ours = {n for (k, n) in ((x.get("kind"), x.get("name")) for x in (s.record or {}).get("parts") or []
                              if isinstance(x, dict)) if k == "connector"}
    for c in [p for p in s.parts if p.kind == "connector" and (p.name in ours or p in s.todo("resume"))]:
        _wait_connector(s, c.name, run, wait=wait, sleep=sleep, clock=clock)
        say(f"  {c.name}: READY")
        for p in [x for x in s.parts if x.kind == "run" and x.uses == c.name]:
            rc, out = run(["gcloud", "run", "services", "describe", p.name, "--region", s.region, "--project",
                           s.project, "--format", "json"])
            try:
                conds = ((json.loads(out or "{}").get("status") or {}).get("conditions") or []) if rc == 0 else []
            except ValueError:
                conds = []
            ready = next((x.get("status") for x in conds if isinstance(x, dict) and x.get("type") == "Ready"), None)
            if ready != "True":
                raise PauseError(f"Cloud Run {p.name} does not report Ready after its connector {c.name} came back; "
                                 f"run `arann resume {s.deployment} --target gcp` again")
            say(f"  {p.name}: service Ready (it names {c.name})")


def _do(p: Part, argv: Optional[list], serving: str, s: Survey, run: Run, app_serving: AppServing, data: Path,
        rec: dict, *, verb: str) -> None:
    try:
        if p.kind == "connector" and verb == "start":
            if p.now not in ("deleted", "creating"):
                raise PauseError(p.start_does)
            if p.now == "deleted":
                rc, out = run(argv)
                if rc != 0:
                    raise PauseError(_last(out))
            _wait_connector(s, p.name, run)              # READY before anything that egresses through it opens
        elif p.kind == "appengine":
            app_serving(s.project, serving)
        else:
            rc, out = run(argv)
            if rc != 0:
                raise PauseError(_last(out))
    except PauseError as e:
        _write(data, rec)
        again, other = ("pause", "resume") if verb == "pause" else ("resume", "pause")
        raise PauseError(f"{verb} stopped at {p.name}: {e}. What already changed stays as it is (recorded in "
                         f"{path(data)}): run `arann {again} {s.deployment} --target gcp` again to continue, or "
                         f"`arann {other} {s.deployment} --target gcp`") from None


def annotate(view: Optional[dict], data: Path) -> Optional[dict]:
    """A placement's cloud view (gcpplace.cloud_view) with `paused` ({state, since} or None) and `estimate` (the
    last plan's month, {running_usd, paused_usd, at} or None) added."""
    if view and not view.get("error") and view.get("parts"):
        view = {**view, "paused": state(data), "estimate": read_estimate(data)}
    return view


def live_probe(rpc_url: str, index_url: str) -> dict:
    """The two reads `where` and `resume` already make, kept short: does the chain answer at this machine's RPC
    (through the tunnel to the node VM), and does the index answer its /health on App Engine. {"chain", "index"}:
    True / False, or None when not read (no such address, or under pytest: a test passes its own probe)."""
    import os
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return {"chain": None, "index": None}
    return _probe(rpc_url, index_url)


def _probe(rpc_url: str, index_url: str) -> dict:
    """live_probe's two reads, side by side; anything that goes wrong in either is "not answering", never an
    error that would break `status` or `where`."""
    import urllib.request
    from concurrent.futures import ThreadPoolExecutor

    from .chain import rpc

    def chain() -> Optional[bool]:
        if not rpc_url:
            return None
        try:
            rpc(rpc_url, "system_chain", timeout=2.5)
            return True
        except Exception:  # noqa: BLE001 — not answering is the reading
            return False

    def index() -> Optional[bool]:
        if not index_url:
            return None
        try:
            with urllib.request.urlopen(index_url.rstrip("/") + "/health", timeout=4) as r:
                return r.status == 200
        except Exception:  # noqa: BLE001 — a bad answer (HTTPError, BadStatusLine, …) is not answering
            return False
    with ThreadPoolExecutor(2) as pool:
        c, i = pool.submit(chain), pool.submit(index)
        return {"chain": c.result(), "index": i.result()}


PROBE: Callable[[str, str], dict] = live_probe

_DRIFT = {"chain": "the chain's node VM is running (the chain answers)",
          "index": "App Engine is serving (the index answers)"}
#: a gcloud reading that says what a probe already said is left out (the probe's words are the ones the card knows)
_SUPERSEDES = {"vm": "chain", "appengine": "index"}
DRIFT = "gcp/pause-drift.json"
DRIFT_GCLOUD_TIMEOUT = 25.0     # each gcloud read of the live drift check (a hung gcloud must not hang `status`)
DRIFT_TTL = 60.0              # a status poll reuses the last reading this long; `where` always reads afresh
_SETTINGS = ("network", "range", "subnet", "machine_type", "min", "max")


def record_drift(s: Survey) -> list:
    """What differs from the pause record, judged from a survey: [{"part", "name", "what"}]. Only a record in state
    "paused" is judged (a pause that did not finish is `resume`'s to say). Each part that is running again, a Cloud
    Run service reopened by hand, a VPC connector made again by hand (or with other settings than the record), and
    anything running that the record never listed (a connector an older pause left)."""
    rec = s.record
    if not rec or rec.get("state") != "paused":
        return []
    ours = {(x.get("kind"), x.get("name")): x.get("before") or {} for x in rec.get("parts") or []
            if isinstance(x, dict)}
    out = []
    for p in s.parts:
        if p.paused:
            continue
        listed = _key(p) in ours
        if p.kind == "connector" and p.now == "deleting":
            continue                                  # on its way out: not something that bills for long
        if p.kind == "connector":
            if listed:
                diff = [f"{k} {ours[_key(p)].get(k)!s} -> {p.live.get(k)!s}" for k in _SETTINGS
                        if k in p.live and k in ours[_key(p)] and str(ours[_key(p)].get(k) or "") != str(p.live.get(k) or "")]
                what = (f"the VPC connector {p.name} exists again ({p.now}): made outside arann resume"
                        + (f", with other settings than the record ({'; '.join(diff)})" if diff else ", as recorded"))
            else:
                what = (f"the VPC connector {p.name} ({p.now}) is not in the pause record, so this pause did not "
                        "delete it: it bills")
        elif p.kind == "run" and p.now.startswith("ingress internal"):
            what = f"Cloud Run {p.name} is closed to outside traffic but keeps instances warm ({p.now}): it still bills"
        elif p.kind == "run":
            what = (f"Cloud Run {p.name} is open again ({p.now}), though the record has it closed" if listed else
                    f"Cloud Run {p.name} is open ({p.now}) and the pause record does not list it")
        elif p.kind == "scheduler":
            what = (f"the Cloud Scheduler job {p.name} runs again: it calls a service that is closed" if listed else
                    f"the Cloud Scheduler job {p.name} runs, and the pause record does not list it: its calls fail")
        elif p.kind == "vm":
            what = f"the node VM {p.name} is {p.now}"
        else:
            what = f"{p.name} is {p.now}"
        out.append({"part": p.kind, "name": p.name, "what": what})
    return out


DRIFT_STALE = 600.0           # a reading older than this is not answered as current while a refresh is awaited
DRIFT_PENDING = 120.0         # a refresh started this long ago is left to finish, not started again


def _at(rec: dict) -> list:
    return [rec.get("since"), rec.get("paused_at"), rec.get("state")]


def _cache_read(cache: Path, rec: dict) -> Optional[dict]:
    try:
        c = json.loads(cache.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(c, dict) or c.get("at") != _at(rec):
        return None
    return c


def _reading(c: dict) -> Optional[dict]:
    """The reading a cache file holds, its entries checked field by field (a hand-edited file never breaks `where`)."""
    if isinstance(c.get("drift"), list):
        return {"drift": [{"part": str(x["part"])[:20], "name": str(x.get("name") or "")[:80],
                           "what": str(x["what"])[:300]} for x in c["drift"]
                          if isinstance(x, dict) and isinstance(x.get("part"), str) and isinstance(x.get("what"), str)]}
    if isinstance(c.get("unread"), str):
        return {"unread": c["unread"][:300]}
    return None


def _fresh(c: dict, within: float) -> bool:
    try:
        return 0 <= time.time() - float(c.get("t")) < within
    except (TypeError, ValueError):
        return False


def _store(cache: Path, rec: dict, **fields) -> None:
    try:
        jr._write_atomic(cache, {"format": "arann-gcp-pause-drift/1", "at": _at(rec), **fields})
    except OSError:
        pass


def store_unread(data: Path, why: str) -> None:
    """A refresh that could not run says why, for the record as it stands (only a record that can be read)."""
    try:
        rec = read(data)
    except PauseError:
        return
    if rec and rec.get("state") == "paused":
        _store(Path(data) / DRIFT, rec, t=time.time(), unread=why[:300])


def spawn_refresh(data: Path, placement: dict) -> None:           # pragma: no cover - the real thing
    """Read the project in a process of its own, detached: `arann status --json` answers in well under the console's
    30 s kill however slow gcloud is, and a killed status never leaves gcloud children behind it."""
    import subprocess
    import sys
    dep = str(placement.get("deployment") or "")
    if not dep:
        return
    subprocess.Popen([sys.executable, "-m", "arann", "gcp-drift", dep], stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)


SPAWN: Callable[[Path, dict], None] = spawn_refresh


def read_project(data: Path, placement: dict, rec: dict, run: Optional[Run] = None) -> dict:
    """The gcloud reading itself (reads only), written to the cache either way; {"drift": [...]} or {"unread": why}."""
    base = run or gcloud_runner(placement)
    quick = lambda argv: _timed(base, argv, DRIFT_GCLOUD_TIMEOUT)  # noqa: E731
    cache = Path(data) / DRIFT
    try:
        got = {"drift": record_drift(survey(placement, quick, record=rec, audit=False))}
    except Exception as e:  # noqa: BLE001 — a project that cannot be read now is "not checked", never a broken status
        got = {"unread": str(e)[:300]}
    _store(cache, rec, t=time.time(), **got)
    return got


def judge(data: Path, placement: dict, *, run: Optional[Run] = None, ttl: float = 0.0) -> dict:
    """Compare the project with the pause record: {"drift": [...]} or {"unread": why}.
    `ttl` 0 (`arann where`, a person waiting): read now. `ttl` > 0 (the status poll, which the console kills at 30 s):
    never read here: a reading that fresh is reused, otherwise a detached refresh is started (once per
    DRIFT_PENDING) and the last reading, or "being read", is answered meanwhile."""
    try:
        rec = read(data)
    except PauseError as e:
        return {"unread": str(e)}
    if not rec or rec.get("state") != "paused":
        return {"drift": []}
    if ttl <= 0:
        return read_project(data, placement, rec, run)
    cache = Path(data) / DRIFT
    c = _cache_read(cache, rec)
    if c is not None and _fresh(c, ttl) and _reading(c) is not None:
        return _reading(c)
    if c is None or not _fresh({"t": c.get("pending")}, DRIFT_PENDING):
        c = _cache_read(cache, rec)              # again: a refresh may have landed since
        if c is not None and _fresh(c, ttl) and _reading(c) is not None:
            return _reading(c)
        _store(cache, rec, pending=time.time(), **{k: c[k] for k in ("t", "drift", "unread") if c and k in c})
        try:
            SPAWN(Path(data), placement)
        except Exception:  # noqa: BLE001 — no refresh could start: the last reading ages out below
            pass
        c2 = _cache_read(cache, rec)
        if c2 is not None and _fresh(c2, ttl) and _reading(c2) is not None:
            return _reading(c2)                  # a refresh that finished at once (a test's, or a very quick one)
        c = c2 or c
    old = _reading(c) if c else None
    if old is not None and "drift" in old and _fresh(c, DRIFT_STALE):
        return old                               # the last reading, a little stale, until the refresh lands
    if old is not None and "unread" in old:
        return old                               # why the last read failed, until the refresh lands
    return {"drift": [], "pending": True}        # nothing to say yet: the card shows what it showed before


def with_drift(view: Optional[dict], rpc_url: str, *, probe: Optional[Callable[[str, str], dict]] = None,
               deep: Optional[Callable[[], dict]] = None) -> Optional[dict]:
    """A paused view with `drift` added: what is live again although the record says it is stopped (someone started
    it outside `arann resume`). The chain and index probes are cheap; `deep` (see `judge`) also reads the project, so
    it catches a Cloud Run service reopened or a connector made again by hand. [] when all is as recorded; absent
    when not paused. `drift_unread` says why the project could not be read."""
    if not view or ((view.get("paused") or {}).get("state")) != "paused":
        return view
    on = {p.get("part"): p for p in view.get("parts") or []}
    try:
        got = (probe or PROBE)(rpc_url if "chain" in on else "",
                               str((on.get("index") or {}).get("address") or "") if "index" in on else "")
    except Exception:  # noqa: BLE001 — a probe that fails reads as nothing drifted, never as a broken status
        got = {}
    found = [{"part": k, "what": _DRIFT[k]} for k in ("chain", "index") if k in on and got.get(k) is True]
    extra: dict = {}
    if deep is not None:
        try:
            d = deep()
        except Exception as e:  # noqa: BLE001
            d = {"unread": str(e)[:300]}
        deeper = [x for x in d.get("drift") or [] if isinstance(x, dict)]
        extra["drift_pending"] = bool(d.get("pending"))
        said = {x["part"] for x in found}
        found = found + [x for x in deeper if _SUPERSEDES.get(x.get("part")) not in said]
        if d.get("unread"):
            extra["drift_unread"] = str(d["unread"])
    return {**view, "drift": found, **extra}


def write_estimate(data: Path, s: "Survey") -> None:
    """The month this plan priced (only a plan that read the prices: Survey.audited)."""
    if s.audited:
        jr._write_atomic(Path(data) / ESTIMATE, {"format": "arann-gcp-pause-estimate/1", "at": _now(),
                                                 "running_usd": round(s.saves_usd + s.keeps_usd, 2),
                                                 "paused_usd": round(s.keeps_usd, 2), "partial": bool(s.partial)})


def read_estimate(data: Path) -> Optional[dict]:
    try:
        body = json.loads((Path(data) / ESTIMATE).read_text())
    except (OSError, ValueError):
        return None
    num = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v < 1e6  # noqa: E731
    if not isinstance(body, dict) or not num(body.get("running_usd")) or not num(body.get("paused_usd")):
        return None
    return {"running_usd": body["running_usd"], "paused_usd": body["paused_usd"], "at": str(body.get("at") or ""),
            "partial": body.get("partial") is True}


def _refuse_under_tests() -> None:
    """A test never reaches a real project: the real gcloud and the App Engine switch refuse under pytest (tests pass
    their own fakes)."""
    import os
    if os.environ.get("PYTEST_CURRENT_TEST"):
        raise PauseError("refusing to call the real gcloud from a test: pass a fake runner")


def gcloud_runner(placement: dict) -> Run:                    # pragma: no cover - the real thing
    """gcloud as the apply ran it: the same binary and account the placement recorded, non-interactive."""
    import os
    import subprocess
    env = {**os.environ, "CLOUDSDK_CORE_DISABLE_PROMPTS": "1",
           **({"CLOUDSDK_CORE_ACCOUNT": placement["account"]} if placement.get("account") else {})}
    gbin = placement.get("gcloud") or "gcloud"
    _refuse_under_tests()

    def run(argv: list, timeout: float = 900) -> tuple[int, str]:
        argv = [gbin, *argv[1:]] if argv and argv[0] == "gcloud" else list(argv)
        try:
            p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL, env=env)
        except subprocess.TimeoutExpired:
            return 124, f"gcloud did not answer within {int(timeout)} s"
        return p.returncode, (p.stdout if p.returncode == 0 else p.stdout + p.stderr)
    return run


# ── App Engine's serving switch (no gcloud command exists for it) ────────────────────────────────────

def app_serving(project: str, status: str, *, gcloud_bin: str = "gcloud", account: Optional[str] = None,
                wait: float = 300.0) -> None:                    # pragma: no cover - the real thing
    """apps.patch servingStatus, with an access token from the person's own gcloud login, then wait until
    `gcloud app describe` shows it. The token stays in this function."""
    import os
    import subprocess
    import urllib.error
    import urllib.request
    env = {**os.environ, **({"CLOUDSDK_CORE_ACCOUNT": account} if account else {})}
    _refuse_under_tests()
    if status not in ("SERVING", "USER_DISABLED"):
        raise PauseError(f"not an App Engine serving status: {status}")
    p = subprocess.run([gcloud_bin, "auth", "print-access-token"], capture_output=True, text=True, timeout=60,
                       stdin=subprocess.DEVNULL, env=env)
    if p.returncode != 0:
        raise PauseError("gcloud could not give an access token for your login (run `gcloud auth login`)")
    req = urllib.request.Request(
        f"https://appengine.googleapis.com/v1/apps/{project}?updateMask=servingStatus", method="PATCH",
        data=json.dumps({"servingStatus": status}).encode(),
        headers={"Authorization": "Bearer " + p.stdout.strip(), "Content-Type": "application/json"})
    del p
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            r.read()
    except urllib.error.HTTPError as e:
        try:
            why = json.loads(e.read() or b"{}").get("error", {}).get("message") or e.reason
        except ValueError:
            why = e.reason
        raise PauseError(f"App Engine refused ({e.code}): {why}") from None
    except OSError as e:
        raise PauseError(f"App Engine could not be reached ({e})") from None
    deadline = time.monotonic() + wait
    while True:
        q = subprocess.run([gcloud_bin, "app", "describe", "--project", project, "--format", "value(servingStatus)"],
                           capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL, env=env)
        if q.returncode == 0 and q.stdout.strip() == status:
            return
        if time.monotonic() > deadline:
            raise PauseError(f"App Engine did not show {status} within {int(wait)} s")
        time.sleep(5)
