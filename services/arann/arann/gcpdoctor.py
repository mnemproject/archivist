"""The GCP doctor (A7.2, docs/arann-gcp-build-plan.md): is this project fit to hold the deployment?

Read-only. Every call is a gcloud `describe` / `list` / `get-iam-policy`, through an injected
`run(argv) -> (returncode, stdout)`; a project-scoped one names `--project`, and the two billing-account calls
(budgets, the account's currency) are scoped to the account, with this project as their quota project. It creates, enables and grants nothing.

A check that could not MEASURE fails; it never passes for want of an answer. The one exception is a
listing refused because its API is not turned on yet: a project with Compute off holds no VMs, and that
refusal names the API, so it is told apart from a permission or network error.

The checks:
  signed in              gcloud has an active account
  project                the project exists and is ACTIVE
  billing                billing is linked
  budget                 a budget covers this project (plan §4), so an overrun raises an alert
  isolated               no VM, bucket, function or Cloud Run service that is not this deployment's
                         (skills/metarium-chain-deployment/assets/gcp-isolation-check.sh, same rule)
  no project-wide secret access   no member holds secretAccessor or secretmanager.admin on the PROJECT, and no
                                  service account holds Owner (each reads every secret) (#1035/#1102)
  no service account is Editor    no service account holds Editor/Owner on the project, the default compute
                                  and App Engine ones included (Google grants them Editor when an API is
                                  turned on)
  buckets private         this deployment's buckets, once they exist, enforce public access prevention
  nothing public          no allUsers / allAuthenticatedUsers on the project
  APIs (warn)             which APIs `arann apply` will still have to turn on

With `console=ConsoleNames(...)` (self-host, S2e: the console half shares this project, per the one-project decision) the
`isolated` check also accepts the console's own pieces (its Cloud Run session, the buckets Google makes for App Engine and Cloud
Run builds), and these are checked as well: the App Engine services (only default, index, auth, console), the console's
secrets (each exists and has a value), who may read each secret (exactly the expected accounts, never anyone else), that the
session is private (only the accounts of the console, the approvals queue
and the seat end-date job may invoke it), and the queue the console's Approve
goes through. The names mirror ops/selfhost/deploy.py in mnem-cloud. With
`own_services` too (a one-key archive), who may read each secret comes from the services plan's table, `gcptenant.READERS`.
"""
from __future__ import annotations

import dataclasses
import json
import subprocess
import re
import time
from dataclasses import dataclass
from typing import Callable, Optional

from .doctor import Check
from .gcprender import APIS, INDEX_QUEUE, INDEX_STORES_ROLE, TASKS_API, GcpSettings, names

Run = Callable[[list], "tuple[int, str]"]


@dataclass(frozen=True)
class ConsoleNames:
    """The names the self-host console half uses (ops/selfhost/deploy.py in mnem-cloud defines them; keep in step)."""
    session: Optional[str] = "custodian-session"      # None: a console without the archive link (no session half yet)
    app_services: tuple = ("auth", "console")
    auth_sa: str = "selfhost-auth"
    web_sa: str = "selfhost-web"
    session_sa: str = "selfhost-session"
    tasks_sa: str = "selfhost-tasks"          # what the approvals queue calls the session as; it holds nothing else
    acts_queue: str = "chain-actions"
    sweep_sa: str = "selfhost-sweep"          # what the job that ends seats on their end date calls the session as
    sweep_job: str = "selfhost-seat-terms"
    toolbox_sa: str = "selfhost-toolbox"
    people_sa: str = "selfhost-people"               # what people's own services run as: it holds nothing
    people_build_sa: str = "selfhost-people-build"   # what they are built as
    people_repo: str = "people-services"
    people_role: str = "peopleServicesDeployer"      # what the toolbox deploys them with
    keeper_sa: str = "selfhost-keeper"               # puts the chain node to sleep and wakes it: that one machine only
    keeper_clock_sa: str = "selfhost-keeper-clock"   # what the job that asks it calls it as
    keeper_job: str = "selfhost-keeper"
    keeper_role: str = "nodeKeeper"
    secret_session: str = "auth-session-secret"
    secret_pepper: str = "auth-active-pepper"
    secret_runtime_key: str = "session-runtime-key"
    secret_keyring: str = "book-keyring"

    def readers(self) -> dict:
        """Each secret and the service accounts (by short name) that may read it, and nobody else."""
        out = {self.secret_session: (self.auth_sa, self.web_sa), self.secret_pepper: (self.auth_sa,)}
        if self.session:
            out |= {self.secret_runtime_key: (self.session_sa,), self.secret_keyring: (self.session_sa,)}
        return out
BROAD = ("roles/editor", "roles/owner")
#: on the PROJECT, each of these reads every secret in it
SECRET_WIDE = ("roles/secretmanager.secretAccessor", "roles/secretmanager.admin")
PUBLIC = ("allUsers", "allAuthenticatedUsers")
_API_OFF = ("SERVICE_DISABLED", "has not been used in project")


def gcloud(argv: list) -> tuple[int, str]:        # pragma: no cover - the real thing; tests inject `run`
    # stdin closed: gcloud must never stop to offer turning an API on (that would be a write)
    p = subprocess.run(argv, capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
    return p.returncode, (p.stdout if p.returncode == 0 else p.stdout + p.stderr)


#: this computer's connection dropped: it says nothing about the project
OFFLINE = re.compile(r"network connectivity issues|nodename nor servname|Name or service not known|Temporary failure in name|"
                     r"Network is unreachable|Connection (reset|aborted|refused)|Max retries exceeded", re.I)


def _json(run: Run, argv: list) -> tuple[Optional[object], str]:
    rc, out = run(argv)
    for _ in range(2):                                    # a read, so asking again is safe
        if rc == 0 or not OFFLINE.search(out):
            break
        time.sleep(3)
        rc, out = run(argv)
    if rc != 0:
        lines = out.strip().splitlines()
        return None, next((x.strip() for x in lines if OFFLINE.search(x)), lines[-1]) if lines else f"exit {rc}"
    try:
        return json.loads(out or "null"), ""
    except ValueError:
        return None, "gcloud answered something that is not JSON"


def covering(budgets: list, project: str, number: str) -> list[str]:
    """The budgets that raise an alert for the WHOLE of this project."""
    mine = []
    for b in budgets:
        f = b.get("budgetFilter") or {}
        projects = f.get("projects") or []
        narrowed = any(f.get(k) for k in ("services", "labels", "subaccounts", "resourceAncestors", "customPeriod"))
        covers = not projects or f"projects/{number}" in projects or f"projects/{project}" in projects
        if covers and not narrowed and b.get("thresholdRules"):
            mine.append(b.get("displayName") or b.get("name", "?"))
    return mine


def _listing(run: Run, argv: list, project: str, number: str) -> tuple[Optional[list[str]], str]:
    """Lines from a `--format=value(…)` listing; [] when the API is off IN THIS PROJECT; None when it could
    not tell. An API-off error naming another project (a quota project, say) is not this project's answer."""
    rc, out = run(argv)
    if rc == 0:
        return [l.strip() for l in out.splitlines() if l.strip()], ""
    if any(m in out for m in _API_OFF) and (f"project {number} " in out + " " or f"projects/{number}" in out
                                           or f"project {project} " in out + " " or f"projects/{project}" in out):
        return [], "API off"
    return None, out.strip().splitlines()[-1] if out.strip() else f"exit {rc}"


def default_accounts(project: str, number: str) -> tuple[str, ...]:
    return (f"serviceAccount:{number}-compute@developer.gserviceaccount.com",
            f"serviceAccount:{project}@appspot.gserviceaccount.com")


#: the domains Google's own service agents live in (an ordinary account cannot be made in them)
_AGENT_DOMAINS = r"(gcp-sa-[a-z0-9-]+|compute-system|serverless-robot-prod|containerregistry|cloudbuild)"


def google_agent(member: str, number: str, role: str) -> bool:
    """A Google-managed service agent of THIS project holding only the Editor Google gives it: <number>@
    cloudservices, or service-<number>@<an agent domain>.iam. Agents of another project, an ordinary
    account named service-<number>@<a project>, and Owner are not exempt."""
    if role != "roles/editor":
        return False
    n = re.escape(number)
    return bool(re.fullmatch(rf"serviceAccount:({n}@cloudservices\.gserviceaccount\.com|"
                             rf"service-{n}@{_AGENT_DOMAINS}\.iam\.gserviceaccount\.com)", member))


def broad_service_accounts(policy: dict, number: str) -> list[tuple[str, str, bool]]:
    """(member, role, conditional) for every service account holding Editor/Owner on the project, Google's
    own service agents of this project left out."""
    return sorted((m, b["role"], bool(b.get("condition"))) for b in policy.get("bindings") or []
                  if b.get("role") in BROAD for m in b.get("members") or []
                  if m.startswith("serviceAccount:") and not google_agent(m, number, b["role"]))


def strip_editor_argvs(project: str, policy: dict, number: str) -> tuple[list[list[str]], list[str]]:
    """(the exact commands that take Editor/Owner off service accounts, the ones to remove by hand). A
    conditional binding cannot be named with `--condition None`, so it is listed for the console instead."""
    cmds, by_hand = [], []
    for mem, role, conditional in broad_service_accounts(policy, number):
        if conditional:
            by_hand.append(f"{mem} ({role}, conditional)")
        else:
            cmds.append(["gcloud", "projects", "remove-iam-policy-binding", project, "--member", mem,
                         "--role", role, "--condition", "None"])
    return cmds, by_hand


def _grants(policy: object) -> list:
    """Every (role, member, conditional) in an IAM policy. A conditional binding is never counted as a grant that is there."""
    out = []
    for b in (policy.get("bindings") or []) if isinstance(policy, dict) else []:
        for m in b.get("members") or []:
            out.append((b.get("role", ""), m, bool(b.get("condition"))))
    return out


def _expected(c: ConsoleNames, services: bool) -> "tuple[dict, dict]":
    """({secret: who may read it}, {secret: who may also add a version}). An archive with the services plan is judged by
    that plan's own table (`gcptenant.READERS`), so its secrets have one list of readers, not two."""
    if not (services and c.session):
        return c.readers(), {}
    from . import gcptenant
    return {**dataclasses.replace(c, session=None).readers(), **gcptenant.READERS, **gcptenant.KIT_READERS}, gcptenant.ADDERS


def _viewers(secret: str) -> tuple:
    from . import gcptenant
    return gcptenant.VIEWERS.get(secret, ())


def node_bucket_check(deployment: str, bucket: str, account: str, run: Run, P: tuple) -> Check:
    """The chain node reads this bucket, and may add files under blocks/ranges/ and nowhere else: its own program and the
    chainspec are in it too. Not having the second yet is an older archive's, and stops nothing."""
    from .chainexport import grant
    title = "the chain node may only add history"
    pol, err = _json(run, ["gcloud", "storage", "buckets", "get-iam-policy", f"gs://{bucket}", "--format=json", *P])
    if not isinstance(pol, dict):
        return Check(title, False, f"could not read who may use {bucket} ({err})")
    may, more = grant(pol, bucket, account)
    if more:
        return Check(title, False, f"more than arann gives is allowed on {bucket}: {'; '.join(more)}. Remove it in the console")
    return Check(title, may, "it may add files under blocks/ranges/ only" if may else
                 f"it cannot save the chain's history for your disks yet. Run apply once: arann apply {deployment} --only "
                 "chain-node", required=False)


def _policy_gaps(run: Run, argv: list, want: set) -> "tuple[Optional[list], list]":
    """(the wanted (role, member) grants that are not there, what else is granted) of one IAM policy. None: unreadable."""
    pol, _err = _json(run, [*argv, "--format=json"])
    if not isinstance(pol, dict):
        return None, []
    grants = _grants(pol)
    have = {(role, m) for role, m, cond in grants if not cond}
    return sorted(want - have), sorted({f"{m} ({role}{', conditional' if cond else ''})" for role, m, cond in grants
                                        if cond or (role, m) not in want})


def approve_route(s: GcpSettings, c: ConsoleNames, run: Run, number: str) -> "tuple[list[str], list[str]]":
    """(what the console's Approve still lacks, what is granted that should not be), in words. The same queue and grants
    the cloud kit's `upgrade` insists on (`approve_route_gaps`); what cannot be read counts as missing, as it does there."""
    P = ["--project", s.project]
    sa = lambda short: f"serviceAccount:{short}@{s.project}.iam.gserviceaccount.com"        # noqa: E731
    at = [c.acts_queue, "--location", s.region, *P]
    rc, out = run(["gcloud", "tasks", "queues", "describe", *at, "--format=value(name)"])
    if rc != 0 or not (out or "").strip():
        return [f"the queue {c.acts_queue}"], []
    session, account = sa(c.session_sa), sa(c.tasks_sa)
    lacks, extra = [], []
    for what, argv, want in (
            ("the session's right to add to the queue", ["gcloud", "tasks", "queues", "get-iam-policy", *at],
             {("roles/cloudtasks.enqueuer", session)}),
            (f"the rights on the account {c.tasks_sa}",
             ["gcloud", "iam", "service-accounts", "get-iam-policy", account.split(":", 1)[1], *P],
             {("roles/iam.serviceAccountUser", session),
              ("roles/iam.serviceAccountTokenCreator",
               f"serviceAccount:service-{number}@gcp-sa-cloudtasks.iam.gserviceaccount.com")})):
        gone, more = _policy_gaps(run, argv, want)
        lacks += [what] if gone is None or gone else []
        extra += more
    pol, _err = _json(run, ["gcloud", "run", "services", "get-iam-policy", str(c.session), "--region", s.region, *P,
                            "--format=json"])
    for who in (c.tasks_sa, c.sweep_sa):
        if ("roles/run.invoker", sa(who), False) not in _grants(pol):
            lacks.append(f"the right of {who} to call the session")
    rc, out = run(["gcloud", "scheduler", "jobs", "describe", c.sweep_job, "--location", s.region, *P, "--format=value(state)"])
    if rc != 0 or (out or "").strip() != "ENABLED":
        lacks.append(f"the job {c.sweep_job}, running, which ends seats on their end date and tops up services")
    return lacks, extra


def people_bucket(s: GcpSettings) -> str:
    return f"{s.project}-people-builds"


def deploy_route(s: GcpSettings, c: ConsoleNames, run: Run, content: Optional[str] = None) -> "tuple[list[str], list[str]]":
    """(what deploying people's own services still lacks, what is granted that should not be), in words: the same grants the
    cloud kit's `people_steps` makes. What cannot be read counts as missing."""
    P = ["--project", s.project]
    sa = lambda short: f"serviceAccount:{short}@{s.project}.iam.gserviceaccount.com"        # noqa: E731
    hand, build = sa(c.toolbox_sa), sa(c.people_build_sa)
    # both run what people wrote, so neither may hold a thing beyond this, by name or as part of everybody. For the first it is
    # also what keeps one service from reading the settings of another, which hold its key (custodian_toolbox/service_identity.py)
    theirs = (sa(c.people_sa) + " ", build + " ", "allUsers ", "allAuthenticatedUsers ", "principalSet:")
    lost, extra = [], []
    for argv, want in (
            (["gcloud", "run", "services", "get-iam-policy", c.toolbox_sa, "--region", s.region, *P],
             {("roles/run.invoker", sa(c.session_sa))}),
            *((["gcloud", "iam", "service-accounts", "get-iam-policy", sa(x).split(":", 1)[1], *P],
               {("roles/iam.serviceAccountUser", hand)}) for x in (c.people_sa, c.people_build_sa)),
            (["gcloud", "artifacts", "repositories", "get-iam-policy", c.people_repo, "--location", s.region, *P],
             {("roles/artifactregistry.reader", hand), ("roles/artifactregistry.writer", build)})):
        gone, more = _policy_gaps(run, argv, want)
        lost += [argv] if gone is None or gone else []
        extra += more
    # a bucket and the project carry grants of their own (Google's, the owner's), so only what is wanted is asked of them
    for argv, want in (
            (["gcloud", "storage", "buckets", "get-iam-policy", f"gs://{people_bucket(s)}", *P],
             {("roles/storage.objectAdmin", hand), ("roles/storage.legacyBucketReader", hand), ("roles/storage.legacyObjectReader", build)}),
            (["gcloud", "projects", "get-iam-policy", s.project],
             {("roles/logging.logWriter", build), ("roles/cloudbuild.builds.editor", hand),
              ("roles/serviceusage.serviceUsageConsumer", hand), (f"projects/{s.project}/roles/{c.people_role}", hand)})):
        gone, more = _policy_gaps(run, argv, want)
        lost += [argv] if gone is None or gone else []
        extra += [x for x in more if x.startswith(theirs)]
    if content:                             # unreadable: `index_stores_check` says so. A Google group's members cannot be seen
        _gone, more = _policy_gaps(run, ["gcloud", "storage", "buckets", "get-iam-policy", f"gs://{content}", *P], set())
        extra += [x for x in more if x.startswith(theirs)]
    return (["the right to deploy people's own services"] if lost else []), extra


KEEPER_MAY = frozenset(("compute.instances.get", "compute.instances.start", "compute.instances.stop"))


def keeper_check(s: GcpSettings, c: ConsoleNames, run: Run, node: str, project_policy: Optional[dict]) -> Check:
    """The service that starts and stops the chain node: who may ask it, and that it may do that and nothing else."""
    from . import gcptenant
    P = ["--project", s.project]
    sa = lambda short: f"serviceAccount:{short}@{s.project}.iam.gserviceaccount.com"        # noqa: E731
    me, role = sa(c.keeper_sa), f"projects/{s.project}/roles/{c.keeper_role}"
    lacks, extra = [], []
    callers = (gcptenant.RELAY_SA, c.toolbox_sa, gcptenant.PROCESSOR_SA, gcptenant.INTAKE_SA, c.keeper_clock_sa)
    gone, more = _policy_gaps(run, ["gcloud", "run", "services", "get-iam-policy", c.keeper_sa, "--region", s.region, *P],
                              {("roles/run.invoker", sa(x)) for x in callers})
    lacks += ["who may ask it"] if gone is None or gone else []
    extra += more
    gone, more = _policy_gaps(run, ["gcloud", "compute", "instances", "get-iam-policy", node, "--zone", s.node_zone, *P], {(role, me)})
    lacks += ["its right to start and stop the chain node"] if gone is None or gone else []
    extra += [x for x in more if x.startswith(me)]
    got, _err = _json(run, ["gcloud", "iam", "roles", "describe", c.keeper_role, *P, "--format=json"])
    may = set((got or {}).get("includedPermissions") or []) if isinstance(got, dict) else set()
    lacks += [] if may >= KEEPER_MAY else ["the role it does that with"]
    extra += [f"{x} in the role {c.keeper_role}" for x in sorted(may - KEEPER_MAY)]
    theirs = (me, sa(c.keeper_clock_sa))
    extra += [f"{m} ({r}) on the whole project" for r, m, _c in _grants(project_policy) if m in theirs]
    rc, out = run(["gcloud", "scheduler", "jobs", "describe", c.keeper_job, "--location", s.region, *P, "--format=value(state)"])
    if rc != 0 or (out or "").strip() != "ENABLED":
        lacks.append(f"the job {c.keeper_job}, running, which asks it every ten minutes")
    return Check("auto-pause", not lacks and not extra,
                 "the keeper may start and stop the chain node, and nothing else" if not lacks and not extra else
                 (f"also granted: {', '.join(extra)}; remove it. " if extra else "") +
                 (f"missing, or it cannot be read: {'; '.join(lacks)}. Try again on Auto-pause in the checklist makes it" if lacks else ""),
                 required=bool(extra))


def _narrow(s: GcpSettings, c: ConsoleNames, run: Run) -> bool:
    """Is the role the toolbox deploys people's services with still what the kit made: one that calls no service, opens no
    shell in one, deletes none and opens none to others? Someone can add to a role, so it is read. Unreadable is no."""
    desc, _err = _json(run, ["gcloud", "iam", "roles", "describe", c.people_role, "--project", s.project, "--format=json"])
    may = desc.get("includedPermissions") if isinstance(desc, dict) else None
    return isinstance(may, list) and bool(may) and all(
        re.fullmatch(r"run\.[a-zA-Z]+\.(get|list|getIamPolicy)|run\.services\.(create|update)", str(x)) for x in may)


def index_may_store(deployment: str, s: GcpSettings, run: Run) -> Optional[bool]:
    """May the index store files in the content bucket? An upload link does what its account may do. None: unreadable."""
    n = names(deployment, s)
    gone, _more = _policy_gaps(run, ["gcloud", "storage", "buckets", "get-iam-policy", f"gs://{n['content']}", "--project",
                                     s.project], {(INDEX_STORES_ROLE, f"serviceAccount:{n['sa']('index')}")})
    return None if gone is None else not gone


def index_stores_check(deployment: str, s: GcpSettings, run: Run) -> Check:
    """Not having it is an older archive's: a warning, since the apply this doctor runs before is what makes it."""
    may = index_may_store(deployment, s, run)
    return Check("people can add files", may is True, "the index may store what it hands out upload links for" if may else
                 "could not read who may store files" if may is None else
                 "the index may not store files yet, so every upload is refused: installing or updating Storage and index "
                 "allows it", required=False)


def index_queue_check(deployment: str, s: GcpSettings, run: Run) -> Check:
    """The queue a one-key archive's index works through. Missing is a warning: the apply this doctor runs before is what
    makes it."""
    who = f"serviceAccount:{names(deployment, s)['sa']('index')}"
    at = [INDEX_QUEUE, "--location", s.region, "--project", s.project]
    later = "installing or updating Storage and index makes it; until then the index takes no report of who may read what"
    rc, out = run(["gcloud", "tasks", "queues", "describe", *at, "--format=value(name)"])
    if rc != 0 or not (out or "").strip():
        return Check("index queue", False, f"there is no queue {INDEX_QUEUE} yet: {later}", required=False)
    gone, extra = _policy_gaps(run, ["gcloud", "tasks", "queues", "get-iam-policy", *at], {("roles/cloudtasks.enqueuer", who)})
    if extra:
        return Check("index queue", False, f"also granted on {INDEX_QUEUE}: {', '.join(extra)}; remove it")
    if gone is None or gone:
        return Check("index queue", False, f"the index may not add to {INDEX_QUEUE} yet: {later}", required=False)
    return Check("index queue", True, f"{INDEX_QUEUE} is there, and only the index may add to it")


def console_checks(s: GcpSettings, c: ConsoleNames, run: Run, project_policy: Optional[dict] = None, *,
                   content: Optional[str] = None,
                   services: bool = False, number: str = "") -> list[Check]:
    """Read-only checks of the console half (see the module note). A check that could not measure fails. `services`: this
    archive also has the services plan (`gcptenant`)."""
    P = ["--project", s.project]
    out: list[Check] = []
    sa = lambda short: f"serviceAccount:{short}@{s.project}.iam.gserviceaccount.com"        # noqa: E731

    rc, text = run(["gcloud", "app", "services", "list", "--format=value(id)", *P])
    if rc != 0:
        out.append(Check("console services", False, "could not list the App Engine services (is there an App Engine app yet? "
                                                    "`arann apply` makes it): " + (text.strip()[:160] or "no answer")))
    else:
        have = {l.strip() for l in text.splitlines() if l.strip()}
        allowed = {"default", "index", *c.app_services}
        missing = [x for x in ("default", *c.app_services) if x not in have]
        foreign = sorted(have - allowed)
        ok = not missing and not foreign
        out.append(Check("console services", ok, f"App Engine runs {', '.join(sorted(have))}" if ok else
                         (f"not deployed yet: {', '.join(missing)}. " if missing else "") +
                         (f"not this deployment's: {', '.join(foreign)} (a deployment goes in a project of its own)" if foreign else "")))

    for name in (c.auth_sa, c.web_sa, *((c.session_sa,) if c.session else ())):
        rc, _ = run(["gcloud", "iam", "service-accounts", "describe", f"{name}@{s.project}.iam.gserviceaccount.com", *P,
                     "--format=value(email)"])
        out.append(Check(f"account {name}", rc == 0, "exists" if rc == 0 else
                         "missing: ops/selfhost/deploy.py makes it (its own account, never the default one)"))

    expected, adders = _expected(c, services)
    for secret, readers in expected.items():
        rc, vers = run(["gcloud", "secrets", "versions", "list", secret, *P, "--filter=state=ENABLED", "--limit=1",
                        "--format=value(name)"])
        has_value = rc == 0 and bool(vers.strip())
        out.append(Check(f"secret {secret}", has_value, "exists and has a value" if has_value else
                         ("has no enabled value" if rc == 0 else "does not exist or cannot be read")))
        pol, err = _json(run, ["gcloud", "secrets", "get-iam-policy", secret, *P, "--format=json"])
        if not isinstance(pol, dict):
            out.append(Check(f"readers of {secret}", False, f"could not read who may read it ({err})"))
            continue
        want, may_add = {sa(r) for r in readers}, {sa(r) for r in adders.get(secret, ())}
        may_view = {sa(r) for r in _viewers(secret)} if adders else set()
        grants = _grants(pol)
        have = {m for role, m, cond in grants if role == "roles/secretmanager.secretAccessor" and not cond}
        # anything else on this secret is too much: another reader, a stronger or custom role, or a conditional grant
        extra = sorted({f"{m} ({role}{', conditional' if cond else ''})" for role, m, cond in grants
                        if cond or not (role == "roles/secretmanager.secretAccessor" and m in want
                                        or role == "roles/secretmanager.secretVersionAdder" and m in may_add
                                        or role == "roles/secretmanager.viewer" and m in may_view)})
        absent = sorted(want - have)
        out.append(Check(f"readers of {secret}", not extra and not absent,
                         f"only {', '.join(readers)} can read it" if not extra and not absent else
                         (f"also granted: {', '.join(extra)}. " if extra else "") +
                         (f"cannot read it yet: {', '.join(absent)}" if absent else "")))

    if c.session:
        pol, err = _json(run, ["gcloud", "run", "services", "get-iam-policy", c.session, "--region", s.region, *P, "--format=json"])
        if not isinstance(pol, dict):
            out.append(Check("session is private", False, f"could not read who may call the session ({err or 'not deployed yet'})"))
        else:
            grants = _grants(pol)
            web, may = sa(c.web_sa), {sa(c.web_sa), sa(c.tasks_sa), sa(c.sweep_sa)}
            ok_grant = any(role == "roles/run.invoker" and m == web and not cond for role, m, cond in grants)
            extra = sorted({f"{m} ({role}{', conditional' if cond else ''})" for role, m, cond in grants
                            if not (role == "roles/run.invoker" and m in may and not cond)})
            public = sorted({m for _r, m, _c in grants if m in PUBLIC})
            # a project-level run role lets its holder call EVERY Cloud Run service, this one included
            wide = sorted({f"{m} ({role})" for role, m, _c in _grants(project_policy)
                           if role.startswith("roles/run.") or role.startswith("projects/")
                           if not m.startswith("serviceAgent:") and "gcp-sa-" not in m
                           and not (services and not _c and m == sa(c.toolbox_sa)
                                    and role == f"projects/{s.project}/roles/{c.people_role}" and _narrow(s, c, run))})
            ok = ok_grant and not extra and not public and not wide
            out.append(Check("session is private", ok, f"only {c.web_sa}, the approvals queue ({c.tasks_sa}) and "
                             f"the seat end-date job ({c.sweep_sa}) may call it"
                             if ok else
                             (f"PUBLIC: {', '.join(public)}. " if public else "") +
                             (f"also granted on it: {', '.join(extra)}. " if extra else "") +
                             (f"granted on the whole project (reaches this service too): {', '.join(wide)}. " if wide else "") +
                             ("" if ok_grant else "the console cannot call it yet")))
        lacks, extra = approve_route(s, c, run, number)
        out.append(Check("approvals queue", not lacks and not extra,
                         "what you approve goes through a queue only the session may add to" if not lacks and not extra else
                         (f"also granted: {', '.join(extra)}; remove it. " if extra else "") +
                         (f"the console cannot do all it should (approve, or end a seat on its date), because this is missing or cannot "
                          f"be read: {'; '.join(lacks)}. Run apply once, which makes it (Try again on Toolbox and session in the "
                          f"checklist does that)"
                          if lacks else ""), required=bool(extra)))
        if services:
            lacks, extra = deploy_route(s, c, run, content)
            out.append(Check("people's services", not lacks and not extra,
                             "they are built and run as accounts that hold nothing of the archive" if not lacks and not extra else
                             (f"also granted: {', '.join(extra)}; remove it. " if extra else "") +
                             (f"the console cannot deploy them, because {lacks[0]} is missing or cannot be read. Try again on Toolbox "
                              f"and session in the checklist makes it" if lacks else ""), required=bool(extra)))
    return out


def checks(deployment: str, s: GcpSettings, run: Run = gcloud, *, removing: frozenset = frozenset(),
           console: Optional[ConsoleNames] = None, own_services: tuple = (), index_queue: bool = False,
           own_app: bool = False, keeper: bool = False) -> list[Check]:
    """`own_services`: the Cloud Run services this archive has beside `media` (a one-key archive: `gcptenant`).
    `index_queue`: its index works through a queue (a one-key archive).
    `keeper`: it has the service that puts its chain node to sleep (autopause.py).
    `own_app`: this archive made the project's App Engine application, so the buckets Google makes with it are its own.
    `removing`: default accounts ("compute", "appspot") whose Editor an apply in progress is about to take
    off with a later item; their grant is reported, not failed, so the apply can reach that item."""
    P = ["--project", s.project]
    out: list[Check] = []

    rc, who = run(["gcloud", "auth", "list", "--filter=status:ACTIVE", "--format=value(account)"])
    signed = rc == 0 and bool(who.strip())
    out.append(Check("signed in", signed, "gcloud has an active account" if signed else
                     "not signed in: run `gcloud auth login` in your terminal"))
    if not signed:
        return out

    proj, err = _json(run, ["gcloud", "projects", "describe", s.project, "--format=json"])
    number = str(proj.get("projectNumber") or "") if isinstance(proj, dict) else ""
    alive = isinstance(proj, dict) and proj.get("lifecycleState") == "ACTIVE" and number.isdigit()
    out.append(Check("project", alive, f"{s.project} is active" if alive else
                     f"{s.project}: {err or 'not ACTIVE, or no project number'} — create it, or name another "
                     f"with --project"))
    if not alive:
        return out

    bill, err = _json(run, ["gcloud", "billing", "projects", "describe", s.project, "--format=json"])
    linked = isinstance(bill, dict) and bill.get("billingEnabled") is True
    account = (bill or {}).get("billingAccountName", "").rsplit("/", 1)[-1] if isinstance(bill, dict) else ""
    out.append(Check("billing", linked, f"linked to billing account {account}" if linked else
                     f"{err or 'billing is not enabled'} — link it: gcloud billing projects link {s.project} "
                     f"--billing-account=<account>"))

    if linked:
        # --billing-project: the Budget API is billed to a quota project; without it gcloud uses the ACTIVE
        # project, where the API is usually off (found in the first live run, A7.6)
        budgets, err = _json(run, ["gcloud", "billing", "budgets", "list", f"--billing-account={account}",
                                   f"--billing-project={s.project}", "--format=json"])
        mine = covering(budgets, s.project, number) if isinstance(budgets, list) else []
        if mine or budgets is None:
            out.append(Check("budget", bool(mine), f"covered by: {', '.join(mine)}" if mine else
                             f"could not read budgets ({err})" + (
                                 f"; the Budget API must be on in {s.project}: gcloud services enable "
                                 f"billingbudgets.googleapis.com --project {s.project}"
                                 if any(m in (err or "") for m in _API_OFF) else "")))
        else:
            # a budget is in the BILLING ACCOUNT's currency (a USD amount on an SGD account is refused)
            rc, cur = run(["gcloud", "billing", "accounts", "describe", account, "--format=value(currencyCode)"])
            cur = cur.strip() if rc == 0 and cur.strip().isalpha() else "<the account's currency>"
            out.append(Check("budget", False,
                             f"no budget with an alert covers the whole of this project — make one before anything "
                             f"is created (gcloud billing budgets create --billing-account={account} --display-name="
                             f"arann-{deployment} --budget-amount=<amount>{cur} --filter-projects=projects/{number} "
                             f"--threshold-rule=percent=0.5 --threshold-rule=percent=0.9 --billing-project={s.project})"))
    else:
        out.append(Check("budget", False, "needs billing first"))

    n = names(deployment, s)
    own_buckets = (n["content"], n["artifacts"], n["build"])
    # the console half (self-host): the buckets Google makes for App Engine and Cloud Run builds, and its one Cloud Run service
    google_buckets = ((f"staging.{s.project}.appspot.com", f"{s.project}.appspot.com", f"artifacts.{s.project}.appspot.com",
                       f"us.artifacts.{s.project}.appspot.com", f"eu.artifacts.{s.project}.appspot.com",
                       f"asia.artifacts.{s.project}.appspot.com",
                       f"{s.project}_cloudbuild", f"run-sources-{s.project}-{s.region}",
                       *((people_bucket(s), f"{s.project}-keeper") if own_services else ()))
                      if console or own_services else
                      (f"staging.{s.project}.appspot.com", f"{s.project}.appspot.com") if own_app else ())
    # arann-<dep>-node-<n>, and the temporary VMs of arann/nodebuild.py: arann-<dep>-build-<commit>-<n>, -raw-<spec>-<n>
    # and -try-<spec>-<n>, a chain upgrade's trial
    own_vm = re.compile(rf"^arann-{re.escape(deployment)}-(node|(build|raw|try)-[0-9a-f]{{8}})-\d+$")
    own_run = [[o, s.region] for o in ("media", *own_services)] + ([[console.session, s.region]] if console and console.session else [])
    # people's own services, which the console deploys: known by the account they run as, which holds nothing of the archive
    people = f"{(console or ConsoleNames()).people_sa}@{s.project}.iam.gserviceaccount.com"
    foreign: list[str] = []
    unknown: list[str] = []
    for what, argv, mine in (
            ("VMs", ["gcloud", "compute", "instances", "list", "--format=value(name)", *P],
             lambda x: bool(own_vm.match(x))),
            ("buckets", ["gcloud", "storage", "buckets", "list", "--format=value(name)", *P],
             lambda x: x in own_buckets or x in google_buckets),
            ("functions", ["gcloud", "functions", "list", "--format=value(name)", *P], lambda x: False),
            # every region: no --region, and the region is printed so `media` elsewhere is not taken for ours
            ("Cloud Run services", ["gcloud", "run", "services", "list",
                                    "--format=value(metadata.name,metadata.labels.\"cloud.googleapis.com/location\","
                                    "spec.template.spec.serviceAccountName)", *P],
             lambda x: x.split()[:2] in own_run or bool(own_services) and x.split()[1:] == [s.region, people])):
        found, err = _listing(run, argv, s.project, number)
        if found is None:
            unknown.append(f"{what} ({err})")
        else:
            foreign += [f"{what[:-1] if what.endswith('s') else what}: {x}" for x in found if not mine(x)]
    iso = not foreign and not unknown
    out.append(Check("isolated", iso, f"{s.project} holds nothing but this deployment's" if iso else
                     ("; ".join(foreign) + " — a deployment goes in a project of its own" if foreign else "") +
                     ("; could not list " + ", ".join(unknown) if unknown else "")))

    policy, err = _json(run, ["gcloud", "projects", "get-iam-policy", s.project, "--format=json"])
    if not isinstance(policy, dict):
        for name in ("no project-wide secret access", "no service account is Editor", "nothing public"):
            out.append(Check(name, False, f"could not read the project's IAM policy ({err})"))
    else:
        binds = policy.get("bindings") or []
        wide = sorted({f"{m} ({b['role']})" for b in binds for m in b.get("members") or []
                       if b.get("role") in SECRET_WIDE or (b.get("role") == "roles/owner"
                                                           and m.startswith("serviceAccount:"))})
        out.append(Check("no project-wide secret access", not wide,
                         "secretAccessor is granted per secret only" if not wide else
                         f"{', '.join(wide)} can read EVERY secret in the project; grant it on each secret "
                         f"instead and remove it from the project"))
        compute, appspot = default_accounts(s.project, number)
        skip = {m for key, m in (("compute", compute), ("appspot", appspot)) if key in removing}
        trimmed = {**policy, "bindings": [{**b, "members": [m for m in b.get("members") or []
                                                             if not (m in skip and b.get("role") == "roles/editor")]}
                                          for b in policy.get("bindings") or []]}
        fixes, by_hand = strip_editor_argvs(s.project, trimmed, number)
        detail = []
        if fixes:
            detail.append("remove: " + " ; ".join(" ".join(a) for a in fixes))
        if by_hand:
            detail.append("remove in the console (a conditional binding): " + ", ".join(by_hand))
        out.append(Check("no service account is Editor", not (fixes or by_hand),
                         "no service account holds Editor/Owner (Google gives the default ones Editor when an "
                         "API is turned on)" if not (fixes or by_hand) else "; ".join(detail)))
        public = sorted({f"{m} ({b.get('role')})" for b in binds for m in b.get("members") or [] if m in PUBLIC})
        out.append(Check("nothing public", not public, "no allUsers / allAuthenticatedUsers on the project"
                         if not public else f"public on the project: {', '.join(public)}"))

    # Found on the live test: turning Compute on makes Google create the `default` network with SSH and RDP open to the
    # whole internet. Nothing arann makes uses it (the node has a network of its own), so its open rules are only a
    # door left open: they fail here, with the commands that remove them.
    rules, err = _json(run, ["gcloud", "compute", "firewall-rules", "list", "--format=json", *P])
    if isinstance(rules, list):
        anywhere = {"0.0.0.0/0", "::/0"}                     # IPv4 and IPv6 (review of #1231)
        wide = sorted((r.get("name", "?"), (r.get("network") or "").rsplit("/", 1)[-1] or "?") for r in rules
                      if anywhere & set(r.get("sourceRanges") or []) and r.get("direction", "INGRESS") == "INGRESS"
                      and not (r.get("disabled") or False))
        rule_names = " ".join(n for n, _ in wide)
        fix = f"gcloud compute firewall-rules delete {rule_names} --project {s.project}" if wide else ""
        nets = sorted({net for _, net in wide})
        # only the rules are named for removal: a network may carry other things (a console's VPC connector uses
        # one), so deleting it is never suggested blindly
        out.append(Check("no firewall open to the internet", not wide,
                         "no firewall rule lets the whole internet in" if not wide else
                         f"open to the whole internet: {', '.join(f'{n} (network {net})' for n, net in wide)}; remove: {fix}."
                         + (f" If nothing uses network {nets[0]} (Google makes `default` when Compute is turned on), delete "
                            f"it too" if nets == ["default"] else "")))
    elif "SERVICE_DISABLED" in err or "has not been used" in err:
        out.append(Check("no firewall open to the internet", True, "Compute is not on yet, so there is no network"))
    else:
        out.append(Check("no firewall open to the internet", False, f"could not list the firewall rules: {err[-160:]}"))

    for b in own_buckets:
        desc, err = _json(run, ["gcloud", "storage", "buckets", "describe", f"gs://{b}", "--format=json", *P])
        if desc is None and re.search(r"not found: 404\.?\s*$", err):
            out.append(Check(f"bucket {b}", True, "not made yet"))
        elif not isinstance(desc, dict):
            out.append(Check(f"bucket {b}", False, f"could not read it ({err})"))
        else:
            pap = str(desc.get("public_access_prevention") or "").lower()
            ubla = bool((desc.get("uniform_bucket_level_access") or desc.get("uniformBucketLevelAccess")))
            good = pap == "enforced" and ubla
            out.append(Check(f"bucket {b}", good, "private: public access prevention enforced, uniform access"
                             if good else f"not private enough (public access prevention {pap or 'unset'}, "
                                          f"uniform access {'on' if ubla else 'off'})"))
            if b == n["artifacts"]:
                out.append(node_bucket_check(deployment, b, n["sa"]("node"), run, P))
            if b == n["content"]:
                out.append(index_stores_check(deployment, s, run))

    if index_queue:
        out.append(index_queue_check(deployment, s, run))
    if console is not None:
        out += console_checks(s, console, run, policy if isinstance(policy, dict) else None, content=n["content"],
                              services=bool(own_services), number=number)
    if keeper:
        out.append(keeper_check(s, console or ConsoleNames(), run, n["node"], policy if isinstance(policy, dict) else None))

    # the parts that stay on this machine reach GCP with your application-default login (A7.5): checked by
    # its exit code only; the token gcloud prints is never kept or shown
    rc, _ = run(["gcloud", "auth", "application-default", "print-access-token"])
    out.append(Check("application-default login", rc == 0,
                     "set: what stays on this machine can reach GCP" if rc == 0 else
                     "not set: run `gcloud auth application-default login` before the parts that stay here "
                     "(the watcher, the toolbox) can read GCP", required=False))

    rc, enabled = run(["gcloud", "services", "list", "--enabled", "--format=value(config.name)", *P])
    if rc == 0:
        have = {l.strip() for l in enabled.splitlines() if l.strip()}
        from .gcptenant import APIS as SERVICES
        wanted = dict.fromkeys([*APIS, *(SERVICES if own_services else ()), *((TASKS_API,) if index_queue or (console and console.session) else ())])
        missing = [a for a in wanted if a not in have]
        out.append(Check("APIs", not missing, "all on" if not missing else
                         f"arann apply turns on: {', '.join(missing)}", required=False))
    else:
        out.append(Check("APIs", False, "could not list the enabled APIs", required=False))
    return out
