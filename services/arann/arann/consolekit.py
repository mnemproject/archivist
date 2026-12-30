"""The checklist's kit rows (`checklist.Kit`): the relay, the toolbox with the session, and the console, installed by
the deploy tool that the release carries (`services/_cloudkit/ops/selfhost/deploy.py`, mnem cloud's own).

One row is one `--part` of that tool. It is run with no questions, because the person said yes to the row, and it writes
a report of what it placed and what that replaced; nothing here guesses at either. The kit is checked file by file
against its KIT.json before every run (`cloudkit.verify`).

NO KEY PASSES THROUGH HERE. The archive's secrets are already in the person's Secret Manager (`custody.py`), so the tool
is told `--secrets-in-place`: it checks that they exist, reads no value and uploads nothing. Only the hand is given the
custodian key, by name.

WHO OWNS THE CONSOLE is the Google account that installed the first of these rows. It is written down then: signing in to
Google with another account later must not hand the console to it.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from . import cloudkit, console_bridge, custody, gcptenant, installed as ins, journal as jr, zipinstall
from .gcprender import KEEPER_SA, SUBNET_RANGE, names
from .manifest import REPO_ROOT

#: row of the checklist -> part of the deploy tool
PARTS = {"relay": "relay", "toolbox-session": "archive", "auto-pause": "keeper", "console": "console"}
BUILD = ("a build account that may push images to any registry of this project and write build logs, and a private bucket "
         "for the source it builds from")
MAKES = {
    "relay": ("a Cloud Run service that anyone may reach and only people you let in may use; it holds no key",
              "a random password for it, in Secret Manager",
              "a service account of its own, a firewall rule to the chain node, and the build account named under Toolbox and session"),
    "toolbox-session": ("the toolbox, a private Cloud Run service: the only one that may read your custodian key, which is "
                        "also your chain's sudo key",
                        "the session, a private Cloud Run service: it cannot read that key, but it asks the toolbox to act "
                        "for whoever is signed in to your console",
                        "a queue that does what you approve one act at a time, and an account of its own that may call the "
                        "session and nothing else",
                        "a job that ends the seats whose end date has come, every 15 minutes, with an account of its own like it",
                        "a service account for each; the session's may use the project's whole database (Google has no smaller "
                        "grant), where the index keeps its list too",
                        "what your people's own services need, once you approve one: an account they run as that holds no right "
                        "at all, another they are built as, a private bucket and an image repository. The toolbox may deploy "
                        "services in this project; it cannot open one to the public",
                        BUILD),
    "auto-pause": ("the keeper, a small private Cloud Run service: it stops your chain node after hours without use, and starts it "
                   "when somebody needs it. It may look at, start and stop that one machine, and nothing else on it",
                   "a job that asks it every ten minutes, and a private bucket for its few notes",
                   "a service account for each", "for a new archive it is on from the start, after 2 hours without use; you can turn "
                   "it off at any time"),
    "console": ("your console's website and its sign-in, on App Engine",
                "two random passwords for the sign-in, in Secret Manager",
                "a service account for each; the sign-in's may use the project's whole database, and a rule there deletes "
                "expired sign-ins"),
}
SESSION = "custodian-session"
REPORT = "selfhost-report/1"
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")


class ConsoleKitError(RuntimeError):
    """Said to the person as it is: a plain sentence, never a secret."""


def _stream(argv: list, env: dict, line: Callable[[str], None]) -> int:  # pragma: no cover - the real thing
    with subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          text=True, errors="replace", cwd=str(REPO_ROOT)) as p:
        for text in p.stdout:
            line(text.rstrip("\n"))
        return p.wait()


def owners_file(data: Path) -> Path:
    return Path(data) / "cloud-console" / "owners.json"


def owners(data: Path, account: Optional[str], *, write: bool) -> list:
    """The console's owners: as first written down, else the Google account signed in now."""
    f = owners_file(data)
    if f.exists():
        try:
            got = json.loads(f.read_text())["owners"]
            if got and all(isinstance(e, str) and _EMAIL.fullmatch(e) for e in got):
                return got
        except (OSError, ValueError, KeyError, TypeError):
            pass
        raise ConsoleKitError(f"{f} says who owns the console, and it cannot be read. Nothing was run")
    if not (account and _EMAIL.fullmatch(account)):
        raise ConsoleKitError("no Google account is signed in here, so there is nobody to make the console's owner. "
                              "Nothing was run")
    if write:
        jr._write_atomic(f, {"owners": [account.lower()]})
    return [account.lower()]


def flags(a: Any, facts: "gcptenant.Facts", media_url: str, intake_url: str, who: list, *, repo: Path = REPO_ROOT,
          keeper: bool = False) -> list:
    """The deploy tool's settings for this archive: names, public addresses and secret NAMES."""
    s, n = a.settings, names(a.name, a.settings)
    pairs = [("--project", s.project), ("--region", s.region), ("--tenant-id", a.name),
             ("--out", str(Path(a.data).resolve() / "cloud-console" / "build")),
             ("--index-url", facts.index_url), ("--media-url", media_url),
             ("--request-book-uuid", facts.request_book), ("--request-channel", facts.request_channel),
             ("--principal-book-uuid", facts.inventory_book), ("--principal-channel", facts.inventory_channel),
             ("--run-region", s.region), ("--node-rpc", f"ws://{facts.node_ip}:9944"), ("--genesis", facts.genesis),
             ("--store-ref", f"gs://{n['content']}"), ("--archivist-dir", str(repo)), ("--network", n["network"]),
             ("--connector-range", gcptenant.CONNECTOR_RANGE), ("--session-name", SESSION),
             ("--custodian-key-secret", custody.CUSTODIAN_KEY),
             # where people ask to join: the console invites them and shows who is waiting
             ("--intake-url", intake_url), ("--intake-token-secret", gcptenant.INTAKE_TOKEN),
             ("--custodian-address", facts.custodian)]
    out = [x for flag, v in pairs for x in (flag, str(v))]
    if facts.directory_book:                      # an invite can then carry a name and access; both flags or neither
        out += ["--directory-book-uuid", facts.directory_book, "--directory-channel", str(facts.directory_channel)]
    for e in who:
        out += ["--owner-email", e]
    if s.direct_vpc and not keeper:
        raise ConsoleKitError("spec.gcp.directVpc is set, and this copy of the Archivist carries a console from before it. "
                              "Nothing was run")
    if keeper:                                    # so that every service asks it, from its own next deploy on
        sa = lambda short: f"{short}@{s.project}.iam.gserviceaccount.com"  # noqa: E731
        out += ["--keeper", "--node-instance", n["node"], "--node-zone", s.node_zone, "--keeper-caller", sa(gcptenant.PROCESSOR_SA),
                "--keeper-stranger", sa(gcptenant.INTAKE_SA)]
        if s.direct_vpc:
            out += ["--direct-vpc", "--subnet", n["subnet"], "--subnet-range", SUBNET_RANGE]
    # one-key archives only reach here (`gcptenant.Facts.read`): their runtime key is a key of its own, never sudo
    return [*out, "--arm", "--relay", "--secrets-in-place", "--runtime-key-is-not-sudo"]


@dataclass
class ConsoleKit:
    run: Optional[Callable] = None
    fetch: Optional[Callable] = None
    stream: Callable = _stream
    repo: Path = REPO_ROOT
    mover: Any = field(default=None)                  # checklistrun.EngineMover: its checks and its way of putting back

    @property
    def keeper(self) -> bool:
        """Does the kit carry the keeper (checklist.AUTO_PAUSE)?"""
        return cloudkit.carries(self.repo, "node-keeper")

    # -- what it needs --------------------------------------------------------------------------------------------------
    def _gcloud(self, argv: list) -> tuple:
        from . import gcpapply
        return (self.run or gcpapply.gcloud)(argv)

    def _mover(self):
        if self.mover is None:
            from .checklistrun import EngineMover
            self.mover = EngineMover(run=self.run, fetch=self.fetch)
        return self.mover

    def _kit(self) -> Path:
        kit = cloudkit.find(self.repo)
        if kit is None:
            raise ConsoleKitError("this copy of the Archivist does not carry the console. Get the release from "
                                  "get.mnem.com. Nothing was run")
        try:
            cloudkit.verify(kit)
        except cloudkit.KitError as e:
            raise ConsoleKitError(str(e)) from None
        return kit

    def _url(self, a: Any, service: str, what: str) -> str:
        rc, out = self._gcloud(["gcloud", "run", "services", "describe", service, "--region", a.settings.region, "--project",
                                a.settings.project, "--format=value(status.url)", "--quiet"])
        url = (out or "").strip().splitlines()[-1].strip() if (out or "").strip() else ""
        if rc != 0 or not re.fullmatch(r"https://[a-z0-9.-]+", url):
            raise ConsoleKitError(f"Google did not say where {what} is ({url or 'no answer'}). Nothing was run")
        return url

    def _address(self, a: Any) -> str:
        """The console's own address. The sign-in accepts this one only, so it is the one the person is given."""
        rc, out = self._gcloud(["gcloud", "app", "describe", "--project", a.settings.project,
                                "--format=value(defaultHostname)", "--quiet"])
        host = (out or "").strip().splitlines()[-1].strip() if (out or "").strip() else ""
        if rc != 0 or not re.fullmatch(r"[a-z0-9.-]+", host):
            raise ConsoleKitError(f"Google did not say the address of this project's websites ({host or 'no answer'})")
        return f"https://console-dot-{host}/"

    def _deploy(self, a: Any, row: Any, verb: str, say: Callable[[str], None]) -> dict:
        """One run of the tool; its report."""
        kit = self._kit()
        address = self._address(a) if row.id == "console" else None
        facts = a.facts()
        if facts is None:
            raise ConsoleKitError("the archive's own records and the chain node's address are needed first. Nothing was run")
        settings = flags(a, facts, self._url(a, "media", "the media server"), self._url(a, "intake", "the intake"),
                         owners(a.data, a.who.get("account"), write=True), repo=self.repo, keeper=self.keeper)
        home = Path(a.data) / "cloud-console"
        home.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=".report-", dir=home)
        os.close(fd)
        report = Path(name)
        root = kit.parents[1]                          # the Archivist whose own files the tool copies to Google Cloud, too
        try:
            console_bridge.check_copied(root, refuse=zipinstall.rolled_back_from(root) is None, say=say)
        except console_bridge.ConsoleError as e:
            report.unlink(missing_ok=True)
            raise ConsoleKitError(str(e)) from None
        argv = [sys.executable, "-B", str(kit / cloudkit.DEPLOY), verb, *settings, "--part", PARTS[row.id], "--yes",
                "--release", str(a.release.get("version") or "unknown"), "--report", str(report)]
        # its settings can come from the environment too, and none here may come from anywhere but this archive
        env = {k: v for k, v in os.environ.items() if not k.startswith("SELFHOST_") and k not in ("PYTHONPATH", "PYTHONHOME")}
        env["PYTHONDONTWRITEBYTECODE"], env["PYTHONUNBUFFERED"] = "1", "1"
        # never a compiled copy left beside the kit's files: those are not in KIT.json, so nothing checked them
        empty = tempfile.mkdtemp(prefix="arann-kit-")
        env["PYTHONPYCACHEPREFIX"] = empty
        last: deque = deque(maxlen=60)

        def line(text: str) -> None:
            if text.strip():
                last.append(text.strip())
                say(text)                              # "[3/18] Build …" too: the list counts by it (checklistrun._saying)
        try:
            rc = self.stream(argv, env, line)
            if rc != 0:
                raise ConsoleKitError(_why(last))
            try:
                body = json.loads(report.read_text())
                if body["format"] != REPORT or not isinstance(body["entries"], dict) or not isinstance(body["moved"], list):
                    raise ValueError
            except (OSError, ValueError, KeyError, TypeError):
                raise ConsoleKitError(f"{row.name} was put in place, but the deploy tool left no readable report of it, so it "
                                      "is not recorded. Trying again is safe") from None
            lost = [p for p in row.parts if p not in body["entries"]]
            if lost:
                raise ConsoleKitError(f"the deploy tool did not say what it did with {', '.join(lost)}")
            for n, e in body["entries"].items():       # as console_bridge notes it: which Archivist's code is in it
                if n in ins.ARCHIVIST_BUILT and a.release.get("commit"):
                    e["detail"] = {**(e.get("detail") or {}), "archivist_commit": a.release["commit"]}
            if address:
                body["entries"]["console"].setdefault("detail", {})["url"] = address
            return body
        finally:
            report.unlink(missing_ok=True)
            shutil.rmtree(empty, ignore_errors=True)

    # -- checklist.Kit --------------------------------------------------------------------------------------------------
    def describe(self, a: Any, row: Any) -> dict:
        who = ""
        if row.id == "console":
            try:
                who = f"its owner is {', '.join(owners(a.data, a.who.get('account'), write=False))}"
            except ConsoleKitError:
                who = "its owner is the Google account that installs it"
        return {"makes": [*MAKES[row.id], *([who] if who else [])], "monthly_usd": 0.0}     # all of it stops when nobody uses it

    def install(self, a: Any, row: Any, say: Callable[[str], None]) -> dict:
        return {k: v for k, v in self._deploy(a, row, "apply", say)["entries"].items() if k in row.parts}

    def check(self, a: Any, row: Any) -> "tuple[bool, str]":
        s = a.settings
        from .checklist import TRY_MAKES
        if row.id != "console":
            for name in ({"selfhost-relay", "selfhost-toolbox", SESSION, KEEPER_SA} & set(row.parts)):
                rc, out = self._gcloud(["gcloud", "run", "services", "describe", name, "--region", s.region, "--project",
                                        s.project, "--format=value(status.conditions[0].status)", "--quiet"])
                got = ((out or "").strip().splitlines() or ["no answer"])[-1]
                if rc != 0 or got != "True":
                    return False, f"Google says {name} (ready) is {got}"
            if KEEPER_SA in row.parts:
                rc, out = self._gcloud(["gcloud", "scheduler", "jobs", "describe", KEEPER_SA, "--location", s.region, "--project",
                                        s.project, "--format=value(state)", "--quiet"])
                got = ((out or "").strip().splitlines() or ["no answer"])[-1]
                if rc != 0 or got != "ENABLED":
                    return False, f"the job that asks it every ten minutes is not running (Google says {got}). {TRY_MAKES} it"
                from .autopause import NO_BUCKET, bucket
                rc, out = self._gcloud(["gcloud", "storage", "buckets", "describe", f"gs://{bucket(s.project)}", "--project", s.project,
                                        "--format=value(name)", "--quiet"])
                if rc != 0 and NO_BUCKET.search(out or ""):
                    return False, f"its private bucket is gone. {TRY_MAKES} it"
            if SESSION in row.parts:                     # ready is not enough: can it list, approve, and end seats?
                from .checklist import indexes_built
                built, said = indexes_built(a, self._gcloud, "ChainAction")
                if not built:
                    return False, said
                lacks = self._lacks(a)
                if lacks:
                    return False, f"{TRY_MAKES} what it lacks: {'; '.join(lacks)}"
                return True, f"Google says it is ready, and {said}"
            return True, "Google says it is ready"
        from . import gcpapply
        from .checklist import console_url
        for url in (console_url(a), console_url(a).replace("https://console-dot-", "https://auth-dot-", 1)):
            at = url.rstrip("/") + "/health"
            try:
                got = (self.fetch or gcpapply._http_status)(at)
            except Exception as e:  # noqa: BLE001 — no answer is an answer
                got = type(e).__name__
            if got != 200:
                return False, f"{at} answered {got}"
        return True, "the console and its sign-in answer"

    def _approves(self, a: Any) -> bool:
        """Is everything there that the tool's `upgrade` insists on? It makes no queue, no job and no grant: where one is
        missing it changes nothing and asks for one `apply`, which is what an update then runs."""
        return not self._lacks(a)

    def _lacks(self, a: Any) -> list:
        from . import gcpdoctor
        run = self.run or gcpdoctor.gcloud
        rc, number = run(["gcloud", "projects", "describe", a.settings.project, "--format=value(projectNumber)"])
        if rc != 0:
            return ["an answer from Google"]
        names = gcpdoctor.ConsoleNames(session=SESSION)
        return [*gcpdoctor.approve_route(a.settings, names, run, number.strip())[0], *gcpdoctor.deploy_route(a.settings, names, run)[0]]

    def update(self, a: Any, row: Any, say: Callable[[str], None]) -> Optional[dict]:
        """The tool gives each new version no traffic until it is ready, and puts back what it moved if one fails."""
        from . import checklistrun, gcpapply
        from .upgrade import e_fields
        mover = self._mover()
        was = mover._ours(a, row)
        mover._converge(a, say)                       # refuses a copy of the Archivist that is no release
        project, ask = a.settings.project, self.run or gcpapply.gcloud
        start = checklistrun.way_back(a, row, {"version": a.release.get("version"), "commit": a.release.get("commit")}, lambda: {
            n: {"to": checklistrun.serving_now(ask, project, n, was[n]), "entry": e_fields(was[n])} for n in row.parts})
        verb = "upgrade" if row.id != "toolbox-session" or self._approves(a) else "apply"
        if verb == "apply":
            say("This version needs a queue or a job of its own that is not here yet: making it")
        body = self._deploy(a, row, verb, say)
        ins.record(a.data, a.name, {k: v for k, v in body["entries"].items() if k in row.parts}, by="arann update")
        told, moved = {m.get("service"): m for m in body["moved"]}, []
        for n in row.parts:
            entry, first = body["entries"][n], start[n]
            detail = entry.get("detail") or {}
            # the tool's `apply` names no revision and no way back in its report
            to = detail.get("revision") or detail.get("version") or (
                checklistrun.serving_now(ask, project, n, entry) if verb == "apply" else "")
            back = first["to"] or (told.get(n) or {}).get("back") or ""
            if n in told or (to and back and to != back):     # moved by this run, or by one that was cut off
                moved.append({"kind": entry["where"], "service": str(detail.get("service") or n), "back": back,
                              "region": detail.get("region") or a.settings.region, "to": to or "the new version",
                              "project": project, "entry": first["entry"]})
        # None: nothing moved, so an earlier way back still holds. {}: it moved, and there is no way back
        return None if not moved else {"moved": moved} if all(m["back"] for m in moved) else {}

    def rollback(self, a: Any, row: Any, back: dict, say: Callable[[str], None]) -> None:
        c = self._mover()._converge(a, say)
        c.moved = [dict(m) for m in back["moved"]]
        said = "; ".join(c.put_back())
        if "COULD NOT PUT BACK" in said:
            raise ConsoleKitError(said)
        say(said or "it is back")


def _why(last: "deque") -> str:
    """Why the tool stopped, from its own last lines: the line that says so, and Google's reason before it."""
    rows = list(last)
    said = next((r for r in reversed(rows) if re.match(r"(FAILED|error|upgrade failed):", r)), rows[-1] if rows else "no words")
    reason = next((r for r in reversed(rows) if "ERROR:" in r and r != said), "")
    return f"{said}" + (f" ({reason[:400]})" if reason else "")
