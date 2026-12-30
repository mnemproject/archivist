"""Deploy tools (Phase 4) — the DETERMINISTIC deployer arm of the hand.

Each tool is a hand-written wrapper over an EXISTING deploy driver: the `gcloud run` argv
discipline of the provisioner's `services_deploy.gcloud_run_deploy_argv` (the pure builder), the
kilai codebook clone (`mnem-archivist/ops/kilai.py` + `content.kilai.KilaiLocal.clone`), the
Cloudflare CNAME map (`mnem-archivist/services/physical/physical/publish.py::CloudflareZone`), and
the service fleet record flip (`physical.commission`/`physical.fleet`). The tools only map a named
`kind` + params onto the right driver and return a typed audit dict — no intelligence, no decision.
The operator's approve-click upstream IS the authorization; execution here is deterministic.

TESTABILITY IS THE POINT (mirrors `tools.chain` / `tools.onboarding`): every tool BODY is a pure
function taking an INJECTED seam — a `runner(argv) -> dict` for gcloud, a `kilai` clone client, a
`cloudflare` zone, a `fleet` record client — so tests run FULLY OFFLINE and assert the exact ARGV /
calls, never shelling out. The argv builders are pure. The heavy LIVE wiring (subprocess, substrate,
the archivist toolchain, the Cloudflare transport) lives ONLY inside the `live_*` factories the
`@tool` adapters call — never at module import. A live factory whose real driver isn't cleanly
available raises `NotImplementedError` (→ the app returns 501), never a fabricated fake driver.

EVERY DEPLOYED SERVICE IS RECORDED, OR IT IS NOT DEPLOYED (#498). The custodian is answerable for every
service in the tenant project, and the audit that keeps that honest — `physical.footprint.reconcile_footprint`
plus `physical.app_fleet` — is computed over the `cloudrun_service` records in the custodian's inventory
book. So `deploy_service` does not shell gcloud and return; it hands the platform dispatch to
`physical.commission.commission_cloudrun` as that commission's `provision` callable, and the service and its
record come into existence as ONE operation ("no cloud run away"). The record carries the THREE lineage edges
— `owner` (which operator), `request` (which authorizing leaf), `project_uuid` (which mnem project) — and the
`project`/`region` coordinate a later teardown resolves the service from. `describe_service_target` is the
READ half: it tells a custodian, BEFORE the approve-click, whether they are looking at a `fresh` deploy, a
`redeploy`, or an `unfiled` orphan they would be silently adopting.
"""
from __future__ import annotations

import json
import os
import re
import subprocess  # noqa: S404 — the live gcloud runner; argv is a fixed list, never shell=True
from dataclasses import dataclass
from typing import Any, Callable, Optional

from ..registry import tool

# The two record states stop/resume flip between. `running` is the live default; `suspended` is the
# no-traffic parked state. A re-run against the already-target state still RE-ISSUES the (idempotent)
# traffic command so reality converges to intent — only the record re-file is skipped (`refiled=False`).
RUNNING = "running"
SUSPENDED = "suspended"

# THE TOOL VOCABULARY IS NOT THE RECORD VOCABULARY, and pretending otherwise files an illegal record.
# `physical.cloudrun.STATUSES` is the closed set a `cloudrun_service` record may carry — `("running",
# "idle", "retired")` — and its own comment reads "`idle` = deliberately suspended". The toolbox's park
# state has always been the word `suspended`, which is in NO record vocabulary; it was never caught because
# `live_fleet` raised before any record was ever written, so the mismatch had no live path to show up on.
# Wiring `live_fleet` gives it one.
#
# So the translation is made explicit and lives in ONE place — `_LiveFleet`, the adapter between the two
# layers — rather than being fixed by bending either side: renaming the tool's constant would change the
# `status` every stop_service response reports to a console already reading it, and widening the record
# vocabulary would put two words for one state into a type that governs the fleet panel and the teardown
# sweep. `test_deploy_tools.py::test_record_statuses_are_in_the_physical_vocabulary` pins the map against
# `physical.cloudrun.STATUSES`, the same drift guard the platform constants get.
RECORD_STATUS = {RUNNING: "running", SUSPENDED: "idle"}
# The inverse — how a record's status reads in the tool's own words, so `_flip_service`'s "was it already at
# target?" comparison is made in ONE vocabulary rather than accidentally across two (which would report
# `refiled=True` on every no-op flip).
TOOL_STATUS = {v: k for k, v in RECORD_STATUS.items()}

# What a `describe_service_target` answer can say about a deploy target. THREE, not two, and the third is
# the one the audit exists for:
#   fresh    — no record, and the provider does not have it either. A genuine first deploy.
#   redeploy — a record exists. The ledger is the custodian's truth, so a record decides this even if the
#              live probe fails or is skipped.
#   unfiled  — the provider HAS it and no record names it. An ORPHAN (`physical.footprint`'s word): invisible
#              to `physical.app_fleet`, unresolvable by a later teardown, and — the reason a custodian must
#              see it BEFORE approving — approving a deploy over it silently ADOPTS something nobody filed.
MODE_FRESH = "fresh"
MODE_REDEPLOY = "redeploy"
MODE_UNFILED = "unfiled"


# ---- the PLACEMENT coordinate: (name, region) and the account it runs as -------------------------------
#
# A Cloud Run service is identified by (project, region, NAME) — two services of one name in two regions are
# two services. The custodian's LEDGER is not: `physical.cloudrun.build_cloudrun_service` keys a record on a
# uuid5 of `provider_ref` (the name) alone, so a same-named deploy into a second region would SUPERSEDE the
# first region's record — the first service keeps running, now with no record (an orphan the teardown can no
# longer resolve), and the ledger claims a service in a region where the other one lives. So a deploy that
# names a region DIFFERENT from the one a same-named record is filed in is REFUSED, naming both, rather than
# being treated as a redeploy of "the same" service.
#
# The SERVICE ACCOUNT gets the same wall for a different reason. `deploy_argv` always passes
# `--service-account`, so a governed redeploy of a service that was moved to its own account by hand would
# revert it to the shared one: the new revision fails to read its secrets, and Cloud Run keeps serving the
# OLD revision — the deploy reads as done and nothing visibly breaks. A redeploy must therefore name the
# account the service already runs as (from its record, or — for a record filed before 1.7.0 carried one —
# from the LIVE service), and one that would switch it is refused, naming both.
#
# Which regions/accounts are ALLOWED at all is the custodian's allowlist (custodian-session's
# CHAIN_DEPLOY_REGIONS / CHAIN_DEPLOY_SERVICE_ACCOUNTS), judged at the approve gate. This wall is about
# CONSISTENCY with what already exists, which only the ledger and the provider can answer. (Domain-mapping
# capable regions are a separate, narrower list — `custodian_toolbox.tools.domains.DOMAIN_MAPPING_REGIONS`;
# deliberately not coupled here: a service may legitimately run where no custom host is ever wanted.)
CONFLICT_REGION = "region"
CONFLICT_SERVICE_ACCOUNT = "service_account"


class ServiceTargetConflict(ValueError):
    """A deploy whose (region, service account) disagrees with the service that already exists under its
    name. A ValueError so every existing caller's "bad ask" handling still applies; `conflicts` carries the
    structured list (`target_conflicts`' shape) for a console to render."""

    def __init__(self, conflicts: list[dict]) -> None:
        self.conflicts = list(conflicts)
        super().__init__(" ".join(c["message"] for c in self.conflicts))


def live_service_facts(stdout: Any) -> dict:
    """The (region, service_account) a `gcloud run services describe --format=json` STDOUT reports — or
    None for each it does not. PURE. Fed STDOUT ONLY (`live_probe_runner`): stderr is never mixed in,
    because a stderr line carrying a brace would otherwise corrupt the parse (#880 review). The first JSON
    object in the text is decoded (`raw_decode`), so a leading non-JSON line cannot shift it either.
    Unparseable → Nones; the caller decides whether "could not tell" may pass (see
    `_refuse_placement_conflicts`, which fails CLOSED when the live account is the only evidence)."""
    facts: dict = {"region": None, "service_account": None}
    if isinstance(stdout, dict):
        doc = stdout
    else:
        raw = str(stdout or "")
        start = raw.find("{")
        if start < 0:
            return facts
        try:
            doc, _end = json.JSONDecoder().raw_decode(raw, start)
        except ValueError:
            return facts
    if not isinstance(doc, dict):
        return facts
    labels = ((doc.get("metadata") or {}).get("labels") or {})
    facts["region"] = labels.get("cloud.googleapis.com/location") or None
    tmpl = (((doc.get("spec") or {}).get("template") or {}).get("spec") or {})
    facts["service_account"] = tmpl.get("serviceAccountName") or None
    return facts


def _probe_answer(result: Any) -> tuple:
    """Normalise a probe result to `(rc, stdout, stderr)`. `live_probe_runner` returns the triple; a test
    seam may return `(rc, stdout)`."""
    if isinstance(result, tuple) and len(result) >= 3:
        return result[0], result[1], result[2]
    rc, out = result
    return rc, out, ""


def target_conflicts(*, service: str, record: Optional[dict], region: Optional[str],
                     service_account: Optional[str],
                     live_service_account: Optional[str] = None) -> list[dict]:
    """PURE: the ways a Cloud Run deploy of `service` into `region` as `service_account` disagrees with
    what already exists under that name. Empty list ⇒ consistent. Each entry is
    `{param, requested, existing, source: "record"|"live", message}` and its message names BOTH values.

      - REGION: a record filed in a different region than the one requested (see the block comment above
        for why the ledger cannot hold both). A record with no `region` (filed before 1.4.0) cannot be
        judged and is not a conflict — refusing every legacy service's redeploy would be the worse error.
      - SERVICE ACCOUNT, from the record: the record names an account and the request names another.
      - SERVICE ACCOUNT, from the live service: the provider reports the service running as an account
        other than the requested one. This is the case that motivated the wall — a service moved to its
        own account BY HAND, whose record (if any) still names the old one. Checked beside the record (a
        record naming one account and a live service running as another is two pieces of evidence, and
        either disagreeing refuses), but only when the record did not already settle a region conflict (a
        probe of the requested region describes a different service than the one the record names).

    An absent requested value is never a conflict: the caller resolves defaults before asking."""
    out: list[dict] = []
    rec = record or {}
    rec_region = rec.get("region")
    if rec and rec_region and region and rec_region != region:
        out.append({
            "param": CONFLICT_REGION, "requested": region, "existing": rec_region, "source": "record",
            "message": (
                f"service {service!r} is already filed in region {rec_region!r}, and this deploy asks for "
                f"region {region!r}. A Cloud Run service is (name, region), but the ledger keys a service by "
                f"name alone — deploying here would supersede the {rec_region!r} record and orphan that "
                f"running service. Refused: redeploy it in {rec_region!r}, or choose a different name for "
                f"a service in {region!r}.")})
        return out
    rec_sa = rec.get("service_account")
    if rec_sa and service_account and rec_sa != service_account:
        out.append({
            "param": CONFLICT_SERVICE_ACCOUNT, "requested": service_account, "existing": rec_sa,
            "source": "record",
            "message": (
                f"service {service!r} is recorded as running as {rec_sa!r}, and this deploy would run it as "
                f"{service_account!r}. A redeploy must not silently switch the runtime identity — the new "
                f"revision may be unable to read its secrets while the old one keeps serving. Refused: ask "
                f"for service_account {rec_sa!r}.")})
    if (live_service_account and service_account and live_service_account != service_account
            and live_service_account != rec_sa):
        out.append({
            "param": CONFLICT_SERVICE_ACCOUNT, "requested": service_account,
            "existing": live_service_account, "source": "live",
            "message": (
                f"service {service!r} is LIVE running as {live_service_account!r}, and this deploy would run "
                f"it as {service_account!r}. A redeploy must not silently switch the runtime identity — the "
                f"new revision may be unable to read its secrets while Cloud Run keeps serving the old one. "
                f"Refused: ask for service_account {live_service_account!r}.")})
    return out

# The record defaults for a service raised through the governed deploy path. `worker` is
# `content.service.SERVICE_KINDS`' word for "app compute" — the honest default for an operator's own
# service, and what `bootstrap.app_install.commission_infra_for_app` files app compute under. `private`
# mirrors `commission_cloudrun`'s own ingress default: promotion to `members`/`public` is an explicit record
# change (`physical.cloudrun.INGRESS_TIERS` §5), never something a deploy grants on the way past.
DEFAULT_SERVICE_KIND = "worker"
DEFAULT_INGRESS = "private"

# The deploy PLATFORM knobs, MIRRORED from `physical.requests` rather than imported. This package declares
# `dependencies = []` and reaches the archivist siblings only through the guarded lazy imports in the `live_*`
# factories — importing `physical.requests` at module load would make the whole toolbox unimportable wherever
# the archivist tree is absent, which is every environment the offline tests run in. The mirror is pinned
# against the original by `test_deploy_tools.py::test_platform_constants_match_physical`, which inserts the
# sibling path from `__file__` (never `importorskip` — #403's ruling: a guard whose execution depends on
# collection order, or that silently skips instead of erroring when the sibling truly is absent, is not a
# guard) so the drift is caught deterministically rather than only when some other file happens to run first.
DEPLOY_PLATFORMS = ("cloud_run", "app_engine")
DEFAULT_DEPLOY_PLATFORM = "cloud_run"
AE_ENVS = ("standard", "flex")
# App Engine always provisions this service and it already carries live traffic in every real project.
AE_RESERVED_SERVICE = "default"
# The one DNS-only CNAME target every App Engine custom domain points at (mirrors physical.appengine.GHS_HOST,
# like the platform constants above — this package declares no dependency on the archivist tree). App Engine
# routes by Host header, so this CNAME is created UNPROXIED; a proxied CNAME 404s (skills/mnem-domains).
GHS_HOST = "ghs.googlehosted.com"

# A publish subdomain must be a single DNS label (mirrors physical.publish.SUBDOMAIN_RE) — re-checked
# here at execution so a malformed label never reaches the Cloudflare API as a broken CNAME name.
SUBDOMAIN_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")


# ---- pure argv builders ------------------------------------------------------------------


def _secret_pairs(secrets: dict) -> str:
    return ",".join(f"{k}={v}" for k, v in secrets.items())


def _env_pairs(env: dict) -> str:
    return ",".join(f"{k}={v}" for k, v in env.items())


def _looks_like_source(image_or_source: str) -> bool:
    """A best-effort fallback used ONLY when the caller doesn't state `is_source` explicitly: a filesystem
    path (`/`, `./`, `../`, `~`) is a source dir Cloud Build builds from; anything else is treated as a
    registry image ref (`us-docker.pkg.dev/proj/repo/svc:tag`, `gcr.io/...`). This heuristic is BRITTLE for
    bare relative dirs (`fork/deploy` sniffs as an image) — prefer the explicit `is_source` param on
    `deploy_service`/`deploy_argv`, which is the caller stating image-vs-source rather than guessing."""
    return image_or_source.startswith(("/", "./", "../", "~"))


def _vpc_argv(vpc: Optional[str]) -> list[str]:
    """Attach a Serverless VPC connector (egress restricted to private ranges — the node's internal RPC is
    a private range, public traffic still goes direct). Mirrors `services_deploy._vpc_argv`."""
    if not vpc:
        return []
    return ["--vpc-connector", vpc, "--vpc-egress", "private-ranges-only"]


def deploy_argv(*, service: str, project: Optional[str], region: str, image_or_source: str,
                sa: Optional[str], env: Optional[dict] = None, secrets: Optional[dict] = None,
                vpc: Optional[str] = None, is_source: Optional[bool] = None) -> list[str]:
    """Build the `gcloud run deploy` argv (PURE) — the same flag discipline as the provisioner's
    `services_deploy.gcloud_run_deploy_argv`, generalized to accept EITHER a prebuilt `--image` ref or a
    `--source` build context. The caller STATES which via `is_source` (True→`--source`, False→`--image`);
    when unset it falls back to the brittle `_looks_like_source` sniff. `--update-secrets`/`--update-env-vars`
    (never the `--set-*` forms, which REPLACE the whole mapping — footgun F1/§2 of mnem-gcp-deploy) MERGE the
    given bindings; `--quiet` runs headless; `--format=json` makes the deploy return the resource so
    `deploy_service` can read `status.url` + the revision without a second call.

    `project` and `sa` are REQUIRED (stricter than upstream's optional flags): a missing `--project` lets the
    service land in the ambient gcloud project, and a missing `--service-account` runs it as the broad default
    Compute SA — both a privilege / wrong-tenant footgun, so we refuse rather than silently drop the flag.

    `env` is NON-SECRET config ONLY (secrets go via `--update-secrets` references, not `--update-env-vars`):
    the returned `argv` is echoed into the audit log verbatim, so a secret in `env` would be logged in clear."""
    if not service:
        raise ValueError("deploy_service needs a service name")
    if not region:
        raise ValueError("deploy_service needs a region (Cloud Run is regional)")
    if not image_or_source:
        raise ValueError("deploy_service needs an image ref or a source dir")
    if not project:
        raise ValueError("deploy_service needs a project (refuse to deploy to the ambient gcloud project)")
    if not sa:
        raise ValueError("deploy_service needs a service_account (refuse to run as the default Compute SA)")
    # a service's own key (Q22) is read ONLY as a mounted file, never an env var
    from .service_keys import refuse_service_key_in_env  # noqa: PLC0415 — sibling, light
    refuse_service_key_in_env(secrets)
    use_source = _looks_like_source(image_or_source) if is_source is None else is_source
    argv = ["gcloud", "run", "deploy", service]
    argv += (["--source", image_or_source] if use_source else ["--image", image_or_source])
    argv += ["--region", region]
    argv += ["--project", project]
    argv += ["--service-account", sa]
    argv += ["--quiet", "--format=json"]
    if secrets:
        joined = _secret_pairs(secrets)
        # AND THE CHECK AGAIN ON WHAT GCLOUD WILL READ: the joined map, split the way gcloud splits it
        refuse_service_key_in_env(dict(p.split("=", 1) if "=" in p else (p, "") for p in joined.split(",")))
        argv += ["--update-secrets", joined]
    if env:
        argv += ["--update-env-vars", _env_pairs(env)]
    argv += _vpc_argv(vpc)
    return argv


def traffic_argv(*, service: str, project: Optional[str], region: str, resume: bool) -> list[str]:
    """Build the gcloud traffic-control argv (PURE) for stop/resume — a SYMMETRIC pair on the SAME command
    family (`services update-traffic`) so stop and resume steer the same knob and never switch which revision
    serves. STOP routes 0% to the live/latest revision (`--to-revisions LATEST=0`) — this actually zeroes the
    serving revision, so the service stops handling requests and (with min-instances 0) idles down; RESUME
    sends 100% back to the latest ready revision (`--to-latest`). Both are real, headless (`--quiet`) gcloud
    commands — the deterministic execution of an already-approved park/unpark.

    NOTE: the earlier `services update --no-traffic` was NOT a real stop — it only marks the revision it
    touches to receive no NEW traffic while the already-serving (live) revision keeps serving and billing.
    Zeroing `LATEST` on `update-traffic` is the honest stop; resume is its exact inverse."""
    if not service:
        raise ValueError("a service name is required")
    if not region:
        raise ValueError("a region is required (Cloud Run is regional)")
    argv = ["gcloud", "run", "services", "update-traffic", service, "--region", region]
    if project:
        argv += ["--project", project]
    argv += (["--to-latest"] if resume else ["--to-revisions", "LATEST=0"])
    argv += ["--quiet"]
    return argv


def ae_version_argv(*, service: str, version: str, project: Optional[str], resume: bool) -> list[str]:
    """Build the App Engine park/unpark argv (PURE) — `gcloud app versions start|stop <ver> --service=<svc>`.

    A SYMMETRIC pair on ONE command family, exactly like `traffic_argv` is for Cloud Run: stop and resume
    steer the same knob, so an unpark can never leave the service pointing somewhere the park did not.

    **Why not route this through `physical.service_teardown` as #458 §4 proposed.** That module's
    `teardown_plan` deliberately SKIPS the version stop for `standard`, reasoning that Standard scales to
    zero so stopping buys nothing. That reasoning is about RELEASING COST during a teardown, and it does not
    transfer to PARKING a service: `gcloud app versions stop` on a Standard version genuinely stops it
    serving, so routing `stop_service` through `teardown_plan` would make parking a Standard service a
    silent no-op that still reported success. Cost and serving are different questions about the same verb.

    `project` is REQUIRED here, unlike Cloud Run's `traffic_argv` which lets it ride the ambient config: an
    App Engine version id is a bare timestamp that exists in EVERY project, so a missing `--project` does
    not fail, it stops the wrong tenant's version (`service_teardown._NO_PROJECT_MSG` is the same lesson
    from the #437 review, and there it was raised to a refusal)."""
    service = (service or "").strip().lower()
    if not service:
        raise ValueError("an App Engine service name is required to park/unpark it")
    if not version:
        raise ValueError(
            "an App Engine version id is required to park/unpark a service — App Engine parks a VERSION, "
            "not a service, so a record with no ae_version names nothing that can be stopped or started")
    if not project:
        raise ValueError(
            "a project is required to park/unpark an App Engine version — a version id is a bare timestamp "
            "that exists in every project, so no --project stops the wrong tenant's version rather than "
            "failing safely")
    # Flag ORDER deliberately matches `physical.service_teardown.gcloud_stop_appengine_version_argv`
    # byte-for-byte (`--service`, `--quiet`, then `--project`), so the drift guard in the tests can assert
    # literal equality against it rather than merely equivalent semantics. Two builders emitting the same
    # command in different orders is a difference nothing can catch cheaply; identical argv is checkable.
    return ["gcloud", "app", "versions", "start" if resume else "stop", version,
            "--service", service, "--quiet", "--project", project]


def describe_argv(*, service: str, project: Optional[str], region: str) -> list[str]:
    """Build the `gcloud run services describe` argv (PURE) — the READ probe behind `describe_service_target`.
    Never mutates anything; the run counterpart of `deploy_argv`, resolving the SAME (service, project,
    region) coordinate the deploy would write to, so "does this already exist?" is asked of exactly the
    resource the deploy would land on.

    `project` and `region` are REQUIRED for the same reason `deploy_argv` requires them, and here the stake is
    a WRONG ANSWER rather than a wrong write: with no `--project`/`--region` gcloud resolves against the
    ambient config, so a probe could confidently report a same-named service in another tenant as this one's
    — which would turn a `fresh` deploy into a reported `redeploy`, or hide a real orphan."""
    if not service:
        raise ValueError("describe_service_target needs a service name")
    if not project:
        raise ValueError("describe_service_target needs a project (an ambient-project probe answers about "
                         "the wrong tenant, which is worse than not answering)")
    if not region:
        raise ValueError("describe_service_target needs a region (Cloud Run is regional)")
    return ["gcloud", "run", "services", "describe", service, "--region", region,
            "--project", project, "--quiet", "--format=json"]


def ae_describe_service_argv(*, service: str, project: Optional[str]) -> list[str]:
    """Build the `gcloud app services describe <svc>` argv (PURE) — App Engine's half of the liveness probe.
    App Engine has no per-deploy region (the application's region is fixed at `gcloud app create`), so the
    coordinate is (project, service) alone."""
    service = (service or "").strip().lower()
    if not service:
        raise ValueError("describe_service_target(platform='app_engine') needs a service name")
    if not project:
        raise ValueError("describe_service_target(platform='app_engine') needs a project")
    return ["gcloud", "app", "services", "describe", service, "--quiet", "--format=value(id)",
            "--project", project]


def ae_app_describe_argv(*, project: Optional[str]) -> list[str]:
    """Build the `gcloud app describe` argv (PURE) — "has an App Engine APPLICATION ever been created in this
    project?", which is a bigger question than whether a service exists. MIRRORS
    `physical.appengine.gcloud_app_describe_argv` byte-for-byte (same flags, same order) for the same reason
    `ae_version_argv` mirrors its teardown twin: a mirror is only safe if a guard can assert literal equality
    against the original, and this package declares no dependency on the archivist tree."""
    if not project:
        raise ValueError("describe_service_target(platform='app_engine') needs a project")
    return ["gcloud", "app", "describe", "--format=value(id)", "--quiet", "--project", project]


def ae_app_create_argv(*, region: str, project: Optional[str]) -> list[str]:
    """Build the `gcloud app create --region=<r>` argv (PURE) — the ONE-TIME, PER-PROJECT, IRREVERSIBLE act
    that brings an App Engine application into existence. MIRRORS
    `physical.appengine.gcloud_app_create_argv` byte-for-byte, guarded by the same drift test.

    An App Engine application's region can never be changed — the only way to move it is to delete the GCP
    project — which is why this exact call is the reason
    `policy.NON_DELEGABLE_PARAMS` refuses to auto-delegate an App Engine deploy. So the region is REQUIRED,
    has no default, and (see `_deploy_appengine`) is taken from its OWN param rather than inherited from the
    Cloud Run `region` knob: a permanent decision must be made deliberately, not as a side effect of a flag
    that means something else on the other platform."""
    if not region:
        raise ValueError(
            "`gcloud app create` requires a region and has no default — an App Engine application's region "
            "is fixed PERMANENTLY at creation (the only way to change it is to delete the GCP project)")
    if not project:
        raise ValueError("`gcloud app create` needs a project (refuse the ambient one — this act is "
                         "irreversible in whichever project it lands in)")
    return ["gcloud", "app", "create", f"--region={region}", "--quiet", "--project", project]


def build_context_is_empty(workdir: str) -> bool:
    """Whether `workdir` holds NO FILES AT ALL (missing, or a tree of empty dirs). MIRRORS
    `physical.appengine.build_context_is_empty` — same reason the argv builders are mirrored (this package
    declares `dependencies = []`; a module-level `physical` import would make the toolbox unimportable
    wherever the archivist tree is absent), and pinned by the same kind of drift test.

    An `os.walk` rather than `os.listdir`, because a checkout that created the folder SKELETON and no
    leaves is just as empty as one that created nothing."""
    if not os.path.isdir(workdir or ""):
        return True
    for _root, _dirs, files in os.walk(workdir):
        if files:
            return False
    return True


def _bare_host(service_host: str) -> str:
    """Strip a scheme + path down to the bare host (`https://svc-xy.run.app/` → `svc-xy.run.app`) — the
    CNAME target Cloudflare wants. A value that is already a bare host passes through unchanged."""
    from urllib.parse import urlparse
    host = urlparse(service_host).hostname if "//" in service_host else service_host.split("/", 1)[0]
    return (host or "").strip()


# ---- the tools (pure BODIES; injected seams) ---------------------------------------------


def fork_codebook(*, kilai: Any, origin_book: str, origin_channel: int, as_name: str) -> dict:
    """Fork a codebook: clone the origin book into a local THROWAWAY worktree via kilai (the git-over-books
    clone — `content.kilai.KilaiLocal.clone`). Returns the LOCAL coords `{book_uuid, channel_id, dep_dir,
    root_kuri, branches}` — the fork the deploy build then reads its source tree from. `kilai` is the
    injected clone seam (`kilai.clone(origin_book=, origin_channel=, as_name=) -> dict`); tests inject a
    fake, `live_kilai` wires the real one. Nothing local is authoritative — delete `dep_dir` + re-clone."""
    if not origin_book:
        raise ValueError("fork_codebook needs an origin_book (the codebook uuid to clone)")
    if not as_name:
        raise ValueError("fork_codebook needs an as_name (the local worktree dir)")
    out = kilai.clone(origin_book=origin_book, origin_channel=int(origin_channel), as_name=as_name)
    return {"book_uuid": out.get("book_uuid", origin_book),
            "channel_id": out.get("channel_id", int(origin_channel)),
            "dep_dir": out.get("dep_dir", as_name),
            "root_kuri": out.get("root_kuri"),
            "branches": list(out.get("branches") or [])}


def deploy_service(*, runner: Callable[[list[str]], Any], fleet: Any = None,
                   service: str, project: Optional[str] = None,
                   region: str = "", image_or_source: str = "", sa: Optional[str] = None,
                   env: Optional[dict] = None,
                   secrets: Optional[dict] = None, vpc: Optional[str] = None,
                   is_source: Optional[bool] = None,
                   platform: str = DEFAULT_DEPLOY_PLATFORM, ae_env: Optional[str] = None,
                   ae_app_region: Optional[str] = None,
                   dep_dir: Optional[str] = None, allow_default_service: bool = False,
                   code_book: Optional[str] = None, code_channel: Optional[int] = None,
                   kilai: Any = None, probe: Optional[Callable[[list[str]], Any]] = None,
                   allowed_regions: Optional[tuple] = None,
                   allowed_service_accounts: Optional[tuple] = None,
                   project_uuid: Optional[str] = None, owner: Optional[str] = None,
                   request: Optional[str] = None, service_kind: str = DEFAULT_SERVICE_KIND,
                   ingress: str = DEFAULT_INGRESS, state_book: Optional[str] = None,
                   secrets_ref: Optional[str] = None, commissioned_by: Optional[str] = None,
                   committed_at: Optional[str] = None,
                   deliver_deployment: Optional[Callable[[dict], Any]] = None,
                   ae_deploy: Optional[Callable[..., Any]] = None,
                   gcloud_text: Optional[Callable[[list[str]], Any]] = None,
                   fetch: Optional[Callable[[str], Any]] = None,
                   rollback_to: Optional[str] = None,
                   expected_root: Optional[str] = None,
                   expected_source_roots: Optional[dict] = None,
                   kilai_factory: Optional[Callable[[], Any]] = None,
                   asked_params: Optional[Any] = None,
                   system_state: Optional[Callable[[], dict]] = None,
                   build_home: Optional["BuildHome"] = None, reserved_services: tuple = (),
                   identity: Any = None, progress: Callable[[str], None] = lambda part: None) -> dict:
    """Deploy a service on the platform the (already-approved) request names — Cloud Run or App Engine —
    AND FILE ITS `cloudrun_service` RECORD, as ONE operation.

    TWO PATHS (services V2). A target with a `service_config` spec of its name is deployed from the spec alone
    (`_deploy_from_spec`: build by recipe or the pinned image or a `rollback_to` digest, desired state, traffic to
    latest, two-way read-back, `deploy_state`); everything below this paragraph is the PARAMS path, unchanged,
    for a target with no spec.

    THE DEPLOY IS THE `provision` CALLABLE OF A COMMISSION, NOT A STEP BEFORE ONE (#498). Until this, the
    tool shelled gcloud and returned an audit dict, and nothing filed anything: a service raised through the
    console path was born UNFILED — an orphan to `physical.footprint.reconcile_footprint`, invisible to
    `physical.app_fleet`, and unresolvable by a later teardown (which resolves a service from its RECORD's
    project/region). `physical.commission.commission_cloudrun` already had the discipline for this and says
    so in its own docstring — "the service exists and is filed as ONE operation; you cannot obtain the Cloud
    Run URL without the record" — so the platform dispatch below is handed to IT as `provision` rather than
    being run first and recorded afterwards. Deploy-then-file in two steps is precisely the shape that can
    half-fail, and the half that fails is the record.

    A DEPLOY THAT CANNOT FILE ITS RECORD FAILS LOUDLY. `fleet` has no working default: absent, this raises
    before shelling anything, and the tool adapter resolves the live seam (which itself raises → 501 when the
    inventory coords are unset) BEFORE the deploy rather than after. An unrecorded service is the exact thing
    this path exists to prevent, so "deployed but unfiled, reported as success" is not a state it can reach.

    FIRST DEPLOY vs REDEPLOY needs no branch on either platform, and that is by construction rather than by
    luck. `gcloud run deploy` creates-or-updates a Cloud Run service; `build_cloudrun_service`'s `uuid` is a
    deterministic uuid5 of `provider_ref` and `file_cloudrun_service` shards on that uuid, so re-commissioning
    the same service files a new version at the SAME leaf — it SUPERSEDES its record rather than duplicating
    it. The one case that genuinely differs is a project whose App Engine application does not exist yet; see
    `ae_app_region`. Use `describe_service_target` to learn which case a target is in BEFORE approving.

    The RECORD fields, beyond the deploy's own coordinates:
      - `project_uuid` : the mnem PROJECT this service belongs to — the edge that makes the operator's audit
                         ("no deployed service unlinked to a project") computable. `owner` and `request`
                         already trace to the operator and the authorizing leaf; this is the third one.
      - `service_kind` / `ingress` / `state_book` / `secrets_ref` / `commissioned_by` : the standing
                         `commission_cloudrun` fields, passed through unchanged.
      - `project` / `region` : stamped onto the record so a later teardown resolves the service from the
                         record alone (why 1.3.0/1.4.0 added them). App Engine records carry `project` and no
                         `region` — an App Engine application has no per-deploy region.

    `platform` defaults to `cloud_run`, so every pre-existing caller and every pre-`platform` request behaves
    EXACTLY as before; the App Engine arm is reached only by a request that explicitly asks for it. Before
    this branch existed, such a request reached here as `deploy_service(platform="app_engine", …)` and died on
    `TypeError: unexpected keyword argument 'platform'` mid-fulfilment — not a wrong deploy, but not a clean
    refusal either. Accepting the full App-Engine param set (`ae_env`, `allow_default_service`, `dep_dir`) is
    therefore load-bearing, not decorative: `physical.requests._AE_ONLY_PARAM_KEYS` lets an approved request
    carry all of them, and any one this signature does not name reintroduces the same crash.

    `region`/`image_or_source`/`sa` are no longer positional-mandatory here because they are Cloud-Run
    concepts: App Engine has no per-deploy region (the application's region is fixed, permanently, at
    `gcloud app create`), builds from a checked-out tree rather than an image ref, and takes its runtime
    identity from `app.yaml` (row 19), not a `--service-account` flag. `deploy_argv` still REQUIRES all three
    on the Cloud Run path, so nothing is loosened for Cloud Run — the validation just moved down one level to
    the arm that actually needs it.

    `ae_app_region` is the App Engine FRESH-PROJECT knob and its own param on purpose. A project that has
    never run `gcloud app create` has no App Engine application at all, and every deploy into it fails; the
    fix is one call whose `--region` is PERMANENT (the only way to change it is to delete the GCP project).
    Passing it means "create the application in this region if it does not exist, then deploy" — an explicit,
    named, irreversible decision. Absent, a fresh project is REFUSED with the exact command rather than
    silently having its region fixed. It is deliberately NOT the Cloud Run `region` param (which
    `_refuse_cloud_run_only_knobs` rejects on this platform): inheriting a permanent choice from a flag that
    means something else on the other platform is how a routine deploy makes a decision nobody took.

    The seams (`ae_deploy`, `gcloud_text`, `fetch`) are resolved lazily and ONLY on the App Engine path, so a
    Cloud Run deploy in an environment without the archivist tree keeps working exactly as it does today.

    `platform=None` (an absent param round-tripped through JSON, where "not present" and "explicitly null"
    serialize the same way) reads as `cloud_run` — matching `physical.requests`'s own back-compat rule for an
    absent `platform`. Without this, a request the request layer approved as "cloud_run, exactly as before"
    could still crash at fulfilment on `platform=None not in (...)`.

    `identity` (`service_identity.ServiceIdentity`, a self-hosted archive's) gives a service built from a code book its own key
    and data book, and the same ones to every later deploy of it. Key and book card are settings of the service, which go to
    gcloud in a private file; the key is given its seat and first balance after the deploy landed. The record's `state_book` and
    `secrets_ref` name the book and the key's public address."""
    from ..service_identity import REF, refuse_own_settings, run_with_settings  # noqa: PLC0415 — sibling, light
    refuse_own_settings(env, secrets)
    if str(secrets_ref or "").startswith(REF):
        raise ValueError("secrets_ref names a service's own key only when its deploy writes it, never an ask. Refused.")
    platform = platform or DEFAULT_DEPLOY_PLATFORM
    if platform not in DEPLOY_PLATFORMS:
        raise ValueError(f"platform={platform!r} not in {DEPLOY_PLATFORMS}")
    # CHECKED FIRST, before even the codebook clone. A missing record seam is a WIRING fact, knowable
    # without doing any work, and the whole point of #498 is that no work happens when the result cannot be
    # recorded. `_commission_service` re-checks it — it is reachable on its own — but by then a codebook has
    # been cloned onto disk for a deploy that was never going to run.
    if fleet is None:
        raise ValueError(_NO_FLEET_MSG)
    # A POPULATED SYSTEM SERVICE DEPLOYS ONLY ITS CODE BOOK'S HEAD (design §9, Q23; PR I2). `system_state` reads
    # `/system/services/<service>`; a service with no populated code book redeploys exactly as before (Q23: nothing refuses a
    # deploy for lacking a namespace). Checked before any clone, build or deploy.
    # KEYED ON THE SYSTEM SERVICE'S IDENTITY, ITS CODE BOOK: a deploy from `/system/services/<s>/code` is a deploy of that
    # system service, whatever the target is called; an operator's service that merely shares a name (`index`,
    # `media`) deploys from its own code book (or none) and is not touched.
    # AND ON WHERE IT RUNS: a target that IS a populated system service's filed placement (project, service name,
    # region) deploys only from that service's own code book, so an image or another book cannot replace it there.
    _refuse_bad_name(service)
    # AN ARCHIVE'S OWN SERVICES ARE NEVER A TARGET, whatever was approved: they hold its keys and its data, and people's
    # services share their project on a self-hosted archive. By name, before anything is read: the account check below
    # sees nothing when its read fails.
    if service in reserved_services:
        raise ValueError(f"{service!r} is one of this archive's own services, so nothing else can be deployed under that name. "
                         f"Refused; ask again with another name.")
    if build_home is not None and platform != DEFAULT_DEPLOY_PLATFORM:
        raise ValueError(f"this archive deploys people's services to Cloud Run only, not {platform!r}: its App Engine app is the "
                         f"console's own. Refused.")
    if build_home is not None and (dep_dir or (is_source if is_source is not None else _looks_like_source(image_or_source or ""))):
        # a path in an ask is a path on THIS machine, where the archive's keys are mounted: built, it would be in the image
        raise ValueError("this archive builds people's services from a code book only, never from a folder an ask names. Refused.")
    if build_home is not None and code_book and image_or_source:
        # the record would say the image came from that code book, and nothing here can know that
        raise ValueError("an ask names a code book to build, or an image to run, not both. Refused.")
    # THE TARGET is where the deploy will land: on the spec path the spec owns the placement, and a request may omit
    # project and region (`_refuse_spec_path_ask` refuses one that differs), so the spec's are the target's. Looked
    # up first (a read of the inventory, no clone) so the placement check sees the project the deploy will use.
    # Ambiguity refuses inside `find_service_spec` — never a fall back to the params path.
    spec = find_service_spec(fleet, service)
    from ..system_services import CATALOG as _SYSTEM_NAMES  # noqa: PLC0415
    if system_state is not None and (code_book or service in _SYSTEM_NAMES):
        from ..system_services import (refuse_by_placement, refuse_unless_head,  # noqa: PLC0415 — shared with arann
                                       system_service_of_book)
        st = system_state()
        owner = system_service_of_book(st, code_book) if code_book else None
        target = spec_placement(spec) if spec is not None else {}
        why = (refuse_unless_head(st, service=owner, code_book=code_book, expected_root=expected_root) if owner
               else refuse_by_placement(st, project=project or target.get("project"),
                                        region=region or target.get("region") or None, service=service,
                                        code_book=code_book))
        if why:
            raise ValueError(why)
    # THE PATH DECISION (services V2): a target with a `service_config` spec of its NAME is deployed from that
    # spec and nothing else (`_deploy_from_spec`); no spec ⇒ everything below, unchanged.
    if spec is not None:
        return _deploy_from_spec(
            spec=spec, runner=runner, fleet=fleet, probe=probe, kilai=kilai, kilai_factory=kilai_factory,
            service=service,
            asked=set(asked_params) if asked_params is not None else _asked_by_value(
                env=env, secrets=secrets, vpc=vpc, image_or_source=image_or_source, dep_dir=dep_dir,
                is_source=is_source, ae_env=ae_env, ae_app_region=ae_app_region,
                allow_default_service=allow_default_service, platform=platform, service_kind=service_kind,
                ingress=ingress, state_book=state_book, secrets_ref=secrets_ref,
                commissioned_by=commissioned_by),
            project=project, region=region, sa=sa, platform=platform, code_book=code_book,
            code_channel=code_channel, project_uuid=project_uuid, rollback_to=rollback_to,
            expected_root=expected_root, expected_source_roots=expected_source_roots,
            allowed_regions=allowed_regions, allowed_service_accounts=allowed_service_accounts, owner=owner,
            request=request, state_book=state_book, secrets_ref=secrets_ref, commissioned_by=commissioned_by,
            committed_at=committed_at, deliver_deployment=deliver_deployment, build_home=build_home, identity=identity)
    if rollback_to:
        raise ValueError(
            f"rollback_to applies only to a service deployed from a spec ({service!r} has none) — a params-path "
            f"service records no previous digests to roll back to.")
    if expected_source_roots is not None:
        raise ValueError(
            f"expected_source_roots applies only to a service deployed from a spec that builds from several "
            f"codebooks ({service!r} has no spec now). Refused.")
    if expected_root:
        raise ValueError(
            f"expected_root applies only to a service deployed from a spec that builds from a codebook "
            f"({service!r} has no spec now) — the approval was given for a spec-path build that this deploy "
            f"would not run. Refused; review the target again in the console and Approve again (approving a failed "
            f"deploy records fresh params), or file a new deploy request.")
    # `project` is optional in the signature only because a SPEC-path request may omit it (the spec owns the
    # placement). On this path it is as required as ever, and refused HERE — before a codebook is cloned.
    if not project:
        raise ValueError("deploy_service needs a project (refuse to deploy to the ambient gcloud project)")
    # THE RECORD'S CLOSED VOCABULARIES, before anything is deployed. `commission_cloudrun` runs `provision`
    # (the actual `gcloud run deploy`) FIRST and builds the record AFTER, so a `service_kind` outside
    # `content.service.SERVICE_KINDS` used to be refused only once the service was already up — answered as
    # `400 bad params`, which every caller reads as "nothing ran". Live on tenant-a 2026-11-13
    # (`service_kind='tn-arasu-capture'`): the service came up Ready, ran unfiled, and the custodian's
    # console reported the deploy `failed`. The check is the record type's OWN (`cloudrun_record_refusal`,
    # the same one the builder and the filer consult), so this is not a third copy of the vocabulary.
    _refuse_unfileable_record(service_kind=service_kind, ingress=ingress, platform=platform, ae_env=ae_env)
    # Validated in the SAME breath, and for the same reason: the placement ids are re-checked at FILING
    # time, which runs after gcloud. A malformed id caught only there deploys the service and files
    # nothing — a live service with no record, the `unfiled` state this design exists to prevent. It sits
    # above the codebook clone because a refusal that has already pulled a book over the network is a
    # refusal that did work it did not need to do.
    if code_book and project_uuid:
        from physical.inventory import _deployment_path  # noqa: PLC0415 — validation only, lazy
        _deployment_path(project_uuid, code_book)

    # THE PLACEMENT WALL, before the codebook clone and before anything is deployed: a same-named service
    # filed in another region, or a redeploy that would switch the runtime account (record first; the LIVE
    # service when a `probe` seam is wired — the adapter wires it). See `target_conflicts`.
    own, own_channel, own_address = None, None, None        # the service's key and book, when this deploy gives it any
    if platform == "cloud_run":
        _refuse_unlisted_placement(region=region, sa=sa, allowed_regions=allowed_regions,
                                   allowed_service_accounts=allowed_service_accounts)
        _refuse_placement_conflicts(fleet=fleet, probe=probe, service=service, project=project,
                                    project_uuid=project_uuid, region=region, sa=sa)
        if identity is not None:
            own = identity.find(service=service, region=region, code_book=code_book, state_book=state_book, owner=owner,
                                project=project)

    # A REQUEST CANNOT NAME A `dep_dir`, AND SHOULD NOT TRY. It is a path on THIS instance's ephemeral
    # disk, produced by a prior `fork_codebook` on the same warm container — an operator filing a request
    # has no way to know it, nothing in the console produces it, and a request that guessed one would be
    # naming a directory in someone else's process. That left the App Engine arm unreachable from a request
    # leaf: governance accepted the ask, fulfilment refused it for want of a source.
    #
    # What an operator CAN name is the code book — a uuid they got from discovery, like every other book.
    # So the hand CHECKS IT OUT here, at fulfilment, on the instance that is about to build.
    #
    # IT IS A LOCAL CLONE, NOT A FORK, despite the helper's name. `fork_codebook` -> `live_kilai.clone`
    # returns the ORIGIN's `book_uuid` and `channel_id` unchanged: no second book is minted, no channel is
    # allocated, nothing is written on-chain, and the worktree is thrown away after the build. The name
    # comes from kilai's git-over-books world, where a "fork" IS a local throwaway worktree you may diverge
    # in and push back from — but nothing here diverges and nothing is pushed. Reading it as a fork would
    # imply a second book with its own identity and owner, and invite the question of who governs it.
    #
    # It is reused rather than re-implemented, which keeps kilai the ONLY way a codebook reaches disk (the
    # invariant `_deploy_appengine` documents) — one fetch path, not two.
    #
    # An explicit `dep_dir`/`image_or_source` still wins, so the two-step flow (fork, then deploy with the
    # dir it returned) is unchanged for callers already doing it.
    root_kuri: Optional[str] = None
    if code_book and not dep_dir and not image_or_source:
        if kilai is None:
            raise ValueError(
                "deploy_service was given a `code_book` to fork but no kilai clone seam — the tool wrapper "
                "injects it (`live_kilai`). Without it there is no way to get the codebook onto disk, and "
                "fabricating a source would deploy something nobody asked for.")
        if not code_channel:
            raise ValueError(
                "deploy_service(code_book=…) also needs `code_channel` — a book uuid does not locate its "
                "content without the channel it lives on, and guessing would clone the wrong book or none.")
        # Deterministic worktree name, so a re-driven request lands in the same place instead of littering
        # the instance with a fresh clone per attempt.
        checkout = fork_codebook(kilai=kilai, origin_book=code_book, origin_channel=int(code_channel),
                                 as_name=f"deploy-{service}-{str(code_book)[:8]}")
        dep_dir, root_kuri = checkout.get("dep_dir"), checkout.get("root_kuri")
        if not dep_dir:
            raise ValueError(
                f"cloning code book {code_book!r} returned no dep_dir — the checkout did not land, and "
                f"deploying without a verified source tree is how you ship an empty service.")
        # AND THE DIRECTORY MUST ACTUALLY HOLD THE SOURCE. A `dep_dir` string is not a build context: for
        # the whole life of this path the clone wrote NO working copy at all (#501), so every codebook
        # deploy reached here with a directory holding kilai's bookkeeping and not one line of the app.
        # The live checkout now refuses that itself, but this is the wall on the DEPLOY side, where the
        # consequence is: `gcloud app deploy` uploads whatever context it is given and reports success.
        # It is platform-independent on purpose — `cloud_run` is the DEFAULT platform, and an empty
        # `--source` context is a "successful" deploy of nothing there too.
        if build_context_is_empty(dep_dir):
            raise ValueError(
                f"code book {code_book!r} (channel {code_channel}) checked out to an EMPTY build context "
                f"at {dep_dir!r} — not one file reached it. REFUSING to deploy: a builder handed an empty "
                f"context does not fail, it succeeds at shipping nothing, and the service that comes up is "
                f"an empty one nobody can tell from a broken deploy. Either the book has no deployable "
                f"branch, or its leaves did not materialize; check the book before re-driving.")
        # Cloud Run builds from a SOURCE DIRECTORY, and the codebook checkout is one — the same directory
        # App Engine consumes as `workdir`. Without this the default platform reached `deploy_argv` with an
        # empty `image_or_source` and died on "needs an image ref or a source dir" AFTER cloning the book
        # (#501, finding 1): a codebook was only ever deployable on the non-default platform.
        if platform == "cloud_run" and not image_or_source:
            image_or_source, is_source = dep_dir, True

    # VALIDATE THE ASK BEFORE THE SEAM, so a caller who got a param wrong is told which param — not told
    # about the fleet wiring. Both checks are PURE: `_check_appengine_ask` only reads its arguments, and
    # `deploy_argv` only builds a list, so running them here costs nothing and changes nothing. The Cloud
    # Run argv built here is the one actually issued (passed into `_deploy_cloud_run`), rather than a
    # throwaway validation copy that could drift from the real one.
    cloud_run_argv: Optional[list[str]] = None
    if platform == "app_engine":
        _refuse_cloud_run_only_knobs(region=region, sa=sa, env=env, vpc=vpc)
        _check_appengine_ask(service=service, project=project, ae_env=ae_env,
                             dep_dir=dep_dir or image_or_source,
                             allow_default_service=allow_default_service)
    else:
        cloud_run_argv = deploy_argv(service=service, project=project, region=region,
                                     image_or_source=image_or_source, sa=sa, env=env,
                                     secrets=secrets, vpc=vpc, is_source=is_source)

    # The audit dict the tool RETURNS, filled in by the deploy inside the commission's `provision`. It is a
    # closure cell rather than a return value because `commission_cloudrun`'s `provision` contract is
    # "return the record's identity + the fields the deploy learned", not "return the caller's audit" — and
    # bending that contract to carry an audit shape would put a toolbox concern inside the archivist's
    # commission seam.
    audit: dict = {}
    from_source = is_source if is_source is not None else _looks_like_source(image_or_source or "")

    def _provision() -> dict:
        nonlocal own_address
        argv, built = cloud_run_argv, None
        if platform == "cloud_run" and build_home is not None and from_source:
            # built first, as the account that holds nothing but builds; Cloud Run is then given the image by its digest
            progress("build")
            built = _build_at_home(runner=runner, home=build_home, source_dir=image_or_source, service=service,
                                   project=project, region=region, root_kuri=root_kuri)
            argv = deploy_argv(service=service, project=project, region=region, image_or_source=built["image"], sa=sa,
                               env=None if own is not None else env, secrets=secrets, vpc=vpc, is_source=False)
        progress("deploy")
        if platform == "app_engine":
            audit.update(_deploy_appengine(service=service, project=project, ae_env=ae_env,
                                           dep_dir=dep_dir or image_or_source, secrets=secrets,
                                           allow_default_service=allow_default_service,
                                           ae_app_region=ae_app_region, code_book=code_book,
                                           ae_deploy=ae_deploy, gcloud_text=gcloud_text, fetch=fetch))
            # `ae_version` is the identity App Engine actually stops/starts, and it does not exist until
            # gcloud assigns it — so it rides back on the provision return rather than in a follow-up
            # re-file, which is the two-step this whole routing exists to avoid.
            return {"provider_ref": service, "endpoint": audit.get("url") or None,
                    "ae_version": audit.get("version") or None}
        if own is not None:
            # gcloud takes one list of settings, so the ask's go in the file with the service's own, and none on the command line
            own_address, settings = identity.settings(own, code_book=code_book, book=state_book, channel=own_channel,
                                                      owner=owner)
            run_it = lambda a: run_with_settings(runner, a, {**(env or {}), **settings})  # noqa: E731
            audit["settings"] = sorted({**(env or {}), **settings})
        else:
            run_it = runner
        audit.update(_deploy_cloud_run(runner=run_it, service=service, argv=argv))
        if built:
            audit["build"] = built
        out = {"provider_ref": service, "endpoint": audit.get("url") or None}
        if own_address:                 # `service` gives the record a place of its own: services of one code book share the other
            out.update(service=service, secrets_ref=identity.ref(service, own_address))
        progress("record")
        return out

    if own is not None:
        if build_home is None or not from_source:
            raise ValueError("a service gets a key of its own only where people's code is built apart from the deploy. Refused.")
        # LAST BEFORE THE BUILD, when nothing the ask got wrong is left to find
        progress("data_book")
        state_book, own_channel = identity.book(own, code_book=code_book, state_book=state_book, owner=owner,
                                                committed_at=committed_at)

    record = _commission_service(
        fleet=fleet, provision=_provision, service=service, platform=platform, project=project,
        region=region, service_account=sa, ae_env=ae_env, service_kind=service_kind, ingress=ingress,
        project_uuid=project_uuid, owner=owner, request=request, state_book=state_book,
        secrets_ref=secrets_ref, commissioned_by=commissioned_by, committed_at=committed_at,
        code_book=code_book, code_channel=code_channel,
        image=None if (is_source or _looks_like_source(image_or_source or "")) else (image_or_source or None))
    audit["record"] = record
    audit["record_uuid"] = (record or {}).get("uuid")
    audit["project_uuid"] = (record or {}).get("project_uuid")
    if own is not None:                 # the key is on the service and its record filed; only now may it do anything
        progress("access")
        audit["identity"] = identity.settle(own, own_address, book=state_book, channel=own_channel, owner=owner)

    # TELLING THE OPERATOR IS PART OF DEPLOYING, and it is the LAST part. The authoritative record lives in
    # the CUSTODIAN's inventory, a book the operator holds no key for — so without this step a service is
    # running, filed, and invisible to the person it was deployed for: they cannot read its URL, cannot see
    # whether it is up, and cannot name the `provider_ref` that `stop_service`/`resume_service` take.
    #
    # IT NEVER UNWINDS THE DEPLOY. `try_deliver` returns False on any gate (no owner, no principal book, no
    # deliverable enc_key) and this catches whatever it raises anyway: a service that IS running must not be
    # reported as a failed deploy because the telling failed. The audit says `delivered: false` and carries
    # the sentence a human needs to finish the job by hand — silence is the one outcome that would put this
    # back where it started.
    delivered = False
    if deliver_deployment is not None and record:
        try:
            moved = bool(own is not None and code_book and project_uuid and _unnamed_delivery_may_be_stale(
                fleet, observed=None, service=service, code_book=code_book, project_uuid=project_uuid))
            delivered = bool(deliver_deployment({**record, SUPERSEDES_UNNAMED_DELIVERY: True} if moved else record))
        except Exception:  # noqa: BLE001 — a deploy that happened is never unwound by a delivery that did not
            delivered = False
    audit["delivered"] = delivered
    if not delivered:
        audit["delivery_note"] = (
            "the service is deployed and its record is filed, but the OPERATOR HAS NOT BEEN TOLD: the "
            "record sits in the custodian's inventory, which they hold no key for. They cannot see the "
            "endpoint or govern the service until this is delivered to their principal book.")
    return audit


def _refuse_unfileable_record(*, service_kind: str, ingress: str, platform: str,
                              ae_env: Optional[str]) -> None:
    """Raise `ValueError` when the `cloudrun_service` record this deploy would file is one its builder will
    refuse — checked BEFORE `provision`, so a refusal means nothing was deployed. See the call site.

    Lazy and guarded like the other archivist reaches in this module: without the archivist tree there is
    no record type to consult, and the live fleet seam that files the record cannot exist either."""
    try:
        from physical.cloudrun import cloudrun_record_refusal  # noqa: PLC0415 — validation only, lazy
    except ImportError:
        return
    probe = {"service_kind": service_kind, "status": "running", "ingress": ingress, "platform": platform}
    if ae_env:
        probe["ae_env"] = ae_env
    refusal = cloudrun_record_refusal(probe)
    if refusal is not None:
        raise ValueError(
            f"{refusal} — refused BEFORE deploying, since the service's record could not be filed (an "
            f"operator's own service is a `{DEFAULT_SERVICE_KIND}`; omit service_kind for that).")


_NO_FLEET_MSG = (
    "deploy_service has no `fleet` seam, so it cannot file the service's cloudrun_service record — "
    "REFUSING to deploy rather than raising a service nobody has a record of. An unfiled service is an "
    "orphan to physical.footprint.reconcile_footprint, invisible to physical.app_fleet, and unresolvable "
    "by a later teardown (which reads the project/region off the record). The tool adapter injects the "
    "live seam (`live_fleet`), which itself refuses when MNEM_INVENTORY_BOOK_UUID / MNEM_INVENTORY_CHANNEL "
    "are unset; tests inject a fake.")


def _refuse_placement_conflicts(*, fleet: Any, probe: Optional[Callable[[list[str]], Any]], service: str,
                                project: Optional[str], project_uuid: Optional[str], region: str,
                                sa: Optional[str]) -> None:
    """Raise `ServiceTargetConflict` when this Cloud Run deploy disagrees with the service already under
    its name — `target_conflicts` over the ledger record and the live service in the requested region.

    FAILS CLOSED WHEN THE LIVE ACCOUNT IS THE ONLY EVIDENCE (#880 review). A filed record with no
    `service_account` (every record filed before cloudrun_service 1.7.0) can only be checked against the
    live service, so if that check cannot be made — no probe seam, a probe that raises (auth, network), a
    non-zero exit (PERMISSION_DENIED, or NOT_FOUND), or stdout naming no `serviceAccountName` — the deploy
    is REFUSED rather than allowed to switch the account silently. With NO record, a failed probe stays
    "fresh" (there is nothing filed whose identity could be switched); a fleet without `find` (a minimal
    test fake) has no record to judge by.

    A filed service DELETED OUTSIDE the governed path answers NOT_FOUND and is refused like any other
    non-zero exit — the wall cannot tell "gone" from "hidden". To proceed, the custodian retires the
    stale record (`retire_infra_record`, status `retired`, no teardown — the resource is already gone);
    a `retired` record is ignored here, so the next deploy files the service fresh."""
    find = getattr(fleet, "find", None)
    record = find(service=service, platform="cloud_run", project=project,
                  project_uuid=project_uuid) if callable(find) else None
    if record and record.get("status") == "retired":
        # A RETIRED record names no running service — the custodian has already said it is gone (the
        # `retire_infra_record` path). It is not evidence of an identity to keep, so it neither blocks
        # nor needs verifying; the deploy files the service fresh at the same leaf.
        record = None
    must_verify_live = bool(
        record and not record.get("service_account")
        and not (record.get("region") and region and record.get("region") != region))

    live_sa: Optional[str] = None
    failure: Optional[str] = None
    if probe is None:
        failure = "no live probe is wired"
    else:
        try:
            rc, out, err = _probe_answer(probe(describe_argv(service=service, project=project,
                                                             region=region)))
        except Exception as e:  # noqa: BLE001 — a read that could not run answers nothing
            rc, out, err = None, "", ""
            failure = f"the probe could not run ({type(e).__name__}: {str(e)[:200]})"
        if failure is None and rc != 0:
            failure = f"`gcloud run services describe` exited {rc}: {str(err or out).strip()[:300]}"
        elif failure is None:
            live_sa = live_service_facts(out)["service_account"]
            if live_sa is None:
                failure = "the describe answer names no spec.template.spec.serviceAccountName"

    if must_verify_live and live_sa is None:
        raise ServiceTargetConflict([{
            "param": CONFLICT_SERVICE_ACCOUNT, "requested": sa, "existing": None, "source": "unverified",
            "message": (
                f"cannot verify the live runtime account of filed service {service!r} in {region!r} — "
                f"{failure}. Its record predates `service_account`, so the live service is the only "
                f"evidence of which account it runs as, and deploying blind could silently switch it to "
                f"{sa!r}. Refusing; fix the probe (the hand needs run.services.get in this project) and "
                f"re-drive.")}])

    conflicts = target_conflicts(service=service, record=record, region=region, service_account=sa,
                                 live_service_account=live_sa)
    if conflicts:
        raise ServiceTargetConflict(conflicts)


def _refuse_unlisted_placement(*, region: str, sa: Optional[str],
                               allowed_regions: Optional[tuple],
                               allowed_service_accounts: Optional[tuple]) -> None:
    """DEFENCE IN DEPTH: the hand's OWN copy of the custodian's placement allowlists (DeployConfig,
    `CHAIN_DEPLOY_REGIONS` / `CHAIN_DEPLOY_SERVICE_ACCOUNTS` in the hand's env). custodian-session judges
    the same lists at approve and in its mapper; this refuses anything unlisted even if a caller skipped
    both. A list that is not configured on the hand (empty) is NOT enforced here — the session's gate
    stands alone — so a hand deployed before its env names the lists keeps deploying."""
    for name, value, allowed, env in (("region", region, allowed_regions, "CHAIN_DEPLOY_REGIONS"),
                                      ("service account", sa, allowed_service_accounts,
                                       "CHAIN_DEPLOY_SERVICE_ACCOUNTS")):
        if allowed and value and value not in allowed:
            raise ValueError(
                f"deploy_service {name} {value!r} is not on this hand's allowlist ({', '.join(allowed)}; "
                f"{env}). Refusing — the custodian has not allowed deploying there.")


def _commission_service(*, fleet: Any, provision: Callable[[], dict], service: str, platform: str,
                        project: Optional[str], region: str, ae_env: Optional[str],
                        service_account: Optional[str] = None,
                        service_kind: str, ingress: str, project_uuid: Optional[str],
                        owner: Optional[str], request: Optional[str], state_book: Optional[str],
                        secrets_ref: Optional[str], commissioned_by: Optional[str],
                        committed_at: Optional[str], image: Optional[str],
                        code_book: Optional[str] = None,
                        code_channel: Optional[int] = None) -> dict:
    """Run `provision` (the actual deploy) THROUGH the fleet's commission seam, so the service and its
    record come into existence as one operation. Returns the filed `cloudrun_service` yObj.

    `fleet.commission(provision=…, **record_fields) -> yobj` is the seam; `live_fleet` wires it to
    `physical.commission.commission_cloudrun` and tests inject a fake. NOTHING is deployed when the seam is
    absent — the refusal is raised BEFORE `provision` is ever called.

    `provider_ref` is the service name on both platforms, and on App Engine `ae_service` is the same value:
    `physical.footprint._record_ids` matches a discovered resource against BOTH, and `gcloud app services
    list` reports exactly this name. `region` is stamped on Cloud Run records only — App Engine has no
    per-deploy region, and a record claiming one would name a coordinate no teardown can use."""
    if fleet is None:
        raise ValueError(_NO_FLEET_MSG)
    fields: dict = {"service_kind": service_kind, "ingress": ingress, "platform": platform,
                    "project": project, "project_uuid": project_uuid, "owner": owner,
                    "request": request, "state_book": state_book, "secrets_ref": secrets_ref,
                    "commissioned_by": commissioned_by,
                    # The PROVENANCE edge: which codebook this service was built from. It is also the last
                    # segment of the record's PATH, so a deploy that omits it lands the record at the legacy
                    # flat placement instead — visible to the audit as `unlinked_services` rather than
                    # silently absent. Stamped from the request's own `code_book`, never inferred.
                    # An EMPTY code_book is not a weaker edge, it is no edge — recording "" would satisfy
                    # the schema while making `unlinked_services` blind to exactly the service it exists
                    # to find. Normalised to absent so a missing edge stays visibly missing.
                    "code_book": code_book or None,
                    "code_channel": code_channel if code_book else None}
    if platform == "app_engine":
        fields["ae_env"] = ae_env
        fields["ae_service"] = service
    else:
        fields["region"] = region or None
        # The runtime identity the service was deployed as — what a later redeploy is held to.
        fields["service_account"] = service_account or None
        fields["image"] = image
    return fleet.commission(provision=provision, provider_ref=service, committed_at=committed_at,
                            **{k: v for k, v in fields.items() if v is not None})


def _refuse_cloud_run_only_knobs(*, region: str, sa: Optional[str], env: Optional[dict],
                                 vpc: Optional[str]) -> None:
    """Refuse Cloud-Run-only knobs on an App Engine ask — they would otherwise be silently DROPPED rather
    than applied, so a requester who set `env`/`sa`/`region`/`vpc` would believe they configured a runtime
    identity or env vars that never existed. Mirrors the house pattern `physical.requests._refuse_ae_only_knobs`
    already established for the REVERSE direction (AE-only knobs on a Cloud Run ask) — a silent no-op is a
    caller believing it configured something it did not, on either side of this wall."""
    stray = [name for name, value in (("region", region), ("sa", sa), ("env", env), ("vpc", vpc)) if value]
    if stray:
        raise ValueError(f"deploy_service(platform='app_engine') was given {stray} — these are Cloud-Run-only "
                         f"and would be silently ignored on this platform (App Engine takes its runtime "
                         f"identity from app.yaml, not a --service-account flag or env vars passed here)")


def _deploy_cloud_run(*, runner: Callable[[list[str]], Any], service: str, argv: list[str]) -> dict:
    """Deploy a Cloud Run service: run the `gcloud run deploy` argv (built by `deploy_argv`) through the
    injected `runner(argv) -> dict` (the gcloud JSON resource). Returns `{service, url, revision, argv}` —
    the deployed URL + latest-ready revision read from `status`, plus the exact argv for the audit log.
    `runner` is the ONLY seam that touches gcloud, so tests assert the argv WITHOUT shelling out.

    The argv is built by the CALLER (`deploy_service`) rather than here, so the ask is validated before the
    commission seam is touched and the command that gets validated is byte-for-byte the one that gets run.

    FRESH AND REDEPLOY ARE THE SAME COMMAND HERE, and nothing needed adding for it: `gcloud run deploy`
    creates the service when it does not exist and ships a new revision when it does. That is why the Cloud
    Run arm has no create-then-deploy branch while the App Engine arm does — App Engine's per-PROJECT
    `gcloud app create` has no such create-or-update form, and is irreversible besides.

    This is today's `deploy_service` body, moved behind the platform branch UNCHANGED — the Cloud Run path is
    the one thing this bridge must not perturb."""
    result = runner(argv) or {}
    status = result.get("status") or {} if isinstance(result, dict) else {}
    url = status.get("url", "") if isinstance(status, dict) else ""
    revision = ""
    if isinstance(status, dict):
        revision = status.get("latestReadyRevisionName") or status.get("latestCreatedRevisionName") or ""
    return {"service": service, "url": url, "revision": revision, "argv": argv,
            "platform": "cloud_run"}


def _ae_secret_names(secrets: Optional[dict]) -> list[str]:
    """The SECRET NAMES behind a Cloud Run `--update-secrets` mapping, for row 19's grant report.

    The two layers disagree about what `secrets` means and passing one straight to the other would be wrong
    in a way that reads plausible: the toolbox's `secrets` is `{ENV_VAR: "secret-name:version"}` (the
    `--update-secrets` binding shape), while `physical.appengine` wants a flat sequence of secret NAMES,
    which it renders into `gcloud secrets add-iam-policy-binding <name> …` commands for the operator. Hand it
    the dict and it iterates the ENV VAR NAMES, emitting grant commands for secrets that do not exist."""
    out = set()
    for value in (secrets or {}).values():
        if not value:                              # a None/empty binding value is not a secret name
            continue
        name = str(value).split(":", 1)[0].strip()
        if name:
            out.add(name)
    return sorted(out)


def _ensure_ae_application(*, project: Optional[str], ae_app_region: Optional[str],
                           run: Callable[[list[str]], Any]) -> dict:
    """CREATE-THEN-DEPLOY for App Engine's one genuinely-fresh case: a project with no App Engine
    APPLICATION at all. Returns `{"ae_app_exists": bool, "created": bool}`.

    A GCP project has to have had `gcloud app create` run in it once before ANY App Engine deploy can land,
    and that call fixes the application's region PERMANENTLY — the only way to change it is to delete the
    project. This exact call is the reason `policy.NON_DELEGABLE_PARAMS`
    refuses to auto-delegate an App Engine deploy, so a human has already approved by the time execution
    reaches here; what a human has NOT necessarily done is understand that approving this particular deploy
    also fixes a region forever.

    So the region is a SEPARATE, EXPLICIT param, and its absence is a REFUSAL naming the exact command
    rather than a default:
      - `ae_app_region` not given → probe nothing, change nothing. The deploy proceeds and, if the project
        truly has no application, gcloud fails with its own message. This is the pre-existing behaviour and
        costs no extra call on the overwhelmingly common redeploy path.
      - `ae_app_region` given → probe `gcloud app describe`; create ONLY when it reports no application.
        Already present → the probe's one call, and nothing is created (creating twice errors, and would
        abort a perfectly good redeploy).

    Deliberately NOT inferred from the Cloud Run `region` param: `_refuse_cloud_run_only_knobs` already
    refuses that knob here, and letting a permanent per-project decision ride in on a flag that means
    something else on the other platform is how a decision gets made that nobody took."""
    if not ae_app_region:
        return {"ae_app_exists": None, "created": False}
    rc, _out = run(ae_app_describe_argv(project=project))
    if rc == 0:
        return {"ae_app_exists": True, "created": False}
    argv = ae_app_create_argv(region=ae_app_region, project=project)
    crc, cout = run(argv)
    if crc != 0:
        raise RuntimeError(
            f"`gcloud app create` for project {project!r} in region {ae_app_region!r} failed (rc={crc}): "
            f"{str(cout or '')[-400:]} — refusing to deploy into a project with no App Engine application")
    return {"ae_app_exists": True, "created": True}


def _deploy_appengine(*, service: str, project: Optional[str], ae_env: Optional[str],
                      dep_dir: Optional[str], secrets: Optional[dict],
                      allow_default_service: bool,
                      ae_app_region: Optional[str] = None,
                      code_book: Optional[str] = None,
                      ae_deploy: Optional[Callable[..., Any]] = None,
                      gcloud_text: Optional[Callable[[list[str]], Any]] = None,
                      fetch: Optional[Callable[[str], Any]] = None) -> dict:
    """The App Engine arm — a thin adapter onto `physical.appengine.deploy_appengine_standard`/`_flex`
    (#418 PRs 3+4), which own the whole row-18 discipline: preflight → `deploy --no-promote` → verify the
    version's OWN url → `set-traffic`. Nothing about that is re-implemented or re-litigated here.

    THE BUILD CONTEXT IS THE CODEBOOK WORKTREE `fork_codebook` ALREADY CLONED. `dep_dir` is the local path it
    returned, the same path Cloud Run's `image_or_source` consumes as a `--source` context, so there is no
    second codebook-fetch path and kilai stays the only way a codebook reaches disk.

    `deploy_appengine` materializes its tree via `checkout(target_root)` ONLY when `workdir is None`, so the
    already-cloned worktree is handed over as `workdir=` and `checkout` is never called. It is still a
    required keyword, so it is passed as a callable that RAISES: if some future edit reorders that guard, the
    bridge must fail loudly rather than silently re-fetch a codebook behind kilai's back.

    `ae_app_region` (optional) is the fresh-PROJECT knob — see `_ensure_ae_application`. It runs after the
    seams are resolved and before the deploy, because it is the only step that can make an otherwise-valid
    deploy possible at all."""
    _check_appengine_ask(service=service, project=project, ae_env=ae_env, dep_dir=dep_dir,
                         allow_default_service=allow_default_service)

    deploy = ae_deploy if ae_deploy is not None else live_appengine_deploy(ae_env)
    run_text = gcloud_text if gcloud_text is not None else live_text_runner()
    do_fetch = fetch if fetch is not None else live_fetch()

    _ensure_ae_application(project=project, ae_app_region=ae_app_region, run=run_text)

    def _never_checkout(_target_root: str) -> str:
        raise AssertionError(
            "deploy_appengine called its `checkout` seam even though the bridge handed it an "
            "already-materialized `workdir` — the codebook worktree comes from fork_codebook/kilai and "
            "must not be re-fetched here")

    # `code_book` is DIAGNOSTIC ONLY — it selects nothing. It rides along so that when the build context
    # turns out to be empty, `physical.appengine.app_yaml_path` can name WHICH codebook has no deployable
    # branch. Without it that refusal names a temp directory, and the operator is left to work out which of
    # their books it came from.
    result = deploy(service=service, project=project, workdir=dep_dir, checkout=_never_checkout,
                    run=run_text, fetch=do_fetch, secrets=_ae_secret_names(secrets),
                    code_book=code_book)
    return _ae_audit(result)


def _check_appengine_ask(*, service: str, project: Optional[str], ae_env: Optional[str],
                         dep_dir: Optional[str], allow_default_service: bool) -> None:
    """PURE validation of an App Engine ask — it reads its arguments, touches nothing, and raises on the
    first thing wrong. Extracted so `deploy_service` can run it BEFORE reaching for the fleet seam: a caller
    who named no `ae_env` should be told that, not told about the record-book wiring. `_deploy_appengine`
    calls it too, so it stays a single wall for any caller that reaches the arm directly."""
    if ae_env not in AE_ENVS:
        raise ValueError(
            f"deploy_service(platform='app_engine') needs ae_env in {AE_ENVS} (got {ae_env!r}). It has no "
            f"default ON PURPOSE (#418): it decides the code-book shape, the bill at rest, and which janitor "
            f"class watches the service — a caller who did not name one has not made the decision.")
    if not service:
        raise ValueError("deploy_service(platform='app_engine') needs a service name")
    if not project:
        raise ValueError("deploy_service(platform='app_engine') needs a project (refuse the ambient one)")
    if not dep_dir:
        raise ValueError(
            "deploy_service(platform='app_engine') needs the checked-out code-book worktree as `dep_dir` "
            "(or `image_or_source`) — App Engine builds from a TREE, not an image ref. Run fork_codebook "
            "first and pass the `dep_dir` it returned.")
    if service == AE_RESERVED_SERVICE:
        # RESOLVED by the #459 operator ruling: the request layer used to permit `service="default"` when the
        # ask carried `allow_default_service: true`, while `physical.appengine.deploy_appengine` refused it
        # UNCONDITIONALLY. The hatch was removed at `physical.requests` rather than plumbed down, so both
        # layers now agree and no approved ask should ever reach this branch. It stays as the THIRD wall —
        # this tool is reachable by callers that did not come through request validation — and it still
        # reports `allow_default_service` when present, because a caller passing a retired flag has a
        # mistaken belief worth naming rather than dropping.
        raise ValueError(
            f"refusing to deploy the App Engine `default` service"
            + (" — even though the request carries allow_default_service=true" if allow_default_service
               else "")
            + ". `physical.appengine.deploy_appengine` refuses `default` unconditionally (it already carries "
              "live traffic in every project App Engine has provisioned), so this ask cannot be fulfilled by "
              "this path at all. Name a distinct service; deploying over `default` is an explicit operator "
              "act outside the governed path.")


def _ae_audit(result: Any) -> dict:
    # Normalize onto Cloud Run's audit shape WITHOUT dropping App Engine's own coordinates. `revision` is
    # populated with the VERSION so an existing consumer keyed on `revision` still reads the deployed
    # identity, and `version` is carried alongside under its real name — #437's finding 1 was exactly a
    # dropped identity coordinate. `warnings` is row 19's SA-grant report (the precise
    # `add-iam-policy-binding` the operator must run); this audit dict is the ONLY place they see it, so
    # dropping it would silently discard the entire reason that field exists.
    return {"service": result.service, "url": result.url, "revision": result.version,
            "version": result.version, "argv": list(result.argv), "platform": "app_engine",
            "project": result.project, "ae_env": result.ae_env,
            "runtime_class": result.runtime_class, "promoted": result.promoted,
            "verify_attempts": result.verify_attempts, "warnings": list(result.warnings)}


def expose_service(*, cloudflare: Any, apex: str, subdomain: str, service_host: Optional[str] = None,
                   platform: str = DEFAULT_DEPLOY_PLATFORM, service: Optional[str] = None,
                   project: Optional[str] = None, dep_dir: Optional[str] = None,
                   dispatch_path: Optional[str] = None,
                   domains: Any = None, owner: Optional[str] = None,
                   resource_id: Optional[str] = None, committed_at: Optional[str] = None,
                   ae_expose: Optional[Callable[..., Any]] = None,
                   gcloud_text: Optional[Callable[[list[str]], Any]] = None,
                   apex_verified: Optional[Callable[[str], dict]] = None,
                   dispatch_resolver: Optional[Callable[..., Any]] = None) -> dict:
    """Expose a service on `<subdomain>.<apex>` — on the platform the (already-approved) request names.

    **THIS IS THE PATH THE ESTATE ACTUALLY DISPATCHES, AND THE OCCUPANCY WALL LIVES HERE.**
    `physical.requests.canonical_kind` maps the historical `publish_application` onto `expose_service`, and
    an approved `expose_service` request is fulfilled by THIS tool. `physical.publish.
    fulfil_publish_application` — which carries the pre-flight, files the `domain_mapping`, and is what the
    occupancy tests drive — has no non-test caller anywhere in the repo. So until this signature grew
    `domains`/`owner`, the live path did BOTH of the things the wall exists to prevent, on every publish:

      - it created the CNAME with NO occupancy check at all, so an operator publishing at a host another
        operator holds reached the zone with nothing asking whose host it was. (`expose_service` is
        delegable on `cloud_run` — only `app_engine` is in `physical.policy` — so this is reachable under a
        standing rule with no human in the loop.) The arms below now pass `replace=True`, which DOES delete
        the incumbent, and the gate above is the entire reason they are allowed to.
      - it filed NO `domain_mapping` record. Every host it created was therefore owner-UNKNOWN to the next
        publish AND unrecorded to the cname audit: the wall's refusal population grew with every use, and
        the audit reported a clean sheet over hosts nobody had ever filed.

    Two seams, and BOTH arms use them (the mechanisms differ; the ownership rule does not):

    - `domains` — the mapping seam (`LiveDomains`, built by the `@tool` adapter). `check_publishable(host,
      claimant)` runs BEFORE the DNS act, because the DNS act is the irreversible one; `commission(...)`
      files the record after. It has no working default: an expose that cannot record what it bound is the
      exact thing this closes, so absent it RAISES before anything is touched — the discipline
      `deploy_service` already applies to `fleet`.
    - `owner` — WHOSE binding this is; the request's `requester`. It is both the pre-flight's claimant and
      the filed record's `owner`, so the host the wall refuses to strangers is the same host it lets its
      owner re-publish. Required, for the reason `physical.publish` refuses a requester-less expose: a
      mapping with no owner reads UNKNOWN forever, and minting one is worse than declining the request.
      ⚠ The DISPATCHER must fill it from the request RECORD's `requester`, never from operator-supplied
      `params` — an ask that can name its own owner can name someone else's.

    `resource_id` is what the host is recorded as pointing AT — the service's provider_ref. Defaulted from
    `service`, and on the Cloud Run arm from the run.app target when no service name was given (recorded
    honestly as `resource_kind="endpoint"` rather than being passed off as a service ref).

    `platform` defaults to `cloud_run`, so every pre-existing caller and every pre-`platform` request behaves
    EXACTLY as before. The App Engine arm is a genuinely DIFFERENT mechanism, not a parameter on the Cloud Run
    one: Cloud Run maps the subdomain to a service's `run.app` host via a PROXIED Cloudflare CNAME, while App
    Engine needs a domain-mapping + a DNS-ONLY CNAME to ghs.googlehosted.com + a `dispatch.yaml` rule (a
    proxied CNAME 404s against App Engine, which routes by Host header — skills/mnem-domains). This tool only
    ROUTES to the arm; the App Engine mechanism itself lives in `physical.appengine.expose_appengine` (#458
    PR 2b) and is reused wholesale, the same way the deploy arm reuses `deploy_appengine`.

    `service_host` is a Cloud-Run concept (there is no per-service host on App Engine); it stays optional and
    is required only on the Cloud Run path. The App Engine arm instead needs `service` (the AE service), a
    `project`, and — for a NAMED service — the forked codebook worktree as `dep_dir` to read/merge its
    `dispatch.yaml`. The `ae_expose`/`gcloud_text` seams resolve lazily and ONLY on the App Engine path, so a
    Cloud Run expose in an environment without the archivist tree keeps working exactly as it does today."""
    platform = platform or DEFAULT_DEPLOY_PLATFORM
    if platform not in DEPLOY_PLATFORMS:
        raise ValueError(f"platform={platform!r} not in {DEPLOY_PLATFORMS}")
    # BOTH refusals are here, above the platform branch, so neither arm can be the one that forgets. They
    # are also both BEFORE any seam is touched: an expose that is going to be refused must be refused while
    # the zone is still untouched, since the arms below write the CNAME with `replace=True` (deleting the
    # incumbent) and there is no undo for a CNAME that was somebody else's.
    if domains is None:
        raise ValueError(
            "expose_service needs the `domains` seam — the custodian inventory that holds the "
            "domain_mapping records. Without it this tool cannot ask whether the host is already "
            "somebody else's, and cannot record who the host it just bound belongs to; both were true "
            "before it existed, and the result was that publishing over another operator's live cname "
            "was the primary path's default behaviour.")
    owner = (owner or "").strip()
    if not owner:
        raise ValueError(
            "expose_service needs `owner` — the requester the host is being bound FOR. A mapping filed "
            "without one reads owner-UNKNOWN forever (never 'unowned'), so the occupancy gate would then "
            "refuse this host to everyone including the requester, until a custodian states an owner by "
            "hand. Declining the expose is better than minting one of those.")
    if platform == "app_engine":
        return _expose_appengine(cloudflare=cloudflare, apex=apex, subdomain=subdomain, service=service,
                                 project=project, dep_dir=dep_dir, dispatch_path=dispatch_path,
                                 domains=domains, owner=owner, resource_id=resource_id,
                                 committed_at=committed_at,
                                 ae_expose=ae_expose, gcloud_text=gcloud_text,
                                 apex_verified=apex_verified, dispatch_resolver=dispatch_resolver)
    # NOT PASSED TO THE CLOUD RUN ARM, and that is a fact about the platforms rather than an omission.
    # Cloud Run is reached by a PROXIED Cloudflare CNAME to a `run.app` host — Google is never asked to
    # accept the custom domain, so there is no ownership proof in that path to be missing. Running the check
    # there would refuse exposes for a prerequisite Cloud Run does not have.
    return _expose_cloud_run(cloudflare=cloudflare, apex=apex, subdomain=subdomain,
                             service_host=service_host, service=service, domains=domains,
                             owner=owner, resource_id=resource_id, committed_at=committed_at)


def _expose_cloud_run(*, cloudflare: Any, apex: str, subdomain: str, service_host: Optional[str],
                      service: Optional[str] = None, domains: Any = None, owner: Optional[str] = None,
                      resource_id: Optional[str] = None, committed_at: Optional[str] = None) -> dict:
    """Map `<subdomain>.<apex>` → the service's run.app host via a proxied Cloudflare CNAME, gated by the
    occupancy pre-flight and recorded as a `domain_mapping`. Returns `{host, dns_record_id, target,
    mapping_filed}`. `subdomain` is re-checked against the closed label shape; `service_host` is reduced to
    a bare host (`_bare_host`) so an empty/bad target never becomes a broken CNAME.

    THE ORDER IS THE WHOLE POINT, and it is the same one `physical.publish` documents at length:
    pre-flight → CNAME → record. The CNAME write here passes `replace=True` — it deletes whatever CNAME is
    at that name first — so a refusal arriving after it would already have destroyed the thing it was
    refusing to destroy. That is why `check_publishable` is on the line above the create and not anywhere
    else, and it is also the permission slip for `replace` itself: the only record this deletes is one the
    gate has just established the caller may replace.

    `replace` IS SPELLED HERE, not inherited from the client. `physical.publish.CloudflareZone.create_cname`
    defaults to a bare POST and is NOT an upsert (mnem-cloud's `LiveCloudflare` is — a different client, and
    the source of the wrong belief this comment used to repeat). Without `replace=True` this call was a
    plain create against live Cloudflare, which refuses a duplicate CNAME on one name (81053/81058) — so an
    owner re-exposing their own host, the case `HOST_YOURS` exists to allow unattended, got a RuntimeError
    out of `live_cloudflare`'s `_api` and a 500 out of the tool."""
    if not SUBDOMAIN_RE.match(subdomain or ""):
        raise ValueError(f"subdomain {subdomain!r} must match {SUBDOMAIN_RE.pattern}")
    if not apex:
        raise ValueError("expose_service needs an apex (the held root domain)")
    target = _bare_host(service_host or "")
    if not target:
        raise ValueError(f"expose_service needs a service_host to map {subdomain!r} to (got {service_host!r})")
    host = f"{subdomain}.{apex}"

    # BEFORE THE IRREVERSIBLE STEP. Raises `physical.domain_mapping.DomainMappingError` when the book
    # records this host as somebody else's, or as one whose owner was never recorded, or as one the
    # custodian has disclaimed. Nothing has been spent and no DNS record exists to clean up.
    domains.check_publishable(host, owner)
    dns_record_id = cloudflare.create_cname(subdomain, target, replace=True)
    rid, resource_kind = _mapping_resource(resource_id or service, target)
    mapping = domains.commission(
        host=host, resource_id=rid, root_domain=apex, target=target,
        mapping_kind="proxied_cname", dns_record_id=_kept_dns_id(domains, host, dns_record_id),
        resource_kind=resource_kind, owner=owner, committed_at=committed_at)
    return {"host": host, "dns_record_id": dns_record_id, "target": target,
            "mapping_filed": bool(mapping)}


def _kept_dns_id(domains: Any, host: str, created: Optional[str]) -> Optional[str]:
    """The `dns_record_id` the mapping should carry: the one THIS run created, else the one the existing
    record already holds. Never None over a value that was there.

    The mapping is re-filed through the BUILDER, which writes only the fields it is given — there is no
    carry-forward for `dns_record_id` the way there is for `owner` and the disposition. So an expose that
    created no DNS record would have blanked it, and the App Engine arm creates none on a re-expose by
    design (`expose_appengine` reuses an existing domain mapping rather than accreting a duplicate CNAME).
    The field is what `publish.fulfil_retire_domain` deletes the CNAME BY: dropping it does not fail
    anything at the time, it makes the host un-teardownable later, silently, and only on the platform
    where a re-expose is the normal case."""
    if created:
        return created
    existing = domains.mapping_for(host) if hasattr(domains, "mapping_for") else None
    return (existing or {}).get("dns_record_id") or None


def _mapping_resource(named: Optional[str], target: str) -> tuple:
    """`(resource_id, resource_kind)` for the mapping this expose files. A service NAME is a
    `cloudrun_service` provider_ref, so it is recorded as `resource_kind="service"` — the discriminator
    that makes the `cname → service → code_book` walk a point read instead of a scan. With no name in hand
    the run.app host is recorded instead, as an `endpoint`, which is what it is: `resource_kind` is never
    inferred from the SHAPE of `resource_id`, so a producer that knows it is holding an endpoint says so
    rather than letting a reader guess wrong later."""
    named = (named or "").strip()
    return (named, "service") if named else (target, "endpoint")


def _refuse_unverified_apex(apex_verified: Optional[Callable[[str], dict]], *, apex: str, host: str,
                            project: Optional[str]) -> None:
    """Refuse an App Engine expose whose apex is not verified FOR THE IDENTITY THAT WILL CALL GCP. Returns
    None to allow; raises `physical.site_verification.ApexNotVerified` to refuse.

    `apex_verified(apex) -> {"verified": bool|None, "identity": str, "missing_grants": [...],
    "undetermined_reason": str}` is `describe_apex`'s shape, so the gate and the console panel answer from
    ONE read rather than two that can disagree.

    **THREE OUTCOMES, AND THE THIRD IS THE ONE WORTH ARGUING.**

      * `verified is True` → proceed.
      * `verified is False` → refuse, naming verification and the tool that performs it.
      * `verified is None` (the hand could not ASK — no scoped token, the grant missing, the API disabled) →
        **ALSO REFUSE**, with a different sentence naming the grants. Proceeding on an undetermined answer
        would spend the operator's approval on a call whose most likely outcome is the misleading IAM error
        this entire pre-flight exists to stop them from reading. An unaskable question is not a yes.

    `apex_verified=None` means the CALLER WIRED NO CHECK, which is not the same as an undetermined answer and
    is deliberately allowed: the pure body cannot build a live client, and every pre-existing caller and test
    passes nothing. The registered tool always wires one — `test_expose_service_tool_wires_the_apex_preflight`
    is what holds that, because a gate the dispatch path does not reach is the shape of defect this whole
    change is a response to."""
    if apex_verified is None:
        return
    from physical.site_verification import ApexNotVerified  # noqa: PLC0415 — live-only, kept lazy

    state = apex_verified(apex) or {}
    if state.get("verified") is True:
        return
    identity = state.get("identity") or "this hand"
    where = f" in {project}" if project else ""
    if state.get("verified") is False:
        raise ApexNotVerified(
            f"refusing to expose {host}: the apex {apex} is NOT verified for {identity}, and App Engine will "
            f"not create a domain mapping{where} for a domain the CALLING identity has not proven it owns. "
            f"This is a DOMAIN-VERIFICATION prerequisite, not an IAM one — GCP reports it as "
            f"`IAM_PERMISSION_DENIED` on `appengine.applications.update`, which names the wrong resource and "
            f"has sent at least one operator to grant `roles/appengine.appAdmin`, which does not fix it. "
            f"Run `verify_apex` with apex={apex!r} first. Verifying the apex as a PERSON does not help: "
            f"ownership is per-principal and {identity} is the principal GCP will check.")
    grants = state.get("missing_grants") or []
    remedy = ("; ".join(str(g) for g in grants) if grants
              else f"give this hand a Site Verification credential for {identity}")
    raise ApexNotVerified(
        f"refusing to expose {host}: this hand could not establish whether the apex {apex} is verified for "
        f"{identity} ({state.get('undetermined_reason') or 'the ownership read failed'}). It is NOT therefore "
        f"unverified — the question could not be asked. Proceeding would spend this approval on a "
        f"`gcloud app domain-mappings create` whose likely failure is reported as `IAM_PERMISSION_DENIED` on "
        f"`appengine.applications.update`, which is not what would be wrong. Fix the read first: {remedy}. "
        f"Then `describe_apex` will answer, and `verify_apex` can finish the proof.")


def _expose_appengine(*, cloudflare: Any, apex: str, subdomain: str, service: Optional[str],
                      project: Optional[str], dep_dir: Optional[str], dispatch_path: Optional[str],
                      domains: Any = None, owner: Optional[str] = None,
                      resource_id: Optional[str] = None, committed_at: Optional[str] = None,
                      ae_expose: Optional[Callable[..., Any]] = None,
                      gcloud_text: Optional[Callable[[list[str]], Any]] = None,
                      apex_verified: Optional[Callable[[str], dict]] = None,
                      dispatch_resolver: Optional[Callable[..., Any]] = None) -> dict:
    """The App Engine arm — a thin adapter onto `physical.appengine.expose_appengine` (#458 PR 2b), which owns
    the whole mechanism: probe `default` exists → domain-mapping create (idempotent) → DNS-only CNAME to
    ghs.googlehosted.com → merge the host→service rule into `dispatch.yaml` and deploy it. None of that is
    re-implemented here.

    The three seams `expose_appengine` needs, wired to live sources:

    - `run` = `live_text_runner()` — the SAME `(argv) -> (rc, text)` gcloud seam the deploy arm uses, reused
      rather than reinvented (it preserves gcloud's text, which the lossy JSON `live_runner` would swallow).
    - `dns_cname` = `cloudflare.create_cname(name, target, proxied=False, replace=True)` — App Engine's
      CNAME is UNPROXIED; passing the toolbox's existing Cloudflare zone seam, pinned to `proxied=False` at
      THIS call so the Cloud Run path's proxied default is never bent to cover the unproxied case. `replace`
      is pinned at the same call for the same reason: `CloudflareZone.create_cname` is a bare POST by
      default, so a re-expose whose GCP domain mapping had been removed while the CNAME survived would hit
      Cloudflare's duplicate-CNAME rejection instead of re-pointing the host.
    - `read_dispatch`/`write_dispatch` — read and rewrite the `dispatch.yaml` INSIDE the forked codebook
      worktree `dep_dir` (the version-controlled source of truth, the same worktree the deploy arm builds
      from). Only a NAMED service needs them; `default` is the fall-through and takes no dispatch rule.

    **A MISSING `dispatch.yaml` IS NOT AN EMPTY ONE.** A dispatch deploy REPLACES the app's whole rule set,
    so merging into "" and deploying unroutes every other host the App Engine app serves — another tenant's,
    or the tenant's own apex. Two ways to land there: the code book never carried the file, or this call
    ran on a toolbox instance that does not hold the fork (`dep_dir` is a path local to ONE Cloud Run
    instance; with max-instances > 1, `fork_codebook` and `expose_service` can land on different ones). So,
    as `bind_apex` already does: the file, when it EXISTS, is the source and the merge stays textual; when
    it does not, the rule set in force is read from the PLATFORM (`physical.apex_binding.
    resolve_dispatch_source`, via the `dispatch_resolver` seam); when neither can be obtained, this REFUSES
    before the domain mapping, the CNAME or the dispatch deploy is touched."""
    if not SUBDOMAIN_RE.match(subdomain or ""):
        raise ValueError(f"subdomain {subdomain!r} must match {SUBDOMAIN_RE.pattern}")
    if not apex:
        raise ValueError("expose_service needs an apex (the held root domain)")
    if not service:
        raise ValueError("expose_service(platform='app_engine') needs a service name")
    if not project:
        raise ValueError("expose_service(platform='app_engine') needs a project (refuse the ambient one)")

    host = f"{subdomain}.{apex}"
    # THE SAME PRE-FLIGHT AS THE CLOUD RUN ARM, and it belongs at the same place in the sequence: before
    # the mechanism runs. The DNS act here is inside `expose_appengine` (its `dns_cname` seam), and the
    # `gcloud app domain-mappings create` that precedes it is itself a claim on the host in the GCP
    # project — so the question "is this host already somebody else's?" has to be settled out here, before
    # the arm is entered at all. Occupancy is a fact about the HOST; the platform does not change it.
    domains.check_publishable(host, owner)

    # THE APEX-VERIFICATION PRE-FLIGHT — the fourth instance in this codebase of a governed kind that a
    # human approves and that then fails on an unmet prerequisite (the others: the missing `gcloud` binary,
    # the missing Cloudflare config, the missing inventory coords). It runs HERE, beside the occupancy
    # pre-flight and before the arm is entered, because everything past this line is a claim: the domain
    # mapping, the CNAME, the dispatch deploy.
    #
    # WITHOUT IT, the failure arrives from GCP as `IAM_PERMISSION_DENIED` on `appengine.applications.update`
    # — which names the wrong resource, the wrong subsystem and the wrong remedy. That sentence bought a
    # `roles/appengine.appAdmin` grant on the live `www.mnembyte.net` bring-up that changed nothing, because
    # the apex was simply not verified. The refusal below says the true thing instead.
    _refuse_unverified_apex(apex_verified, apex=apex, host=host, project=project)

    is_default = service.strip().lower() == AE_RESERVED_SERVICE

    read_dispatch: Optional[Callable[[], str]] = None
    write_dispatch: Optional[Callable[[str], Any]] = None
    dispatch_deploy_path = dispatch_path or "dispatch.yaml"
    dispatch_source: Optional[str] = None
    expose = ae_expose if ae_expose is not None else live_appengine_expose()
    run_text = gcloud_text if gcloud_text is not None else live_text_runner()
    if not is_default:
        if not dep_dir:
            raise ValueError(
                "expose_service(platform='app_engine') needs the forked code-book worktree as `dep_dir` to "
                "read and merge its dispatch.yaml (a NAMED service is reachable only via a dispatch rule). "
                "Run fork_codebook first and pass the `dep_dir` it returned.")
        dispatch_file = os.path.join(dep_dir, dispatch_path or "dispatch.yaml")

        if dispatch_file_has_rules(dispatch_file):
            # THE FILE IS THE SOURCE OF RECORD: read and written in place, merged textually (comments, rule
            # order and unknown keys preserved) — exactly as before.
            #
            # The check is the point, not tidiness: the old reader returned "" on FileNotFoundError, and a
            # missing file read as empty is indistinguishable from an app with no routing —
            # `merge_dispatch_rule` then builds a document carrying ONLY this host's rule, and the dispatch
            # deploy applies it over the whole live table. A file that EXISTS but holds no `- url:` rule
            # (empty, comments only, a bare `dispatch:`, `dispatch: []`) is the same hazard, so it is
            # treated as absent too (`dispatch_file_has_rules`).
            def read_dispatch() -> str:
                with open(dispatch_file, encoding="utf-8") as fh:
                    return fh.read()
            dispatch_source = "file"
        else:
            # NO FILE (or one with no rules) — derive the rule set in force from the PLATFORM, and do it HERE, before `expose` is
            # entered: if the rules cannot be read, the refusal must arrive before the domain mapping and the
            # CNAME (both claims) as well as before the dispatch deploy. The resolver is `bind_apex`'s own
            # (one definition of "the rules in force", not two), so it refuses on the same terms.
            resolve = dispatch_resolver if dispatch_resolver is not None else live_dispatch_resolver()
            dispatch_source, current = resolve(project=project, host=host, service=service, run=run_text)

            def read_dispatch() -> str:
                return current

            if not os.path.isdir(os.path.dirname(dispatch_file)):
                # THE FORK IS NOT ON THIS INSTANCE (or `dispatch_path` names a directory the code book does
                # not have). The merged rendering still has to land on disk for `gcloud app deploy` to send
                # it; a scratch directory, never a fabricated copy of a worktree path that a later
                # `fork_codebook` on this instance could collide with.
                import tempfile  # noqa: PLC0415 — only this branch needs it
                dispatch_file = os.path.join(tempfile.mkdtemp(prefix="expose-dispatch-"), "dispatch.yaml")
        # The gcloud deploy needs the on-disk path; the seams read/write that same file. One source of truth.
        dispatch_deploy_path = dispatch_file

        def write_dispatch(text: str) -> None:
            with open(dispatch_file, "w", encoding="utf-8") as fh:
                fh.write(text)

    def dns_cname(name: str, target: str) -> Any:
        # UNPROXIED — App Engine routes by Host header, so a proxied CNAME 404s. Pinned here, never at the
        # zone seam, so the Cloud Run path's proxied default is untouched. REPLACE for the same reason it is
        # stated on the Cloud Run arm: the client does not upsert on its own, and `check_publishable` above
        # has already established this host is the caller's to rebind. `expose_appengine` calls this seam
        # only when it just CREATED the domain mapping, so on the ordinary re-expose nothing is deleted at
        # all — but when the mapping was gone and the record was not, this is what re-points it.
        return cloudflare.create_cname(name, target, proxied=False, replace=True)

    result = expose(host=host, service=service, project=project, run=run_text, dns_cname=dns_cname,
                    read_dispatch=read_dispatch, write_dispatch=write_dispatch,
                    dispatch_deploy_path=dispatch_deploy_path)

    # THE BOOK RECORD, filed on this arm too. A host bound by App Engine is a host: it must read as OWNED
    # to the next publish and as RECORDED to the cname audit, exactly like a Cloud Run one, or the audit's
    # completeness identity is short by however many App Engine hosts the estate has.
    #
    # It is filed on a RE-EXPOSE as well, when `mapping_created` is False and DNS was deliberately left
    # alone (the arm does not re-create an existing mapping's CNAME). That is not a contradiction: the
    # record is the custodian's statement about who the host belongs to, and the reason a re-expose skips
    # DNS — the record already exists out there — is precisely the case where the BOOK may not know yet.
    # That is also exactly when `result.dns_record_id` is None, so the id is KEPT rather than blanked
    # (`_kept_dns_id`) — it is what a later retire deletes the CNAME by.
    rid, resource_kind = _mapping_resource(resource_id or result.service, host)
    domains.commission(
        host=host, resource_id=rid, root_domain=apex, target=GHS_HOST,
        mapping_kind=result.mapping_kind,
        dns_record_id=_kept_dns_id(domains, host, result.dns_record_id),
        resource_kind=resource_kind, owner=owner, committed_at=committed_at)

    # Normalize onto the Cloud Run expose audit shape (`host`, `dns_record_id`, `target`) WITHOUT dropping App
    # Engine's own coordinates or its operator warnings — `warnings` carries the domain-verification and
    # managed-cert-propagation prerequisites, and this audit dict is the only place the operator sees them
    # (the same reasoning the deploy arm applies to row 19's grant report).
    return {"host": result.host, "dns_record_id": result.dns_record_id, "target": GHS_HOST,
            "service": result.service, "project": result.project, "platform": "app_engine",
            "mapping_kind": result.mapping_kind, "mapping_created": result.mapping_created,
            "dispatch_updated": result.dispatch_updated, "dispatch_source": dispatch_source,
            "warnings": list(result.warnings), "mapping_filed": True}


def describe_service_target(*, fleet: Any = None, probe: Optional[Callable[[list[str]], Any]] = None,
                            service: str, platform: str = DEFAULT_DEPLOY_PLATFORM,
                            region: Optional[str] = None, project: Optional[str] = None,
                            project_uuid: Optional[str] = None,
                            service_account: Optional[str] = None,
                            codebook_head: Optional[Callable[[str, int], Optional[dict]]] = None,
                            identity: Any = None, state_book: Optional[str] = None) -> dict:
    """READ-ONLY: what a custodian is about to approve, BEFORE they click. Writes nothing, deploys nothing,
    signs nothing — the only tool in this module that touches neither gcloud's mutating verbs nor a signer.

    Returns:
        {"mode": "fresh"|"redeploy"|"unfiled",
         "platform": …, "service": …, "project": …, "region": …,
         "record": {…cloudrun_service yObj…} | None,
         "live": bool | None,            # does the provider actually have it (None = not checked)
         "ae_app_exists": bool | None,   # app_engine only: has `gcloud app create` ever run here
         "service_account": str | None,  # the account the deploy would run as (as asked)
         "live_service_account": str | None,  # what the live service reports (cloud_run, when probed)
         "record_elsewhere": {…} | None, # a same-named record in ANOTHER region (cloud_run)
         "conflicts": [ … ],             # `target_conflicts` — non-empty ⇒ approving would be refused
         "path": "spec"|"params",        # services V2: which deploy path the target is on
         # — on the spec path only (the contract mnem-cloud's console codes against; keep these keys):
         "spec_placement": {"project", "region", "sa"},   # the placement the deploy WILL use
         "spec": {"uuid", "kuri", "name"},
         "drift_now": [ … ],             # `cloudrun_live.diff_spec_live` lines, spec vs live now
         "removals": [ … ],              # env / secret / secret-file names live and not in the spec
         "codebook_head": {"root_kuri", "version"} | None,  # None: image-pinned, or unreadable
         "source_heads": {product: {"root_kuri", "version"} | None},  # a multi-source spec's extra
                                         #   sources (service_config 1.3.0); `{}` otherwise — what an approval
                                         #   pins as `expected_source_roots` (additive; older consoles ignore it)
         "running": {"image_digest", "release"}}

    THE SPEC PATH ANSWERS FOR THE SPEC'S PLACEMENT. A target with a spec deploys to the spec's project, region
    and account whatever the ask carries (a different one refuses), so the probe, the conflicts and the
    reported `project`/`region`/`service_account` are the spec's — a console asking with its operator defaults
    still learns where the deploy will land (`spec_placement`).

    PER REGION on Cloud Run. A service is (name, region): the live probe already asks the requested region,
    and a record counts as THIS target only when it is filed in the requested region (or names none — a
    pre-1.4.0 record). A same-named record in another region is returned as `record_elsewhere`, the mode is
    decided as if it were absent, and `conflicts` names both regions — the ledger cannot hold both (it keys
    by name), so a deploy there is refused at fulfilment and a console must say so before the click.

    `mode` IS DECIDED BY THE RECORD, and `live` cross-checks it. The ledger is the custodian's truth — it is
    what a teardown resolves from and what the fleet panel reports — so a record present means `redeploy`
    whatever the provider says, and a probe that failed or was skipped can never turn a redeploy into a
    reported first deploy.

    THE THIRD MODE IS THE POINT. `fresh` (no record, not live) and `redeploy` (a record) are the two a
    console would think to ask for. `unfiled` — LIVE, with NO record — is the one the operator's audit exists
    for: `physical.footprint.reconcile_footprint` calls it an ORPHAN and refuses to reconcile over it ("live,
    not in the book — file it or you'll orphan it on teardown"). Approving a deploy onto an orphan silently
    ADOPTS a service nobody filed: the deploy would succeed, the record would be created fresh with THIS
    request's lineage, and whatever the service was before — whoever raised it, for whichever project —
    becomes unrecoverable. A custodian must see that before, not after.

    `project_uuid`, when given, scopes the record lookup to the mnem project the ask names, so a service name
    that collides across two of the custodian's projects cannot answer for the wrong one. It is a NARROWING
    only: a record with no `project_uuid` (every record filed before #498) still matches, because reporting
    a real record as absent would turn a redeploy into a reported `fresh`, which is the worse error.

    Seams (all injected, so this is fully exercised offline):
      - `fleet.find(service=…, platform=…, project=…, project_uuid=…) -> record|None` — the ledger read.
      - `probe(argv) -> (rc, stdout[, stderr])` — the gcloud READ runner (`live_probe_runner`, which returns `rc`
        rather than raising: a non-zero exit here is an ANSWER — "no such service" — not a failure). Absent
        → `live` and `ae_app_exists` are `None` and the answer is the ledger's alone."""
    platform = platform or DEFAULT_DEPLOY_PLATFORM
    if platform not in DEPLOY_PLATFORMS:
        raise ValueError(f"platform={platform!r} not in {DEPLOY_PLATFORMS}")
    if not service:
        raise ValueError("describe_service_target needs a service name")
    _refuse_bad_name(service)
    if fleet is None:
        raise ValueError(
            "describe_service_target has no `fleet` seam, so it cannot read the service's record — and "
            "without the record it cannot tell `fresh` from `redeploy` from `unfiled`, which is the entire "
            "question. Refusing rather than answering from the live probe alone (that answer would report "
            "every orphan as a normal redeploy). The tool adapter injects the live seam (`live_fleet`).")

    spec = find_service_spec(fleet, service) if platform == "cloud_run" else None
    if spec is not None:
        placement = spec_placement(spec)
        project = placement["project"] or project
        region = placement["region"] or region
        service_account = placement["sa"] or service_account
    record = fleet.find(service=service, platform=platform, project=project, project_uuid=project_uuid)
    live: Optional[bool] = None
    ae_app_exists: Optional[bool] = None
    live_sa: Optional[str] = None

    if probe is not None:
        if platform == "app_engine":
            rc, _out, _err = _probe_answer(probe(ae_app_describe_argv(project=project)))
            ae_app_exists = rc == 0
            # NO APPLICATION ⇒ NO SERVICE, without asking. `gcloud app services describe` against a project
            # with no App Engine application does not report "no such service", it errors about the missing
            # application — so probing it would answer a question it was not asked. The absence of the
            # application already settles liveness.
            if ae_app_exists:
                srv_rc, _srv_out, _srv_err = _probe_answer(
                    probe(ae_describe_service_argv(service=service, project=project)))
                live = srv_rc == 0
            else:
                live = False
        else:
            rc, out, _err = _probe_answer(probe(describe_argv(service=service, project=project,
                                                              region=region or "")))
            live = rc == 0
            if live:
                live_sa = live_service_facts(out)["service_account"]

    conflicts: list[dict] = []
    record_elsewhere: Optional[dict] = None
    if platform == "cloud_run":
        # a RETIRED record names no running service (see `_refuse_placement_conflicts`) — judged as none
        live_record = None if (record or {}).get("status") == "retired" else record
        conflicts = target_conflicts(service=service, record=live_record, region=region,
                                     service_account=service_account, live_service_account=live_sa)
        if any(c["param"] == CONFLICT_REGION for c in conflicts):
            # The record is ANOTHER region's service. The mode below describes the requested region only.
            record_elsewhere, record = record, None
        elif (probe is not None and live_record is not None and not live_record.get("service_account")
              and live_sa is None):
            # The fulfilment FAILS CLOSED here (`_refuse_placement_conflicts`): a record that predates
            # `service_account` can only be checked against the live service, and that check failed. Say so
            # before the click rather than after.
            conflicts.append({
                "param": CONFLICT_SERVICE_ACCOUNT, "requested": service_account, "existing": None,
                "source": "unverified",
                "message": (f"cannot verify the live runtime account of filed service {service!r} in "
                            f"{region!r} — the live describe did not answer with one, and the record "
                            f"predates `service_account`. The deploy would be refused.")})

    # THE MODE FOLLOWS WHAT FULFILMENT WILL DO: a RETIRED record names no running service, so it neither makes this
    # a redeploy nor hides an `unfiled` live service (the adoption warning must show). It is still returned below.
    effective = None if (record or {}).get("status") == "retired" else record
    if effective is not None:
        mode = MODE_REDEPLOY
    elif live:
        mode = MODE_UNFILED
    else:
        mode = MODE_FRESH

    out = {"mode": mode, "platform": platform, "service": service, "project": project,
           "region": region, "record": record, "live": live, "ae_app_exists": ae_app_exists,
           "service_account": service_account, "live_service_account": live_sa,
           "record_elsewhere": record_elsewhere, "conflicts": conflicts,
           "path": PATH_SPEC if spec is not None else PATH_PARAMS}
    if identity is not None and platform == "cloud_run" and region:
        from ..service_identity import ServiceIdentityFailed, ServiceIdentityRefused  # noqa: PLC0415 — sibling, light
        try:                            # its address and data book, and what an approval would make
            out["identity"] = identity.describe(service, region, state_book=state_book)
        except (ServiceIdentityFailed, ServiceIdentityRefused) as e:
            out["identity"] = {"problem": str(e)}
    if spec is not None:
        out.update(_describe_spec(spec, fleet=fleet, probe=probe if live else None, service=service,
                                  record=effective, codebook_head=codebook_head))
    return out


def _describe_spec(spec: dict, *, fleet: Any, probe: Optional[Callable[[list[str]], Any]], service: str,
                   record: Optional[dict],
                   codebook_head: Optional[Callable[[str, int], Optional[dict]]]) -> dict:
    """The spec-path half of `describe_service_target` (READ-ONLY): the spec's placement and identity, what
    would change live (`drift_now`, `removals`), the release a build would take, and what is running now.
    `probe` is None when the service is not live — then nothing live can differ or be removed."""
    from physical.cloudrun_live import diff_spec_live, live_digest, live_view  # noqa: PLC0415
    config = spec.get("config") or {}
    placement = spec_placement(spec)
    ref = _spec_ref(fleet, spec)
    svc = rev = iam = None
    if probe is not None:
        svc, rev, iam = read_live_service(probe, service=service, project=placement["project"],
                                          region=placement["region"])
    drift_now: list = []
    removals: list = []
    digest = normalize_digest((record or {}).get("image_digest"))
    if svc is not None:
        # the deployer's MNEM_BUILD_* env (S2) is never the spec's, so it is neither drift nor a removal here
        drift_now = [d for d in diff_spec_live(config, svc, iam_policy=iam, revision=rev) if _not_build_env(d)]
        removals = [r for r in live_removals(config, live_view(svc)) if not str(r).startswith(BUILD_ENV_PREFIX)]
        digest = live_digest(svc, rev) or digest
    head = None
    codebook = config.get("codebook")
    if codebook and codebook_head is not None:
        try:
            got = codebook_head(codebook.get("uuid"), int(codebook.get("channel")))
        except Exception:  # noqa: BLE001 — "unreadable" is an answer here (None), not a failed describe
            got = None
        if got and got.get("root_kuri"):
            head = {"root_kuri": got["root_kuri"], "version": got.get("version")}
    source_heads = _describe_source_heads(spec, fleet=fleet, codebook_head=codebook_head) if codebook else {}
    return {"spec_placement": placement,
            "spec": {"uuid": ref.get("uuid"), "kuri": ref.get("kuri"), "name": spec.get("name"),
                     # what a deploy of it would run: `codebook` (a build of the head — the approval must
                     # carry `codebook_head.root_kuri` as expected_root) or `image` (nothing is built)
                     "code_source": "codebook" if codebook else "image"},
            "drift_now": drift_now, "removals": removals, "codebook_head": head,
            # a multi-source spec (service_config 1.3.0): each extra source's head, by product — what an
            # approval pins as `expected_source_roots`; `{}` for a single-source spec
            "source_heads": source_heads,
            "running": {"image_digest": digest, "release": (record or {}).get("release")}}


def _describe_source_heads(spec: dict, *, fleet: Any,
                           codebook_head: Optional[Callable[[str, int], Optional[dict]]]) -> dict:
    """`{product: {"root_kuri", "version"} | None}` for every `build.sources` product of `spec` (READ-ONLY).
    A product that does not resolve through the code block, or whose head is unreadable, is None — the describe
    answers; the deploy is what refuses."""
    sources = ((spec.get("config") or {}).get("build") or {}).get("sources") or {}
    if not sources:
        return {}
    try:
        code = (fleet.code_block() if callable(getattr(fleet, "code_block", None)) else {}) or {}
    except Exception:  # noqa: BLE001 — "unreadable" is an answer here, not a failed describe
        code = {}
    out: dict = {}
    for product in sorted(sources):
        book = ((code.get(product) or {}).get("codebook") or {})
        got = None
        if book.get("uuid") and codebook_head is not None:
            try:
                got = codebook_head(book["uuid"], int(book["channel"]))
            except Exception:  # noqa: BLE001
                got = None
        out[product] = ({"root_kuri": got["root_kuri"], "version": got.get("version")}
                        if got and got.get("root_kuri") else None)
    return out


def platform_of(record: dict) -> str:
    """The platform a service record runs on — MIRRORS `physical.cloudrun.platform_of`, including its
    legacy tolerance: a record filed before `platform` existed is Cloud Run by construction, because that was
    the only arm. Mirrored rather than imported for the same reason the platform constants are (this package
    declares no dependency on the archivist tree), and pinned against the original by
    `test_deploy_tools.py::test_platform_constants_match_physical`."""
    return record.get("platform") or DEFAULT_DEPLOY_PLATFORM


def _flip_argv(rec: dict, *, provider_ref: str, resume: bool) -> list[str]:
    """The park/unpark argv for whichever platform `rec` names — the one place stop/resume differ by platform.

    Cloud Run parks by TRAFFIC SPLIT (`update-traffic LATEST=0`); App Engine parks a VERSION
    (`versions stop`). They are not the same knob and neither command exists on the other platform, so this
    dispatches rather than parameterizing. Everything around it — act-then-record, always-re-issue, the
    record flip — is identical and stays in `_flip_service`, because none of that reasoning is platform-specific."""
    platform = platform_of(rec)
    if platform == "app_engine":
        service = rec.get("ae_service") or rec.get("service") or provider_ref
        if str(service).strip().lower() == AE_RESERVED_SERVICE:
            # Same refusal the deploy arm and `service_teardown` both make, for the same reason: `default`
            # carries traffic that is very likely another tenant's, so parking it is not this service's act
            # to take. Refused here rather than at the argv builder so the message can name the record.
            raise ValueError(
                f"refusing to park/unpark the App Engine `default` service (record {provider_ref!r}) — it "
                f"carries live traffic that is very likely NOT this app's (the tenant index, "
                f"propertyBook.AI, …). Stopping it is an explicit operator act outside the governed path.")
        return ae_version_argv(service=service, version=rec.get("ae_version"),
                               project=rec.get("project"), resume=resume)
    return traffic_argv(service=rec.get("service") or provider_ref, project=rec.get("project"),
                        region=rec.get("region"), resume=resume)


def _flip_service(*, fleet: Any, runner: Callable[[list[str]], Any], provider_ref: str,
                  target_status: str, resume: bool) -> dict:
    """The shared stop/resume body. Order is ACT-THEN-RECORD and the gcloud command is ALWAYS re-issued — the
    fix for the skip-forever-never-heals footgun (`services_deploy.py` warns of exactly this): run the
    (idempotent) traffic command FIRST, and flip the fleet record to `target_status` ONLY after it succeeds.

    Why not record-first + skip-on-intent-match: if the record flipped first and the gcloud command then
    failed, `status == target` would short-circuit every retry into a fake `skipped:True` success while the
    service stayed in the WRONG state — it could never self-heal. Instead we always re-issue the command
    (`update-traffic` converges reality to intent, so a repeat is a safe idempotent no-op), and we only
    re-file the record when it wasn't already at target. A failed command RAISES before the record moves, so
    a retry re-converges. `fleet` is the injected record seam (`fleet.get(ref) -> dict|None`,
    `fleet.set_status(ref, status)`); `runner` is the gcloud seam."""
    rec = fleet.get(provider_ref)
    if rec is None:
        raise ValueError(f"no service record for provider_ref {provider_ref!r}")
    argv = _flip_argv(rec, provider_ref=provider_ref, resume=resume)
    runner(argv)   # act FIRST — always re-issued so a retry converges reality to intent; raises on failure
    refiled = rec.get("status") != target_status
    if refiled:
        fleet.set_status(provider_ref, target_status)   # record the intent only after the act succeeded
    return {"provider_ref": provider_ref, "status": target_status, "refiled": refiled,
            "skipped": False, "argv": argv}


def stop_service(*, fleet: Any, runner: Callable[[list[str]], Any], provider_ref: str) -> dict:
    """Stop (park) a service by `provider_ref`, on either platform: Cloud Run routes 0% traffic to the
    live/latest revision, App Engine stops the record's version (`_flip_argv`). Then flip its fleet record to
    `suspended`. The gcloud command is always re-issued (converges + self-heals); the record re-files only
    when it wasn't already suspended (`refiled`). See `_flip_service`."""
    return _flip_service(fleet=fleet, runner=runner, provider_ref=provider_ref,
                         target_status=SUSPENDED, resume=False)


def resume_service(*, fleet: Any, runner: Callable[[list[str]], Any], provider_ref: str) -> dict:
    """Resume a service by `provider_ref`, on either platform: Cloud Run routes 100% traffic to the latest
    ready revision, App Engine starts the record's version. Then flip its fleet record to `running`. Same
    act-then-record + always-re-issue discipline, and the exact inverse of `stop_service` on both platforms —
    one command family per platform, so an unpark cannot leave the service pointing somewhere the park did not."""
    return _flip_service(fleet=fleet, runner=runner, provider_ref=provider_ref,
                         target_status=RUNNING, resume=True)


# ---- the SPEC path (services V2, docs/services-from-codebooks-build-plan.md S2) -------------------------
#
# A service with a `service_config` spec in the inventory is deployed FROM that spec, and only from it: the
# spec is the desired state (env, secrets by NAME, secret files, network, scaling, resources, access, the
# placement and the code source), the deploy applies it and reads the live service back, and the observed
# `cloudrun_service` it files says what actually runs. A service with no spec keeps the params path above,
# byte-for-byte (operators' own workers, the Reading Room lane, `tn-arasu-capture`).
#
# WHICH PATH IS DECIDED BY NAME ALONE: the request's target (the Cloud Run service name) against the specs'
# `name`. `service_kind` is optional on a request and defaults to `worker`, so it cannot be part of the key —
# a hands request with no kind must still find the `concierge` spec. Two specs of one name, or a spec that
# names the target only through its `endpoint`, REFUSE: falling back to the params path would deploy a
# spec'd service with no check, which is the one thing this path exists to stop.
#
# Every read-back goes through `physical.cloudrun_live` (the V3 parser), never a second parser here.

PATH_SPEC = "spec"
PATH_PARAMS = "params"
# These two are provisioner-managed and adopted READ-ONLY: a spec-path deploy of either would read itself back
# from inside the instance being replaced.
SELF_MANAGED_SERVICES = ("mnem-toolbox", "custodian-session")
# The spec OWNS these; a request carrying one is refused rather than merged or ignored.
SPEC_OWNED_PARAMS = ("env", "secrets", "vpc")
# THE SPEC-PATH ALLOWLIST: the only request params a spec-path deploy accepts. The target, the codebook coords
# (checked against the spec), a rollback digest, the codebook root the custodian APPROVED (`expected_root`, the
# `codebook_head.root_kuri` `describe_service_target` showed them — REQUIRED for a build, see
# `_refuse_spec_path_ask`), the extra-source roots it approved (`expected_source_roots`, OPTIONAL — see
# `_build_from_codebook`), the placement (only when EQUAL to the spec's), and the lineage
# the custodian-session mapper always sets (`chain_seat.deploy_service_params`: owner, request; committed_at).
# Everything else — code (`image_or_source`, `dep_dir`, `is_source`), role and access (`service_kind`,
# `ingress`), platform and AE knobs, custody refs (`state_book`, `secrets_ref`) — the spec owns, and a request
# naming one is refused, never merged or ignored.
SPEC_PATH_PARAMS = frozenset({"service", "project_uuid", "code_book", "code_channel", "rollback_to",
                              "expected_root", "expected_source_roots", "project", "region", "sa", "owner",
                              "request", "committed_at"})
# The Artifact Registry repo Cloud Run's own `--source` deploys push to — reused so a tenant needs no new repo.
BUILD_REPO = "cloud-run-source-deploy"
BUILDER_IMAGE = "gcr.io/cloud-builders/docker"
RELEASE_ROOT_LABEL = "mnem.release.root"
RELEASE_VERSION_LABEL = "mnem.release.version"
# A multi-source build (service_config 1.3.0 `build.sources`, mnem-cloud fix (o) A3) stamps each EXTRA source's
# root (and version) beside the primary's: `mnem.source.<product>.root` / `.version`. These are DOCKER IMAGE
# labels (`docker build --label`, like `mnem.release.root`), not GCP resource labels, so the GCP 63-char
# lowercase rule does not bind them; the key stays inside Docker's own key convention (lowercase alnum, `.`,
# `-`) because `<product>` is a code-block product name, and the value is the root kuri VERBATIM — never hashed
# or truncated, so the image says exactly which tree it holds.
SOURCE_LABEL_PREFIX = "mnem.source."
VERSION_FILE = "VERSION.json"
# What build a deployed revision runs (auto-update plan S2): the deployer sets these on every spec-path deploy that
# builds or pins an image, and the service reports them on /health and /version (`content.build_info`). They are the
# DEPLOYER's, never the spec's: a spec value of the same name is overridden, and a describe never reports them as
# drift or as a removal. A rollback to a digest sets none (the deployer does not know what that image was), so the
# service then reports what its image itself carries, or "unknown".
BUILD_ENV_PREFIX = "MNEM_BUILD_"
MAX_PREVIOUS_DIGESTS = 5
_DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")
_TAG_CHARS_RE = re.compile(r"[^A-Za-z0-9_.-]")
# Characters tried, in order, as gcloud's alternate list delimiter (`^<d>^K=V<d>K2=V2`) when a value holds a
# comma — an env value may be a JSON book list, which a plain `,`-joined flag would split into garbage.
_ALT_DELIMS = "@|#~;!%+"


def find_service_spec(fleet: Any, service: str) -> Optional[dict]:
    """The ONE deploy spec named `service`, or None (→ the params path). Only DEPLOY specs count (a
    `service_config` whose config holds any of `DEPLOY_SPEC_KEYS`) that are not `retired`: a control-plane
    config record (an index's `rpc`, an arann runner's spool dir) never decides how a service deploys, and a
    retired spec names nothing to deploy. Two live deploy specs of one name refuse (never a fall back to the
    params path). There is no endpoint match — V1 forbids an endpoint on a deploy spec, so the name is the
    whole key. A fleet with no `service_configs` seam has no specs (the offline fakes, every pre-V2 caller)."""
    lister = getattr(fleet, "service_configs", None)
    if not callable(lister):
        return None
    from physical.service_config import is_deploy_spec  # noqa: PLC0415 — the spec path needs physical
    named = [r for r in (lister() or []) if r.get("name") == service and r.get("status") != "retired"
             and is_deploy_spec(r.get("config"))]
    if len(named) > 1:
        raise ValueError(
            f"{len(named)} deploy specs are named {service!r} — the deploy cannot tell which to apply. Refused "
            f"(never a fall back to the params path); retire the duplicate in the inventory.")
    return named[0] if named else None


def spec_placement(spec: dict) -> dict:
    """`{project, region, sa}` from the spec's `config.cloud` — the toolbox's names (`sa` is the account)."""
    cloud = (spec.get("config") or {}).get("cloud") or {}
    return {"project": cloud.get("project"), "region": cloud.get("region"), "sa": cloud.get("service_account")}


# The key a spec-path deploy sets on the record copy it hands the deployment deliverer when the operator's
# unnamed leaf for this (project, codebook) is this service's own stale copy (see `_deploy_from_spec`). Mirrored
# by `bootstrap.correspondence_delivery.DeploymentDeliverer`.
SUPERSEDES_UNNAMED_DELIVERY = "supersedes_unnamed_delivery"


def _unnamed_delivery_may_be_stale(fleet: Any, *, observed: Optional[dict], service: str, code_book: str,
                                   project_uuid: str) -> bool:
    """May the operator's UNNAMED delivery leaf for (project_uuid, code_book) be a stale copy — one no ledger
    record stands behind — so that a spec-path delivery may retire it?

    The leaf is sealed to the operator, so the custodian cannot read whose it is; the LEDGER is what it can
    read. An unnamed leaf is LIVE only while some ledger record still sits at that unnamed placement (a
    params-path deploy from the same codebook, in any status — a retired one included, conservatively).
    When none does, any unnamed leaf left in the operator's book is stale whatever service it was for, and
    retiring it cannot take a live copy. This holds on the deploy that moved the record AND on every later
    one, which is what lets a failed delivery be repaired by the next deploy (#912 gate).

    A fleet that cannot list its records (`cloudrun_records()` absent, or the read fails) falls back to the
    narrow rule: only the deploy whose observed record sat at the unnamed placement says so."""
    moved = bool(observed and observed.get("provider_ref") == service and not observed.get("service")
                 and observed.get("code_book") == code_book and observed.get("project_uuid") == project_uuid)
    lister = getattr(fleet, "cloudrun_records", None)
    if not callable(lister):
        return moved
    try:
        records = list(lister() or [])
    except Exception:  # noqa: BLE001 — an unreadable ledger after the filing must not fail the deploy
        return moved
    for rec in records:
        if not isinstance(rec, dict):  # a malformed listing item must not crash the deploy after filing
            continue
        if (rec.get("code_book") == code_book and rec.get("project_uuid") == project_uuid
                and not rec.get("service")):
            return False                          # a ledger record still claims the unnamed leaf
    return True


def _rollback_ref(service: str, rollback_to: str, previous: list) -> str:
    """The full image ref a `rollback_to` names in `previous_digests` — the ref itself, or a bare digest that
    matches exactly one full-ref entry. A pre-ref entry (a bare digest, no repo) cannot be rolled back to: the
    repo it ran from is not recorded, and guessing one deploys a different image or none."""
    if rollback_to in previous and "@" in rollback_to:
        return rollback_to
    want = normalize_digest(rollback_to)
    if want and want in previous:
        raise ValueError(
            f"rollback_to {rollback_to!r} matches a previous_digests entry recorded as a BARE digest — it names no "
            f"repository, so the image it ran from cannot be redeployed exactly. Refused; deploy it by a spec "
            f"change pinning the full image ref instead.")
    hits = [r for r in previous if "@" in r and normalize_digest(r) == want] if want else []
    if "@" in rollback_to:
        # A FULL ref names its repository, and only the exact recorded ref may return: the same digest under
        # another repo is an image this service never ran from (or none at all), so redeploying the recorded
        # ref instead would silently deploy something other than what was asked for.
        if hits:
            raise ValueError(
                f"rollback_to {rollback_to!r} names a repository {service!r} never ran that digest from — the "
                f"recorded ref is {hits[0]!r}. Refused; ask for the recorded ref, or the bare digest.")
        hits = []
    if len(hits) == 1:
        return hits[0]
    raise ValueError(
        f"rollback_to {rollback_to!r} is not one of {service!r}'s previous images "
        f"({previous or 'none recorded'}) — a rollback redeploys an image this service served, and nothing "
        f"else. Refused.")


def normalize_digest(value: Any) -> Optional[str]:
    """The `sha256:<64 hex>` digest in a digest or a `repo@sha256:…` ref, or None."""
    tail = str(value or "").rsplit("@", 1)[-1]
    return tail if _DIGEST_RE.fullmatch(tail) else None


@dataclass(frozen=True)
class BuildHome:
    """Where people's code is BUILT, when an archive keeps that apart from its own builds (a self-hosted one does: its
    services and people's share one Google project). A Dockerfile runs whatever its author wrote, and can act as the
    account the build runs as; so that account, the bucket its source goes to and the repository its images go to are
    used for nothing else. Without one, builds run as the project's default, as before."""
    account: str      # the build's own service account
    repo: str         # an Artifact Registry repository in the deploy's region and project
    staging: str      # gs://<bucket>/<prefix>

    @classmethod
    def from_env(cls, e: dict) -> Optional["BuildHome"]:
        got = {k: str(e.get(k) or "").strip() for k in ("CHAIN_BUILD_SA", "CHAIN_BUILD_REPO", "CHAIN_BUILD_STAGING")}
        if not any(got.values()):
            return None
        lacks = [k for k, v in got.items() if not v]
        if lacks:                      # half a home would send people's builds to the default account: never
            raise ValueError(f"this archive names only a part of where people's services are built ({', '.join(lacks)} "
                             f"is missing), so nothing is built or deployed")
        return cls(account=got["CHAIN_BUILD_SA"], repo=got["CHAIN_BUILD_REPO"], staging=got["CHAIN_BUILD_STAGING"])


#: A home's build ends before the session stops waiting for the hand (540 s): the hand does one thing at a time, and a build
#: left running would hold up everything the custodian does.
HOME_BUILD_TIMEOUT = "420s"


def buildpacks_config(*, tag: str, service_account: str, project: str) -> dict:
    """The Cloud Build config for a source with no Dockerfile: Google's buildpacks, as `gcloud builds submit --pack`
    writes it (PURE), but NOT on the `cloudbuild` network: there a build may ask for the token of the account it runs as,
    and these run people's own scripts."""
    pack = {"name": "gcr.io/k8s-skaffold/pack", "entrypoint": "pack"}
    return {"steps": [{**pack, "args": ["config", "default-builder", "gcr.io/buildpacks/builder:latest"]},
                      {**pack, "args": ["build", tag]}],
            "images": [tag], "options": {"logging": "CLOUD_LOGGING_ONLY"}, "timeout": HOME_BUILD_TIMEOUT,
            "serviceAccount": f"projects/{project}/serviceAccounts/{service_account}"}


def _build_at_home(*, runner: Callable[[list[str]], Any], home: BuildHome, source_dir: str, service: str, project: str,
                   region: str, root_kuri: Optional[str]) -> dict:
    """Build a source directory as `home`'s account and return `{image, digest, tag}`, the image by its digest. The root
    Dockerfile when there is one, else buildpacks: what `gcloud run deploy --source` does."""
    import tempfile  # noqa: PLC0415
    import uuid  # noqa: PLC0415
    tag = build_tag(region=region, project=project, service=service, root_kuri=root_kuri or uuid.uuid4().hex, repo=home.repo)
    if os.path.isfile(os.path.join(source_dir, "Dockerfile")):
        cfg = build_config(context=".", dockerfile="Dockerfile", tag=tag, root_kuri=root_kuri or "unknown", version=None,
                           service_account=f"projects/{project}/serviceAccounts/{home.account}")
        cfg["timeout"] = HOME_BUILD_TIMEOUT
    else:
        cfg = buildpacks_config(tag=tag, service_account=home.account, project=project)
    fd, cfg_path = tempfile.mkstemp(prefix=f"cloudbuild-{service}-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=1)
        digest = digest_from_build(runner(build_submit_argv(source_dir=source_dir, config_path=cfg_path, project=project,
                                                            staging=home.staging)), tag)
    finally:
        os.unlink(cfg_path)
    return {"image": f"{build_image_repo(region=region, project=project, service=service, repo=home.repo)}@{digest}",
            "digest": digest, "tag": tag}


def build_image_repo(*, region: str, project: str, service: str, repo: str = BUILD_REPO) -> str:
    return f"{region}-docker.pkg.dev/{project}/{repo}/{service}"


def release_of(root_kuri: str, version: Optional[str]) -> str:
    """The `release` an observed record carries for a codebook build: the head ROOT KURI, prefixed by the
    VERSION.json version when the release has one (`<version>@<root>`). The root is always the part after the
    last `@` (a kuri holds none)."""
    return f"{version}@{root_kuri}" if version else root_kuri


def build_tag(*, region: str, project: str, service: str, root_kuri: str, repo: str = BUILD_REPO) -> str:
    """`<region>-docker.pkg.dev/<project>/cloud-run-source-deploy/<service>:<short root>` — a TAG for humans
    browsing the registry; the deploy never uses it (it deploys the build's digest)."""
    short = _TAG_CHARS_RE.sub("", str(root_kuri or ""))[-12:]
    if not short:
        raise ValueError(f"cannot tag a build of root {root_kuri!r} — it has no tag-safe characters")
    return f"{build_image_repo(region=region, project=project, service=service, repo=repo)}:{short}"


def source_label(product: str, what: str) -> str:
    """`mnem.source.<product>.<what>` — the image label naming an extra source tree's root/version."""
    return f"{SOURCE_LABEL_PREFIX}{product}.{what}"


def build_config(*, context: str, dockerfile: str, tag: str, root_kuri: str,
                 version: Optional[str], service_account: Optional[str] = None,
                 sources: Optional[dict] = None) -> dict:
    """The GENERATED Cloud Build config (PURE). `gcloud builds submit --tag` expects a Dockerfile at the
    upload root, and the archivist is a monorepo whose services build from `services/` with
    `-f concierge/Dockerfile` — so the build runs `docker build -f <context>/<dockerfile> <context>` from the
    checkout root: `build.dockerfile` is relative to `build.context`, the way the Dockerfiles document their
    own build (`From services/: docker build -f concierge/Dockerfile .`). The release is stamped as image
    labels, so the image itself says which codebook root (and version) it was built from.

    THE LOG GOES TO CLOUD LOGGING ONLY, ALWAYS. `gcloud builds submit` tails the GCS log bucket for any other
    `options.logging` EVEN under `--suppress-logs` (it drops the output, not the tail —
    `googlecloudsdk/api_lib/cloudbuild/logs.py` `CloudBuildClient.Stream`). On a project whose builds log to
    Google's default `<number>.cloudbuild-logs.googleusercontent.com` bucket, that tail needs project Viewer,
    which the toolbox's runtime account does not hold — so gcloud exited 1 AFTER a SUCCESSFUL build and the
    deploy was refused with the image already pushed (mummai concierge-hands, 2026-11-14). With
    CLOUD_LOGGING_ONLY gcloud tails nothing and waits on the build resource, which is the answer anyway.

    `service_account` (optional) runs the build as that account instead of the project's default Cloud Build
    SA (Cloud Build requires an explicit logging option with one, which the above already sets).

    `sources` (optional, a multi-source build): `{product: {"root_kuri", "version"}}` — each extra source tree
    is stamped as `mnem.source.<product>.root` (+ `.version` when it has one), in product order, after the
    primary's labels. Absent or empty, the config is byte-for-byte the single-source one."""
    import posixpath  # noqa: PLC0415 — trivial, local like the other helpers
    args = ["build", "-f", posixpath.join(context, dockerfile),
            "--label", f"{RELEASE_ROOT_LABEL}={root_kuri}"]
    if version:
        args += ["--label", f"{RELEASE_VERSION_LABEL}={version}"]
    for product in sorted(sources or {}):
        src = sources[product]
        args += ["--label", f"{source_label(product, 'root')}={src['root_kuri']}"]
        if src.get("version"):
            args += ["--label", f"{source_label(product, 'version')}={src['version']}"]
    args += ["-t", tag, context]
    out: dict = {"steps": [{"name": BUILDER_IMAGE, "args": args}], "images": [tag],
                 "options": {"logging": "CLOUD_LOGGING_ONLY"}}
    if service_account:
        sa = service_account if service_account.startswith("projects/") else \
            f"projects/-/serviceAccounts/{service_account}"
        out["serviceAccount"] = sa
    return out


def build_submit_argv(*, source_dir: str, config_path: str, project: str,
                      ignore_file: Optional[str] = None, staging: Optional[str] = None) -> list[str]:
    """`gcloud builds submit <checkout> --config <generated> --project <p>` (PURE). `--format=json` makes the
    finished Build resource the answer, which is where the status and digest are read from.
    `--suppress-logs` only DROPS the streamed log: gcloud still tails the GCS log bucket unless the build's
    `options.logging` is Cloud Logging only, and a tail that fails (no project Viewer on Google's default
    logs bucket) fails the COMMAND after a successful build. `build_config` sets CLOUD_LOGGING_ONLY for that
    reason; the two together are what keep log-viewer rights out of the toolbox's runtime account.

    `ignore_file` (a multi-source build) adds `--ignore-file <path>`: gcloud otherwise GENERATES an ignore list
    whenever the upload root holds `.git` OR a `.gitignore`, and includes that `.gitignore` — so the PRIMARY
    repo's ignore rules would filter the source trees placed into it (a per-file drop is silent). The caller
    passes an absolute path to an EMPTY generated file (gcloud joins it onto the source dir; an absolute path
    stays itself), so nothing the assembled context holds is filtered. Absent, the argv is unchanged."""
    argv = ["gcloud", "builds", "submit", source_dir, "--config", config_path, "--project", project,
            "--suppress-logs", "--quiet", "--format=json"]
    if ignore_file:
        argv += ["--ignore-file", ignore_file]
    if staging:                                    # a build home's own bucket, never the project's shared one
        argv += ["--gcs-source-staging-dir", staging]
    return argv


def digest_from_build(result: Any, tag: str) -> str:
    """The IMAGE DIGEST Cloud Build reports for `tag` (`results.images[].digest`), from a build whose `status`
    is `SUCCESS`. Never a tag: a tag can move between the build and the deploy, a digest cannot. Any other
    status, or no digest, refuses — nothing is deployed."""
    status = result.get("status") if isinstance(result, dict) else None
    if status != "SUCCESS":
        raise ValueError(f"the build of {tag} ended {status or 'with no status'} — nothing deployed")
    images = (((result or {}).get("results") or {}).get("images") or []) if isinstance(result, dict) else []
    hits = [i for i in images if i.get("name") == tag] or (images if len(images) == 1 else [])
    digest = normalize_digest(hits[0].get("digest")) if hits else None
    if digest is None:
        raise ValueError(f"the build of {tag} reported no image digest — refusing to deploy a tag")
    return digest


def _kv_arg(pairs: dict) -> str:
    """`K=V,K2=V2` for a gcloud map flag, switching to gcloud's alternate-delimiter form (`^@^K=V@K2=V2`) when
    a key or value holds a comma. A NON-STRING value is JSON-encoded (`physical.cloudrun_live.env_text`: `true`,
    `3`, `["a","b"]`), never Python's `str()` (`True`, `['a', 'b']`) — and the read-back compares through the
    same function, so what is sent is what is held to."""
    from physical.cloudrun_live import env_text  # noqa: PLC0415 — the spec path needs physical
    items = [f"{k}={env_text(v)}" for k, v in pairs.items()]
    if not any("," in item for item in items):
        return ",".join(items)
    for d in _ALT_DELIMS:
        if not any(d in item for item in items):
            return f"^{d}^" + d.join(items)
    raise ValueError("an env value holds every delimiter gcloud can split a map flag on — move it to a secret")


def _secret_ref(entry: dict) -> str:
    return f"{entry['secret']}:{entry.get('version') or 'latest'}"


def spec_deploy_argvs(config: dict, *, service: str, project: str, region: str, sa: str, image: str,
                      live: Optional[dict], no_traffic: bool = False) -> list[list[str]]:
    """The gcloud argv(s) that make the service match the spec (PURE): one `gcloud run deploy`, and a second
    `gcloud run services update` only when a name MOVES between plain env and a secret.

    DESIRED STATE FOR THE MAPS, BY MERGE FLAGS ONLY. `env`, `secrets` and `secret_files` are COMPLETE: the
    spec's entries are set with `--update-env-vars` / `--update-secrets`, and what is LIVE (`live`,
    `cloudrun_live.live_view`) and not in the spec is dropped with `--remove-env-vars` / `--remove-secrets` —
    merge flags alone never delete, so a key removed from a spec would stay live forever. Never
    `--set-env-vars` / `--set-secrets`, which replace the WHOLE map, including the unmanaged non-secret
    `valueFrom` env (mnem-gcp-deploy F1).

    A SCALAR THE SPEC OMITS IS UNMANAGED (the rule): vpc, ingress, scaling, resources and throttling are sent
    only when the spec states them, and an omitted one is left as it is live (and not compared by the
    read-back, `cloudrun_live.diff_spec_live`). So clearing a VPC connector is out of v1: a spec without `vpc`
    leaves the live connector alone.

    A NAME MOVING between env and secret is removed in the first call and set in the second: Cloud Run refuses
    one name as both, and `--remove-env-vars A --update-secrets A=…` in one call is that refusal.

    `no_traffic` (an EXISTING service): every call carries `--no-traffic`, so the revisions these calls create
    serve nothing until the deploy's final `update-traffic --to-latest` — which runs only when every step
    before it succeeded. Between the two halves of a move the service is missing the moved name; that revision
    must never serve. (gcloud refuses `--no-traffic` when CREATING a service, and a new service has no previous
    revision to keep serving, so it is off for a first deploy.)

    `vpc.egress` is sent only WITH `vpc.connector`: the egress setting means nothing without a connector, and
    gcloud refuses `--vpc-egress` alone."""
    live = live or {}
    env = dict(config.get("env") or {})
    secrets = dict(config.get("secrets") or {})
    files = dict(config.get("secret_files") or {})
    # a service's own key and book card are its deploy's to give: no spec sets them, and `live` does not list them, so this
    # deploy leaves them as they are
    from ..service_identity import refuse_own_settings  # noqa: PLC0415 — sibling, light
    refuse_own_settings(env, secrets)
    # a service's own key (Q22) is a `secret_files` entry (a mounted file), never a `secrets` (env) one
    from .service_keys import refuse_service_key_in_env  # noqa: PLC0415 — sibling, light
    refuse_service_key_in_env({k: _secret_ref(v) for k, v in secrets.items()})
    live_env, live_secrets = set(live.get("env") or {}), set(live.get("secrets") or {})
    live_files = set(live.get("secret_files") or {})
    to_secret = live_env & set(secrets)          # plain env live → a secret in the spec
    to_env = live_secrets & set(env)             # a secret live → plain env in the spec
    remove_env = sorted(live_env - set(env))     # includes `to_secret`
    remove_secrets = sorted(live_secrets - set(secrets)) + sorted(live_files - set(files))  # includes `to_env`

    first_env = {k: v for k, v in env.items() if k not in to_env}
    first_secrets = {**{k: _secret_ref(v) for k, v in secrets.items() if k not in to_secret},
                     **{p: _secret_ref(v) for p, v in files.items()}}
    argv = ["gcloud", "run", "deploy", service, "--image", image, "--region", region, "--project", project,
            "--service-account", sa, "--quiet", "--format=json"]
    if no_traffic:
        argv.append("--no-traffic")
    if first_env:
        argv += ["--update-env-vars", _kv_arg(first_env)]
    if remove_env:
        argv += ["--remove-env-vars", ",".join(remove_env)]
    if first_secrets:
        argv += ["--update-secrets", _kv_arg(first_secrets)]
    if remove_secrets:
        argv += ["--remove-secrets", ",".join(remove_secrets)]

    vpc = config.get("vpc") or {}
    if vpc.get("connector"):
        argv += ["--vpc-connector", vpc["connector"]]
        if vpc.get("egress"):
            argv += ["--vpc-egress", vpc["egress"]]
    access = config.get("access") or {}
    scaling = config.get("scaling") or {}
    resources = config.get("resources") or {}
    for flag, value in (("--ingress", access.get("ingress")), ("--min-instances", scaling.get("min")),
                        ("--max-instances", scaling.get("max")), ("--concurrency", scaling.get("concurrency")),
                        ("--cpu", resources.get("cpu")), ("--memory", resources.get("memory"))):
        if value is not None:
            argv += [flag, str(value)]
    if resources.get("timeout_seconds") is not None:
        argv += ["--timeout", f"{resources['timeout_seconds']}s"]
    if resources.get("cpu_throttling") is not None:
        argv += ["--cpu-throttling" if resources["cpu_throttling"] else "--no-cpu-throttling"]

    argvs = [argv]
    second_env = {k: env[k] for k in sorted(to_env)}
    second_secrets = {k: _secret_ref(secrets[k]) for k in sorted(to_secret)}
    if second_env or second_secrets:
        follow = ["gcloud", "run", "services", "update", service, "--region", region, "--project", project,
                  "--quiet", "--format=json"]
        if no_traffic:
            follow.append("--no-traffic")
        if second_env:
            follow += ["--update-env-vars", _kv_arg(second_env)]
        if second_secrets:
            follow += ["--update-secrets", _kv_arg(second_secrets)]
        argvs.append(follow)
    return argvs


def invoker_argv(*, service: str, project: str, region: str, add: bool) -> list[str]:
    """`gcloud run services add-iam-policy-binding|remove-iam-policy-binding` for `allUsers` as
    `roles/run.invoker` (PURE) — the public invoker the spec's `access.public_invoker` asks for."""
    verb = "add-iam-policy-binding" if add else "remove-iam-policy-binding"
    return ["gcloud", "run", "services", verb, service, "--region", region, "--project", project,
            "--member=allUsers", "--role=roles/run.invoker", "--quiet", "--format=json"]


def revision_describe_argv(*, revision: str, project: str, region: str) -> list[str]:
    return ["gcloud", "run", "revisions", "describe", revision, "--region", region, "--project", project,
            "--quiet", "--format=json"]


def iam_policy_argv(*, service: str, project: str, region: str) -> list[str]:
    return ["gcloud", "run", "services", "get-iam-policy", service, "--region", region, "--project", project,
            "--quiet", "--format=json"]


def _json_doc(stdout: Any) -> Optional[dict]:
    """The first JSON object in a probe's STDOUT (or the dict itself), else None — `live_service_facts`'
    reading rule, for the whole document."""
    if isinstance(stdout, dict):
        return stdout
    raw = str(stdout or "")
    start = raw.find("{")
    if start < 0:
        return None
    try:
        doc, _end = json.JSONDecoder().raw_decode(raw, start)
    except ValueError:
        return None
    return doc if isinstance(doc, dict) else None


# What `gcloud run services describe` prints for a service that DOES NOT EXIST (as opposed to one it could
# not read: a permission, auth or network failure). Matched case-insensitively on the read's stderr/stdout.
_NOT_FOUND_MARKERS = ("not_found", "cannot find service", "could not be found")


def _is_not_found(err: Any, out: Any) -> bool:
    text = f"{err or ''} {out or ''}".lower()
    return any(m in text for m in _NOT_FOUND_MARKERS)


def read_live_service(probe: Callable[[list[str]], Any], *, service: str, project: str,
                      region: str, strict: bool = False) -> tuple:
    """`(service JSON, SERVING revision JSON, IAM policy JSON)` through the read `probe`, each None when it
    could not be read (a service that does not exist answers non-zero: all three None). The revision read is
    the one carrying 100% of traffic (`cloudrun_live.serving_revision`), never simply the latest ready one.

    `strict`: the SERVICE read must be an answer — the service JSON, or a NOT_FOUND (`_NOT_FOUND_MARKERS`),
    which is the only thing read as "no such service". Anything else (a probe that raised, a permission or
    auth failure, a body that is not JSON) RAISES: the deploy decides from this read whether the service is
    new (no `--no-traffic`, nothing live to remove), and an unreadable service must never be taken for a new
    one. The revision and IAM reads stay lenient (each has its own fail-closed rule downstream)."""
    from physical.cloudrun_live import serving_revision  # noqa: PLC0415 — the spec path needs physical

    strict_svc: Optional[dict] = None
    if strict:
        argv = describe_argv(service=service, project=project, region=region)
        try:
            rc, out, err = _probe_answer(probe(argv))
        except Exception as e:  # noqa: BLE001 — named in the refusal
            raise ValueError(f"cannot read Cloud Run service {service!r} in {region!r} before deploying it "
                             f"({type(e).__name__}: {str(e)[:200]}) — refused: an unreadable service is never "
                             f"taken for a new one.") from None
        if rc != 0:
            if _is_not_found(err, out):
                return None, None, None
            raise ValueError(f"cannot read Cloud Run service {service!r} in {region!r} before deploying it "
                             f"(exit {rc}: {str(err or out).strip()[:300]}) — refused: only NOT_FOUND means "
                             f"the service is new; an unreadable service is never taken for a new one.")
        strict_svc = _json_doc(out)
        if strict_svc is None:
            raise ValueError(f"the describe of Cloud Run service {service!r} answered no JSON — refused: an "
                             f"unreadable service is never taken for a new one.")

    def read(argv: list[str]) -> Optional[dict]:
        try:
            rc, out, _err = _probe_answer(probe(argv))
        except Exception:  # noqa: BLE001 — a read that could not run answers nothing
            return None
        return _json_doc(out) if rc == 0 else None

    # STRICT: the service JSON is the strict read's own — never a second describe, whose transient failure
    # would read an existing service as new (no `--no-traffic`, no live removals).
    svc = strict_svc if strict else read(describe_argv(service=service, project=project, region=region))
    if svc is None:
        return None, None, None
    rev_name = serving_revision(svc)
    revision = read(revision_describe_argv(revision=rev_name, project=project, region=region)) \
        if rev_name else None
    iam = read(iam_policy_argv(service=service, project=project, region=region))
    return svc, revision, iam


def live_removals(config: dict, live: Optional[dict]) -> list[str]:
    """The env / secret-env / secret-file names LIVE that the spec does not name — what a deploy of the spec
    removes. A name moving between env and secret is not a removal (it stays, as the other kind)."""
    live = live or {}
    names = set(config.get("env") or {}) | set(config.get("secrets") or {})
    out = sorted((set(live.get("env") or {}) | set(live.get("secrets") or {})) - names)
    out += sorted(set(live.get("secret_files") or {}) - set(config.get("secret_files") or {}))
    return out


def _spec_ref(fleet: Any, spec: dict) -> dict:
    """`{uuid, kuri}` of the spec being applied — the kuri names WHICH version of it (None when unreadable)."""
    kuri_of = getattr(fleet, "spec_kuri", None)
    kuri = None
    if callable(kuri_of):
        try:
            kuri = kuri_of(spec)
        except Exception:  # noqa: BLE001 — the uuid still names the spec; a missing kuri is not a failed deploy
            kuri = None
    out = {"uuid": spec.get("uuid")}
    if kuri:
        out["kuri"] = kuri
    return out


def _asked_by_value(**values: Any) -> set:
    """The request params a DIRECT caller set, judged by value against this function's defaults — the
    fallback when the adapter's exact key set (`asked_params`) is absent. `service_kind="worker"` passed
    explicitly is indistinguishable from the default here; the adapter path sees the key itself."""
    defaults = {"platform": (None, DEFAULT_DEPLOY_PLATFORM), "service_kind": (DEFAULT_SERVICE_KIND,),
                "ingress": (DEFAULT_INGRESS,), "allow_default_service": (False, None)}
    return {k for k, v in values.items()
            if (v not in defaults[k] if k in defaults else v not in (None, "", {}, False))}


def _refuse_spec_path_ask(*, spec: dict, service: str, asked: set, project: Optional[str],
                          region: Optional[str], sa: Optional[str], code_book: Optional[str],
                          code_channel: Optional[int], project_uuid: Optional[str], platform: str,
                          rollback_to: Optional[str] = None, expected_root: Optional[str] = None,
                          expected_source_roots: Optional[Any] = None) -> dict:
    """The spec-path walls on the REQUEST, before anything runs; returns the spec placement. See the section
    header for why each holds.

    A BUILD IS BOUND TO WHAT WAS APPROVED. A codebook spec builds the codebook HEAD as it stands at fulfilment,
    and the head can move between the custodian's approve and the fulfilment — a push in that window would be
    built and deployed unreviewed. So a request that will BUILD (a codebook spec, no `rollback_to`) must carry
    `expected_root`, the `codebook_head.root_kuri` the describe showed at approve; `_build_from_codebook`
    refuses a checkout at any other root. Missing refuses here, before anything runs. An image-pinned spec
    builds nothing, so a root on its request names nothing and refuses.

    `expected_source_roots` (a multi-source spec, service_config 1.3.0) is the extra-source counterpart, under
    THE SAME RULE: the build is bound to the roots the custodian reviewed. A request that will BUILD a spec with
    `build.sources` must carry it — `{product: root}` naming EXACTLY the spec's source products, the values
    `describe_service_target`'s `source_heads` showed at approve. Missing refuses here, before anything runs: a
    source head that moved between approve and fulfilment would otherwise be built and deployed unreviewed. A
    partial pin would leave some sources reviewed and others not, so it refuses; on a spec with no sources it
    names nothing and refuses. (A rollback builds nothing, so it needs no pin — as with `expected_root`.)"""
    if service in SELF_MANAGED_SERVICES:
        raise ValueError(
            f"{service!r} is provisioner-managed and adopted read-only — a spec-path deploy of it would read "
            f"itself back from inside the instance being replaced. Refused; redeploy it through the provisioner.")
    owned = sorted(k for k in asked if k in SPEC_OWNED_PARAMS)
    if owned:
        raise ValueError(
            f"deploy_service params {owned} are owned by {service!r}'s spec — change the spec (a governed "
            f"spec change), not the request. Refused rather than merged or ignored.")
    stray = sorted(k for k in asked if k not in SPEC_PATH_PARAMS)
    if stray:
        raise ValueError(
            f"deploy_service params {stray} cannot be set for {service!r}: it is deployed from its spec, which "
            f"owns its code, role, access and platform. A spec-path request carries only "
            f"{sorted(SPEC_PATH_PARAMS)}.")
    spec_platform = ((spec.get("config") or {}).get("cloud") or {}).get("platform") or "cloud_run"
    if spec_platform != "cloud_run":
        raise ValueError(f"{service!r}'s spec names platform {spec_platform!r} — the spec path deploys Cloud Run "
                         f"only. Refused.")
    placement = spec_placement(spec)
    missing = [k for k, v in placement.items() if not v]
    if missing:
        raise ValueError(f"{service!r}'s spec names no cloud {missing} — a spec deploy takes its placement from "
                         f"the spec alone; complete config.cloud first.")
    for name, given in (("project", project), ("region", region), ("sa", sa)):
        if given and given != placement[name]:
            raise ValueError(
                f"deploy_service {name} {given!r} differs from {service!r}'s spec ({placement[name]!r}) — the "
                f"spec owns the placement. Refused; omit {name}, or ask for the spec's value.")
    config = spec.get("config") or {}
    codebook = config.get("codebook")
    if codebook:
        if code_book and code_book != codebook.get("uuid"):
            raise ValueError(f"deploy_service code_book {code_book!r} is not {service!r}'s spec codebook "
                             f"({codebook.get('uuid')!r}). Refused.")
        if code_channel and int(code_channel) != int(codebook.get("channel") or 0):
            raise ValueError(f"deploy_service code_channel {code_channel!r} is not the spec codebook's channel "
                             f"({codebook.get('channel')!r}). Refused.")
        if project_uuid and codebook.get("project_uuid") and project_uuid != codebook.get("project_uuid"):
            raise ValueError(f"deploy_service project_uuid {project_uuid!r} is not the spec codebook's project "
                             f"({codebook.get('project_uuid')!r}). Refused.")
        if not rollback_to and not str(expected_root or "").strip():
            raise ValueError(
                f"{service!r} builds from codebook {codebook.get('uuid')!r}, and the request carries no "
                f"expected_root — the approval must carry the codebook root the custodian saw "
                f"(describe_service_target's codebook_head.root_kuri), or the build would take whatever the "
                f"head is at fulfilment, reviewed or not. Refused; review the target in the console and Approve again "
                f"(approving a failed deploy records the root you reviewed), or file a new deploy request.")
        sources = (config.get("build") or {}).get("sources") or {}
        if sources and not rollback_to and expected_source_roots is None:
            raise ValueError(
                f"{service!r} builds from codebook {codebook.get('uuid')!r} WITH extra source codebook(s) "
                f"{sorted(sources)}, and the request carries no expected_source_roots — the approval must carry "
                f"the root of every source the custodian saw (describe_service_target's source_heads, as "
                f"{{product: root_kuri}}), or the build would take whatever each source head is at fulfilment, "
                f"reviewed or not. Refused; review the target in the console and Approve again with the source "
                f"roots, or file a new deploy request.")
        if expected_source_roots is not None:
            if not sources:
                raise ValueError(f"{service!r}'s spec builds from one codebook (no build.sources) — a request for "
                                 f"it names no expected_source_roots. Refused.")
            if not (isinstance(expected_source_roots, dict)
                    and all(isinstance(v, str) and v.strip() for v in expected_source_roots.values())):
                raise ValueError("expected_source_roots must be {product: root kuri} — refused.")
            if set(expected_source_roots) != set(sources):
                raise ValueError(
                    f"expected_source_roots names {sorted(expected_source_roots)}, but {service!r}'s spec builds "
                    f"with sources {sorted(sources)} — a pin names every source or none. Refused.")
    elif code_book:
        raise ValueError(f"{service!r}'s spec is image-pinned (no codebook) — a request for it names no "
                         f"code_book. Refused.")
    elif expected_source_roots is not None:
        raise ValueError(f"{service!r}'s spec is image-pinned (no codebook) — it builds nothing, so a request "
                         f"for it names no expected_source_roots. Refused.")
    elif expected_root:
        raise ValueError(f"{service!r}'s spec is image-pinned (no codebook) — it builds nothing, so a request "
                         f"for it names no expected_root. Refused.")
    return placement


def build_env(*, service: str, version: Optional[str], commit: Optional[str]) -> dict:
    """The `MNEM_BUILD_*` env a spec-path deploy sets (PURE). `commit` is the codebook root the image was built from
    (or the pinned image ref): what a reader can check the build against. Empty values are left out."""
    out = {"MNEM_BUILD_SERVICE": service, "MNEM_BUILD_VERSION": version, "MNEM_BUILD_COMMIT": commit}
    return {k: v for k, v in out.items() if v}


def with_build_env(config: dict, env: dict) -> dict:
    """`config` with the deployer's build env merged OVER its `env` (a copy; `config` is not changed), and every
    other `MNEM_BUILD_*` name the spec carries dropped: those names are the deployer's alone."""
    spec_env = {k: v for k, v in (config.get("env") or {}).items() if not k.startswith(BUILD_ENV_PREFIX)}
    merged = {**spec_env, **env}
    return {**config, "env": merged} if merged or "env" in config else dict(config)


def _not_build_env(line: str) -> bool:
    """False for a describe line about a deployer-owned build env name (never spec drift)."""
    return not str(line).startswith(f"env {BUILD_ENV_PREFIX}")


def _read_version(dep_dir: str) -> Optional[str]:
    """The `version` in a checkout's VERSION.json, or None (absent, unreadable, or no version in it)."""
    try:
        with open(os.path.join(dep_dir, VERSION_FILE), encoding="utf-8") as f:
            return (json.load(f) or {}).get("version") or None
    except (OSError, ValueError, AttributeError):
        return None


def resolve_build_sources(spec: dict, *, fleet: Any, service: str) -> dict:
    """Every EXTRA source a multi-source spec names (`config.build.sources`, service_config 1.3.0), resolved to
    its codebook through the deployment's `code` block: `{product: {"uuid", "channel", "subdir"}}`. PURE apart
    from the one `fleet.code_block()` read, and it runs BEFORE anything is cloned or built — a product the code
    block does not carry refuses here, with nothing on disk and nothing submitted. A spec with no `sources`
    resolves to `{}` without reading anything (the single-source build, unchanged).

    The code block is the ONE place a product's codebook is resolved from (`content.code_channels`); the spec
    stores the product, never coordinates, so moving a product's codebook is one deployment_config re-file. A
    fleet without the `code_block` seam cannot resolve any source, and refuses. A source naming the spec's OWN
    codebook refuses too: one tree cannot be both the build context and a tree placed inside it."""
    config = spec.get("config") or {}
    build = config.get("build") or {}
    sources = build.get("sources")
    if not sources:
        return {}
    from physical.service_config import build_sources_refusal  # noqa: PLC0415 — the spec's own wall
    refusal = build_sources_refusal(sources, context=build.get("context") or ".")
    if refusal is not None:
        raise ValueError(f"{service!r}'s spec: {refusal}. Refused; nothing was built.")
    reader = getattr(fleet, "code_block", None)
    if not callable(reader):
        raise ValueError(f"{service!r} builds from {len(sources)} extra source codebook(s) {sorted(sources)}, but "
                         f"no deployment `code` block can be read here — a source is resolved through it. "
                         f"Refused; nothing was built.")
    code = reader() or {}
    missing = sorted(p for p in sources if p not in code)
    if missing:
        raise ValueError(
            f"{service!r}'s spec builds with source product(s) {missing}, which the deployment_config `code` "
            f"block does not carry (it has {sorted(code)}) — a source codebook is resolved through the code "
            f"block alone. Refused; nothing was cloned or built. File the product's codebook coordinates in the "
            f"deployment_config first.")
    primary = (config.get("codebook") or {}).get("uuid")
    primary_id = _uuid_or_none(primary)
    out: dict = {}
    seen: dict = {}
    for product in sorted(sources):
        book = (code[product] or {}).get("codebook") or {}
        book_id = _uuid_or_none(book.get("uuid"))
        if book_id is None or not isinstance(book.get("channel"), int) or isinstance(book.get("channel"), bool):
            raise ValueError(f"the deployment_config `code` block's {product!r} entry names no codebook "
                             f"{{uuid, channel}}. Refused; nothing was built.")
        # Compared as UUIDs, never as strings: the code block is canonicalised, the spec's uuid need not be.
        if book_id == primary_id or (primary_id is None and str(book.get("uuid")) == str(primary)):
            raise ValueError(f"{service!r}'s source {product!r} resolves to the spec's own codebook {primary!r} — "
                             f"a tree cannot be placed inside itself. Refused.")
        if book_id in seen:
            raise ValueError(f"{service!r}'s sources {seen[book_id]!r} and {product!r} resolve to the SAME codebook "
                             f"{book.get('uuid')!r} — one tree, two places is a spec mistake. Refused.")
        seen[book_id] = product
        out[product] = {"uuid": book["uuid"], "channel": int(book["channel"]), "subdir": sources[product]}
    return out


def _uuid_or_none(value: Any) -> Any:
    """`uuid.UUID(value)`, or None when it is not one — the comparable form of a codebook uuid."""
    from uuid import UUID  # noqa: PLC0415 — trivial, local like the other helpers
    try:
        return UUID(str(value)) if value else None
    except (ValueError, TypeError, AttributeError):
        return None


def _place_source(*, dep_dir: str, subdir: str, src_dir: str, product: str) -> str:
    """Copy a source checkout (`src_dir`) into the primary checkout at `subdir`, and return the target path.

    The primary tree must not already hold anything at `subdir` (a stub, a submodule pointer, a file): placing
    over it would silently merge two trees, so it refuses. The target's parent must resolve INSIDE the primary
    checkout — a symlinked `vendor/` in the primary tree pointing elsewhere would otherwise carry the copy out of
    the build context. Symlinks inside the source tree are copied AS symlinks, never followed or dropped."""
    import shutil  # noqa: PLC0415 — trivial, local like the other helpers
    root = os.path.realpath(dep_dir)
    target = os.path.join(dep_dir, *subdir.split("/"))
    if os.path.lexists(target):
        raise ValueError(f"the primary checkout already holds {subdir!r} — source {product!r} would be merged "
                         f"over it. Refused; nothing was built.")
    parent = os.path.dirname(target)
    probe = parent
    while not os.path.lexists(probe):          # the deepest existing ancestor decides where the copy lands
        probe = os.path.dirname(probe)
    if not os.path.isdir(probe):
        rel = os.path.relpath(probe, dep_dir)
        raise ValueError(f"the primary checkout holds a FILE at {rel!r}, where source {product!r}'s subdir "
                         f"{subdir!r} needs a directory. Refused; nothing was built.")
    real = os.path.realpath(probe)
    if real != root and not real.startswith(root + os.sep):
        raise ValueError(f"source {product!r}'s subdir {subdir!r} resolves outside the primary checkout (a "
                         f"symlinked ancestor) — refused; nothing was built.")
    os.makedirs(parent, exist_ok=True)
    shutil.copytree(src_dir, target, symlinks=True)
    return target


def _build_from_codebook(*, runner: Callable[[list[str]], Any], kilai: Any, spec: dict, service: str,
                         project: str, region: str, expected_root: Optional[str] = None,
                         fleet: Any = None, expected_source_roots: Optional[dict] = None,
                         home: Optional[BuildHome] = None) -> dict:
    """Clone the spec's codebook HEAD (the `fork_codebook`/kilai seam — kilai stays the only way a codebook
    reaches disk), write the generated Cloud Build config beside the checkout, submit it through `runner`, and
    return `{digest, image, tag, root_kuri, version, release, config, argv}`. v1 builds the head only: building
    an older release needs a checkout at a given root, which kilai does not offer (S2).

    The checkout's root must be `expected_root` — the root the custodian approved. A head that moved since
    refuses BEFORE anything is built (`_refuse_spec_path_ask` already refused a build request with no root).
    The generated Cloud Build config is a temp file beside the checkout and is removed once the build answers.

    A MULTI-SOURCE spec (service_config 1.3.0 `build.sources {product: subdir}`, mnem-cloud fix (o) D2): every
    source product is resolved through the deployment `code` block (`resolve_build_sources`) BEFORE anything is
    cloned, so a product the block does not carry refuses with nothing on disk. Each source codebook's HEAD is
    then cloned through the same kilai seam, and every clone is checked before ANY build is submitted; each
    tree is copied into the primary checkout at its subdir (`_place_source`). Every source's root is stamped on
    the image (`mnem.source.<product>.root`/`.version`) and returned as `release_sources {product: release}`
    for the observed record.

    HOW A SOURCE ROOT IS PINNED. `expected_source_roots {product: root}` is the extra-source counterpart of
    `expected_root`, and REQUIRED like it: a request that builds a multi-source spec must name every source's
    approved root (`_refuse_spec_path_ask`, the values `describe_service_target.source_heads` showed), and a
    source head at any other root refuses after its clone and before anything is placed or built, exactly like
    the primary. Re-checked here (a source with no pin refuses) so no caller of this body can build an
    unreviewed source. Every source root is ALSO recorded: image labels, the audit, and `release_sources`."""
    import tempfile  # noqa: PLC0415
    config = spec.get("config") or {}
    codebook, build = config.get("codebook") or {}, config.get("build") or {}
    book, channel = codebook.get("uuid"), codebook.get("channel")
    if kilai is None:
        raise ValueError(f"{service!r} builds from codebook {book!r} but no kilai clone seam is wired — "
                         f"without it the codebook cannot reach disk. Refused.")
    # EVERY SOURCE RESOLVES BEFORE ANYTHING IS CLONED — a product off the code block costs no clone.
    sources = resolve_build_sources(spec, fleet=fleet, service=service)
    checkout = fork_codebook(kilai=kilai, origin_book=book, origin_channel=int(channel),
                             as_name=f"deploy-{service}-{str(book)[:8]}")
    dep_dir, root_kuri = checkout.get("dep_dir"), checkout.get("root_kuri")
    if not dep_dir or build_context_is_empty(dep_dir):
        raise ValueError(f"codebook {book!r} (channel {channel}) checked out to an EMPTY build context — "
                         f"refusing to build nothing.")
    if not root_kuri:
        raise ValueError(f"codebook {book!r} checked out with no root kuri — the image could not say which "
                         f"release it is. Refused.")
    if not expected_root or str(root_kuri) != str(expected_root).strip():
        raise ValueError(
            f"codebook {book!r} (channel {channel}) is at root {root_kuri!r}, but the custodian approved a build "
            f"of {expected_root!r} — the head moved after the approval, and what it holds now was never "
            f"reviewed. Refused; nothing was built or deployed. Review the new head in the console and Approve "
            f"again (approving a failed deploy records the root you reviewed), or file a new deploy request.")
    context, dockerfile = build.get("context"), build.get("dockerfile")
    for what, rel, check in (("context", context, os.path.isdir),
                             ("dockerfile", os.path.join(context or "", dockerfile or ""), os.path.isfile)):
        if not rel or os.path.isabs(rel) or ".." in rel.split("/") or not check(os.path.join(dep_dir, rel)):
            raise ValueError(f"the spec's build {what} {rel!r} is not in codebook {book!r}'s head "
                             f"(build.dockerfile is relative to build.context). Refused.")
    version = _read_version(dep_dir)
    # THE EXTRA SOURCES: clone every one, check every one, THEN place — all before the build is submitted.
    pinned = dict(expected_source_roots or {})
    checked: dict = {}
    for product, src in sources.items():
        got = fork_codebook(kilai=kilai, origin_book=src["uuid"], origin_channel=src["channel"],
                            as_name=f"deploy-{service}-src-{product}-{str(src['uuid'])[:8]}")
        src_dir, src_root = got.get("dep_dir"), got.get("root_kuri")
        if not src_dir or build_context_is_empty(src_dir):
            raise ValueError(f"source {product!r} (codebook {src['uuid']!r}, channel {src['channel']}) checked "
                             f"out EMPTY — refusing to build without it. Nothing was built.")
        if not src_root:
            raise ValueError(f"source {product!r} (codebook {src['uuid']!r}) checked out with no root kuri — the "
                             f"image could not say which tree it holds. Refused; nothing was built.")
        if product not in pinned:
            raise ValueError(
                f"source {product!r} (codebook {src['uuid']!r}) has no approved root (expected_source_roots) — "
                f"a build is bound to the roots the custodian reviewed. Refused; nothing was built.")
        if str(src_root) != str(pinned[product]).strip():
            raise ValueError(
                f"source {product!r} (codebook {src['uuid']!r}, channel {src['channel']}) is at root "
                f"{src_root!r}, but the custodian approved {pinned[product]!r} — the source head moved after "
                f"the approval. Refused; nothing was built or deployed. Review the target again and Approve.")
        if os.path.realpath(src_dir) == os.path.realpath(dep_dir):
            raise ValueError(f"source {product!r} checked out INTO the primary checkout — refused.")
        checked[product] = {"book_uuid": src["uuid"], "channel": src["channel"], "subdir": src["subdir"],
                            "dep_dir": src_dir, "root_kuri": src_root, "version": _read_version(src_dir),
                            "pinned": product in pinned}
    for product, src in checked.items():
        _place_source(dep_dir=dep_dir, subdir=src["subdir"], src_dir=src["dep_dir"], product=product)
    release_sources = {p: release_of(s["root_kuri"], s["version"]) for p, s in checked.items()}
    repo = home.repo if home else BUILD_REPO
    tag = build_tag(region=region, project=project, service=service, root_kuri=root_kuri, repo=repo)
    # Without a build home (see BuildHome) the build runs as the project's default Cloud Build account. The spec's
    # `cloud.service_account` is no answer to that: it is the RUNTIME identity, and must not gain a build's rights.
    cfg = build_config(context=context, dockerfile=dockerfile, tag=tag, root_kuri=root_kuri, version=version,
                       service_account=f"projects/{project}/serviceAccounts/{home.account}" if home else None,
                       sources={p: {"root_kuri": s["root_kuri"], "version": s["version"]}
                                for p, s in checked.items()})
    if home:
        cfg["timeout"] = HOME_BUILD_TIMEOUT
    scratch = os.path.dirname(os.path.abspath(dep_dir)) or None
    fd, cfg_path = tempfile.mkstemp(prefix=f"cloudbuild-{service}-", suffix=".json", dir=scratch)
    ignore_path = None
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=1)
        if checked:
            # An EMPTY ignore file OUTSIDE the context: the primary's own .gitignore must never filter a placed
            # source tree out of the upload (`build_submit_argv`).
            ifd, ignore_path = tempfile.mkstemp(prefix=f"gcloudignore-{service}-", dir=scratch)
            os.close(ifd)
        argv = build_submit_argv(source_dir=dep_dir, config_path=cfg_path, project=project,
                                 ignore_file=ignore_path, staging=home.staging if home else None)
        digest = digest_from_build(runner(argv), tag)
    finally:
        for path in (cfg_path, ignore_path):
            if path:
                try:
                    os.unlink(path)
                except OSError:
                    pass
    image = f"{build_image_repo(region=region, project=project, service=service, repo=repo)}@{digest}"
    out = {"digest": digest, "image": image, "tag": tag, "root_kuri": root_kuri, "version": version,
           "release": release_of(root_kuri, version), "config": cfg, "argv": argv}
    if checked:
        out["sources"] = {p: {k: v for k, v in s.items() if k != "dep_dir"} for p, s in checked.items()}
        out["release_sources"] = release_sources
        out["source_roots_pinned"] = all(s["pinned"] for s in checked.values())
    return out


def _deploy_from_spec(*, spec: dict, runner: Callable[[list[str]], Any], fleet: Any,
                      probe: Optional[Callable[[list[str]], Any]], kilai: Any,
                      kilai_factory: Optional[Callable[[], Any]], service: str, asked: set,
                      project: Optional[str], region: str, sa: Optional[str], platform: str,
                      code_book: Optional[str], code_channel: Optional[int], project_uuid: Optional[str],
                      rollback_to: Optional[str], expected_root: Optional[str],
                      allowed_regions: Optional[tuple],
                      allowed_service_accounts: Optional[tuple], owner: Optional[str], request: Optional[str],
                      state_book: Optional[str], secrets_ref: Optional[str], commissioned_by: Optional[str],
                      committed_at: Optional[str],
                      deliver_deployment: Optional[Callable[[dict], Any]],
                      expected_source_roots: Optional[dict] = None,
                      build_home: Optional[BuildHome] = None, identity: Any = None) -> dict:
    """Apply `spec` to Cloud Run and file the observed record, as ONE commission (S2 steps 1–5).

    Returns the audit with `status` `done` (the read-back matches the spec both ways) or `failed` (it does
    not: `drift` names each difference). The observed record is filed EITHER WAY — it is the truth about what
    is live — with `deploy_state` `verified` or `drift`; a drift is never reported as `done`."""
    from physical.cloudrun_live import (DEFAULT_LIVE_INGRESS, LiveServiceError,  # noqa: PLC0415
                                        diff_spec_live, ingress_tier, live_ingress, live_view,
                                        observed_from_live, traffic_problems)
    placement = _refuse_spec_path_ask(spec=spec, service=service, asked=asked, project=project, region=region,
                                      sa=sa, code_book=code_book, code_channel=code_channel,
                                      project_uuid=project_uuid, platform=platform, rollback_to=rollback_to,
                                      expected_root=expected_root, expected_source_roots=expected_source_roots)
    project, region, sa = placement["project"], placement["region"], placement["sa"]
    config = dict(spec.get("config") or {})
    codebook = config.get("codebook") or None
    if codebook and not rollback_to:
        # A multi-source build's products resolve through the code block HERE, before the live reads, the
        # clone or the build: a product the block does not carry refuses with nothing touched.
        resolve_build_sources(spec, fleet=fleet, service=service)
    if codebook:
        project_uuid = codebook.get("project_uuid") or project_uuid
        code_book, code_channel = codebook.get("uuid"), int(codebook.get("channel"))
    else:
        code_book = code_channel = None
    service_kind = spec.get("service_kind")
    # A spec that omits `access.ingress` leaves it UNMANAGED (`spec_deploy_argvs`): the record's tier then comes
    # from the LIVE ingress after the deploy (`_provision`), never from a guess. `all` here only feeds the
    # vocabulary check below, which every tier passes.
    spec_ingress = (config.get("access") or {}).get("ingress")
    tier = ingress_tier(spec_ingress or "all")
    # The record's vocabularies and placement segment, BEFORE anything runs (the params path's #498 lesson).
    _refuse_unfileable_record(service_kind=service_kind, ingress=tier, platform="cloud_run", ae_env=None)
    if code_book and project_uuid:
        from physical.inventory import _deployment_path  # noqa: PLC0415 — validation only, lazy
        _deployment_path(project_uuid, code_book, service)
    _refuse_unlisted_placement(region=region, sa=sa, allowed_regions=allowed_regions,
                               allowed_service_accounts=allowed_service_accounts)
    _refuse_placement_conflicts(fleet=fleet, probe=probe, service=service, project=project,
                                project_uuid=project_uuid, region=region, sa=sa)
    held = identity.held(service, region, code_book, project) if identity is not None else None
    if held is not None:
        state_book = held[1]
    if probe is None:
        raise ValueError(f"deploying {service!r} from its spec needs the live read probe — desired state removes "
                         f"what is live and not in the spec, which cannot be known blind. Refused.")

    find = getattr(fleet, "find", None)
    observed = find(service=service, platform="cloud_run", project=project,
                    project_uuid=project_uuid) if callable(find) else None
    if observed and observed.get("status") == "retired":
        observed = None
    # `previous_digests` holds the full `repo@sha256:…` ref each previous image ran as — a rollback must
    # redeploy exactly that image, and the repo is not derivable from a digest (an image adopted from the
    # release registry and one built into `cloud-run-source-deploy` live in different repos).
    old_previous = [str(x) for x in (observed or {}).get("previous_digests") or [] if x]

    # ROLLBACK refuses before anything runs: only an image this service has served (and recorded) may return.
    rollback = None
    if rollback_to:
        rollback = _rollback_ref(service, str(rollback_to), old_previous)

    svc_before, rev_before, iam_before = read_live_service(probe, service=service, project=project,
                                                           region=region, strict=True)
    live_before = live_view(svc_before) if svc_before is not None else None
    ref_before = (observed_from_live(svc_before, revision=rev_before).get("image")
                  if svc_before is not None else None)
    if ref_before is None and normalize_digest((observed or {}).get("image")):
        ref_before = observed["image"]
    pinned_before = [p for p in (traffic_problems(svc_before) if svc_before is not None else [])
                     if p.startswith(("traffic pinned", "traffic split"))]

    build = None
    if rollback:
        image, release = rollback, f"rollback:{rollback}"
    elif config.get("image"):
        image = release = config["image"]
    else:
        build = _build_from_codebook(runner=runner, kilai=kilai if kilai is not None else
                                     (kilai_factory() if kilai_factory is not None else None),
                                     spec=spec, service=service, project=project, region=region,
                                     expected_root=expected_root, fleet=fleet,
                                     expected_source_roots=expected_source_roots, home=build_home)
        image, release = build["image"], build["release"]
    digest = normalize_digest(image)
    # What build this revision runs (S2): set as env, so /version answers it. One merged config feeds both the
    # deploy argv and the read-back below, so the read-back holds the revision to the same values. A rollback sets
    # none (and drops a previous revision's), since the deployer cannot say what that digest was built from.
    if not rollback:
        config = with_build_env(config, build_env(
            service=service, version=(build or {}).get("version"),
            commit=(build or {}).get("root_kuri") or config.get("image")))
    else:
        config = with_build_env(config, {})

    # An EXISTING service's new revisions take no traffic until every step has succeeded (see `_provision`).
    argvs = spec_deploy_argvs(config, service=service, project=project, region=region, sa=sa, image=image,
                              live=live_before, no_traffic=svc_before is not None)
    invoker = (config.get("access") or {}).get("public_invoker")
    from physical.cloudrun_live import public_invoker as _public  # noqa: PLC0415
    audit: dict = {"path": PATH_SPEC, "service": service, "platform": "cloud_run", "project": project,
                   "region": region, "service_account": sa, "image": image, "image_digest": digest,
                   "release": release, "release_sources": (build or {}).get("release_sources"),
                   "build": build, "rollback_to": rollback,
                   "removed": live_removals(config, live_before), "pinned_before": pinned_before}

    def _provision() -> dict:
        # The FIRST deploy failing raises: nothing changed, nothing is filed. Once it has run the service HAS
        # changed, so a later step failing (the env<->secret follow-up, the invoker, the traffic move) is not
        # allowed to abort the filing — it becomes a drift line, and the read-back says what is live.
        # TRAFFIC MOVES LAST AND ONLY ON A CLEAN RUN. On an existing service every revision-creating call
        # carried `--no-traffic`, so the previous revision is still serving; a failed step (a move's second
        # half, the invoker) leaves it serving rather than routing users to a half-applied revision.
        result = runner(argvs[0]) or {}
        issued: list = [argvs[0]]
        failed_steps: list = []
        step_failed = False
        if invoker is not None and svc_before is not None and iam_before is None:
            # FAILS CLOSED: with a live service's policy unread the deploy cannot know whether to remove a
            # binding, so the result is never `verified` on the invoker's account. (A FRESH service has no
            # policy to read and no binding to remove.)
            failed_steps.append("public invoker unknown before the deploy: IAM policy unreadable")
        # Before traffic: the move's second half, and an invoker REMOVAL (narrowing who can call is safe
        # whichever revision serves). An invoker ADDITION waits until traffic has moved: added first, a step
        # failing after it would leave the OLD revision public, which no spec asked for.
        follow_ups = list(argvs[1:])
        invoker_act = None
        if invoker is False and _public(iam_before):
            follow_ups.append(invoker_argv(service=service, project=project, region=region, add=False))
        for argv in follow_ups:
            issued.append(argv)
            try:
                runner(argv)
            except Exception as e:  # noqa: BLE001 — recorded as drift; the record is still filed
                step_failed = True
                failed_steps.append(f"`{' '.join(argv[1:4])}` failed ({type(e).__name__}: {str(e)[:200]})")
                continue
            if argv[1:4] == ["run", "services", "remove-iam-policy-binding"]:
                invoker_act = "removed"     # only once the removal RAN — a failed one never reads as done
        # ALL traffic to the new revision, EXPLICITLY: a deploy onto a pinned service creates a revision that
        # serves nothing (mummai's hands, 2026-11-14). `--to-latest`, never `--to-revisions=<rev>=100`, which is
        # itself a pin (`cloudrun_live.traffic_problems` flags any named one).
        traffic = traffic_argv(service=service, project=project, region=region, resume=True)
        if step_failed:
            failed_steps.append(
                "traffic NOT moved to the new revision: an earlier step failed, so the previous revision keeps "
                "serving" if svc_before is not None else
                "traffic NOT routed to latest: an earlier step failed (a new service: its first revision serves)")
        else:
            issued.append(traffic)
            try:
                runner(traffic)
            except Exception as e:  # noqa: BLE001 — recorded as drift; the record is still filed
                step_failed = True
                failed_steps.append(f"`{' '.join(traffic[1:4])}` failed ({type(e).__name__}: {str(e)[:200]})")
        if invoker is True:
            add = invoker_argv(service=service, project=project, region=region, add=True)
            if step_failed:
                failed_steps.append("public invoker NOT added: an earlier step failed, and the revision serving "
                                    "now is not the one the spec makes public")
            else:
                issued.append(add)
                try:
                    runner(add)
                    invoker_act = "added"
                except Exception as e:  # noqa: BLE001 — recorded as drift; the record is still filed
                    failed_steps.append(f"`{' '.join(add[1:4])}` failed ({type(e).__name__}: {str(e)[:200]})")

        svc, rev, iam = read_live_service(probe, service=service, project=project, region=region)
        status = (result.get("status") or {}) if isinstance(result, dict) else {}
        out: dict = {"provider_ref": service, "endpoint": status.get("url") or None}
        if not spec_ingress:
            # UNMANAGED ingress: the record carries the tier of what is live. Read back after the deploy; if
            # that read failed, what was live before (a deploy that does not send `--ingress` keeps it), and
            # for a fresh service Cloud Run's own default (`all`).
            seen_ingress = (live_ingress(svc) if svc is not None else
                            (live_before or {}).get("access", {}).get("ingress") or DEFAULT_LIVE_INGRESS)
            try:
                out["ingress"] = ingress_tier(seen_ingress)
            except LiveServiceError as e:
                failed_steps.append(str(e))
                out["ingress"] = "private"      # an unmapped live value is filed at the narrowest tier
        if svc is None:
            drift = [*failed_steps, "the live service could not be read back after the deploy"]
        else:
            # The spec's own image (if any) is replaced by what was DEPLOYED, so one rule holds the serving
            # revision to the digest this deploy shipped — a build, the pinned image, or a rollback.
            drift = [*failed_steps,
                     *diff_spec_live({**config, "image": image}, svc, iam_policy=iam,
                                     revision=rev)]
            seen = observed_from_live(svc, revision=rev)
            seen["service"] = service
            out.update({k: v for k, v in seen.items() if k != "endpoint"})
            out["endpoint"] = seen.get("endpoint") or out["endpoint"]
        if held is not None:                # the record goes on naming the service's own key
            out["secrets_ref"] = identity.ref(service, held[0])
        out["deploy_state"] = "drift" if drift else "verified"
        if drift:
            out["drift"] = drift
        audit.update({"argvs": issued, "argv": issued[0], "invoker": invoker_act,
                      "url": out.get("endpoint") or "", "revision": out.get("revision") or "",
                      "traffic": out.get("traffic"), "deploy_state": out["deploy_state"], "drift": drift})
        return out

    previous = [r for r in [ref_before, *old_previous] if r and normalize_digest(r) != digest]
    previous = list(dict.fromkeys(previous))[:MAX_PREVIOUS_DIGESTS]
    fields: dict = {"service_kind": service_kind, "ingress": tier if spec_ingress else None,
                    "platform": "cloud_run",
                    "project": project, "region": region, "service_account": sa, "service": service,
                    "project_uuid": project_uuid, "code_book": code_book, "code_channel": code_channel,
                    "owner": owner, "request": request, "state_book": state_book, "secrets_ref": secrets_ref,
                    "commissioned_by": commissioned_by, "release": release,
                    "release_sources": (build or {}).get("release_sources"), "spec": _spec_ref(fleet, spec),
                    "previous_digests": previous, "image": image}
    record = fleet.commission(provision=_provision, provider_ref=service, committed_at=committed_at,
                              **{k: v for k, v in fields.items() if v is not None})
    audit["record"] = record
    audit["record_uuid"] = (record or {}).get("uuid")
    audit["project_uuid"] = (record or {}).get("project_uuid")
    audit["status"] = "done" if audit.get("deploy_state") == "verified" else "failed"
    if audit["status"] == "failed":
        audit["reason"] = (f"{service!r} was deployed and its record filed with deploy_state drift — the live "
                           f"service does not match its spec: " + "; ".join(audit.get("drift") or []))

    # THE OPERATOR'S COPY MOVES WITH THE LEDGER'S. When this service's record sat at the UNNAMED placement of
    # this (project, codebook) — filed before it had a spec — the ledger has just moved it to the named one, so
    # the operator's unnamed delivery leaf is this service's stale copy and the deliverer retires it. Only this
    # path knows that (the leaf itself is sealed to the operator), so it says so on the copy it hands over;
    # `deployment_payload` never forwards the marker. The decision is NOT "did this deploy move the record"
    # alone: if the delivery of the moving deploy failed, the stale leaf is still there and the next deploy
    # (whose observed record is already named) must retire it — so it is "may an unnamed delivery still
    # exist with no ledger record behind it" (`_unnamed_delivery_may_be_stale`).
    marker = bool(record and code_book and project_uuid
                  and _unnamed_delivery_may_be_stale(fleet, observed=observed, service=service,
                                                     code_book=code_book, project_uuid=project_uuid))
    delivered = False
    if deliver_deployment is not None and record:
        try:
            delivered = bool(deliver_deployment({**record, SUPERSEDES_UNNAMED_DELIVERY: True} if marker
                                                else record))
        except Exception:  # noqa: BLE001 — a deploy that happened is never unwound by a delivery that did not
            delivered = False
    audit["delivered"] = delivered
    if not delivered:
        audit["delivery_note"] = (
            "the service is deployed and its record is filed, but the OPERATOR HAS NOT BEEN TOLD — deliver it to "
            "their principal book by hand.")
    return audit


# ---- registry wiring (dispatch adapters) -------------------------------------------------
# `dispatch(kind, chain, signer, params)` routes here. Each adapter builds the LIVE seam(s) from env
# (the one place substrate/subprocess/the archivist toolchain is touched) and delegates to the pure
# body. Unit tests bypass dispatch and call the pure functions directly with fakes; the dispatch test
# monkeypatches the `live_*` factory so no gcloud is shelled.


def _deploy_cfg(ctx: Any) -> "DeployConfig":
    """The `DeployConfig` for this run: the caller's `ctx.config` if it IS a `DeployConfig` (carrying the
    resolved `cf_token` — the library never resolves a secret), else built from the non-secret env
    (`DeployConfig.from_env`, which reads zone id / rpc / inventory coords but never a token)."""
    cfg = getattr(ctx, "config", None)
    return cfg if isinstance(cfg, DeployConfig) else DeployConfig.from_env()


@tool("fork_codebook")
def _fork_codebook_tool(ctx: Any, **params: Any) -> dict:
    return fork_codebook(kilai=live_kilai(_deploy_cfg(ctx), ctx.signer), **params)


#: what `progress` is told, in this order. A service with no key of its own has neither `data_book` nor `access`
DEPLOY_PARTS = ("data_book", "build", "deploy", "record", "access")


@tool("deploy_service")
def _deploy_service_tool(ctx: Any, **params: Any) -> dict:
    cfg = _deploy_cfg(ctx)
    # BUILT ONLY WHEN THE ASK NEEDS IT. `live_kilai` RAISES (501) when the archivist toolchain is not
    # importable — that is its documented contract, "a bare toolbox env does not have it" — so injecting it
    # unconditionally turned every Cloud Run deploy in such an env into a NotImplementedError. The fork is
    # reached only by an ask that names a `code_book` and no source, so that is exactly when it is resolved.
    needs_fork = (bool(params.get("code_book")) and not params.get("dep_dir")
                  and not params.get("image_or_source") and not params.get("rollback_to"))
    # `live_fleet` IS resolved unconditionally, and that is the opposite call from `live_kilai` for the
    # opposite reason: kilai is needed by SOME asks, the record is needed by EVERY deploy. Resolving it here
    # — before `deploy_service` shells anything — is what turns "no inventory configured" into a clean 501
    # on an untouched cloud, instead of a deployed-but-unfiled service reported as a success.
    # The delivery seam is read OFF THE CTX rather than injected by a `_with_*` helper: those are
    # signature-gated and deliberately refuse a `**params` adapter, which this tool is. The wrapper running
    # this image builds it beside its three siblings (`ctx.deliver` / `deliver_response` / `deliver_discovery`);
    # absent, it is None and the deploy still happens and reports `delivered: false`.
    # The placement probe (`gcloud run services describe`) reads the LIVE service's runtime account so a
    # redeploy cannot silently switch it — `live_probe_runner` (rc, stdout, stderr KEPT APART) so the JSON is
    # parsed from stdout alone; a non-zero exit is returned, not raised, for `describe_service_target`'s
    # reason. The allowlists are the hand's own copy (DeployConfig), never anything the ask carries.
    # `kilai_factory` is the SPEC path's lazy clone seam: a spec-path request may name its codebook only in the
    # spec, and a rollback or an image-pinned spec clones nothing — so the 501-raising `live_kilai` is built
    # only when a build actually needs it.
    stray = [k for k in ("allowed_regions", "allowed_service_accounts", "probe", "kilai_factory",
                         "asked_params", "system_state", "build_home", "reserved_services", "identity", "progress") if k in params]
    if stray:
        raise ValueError(f"deploy_service params {stray} are the hand's own configuration, never an ask's")
    fleet = live_fleet(cfg, ctx)
    return deploy_service(runner=live_runner(cfg), fleet=fleet,
                          # each part as it begins, for a host that passes it on (`ctx.progress`)
                          progress=getattr(ctx, "progress", None) or (lambda part: None),
                          kilai=live_kilai(cfg, ctx.signer) if needs_fork else None,
                          kilai_factory=lambda: live_kilai(cfg, ctx.signer),
                          # the EXACT keys the ask carried, for the spec path's allowlist
                          asked_params=frozenset(params),
                          probe=live_probe_runner(),
                          allowed_regions=cfg.deploy_regions or None,
                          allowed_service_accounts=cfg.deploy_service_accounts or None,
                          build_home=cfg.build_home, reserved_services=cfg.reserved_services,
                          identity=live_identity(cfg, ctx, fleet),
                          deliver_deployment=getattr(ctx, "deliver_deployment", None),
                          # a populated system service deploys only its code book's head (PR I2)
                          system_state=_system_state_of(ctx, fleet, params.get("code_book"), params.get("service")),
                          **params)


def _system_state_of(ctx: Any, fleet: Any, code_book: Any, service: Any = None) -> Callable[[], dict]:
    """`/system/services` as the deploy's OWN ledger holds it (the fleet's inventory book). Only the head of the code book the
    deploy names is read (a clone), unless the TARGET is named like a system service (`index`, `media`: the names arann
    deploys them under), when every /system/services head is read for its placement. FAILS CLOSED: a fleet that cannot list
    the registrations refuses the deploy rather than pass it unchecked."""
    def read() -> dict:
        lister = getattr(fleet, "system_registrations", None)
        if not callable(lister):
            raise ValueError("this deploy cannot read /system from the inventory (the fleet has no registrations "
                             "reader), so it cannot tell whether it deploys a system service's code book. Refused; "
                             "nothing was deployed")
        namespaces, books = lister()
        from .. import system_services as ss  # noqa: PLC0415
        from .system_services import live_head_of  # noqa: PLC0415 — sibling
        head = live_head_of(ctx)
        every = service in ss.CATALOG
        return ss.system_state(namespaces=namespaces, books=books,
                               head_of=lambda b, c: head(b, c) if (every or b == code_book) else None)
    return read


@tool("describe_service_target")
def _describe_service_target_tool(ctx: Any, **params: Any) -> dict:
    cfg = _deploy_cfg(ctx)
    # The gcloud seam is `live_text_runner` (rc + text), NOT `live_runner`: a describe of a service that does
    # not exist exits non-zero, which is the ANSWER this tool is asking for. `live_runner` raises on non-zero,
    # so it would turn "not live" — the most interesting answer here — into a 500.
    if {"codebook_head", "identity"} & set(params):
        raise ValueError("describe_service_target params codebook_head and identity are the hand's own seams, never an ask's")
    fleet = live_fleet(cfg, ctx)
    return describe_service_target(fleet=fleet, probe=live_probe_runner(), identity=live_identity(cfg, ctx, fleet),
                                   codebook_head=live_codebook_head(ctx), **params)


def live_identity(cfg: "DeployConfig", ctx: Any, fleet: Any) -> Any:
    """What gives a service its own key and data book. None on an archive that builds people's code in its own place, or has no
    relay a service could write through: services there run as they did before."""
    if cfg.build_home is None or not (cfg.home_project and cfg.relay_url and cfg.index_url and cfg.media_url):
        return None
    from ..service_identity import ServiceIdentity  # noqa: PLC0415 — sibling, light
    return ServiceIdentity(ctx=ctx, project=cfg.home_project, probe=_gcloud, runner=live_runner(cfg),
                           records=fleet.raw_records, refile=fleet.refile, registrations=fleet.system_registrations,
                           urls={"relay": cfg.relay_url, "index": cfg.index_url, "media": cfg.media_url},
                           relay_secret=lambda: os.environ.get("MNEM_RELAY_TOKEN", "").strip())


@tool("stop_service_access")
def _stop_service_access_tool(ctx: Any, *, service: str, region: str) -> dict:
    """Take a deployed service's access away for good: no more deploys, its seat removed on the chain, its key taken out of its
    settings. Run again, it finishes what failed. The service keeps running and can no longer save; `stop_service`
    parks it."""
    _refuse_bad_name(service)
    cfg = _deploy_cfg(ctx)
    if cfg.deploy_regions and region not in cfg.deploy_regions:
        raise ValueError(f"region {region!r} is not one this archive deploys to")
    identity = live_identity(cfg, ctx, live_fleet(cfg, ctx))
    if identity is None:
        raise ValueError("this archive gives services no keys of their own, so there is no access to stop")
    return identity.stop(service, region)


@tool("expose_service")
def _expose_service_tool(ctx: Any, **params: Any) -> dict:
    cfg = _deploy_cfg(ctx)
    # `live_domains` IS resolved unconditionally, for `live_fleet`'s reason on the deploy arm: the mapping
    # is needed by EVERY expose, on both platforms. Resolving it here — before the zone is touched — turns
    # "no inventory configured" into a clean 501 on an untouched zone, rather than a replaced CNAME over
    # somebody else's host reported as a success with nothing filed.
    # THE APEX PRE-FLIGHT IS WIRED HERE, and this line is the point of the change. `_refuse_unverified_apex`
    # is inert when its seam is None, so the gate is a property of the DISPATCH path or it is a property of
    # nothing — the exact shape ("declared, tested, green, unreachable") this codebase produced seven times
    # in one run. `test_expose_service_tool_wires_the_apex_preflight` holds this line.
    return expose_service(cloudflare=live_cloudflare(cfg), domains=live_domains(cfg, ctx),
                          apex_verified=live_apex_check(cfg, ctx, project=params.get("project")), **params)


def live_apex_check(cfg: "DeployConfig", ctx: Any, *, project: Optional[str] = None) -> Callable[[str], dict]:
    """The pre-flight's read seam: `(apex) -> describe_apex(...)`. Built lazily INSIDE the returned callable
    so that a Cloud Run expose — which never calls it — pays nothing and cannot 501 on a Site Verification
    credential it has no use for.

    It answers from `tools.apex.verification_status` — the SAME function `describe_apex` builds its
    `verified` field from, so the gate and the console panel can never disagree about whether an apex is
    verified. A missing credential surfaces as that read's UNDETERMINED, which `_refuse_unverified_apex`
    refuses with the grants named — never as a silent pass.

    **IT DELIBERATELY DOES NOT GO THROUGH `describe_apex`.** That read also reports held/offered, which come
    from the inventory book — and requiring the book here made an App Engine expose 501 on coordinates this
    question does not need. A pre-flight that fails closed on the wrong precondition refuses correct exposes
    for a reason that has nothing to do with what it is checking, which is a fresh instance of the defect
    this whole change exists to remove."""
    def _check(apex: str) -> dict:
        from .apex import live_site_verification, verification_status  # noqa: PLC0415 — sibling, lazy (cycle)
        try:
            sv = live_site_verification(cfg)
        except NotImplementedError:
            sv = None
        return verification_status(sv, apex=apex, project=project)

    return _check


def _record_as_filed(fleet: Any, provider_ref: str) -> Optional[dict]:
    """The service's record in the book's own status words (`idle`, not the tool's `suspended`), which is what a
    delivered copy carries. A fleet with no raw read (a test double, another hand's) is read in the tool's words
    and translated back."""
    raw = getattr(fleet, "raw_record", None)
    if callable(raw):
        return raw(provider_ref)
    rec = fleet.get(provider_ref)
    return None if rec is None else {**rec, "status": RECORD_STATUS.get(rec.get("status"), rec.get("status"))}


def redeliver_report(ctx: Any, record: Optional[dict]) -> dict:
    """Tell every actant over a service its current state (namespaces-and-services §4: a copy on EVERY change,
    superseding in place). `record` is the service's record as filed. `{owner: bool, failed: {address: reason}}`;
    a recipient in `failed` is retried at the next change or their next key request. Never raises and never undoes
    the act that caused it."""
    copies = getattr(ctx, "service_copies", None)
    try:
        if copies is not None and record and callable(getattr(copies, "deliver_all", None)):
            out = copies.deliver_all(record)
            return {"owner": bool(out.get("owner")), "failed": dict(out.get("failed") or {})}
        deliver = getattr(ctx, "deliver_deployment", None)
        if deliver is None or not record:
            return {"owner": False, "failed": {}}
        return {"owner": bool(deliver(record)), "failed": {}}
    except Exception:  # noqa: BLE001 — a stop that happened is never reported failed because the telling failed
        return {"owner": False, "failed": {}}


def redeliver_service(ctx: Any, record: Optional[dict]) -> bool:
    """`redeliver_report`'s owner flag (the deploy's own `delivered` rule)."""
    return redeliver_report(ctx, record)["owner"]


def catch_up_services(ctx: Any, address: str, *, channel: Any = None, book_uuid: Optional[str] = None) -> dict:
    """A newly seated ACTANT gets the current state of the services under that seat (§4, point 3): called when
    the custodian answers their key request and when a seat is made by this hand (an invite's namespace grant).
    `channel` or `book_uuid` names the seat. A listener, or no wiring, delivers nothing. Never raises."""
    copies = getattr(ctx, "service_copies", None)
    if copies is None or not address:
        return {"skipped": True}
    try:
        records = live_fleet(_deploy_cfg(ctx), ctx).raw_records()
        return copies.catch_up(address, records, channel=channel, book_uuid=book_uuid)
    except Exception as exc:  # noqa: BLE001 — the seat and its key stand; the next change repairs the copy
        return {"skipped": True, "error": type(exc).__name__}


def _redeliver_after(ctx: Any, fleet: Any, provider_ref: str) -> dict:
    if getattr(ctx, "deliver_deployment", None) is None and getattr(ctx, "service_copies", None) is None:
        return {"owner": False, "failed": {}}          # nothing wired: no extra read of the inventory
    try:
        return redeliver_report(ctx, _record_as_filed(fleet, provider_ref))
    except Exception:  # noqa: BLE001 — the park/unpark happened; the telling failing never undoes it
        return {"owner": False, "failed": {}}


@tool("stop_service")
def _stop_service_tool(ctx: Any, **params: Any) -> dict:
    cfg = _deploy_cfg(ctx)
    fleet = live_fleet(cfg, ctx)
    out = stop_service(fleet=fleet, runner=live_runner(cfg), **params)
    rep = _redeliver_after(ctx, fleet, out["provider_ref"])
    out["delivered"] = rep["owner"]
    if rep["failed"]:
        out["delivery_failed"] = rep["failed"]       # who did not get this state; retried at the next change
    return out


@tool("resume_service")
def _resume_service_tool(ctx: Any, **params: Any) -> dict:
    cfg = _deploy_cfg(ctx)
    fleet = live_fleet(cfg, ctx)
    out = resume_service(fleet=fleet, runner=live_runner(cfg), **params)
    rep = _redeliver_after(ctx, fleet, out["provider_ref"])
    out["delivered"] = rep["owner"]
    if rep["failed"]:
        out["delivery_failed"] = rep["failed"]       # who did not get this state; retried at the next change
    return out


# ---- live wiring (production only) -------------------------------------------------------


@dataclass(frozen=True)
class DeployConfig:
    """The env the live factories need. gcloud needs nothing beyond being on PATH (project/region ride the
    params). Cloudflare needs a zone id + an API token (the token is a SECRET — resolved from Secret Manager
    or env, NEVER passed through a request). The fleet record flip needs the custodian's inventory book."""

    rpc: str = ""
    cf_zone_id: str = ""
    # the RESOLVED Cloudflare API token, INJECTED by the caller. The library resolves NO secret (it has
    # no Secret-Manager / mnem_contracts dep): the caller (the mnem-cloud wrapper / the loop) reads the
    # token from its own secret source and passes a DeployConfig on `ctx.config`. Empty => 501 on expose.
    cf_token: str = ""
    inventory_book_uuid: str = ""
    inventory_channel_id: str = ""
    # The hand's OWN principal — the service-account email its gcloud calls authenticate as. NOT a secret,
    # and not discoverable from the credential in any way this library is willing to guess at. It is here
    # because Site Verification ownership is per-principal and App Engine checks the CALLING identity, so
    # every ownership answer has to name whose ownership it is about. Empty => 501 on `verify_apex`, and an
    # UNDETERMINED verification on `describe_apex` (never a False — see `describe_apex`).
    hand_identity: str = ""
    # The custodian's deploy_service PLACEMENT allowlists, the hand's own copy (defence in depth beside
    # custodian-session's approve gate). Comma-separated in env; empty ⇒ not enforced by the hand. Must
    # name the defaults too (the hand has no CHAIN_DEPLOY_REGION / CHAIN_DEPLOY_SA of its own).
    deploy_regions: tuple = ()
    deploy_service_accounts: tuple = ()
    # Names no deploy may take: the archive's own services, where people's share their project (self-hosted).
    reserved_services: tuple = ()
    build_home: Optional[BuildHome] = None
    # The archive's own project and addresses, which go into each service's book card (`service_identity`).
    home_project: str = ""
    relay_url: str = ""
    index_url: str = ""
    media_url: str = ""

    @classmethod
    def from_env(cls, env: Optional[dict] = None) -> "DeployConfig":
        e = env if env is not None else os.environ
        return cls(rpc=e.get("MNEM_RPC", ""), cf_zone_id=e.get("CLOUDFLARE_ZONE_ID", ""),
                   inventory_book_uuid=e.get("MNEM_INVENTORY_BOOK_UUID", ""),
                   inventory_channel_id=e.get("MNEM_INVENTORY_CHANNEL", ""),
                   hand_identity=e.get("MNEM_HAND_IDENTITY", ""),
                   deploy_regions=_csv(e.get("CHAIN_DEPLOY_REGIONS", "")),
                   deploy_service_accounts=_csv(e.get("CHAIN_DEPLOY_SERVICE_ACCOUNTS", "")),
                   reserved_services=_csv(e.get("CHAIN_DEPLOY_RESERVED_SERVICES", "")),
                   build_home=BuildHome.from_env(e), home_project=e.get("MNEM_TENANT_PROJECT", ""),
                   relay_url=e.get("MNEM_RELAY_URL", "").rstrip("/"), index_url=e.get("MNEM_INDEX_URL", "").rstrip("/"),
                   media_url=e.get("MNEM_MEDIA_URL", "").rstrip("/"))


#: What Cloud Run and App Engine take as a service's name. gcloud's SERVICE argument takes more: a whole resource path or
#: address, which it resolves to the short name, and anything beginning with a dash, which it reads as a flag.
_SERVICE_NAME = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")


def _refuse_bad_name(service: Any) -> None:
    """A name comes from the ask, and goes on a gcloud command line: only a plain one does, before anything is read."""
    if not isinstance(service, str) or not _SERVICE_NAME.fullmatch(service):
        raise ValueError(f"{str(service)[:80]!r} is not a service name: use lower-case letters, digits and dashes, starting and "
                         f"ending with a letter or a digit, 63 at most. Refused.")


def _csv(raw: str) -> tuple:
    """A comma-separated env list as a tuple of non-empty, stripped entries."""
    return tuple(x for x in (part.strip() for part in str(raw or "").split(",")) if x)


def _gcloud(argv: list[str]) -> tuple:  # pragma: no cover — the live subprocess; the pure body is tested
    """`(rc, stdout, stderr)` as gcloud gave them: only `service_identity` may read them so. Every runner below hands them on
    without a service's key (`scrub`). gcloud's own log is off: it writes down the settings of a deploy, a key among them."""
    proc = subprocess.run(argv, capture_output=True, text=True, check=False,  # noqa: S603
                          env={**os.environ, "CLOUDSDK_CORE_DISABLE_FILE_LOGGING": "1"})
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def _gcloud_scrubbed(argv: list[str]) -> tuple:
    from ..service_identity import scrub  # noqa: PLC0415 — sibling, light
    rc, out, err = _gcloud(argv)
    return rc, scrub(out), scrub(err)


def live_runner(cfg: DeployConfig) -> Callable[[list[str]], Any]:  # noqa: ARG001
    """The LIVE gcloud runner: run `argv` (a fixed list — never `shell=True`), and on success parse stdout
    as JSON (deploy uses `--format=json`) into a dict; a non-JSON body (traffic commands print text) → `{}`.
    A non-zero exit RAISES with the trimmed stderr (never the full output — a seed could be in scope). The
    subprocess call is the only impure line, so it is excluded from offline coverage."""

    def _run(argv: list[str]) -> Any:
        rc, out, err = _gcloud_scrubbed(argv)
        if rc != 0:
            raise RuntimeError(f"gcloud failed (exit {rc}): {err.strip()[:500]}")
        try:
            return json.loads(out or "{}")
        except json.JSONDecodeError:
            return {}

    return _run


def live_probe_runner() -> Callable[[list[str]], Any]:
    """The gcloud READ seam the placement wall and `describe_service_target` use: `run(argv) ->
    (rc, stdout, stderr)`, with the streams KEPT APART. `live_text_runner` combines them for the App Engine
    arm (which reads gcloud's progress off stderr); here that is the bug — a stderr line after the JSON
    corrupts the parse (#880 review) — so the JSON is read from stdout alone and stderr only explains a
    non-zero exit. Returns rather than raises on non-zero: "not live" is an answer here."""

    return _gcloud_scrubbed


def live_text_runner() -> Callable[[list[str]], Any]:
    """The gcloud seam `physical.appengine` needs: `run(argv) -> (rc, combined_output_text)`.

    WHY THIS IS NOT `live_runner` WRAPPED, which is what you would try first and what the design proposed.
    `live_runner` is lossy in the two exact ways this path depends on:

      1. **It destroys the text.** It returns `json.loads(stdout)`, falling back to `{}` when stdout is not
         JSON — and `gcloud app deploy` is not run with `--format=json`, so its output is plain text and the
         fallback swallows all of it. `deploy_appengine` reads the deployed version id back out of that text
         (`deployed_version`, a regex for gcloud's `20260728t143512` id). With the text gone there is no
         version id, and `deploy_appengine` refuses to promote blind — so EVERY live App Engine deploy would
         fail at the same point, having already deployed the version.
      2. **It raises on non-zero instead of returning `rc`.** `deploy_appengine` inspects `rc` itself to
         build its own diagnostics ("deployed but FAILED verification … parked at 0% traffic, promote with
         …"). A seam that raises first replaces those with a bare RuntimeError.

    So the App Engine arm gets its OWN seam rather than an adapter. This does not modify `physical.appengine`
    to suit the toolbox — the direction the design rightly warned against, since those functions are already
    reviewed and mutation-tested against their own `run` contract.

    stdout and stderr are COMBINED because gcloud writes the deploy's progress — including the line carrying
    the version id — to stderr, and mirrors `physical.service_teardown.subprocess_run`'s shape exactly."""

    def _run(argv: list[str]) -> Any:
        rc, out, err = _gcloud_scrubbed(argv)
        return rc, out + err

    return _run


def live_appengine_deploy(ae_env: str) -> Callable[..., Any]:
    """The real App Engine deploy arm for `ae_env` — `physical.appengine.deploy_appengine_standard` or
    `_flex` (#418 PRs 3+4, merged). Raises `NotImplementedError` (→ 501) when the archivist `physical`
    package is not importable, exactly like every other live factory here; never fabricates a fake."""
    try:
        from physical.appengine import (  # noqa: PLC0415 — live-only, needs the archivist path
            deploy_appengine_flex, deploy_appengine_standard)
    except ImportError as e:  # pragma: no cover — path-dependent; the availability contract is what's tested
        raise NotImplementedError(
            f"deploy_service(platform='app_engine') driver unavailable: the archivist physical toolchain is "
            f"not importable ({e})") from e
    return deploy_appengine_flex if ae_env == "flex" else deploy_appengine_standard


def live_appengine_expose() -> Callable[..., Any]:
    """The real App Engine expose arm — `physical.appengine.expose_appengine` (#458 PR 2b, merged). Raises
    `NotImplementedError` (→ 501) when the archivist `physical` package is not importable, exactly like every
    other live factory here; never fabricates a fake."""
    try:
        from physical.appengine import expose_appengine  # noqa: PLC0415 — live-only, needs the archivist path
    except ImportError as e:  # pragma: no cover — path-dependent; the availability contract is what's tested
        raise NotImplementedError(
            f"expose_service(platform='app_engine') driver unavailable: the archivist physical toolchain is "
            f"not importable ({e})") from e
    return expose_appengine


# One `- url:` entry in a dispatch.yaml — the same line shape `physical.appengine.merge_dispatch_rule` matches.
_DISPATCH_RULE_LINE_RE = re.compile(r"^\s*-\s*url:")


def dispatch_file_has_rules(path: str) -> bool:
    """Whether `path` is a dispatch.yaml that STATES a rule set — it exists AND carries at least one
    `- url:` entry. A file that exists but holds no rules (`""`, only comments, a bare `dispatch:`,
    `dispatch: []`) states nothing about the routing in force; treating it as the source of record merges
    the new rule into nothing, and the dispatch deploy then REPLACES the live table with one rule. So such a
    file is handled exactly like a missing one: the rule set comes from the platform (or the act refuses).
    Shared by `expose_service` (App Engine) and `bind_apex`, so both decide "is the file the source" the
    same way."""
    try:
        with open(path, encoding="utf-8") as fh:
            return any(_DISPATCH_RULE_LINE_RE.match(line) for line in fh)
    except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
        return False


def live_dispatch_resolver() -> Callable[..., Any]:
    """The rule-set-in-force seam for an App Engine expose whose `dispatch.yaml` is ABSENT — a thin adapter
    onto `physical.apex_binding.resolve_dispatch_source` (the resolver `bind_apex` uses), so "what dispatch
    rules is this app serving" has ONE definition in the estate. Returns `fn(*, project, host, service, run)
    -> (source, text)` where `run` is the `(argv) -> (rc, text)` gcloud seam; a non-zero rc on the describe,
    or a describe that states no rules, REFUSES (a `ValueError`) rather than reading as "no rules".
    `NotImplementedError` (→ 501) when the archivist `physical` package is not importable."""
    try:
        from physical.apex_binding import (  # noqa: PLC0415 — live-only, needs the archivist path
            ApexBindingError, resolve_dispatch_source)
    except ImportError as e:  # pragma: no cover — path-dependent
        raise NotImplementedError(
            f"expose_service(platform='app_engine') dispatch resolver unavailable: the archivist physical "
            f"toolchain is not importable ({e})") from e

    def resolve(*, project: str, host: str, service: str, run: Callable[[list], Any]) -> tuple:
        def _run(argv: list, what: str) -> str:
            rc, out = run(argv)
            if rc != 0:
                raise ApexBindingError(f"{what} failed (rc={rc}): {(out or '')[-400:]}")
            return out or ""
        return resolve_dispatch_source(read_dispatch=None, project=project, apex=host, service=service,
                                       run=_run)
    return resolve


def live_fetch() -> Callable[[str], Any]:
    """The post-deploy verification seam — `physical.appengine.urlopen_fetch(url) -> (status, body)`, used to
    hit the new version's OWN `-dot-` URL before any traffic is moved to it. Reused rather than reimplemented
    so the toolbox verifies a deploy the same way the physical arm's own tests pin."""
    try:
        from physical.appengine import urlopen_fetch  # noqa: PLC0415 — live-only, needs the archivist path
    except ImportError as e:  # pragma: no cover — path-dependent
        raise NotImplementedError(
            f"deploy_service(platform='app_engine') verify seam unavailable: the archivist physical "
            f"toolchain is not importable ({e})") from e
    return urlopen_fetch


def live_cloudflare(cfg: DeployConfig) -> Any:
    """Build the LIVE Cloudflare zone client (`physical.publish.CloudflareZone`) over an injected HTTP
    transport carrying the bearer token (injected via DeployConfig.cf_token by the caller, never logged). Raises
    `NotImplementedError` — the app returns 501 — when the driver is unavailable: no zone id / no token
    configured, or the archivist `physical.publish` package is not on the path. Never fabricates a fake."""
    if not cfg.cf_zone_id:
        raise NotImplementedError(
            "expose_service driver unavailable: set the Cloudflare zone id (DeployConfig.cf_zone_id)")
    token = cfg.cf_token   # RESOLVED + injected by the caller — the library resolves no secret
    if not token:
        raise NotImplementedError(
            "expose_service driver unavailable: no Cloudflare API token — the CALLER must resolve it and "
            "pass it as DeployConfig.cf_token (the library resolves no secrets / has no mnem_contracts)")
    try:
        from physical.publish import CloudflareZone  # noqa: PLC0415 — live-only, needs the archivist path
    except ImportError as e:  # pragma: no cover — path-dependent; the availability contract is what's tested
        raise NotImplementedError(f"expose_service driver unavailable: {e}") from e

    import urllib.error  # noqa: PLC0415
    import urllib.request  # noqa: PLC0415

    def _api(method: str, path: str, payload: Optional[dict]) -> dict:  # pragma: no cover — live HTTP
        req = urllib.request.Request(
            f"https://api.cloudflare.com/client/v4{path}",
            data=json.dumps(payload).encode() if payload is not None else None,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:  # noqa: S310 — fixed api.cloudflare.com host
                return json.loads(r.read().decode() or "{}")
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"cloudflare {method} {path} failed: {e.code}") from e

    return CloudflareZone(_api, cfg.cf_zone_id)


def live_kilai(cfg: DeployConfig, signer: Any) -> Any:
    """Build the LIVE kilai clone seam over `bootstrap.kilai` (`build_stacks` + `save_worktree`) and the
    throwaway `content.kilai.KilaiLocal.clone`. Both are INSTALLED packages the deploy image stages, so this
    import crosses no packaging boundary — it used to reach into `ops/kilai.py`, a repo script dir with no
    `__init__.py` that is never staged, and 501'd in production with `No module named 'ops'`. Raises
    `NotImplementedError` (→ 501) when the archivist toolchain is not importable — the deploy image installs
    it; a bare toolbox env does not have it. Never fabricates."""
    try:
        from bootstrap.kilai import build_stacks, materialise_worktree, save_worktree  # noqa: PLC0415
        from content.kilai import KilaiLocal  # noqa: PLC0415 — live-only, needs the archivist path
        # The branch a deploy builds is `physical.appengine`'s to define, and it defines it once
        # (`DEPLOY_BRANCH`). Re-declaring it here would put the answer to "which branch ships?" in two
        # files that nothing keeps in step.
        from physical.appengine import DEPLOY_BRANCH  # noqa: PLC0415 — live-only
    except ImportError as e:  # pragma: no cover — path-dependent
        raise NotImplementedError(
            "fork_codebook driver unavailable: the archivist kilai toolchain (bootstrap.kilai / "
            f"content.kilai / physical.appengine) is not importable ({e})") from e

    class _LiveKilai:  # pragma: no cover — live wiring; the pure body is tested with a fake
        def clone(self, *, origin_book: str, origin_channel: int, as_name: str) -> dict:
            os.makedirs(as_name, exist_ok=True)
            # `signer=` — the hand's own injected identity. Without it `build_stacks` falls through to
            # `MNEM_OPERATOR_MNEMONIC`, which is an operator-shell variable the hand does not set.
            origin_stack, local_stack, key, kp = build_stacks(as_name, origin_book, origin_channel,
                                                              signer=signer)
            kl = KilaiLocal.clone(origin_book_uuid=origin_book, origin_channel_id=origin_channel,
                                  origin_stack=origin_stack, local_stack=local_stack, key=key,
                                  project_path=os.path.join(as_name, "clone-project.json"), signer=kp)
            save_worktree(as_name, kl)
            # THE CLONE IS NOT A CHECKOUT. It replicates sealed blobs into the local store and loads a
            # tree over them; it writes no source. `dep_dir` is therefore the CHECKOUT dir, not the
            # worktree dir — see `materialise_worktree` for why the source gets its own subdirectory.
            src = materialise_worktree(as_name, kl, branch=DEPLOY_BRANCH)
            return {"book_uuid": kl.origin.book_uuid, "channel_id": kl.origin.channel_id,
                    "dep_dir": src, "worktree_dir": as_name, "branch": DEPLOY_BRANCH,
                    "root_kuri": kl.root_kuri, "branches": list(kl.branches())}

    return _LiveKilai()


def live_codebook_head(ctx: Any) -> Callable[[str, int], Optional[dict]]:
    """The LIVE `codebook_head(book_uuid, channel) -> {root_kuri, version}` seam `describe_service_target` reads
    the release a spec-path deploy WOULD build from: the channel's anchored root, one chain read off the stack
    (`mnembook.channel_custodian_metadata`, the read `KilaiLocal.clone` pins). `version` is None here — it is in
    the head's VERSION.json, which only a clone can read, and a describe does not clone; the build stamps it.
    No stack, or no root: None (the contract's "unreadable")."""
    stack = getattr(getattr(ctx, "stack", None), "raw", getattr(ctx, "stack", None))

    def _head(book_uuid: str, channel: int) -> Optional[dict]:  # pragma: no cover — live chain read
        mnembook = getattr(stack, "mnembook", None)
        if mnembook is None:
            return None
        root = mnembook.channel_custodian_metadata(int(channel))
        return {"root_kuri": root, "version": None} if root else None

    return _head


def _now_iso() -> str:
    from datetime import datetime, timezone  # noqa: PLC0415 — trivial, kept local like the other helpers
    return datetime.now(timezone.utc).isoformat()


class LiveFleet:
    """The custodian inventory book, wearing the `fleet` seam the deploy tools were written against.

    THREE OPERATIONS, ONE BOOK:
      - `commission(provision=…, **fields)` — deploy AND file, atomically, via
        `physical.commission.commission_cloudrun`. Re-commissioning the same service SUPERSEDES its record:
        `build_cloudrun_service`'s uuid is a deterministic uuid5 of `provider_ref` and
        `file_cloudrun_service` shards on that uuid, so a redeploy files a new version at the SAME leaf.
      - `get(provider_ref)` / `find(...)` — the record reads stop/resume and `describe_service_target` need.
      - `set_status(provider_ref, status)` — the record flip, re-filed at that same leaf.

    THE STATUS TRANSLATION LIVES HERE AND NOWHERE ELSE. The tools speak `running`/`suspended`;
    `physical.cloudrun.STATUSES` is `("running", "idle", "retired")`, where `idle` IS the word for
    "deliberately suspended". `RECORD_STATUS`/`TOOL_STATUS` bridge the two at this one boundary, so
    `_flip_service`'s "was it already at target?" comparison is made entirely in tool words and the book
    only ever receives a word its own type declares.

    NOT REGISTERED AS A TOOL and holding no signer of its own: it is a driver the tool adapters build."""

    def __init__(self, inventory: Any, signer: Any) -> None:
        self._inv = inventory
        self._signer = signer

    # ---- reads ----

    def _records(self) -> list:
        return list(self._inv.list_cloudrun_services() or [])

    def system_registrations(self) -> tuple:
        """`(namespace registrations, book registrations)`: what `/system` is read from (PR I2's head check)."""
        return list(self._inv.list_namespace_registrations() or []), list(self._inv.list_book_registrations() or [])

    def _as_tool_record(self, rec: Optional[dict]) -> Optional[dict]:
        """A record with its `status` restated in the TOOL's vocabulary (`idle` → `suspended`), so every
        caller in this module compares like with like. Unknown statuses (`retired`, or anything a future
        bump adds) pass through untranslated rather than being coerced into a state they are not."""
        if rec is None:
            return None
        out = dict(rec)
        status = out.get("status")
        if status in TOOL_STATUS:
            out["status"] = TOOL_STATUS[status]
        return out

    def raw_records(self) -> list:
        """Every current `cloudrun_service` record as FILED (the book's own status words: running / idle /
        retired), which is what a delivered copy carries."""
        return [dict(rec) for rec in self._records()]

    def raw_record(self, provider_ref: str) -> Optional[dict]:
        for rec in self._records():
            if rec.get("provider_ref") == provider_ref or rec.get("ae_service") == provider_ref:
                return dict(rec)
        return None

    def cloudrun_records(self) -> list:
        """Every current `cloudrun_service` record, in the tool's status vocabulary — what
        `_unnamed_delivery_may_be_stale` reads to know whether a ledger record still claims an unnamed
        placement."""
        return [self._as_tool_record(rec) for rec in self._records()]

    def get(self, provider_ref: str) -> Optional[dict]:
        for rec in self._records():
            if rec.get("provider_ref") == provider_ref or rec.get("ae_service") == provider_ref:
                return self._as_tool_record(rec)
        return None

    def find(self, *, service: str, platform: str = DEFAULT_DEPLOY_PLATFORM,
             project: Optional[str] = None, project_uuid: Optional[str] = None) -> Optional[dict]:
        """The record for a deploy TARGET, matched on the full coordinate rather than the name alone.

        THE PROJECT FILTER IS THE POINT. Two tenants legitimately run same-NAMED services — that is the
        #437 finding `project` was added to the record for — so matching on `service` alone would answer
        this project's question with another project's record, reporting a genuine first deploy as a
        redeploy. A record whose `project` DISAGREES is therefore not a match. A record that names no
        project at all (filed before 1.3.0) still matches: reporting a real record as absent turns a
        redeploy into a `fresh`, and would hand the operator the more dangerous of the two wrong answers.
        `project_uuid` narrows the same way, on the same rule."""
        for rec in self._records():
            if platform_of(rec) != (platform or DEFAULT_DEPLOY_PLATFORM):
                continue
            names = {rec.get("provider_ref"), rec.get("ae_service"), rec.get("name")}
            if service not in names:
                continue
            if project and rec.get("project") and rec.get("project") != project:
                continue
            if project_uuid and rec.get("project_uuid") and rec.get("project_uuid") != project_uuid:
                continue
            return self._as_tool_record(rec)
        return None

    def service_configs(self) -> list:
        """Every `service_config` in the book — `find_service_spec` picks the target's spec BY NAME from these
        (services V2). A book that never registered the type reads empty, which is the params path."""
        lister = getattr(self._inv, "list_service_configs", None)
        return list(lister() or []) if callable(lister) else []

    def code_block(self) -> dict:
        """The deployment_config `code` block (`{product: {project_uuid, codebook: {uuid, channel}}}`, validated
        by `content.code_channels`) — what a multi-source build resolves each extra source product through.
        `{}` when no deployment_config is filed (then every source refuses as unresolved)."""
        reader = getattr(self._inv, "read_deployment_config", None)
        if not callable(reader):
            return {}
        from physical.deployment_config import code_block  # noqa: PLC0415 — live-only, lazy
        return code_block(reader()) or {}

    def spec_kuri(self, spec: dict) -> Optional[str]:
        """The leaf kuri of `spec`'s current version — what the observed record's `spec.kuri` names."""
        kuri_of = getattr(self._inv, "service_config_kuri", None)
        return kuri_of(spec["uuid"]) if callable(kuri_of) and spec.get("uuid") else None

    # ---- writes ----

    def commission(self, *, provision: Callable[[], Any], committed_at: Optional[str] = None,
                   **fields: Any) -> dict:
        from physical.commission import commission_cloudrun  # noqa: PLC0415 — live-only, lazy
        return commission_cloudrun(self._inv, signer=self._signer,
                                   committed_at=committed_at or _now_iso(),
                                   provision=provision, **fields)

    def set_status(self, provider_ref: str, status: str) -> dict:
        record = None
        for rec in self._records():
            if rec.get("provider_ref") == provider_ref or rec.get("ae_service") == provider_ref:
                record = dict(rec)
                break
        if record is None:
            raise ValueError(f"no cloudrun_service record for provider_ref {provider_ref!r} to flip")
        record["status"] = RECORD_STATUS.get(status, status)
        self.refile(record)
        return self._as_tool_record(record)

    def refile(self, record: dict) -> None:
        """File a record from `raw_records` again, changed."""
        self._inv.file_cloudrun_service(record, signer=self._signer, committed_at=_now_iso())


def open_inventory_book(cfg: Any, ctx: Any, *, purpose: str = "service-record") -> Any:
    """Open the custodian INVENTORY BOOK at the configured coords — the one place this package decides when
    that book is unavailable, and the one shape of refusal it gives.

    Returns the `PrincipalBook` (`stack.conversation_book(book_uuid, channel)`). Raises
    `NotImplementedError` (→ 501) when the coords aren't configured, the channel is the unset sentinel, the
    ToolContext carries no stack, or the archivist toolchain isn't importable. NEVER fabricates a fake and
    never falls back to `stack.inventory` — see `live_fleet` for why an empty read is the worst answer.

    EXTRACTED so `tools.audit`'s `live_inventory` opens the SAME book, at the SAME coords, through the SAME
    checks rather than a second copy of them. The two callers wrap the result differently (a `LiveFleet`
    adapter vs the raw book), and that is the only thing that differs; a duplicated set of fail-closed
    conditions is exactly the kind of pair that drifts until one of them decides a book is available when
    the other would not. `purpose` only names the caller in the message, so an operator reading a 501 is
    told which capability went unwired rather than a generic one.

    `cfg` is any object carrying `inventory_book_uuid` / `inventory_channel_id` (`DeployConfig`,
    `audit.AuditConfig`) — duck-typed on purpose, so neither config type has to know about the other."""
    book_uuid = getattr(cfg, "inventory_book_uuid", "")
    channel_id = getattr(cfg, "inventory_channel_id", "")
    if not (book_uuid and channel_id):
        raise NotImplementedError(
            f"{purpose} driver unavailable: set MNEM_INVENTORY_BOOK_UUID + MNEM_INVENTORY_CHANNEL "
            "(the custodian inventory book that holds the cloudrun_service records). Without them a deploy "
            "could not file its record and a stop/resume could not flip one — refusing rather than acting "
            "on the cloud with no book to record it in.")
    try:
        channel = int(channel_id)
    except (TypeError, ValueError):
        channel = 0
    if channel <= 0:
        raise NotImplementedError(
            f"{purpose} driver unavailable: MNEM_INVENTORY_CHANNEL={channel_id!r} is not "
            f"a usable channel id (ids allocate from 1; 0 is the unset sentinel, and reading it returns a "
            f"confidently EMPTY listing rather than an error)")
    stack = getattr(getattr(ctx, "stack", None), "raw", getattr(ctx, "stack", None))
    if stack is None:
        raise NotImplementedError(
            f"{purpose} driver unavailable: the ToolContext carries no `stack`, so the inventory book "
            "cannot be opened (the caller builds it — see custodian_toolbox.livestack.build_live_stack)")
    try:  # pragma: no cover — path-dependent live wiring; the availability contract is what's tested
        from physical.commission import commission_cloudrun  # noqa: PLC0415,F401
    except ImportError as e:  # pragma: no cover
        raise NotImplementedError(
            f"{purpose} driver unavailable: the archivist physical toolchain is not importable "
            f"({e})") from e
    return stack.conversation_book(book_uuid, channel)


class LiveDomains:
    """The custodian inventory book, wearing the `domains` seam `expose_service` was written against — the
    twin of `LiveFleet`, for the `domain_mapping` records rather than the `cloudrun_service` ones.

    TWO OPERATIONS, AND NEITHER OF THEM IS NEW LOGIC:
      - `check_publishable(host, claimant)` → `physical.domain_mapping.check_host_publishable` on the
        book's existing record for that host. The pre-flight: may this claimant take this host?
      - `commission(...)` → `physical.commission.commission_domain_mapping`. Files the mapping (and
        register-or-upgrades the book-local type) through the same write path, gates included, that every
        other mapping goes through.

    IT IS A THIN ADAPTER ON PURPOSE. The publish sequence already exists once, in `physical`, with its
    ordering argued and mutation-tested; a second implementation here — even a faithful one — would be a
    second place for the rule to live and the first place for it to drift. So this class holds NO rule: it
    resolves the book, and delegates. The one thing it does decide is that the pre-flight reads the
    existing record through `domain_mapping_for` (the deterministic uuid point-read), which is the same
    lookup the write path's own gate uses — a different read here would gate against a different record.

    NOT REGISTERED AS A TOOL and holding no signer of its own: a driver the tool adapter builds."""

    def __init__(self, inventory: Any, signer: Any) -> None:
        self._inv = inventory
        self._signer = signer

    def mapping_for(self, host: str) -> Optional[dict]:
        return self._inv.domain_mapping_for(host)

    def check_publishable(self, host: str, claimant: Optional[str]) -> None:
        from physical.domain_mapping import check_host_publishable  # noqa: PLC0415 — live-only, lazy
        check_host_publishable(self._inv.domain_mapping_for(host), claimant)

    def commission(self, *, committed_at: Optional[str] = None, **fields: Any) -> dict:
        from physical.commission import commission_domain_mapping  # noqa: PLC0415 — live-only, lazy
        # `held_domains` from the first-class registry: the custodian-root scoping is a CONJUNCTION (the
        # root must be one the custodian holds, AND the host must sit under it), and passing nothing skips
        # the half this caller is able to supply.
        return commission_domain_mapping(self._inv, signer=self._signer,
                                         committed_at=committed_at or _now_iso(),
                                         held_domains=self._inv.held_domains(), **fields)


def live_domains(cfg: DeployConfig, ctx: Any) -> Any:
    """Build the LIVE domain-mapping client — the SAME custodian inventory book `live_fleet` opens, at the
    same coords, through the same fail-closed checks (`open_inventory_book`), wrapped for the mapping
    records instead of the service ones. Raises `NotImplementedError` (→ 501) when it is unavailable;
    never fabricates a fake.

    An empty read is the worst possible answer here, for a sharper version of `live_fleet`'s reason: a book
    that reads empty reports every host as FREE, which is precisely the verdict that lets a publish take a
    cname another operator holds. Failing closed is the only safe reading of "I could not open the book"."""
    return LiveDomains(open_inventory_book(cfg, ctx, purpose="domain-mapping"),
                       getattr(ctx, "signer", None))


def live_fleet(cfg: DeployConfig, ctx: Any) -> Any:
    """Build the LIVE fleet record client — the custodian inventory book holding the `cloudrun_service`
    records that `deploy_service` files and stop/resume flip. Raises `NotImplementedError` (→ 501) when the
    inventory book coords aren't configured, the stack is absent, or the archivist toolchain isn't
    importable (`open_inventory_book`, shared with `tools.audit`); never fabricates a fake.

    THIS IS THE SEAM THAT WAS UNWIRED (#498). It used to end in a bare `raise NotImplementedError("the
    record-flip driver is not yet wired to the live inventory Stack")`, which meant stop/resume could never
    flip a record even when one existed — and, once `deploy_service` was routed through a commission, that no
    deploy could file one either. The book is opened exactly the way every other live book in this package is
    (`governance._live_request_book` / `reads._raw`): the FULL bootstrap Stack behind `ctx.stack`, then
    `stack.conversation_book(book_uuid, channel)` — a bookUUID-namespaced `Archiver` over the stack's store +
    chain wrapped in a `PrincipalBook`, which is where `file_cloudrun_service`/`list_cloudrun_services` live.
    The coords ride in on `MNEM_INVENTORY_BOOK_UUID` / `MNEM_INVENTORY_CHANNEL` (`DeployConfig.from_env`).

    THE COORDS ARE NOT OPTIONAL AND THERE IS NO FALLBACK TO `stack.inventory`, deliberately — the same rule
    `governance._open_ledger_from_coords` fails closed on. The deployed custodian hand's `stack.inventory`
    addresses CHANNEL 0 (the unset sentinel), where a read comes back confidently EMPTY and a write fails
    on-chain with `ChannelNotFound`. An empty read here is the worst possible answer: it would report every
    existing service as `fresh` and let a deploy file a duplicate lineage over a live one."""
    return LiveFleet(open_inventory_book(cfg, ctx, purpose="service-record"),
                     getattr(ctx, "signer", None))
