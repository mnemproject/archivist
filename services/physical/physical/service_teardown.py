"""The PLATFORM-AWARE teardown arm — what `decommission`/`decommission_app` inject as `teardown(record)`
(docs/app-engine-deploy-support-design.md PR 4).

Both decommission paths keep the actual cloud delete INJECTED. This module is that callable's production
implementation, and it exists as its own module because the delete is NOT the same act on both platforms.

**ORDERING — teardown runs BEFORE the record is retired**, and the #437 review is why it is written down here.
The original design retired the record first, reasoning that a crash mid-teardown then left a live resource the
footprint reconcile would catch. It did not: a retired record MATCHED its own still-running service and the
reconcile answered `ok`, so the failure mode was record-says-gone / resource-still-billing / nothing reporting
it. (`physical.footprint` now has a `retired_but_live` bucket for that state, but a safety net is not a reason
to keep the fall.) Teardown-first inverts which way a partial failure lands: a teardown that succeeds and a
record that then fails to file leaves an ACTIVE record for a gone resource — `stale`, which the reconcile has
always reported and which the module itself calls the lower-severity drift. Note what the old rationale
overstated: the record exists either way, so "an orphan with no record" was never the alternative — only its
`status` differed, and the safe direction is the one where the book overstates what exists rather than
understating it.

**Cloud Run**: a service is a service. `gcloud run services delete` removes it and you are done.

**App Engine**: three platform facts make a naive port wrong.

1. **The App Engine APPLICATION cannot be deleted at all.** A project creates it once, in one region,
   forever (which is the same irreversibility that makes an App-Engine deploy non-delegable in the first
   place — `physical.policy`). So teardown can only ever reach a SERVICE or a VERSION.
2. **The `default` service cannot be deleted either.** App Engine always provisions it, and refuses to
   remove it. Attempting the delete fails, and — worse — `default` is exactly where another tenant's live
   traffic sits (the tenant index in `example-tenant-project`, propertyBook.AI in `<web-project-id>`). So a `default`
   record gets its VERSIONS stopped and a loud warning, never a delete.
3. **For FLEX, stopping the version is the act that actually stops the bleeding.** Flex holds >=1 VM
   continuously; deleting the service does release it, but a `versions stop` first releases the VM promptly
   and is safe to issue even if the delete then fails for an unrelated reason. Standard scales to zero, so
   the stop is a no-op there and is skipped rather than issued for appearances.

Every plan is PURE (`teardown_plan` returns argv lists) so the ordering is unit-testable without gcloud; only
`make_platform_teardown` runs anything.
"""
from __future__ import annotations

import re
from typing import Any, Callable, Optional, Sequence, Tuple

from .appengine import AppEngineError
from .cloudrun import platform_of

# A GCP service / App Engine service id: lowercase alphanumerics and hyphens. These values reach a `gcloud`
# ARGV, so no shell is involved and there is no injection to worry about — what IS worth worrying about is a
# value that is not the name the operator thinks it is. `" Mnembyte "` from a hand-edited record would be
# passed through verbatim to a delete, and `"Default"` slipped past the un-deletable-`default` refusal below
# because that refusal string-compared without normalizing (#437 review). Normalize first, then validate, so
# both the refusal and the argv see the same canonical value.
_SERVICE_NAME_RE = re.compile(r"^[a-z0-9-]+$")
# App Engine's own reserved service, which cannot be deleted (see the module docstring, point 2). Compared
# against the NORMALIZED name so no casing or padding gets around it.
DEFAULT_AE_SERVICE = "default"


class TeardownError(Exception):
    """A teardown command failed, or the plan the record describes is not safe to issue. The record is retired
    only AFTER a teardown succeeds (`physical.commission.decommission`), so a raise here leaves the record LIVE
    and truthful — the resource is still there and the book still says so."""


def normalize_service_name(value: Any, *, what: str = "service") -> str:
    """The canonical form of a service id, validated. Lower-cased and stripped, then held to
    `^[a-z0-9-]+$` — the shape GCP itself accepts. Anything else RAISES rather than being handed to a delete.

    Both halves earn their place: a record whose name has stray whitespace or upper-case (hand-edited, or
    round-tripped through a tool that title-cased it) would otherwise reach `gcloud` as-is, and the
    un-deletable-`default` refusal would compare against the raw value and miss `"Default"`."""
    if not isinstance(value, str) or not value.strip():
        raise TeardownError(f"a {what} name is required to tear it down (got {value!r})")
    norm = value.strip().lower()
    if not _SERVICE_NAME_RE.match(norm):
        raise TeardownError(
            f"{what} {value!r} is not a valid GCP service id (normalized: {norm!r}; expected "
            f"{_SERVICE_NAME_RE.pattern}). Refusing to hand an unrecognised name to a delete — a record whose "
            f"id does not round-trip is a record that may not name what the operator thinks it names.")
    return norm


def gcloud_delete_cloudrun_argv(*, service: str, region: str, project: Optional[str] = None) -> list:
    """`gcloud run services delete <svc>` (pure)."""
    service = normalize_service_name(service, what="Cloud Run service")
    if not region:
        raise TeardownError("a region is required (Cloud Run is regional)")
    if not project:
        raise TeardownError(_NO_PROJECT_MSG.format(what=f"Cloud Run service {service!r}"))
    argv = ["gcloud", "run", "services", "delete", service, "--region", region, "--quiet"]
    argv += ["--project", project]
    return argv


def gcloud_delete_appengine_service_argv(*, service: str, project: Optional[str] = None) -> list:
    """`gcloud app services delete <svc>` (pure). Refuses `default`, which App Engine cannot delete."""
    service = normalize_service_name(service, what="App Engine service")
    if service == DEFAULT_AE_SERVICE:
        raise AppEngineError(
            "the App Engine `default` service cannot be deleted — App Engine always provisions one and "
            "refuses its removal, and it is where another tenant's live traffic sits. Stop its versions "
            "instead.")
    if not project:
        raise TeardownError(_NO_PROJECT_MSG.format(what=f"App Engine service {service!r}"))
    argv = ["gcloud", "app", "services", "delete", service, "--quiet"]
    argv += ["--project", project]
    return argv


def gcloud_stop_appengine_version_argv(*, service: str, version: str,
                                       project: Optional[str] = None) -> list:
    """`gcloud app versions stop <ver> --service=<svc>` (pure) — for FLEX this is what releases the VM."""
    service = normalize_service_name(service, what="App Engine service")
    if not version:
        raise TeardownError("both service and version are required to stop an App Engine version")
    version = normalize_service_name(version, what="App Engine version")
    if not project:
        raise TeardownError(_NO_PROJECT_MSG.format(what=f"version {version!r} of {service!r}"))
    argv = ["gcloud", "app", "versions", "stop", version, "--service", service, "--quiet"]
    argv += ["--project", project]
    return argv


_NO_PROJECT_MSG = (
    "refusing to tear down {what} with no --project. `gcloud` with no `--project` falls back to whatever the "
    "ambient `gcloud config` names, which is a machine-local setting no record and no caller controls — so the "
    "delete would land in an arbitrary project. Two tenants legitimately run same-named services "
    "(custodian-session, mnem-web), so this is not a theoretical mismatch. Put `project` on the record, or pass "
    "project= explicitly.")


def resolve_project(record: dict, project: Optional[str]) -> str:
    """The project a teardown of `record` may target — the RECORD is the authority, and a disagreeing caller is
    REFUSED (#437 review).

    Before this existed, `project` came from the caller's closure alone and the record had no `project` field to
    check it against, so nothing could tell "tear down mnembyte's custodian-session" from "tear down the OTHER
    tenant's custodian-session" — same service name, different project, and only the closure said which. Two
    tenants running same-named services is the normal case here, not a contrived one.

    Four cases, and the refusals are the point:
      · both agree                     → that project.
      · record has it, caller silent   → the record's. The record is what was actually deployed.
      · they DISAGREE                  → REFUSE. One of the two is wrong about which tenant this is, and a
                                         delete is not the place to find out which.
      · neither names one              → REFUSE. Falling through to the ambient `gcloud config` project is the
                                         blast radius, not a default.
    """
    on_record = record.get("project")
    on_record = on_record.strip() if isinstance(on_record, str) else None
    caller = project.strip() if isinstance(project, str) else None
    if on_record and caller and on_record != caller:
        raise TeardownError(
            f"REFUSING teardown: this record says its resource lives in project {on_record!r}, but the teardown "
            f"was invoked against {caller!r}. These are different tenants. Same-named services across tenants "
            f"(custodian-session, mnem-web) are normal, so proceeding on the caller's word would delete the "
            f"wrong tenant's live service. Reconcile the record with the caller before retrying "
            f"(record={record.get('provider_ref')!r}).")
    # NOTE for a future reader (and recorded because a mutation test proved it): this `or` order is EXPRESSIVE,
    # not load-bearing. Past the refusal above, either one side is empty or the two are equal, so
    # `caller or on_record` computes the identical value — swapping them is a no-op, and no test can distinguish
    # it. The refusal is what makes the record authoritative; do not read safety into the order here.
    resolved = on_record or caller
    if not resolved:
        raise TeardownError(_NO_PROJECT_MSG.format(what=f"record {record.get('provider_ref')!r}"))
    return resolved


def teardown_plan(record: dict, *, project: Optional[str] = None,
                  region: Optional[str] = None) -> Tuple[list, list]:
    """The ordered commands that tear down the resource `record` describes, plus any warnings — PURE.

    Returns `(argvs, warnings)`. An empty `argvs` with a warning is a legitimate outcome, not a failure: an
    App Engine `default` service is genuinely un-deletable, and reporting that is more useful than issuing a
    command certain to fail.

    Dispatches on `platform_of`, so a record filed before the `platform` field existed reads as Cloud Run —
    which it was, since that was the only arm.

    The project is RESOLVED AND CROSS-CHECKED first (`resolve_project`), before any argv is built, so a
    wrong-tenant teardown is refused rather than assembled. Being pure, this whole function is also the
    validation wall `make_platform_teardown` runs before it issues anything."""
    project = resolve_project(record, project)
    platform = platform_of(record)
    if platform == "cloud_run":
        svc = record.get("provider_ref") or record.get("name")
        return [gcloud_delete_cloudrun_argv(service=svc, region=region or _region_of(record),
                                            project=project)], []

    if platform != "app_engine":
        raise TeardownError(f"no teardown arm for platform {platform!r} on record "
                            f"{record.get('provider_ref')!r}")

    raw_service = record.get("ae_service")
    if not raw_service:
        raise TeardownError(
            f"App Engine record {record.get('provider_ref')!r} carries no ae_service, so there is nothing "
            f"addressable to tear down — the record builder requires it precisely so teardown can work")
    # Normalized ONCE, here, so the `default` refusal below and every argv built after it compare and emit the
    # same canonical value — `"Default"` must not read as a deletable service (#437 review).
    service = normalize_service_name(raw_service, what="App Engine service")

    argvs, warnings = [], []
    version = record.get("ae_version")
    ae_env = record.get("ae_env")
    is_default = service == DEFAULT_AE_SERVICE

    # FLEX first: releasing the held VM is the act with a cost attached, and it is safe even if the
    # service delete below then fails for an unrelated reason.
    if ae_env == "flex":
        if version:
            argvs.append(gcloud_stop_appengine_version_argv(service=service, version=version,
                                                            project=project))
        else:
            warnings.append(
                f"App-Engine-FLEX service {service!r} has no ae_version on its record, so its VM cannot be "
                f"stopped by version — it holds >=1 instance continuously, so confirm the delete below "
                f"actually released it (`gcloud app versions list --service={service}`)")

    if is_default:
        warnings.append(
            f"refusing to delete the App Engine `default` service in {project} — App Engine "
            f"cannot delete it, and it carries live traffic that is very likely NOT this app's. Its versions "
            f"were stopped where a version id was known; the service itself stays.")
        if ae_env != "flex" and version:
            # STANDARD + `default`: WARN, do not issue. Standard scales to zero, so stopping its versions buys
            # nothing — and `default` is the one service where a failed command is most confusing, because the
            # operator is already being told the service is untouchable. This is the same delete-refusal
            # principle the rest of this module applies (#437 review): where an act is both pointless and likely
            # to be refused by the platform, say so instead of issuing it. Flex is the exception ABOVE, and it
            # is not for appearances — there the stop is what releases a VM that is genuinely costing money.
            warnings.append(
                f"not stopping version {version!r} of the App-Engine-STANDARD `default` service either: "
                f"Standard scales to zero, so the stop releases nothing, and `default` carries traffic that is "
                f"very likely another tenant's. If you truly want that version stopped, it is an explicit "
                f"operator act: gcloud app versions stop {version} --service=default --project={project}")
        return argvs, warnings

    argvs.append(gcloud_delete_appengine_service_argv(service=service, project=project))
    warnings.append(
        f"the App Engine APPLICATION in {project} is not deleted (App Engine has no such "
        f"operation — one app per project, one region, permanently). Only the {service!r} service is removed.")
    return argvs, warnings


def _region_of(record: dict) -> str:
    region = record.get("region") or record.get("location")
    if not region:
        raise TeardownError(
            f"Cloud Run record {record.get('provider_ref')!r} carries no region, and a Cloud Run delete is "
            f"regional — pass region= explicitly")
    return region


def make_platform_teardown(*, run: Callable[[list], Tuple[int, str]], project: Optional[str] = None,
                           region: Optional[str] = None,
                           on_warning: Optional[Callable[[str], Any]] = None,
                           dry_run: bool = False) -> Callable[[dict], dict]:
    """A `teardown(record) -> {argvs, warnings, outputs}` to hand `decommission(..., teardown=…)` or
    `decommission_app(..., teardown=…)`.

    `dry_run=True` returns the plan without running it — the honest way to show an operator exactly what a
    decommission would issue against a platform where one of the acts is irreversible. The returned callable
    CARRIES `.dry_run`, which is how `decommission` knows not to retire the record either: a dry run that
    permanently retired the record while touching no cloud was the worst version of this bug (#437 review,
    finding 5), and it happened because `dry_run` was known only to this closure.

    Warnings are surfaced through `on_warning` (and always returned), never swallowed: "the App Engine
    application itself survives" and "default was not deleted" are things the operator must actually learn,
    because both leave a live resource the footprint reconcile will keep reporting."""
    def teardown(record: dict) -> dict:
        # THE WALL — the whole plan is computed and validated BEFORE the first command is issued: project
        # cross-check, service-name validation, platform dispatch, the un-deletable-`default` refusal. Being
        # pure, `teardown_plan` cannot half-apply, so a record that is not safe to tear down raises with nothing
        # attempted. This is #450's shape (hoist every check above the first mutation) applied to the cloud side
        # of the same act; `decommission` supplies the book side by not retiring until this returns.
        argvs, warnings = teardown_plan(record, project=project, region=region)
        for w in warnings:
            if on_warning is not None:
                on_warning(w)
        outputs = []
        if not dry_run:
            for argv in argvs:
                rc, out = run(argv)
                outputs.append(out)
                if rc != 0:
                    raise TeardownError(
                        f"teardown command {' '.join(argv)} failed (rc={rc}): {(out or '')[-400:]} — this ran "
                        f"BEFORE the record was retired, so the record is still live and still accurate: the "
                        f"resource exists and the book says it does. Fix the cause and re-run the "
                        f"decommission; nothing is orphaned.")
        return {"argvs": argvs, "warnings": warnings, "outputs": outputs, "dry_run": dry_run}
    # Published on the callable so a caller that only sees `teardown` can still tell a dry run from a real one.
    # `decommission`/`decommission_app` READ this: an operator who sets dry_run here and nowhere else must not
    # get a run that is dry on the cloud and wet in the book.
    teardown.dry_run = dry_run
    return teardown


def subprocess_run(argv: Sequence[str]) -> Tuple[int, str]:  # pragma: no cover — real gcloud
    """The production `run` seam — the one place this module shells out."""
    import subprocess
    p = subprocess.run(list(argv), capture_output=True, text=True)  # noqa: S603 — argv built above
    return p.returncode, (p.stdout or "") + (p.stderr or "")
