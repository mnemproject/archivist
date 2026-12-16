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
secrets (each exists and has a value), who may read each secret (exactly the expected accounts, never anyone else), and that the
session is private (only the console's account may invoke it). The names mirror ops/selfhost/deploy.py in mnem-cloud.
"""
from __future__ import annotations

import json
import subprocess
import re
from dataclasses import dataclass
from typing import Callable, Optional

from .doctor import Check
from .gcprender import APIS, GcpSettings, names

Run = Callable[[list], "tuple[int, str]"]


@dataclass(frozen=True)
class ConsoleNames:
    """The names the self-host console half uses (ops/selfhost/deploy.py in mnem-cloud defines them; keep in step)."""
    session: Optional[str] = "custodian-session"      # None: a console without the archive link (no session half yet)
    app_services: tuple = ("auth", "console")
    auth_sa: str = "selfhost-auth"
    web_sa: str = "selfhost-web"
    session_sa: str = "selfhost-session"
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


def _json(run: Run, argv: list) -> tuple[Optional[object], str]:
    rc, out = run(argv)
    if rc != 0:
        return None, out.strip().splitlines()[-1] if out.strip() else f"exit {rc}"
    try:
        return json.loads(out or "null"), ""
    except ValueError:
        return None, "gcloud answered something that is not JSON"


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


def console_checks(s: GcpSettings, c: ConsoleNames, run: Run, project_policy: Optional[dict] = None) -> list[Check]:
    """Read-only checks of the console half (see the module note). A check that could not measure fails."""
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

    for secret, readers in c.readers().items():
        rc, vers = run(["gcloud", "secrets", "versions", "list", secret, *P, "--filter=state=ENABLED", "--limit=1",
                        "--format=value(name)"])
        has_value = rc == 0 and bool(vers.strip())
        out.append(Check(f"secret {secret}", has_value, "exists and has a value" if has_value else
                         ("has no enabled value" if rc == 0 else "does not exist or cannot be read")))
        pol, err = _json(run, ["gcloud", "secrets", "get-iam-policy", secret, *P, "--format=json"])
        if not isinstance(pol, dict):
            out.append(Check(f"readers of {secret}", False, f"could not read who may read it ({err})"))
            continue
        want = {sa(r) for r in readers}
        grants = _grants(pol)
        have = {m for role, m, cond in grants if role == "roles/secretmanager.secretAccessor" and not cond}
        # anything else on this secret is too much: another reader, a stronger or custom role, or a conditional grant
        extra = sorted({f"{m} ({role}{', conditional' if cond else ''})" for role, m, cond in grants
                        if not (role == "roles/secretmanager.secretAccessor" and not cond and m in want)})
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
            web = sa(c.web_sa)
            ok_grant = any(role == "roles/run.invoker" and m == web and not cond for role, m, cond in grants)
            extra = sorted({f"{m} ({role}{', conditional' if cond else ''})" for role, m, cond in grants
                            if not (role == "roles/run.invoker" and m == web and not cond)})
            public = sorted({m for _r, m, _c in grants if m in PUBLIC})
            # a project-level run role lets its holder call EVERY Cloud Run service, this one included
            wide = sorted({f"{m} ({role})" for role, m, _c in _grants(project_policy)
                           if role.startswith("roles/run.") or role.startswith("projects/")
                           if not m.startswith("serviceAgent:") and "gcp-sa-" not in m})
            ok = ok_grant and not extra and not public and not wide
            out.append(Check("session is private", ok, f"only {c.web_sa} may call it" if ok else
                             (f"PUBLIC: {', '.join(public)}. " if public else "") +
                             (f"also granted on it: {', '.join(extra)}. " if extra else "") +
                             (f"granted on the whole project (reaches this service too): {', '.join(wide)}. " if wide else "") +
                             ("" if ok_grant else "the console cannot call it yet")))
    return out


def checks(deployment: str, s: GcpSettings, run: Run = gcloud, *, removing: frozenset = frozenset(),
           console: Optional[ConsoleNames] = None) -> list[Check]:
    """`removing`: default accounts ("compute", "appspot") whose Editor an apply in progress is about to take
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
        mine = []
        if isinstance(budgets, list):
            for b in budgets:
                f = b.get("budgetFilter") or {}
                projects = f.get("projects") or []
                narrowed = any(f.get(k) for k in ("services", "labels", "subaccounts", "resourceAncestors",
                                                  "customPeriod"))
                alerts = bool(b.get("thresholdRules"))
                covers = not projects or f"projects/{number}" in projects or f"projects/{s.project}" in projects
                if covers and not narrowed and alerts:
                    mine.append(b.get("displayName") or b.get("name", "?"))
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
                       f"{s.project}_cloudbuild", f"run-sources-{s.project}-{s.region}") if console else ())
    own_vm = re.compile(rf"^{re.escape(n['node'].rsplit('-', 1)[0])}-\d+$")      # arann-<dep>-node-<n>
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
                                    "--format=value(metadata.name,metadata.labels.\"cloud.googleapis.com/location\")",
                                    *P], lambda x: x.split() == ["media", s.region]
                                    or bool(console and console.session and x.split() == [console.session, s.region]))):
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

    if console is not None:
        out += console_checks(s, console, run, policy if isinstance(policy, dict) else None)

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
        missing = [a for a in APIS if a not in have]
        out.append(Check("APIs", not missing, "all on" if not missing else
                         f"arann apply turns on: {', '.join(missing)}", required=False))
    else:
        out.append(Check("APIs", False, "could not list the enabled APIs", required=False))
    return out
