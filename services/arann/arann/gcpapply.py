"""`arann apply`: run the GCP plan, one item at a time, on the person's yes (A7.4, docs/arann-gcp-build-plan.md).

The plan is `gcprender.render(...)`. An apply is a journal (`arann/journal.py`, the A8 move journal, direction
`gcp-apply`) whose steps are the plan's items, so it is:
  - RESUMABLE: an interrupted apply continues at the item it stopped in, and inside an item at the first
    command not yet done (each command's completion is saved as the item's progress);
  - ONE AT A TIME: while an apply (or a move) is open, no other can start;
  - THE AGREED ONE: the journal holds the plan's fingerprint. If the plan renders differently on resume (the
    manifest or a flag changed), the apply stops and says so, rather than running something not agreed.

Before ANY item runs, the GCP doctor (`gcpdoctor.checks`) must pass. Every item then shows what it creates,
its monthly cost, whether it can be undone and the exact commands, and runs only on the person's yes. An item
the plan marks `waits_on` is never run: the apply stops there and says what it waits for.

Two answers count as done rather than failed, and are recorded as such:
  - a `create` that answers ALREADY EXISTS: a resumed apply re-meeting what it made (the doctor has already
    checked the project holds nothing but this deployment's);
  - a `remove-iam-policy-binding` whose binding is not there: the grant is already gone.

Every gcloud call runs non-interactively (`--quiet`, stdin closed) from the repo root, so a relative path in
an argv means this checkout. The two secret items go through `gcpkeys.deliver` (stdin, refusals first);
nothing else here ever touches a key.
"""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Callable, Optional

from . import gcpdoctor, gcpkeys, gcptenant, journal as jr, nodewatcher
from .doctor import ok as doctor_ok
from .gcprender import GcpPlan, Item, dumps
from .manifest import REPO_ROOT

DIRECTION = "gcp-apply"
Run = Callable[[list], "tuple[int, str]"]
Ask = Callable[[str], bool]
_EXISTS = re.compile(r"already exists|ALREADY_EXISTS|alreadyExists|already own it|HTTPError 409|"
                     r"already contains an App Engine application", re.I)
#: gcloud's own words when the binding to remove is not in the policy (nothing broader: a project NOT_FOUND
#: or a permission error is a failure)
_BINDING_GONE = re.compile(r"Policy binding with the specified (principal|member), role, and condition not found")
_TENANT = re.compile(r"<(context|build|run-url):([a-z][a-z0-9-]*)>")
_PLACEHOLDER = re.compile(r"<[^<>\s][^<>]*>")


def step(n: int) -> str:
    """The journal's name for the plan's n-th item (1-based). Item ids such as `secret-capability-key` name a
    secret, and the journal refuses a field named like one (keyscan), so steps are numbered and each step
    records its item id as a value."""
    return f"item-{n:02d}"


def folder_digest(root: Path) -> str:
    """sha256 over every file under `root` (relative names and bytes). An App Engine version is named by it
    (`a` + its first 12), here and in `arann upgrade`, so the same build is the same version."""
    import hashlib
    h = hashlib.sha256()
    for p in sorted(Path(root).rglob("*")):
        if p.is_file():
            h.update(str(p.relative_to(root)).encode() + b"\0" + p.read_bytes())
    return h.hexdigest()


#: a grant to a service account made a moment earlier can fail until IAM knows it; asking again is safe
GRANT_TRIES, GRANT_WAIT = 12, 5
_NOT_YET = re.compile(r"service account \S+ does not exist", re.I)


#: a service deployed a moment after its account was let read a secret
_NOT_READ_YET = re.compile(r"Permission denied on secret")
class ApplyError(RuntimeError):
    """The apply stopped; the message says why and what to do. What ran before is in the journal."""


class Busy(ApplyError):
    """Another arann is running this apply right now. Nothing here was run or changed."""


def _http_status(url: str) -> int:                       # pragma: no cover - the real thing
    import urllib.error
    import urllib.request
    try:
        with urllib.request.urlopen(url, timeout=20) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def gcloud(argv: list) -> tuple[int, str]:              # pragma: no cover - the real thing
    """stdout alone on success (callers parse it: JSON, listings, a secret read back); stdout and stderr on a
    failure, so the reason is there. gcloud's notices ("Listed 0 items.", update hints) go to stderr."""
    p = subprocess.run(argv, capture_output=True, text=True, timeout=1800, stdin=subprocess.DEVNULL,
                       cwd=str(REPO_ROOT))
    return p.returncode, (p.stdout if p.returncode == 0 else p.stdout + p.stderr)


def agreement(plan: GcpPlan) -> dict:
    """What the person agrees to: the deployment, the project, and what WILL RUN, item by item (the commands,
    what goes over stdin, what still waits). Prose (titles, notes, price dates) is left out, so a reworded
    plan resumes; a changed command does not."""
    runs = [{"id": it.id, "argvs": [list(a) for a in it.argvs], "stdin_from": it.stdin_from,
             "waits_on": it.waits_on} for it in plan.items]
    return {"format": "arann-gcp-apply/2", "deployment": plan.deployment, "project": plan.settings.project,
            "region": plan.settings.region, "to_gcp": list(plan.to_gcp), "runs": jr.fingerprint(runs)}


def _is_create(argv: list) -> bool:
    return "create" in argv[1:6]               # `compute networks vpc-access connectors create` is the longest


def resource_key(argv: list) -> Optional[str]:
    """What a create makes, as a stable name: the command words up to `create`, the name after it (or the
    flag and value that name it, as `--database (default)`), the project. None for a command that creates
    nothing. Flags that only describe the resource (labels, sizes) are left out, so a re-rendered plan still
    knows its own resources."""
    words = list(argv)
    if not _is_create(words):
        return None
    i = words.index("create", 1)
    after = words[i + 1:]
    if not after:
        return None
    # `scheduler jobs create http NAME`, `compute resource-policies create snapshot-schedule NAME`: the kind comes before the name
    typed = after[0].startswith("--") or words[1:3] in (["scheduler", "jobs"], ["compute", "resource-policies"])
    name = after[:2] if typed and len(after) > 1 else after[:1]
    project = words[words.index("--project") + 1] if "--project" in words else ""
    return " ".join(words[1:i + 1] + name + ["@", project])


class Ledger:
    """What arann itself has made in one GCP project, kept across applies (an abandoned apply included):
    `$data/gcp/<project>.json`. A resource is recorded as `attempting` just BEFORE its create runs and `made`
    once it answers; a definite failure removes the record. So ALREADY EXISTS is adopted only for a resource
    this deployment's arann made, or was making when it was interrupted, and never for one it found.
    It also keeps each item that completed, by the fingerprint of what it ran, so a later apply (after an
    abandon, or a reworded plan) does not ask about it again. Names and fingerprints only: never a value."""

    def __init__(self, data: Path, project: str):
        self.path = Path(data) / "gcp" / f"{project}.json"

    # Stored as LISTS of records, never dicts keyed by name: a resource's name (`secrets create
    # arann-<dep>-capability-key`) as a FIELD NAME would read to keyscan as a field holding a secret.
    def _read(self) -> dict:
        try:
            body = json.loads(self.path.read_text())
        except FileNotFoundError:
            return {"format": "arann-gcp-record/1", "resources": [], "items": []}
        except (OSError, ValueError) as e:
            raise ApplyError(f"cannot read arann's record of what it made ({self.path}): {e}") from None
        if not isinstance(body, dict) or not isinstance(body.get("resources"), list) \
                or not isinstance(body.get("items"), list):
            raise ApplyError(f"{self.path} is not arann's record of what it made")
        return body

    def _write(self, body: dict) -> None:
        from . import keyscan
        found = keyscan.scan_value(body)
        if found:
            raise ApplyError("refusing to write arann's GCP record: it would hold key material at "
                             + "; ".join(str(f) for f in found))
        jr._write_atomic(self.path, body)

    def resource(self, key: str) -> Optional[dict]:
        """{"state", "made_with"} for a resource arann made or was making; None when it is not arann's."""
        for r in self._read()["resources"]:
            if r.get("resource") == key:
                return r
        return None

    def made_kind(self, kind: str) -> bool:
        """Whether arann made, or was making, a `kind` of thing here ("app create"), whatever flags it was made with."""
        return any(str(r.get("resource")).startswith(kind + " ") for r in self._read()["resources"])

    def set_resource(self, key: str, state: Optional[str], made_with: Optional[str] = None) -> None:
        """`made_with`: the fingerprint of the full create command, so a resource is only ever adopted with the
        settings it was made with."""
        body = self._read()
        old = next((r for r in body["resources"] if r.get("resource") == key), None)
        body["resources"] = [r for r in body["resources"] if r.get("resource") != key]
        if state is not None:
            body["resources"].append({"resource": key, "state": state,
                                      "made_with": made_with or (old or {}).get("made_with")})
        self._write(body)

    def item_done(self, fp: str) -> Optional[dict]:
        for r in self._read()["items"]:
            if r.get("fingerprint") == fp:
                return {k: v for k, v in r.items() if k != "fingerprint"}
        return None

    def record_item(self, fp: str, evidence: dict) -> None:
        body = self._read()
        body["items"] = [r for r in body["items"] if r.get("fingerprint") != fp] + [{"fingerprint": fp, **evidence}]
        self._write(body)


#: the answers that leave it UNKNOWN whether the create happened server-side (a 5xx, a deadline, a dropped
#: connection): only these keep arann's claim on the name. Every other failure (a 4xx, an expired login,
#: anything gcloud refused before sending) is a certain no, and the claim goes
_AMBIGUOUS = re.compile(r"HTTPError 5\d\d|UNAVAILABLE|DEADLINE_EXCEEDED|INTERNAL|ABORTED|timed out|[Tt]imeout|"
                        r"Connection reset|Connection aborted|RemoteDisconnected|Broken pipe")
#: descriptive flags that do not change what a resource IS: left out of `made_with`, so relabelling it in a
#: later arann does not make arann refuse its own resource
_DESCRIPTIVE = ("--labels", "--update-labels", "--display-name", "--quiet")


def command_fingerprint(cmd: list) -> str:
    out, skip = [], False
    for a in cmd:
        if skip:
            skip = False
            continue
        if a in _DESCRIPTIVE:
            skip = a != "--quiet"
            continue
        if a.split("=", 1)[0] in _DESCRIPTIVE:
            continue
        out.append(a)
    return jr.fingerprint(out)


def _local_files(argv) -> list[str]:
    """Local files a command reads (a chainspec, a startup script): their CONTENT is part of what runs."""
    out = []
    for a in argv:
        for part in (a.split("=", 1)[1],) if "=" in a and not a.startswith("--") else (a,):
            if part.startswith(("gs://", "-", "<")) or "/" not in part:
                continue
            path = Path(part) if Path(part).is_absolute() else REPO_ROOT / part
            if path.is_file():
                out.append(path)
    return sorted(set(str(p) for p in out))


def item_fingerprint(it: Item, resolved: list[list[str]], extra: Optional[dict] = None) -> str:
    import hashlib
    files = {}
    for argv in resolved:
        for f in _local_files(argv):
            files[f] = hashlib.sha256(Path(f).read_bytes()).hexdigest()
    return jr.fingerprint({"id": it.id, "argvs": resolved, "stdin_from": it.stdin_from, "files": files,
                           **(extra or {})})


#: items that must run every time: the first two take a grant away that Google may have given back; the watcher's
#: step asks the node itself, and going back to an earlier version is that version's own step again
NEVER_CARRIED = ("default-accounts", "appengine-account", "watcher")


def _last(out: str) -> str:
    lines = [l for l in out.strip().splitlines() if l.strip()]
    return lines[-1][:300] if lines else "(no output)"


#: the items that put a service there, by the service's own name
DEPLOYED = ("index", "media", "intake", "processor", "watcher")


class Apply:
    """One apply of one plan. `ask(text) -> bool` is the person's yes; `run` is gcloud; `run_stdin` is gcloud
    with a value on stdin (the secrets only); `phrase()` asks for the recovery words at a hidden prompt (only the
    node keystore item calls it)."""

    def __init__(self, plan: GcpPlan, *, data: Path, chain_root: Path, ask: Ask, run: Run = gcloud,
                 run_stdin=gcpkeys.gcloud_stdin, phrase: Optional[Callable[[], str]] = None,
                 say: Callable[[str], None] = print, doctor: Optional[Callable] = None,
                 shared: Optional[Callable[[list], Optional[str]]] = None,
                 chain_where: str = "local", fetch: Optional[Callable[[str], int]] = None,
                 sleep: Callable[[float], None] = None,
                 validators: Optional[Callable[[], list]] = None,
                 system: Optional[Callable[[], dict]] = None,
                 builder: Optional[Callable[[list], dict]] = None):
        self.plan, self.data, self.chain_root = plan, Path(data), Path(chain_root)
        #: `upgrade.system_view` for this deployment: a system service the LEDGER shows populated under /system (or
        #: this machine recorded so) deploys only from its code book's head, through `arann upgrade`. Its deploy item
        #: here is SKIPPED, and its installed.json entry is left as it is (PR I2 review)
        self.system = system
        self._system_view: Optional[dict] = None
        self.skipped: set = set()
        self.builder = builder                   # `nodebuild`: waits for a build VM and checks what it made
        self.chain_where = chain_where           # the MANIFEST's `where` for the chain, not the render target
        #: a cloud node's plan (H3) reads the chain's validator set through this, to refuse a number already in it
        self.validators = validators
        self.ledger = Ledger(self.data, plan.settings.project)
        self.fetch = fetch or (lambda url: _http_status(url))     # looked up at call time (tests replace it)
        import time
        self.sleep = sleep or time.sleep
        self.ask, self.run, self.run_stdin, self.phrase, self.say = ask, run, run_stdin, phrase, say
        self.doctor = doctor or (lambda removing=frozenset(): gcpdoctor.checks(
            plan.deployment, plan.settings, run, removing=removing, **gcptenant.doctor_facts(data, plan.settings.project)))
        self._number: Optional[str] = None
        # `shared(cmd)`: why an existing resource this command would create is SHARED with another half of the same
        # installation (self-host: the console's Datastore), or None. A shared resource is used, never recorded as
        # arann's, so nothing arann tears down ever removes it.
        self.shared = shared

    # ---- the journal ----------------------------------------------------------------------------------
    def journal(self) -> jr.Journal:
        """The open apply for this plan, or a new one. Refused when a move (or another plan's apply) is open."""
        agreed = agreement(self.plan)
        current = jr.open_move(self.data)
        if current is not None:
            if current.body.get("direction") != DIRECTION:
                raise ApplyError(f"move {current.move_id} is open; finish or abandon it before an apply")
            try:
                jr.require_same_agreement(current, agreed)
            except jr.JournalError:
                raise ApplyError(f"apply {current.move_id} was agreed for a different plan (the manifest, a flag "
                                 f"or arann changed since). Finish it with the same arguments, or stop it with "
                                 f"`arann apply {self.plan.deployment} --abandon`, then apply again") from None
            return current
        steps = [{"name": step(n), "item": it.id, "title": it.title} for n, it in enumerate(self.plan.items, 1)]
        return jr.create(self.data, direction=DIRECTION, agreement=agreed, plan={"steps": steps})

    # ---- running ------------------------------------------------------------------------------------------
    def project_number(self) -> str:
        if self._number is None:
            rc, out = self.run(["gcloud", "projects", "describe", self.plan.settings.project, "--format=json"])
            try:
                num = str(json.loads(out).get("projectNumber") or "") if rc == 0 else ""
            except ValueError:
                num = ""
            if not num.isdigit():
                raise ApplyError(f"cannot read {self.plan.settings.project}'s project number: {_last(out)}")
            self._number = num
        return self._number

    def rendered(self) -> Path:
        """The App Engine deploy folders, assembled once per apply (arann/gcpbuild.py)."""
        if getattr(self, "_rendered", None) is None:
            from . import gcpbuild
            try:
                self._rendered = gcpbuild.assemble(self.data / "gcp" / "rendered" / self.plan.settings.project,
                                                   deployment=self.plan.deployment, settings=self.plan.settings,
                                                   pusher=gcpbuild.index_pusher(self.data))
            except gcpbuild.BuildError as e:
                raise ApplyError(str(e)) from None
        return self._rendered

    def rendered_digest(self) -> str:
        """sha256 over every file of the assembled App Engine folders (names and bytes): what is deployed."""
        return folder_digest(self.rendered())

    def staged(self, service: str) -> Path:
        """The build folder of one tenant service, assembled once per apply (arann/tenantrun.py)."""
        from . import tenantrun
        made = self.__dict__.setdefault("_staged", {})
        if service not in made:
            try:
                made[service] = tenantrun.stage(service, self.data / "gcp" / "contexts" / self.plan.settings.project)
            except tenantrun.TenantError as e:
                raise ApplyError(str(e)) from None
        return made[service]

    def _tenant_value(self, kind: str, service: str) -> str:
        """`<context:svc>` its build folder, `<build:svc>` that folder's digest, `<run-url:svc>` its address."""
        if kind == "context":
            return str(self.staged(service))
        if kind == "build":
            return "b" + folder_digest(self.staged(service))[:12]
        from . import tenantrun
        s = self.plan.settings
        try:
            return tenantrun.service_url(self.run, s.project, s.region, service)
        except tenantrun.TenantError as e:
            raise ApplyError(str(e)) from None

    def version_id(self) -> str:
        """The App Engine version for this build: named by its content, so the same code is the same version."""
        return "a" + self.rendered_digest()[:12]

    def _resolve(self, argv: tuple) -> list:
        out = [a.replace("<project-number>", self.project_number()) if "<project-number>" in a else a
               for a in argv]
        out = [a.replace("<rendered>", str(self.rendered())) if "<rendered>" in a else a for a in out]
        out = [a.replace("<version>", self.version_id()) if "<version>" in a else a for a in out]
        try:                       # first: the watcher's own two placeholders are not a service folder's
            out = nodewatcher.resolve(out, self.plan, data=self.data, run=self.run)
        except nodewatcher.NodeWatcherError as e:
            raise ApplyError(str(e)) from None
        out = [_TENANT.sub(lambda m: self._tenant_value(m.group(1), m.group(2)), a) for a in out]
        left = [m for a in out for m in _PLACEHOLDER.findall(a)]
        if left:
            raise ApplyError(f"the command still holds {', '.join(left)}; this item cannot run yet")
        return out

    def _preflight(self, j: Optional[jr.Journal]) -> None:
        from . import gcpplace
        try:
            placed = gcpplace.read(self.data)
        except gcpplace.PlacementError as e:
            raise ApplyError(str(e)) from None
        if any(it.id == "secret-capability-key" for it in self.plan.items):
            # the key apply sends: a deployment made before `arann init` made it has none until its first
            # `up`; made here the same way (atomic, once), so the local index and media mint with this one too
            from .launch import LaunchError, capability_key
            try:
                capability_key(self.data)
            except LaunchError as e:
                raise ApplyError(str(e)) from None
        if self.plan.node:
            from . import gcpnode
            try:
                gcpnode.check(self.data, self.plan)
            except gcpnode.NodeRecordError as e:
                raise ApplyError(str(e)) from None
        if placed and placed["project"] != self.plan.settings.project:
            # refused BEFORE anything is created in the other project, not after it was all paid for
            raise ApplyError(f"{self.plan.deployment} is placed in {placed['project']}; an apply to "
                             f"{self.plan.settings.project} would not be used. Retire the GCP side first (A7.7)")
        ids = {it.id for it in self.plan.items}
        where = {it.id: step(n) for n, it in enumerate(self.plan.items, 1)}
        removing = frozenset(k for k, item in (("compute", "default-accounts"), ("appspot", "appengine-account"))
                             if item in ids and (j is None or j.state(where[item]) != "done"))
        checks = self.doctor(removing)
        for c in checks:
            if not c.ok:
                mark = "FAIL" if c.required else "warn"
                self.say(f"  {mark}  {c.name:<30} {c.detail}")
        if not doctor_ok(checks):
            raise ApplyError("the GCP doctor found problems (above); nothing was run. Fix them, then apply again")

    def _prompt(self, n: int, it: Item) -> str:
        lines = [f"[{n}/{len(self.plan.items)}] {it.title}", f"  creates: {it.creates}  ({it.price})"]
        if not it.reversible:
            lines.append("  THIS CANNOT BE UNDONE.")
        lines += ["  runs:"] + ["    $ " + " ".join(a) for a in it.argvs]
        if it.stdin_from:
            lines.append(f"  sends over stdin: {it.stdin_from}")
        if it.note:
            lines.append(f"  {it.note}")
        lines.append("Run it?")
        return "\n".join(lines)

    def _secret_payload(self, it: Item) -> bytes:
        if it.id == "secret-capability-key":
            return gcpkeys.capability_payload(self.data)
        if self.plan.node:
            return self._node_payload()
        # the keystore: only a FRESH GCP chain's first validator is applied here; a node that joins a chain
        # already running here arrives through `arann move` (A7.7), which owns the validator handover
        if "chain" not in self.plan.to_gcp or self.chain_where != "gcp":
            raise ApplyError("node 1's keys go to GCP only when the manifest itself puts the chain there "
                             "(services.chain.where: gcp, for a fresh chain made for GCP). A chain that runs "
                             "here moves to GCP with `arann move`, as a new validator")
        if self.phrase is None:
            raise ApplyError("the node keystore needs your recovery words at a hidden prompt; run apply in a terminal")
        return gcpkeys.keystore_payload(self.phrase(), node=1, chain_root=self.chain_root, validators=[],
                                        fresh_gcp=True, chain_where=self.chain_where)

    def _node_payload(self) -> bytes:
        """Validator node N's keystore for a cloud node of a chain that runs HERE (H3): its two one-way seeds, from the
        words at a hidden prompt, refused when N's validator is already in the set (read now, from the chain)."""
        num = self.plan.node["number"]
        if self.phrase is None:
            raise ApplyError("the node keystore needs your recovery words at a hidden prompt; run apply in a terminal")
        if self.validators is None:
            raise ApplyError("the chain's validator set is needed to check node numbers and cannot be read here")
        try:
            current = list(self.validators())
        except Exception as e:  # noqa: BLE001 — an unreadable set refuses; it is never assumed empty
            raise ApplyError(f"the chain's validator set cannot be read ({type(e).__name__}), so node {num}'s keys "
                             f"were not made. Is the chain running? arann up {self.plan.deployment}") from None
        return gcpkeys.keystore_payload(self.phrase(), node=num, chain_root=self.chain_root, validators=current,
                                        fresh_gcp=False, chain_where=self.chain_where)

    def _before_send(self, it: Item):
        """For node 1's keystore: once every check has passed and just before the send, mark node 1 as
        GCP's, so `arann up` will not start it on this machine too."""
        if it.id != "secret-node-keystore" or self.plan.node:
            return None                      # a cloud node 2+ has its own keys; node 1 stays where it runs
        def mark():
            gcpkeys.mark_node_one_on_gcp(
                self.chain_root, project=self.plan.settings.project,
                secret=gcpkeys.secret_id("node-keystore", self.plan.deployment, self.plan.settings))
            # checked again AFTER the marker: a node started here in the moments since the first check would
            # otherwise author beside the GCP one. From the marker on, launch refuses to start it.
            if gcpkeys.chain_ran_here(self.chain_root):
                raise ApplyError(f"this chain started on this machine while the apply ran; node 1's keys were NOT "
                                 f"sent. The record that node 1 runs on GCP stays, so arann keeps it stopped here. "
                                 f"To run node 1 here instead, and since nothing was sent, remove "
                                 f"{self.chain_root / gcpkeys.NODE_ONE_MARKER}; to run it on GCP, apply again")
        return mark

    def _fresh_image(self, j: jr.Journal, it: Item) -> None:
        """Before a service is deployed: its image is built by an item of its own, maybe by an earlier try with an older
        Archivist. The deploy names the image of the code that is here now, so that one is built first."""
        from . import installed
        n, image = next(((n, i) for n, i in enumerate(self.plan.items, 1) if i.id == f"image-{it.id}"), (0, None))
        if image and j.evidence(step(n)).get("made") != installed.made_now([it.id])[it.id]:     # or not noted at all
            self.say(f"  {it.id}: the Archivist moved on since its image was built, so it is built again")
            for argv in image.argvs:
                if argv[1:3] == ("builds", "submit"):
                    self._gcloud(image, argv)

    def _run_item(self, j: jr.Journal, it: Item, name: str) -> dict:
        ev = j.evidence(name)
        service = it.id.removeprefix("image-")
        # the first command that puts this release's code in the cloud: what is noted then is what the service is made
        # from, also when a later try, by another release, only finishes what is left
        makes = next((k for k, a in enumerate(it.argvs) if _makes(a)), None) if service in DEPLOYED else None
        made = ev.get("made")
        done_cmds = list(ev.get("commands") or [])
        versioned = [k for k, a in enumerate(it.argvs) if any("<version>" in x for x in a)]
        if versioned:
            now = self.version_id()
            if ev.get("version") not in (None, now) and len(done_cmds) > versioned[0]:
                # the code changed since this item's deploy (a fix after a failed check, an arann update):
                # deploy the NEW version, check it, and move traffic to it; what ran before the deploy stays
                done_cmds = done_cmds[:versioned[0]]
                self.say(f"  the code changed since version {ev.get('version')}: deploying {now} instead")
            j.progress(name, {"commands": done_cmds, "version": now})
        for k, argv in enumerate(it.argvs):
            if k < len(done_cmds):
                continue                                         # done before an interruption
            if k == makes:
                from . import installed
                if service == it.id:
                    self._fresh_image(j, it)
                made = installed.made_now([service])[service]
                j.progress(name, {"made": made})
            if it.stdin_from:
                if argv[1:4] != ("secrets", "versions", "add"):
                    result = self._gcloud(it, argv)
                else:
                    from . import tenantrun
                    try:
                        res = (tenantrun.send_secret(it, data=self.data, project=self.plan.settings.project,
                                                     run=self.run, run_stdin=self.run_stdin)
                               if self.plan.part else
                               gcpkeys.deliver(it, self._secret_payload(it), self.plan.settings, run=self.run,
                                               run_stdin=self.run_stdin, before_send=self._before_send(it)))
                    except (gcpkeys.KeyError_, tenantrun.TenantError) as e:
                        raise ApplyError(str(e)) from None
                    result = {"how": "sent", "secret_name": res["secret"], "version": res["version"],
                              "fingerprint": res["fingerprint"]}
            else:
                result = self._gcloud(it, argv)
            done_cmds.append(result)
            j.progress(name, {"commands": done_cmds, **({"version": self.version_id()} if versioned else {})})
        return {"commands": done_cmds, **({"made": made} if made else {})}

    def _item_fp(self, it: Item) -> Optional[str]:
        """The fingerprint of what an item RUNS (its commands, resolved; what goes over stdin). None when it
        cannot be resolved yet (it waits, or holds a placeholder)."""
        if it.waits_on or it.id in NEVER_CARRIED:
            return None
        try:
            resolved = [self._resolve(a) for a in it.argvs]
        except ApplyError:
            return None
        extra = {}
        if any("<rendered>" in x for a in it.argvs for x in a):
            extra["deployed"] = self.rendered_digest()   # the vendored code and requirements, not only app.yaml
        if it.id == "secret-capability-key":
            try:                                   # a rotated key is a different item: it is sent again
                extra["payload"] = gcpkeys.fingerprint(gcpkeys.capability_payload(self.data))
            except gcpkeys.KeyError_:
                return None
        return item_fingerprint(it, resolved, extra)

    def _verify_version(self, it: Item, service: str, version: str, path: str) -> dict:
        """A version deployed with --no-promote answers on its OWN url before it gets any traffic."""
        p = self.plan.settings.project
        rc, out = self.run(["gcloud", "app", "versions", "describe", version, f"--service={service}",
                            "--project", p, "--format=value(versionUrl)"])
        url = out.strip().splitlines()[-1].strip() if rc == 0 and out.strip() else ""
        if not url.startswith("https://"):
            raise ApplyError(f"{it.id}: cannot find version {version} of {service}: {_last(out)}. It was NOT "
                             f"given any traffic")
        last = None
        for _ in range(12):                                   # a cold start can take a minute
            try:
                last = self.fetch(url.rstrip("/") + path)
            except Exception as e:  # noqa: BLE001 — a refused connection is a 'not yet'
                last = f"{type(e).__name__}"
            if last == 200:
                return {"how": "verified", "command": ["verify", service, version, url + path]}
            self.sleep(5)
        raise ApplyError(f"{it.id}: version {version} of {service} did not answer {path} with 200 (last: {last}). "
                         f"It was NOT given any traffic: the serving version keeps serving. Look at its logs, "
                         f"fix, and apply again")

    def _system_skip(self, item_id: str) -> Optional[str]:
        """Why this item is not run (a populated system service's deploy), or None. Raises when a toolbox is
        configured but /system cannot be read (fail closed)."""
        from .systemsvc import GCP_SYSTEM
        if item_id not in GCP_SYSTEM or self.system is None:
            return None
        if self._system_view is None:
            self._system_view = self.system()
        v = self._system_view
        if v.get("ledger") is None:
            # a toolbox is configured but /system cannot be read: whether this service is populated cannot be told,
            # so it is not deployed from the checkout (S3 of the I2 re-review). Refused, not skipped: the apply
            # stops here and runs again once the toolbox answers
            raise ApplyError(f"stopped before {item_id}: the archive's toolbox is configured but /system cannot be "
                             f"read ({v.get('error') or 'no answer'}), so whether {item_id} is populated (and deploys "
                             f"only from its code book's head) cannot be told. Start the toolbox (`arann up "
                             f"{self.plan.deployment}`), check it has the archive's inventory coordinates (set by "
                             f"`arann found`), and apply again; what ran so far is kept")
        if item_id in v["local"] or (v.get("ledger") is not None and item_id in v["ledger"]):
            return (f"{item_id} is populated under /system/services/{item_id}: it deploys only from its code book's head, with "
                    f"`arann upgrade {self.plan.deployment} --apply`, never from this checkout")
        return None

    def _record_installed(self) -> None:
        _record_installed_parts(self)

    def _gcloud(self, it: Item, argv: tuple) -> dict:
        cmd = self._resolve(argv)
        if cmd[:2] == ["arann", "verify-version"] and len(cmd) == 5:
            return self._verify_version(it, cmd[2], cmd[3], cmd[4])
        if cmd[:2] == ["arann", "node-watcher"]:
            try:
                return nodewatcher.step(cmd, run=self.run, say=self.say)
            except nodewatcher.NodeWatcherError as e:
                raise ApplyError(f"{it.id}: {e}") from None
        if cmd[:2] == ["arann", "build-wait"] and self.builder is not None:
            return self.builder(cmd)
        if cmd[0] != "gcloud":
            raise ApplyError(f"{it.id}: only gcloud commands run here")
        if "--quiet" not in cmd:
            cmd = cmd + ["--quiet"]
        key = resource_key(cmd)
        made_with = command_fingerprint(cmd)
        known = self.ledger.resource(key) if key else None
        if key and not known:
            self.ledger.set_resource(key, "attempting", made_with)   # BEFORE the call: a crash leaves it known
        rc, out = self.run(cmd)                                  # an exception here leaves `attempting`
        soon = _NOT_YET if "add-iam-policy-binding" in cmd else _NOT_READ_YET if cmd[1:3] == ["run", "deploy"] else None
        for _ in range(GRANT_TRIES if soon else 0):
            if rc == 0 or not soon.search(out):                  # Google has a new account, or its new grant, everywhere only after a while
                break
            self.sleep(GRANT_WAIT)
            rc, out = self.run(cmd)
        if rc == 0:
            if key:
                self.ledger.set_resource(key, "made", made_with)
            return {"how": "ran", "command": cmd}
        if key and _EXISTS.search(out):
            # a resource shared with the console half is never recorded as arann's, even after a crash left it
            # `attempting` (review of #1231): ask first
            why = self.shared(cmd) if self.shared else None
            if why:
                self.ledger.set_resource(key, None)
                return {"how": f"shared, not arann's: {why}", "command": cmd}
            if known and known.get("made_with") == made_with:    # arann made it, with exactly these settings
                self.ledger.set_resource(key, "made", made_with)
                return {"how": "existed (arann made it earlier, with these settings)", "command": cmd}
            if known:
                raise ApplyError(f"{it.id}: {key} exists, made by arann with the settings of an earlier plan, "
                                 f"and the plan now asks for different ones. arann does not change a resource in "
                                 f"place: delete it to have it made anew, or apply the earlier settings")
            self.ledger.set_resource(key, None)                  # it was there before arann's call: not ours
            raise ApplyError(f"{it.id}: {key} already exists and arann did not make it. Look at it first: "
                             f"delete it if it is a leftover, or stop if it is someone else's. Nothing was adopted")
        if cmd[1:4] == ["compute", "disks", "add-resource-policies"]:      # there already, when an earlier answer was lost?
            at = [cmd[4], *(x for f in ("--zone", "--project") for x in (f, cmd[cmd.index(f) + 1]))]
            has = self.run(["gcloud", "compute", "disks", "describe", *at, "--format=value(resourcePolicies)", "--quiet"])
            if has[0] == 0 and cmd[cmd.index("--resource-policies") + 1] in re.split(r"[/;,\s'\"\[\]]+", has[1] or ""):
                return {"how": "already there", "command": cmd}
        # a build VM bills from the moment it exists and gcloud can lose the answer in ways _AMBIGUOUS does not know:
        # its claim stays until `nodebuild` has looked for the VM itself
        looks = self.plan.build is not None and cmd[1:4] == ["compute", "instances", "create"]
        if key and not known and not looks and not _AMBIGUOUS.search(out):
            self.ledger.set_resource(key, None)                  # a certain no: it was not made
        if cmd[1:3] == ["projects", "remove-iam-policy-binding"] and _BINDING_GONE.search(out):
            return {"how": "already gone", "command": cmd}
        raise ApplyError(f"{it.id}: `{' '.join(cmd[:4])} …` failed: {_last(out)}")

    def run_all(self) -> dict:
        """Run every item not yet done, in order, each on its own yes. Returns what happened."""
        current = jr.open_move(self.data)
        mine = current if current is not None and current.body.get("direction") == DIRECTION else None
        if current is not None and mine is None:
            raise ApplyError(f"move {current.move_id} is open; finish or abandon it before an apply")
        if mine is not None:
            self.journal()                       # the agreement is checked BEFORE anything else reads the journal
        self._preflight(mine)
        j = self.journal()                       # made only once the doctor passed
        with _one_run(j):
            return self._run(j)

    def _run(self, j: jr.Journal) -> dict:
        total = sum(it.monthly_usd for it in self.plan.items)
        left = [it for n, it in enumerate(self.plan.items, 1) if j.state(step(n)) != "done"]
        self.say(f"{len(left)} of {len(self.plan.items)} items to run, about ${total:,.2f} a month in all once "
                 f"everything is up{self.plan.once} ({self.plan.settings.project}, {self.plan.settings.region}).")
        if self.plan.node:
            from .gcprender import NO_LINK
            self.say(f"  {NO_LINK}.")
        ran = []
        for n, it in enumerate(self.plan.items, 1):
            name = step(n)
            if j.state(name) == "done":
                continue
            why = self._system_skip(it.id)
            if why:
                j.start(name)
                j.finish(name, {"skipped": why})
                self.skipped.add(it.id)
                self.say(f"  skipped: {it.title}: {why}")
                continue
            fp = self._item_fp(it)
            earlier = self.ledger.item_done(fp) if fp else None
            if earlier is not None:
                j.start(name)
                j.finish(name, {"carried": "done by an earlier apply, unchanged", **earlier})
                self.say(f"  already done earlier: {it.title}")
                continue
            if it.waits_on:
                raise ApplyError(f"stopped before {it.id}: it waits on {it.waits_on} ({it.note or it.title}). "
                                 f"What ran so far is kept; apply again once it is ready")
            if not self.ask(self._prompt(n, it)):
                raise ApplyError(f"stopped before {it.id}: you said no. Nothing of it ran; apply again to continue")
            j.start(name)
            try:
                ev = self._run_item(j, it, name)
            except ApplyError as e:
                j.fail(name, str(e))
                raise
            except Exception as e:  # noqa: BLE001 — recorded, then raised as is
                j.fail(name, f"{type(e).__name__}: {e}")
                raise
            j.finish(name, ev)
            if fp:
                self.ledger.record_item(fp, {"item": it.id, "at": jr._now(), **({"made": ev["made"]} if ev.get("made") else {})})
            ran.append(it.id)
            self.say(f"  done: {it.title}")
        if j.status == "verified" and self.plan.node:
            from . import gcpnode
            try:
                gcpnode.record(self.data, self.plan)
            except gcpnode.NodeRecordError as e:
                raise ApplyError(str(e)) from None
            self.say(f"  recorded cloud node {self.plan.node['number']} ({self.plan.node['role']}): "
                     f"arann chain nodes lists it; the chain here keeps running as written")
            from .gcprender import NO_LINK
            self.say(f"  REMEMBER: {NO_LINK}.")
        elif j.status == "verified" and (self.plan.row or self.plan.part):
            if not self.plan.row:                # one row of the checklist, or the services: never a placement of parts
                self.say("  the archive's services are installed; the console is next")
        elif j.status == "verified" and self.plan.build is None:      # a build places nothing
            from . import gcpplace
            rc, acct = self.run(["gcloud", "config", "get-value", "account", "--quiet"])
            try:
                placed = gcpplace.record(self.data, self.plan,
                                         account=(acct.strip().splitlines() or [""])[-1] if rc == 0 else None)
            except gcpplace.PlacementError as e:
                raise ApplyError(str(e)) from None
            if placed:
                self.say("  recorded where each part now runs: arann up and env follow it from now on")
            else:
                self.say("  these parts are on GCP, but the deployment keeps running here as written until the "
                         "bucket, Datastore, the index and the media server are all there")
            from . import installed
            self.made = _made_by({it.id: j.evidence(step(n)) for n, it in enumerate(self.plan.items, 1)},
                                 installed.read(self.data)["services"])
            self._record_installed()
        return {"apply": j.move_id, "status": j.status, "ran": ran}


def _made_by(evidence: dict, recorded: dict) -> dict:
    """{service: what it was made from}. An item carried from an earlier apply deployed nothing now, and the service may have
    been updated since: its note counts only when nothing is recorded of the service."""
    return {n: ev["made"] for n, ev in evidence.items()
            if n in DEPLOYED and ev.get("made") and not (ev.get("carried") and n in recorded)}


def _makes(argv: tuple) -> bool:
    return tuple(argv[1:3]) in (("builds", "submit"), ("run", "deploy"), ("app", "deploy")) or argv[1] == "node-watcher"


def _record_installed_parts(apply_run: "Apply") -> None:
    """installed.json (S6 U2): the release each part placed on GCP now runs. A failure to write it is said, never
    fatal: the apply itself is verified."""
    from . import gcpplace, installed
    try:
        placement = gcpplace.read(apply_run.data)
        if placement:
            on = set(placement.get("to_gcp") or [])
            vid = None
            if "index" in on:                # the version name needs the assembled build: only when index is placed
                try:
                    vid = apply_run.version_id()
                except ApplyError as e:
                    apply_run.say(f"  note: the index's App Engine version is not recorded ({e})")
            nb = apply_run.plan.settings.node_binary
            entries = installed.gcp_entries(placement, index_version=vid,
                                            node_digest=nb.sha256 if nb is not None else None)
            entries = _keep_code_books(installed.read(apply_run.data)["services"], entries,
                                       skipped=getattr(apply_run, "skipped", set()))
            installed.record(apply_run.data, apply_run.plan.deployment, entries, by="arann apply",
                             made=getattr(apply_run, "made", {}))
            from .systemsvc import mark_populated_at
            booked = [n for n, e in entries.items() if (e.get("detail") or {}).get("code_book")]
            if booked:                       # every code book record write keeps the marker
                mark_populated_at(apply_run.data, booked)
    except Exception as e:  # noqa: BLE001
        apply_run.say(f"  note: could not record installed.json ({e})")


def _keep_code_books(current: dict, entries: dict, *, skipped: set) -> dict:
    """What `arann apply` records, without losing a system service's code book (PR I2 review): a SKIPPED populated
    service keeps its entry exactly as it is (the apply did not deploy it); any other entry carries the code book
    fields of the one it replaces forward."""
    from .systemsvc import CODE_KEYS
    out = {}
    for name, e in entries.items():
        if name in skipped:
            continue
        old = (current.get(name) or {}).get("detail") or {}
        kept = {k: old[k] for k in CODE_KEYS if k in old}
        out[name] = {**e, "detail": {**(e.get("detail") or {}), **kept}} if kept else e
    return out


def _one_run(j: jr.Journal):
    """One arann at a time on an apply, for the whole run (the journal's lock covers single writes only): two
    runs at once could both send the same keystore. The kernel drops the lock when the process dies."""
    import contextlib
    import fcntl
    import os

    @contextlib.contextmanager
    def held():
        fd = os.open(j.path.parent / ".run.lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Busy(f"another arann is running apply {j.move_id} right now; let it finish first") \
                    from None
            yield
        finally:
            os.close(fd)
    return held()


def abandon(data: Path) -> Optional[str]:
    """Close the open apply. What it made stays on GCP and stays in arann's record of what it made, so a new
    apply carries its finished items over and adopts what it was making."""
    j = jr.open_move(Path(data))
    if j is None:
        return None
    if j.body.get("direction") != DIRECTION:
        raise ApplyError(f"the open journal is move {j.move_id}, not an apply; use `arann move --abandon`")
    with _one_run(j):
        j.abandon()
    return j.move_id
