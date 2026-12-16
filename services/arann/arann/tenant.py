"""Tenant management: look at, plan, and (Cloud Run only) upgrade a HOSTED tenant that arann did not create.

`arann tenant check`         read-only: every Cloud Run service and App Engine service of the tenant project, what
                             is live, which archivist / cloud commits it was built from, how far behind, and the
                             release flags that apply. Only `gcloud ... list`; a write verb is refused in code.
`arann tenant plan-upgrade`  prints the steps and exact commands for ONE Cloud Run service. Changes nothing.
`arann tenant upgrade --yes` runs that plan: build (only with --context), a revision with NO traffic, Ready, the
                             health route, then the traffic shift. Any failure puts the previous revision back at 100%.

What it never touches: App Engine (read-only here), the services named in NEVER (`portkey-sg` is the live site),
the chain, Secret Manager, IAM, or env vars (the new revision inherits the service's own config: the deploy passes
`--image` and nothing else). It never prints an env var's value, a token, or a secret; env vars are listed by NAME.
docs/tenant-management.md says what is built and what is not.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
from datetime import datetime, timezone
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from . import tenant_install as _install
from .manifest import REPO_ROOT

#: services this lane never changes, whatever it is asked: `portkey-sg` is the tenant's LIVE public site, and the
#: App Engine `default` service App Engine requires. (App Engine is read-only here anyway; the names also guard a
#: Cloud Run service someone gives one of them.)
NEVER = ("portkey-sg", "default")
DEFAULT_REGION = "asia-southeast1"
HEALTH_ROUTE = "/healthz"
#: the "hold": while this NAME is among a service's env names, new key grants stay v1 until the person releases it
HOLD_ENV = "MNEM_KEY_DELIVERY_HYBRID"
#: gcloud verbs `check` may run. Anything else is refused before it reaches gcloud.
#: the ONLY commands `check` may run, as (command words, number of positional names after them)
_READ_COMMANDS = {("run", "services", "list"): 0, ("run", "revisions", "list"): 0, ("app", "versions", "list"): 0,
                  ("app", "services", "list"): 0, ("run", "services", "describe"): 1, ("run", "revisions", "describe"): 1}
_WRITE_WORDS = {"deploy", "update", "update-traffic", "delete", "submit", "set-traffic", "create", "stop", "start",
                "migrate", "add-iam-policy-binding", "remove-iam-policy-binding", "set-iam-policy", "replace"}
_PROJECT_RE = re.compile(r"[a-z][a-z0-9-]{4,28}[a-z0-9]")
_SERVICE_RE = re.compile(r"[a-z]([-a-z0-9]{0,61}[a-z0-9])?")
_REGION_RE = re.compile(r"[a-z]+-[a-z]+[0-9]+")


#: gcloud flags that REPLACE every env var or secret (or clear them), and the global `--flags-file`, which can carry any of
#: them. `upgrade` may only ever use the `--update-env-vars` / `--remove-env-vars` (and `--update-secrets` /
#: `--remove-secrets`) families, which change named entries and leave the rest alone. (`--set-secrets` removes all existing
#: secrets first, including secret-sourced env vars.)
_ENV_REPLACERS = ("--set-env-vars", "--clear-env-vars", "--env-vars-file", "--set-secrets", "--clear-secrets", "--flags-file")


class TenantError(RuntimeError):
    """Refused or failed; the message says what, and (for an upgrade) where the traffic is."""


class RestoreFailed(TenantError):
    """The traffic restore after a failed upgrade itself failed: the message carries the rollback command."""


Runner = Callable[[list], "tuple[int, str, str]"]


def real_run(argv: list) -> "tuple[int, str, str]":  # pragma: no cover - the real thing
    # stdin is closed: nothing gcloud asks can wait for, or be answered by, a keyboard
    r = subprocess.run(argv, capture_output=True, text=True, timeout=1800, stdin=subprocess.DEVNULL)
    return r.returncode, r.stdout, r.stderr


_SCRUB = [(re.compile(r"ya29\.[\w.-]+|eyJ[\w.-]{10,}|(?i:bearer)\s+\S+"), "<token>"),
          (re.compile(r"(?i)\b([\w-]*(?:token|secret|password|passwd|mnemonic|key|credential)[\w-]*)\s*[=:]\s*\S+"), r"\1=<hidden>"),
          (re.compile(r"[A-Za-z0-9+/_-]{32,}={0,2}"), "<hidden>")]


def scrub(text: str, limit: int = 300) -> str:
    """gcloud's own words with anything that looks like a token, key or secret value taken out, then cut short."""
    for rx, sub in _SCRUB:
        text = rx.sub(sub, text or "")
    return text.strip()[:limit]


def _positional(argv: list) -> list:
    """The command words: everything before the first flag (flag VALUES, like a project name, are not command words)."""
    out = []
    for a in argv[1:]:
        if a.startswith("-"):
            break
        out.append(a)
    return out


def read_only(run: Runner) -> Runner:
    """A runner that refuses everything but `gcloud ... list|describe`: `tenant check` is built on this."""
    def guarded(argv: list):
        words = _positional(argv)
        ok = any(tuple(words[:len(c)]) == c and len(words) == len(c) + n for c, n in _READ_COMMANDS.items())
        if argv[:1] != ["gcloud"] or not ok or _WRITE_WORDS & set(words):
            raise TenantError(f"tenant check is read-only; refused: {' '.join(argv[:4])}")
        return run(argv)
    return guarded


def refuse_env_replace(argv: list) -> None:
    """Refuse a gcloud argv that would replace every env var: `--set-env-vars`, `--clear-env-vars`, `--env-vars-file`
    (any spelling gcloud accepts, `--flag=...` or `--flag ...`). The message names the flag, never a value."""
    for a in argv:
        flag = str(a).split("=", 1)[0]
        if flag in _ENV_REPLACERS:
            raise TenantError(f"refused: {flag} replaces EVERY env var or secret of the service, or can carry a flag that does "
                              "(the key-delivery hold included). Use --update-env-vars / --remove-env-vars / --update-secrets, "
                              "which change only the names you give")


def env_guarded(run: Runner) -> Runner:
    """A runner that applies `refuse_env_replace` to every command before it reaches gcloud."""
    def guarded(argv: list):
        refuse_env_replace(argv)
        return run(argv)
    return guarded


def default_journal(project: str) -> Path:
    """`<ARANN_HOME>/_arann/tenant-journal/<project>.jsonl` (ARANN_HOME defaults to ~/.mnem-archivist)."""
    from . import cli                           # the one place ARANN_HOME is resolved (and a path with spaces refused)
    try:
        home = cli.home()
    except SystemExit as e:
        raise TenantError(str(e)) from e
    return home / "_arann" / "tenant-journal" / f"{project}.jsonl"


def _journal_write(path: Path, record: dict) -> None:
    """Append one JSON line. Only the fields built by `upgrade` go in: revisions, images, the split, the rollback line, the
    hold as a yes/no. Never an env name list or an env value."""
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)       # the person's file alone; made 0600
    with os.fdopen(fd, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, sort_keys=True) + "\n")
        f.flush()
        os.fsync(f.fileno())                                                # a crash right after still leaves the line


def _check_names(project: str, region: str, service: Optional[str] = None) -> None:
    if not project or not _PROJECT_RE.fullmatch(project):
        raise TenantError("name the tenant's GCP project with --project (for example <tenant-project>)")
    if not _REGION_RE.fullmatch(region):
        raise TenantError(f"not a region: {region!r}")
    if service is not None and not _SERVICE_RE.fullmatch(service):
        raise TenantError(f"not a service name: {service!r}")


# ---- reading --------------------------------------------------------------------------------------------------

_ARCH = re.compile(r"(?:^|[^a-z0-9])arch(?:ivist)?-?([0-9a-f]{7,40})(?![0-9a-f])")
_CLOUD = re.compile(r"(?:^|[^a-z0-9])cloud-?([0-9a-f]{7,40})(?![0-9a-f])")


def parse_tag(tag: Optional[str]) -> dict:
    """The commits a tag names: `shelf-arch8b7f5ff2-cloud215996c1`, `cloud-ac8dbb7c-arch-47cd2e68`, `archivist-47cd2e68`
    and `arch-47cd2e68` (an App Engine version id) all carry them. {"archivist": sha|None, "cloud": sha|None}."""
    t = tag or ""
    a, c = _ARCH.search(t), _CLOUD.search(t)
    return {"archivist": a.group(1) if a else None, "cloud": c.group(1) if c else None}


def split_image(image: str) -> dict:
    """{"repo", "name", "tag", "digest"} of an image ref. A digest-pinned ref (`name@sha256:...`) has no tag."""
    ref, _, digest = (image or "").partition("@")
    last = ref.rsplit("/", 1)[-1]
    tag = last.split(":", 1)[1] if ":" in last else None
    repo = ref[:-(len(tag) + 1)] if tag else ref
    return {"repo": repo, "name": repo.rsplit("/", 1)[-1], "tag": tag, "digest": digest or None}


def _gcloud_json(run: Runner, argv: list, what: str):
    rc, out, err = run(argv)
    if rc != 0:
        raise TenantError(f"{what}: gcloud exited {rc}: {scrub(err or out)}")
    try:
        return json.loads(out or "[]")
    except ValueError:
        raise TenantError(f"{what}: gcloud did not return JSON")


def _traffic(rows: list) -> list:
    out = []
    for t in rows or []:
        out.append({"target": t.get("revisionName") or ("latest" if t.get("latestRevision") else None),
                    "percent": t.get("percent") or 0, "tag": t.get("tag"), "follows_latest": bool(t.get("latestRevision"))})
    return out


def container_env_names(containers: list) -> list:
    """Env var NAMES across ALL containers of a service template (a sidecar can carry the hold too). No values."""
    return sorted({e["name"] for c in containers or [] for e in c.get("env") or [] if e.get("name")})


def traffic_pinned(traffic: list) -> bool:
    """True when a share of the traffic is PINNED to a named revision rather than following LATEST (a later plain deploy
    then does not reach users). A 0% entry (a tag's own URL) is not a pin."""
    return any((t.get("percent") or 0) > 0 and not t.get("follows_latest") for t in traffic or [])


def cloud_run_services(run: Runner, project: str, region: str) -> list:
    """Each Cloud Run service: live revision, image, tag + commits, created, traffic, env NAMES. No values."""
    svcs = _gcloud_json(run, ["gcloud", "run", "services", "list", "--project", project, "--region", region,
                              "--format=json"], "Cloud Run services")
    revs = _gcloud_json(run, ["gcloud", "run", "revisions", "list", "--project", project, "--region", region,
                              "--format=json"], "Cloud Run revisions")
    created = {r["metadata"]["name"]: r["metadata"].get("creationTimestamp") for r in revs if r.get("metadata")}
    out = []
    for s in sorted(svcs, key=lambda s: s["metadata"]["name"]):
        name, st = s["metadata"]["name"], s.get("status") or {}
        traffic = _traffic(st.get("traffic"))
        named = [t for t in traffic if t["target"] not in (None, "latest") and t["percent"] > 0]
        live = max(named, key=lambda t: t["percent"])["target"] if named else st.get("latestReadyRevisionName")
        c = ((s.get("spec") or {}).get("template") or {}).get("spec", {}).get("containers") or [{}]
        image = c[0].get("image") or ""
        live_image = image
        parts = split_image(live_image)
        env_names = container_env_names(c)
        out.append({"platform": "cloud-run", "name": name, "live": live, "latest_ready": st.get("latestReadyRevisionName"),
                    "image": live_image, "image_name": parts["name"], "image_tag": parts["tag"],
                    "digest_pinned": bool(parts["digest"]), "commits": parse_tag(parts["tag"]),
                    "created": created.get(live) or s["metadata"].get("creationTimestamp"),
                    "service_created": s["metadata"].get("creationTimestamp"), "traffic": traffic,
                    "env_names": env_names, "key_delivery_hold": HOLD_ENV in env_names,
                    "pinned_traffic": traffic_pinned(traffic),
                    "url": st.get("url"), "protected": name in NEVER})
    return out


def app_engine_services(run: Runner, project: str) -> list:
    """Each App Engine service: the version serving most traffic, its id (which may carry a commit), runtime, split."""
    try:
        vers = _gcloud_json(run, ["gcloud", "app", "versions", "list", "--project", project, "--format=json"],
                            "App Engine versions")
    except TenantError as e:
        if "does not contain an App Engine application" in str(e) or "not found" in str(e).lower():
            return []
        raise
    by: dict = {}
    for v in vers:
        by.setdefault(v.get("service"), []).append(v)
    out = []
    for name in sorted(by):
        rows = by[name]
        live = max(rows, key=lambda v: (v.get("traffic_split") or 0, (v.get("version") or {}).get("createTime", "")))
        split = [{"target": v["id"], "percent": round((v.get("traffic_split") or 0) * 100)} for v in rows
                 if (v.get("traffic_split") or 0) > 0]
        out.append({"platform": "app-engine", "name": name, "live": live["id"], "image": None, "image_tag": None,
                    "digest_pinned": False, "commits": parse_tag(live["id"]),
                    "created": (live.get("version") or {}).get("createTime"), "traffic": split,
                    "runtime": (live.get("version") or {}).get("runtime"), "env_names": [],
                    "key_delivery_hold": None, "pinned_traffic": None,       # None: not read for App Engine
                    "protected": name in NEVER or name == "portkey-sg"})
    return out


# ---- comparing ------------------------------------------------------------------------------------------------

def _git(repo: Path, *args: str) -> Optional[str]:
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else None


def resolve(repo: Path, ref: str) -> Optional[str]:
    return _git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")


def commits_behind(repo: Path, sha: Optional[str], target: str) -> Optional[int]:
    """How many commits of `target` the commit `sha` lacks; None when this checkout does not know `sha`."""
    if not sha or not resolve(repo, sha):
        return None
    n = _git(repo, "rev-list", "--count", f"{sha}..{target}")
    return int(n) if n and n.isdigit() else None


def _is_ancestor(repo: Path, a: str, b: str) -> bool:
    return subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", a, b]).returncode == 0


def release_flags(repo: Path, sha: Optional[str], target: str) -> dict:
    """breaking / chain_write / migrations over the release tags in target that `sha` does not have, read from each tag's
    pin. Signatures are NOT verified here (`arann upgrade --check` does that for a deployment)."""
    from . import installed as ins
    if not sha or not resolve(repo, sha):
        return {"known": False, "why": "the tenant's archivist commit is not in this checkout (git fetch)"}
    V, SP = ins.version_tool(), ins.suite_pin()
    try:
        tags = V.release_tags(repo)
    except Exception as e:  # noqa: BLE001
        return {"known": False, "why": f"no release tags here: {e}"}
    rows = []
    for _, tag in tags:
        tc = resolve(repo, tag)
        if not tc or not _is_ancestor(repo, tc, target) or _is_ancestor(repo, tc, sha):
            continue                                  # not in the target, or the tenant already has this release
        rows.append((tag, (SP.from_tag(repo, tag) or {}).get("pin") or {}))
    if not tags:
        return {"known": False, "why": "no release tags (vM.N.0) in this checkout, so the breaking, chain-write and migration flags cannot be read"}
    migrations: list = []
    for _, p in rows:
        for m in p.get("migrations") or []:
            if m not in migrations:
                migrations.append(m)
    return {"known": True, "releases": [t for t, _ in rows], "breaking": any(p.get("breaking") for _, p in rows),
            "chain_write": any(p.get("chain_write") for _, p in rows), "migrations": migrations,
            "pins_missing": [t for t, p in rows if not p]}


def check(project: str, *, region: str = DEFAULT_REGION, run: Optional[Runner] = None, repo: Path = REPO_ROOT,
          to: str = "origin/main", cloud_repo: Optional[Path] = None, installs: Optional[dict] = None) -> dict:
    """The whole read-only report. Only `gcloud ... list` runs. `installs`: the tenant install record
    (`tenant_install.read`), shown per service against the live revision."""
    _check_names(project, region)
    ro = read_only(run or real_run)
    services = cloud_run_services(ro, project, region) + app_engine_services(ro, project)
    target = resolve(repo, to)
    cloud_target = resolve(cloud_repo, "origin/main") if cloud_repo else None
    for s in services:
        s["install"] = _install.compare((installs or {}).get(s["name"]) if s["platform"] == "cloud-run" else None, s["live"])
        a, c = s["commits"]["archivist"], s["commits"]["cloud"]
        s["archivist_behind"] = commits_behind(repo, a, target) if target else None
        s["cloud_behind"] = commits_behind(cloud_repo, c, cloud_target) if cloud_repo and cloud_target else None
        s["release"] = release_flags(repo, a, target) if (a and target) else {"known": False, "why": "no archivist commit in the image tag"
                                                                                 if not s["digest_pinned"] else "digest-pinned image: no tag to read a commit from"}
        s["upgrade_lane"] = (("cloud-run (--image: built by ops/build-tenant-images.sh in the tenant's own registry)" if s["digest_pinned"] else "cloud-run")
                             if s["platform"] == "cloud-run" and not s["protected"] else
                             "never (live site / required service)" if s["protected"] else
                             "not built: App Engine is read-only here (mnem-cloud ops/selfhost/deploy.py upgrade)")
    return {"project": project, "region": region, "target": {"ref": to, "commit": target}, "services": services,
            "wrote": False}


def render_check(body: dict) -> str:
    lines = [f"tenant {body['project']} ({body['region']}): read-only; compared with {body['target']['ref']} "
             f"{(body['target']['commit'] or 'UNKNOWN')[:8]}", ""]
    for s in body["services"]:
        c = s["commits"]
        lines.append(f"{s['platform']:10} {s['name']:20} live {s['live']}   created {s.get('created') or '?'}")
        if s.get("image"):
            lines.append(f"           image {s['image_name']}:{s['image_tag'] or '(digest pin)'}")
        lines.append("           commits: archivist " + (c['archivist'] or "unknown") + ", cloud " + (c['cloud'] or "unknown")
                     + (f"   ({s['archivist_behind']} archivist commits behind)" if s.get("archivist_behind") is not None else ""))
        r = s["release"]
        if r.get("known") and r["releases"]:
            lines.append(f"           releases since: {', '.join(r['releases'])}; breaking={r['breaking']} "
                         f"chain_write={r['chain_write']} migrations={r['migrations'] or 'none'}")
        elif r.get("known"):
            lines.append("           no release tag between the tenant's commit and the target")
        else:
            lines.append(f"           release flags unknown: {r['why']}")
        lines.append("           traffic: " + (", ".join(f"{t['target']} {t['percent']}%" + (f" [{t['tag']}]" if t.get("tag") else "")
                                                        for t in s["traffic"]) or "none"))
        if s.get("env_names"):
            lines.append(f"           env names: {', '.join(s['env_names'])}  (values never shown)")
        if s.get("key_delivery_hold") is not None:
            lines.append(f"           key-delivery hold ({HOLD_ENV} among the env names): "
                         + ("name present (value not read; =0/false/no/off holds)" if s["key_delivery_hold"] else "name absent"))
        if s.get("pinned_traffic"):
            lines.append("           PINNED traffic split: traffic is pinned to a revision, not LATEST; a plain deploy will not "
                         "reach users until it is re-pointed")
        i = s.get("install") or {"state": "none"}
        lines.append("           install record: " + (
            "none (no `arann tenant upgrade` recorded here)" if i["state"] == "none" else
            f"{'matches the live revision' if i['state'] == 'current' else 'DIFFERS from the live revision' + (' (traffic is back on the revision it replaced)' if i.get('rolled_back') else '')}: "
            f"{i.get('revision')} at {i.get('at')} by {i.get('deploy')}"))
        lines.append(f"           upgrade: {s['upgrade_lane']}")
    return "\n".join(lines)


# ---- planning -------------------------------------------------------------------------------------------------

@dataclass
class Step:
    what: str
    argv: list = field(default_factory=list)      # empty for a check that is not a gcloud command
    writes: bool = False

    def line(self) -> str:
        return " ".join(self.argv) if self.argv else "(checked by arann)"


@dataclass
class Plan:
    project: str
    region: str
    service: str
    image: str
    build: bool
    steps: list
    rollback: list
    method: str
    cost: str
    current: dict

    def text(self) -> str:
        out = [f"plan: upgrade {self.service} in {self.project} ({self.region}); changes nothing until `arann tenant upgrade "
               f"--project {self.project} --service {self.service} ... --yes`", "", "method: " + self.method, ""]
        for i, s in enumerate(self.steps, 1):
            out += [f"{i}. {s.what}" + ("   [WRITES]" if s.writes else ""), f"   {s.line()}"]
        out += ["", "rollback (traffic back to the revision that served before): " + " ".join(self.rollback),
                "", "cost: " + self.cost]
        return "\n".join(out)

    def as_dict(self) -> dict:
        return {"project": self.project, "region": self.region, "service": self.service, "image": self.image,
                "build": self.build, "method": self.method, "cost": self.cost, "rollback": self.rollback,
                "steps": [{"what": s.what, "argv": s.argv, "writes": s.writes} for s in self.steps]}


def _traffic_argv(project: str, region: str, service: str, split: dict) -> list:
    """`update-traffic` to an exact split {revision: percent}."""
    to = ",".join(f"{r}={p}" for r, p in split.items())
    return ["gcloud", "run", "services", "update-traffic", service, "--project", project, "--region", region,
            f"--to-revisions={to}", "--quiet"]


def revtag(commit: str) -> str:
    return "c" + commit[:8]


def image_ref(project: str, region: str, name: str, archivist: str, cloud: Optional[str], ctx_digest: str,
              prefix: str = "shelf") -> str:
    """An IMMUTABLE tag: the commits (what `check` reads back) and a digest of the staged folder, so a different folder
    can never be mistaken for an image that is already built."""
    tag = f"{prefix}-arch{archivist[:8]}" + (f"-cloud{cloud[:8]}" if cloud else "") + f"-ctx{ctx_digest[:12]}"
    return f"{region}-docker.pkg.dev/{project}/cloud-run-source-deploy/{name}:{tag}"


def _allowed_image(project: str, image: str) -> bool:
    """The tenant's own Artifact Registry, or the central `mnem-administration/mnem-images` repo the provisioner deploys the
    other tenant services from (ops/build-tenant-images.sh). Not any repo of mnem-administration."""
    return bool(re.fullmatch(rf"[a-z0-9-]+-docker\.pkg\.dev/(?:{re.escape(project)}/[a-z0-9._-]+|mnem-administration/mnem-images)"
                             rf"/[a-z0-9._/-]+(?::[\w.-]+|@sha256:[0-9a-f]{{64}})", image))


def _split(traffic: list, prev: str) -> dict:
    """{revision: percent} of what serves now. A share that follows 'latest' is the revision that is latest NOW (`prev`)."""
    out: dict = {}
    for t in traffic:
        if not t.get("percent"):
            continue
        r = t["target"] if t["target"] not in (None, "latest") else prev
        out[r] = out.get(r, 0) + t["percent"]
    return out or {prev: 100}


def _hash_context(ctx: Path) -> str:
    from .gcpapply import folder_digest
    return folder_digest(ctx)


#: what gcloud does on its own with --quiet; said in the plan, because --quiet hides the prompts for it
DISCLOSURE = ("--quiet answers gcloud's prompts with their defaults: `builds submit` may ENABLE the Cloud Build and Artifact Registry "
              "APIs on the project if they are off, and creates (if absent) and uploads the staged folder to the project's "
              "`gs://<project>_cloudbuild` bucket (Cloud Storage: cents a month; arann does not delete it). `run deploy` may enable "
              "the Cloud Run API. Nothing else is created. To see those prompts instead, run the printed commands yourself without --quiet.")
_HEALTH_RE = re.compile(r"/[A-Za-z0-9._~/-]{0,100}")


def plan_upgrade(project: str, service: str, *, region: str = DEFAULT_REGION, run: Optional[Runner] = None,
                 repo: Path = REPO_ROOT, archivist_commit: Optional[str] = None, cloud_commit: Optional[str] = None,
                 context: Optional[Path] = None, image: Optional[str] = None,
                 health_route: str = HEALTH_ROUTE) -> Plan:
    """The steps for one Cloud Run service. Reads the service list; changes nothing."""
    run = run or real_run
    _check_names(project, region, service)
    if service in NEVER:
        raise TenantError(f"{service} is never changed by this lane (the live site / App Engine's required service)")
    svc = next((s for s in cloud_run_services(read_only(run), project, region) if s["name"] == service), None)
    if svc is None:
        raise TenantError(f"{service} is not a Cloud Run service of {project} in {region}. App Engine services are read-only "
                          f"here; use the mnem-cloud selfhost deploy.py upgrade for those")
    if health_route != "none" and not _HEALTH_RE.fullmatch(health_route):
        raise TenantError("--health-route is a path starting with / (letters, digits and . _ ~ / -) or the word none")
    prev = svc["live"]
    if not prev:
        raise TenantError(f"{service} has no serving revision to keep; nothing to roll back to, so no plan")
    cur = svc["commits"]
    if image and context:
        raise TenantError("give --image (already built) or --context (arann builds it), not both")
    build = False
    if image:
        arch = parse_tag(split_image(image)["tag"])["archivist"] or archivist_commit
        if not arch:
            raise TenantError("--image has no archivist commit in its tag; add --archivist-commit so the revision is tagged")
    else:
        arch = resolve(repo, archivist_commit or "origin/main")
        if not arch:
            raise TenantError(f"cannot resolve the archivist commit {archivist_commit or 'origin/main'} in {repo}")
        cloud = cloud_commit or cur["cloud"]
        if svc["digest_pinned"] or not svc["image_tag"]:
            raise TenantError(f"{service} runs a digest-pinned image (built by "
                              f"ops/build-tenant-images.sh). Build that image in the tenant's own registry "
                              f"(MNEM_IMAGES_PROJECT / MNEM_IMAGES_REGISTRY) and pass it with --image")
        if not context:
            raise TenantError("give --context <a staged build folder> (what mnem-cloud's deploy script stages for this service) "
                              "or --image <an image already built>")
        if not (Path(context).is_dir() and (Path(context) / "Dockerfile").is_file()):
            raise TenantError(f"--context {context} is not a staged build folder (no Dockerfile)")
        image = image_ref(project, region, svc["image_name"], arch, cloud, _hash_context(Path(context)),
                          (svc["image_tag"] or "shelf").split("-")[0])
        build = True
    if not _allowed_image(project, image):
        raise TenantError(f"the image must live in {project}'s Artifact Registry or mnem-administration/mnem-images: {image}")
    before = _split(svc["traffic"], prev)
    steps = []
    if build:
        steps.append(Step(f"build the image from the staged folder {context} (Cloud Build; the tag holds the commits and a digest "
                          f"of the folder)", ["gcloud", "builds", "submit", os.path.abspath(context), "--project", project, "--tag", image,
                                              "--quiet"], True))
    steps += [
        Step(f"deploy a new revision of {service} with NO traffic, tagged {revtag(arch)} (image only: the service account, env "
             f"vars, secrets and scaling are inherited, none passed)",
             ["gcloud", "run", "deploy", service, "--project", project, "--region", region, "--image", image,
              "--no-traffic", f"--tag={revtag(arch)}", "--quiet", "--format=json"], True),
        Step(f"check the new revision is Ready and the traffic split is still {before}"),
        Step(f"GET {health_route} on the tag's URL (the new revision only)" if health_route != "none" else
             "no health route (--health-route none): Ready is the only check", []),
        Step("shift 100% of traffic to the new revision; if anything fails from here on, put the split above back",
             _traffic_argv(project, region, service, {"<new-revision>": 100}), True),
    ]
    follows = any(t["follows_latest"] for t in svc["traffic"])
    if follows:
        steps.append(Step("the service followed 'latest' before: re-point it at latest so the next plain deploy behaves as before",
                          ["gcloud", "run", "services", "update-traffic", service, "--project", project, "--region", region,
                           "--to-latest", "--quiet"], True))
    method = ("Cloud Build into the tenant's own `cloud-run-source-deploy` Artifact Registry repo under an immutable "
              "`<prefix>-arch<sha>-cloud<sha>-ctx<folder digest>` tag, then `gcloud run deploy --image ... --no-traffic`. Chosen over "
              "`gcloud run deploy --source` because the tag records the commits (what `tenant check` reads back), a failed build never "
              "makes a revision, and the build and the rollout are separate steps with a check between them. The build context is a "
              "folder staged by mnem-cloud's deploy scripts (they know which packages each service needs from both repos); arann "
              "does not copy that logic. " + DISCLOSURE
              if build else
              f"deploy the prebuilt image {image} as a no-traffic revision (nothing is built); the shift is gated on Ready and the "
              f"health route. {DISCLOSURE}")
    return Plan(project, region, service, image, build, steps, _traffic_argv(project, region, service, before), method,
                ("the new revision costs nothing until it takes traffic beyond the extra idle revision (scale-to-zero assumed: check "
                 "min-instances); " + ("Cloud Build is a few build-minutes (small; Google's free monthly allowance usually covers it, "
                                       "see its pricing page); " if build else "") + "image and build-bucket storage is cents a month. "
                 "Nothing here is billed by arann."),
                {"live_revision": prev, "image": svc["image"], "commits": cur, "follows_latest": follows, "split": before,
                 "hold": svc["key_delivery_hold"]})


# ---- upgrading ------------------------------------------------------------------------------------------------

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):          # a 3xx is the answer: never re-send the Authorization header anywhere
        return None


def real_fetch(url: str, token: Optional[str] = None) -> int:  # pragma: no cover - the real thing
    from urllib.parse import urlparse
    host = urlparse(url).hostname or ""
    if not url.startswith("https://") or not host.endswith(".run.app"):
        raise TenantError(f"refusing a health URL that is not https on *.run.app: {url}")
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"} if token else {})
    try:
        with urllib.request.build_opener(_NoRedirect).open(req, timeout=20) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception:  # noqa: BLE001
        return 0


def _identity_token(run: Runner) -> Optional[str]:  # the user's own gcloud account; never printed or logged
    rc, out, _ = run(["gcloud", "auth", "print-identity-token"])
    return out.strip() if rc == 0 and out.strip() else None


def _service_json(run: Runner, project: str, region: str, service: str) -> dict:
    return _gcloud_json(run, ["gcloud", "run", "services", "describe", service, "--project", project, "--region", region,
                              "--format=json"], f"{service} describe")


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _assert_hold(run: Runner, project: str, region: str, revision: str) -> None:
    """The env NAMES of the REVISION itself (`gcloud run revisions describe`, not the service template) must include the hold
    (in any container)."""
    body = _gcloud_json(run, ["gcloud", "run", "revisions", "describe", revision, "--project", project, "--region", region,
                              "--format=json"], f"{revision} describe")
    if HOLD_ENV not in container_env_names((body.get("spec") or {}).get("containers") or []):
        raise TenantError(f"--keep-hold: {revision} does not carry {HOLD_ENV} among its env names (the hold would be lost)")


def _body_split(body: dict) -> dict:
    return {t["revisionName"]: t["percent"] for t in (body.get("status") or {}).get("traffic") or []
            if t.get("revisionName") and (t.get("percent") or 0) > 0}


def upgrade(project: str, service: str, *, yes: bool, region: str = DEFAULT_REGION, run: Optional[Runner] = None,
            fetch: Callable = real_fetch, sleep: Callable = time.sleep, say: Callable = print, repo: Path = REPO_ROOT,
            archivist_commit: Optional[str] = None, cloud_commit: Optional[str] = None, context: Optional[Path] = None,
            image: Optional[str] = None, health_route: str = HEALTH_ROUTE, ready_wait: int = 300,
            journal: Optional[Path] = None, keep_hold: bool = False,
            hand_unverified_yes: bool = False, layouts_file: Optional[Path] = None) -> dict:
    """Run the plan. Refuses without `yes`. Every gcloud call here is one of: builds submit, run deploy (--image, --no-traffic),
    run services describe / update-traffic, artifacts docker images describe, auth print-identity-token.
    Once traffic has been shifted, ANY exit that is not success (an error, a timeout, Ctrl-C) puts the previous split back.

    A JOURNAL (`journal`, or default_journal(project)) gets a `begin` line before anything is written to the cloud (what will
    move, and the exact rollback line) and an `end` line with the outcome. It never holds env values. Every command goes through
    `refuse_env_replace`, so no `--set-env-vars` path exists. `keep_hold` asserts the env NAMES of the service still include
    MNEM_KEY_DELIVERY_HYBRID on the new revision before it gets traffic (and again after the shift): it refuses up front if the
    service does not have the hold now."""
    run = env_guarded(run or real_run)
    if not yes:
        raise TenantError("an upgrade changes a live service: ask the person, then re-run with --yes "
                          "(`arann tenant plan-upgrade` shows what it will do)")
    from . import handcheck       # UP12: a two-hand tenant needs the person's acknowledgement; no layouts file refuses
    try:
        handcheck.gate(project, unverified_yes=hand_unverified_yes, say=say, path=layouts_file)
    except handcheck.HandError as e:
        raise TenantError(str(e)) from None
    plan = plan_upgrade(project, service, region=region, run=run, repo=repo, archivist_commit=archivist_commit,
                        cloud_commit=cloud_commit, context=context, image=image, health_route=health_route)
    for st in plan.steps:
        refuse_env_replace(st.argv)
    prev, before = plan.current["live_revision"], plan.current["split"]
    if keep_hold and not plan.current["hold"]:
        raise TenantError(f"--keep-hold: {service} does not carry {HOLD_ENV} among its env names now, so there is no hold to "
                          f"keep. Nothing was changed")
    if plan.current["image"] == plan.image:
        say(f"{service} already runs {plan.image}: nothing to do")
        return {"project": project, "service": service, "previous": prev, "new": prev, "image": plan.image,
                "rollback": plan.rollback, "noop": True}
    deploy_i = 1 if plan.build else 0
    tag = next(a.split("=", 1)[1] for a in plan.steps[deploy_i].argv if a.startswith("--tag="))
    jpath = Path(journal) if journal else default_journal(project)
    rollback_line = " ".join(plan.rollback)
    jbase = {"project": project, "region": region, "service": service, "from_revision": prev, "from_image": plan.current["image"],
            "to_image": plan.image, "split_before": before, "rollback": rollback_line, "keep_hold": keep_hold,
            "hold_before": plan.current["hold"]}
    try:                                        # refuse BEFORE any write to the cloud if the record cannot be kept
        jpath.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        _journal_write(jpath, {**jbase, "event": "begin", "at": _now()})
    except OSError as e:
        raise TenantError(f"cannot write the journal {jpath} ({type(e).__name__}); nothing was changed. "
                          f"Name one with --journal") from e
    def tell(msg: str) -> None:
        """Best effort: a closed stdout (`| head`) must never stop a restore or the journal's end line."""
        try:
            say(msg)
        except Exception:  # noqa: BLE001
            pass

    new = None

    def end(outcome: str):
        try:
            _journal_write(jpath, {**jbase, "event": "end", "at": _now(), "to_revision": new, "outcome": outcome})
        except OSError:
            tell(f"  warning: could not write the journal end line to {jpath}")

    try:                                        # a Ctrl-C here: no cloud write happened, so the journal says not-shifted
        tell(f"previous split {before} (kept). To undo at any point: {rollback_line}")
        tell(f"journal: {jpath}")
    except BaseException:  # noqa: BLE001
        end("not-shifted")
        raise

    def gc(argv, what):
        rc, out, err = run(argv)
        if rc != 0:
            raise TenantError(f"{what}: gcloud exited {rc}: {scrub(err or out)}")
        return out

    state = {"shifted": False, "done": False, "hold_lost": False}

    def put_back(why: str):
        """Run the rollback FIRST, journal how it went, only then say so. A Ctrl-C (any BaseException) during the rollback is
        journalled as restore-failed (the begin line holds the exact rollback command) and re-raised; so is one that comes out
        of `say` afterwards."""
        interrupted = None
        try:
            rc, out, err = run(plan.rollback)
        except Exception as ex:  # noqa: BLE001
            rc, out, err = 1, "", f"{type(ex).__name__}"
        except BaseException as ex:  # noqa: BLE001
            rc, out, err, interrupted = 1, "", f"{type(ex).__name__}", ex
        end("restored" if rc == 0 else "restore-failed")
        if rc == 0:
            tell(f"  putting traffic back on {before}: {why}")
        else:                                   # never claim a restore that did not happen: show the command again, now
            tell(f"  the traffic restore did NOT complete ({'interrupted' if interrupted is not None else 'gcloud failed'}). "
                 f"Run: {rollback_line}")
        if interrupted is not None:
            raise interrupted
        if rc != 0:
            raise RestoreFailed(f"{why}. AND the traffic restore failed ({scrub(err or out)}): run {' '.join(plan.rollback)}")

    try:
        if plan.build:
            exists = run(["gcloud", "artifacts", "docker", "images", "describe", plan.image, "--project", project,
                          "--format=value(image_summary.digest)"])[0] == 0
            if exists:
                say(f"  image {plan.image} already exists (the tag names this exact folder): not rebuilt")
            else:
                say("  building (Cloud Build)")
                gc(plan.steps[0].argv, "build")
        say(f"  deploying a no-traffic revision of {service}")
        out = gc(plan.steps[deploy_i].argv, "deploy")
        try:
            new = (json.loads(out) or {}).get("status", {}).get("latestCreatedRevisionName")
        except ValueError:
            new = None
        body = _service_json(run, project, region, service)
        new = new or (body.get("status") or {}).get("latestCreatedRevisionName")
        if not new or new == prev:
            raise TenantError(f"the deploy made no new revision (latest created: {new}); nothing shifted")
        if _body_split(body) != before:
            state["shifted"] = True                 # the deploy itself moved traffic: put it back
            raise TenantError(f"the deploy moved traffic off {before}")
        if keep_hold:
            try:
                _assert_hold(run, project, region, new)
            except TenantError:
                state["hold_lost"] = True
                raise
        deadline, ready = time.monotonic() + ready_wait, False
        while True:
            body = _service_json(run, project, region, service)
            if (body.get("status") or {}).get("latestReadyRevisionName") == new:
                ready = True
                break
            if time.monotonic() > deadline:
                break
            sleep(5)
        if not ready:
            raise TenantError(f"{new} did not become Ready in {ready_wait}s; it got NO traffic")
        if health_route != "none":
            base = next((t.get("url") for t in (body.get("status") or {}).get("traffic") or [] if t.get("tag") == tag and t.get("url")),
                        None)
            if not base:
                raise TenantError(f"{new} has no tag URL to check (the service's ingress may be internal); it got NO traffic. "
                                  f"Re-run with --health-route none to accept Ready alone")
            url = base.rstrip("/") + health_route
            status = fetch(url, None)
            if status in (401, 403):
                token = _identity_token(run)
                status = fetch(url, token) if token else status
            if status != 200:
                raise TenantError(f"{new} answered {status} on {health_route}; it got NO traffic")
            say(f"  {health_route} answered 200 on {new}")
        say(f"  shifting traffic to {new}")
        state["shifted"] = True
        gc(_traffic_argv(project, region, service, {new: 100}), "traffic shift")
        after = _service_json(run, project, region, service)
        if _body_split(after) != {new: 100}:
            raise TenantError("the shift did not take")
        if keep_hold:
            _assert_hold(run, project, region, new)
        state["done"] = True
        if plan.current["follows_latest"]:
            try:
                rc = run(["gcloud", "run", "services", "update-traffic", service, "--project", project, "--region", region,
                          "--to-latest", "--quiet"])[0]
            except Exception:  # noqa: BLE001
                rc = 1
            if rc != 0:
                say("  note: could not re-point the service at latest; it stays pinned to the new revision (harmless)")
    except BaseException as e:  # noqa: BLE001 — a timeout or Ctrl-C after the shift must restore too, then propagate
        if state["shifted"] and not state["done"]:
            if isinstance(e, TenantError):
                put_back(str(e))                            # journals restored / restore-failed itself
                raise TenantError(f"{e}; traffic is back on {before}") from e
            put_back(type(e).__name__)
            raise
        if state["done"]:                                   # the shift took and stays: Ctrl-C / a broken pipe came after it
            end("moved")
            raise
        end("not-shifted")
        if isinstance(e, TenantError):
            warn = (f" WARNING: {new} (made by the deploy, it has no hold) is now the service's LATEST revision: a plain "
                    f"deploy or `--to-latest` would put it on traffic. Deploy again with the hold, or delete that revision."
                    if state["hold_lost"] else "")
            raise TenantError(f"{e}. Traffic is untouched: {before}.{warn}") from e
        raise
    try:
        _journal_write(jpath, {**jbase, "event": "end", "at": _now(), "to_revision": new, "outcome": "moved"})
    except OSError:
        say(f"  warning: the upgrade is done but the journal end line could not be written to {jpath}")
    return {"project": project, "service": service, "previous": prev, "new": new, "image": plan.image,
            "rollback": plan.rollback, "journal": str(jpath)}
