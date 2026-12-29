"""The chain's node and runtime, built from Metarium's source on a temporary VM in the person's OWN project.

Three jobs, each one VM that runs skills/metarium-chain-deployment/assets/node-build.sh and is deleted when done:

  build   one Metarium commit, for one chain name: the linux-x86_64 node, the runtime Wasm, the chain's manifest, the
          public dev spec, the source of that commit, and a record with the sha256 of each. It can be run again for a
          LATER commit: that is another build with its own id and record. Nothing here touches a running chain.
  raw     the chain's own PUBLIC spec (made on this machine by `chain.patch_spec`) turned into the raw spec by the node
          a build made. For a machine with no metarium-node of its own.
  try     a COPY of the chain's state with a newer runtime in it (chainrehearsal.py), started once with that build's
          node, connected to nothing: does it migrate, make blocks and finalise them, with every record still there?

NOTHING SECRET GOES THERE. The VM gets a commit, a name, object names and hashes, and (raw) the public spec. The words,
the validator's seeds, the keystore and the p2p key are made and stay on this machine (`write_node_key`). The VM's own
account may read and create objects under builds/ in the artifacts bucket and nothing else.

Everything lands in gs://<artifacts>/builds/<id>/ and, checked against the record, in $data/gcp/builds/<id>/, beside
`job.json` (what was asked, and open | done | failed). An open job is continued by asking for it again, never made
twice; a failed one keeps its id and its log, and the next try is a new job.

The plan is an `arann apply` plan (gcprender.GcpPlan, gcpapply.Apply): the doctor first, the price and a yes before
anything is made, a journal, and arann's own record of what it made, so a later apply finds the network and bucket
made here instead of refusing them.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Optional

from . import chain, gcpapply, journal as jr
from .gcprender import HOURS, PRICE, PRICED_REGION, GcpPlan, GcpSettings, Item, RenderError, names, render
from .manifest import Manifest

FORMAT = "arann-node-build-job/1"
RECORD_FORMAT = "arann-node-build/1"           # node-build.sh writes it
SCRIPT = "skills/metarium-chain-deployment/assets/node-build.sh"
WASM = "runtime.compact.compressed.wasm"
BUILD_FILES = ("dev-spec.json", "manifest.toml", "node", WASM, "source.tar.gz")
RAW_FILES = ("spec.raw.json",)
TRY_FILES = ("rehearsal.json",)
FILES = {"build": BUILD_FILES, "raw": RAW_FILES, "try": TRY_FILES}
#: the VM deletes itself after this long, whatever arann does
LIMIT_HOURS = {"build": 3, "raw": 1, "try": 1}
MACHINE = {"build": "e2-standard-8", "raw": "e2-medium", "try": "e2-standard-2"}
DISK_GB = {"build": 100, "raw": 20, "try": 30}
POLL = 20.0
CHAIN_RECORD = "build.json"                    # in the chain's folder: the build its genesis was made from
_COMMIT = re.compile(r"[0-9a-f]{40}")
_NAME = re.compile(r"[a-z][a-z0-9-]{0,62}")
_ABSENT = re.compile(r"matched no objects|not found|\b404\b|No URLs matched", re.I)

Run = Callable[[list], "tuple[int, str]"]


class BuildFailed(gcpapply.ApplyError):
    """The job is over and did not produce what was asked; asking again makes a new job."""
    vm_left = False                             # its VM could not be deleted


@dataclass(frozen=True)
class Job:
    kind: str                          # build | raw | try
    id: str
    deployment: str
    project: str
    region: str
    zone: str
    machine_type: str
    commit: str
    spec_name: str
    state: str = "open"                # open | done | failed
    build: Optional[str] = None        # raw, try: the build whose node it uses
    node_sha256: Optional[str] = None  # raw, try
    spec_sha256: Optional[str] = None  # raw, try
    why: Optional[str] = None          # failed: what happened
    vm_left: bool = False              # closed, but its VM could not be deleted then: tried again next time

    @property
    def vm(self) -> str:
        return f"arann-{self.deployment}-{self.kind}-{re.split('-(?:raw|try)-', self.id)[-1]}"

    @property
    def prefix(self) -> str:
        return f"builds/{self.id}"

    def settings(self) -> GcpSettings:
        return GcpSettings(project=self.project, region=self.region, zone=self.zone)

    def bucket(self) -> str:
        return names(self.deployment, self.settings())["artifacts"]

    def url(self, name: str) -> str:
        return f"gs://{self.bucket()}/{self.prefix}/{name}"


# ---- the jobs on this machine ----------------------------------------------------------------------------------

def folder(data: Path, job_id: str) -> Path:
    return Path(data) / "gcp" / "builds" / job_id


def _save(data: Path, job: Job) -> Job:
    jr._write_atomic(folder(data, job.id) / "job.json", {"format": FORMAT, **job.__dict__})
    return job


def _close(data: Path, job: Job, state: str, why: Optional[str] = None, *, vm_left: bool = False) -> Job:
    return _save(data, Job(**{**job.__dict__, "state": state, "why": why, "vm_left": vm_left}))


def jobs(data: Path, kind: str = "build") -> list[Job]:
    """Every job of this kind, oldest first."""
    out = []
    for p in (Path(data) / "gcp" / "builds").glob("*/job.json"):
        try:
            body = json.loads(p.read_text())
            if body.pop("format", None) != FORMAT:
                raise ValueError("another format")
            job = Job(**body)
        except (OSError, ValueError, TypeError, AttributeError) as e:
            raise gcpapply.ApplyError(f"{p} is not a build arann recorded ({e})") from None
        if job.kind == kind:
            out.append((p.stat().st_mtime, job))
    return [j for _, j in sorted(out, key=lambda x: (x[0], x[1].id))]


def record(data: Path, job: Job) -> dict:
    """The build's own record, as checked when it was fetched."""
    return json.loads((folder(data, job.id) / "record.json").read_text())


def chain_build(root: Path) -> Optional[dict]:
    """{build, commit, spec_name, node, node_sha256, …}: the build this chain's genesis was made from, or None."""
    try:
        body = json.loads((Path(root) / CHAIN_RECORD).read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        raise gcpapply.ApplyError(f"cannot read {Path(root) / CHAIN_RECORD}: {e}") from None
    if not isinstance(body, dict) or not all(isinstance(body.get(k), str) for k in ("project", "node", "node_sha256",
                                                                                    "spec_name")):
        raise gcpapply.ApplyError(f"{Path(root) / CHAIN_RECORD} is damaged: it does not name the build this chain was "
                                  f"made from")
    return body


def _new_id(data: Path, stem: str, kind: str) -> str:
    taken = [int(j.id.rsplit("-", 1)[1]) for j in jobs(data, kind) if j.id.rsplit("-", 1)[0] == stem]
    return f"{stem}-{max(taken, default=0) + 1}"


def _checked(job: Job) -> Job:
    if len(job.vm) > 63:
        raise RenderError(f"the VM name {job.vm} is longer than 63 characters; choose a shorter deployment name")
    job.bucket()                                # refuses a name too long for a bucket
    return job


def build_job(data: Path, s: GcpSettings, *, deployment: str, commit: str, spec_name: str,
              machine_type: Optional[str] = None) -> Job:
    """The build of `commit` for a chain named `spec_name`: the finished one, the open one, or a new one (which is not
    saved until it is run). Two commits are always two builds."""
    if not _COMMIT.fullmatch(commit or ""):
        raise RenderError("a build is of ONE Metarium commit: give all 40 hex characters (a branch can move)")
    if not _NAME.fullmatch(spec_name or ""):
        raise RenderError(f"{spec_name!r} is not a chain name: lower-case letters, digits and '-', starting with a letter")
    same = [j for j in jobs(data) if (j.commit, j.spec_name, j.project) == (commit, spec_name, s.project)]
    for state in ("done", "open"):
        for j in reversed(same):
            if j.state == state:
                return j
    return _checked(Job(kind="build", id=_new_id(data, commit[:8], "build"), deployment=deployment, project=s.project,
                        region=s.region, zone=s.node_zone, machine_type=machine_type or MACHINE["build"], commit=commit,
                        spec_name=spec_name))


def raw_job(data: Path, build: Job, spec: str, kind: str = "raw") -> Job:
    """The job that turns this public spec into the raw one, with `build`'s node; or (`try`) starts it once."""
    sha = hashlib.sha256(spec.encode()).hexdigest()
    same = [j for j in jobs(data, kind) if j.spec_sha256 == sha and j.build == build.id]
    for j in reversed(same):
        if j.state != "failed":
            return j
    return _checked(Job(kind=kind, id=_new_id(data, f"{build.id}-{kind}-{sha[:8]}", kind), deployment=build.deployment,
                        project=build.project, region=build.region, zone=build.zone, machine_type=MACHINE[kind],
                        commit=build.commit, spec_name=build.spec_name, build=build.id,
                        node_sha256=record(data, build)["files"]["node"]["sha256"], spec_sha256=sha))


# ---- the plan --------------------------------------------------------------------------------------------------

def plan(m: Manifest, job: Job) -> GcpPlan:
    """What the job runs, item by item. Pure. The items every deployment shares (the APIs, the network, the artifacts
    bucket) are the apply plan's own commands, so whichever runs first, the other finds them already made."""
    import dataclasses
    s, dep = job.settings(), m.deployment
    n = names(dep, s)
    P = ("--project", s.project)
    out = GcpPlan(deployment=dep, settings=s, to_gcp=[], stays={}, build={"id": job.id, "kind": job.kind})
    if job.kind == "build":
        gm = dataclasses.replace(m, services=tuple(dataclasses.replace(x, where="gcp" if x.name == "chain" else "local")
                                                   for x in m.services))
        theirs = {i.id: i for i in render(gm, s, all_to_gcp=False).items}
        bucket = f"gs://{n['artifacts']}"
        who = f"serviceAccount:{n['sa']('nodebuild')}"
        only = (f"^:^title=arann-builds-only:expression=resource.name.startsWith("
                f"\"projects/_/buckets/{n['artifacts']}/objects/builds/\")")
        # every other grant on this bucket must say `--condition None` (gcprender's artifacts item does)
        out.items += [
            theirs["apis"], theirs["default-accounts"], theirs["network"],
            Item("sa-nodebuild", "a service account of its own for the build VM",
                 (("gcloud", "iam", "service-accounts", "create", "arann-nodebuild", "--display-name",
                   f"arann {dep} node build", *P),), creates=n["sa"]("nodebuild"), after=("apis",),
                 note="it can read no secret, and gets nothing on the project"),
            Item("build-bucket", "the private artifacts bucket, where the build VM may only add files under builds/",
                 (*theirs["artifacts"].argvs[:2],
                  *(("gcloud", "storage", "buckets", "add-iam-policy-binding", bucket, "--member", who, "--role", role,
                     "--condition", only, *P) for role in ("roles/storage.objectCreator", "roles/storage.objectViewer"))),
                 creates=bucket, after=("sa-nodebuild",),
                 note="it can never replace or delete a file, nor reach anything outside builds/")]
    out.items.append(_vm_item(job, n, P, str(folder(m.data, job.id) / "spec.json")))
    out.notes.append("the VM is deleted as soon as its files are checked, and deletes itself after "
                     f"{LIMIT_HOURS[job.kind]} hour(s) whatever happens to this machine")
    return out


def _vm_item(job: Job, n: dict, P: tuple, spec: str) -> Item:
    hours, disk = LIMIT_HOURS[job.kind], DISK_GB[job.kind]
    rate = PRICE.get(f"{job.machine_type}/h")
    hourly = disk * PRICE["pd-balanced/GB"] / HOURS + (PRICE["external-ip/h"] if job.kind == "build" else 0)
    here = job.region == PRICED_REGION
    meta = {"build-mode": job.kind, "build-bucket": n["artifacts"], "build-prefix": job.prefix}
    first: tuple = ()
    if job.kind == "build":
        title = f"build the node and runtime of Metarium {job.commit[:12]} for the chain {job.spec_name}"
        meta |= {"build-commit": job.commit, "build-spec-name": job.spec_name}
        # a public address to reach GitHub and crates.io from; the network lets nothing in (its rules name other tags)
        net: tuple = ()
        makes = "the node, the runtime Wasm, the manifest, the dev spec and the source"
    else:
        title = "turn your chain's public spec into the raw one, with the node that was built"
        meta |= {"build-node": f"builds/{job.build}/node", "build-node-sha256": job.node_sha256,
                 "build-spec-sha256": job.spec_sha256}
        first = (("gcloud", "storage", "cp", spec, job.url("spec.json"), *P),)
        net = ("--no-address",)                 # it reaches Cloud Storage alone
        makes = "the raw chain spec"
        if job.kind == "try":
            title = "try the new runtime on a copy of your chain, on a machine connected to nothing"
            makes = "a report of how the copy ran"
    vm = ("gcloud", "compute", "instances", "create", job.vm, "--zone", job.zone, "--machine-type", job.machine_type,
          "--network", n["network"], "--subnet", n["subnet"], *net, "--image-family", "debian-12", "--image-project",
          "debian-cloud", "--boot-disk-size", f"{disk}GB", "--boot-disk-type", "pd-balanced", "--service-account",
          n["sa"]("nodebuild"), "--scopes", "https://www.googleapis.com/auth/devstorage.read_write",
          "--max-run-duration", f"{hours}h", "--instance-termination-action", "DELETE", "--shielded-secure-boot",
          "--shielded-vtpm", "--shielded-integrity-monitoring", "--labels", n["labels"], "--metadata",
          ",".join(f"{k}={v}" for k, v in meta.items()), "--metadata-from-file", f"startup-script={SCRIPT}", *P)
    return Item(f"{job.kind}-vm", title, (*first, vm, ("arann", "build-wait", job.id)),
                creates=f"a temporary VM {job.vm}, and {makes} in {job.url('')}",
                once_usd=None if rate is None else (rate + hourly) * hours, once_about=not here,
                after=("build-bucket", "network"),
                note=f"the price is for the full {hours} hour(s) after which the VM deletes itself; arann deletes it as "
                     f"soon as it is done. Only public values go to it: no words, no seed, no key"
                     + ("" if rate else f". arann has no price for {job.machine_type}")
                     + ("" if here or rate is None else f". The price is {PRICED_REGION}'s; {job.region}'s differs"))


# ---- running it --------------------------------------------------------------------------------------------------

@contextlib.contextmanager
def _one_build(data: Path):
    """One arann at a time over this deployment's builds. The kernel drops the lock when the process dies."""
    import fcntl
    at = Path(data) / "gcp" / "builds"
    at.mkdir(parents=True, exist_ok=True)
    fd = os.open(at / ".run.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise gcpapply.Busy("another arann is running a build for this deployment right now; let it finish "
                                "first") from None
        yield
    finally:
        os.close(fd)


def run_job(m: Manifest, job: Job, *, apply: Callable[..., "gcpapply.Apply"], spec: Optional[str] = None,
            run: Run = gcpapply.gcloud, sleep: Callable[[float], None] = time.sleep,
            clock: Callable[[], float] = time.monotonic, say: Callable[[str], None] = print) -> Job:
    """Run (or continue) the job to its checked files. `apply(plan, builder=…)` makes the Apply that asks and journals.
    A lost connection or a kill leaves the job open; a failed build closes it; and one whose VM was certainly never made
    (a no, no quota for the machine) is forgotten, so the next try may ask for another machine or zone. A job already
    done only finishes what was left over: its journal, a VM that could not be deleted, a file missing here."""
    with _one_build(m.data):
        job = next((j for j in jobs(m.data, job.kind) if j.id == job.id), job)       # as it is now, under the lock
        tidy(m, run=run, say=say)
        if job.state == "done":
            ensure(m.data, job, FILES[job.kind], run=run)
            return next(j for j in jobs(m.data, job.kind) if j.id == job.id)
        if job.state == "failed":
            raise gcpapply.ApplyError(f"{job.id} failed earlier ({job.why}); run the same command again for a new one")
        if (folder(m.data, job.id) / "job.json").exists():
            say(f"  continuing {job.id} ({job.machine_type} in {job.zone})")
        p = plan(m, job)
        current = jr.open_move(m.data)
        if current is not None and not _is_ours(current, p):
            raise gcpapply.ApplyError(f"{current.move_id} is open for {m.deployment}; finish it, or close it with "
                                      f"`arann apply {m.deployment} --abandon`, before a build")
        if spec is not None:
            at = folder(m.data, job.id) / "spec.json"
            at.parent.mkdir(parents=True, exist_ok=True)
            at.write_text(spec)
        _save(m.data, job)
        try:
            apply(p, builder=lambda cmd: collect(m.data, job, run=run, sleep=sleep, clock=clock, say=say)).run_all()
        except BuildFailed as e:
            _close(m.data, job, "failed", str(e)[:1000], vm_left=e.vm_left)
            _close_journal(m.data, p)
            raise
        except gcpapply.Busy:
            raise                                # someone else's run: nothing here is ours to close
        except gcpapply.ApplyError:
            _settle(m.data, job, p, run)
            raise
        return next(j for j in jobs(m.data, job.kind) if j.id == job.id)


def _settle(data: Path, job: Job, p: GcpPlan, run: Run) -> None:
    """The run stopped. Forget the job only when its VM is certainly not there: a create whose answer was lost may have
    made one, and it bills. Otherwise the job stays open and the next run finds the VM again."""
    vm = next(list(a) for a in p.items[-1].argvs if a[1:4] == ("compute", "instances", "create"))
    ledger, key = gcpapply.Ledger(data, job.project), gcpapply.resource_key(vm)
    claim = ledger.resource(key)
    if claim is not None:
        if claim.get("state") == "made":         # it answered; its record may be in the bucket even if it is gone
            return
        try:
            if _vm_status(run, job) is not None:
                return
        except OSError:
            return
        ledger.set_resource(key, None)
    with contextlib.suppress(gcpapply.Busy):
        _close_journal(data, p)
        (folder(data, job.id) / "job.json").unlink(missing_ok=True)


def tidy(m: Manifest, *, run: Run = gcpapply.gcloud, say: Callable[[str], None] = print) -> None:
    """Finish what closed jobs left: a VM that could not be deleted, and the journal of a job that is done (a stop
    between the two)."""
    everything = [j for kind in FILES for j in jobs(m.data, kind)]
    for job in everything:
        if job.vm_left and _delete_vm(run, job, say):
            _save(m.data, Job(**{**job.__dict__, "vm_left": False}))
    current = jr.open_move(m.data)
    for job in everything:
        if current is None or job.state != "done":
            continue
        if _is_ours(current, plan(m, job)):
            with gcpapply._one_run(current):
                for name in current.step_names():
                    if current.state(name) == "done":
                        continue
                    if current.state(name) not in ("running", "waiting-for-word"):
                        current.start(name)
                    current.finish(name, {"carried": f"{job.id} is done: its files are here and checked"})
            current = None


def _is_ours(j: jr.Journal, p: GcpPlan) -> bool:
    return (j.body.get("direction") == gcpapply.DIRECTION
            and j.agreement_fingerprint == jr.fingerprint(gcpapply.agreement(p)))


def _close_journal(data: Path, p: GcpPlan) -> None:
    """Close this job's own journal, never another apply's. What it made (the network, the bucket) stays, and stays
    recorded as arann's."""
    j = jr.open_move(data)
    if j is not None and _is_ours(j, p):
        gcpapply.abandon(data)


def _read(run: Run, job: Job, name: str) -> Optional[str]:
    """An object's text; None when it is certainly not there; raises OSError when that cannot be told."""
    rc, out = run(["gcloud", "storage", "cat", job.url(name), "--project", job.project])
    if rc == 0:
        return out
    if _ABSENT.search(out):
        return None
    raise OSError(gcpapply._last(out))


def _says_no_vm(job: Job, out: str) -> bool:
    """Google says THIS VM does not exist. "The project (or the zone) was not found" is what another Google account may
    be told while the VM runs, so only an answer that names the VM counts."""
    return bool(re.search(rf"/instances/{re.escape(job.vm)}' was not found", out or ""))


def _plain(text: str, n: int = 300) -> str:
    """Text that a VM wrote, for a terminal: printable characters only, one line, cut at `n`."""
    return "".join(ch if ch.isprintable() else " " for ch in str(text))[:n].strip()


def _vm_status(run: Run, job: Job) -> Optional[str]:
    """The VM's status; None when it certainly does not exist; raises OSError when that cannot be told."""
    rc, out = run(["gcloud", "compute", "instances", "describe", job.vm, "--zone", job.zone, "--project", job.project,
                   "--format=value(status)"])
    if rc == 0:
        return out.strip()
    if _says_no_vm(job, out):
        return None
    raise OSError(gcpapply._last(out))


#: node-build.sh says this on its console as it stops, whether or not it can still reach the bucket
_CONSOLE_FAILED = re.compile(r"=== FAILED while: (.+) \(exit \d+\) ===")


def _console(run: Run, job: Job) -> Optional[str]:
    rc, out = run(["gcloud", "compute", "instances", "get-serial-port-output", job.vm, "--zone", job.zone,
                   "--project", job.project])
    return out if rc == 0 else None


def _delete_vm(run: Run, job: Job, say: Callable[[str], None]) -> bool:
    """True when the VM is gone."""
    rc, out = run(["gcloud", "compute", "instances", "delete", job.vm, "--zone", job.zone, "--project", job.project,
                   "--quiet"])
    gone = rc == 0 or _says_no_vm(job, out)
    if not gone:
        say(f"  note: could not delete the VM {job.vm} ({gcpapply._last(out)}). It deletes itself "
            f"{LIMIT_HOURS[job.kind]} hour(s) after it started, and arann tries again at the next build command")
    return gone


def _fail(data: Path, job: Job, why: str, *, run: Run, say) -> BuildFailed:
    """Save the log where it can be found, delete the VM, and say what happened."""
    log, where = None, ""
    try:
        log = _read(run, job, "build.log")
    except OSError:
        pass
    if log is None:                             # it never got as far as the bucket: the VM's own console
        log = _console(run, job)
    if log:
        at = folder(data, job.id) / "build.log"
        at.parent.mkdir(parents=True, exist_ok=True)
        at.write_text(log)
        lines = [ln for ln in log.splitlines() if ln.strip()][-5:]
        where = f" The log is {at}. It ends:\n    " + "\n    ".join(_plain(ln) for ln in lines)
    else:
        where = f" There is no log: neither {job.url('build.log')} nor the VM's serial console could be read"
    e = BuildFailed(f"{job.kind} {job.id} failed: {why}.{where}")
    e.vm_left = not _delete_vm(run, job, say)
    return e


def collect(data: Path, job: Job, *, run: Run, sleep, clock, say) -> dict:
    """Wait for the record, fetch every file, check each against it, delete the VM. Safe to run again at any point."""
    say(f"  waiting for {job.vm} (it can take {'an hour' if job.kind == 'build' else 'a few minutes'}). You can stop "
        f"with Ctrl-C and run the same command again: the VM carries on. Its log: gcloud compute instances "
        f"get-serial-port-output {job.vm} --zone {job.zone} --project {job.project}")
    until = clock() + LIMIT_HOURS[job.kind] * 3600 + 900
    unread = polls = 0
    stopped = None                               # what the console said it stopped at, while the bucket has no word of it
    while True:
        try:
            # BEFORE the record: a VM that is gone wrote nothing after this read
            there = _vm_status(run, job) not in (None, "STOPPING", "SUSPENDING", "SUSPENDED", "TERMINATED", "STOPPED")
            text = _read(run, job, "record.json")
            if text is not None:
                break
            failed = _read(run, job, "failed.json")
            unread = 0
        except OSError as e:
            unread += 1
            if unread >= 5:
                raise gcpapply.ApplyError(f"cannot read how {job.id} is doing ({e}). The VM carries on; run the same "
                                          f"command again when gcloud answers") from None
            sleep(POLL)
            continue
        if failed is not None:
            try:
                stage = json.loads(failed)["stage"]
            except (ValueError, KeyError, TypeError):
                stage = "an unnamed step"
            raise _fail(data, job, f"the VM stopped while {_plain(stage)}", run=run, say=say)
        if not there:
            raise _fail(data, job, f"the VM {job.vm} is gone and left no record (it ran past its "
                                   f"{LIMIT_HOURS[job.kind]} hour limit, or was deleted)", run=run, say=say)
        if polls % 3 == 2:                       # about once a minute: it may be unable to upload its failure
            said = _CONSOLE_FAILED.search(_console(run, job) or "")
            if said and stopped:                 # said a minute ago too, and still nothing in the bucket
                raise _fail(data, job, f"the VM stopped while {stopped} and could not upload its log", run=run, say=say)
            stopped = _plain(said.group(1)) if said else None
        polls += 1
        if clock() > until:
            raise _fail(data, job, "the VM ran past its time limit without finishing", run=run, say=say)
        sleep(POLL)
    want = FILES[job.kind]
    dest = folder(data, job.id)
    try:
        rec = _parse_record(job, text, want)
        for name in want:
            _fetch(run, job, name, rec["files"][name]["sha256"], dest / name)
        if job.kind == "build":
            _check_build(job, rec, dest)
    except ValueError as e:
        raise _fail(data, job, f"what it made does not check out: {e}", run=run, say=say) from None
    jr._write_atomic(dest / "record.json", rec)
    gone = _delete_vm(run, job, say)             # before the job is done: a stop here must come back to it
    _close(data, job, "done", vm_left=not gone)
    say(f"  {job.id}: {len(want)} file(s) checked against the record, in {dest}"
        + ("; the VM is deleted" if gone else "; its VM is NOT deleted yet"))
    return {"how": "built and checked", "command": ["build-wait", job.id],
            "files": {k: rec["files"][k]["sha256"] for k in want}}


def _parse_record(job: Job, text: str, want: tuple) -> dict:
    rec = json.loads(text)
    if not isinstance(rec, dict) or rec.get("format") != RECORD_FORMAT or rec.get("mode") != job.kind:
        raise ValueError("its record is not a build record")
    asked = ({"commit": job.commit, "spec_name": job.spec_name} if job.kind == "build" else
             {"node_sha256": job.node_sha256, "spec_sha256": job.spec_sha256})
    for k, v in asked.items():
        if rec.get(k) != v:
            raise ValueError(f"its record says {k} {rec.get(k)!r}, not {v!r}")
    files = rec.get("files")
    if not isinstance(files, dict) or sorted(files) != sorted(want) or not all(
            isinstance(f, dict) and re.fullmatch(r"[0-9a-f]{64}", str(f.get("sha256"))) for f in files.values()):
        raise ValueError("its record does not name exactly the files a build makes, each with a sha256")
    return rec


def _sha256(path: Path) -> str:
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _fetch(run: Run, job: Job, name: str, sha: str, dest: Path) -> None:
    if dest.is_file() and _sha256(dest) == sha:
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{name}.part")
    tmp.unlink(missing_ok=True)
    try:
        rc, out = run(["gcloud", "storage", "cp", job.url(name), str(tmp), "--project", job.project, "--quiet"])
        if rc != 0 or not tmp.is_file():        # not the build's fault: the job stays open
            raise gcpapply.ApplyError(f"cannot fetch {job.url(name)} ({gcpapply._last(out)}); run the same command again")
        got = _sha256(tmp)
        if got != sha:
            raise ValueError(f"{name} has sha256 {got}, the record says {sha}")
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)


def ensure(data: Path, job: Job, names_: Iterable[str], *, run: Run = gcpapply.gcloud) -> dict:
    """The record of a done job, with these files here and the ones it names: whatever is missing or changed on this
    machine is fetched again."""
    want, at = (FILES[job.kind]), folder(data, job.id)
    try:
        try:
            rec = _parse_record(job, (at / "record.json").read_text(), want)
        except (OSError, ValueError):
            try:
                text = _read(run, job, "record.json")
            except OSError as e:
                raise gcpapply.ApplyError(f"{at / 'record.json'} is missing or damaged and {job.url('record.json')} "
                                          f"cannot be read ({e})") from None
            if text is None:
                raise gcpapply.ApplyError(f"{at / 'record.json'} is missing or damaged, and so is the one in the "
                                          f"bucket") from None
            rec = _parse_record(job, text, want)
            jr._write_atomic(at / "record.json", rec)
        for name in names_:
            _fetch(run, job, name, rec["files"][name]["sha256"], at / name)
    except ValueError as e:
        raise gcpapply.ApplyError(f"{job.id} is not what was built: {e}") from None
    return rec


def _check_build(job: Job, rec: dict, at: Path) -> None:
    """What the hashes alone do not say: the manifest names this chain, and the dev spec holds this very runtime."""
    import tomllib
    m = tomllib.loads((at / "manifest.toml").read_text())
    if (m.get("spec_name"), m.get("impl_name")) != (job.spec_name, job.spec_name):
        raise ValueError(f"the manifest is for {m.get('spec_name')!r}, not {job.spec_name!r}")
    if not isinstance(m.get("spec_version"), int) or rec.get("spec_version") != m["spec_version"]:
        raise ValueError("the record's spec_version is not the manifest's")
    wasm = (at / WASM).read_bytes()
    if rec.get("wasm_blake2_256") != "0x" + hashlib.blake2b(wasm, digest_size=32).hexdigest():
        raise ValueError("the runtime's blake2-256 is not the record's")
    if (at / "node").read_bytes()[:4] != b"\x7fELF":
        raise ValueError("the node is not a Linux program")
    try:
        code = json.loads((at / "dev-spec.json").read_text())["genesis"]["runtimeGenesis"]["code"]
    except (ValueError, KeyError, TypeError):
        raise ValueError("the dev spec has no genesis.runtimeGenesis.code") from None
    if code != "0x" + wasm.hex():
        raise ValueError("the dev spec does not hold the runtime that was built")


# ---- a chain made with no node on this machine ---------------------------------------------------------------------

class Remote:
    """What `chain.init` asks a node for, answered by a finished build: its dev spec, the raw form of the patched
    PUBLIC spec (made on a VM), and a p2p key (made HERE)."""

    def __init__(self, data: Path, build: Job, raw: Callable[[Job, str], Job], run: Run = gcpapply.gcloud):
        self.data, self.build, self._raw, self._run = Path(data), build, raw, run

    def dev_spec(self) -> str:
        ensure(self.data, self.build, ("dev-spec.json",), run=self._run)
        return (folder(self.data, self.build.id) / "dev-spec.json").read_text()

    def raw_spec(self, plain: str, keys) -> str:
        job = self._raw(raw_job(self.data, self.build, plain), plain)
        ensure(self.data, job, RAW_FILES, run=self._run)
        text = (folder(self.data, job.id) / "spec.raw.json").read_text()
        check_raw(plain, text, keys)
        return text

    def record(self) -> dict:
        rec = ensure(self.data, self.build, (), run=self._run)
        return {"build": self.build.id, "project": self.build.project, "commit": rec["commit"],
                "spec_name": rec["spec_name"], "spec_version": rec["spec_version"],
                "wasm_blake2_256": rec["wasm_blake2_256"], "node": self.build.url("node"),
                "node_sha256": rec["files"]["node"]["sha256"]}


def check_raw(plain: str, raw: str, keys) -> None:
    """The raw spec is this chain's: everything outside genesis unchanged, the same runtime, and the sudo, the money and
    the one validator are the keys derived HERE (`keys`, a ChainKeys: its sudo is whoever sudo is on this chain). The VM
    made it, so it is checked before the chain is."""
    from substrateinterface.utils.ss58 import ss58_decode

    from .keys import dev_accounts

    def bad(why: str):
        return chain.ChainError(f"the VM's raw spec {why}; it is not used")
    a = json.loads(plain)
    try:
        b = json.loads(raw)
        genesis = b["genesis"]
        top = genesis["raw"]["top"]
        if not all(re.fullmatch(r"0x(?:[0-9a-f]{2})+", k) for k in top):
            # the node reads other spellings of a key as the same key, and the last one wins: none is allowed
            raise bad("spells a storage key in a way the node never writes")
        code, runtime = "0x" + b":code".hex(), a["genesis"]["runtimeGenesis"]["code"]
        rest = {k: str(v).lower() for k, v in top.items() if k != code}
        got_code = top[code]
    except (ValueError, KeyError, TypeError, AttributeError):
        raise bad("has no runtime") from None
    changed = sorted(k for k in (set(a) | set(b)) - {"genesis"} if k not in a or k not in b or a[k] != b[k])
    if changed:
        raise bad(f"changed {', '.join(changed)}")
    if set(genesis) != {"raw"} or not set(genesis["raw"]) <= {"top", "childrenDefault"} \
            or genesis["raw"].get("childrenDefault"):
        raise bad("holds more than the genesis state")
    if got_code != runtime:
        raise bad("holds another runtime")
    sudo, validator = ss58_decode(keys.sudo_address), ss58_decode(keys.validator_address)
    aura, grandpa = keys.aura_public[2:], keys.grandpa_public[2:]
    issued = chain.GENESIS_ISSUANCE.to_bytes(16, "little").hex()
    one = "0x04"                                 # a list of one
    for what, pallet, item, want in (
            ("sudo", "Sudo", "Key", "0x" + sudo),
            ("block author", "Aura", "Authorities", one + aura),
            ("finality voter", "Grandpa", "Authorities", one + grandpa + (1).to_bytes(8, "little").hex()),
            ("validator set", "ValidatorSet", "Validators", one + validator),
            ("session validators", "Session", "Validators", one + validator),
            ("session keys", "Session", "QueuedKeys", one + validator + aura + grandpa),
            ("total issuance", "Balances", "TotalIssuance", "0x" + issued)):
        if rest.get(chain._storage_key(pallet, item)) != want:
            raise bad(f"has another {what}")
    accounts = {k: v for k, v in rest.items() if k.startswith(chain._storage_key("System", "Account"))}
    if [v[34:66] for k, v in accounts.items() if k.endswith(sudo)] != [issued]:    # after four u32: its free balance
        raise bad("does not give the money to sudo")
    text = json.dumps(rest)
    if any(ss58_decode(x) in text for x in dev_accounts()):
        raise bad("holds a well-known dev account")


def write_node_key(path: Path) -> None:
    """A fresh p2p key where the node looks for it, as `key generate-node-key` writes it: the 32-byte ed25519 secret
    as 64 lower-case hex characters, no newline."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(os.urandom(32).hex())
