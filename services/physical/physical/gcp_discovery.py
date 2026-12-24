"""GCP footprint DISCOVERY — the live listing half of the cloud-footprint audit.

`physical.footprint` reconciles a DISCOVERED footprint against the book. This module is where that
discovered footprint comes from: read-only `gcloud … list --format=json` calls over one project, normalized
into the `[{kind, id}]` vocabulary the reconcile consumes.

**IT LIVES HERE, NOT IN `ops/`, AND THAT IS THE WHOLE POINT OF THIS MODULE'S EXISTENCE.** It used to be
defined inside `ops/cloud-footprint.py`. `ops/` has no `__init__.py`, resolves via PEP-420 only when the
repo ROOT is on `sys.path`, and is never staged into a deployed image — so anything importing
`ops.cloud_footprint` passes every test run from a checkout and 501s in production with
`No module named 'ops'` (`skills/mnem-custodian-console-testing/SKILL.md` item 2 records exactly that
failure, from `from ops.kilai import _build_stacks`). The custodian toolbox now runs the audit LIVE
(`custodian_toolbox.tools.audit`), so the discovery had to become importable from an installed package.
The CLI imports it back from here, so there is ONE implementation of "what did we discover" rather than a
copy per consumer that can silently disagree about what the audit saw.

**THE `gcloud` SHELLING IS AN INJECTED SEAM** (`run(argv) -> (rc, stdout, stderr)`), the same discipline
`physical.appengine` / `physical.service_teardown` already use, so `discover_gcp` is testable without
gcloud and the one impure line is `live_gcloud_runner`'s subprocess call. The seam returns stdout and
stderr SEPARATELY rather than the combined text `service_teardown.subprocess_run` returns: this path parses
stdout as JSON and reads stderr for the one absence marker below, and combining them would feed gcloud's
progress chatter into `json.loads`.

**A FAILED LIST IS NOT AN EMPTY ONE.** `discover_gcp` returns `(discovered, errors)`; a caller that reads a
listing failure as "nothing there" turns a populated project into a clean bill of health. Every consumer
must refuse a verdict while `errors` is non-empty (the CLI exits 2; `custodian_toolbox.tools.audit` refuses
to open a run at all — an immutable record of a discovery that did not happen is worse than no record).
"""
from __future__ import annotations

import json
import os
import re
from typing import Any, Callable, Optional


def normalize_gcp(raw: dict) -> list:
    """Turn parsed `gcloud … --format=json` output (keyed by resource type) into the normalized
    `[{kind, id}]` the reconcile consumes. PURE — testable without gcloud."""
    out: list = []
    for b in raw.get("buckets", []):
        name = b.get("name") if isinstance(b, dict) else str(b)
        if name:
            out.append({"kind": "bucket", "id": name if str(name).startswith("gs://") else f"gs://{name}"})
    for a in raw.get("addresses", []):
        if a.get("address"):
            out.append({"kind": "static_ip", "id": a["address"]})
    for i in raw.get("instances", []):
        if i.get("name"):
            out.append({"kind": "vm", "id": i["name"]})
    for d in raw.get("disks", []):
        if d.get("name"):
            out.append({"kind": "disk", "id": d["name"]})
    for sa in raw.get("service_accounts", []):
        if sa.get("email"):
            out.append({"kind": "service_account_key", "id": sa["email"]})
    for fw in raw.get("firewall_rules", []):
        if fw.get("name"):
            out.append({"kind": "firewall_rule", "id": fw["name"]})
    for z in raw.get("dns_zones", []):
        zid = z.get("dnsName") or z.get("name")
        if zid:
            out.append({"kind": "dns_zone", "id": zid})
    for s_ in raw.get("run_services", []):
        # gcloud run services list --format=json: metadata.name = the canonical service id;
        # status.url = the run.app endpoint. Either matches a commissioned record's
        # provider_ref/endpoint; a live service matching NEITHER is an ORPHAN ("cloud run away").
        name = (s_.get("metadata") or {}).get("name") or s_.get("name")
        if name:
            out.append({"kind": "cloudrun_service", "id": name})
        url = (s_.get("status") or {}).get("url")
        if url and not name:
            out.append({"kind": "cloudrun_service", "id": url})
    for a_ in raw.get("app_services", []):
        # `gcloud app services list --format=json`: `id` is the App Engine SERVICE NAME ("default",
        # "mnembyte", …) and `name` is the fully-qualified "apps/<project>/services/<id>". The service
        # name is the canonical provider id here — it is what a `cloudrun_service` record on
        # platform="app_engine" carries as `ae_service`, and what teardown addresses
        # (`gcloud_delete_appengine_service_argv`). `physical.footprint._record_ids` includes
        # `ae_service`, so a correctly-filed App Engine service matches its record with no change to
        # the reconcile. The kind is `appengine_service` — the kind `physical.footprint.FILEABLE_KINDS`
        # already declares and two test modules already pin — NOT `cloudrun_service`: both file into
        # the same cloudrun/ area under one record type, but the DISCOVERY probe is a different one and
        # the report must name which probe saw the resource.
        sid = a_.get("id") or (str(a_.get("name") or "").rsplit("/", 1)[-1] or None)
        if sid:
            out.append({"kind": "appengine_service", "id": sid})
    return out


# `gcloud app services list` on a project that has never run `gcloud app create` EXITS NON-ZERO rather
# than printing `[]`. That is the one case where a non-zero exit means "there is genuinely nothing here",
# and it must be read as an EMPTY listing — otherwise every project without App Engine would trip the
# DISCOVERY-INCOMPLETE guard and the operator would learn to ignore it, which is the same end state as
# no guard. The distinction is drawn on the ABSENCE-OF-APPLICATION message specifically: anything else
# (auth, PERMISSION_DENIED, a disabled appengine.googleapis.com, a bad project) is a REAL failure and
# still goes into `errors`, because an App Engine service we could not list must never pass as absent.
# Deliberately narrow: an unrecognized message falls through to "error", so a new gcloud phrasing costs
# a false alarm (loud, fixable) rather than a false all-clear (silent, and exactly this issue's bug).
# `_AE_NOT_FOUND` is what gcloud 579 and 584 say (#531; the captured text is in the tests). A project that
# does not exist, or that the caller may not see, is worded differently ("does not have permission to access
# apps instance [X] (or it may not exist)") and stays an error. The first marker is an older gcloud's; the
# other two are defensive variants for phrasings this has not been observed to emit. They are safe in the
# direction that matters — a marker that never matches only costs the loud alarm — but do not read them as
# evidence gcloud says those words.
_AE_NOT_FOUND = re.compile(r"apps instance \[([^\]]+)\] not found: resource 'applications/\1' was not found")
_AE_NO_APPLICATION_MARKERS = (
    "does not contain an app engine application",
    "could not find application",
    "the app does not exist",
)


def appengine_app_absent(stderr: str, project: Optional[str] = None) -> bool:
    """True iff `stderr` is gcloud saying this project has NO App Engine application — a legitimately
    empty listing, not a discovery failure. With `project`, a not-found that names another one is not it.
    PURE — testable without gcloud."""
    s = (stderr or "").lower()
    m = _AE_NOT_FOUND.search(s)
    if m is not None:
        return project is None or m.group(1) == project.lower()
    return any(m in s for m in _AE_NO_APPLICATION_MARKERS)


# A listing gcloud calls successful (exit 0) while part of it could not be read. `gcloud compute … list` turns a
# denied or unreachable zone into the first WARNING and prints what is left, `[]` included; `gcloud run services
# list` prints the second for a region that did not answer. Read as complete, "not allowed to list the VMs" becomes
# "there are no VMs". `live_gcloud_runner` also asks compute to fail instead; this is what holds if it does not.
_PARTIAL_LISTING_MARKERS = ("some requests did not succeed", "list results may be incomplete")


def _reason(stderr: str, rc: int) -> str:
    """Why a listing failed: gcloud's text from its `ERROR:` (or partial-listing `WARNING:`) line up to the structured
    detail, then the detail's own `reason:`. The cause can be on either: compute puts only a title on the ERROR
    line, and an IAM text names the resource twice before it gets there. No such line: the last line."""
    lines = [ln.strip() for ln in (stderr or "").strip().splitlines() if ln.strip()]
    start = next((i for i, ln in enumerate(lines) if ln.startswith("ERROR:")), None)
    if start is None:
        start = next((i for i, ln in enumerate(lines) if any(m in ln.lower() for m in _PARTIAL_LISTING_MARKERS)), None)
    if start is None:
        return lines[-1][:500] if lines else f"exit {rc}"
    end = next((i for i in range(start, len(lines)) if lines[i].startswith("- '@type'")), len(lines))
    code = next((ln for ln in lines[end:] if ln.startswith("reason:")), None)
    return " ".join(lines[start:end])[:500] + (f" [{code}]" if code else "")


# The probes, as DATA: (raw key, gcloud argv prefix, the optional absence predicate). One tuple rather than
# a block of calls so a consumer (and a test) can see the whole surface the audit claims to cover, and so
# adding a probe is a row rather than an edit inside a function that also owns the error handling.
GCP_PROBES = (
    ("buckets", ["gcloud", "storage", "buckets", "list"], None),
    ("addresses", ["gcloud", "compute", "addresses", "list"], None),
    ("instances", ["gcloud", "compute", "instances", "list"], None),
    ("disks", ["gcloud", "compute", "disks", "list"], None),
    ("service_accounts", ["gcloud", "iam", "service-accounts", "list"], None),
    ("firewall_rules", ["gcloud", "compute", "firewall-rules", "list"], None),
    # NO `dns_zones` PROBE. Cloud DNS is not the DNS this estate uses — the custodian's domains live in
    # Cloudflare (`physical.publish.CloudflareZone`, `domain_mappings`) — so on a real tenant the API is
    # not enabled, and `gcloud dns managed-zones list` fails rather than returning an empty list.
    #
    # That failure is not survivable, and it is not cosmetic: `discover_gcp` collects it into `errors`,
    # `open_audit` turns a non-empty `errors` into `DiscoveryIncomplete`, and NO RUN IS FILED. So probing
    # for a service the estate does not use made the audit permanently un-openable — which is what it did
    # on the first live call against mnembyte.
    #
    # Removing the probe costs nothing the reconcile uses: `dns_zone` is in `NOT_MODELED_KINDS`, so a
    # discovered zone only ever became a `not_modeled` row — informational, never part of a verdict.
    #
    # This is deliberately a REMOVAL rather than a swallowed error. An `absent_when` predicate here would
    # read "the API is off, so there are no zones", which is an inference from a permission fact to a
    # world fact — exactly the confidently-empty read this whole audit chain exists to eliminate. Not
    # asking is honest; asking and ignoring the answer is not. If a tenant ever does run Cloud DNS, add
    # the probe back and model the kind properly.
    ("run_services", ["gcloud", "run", "services", "list", "--platform=managed"], None),
    # App Engine is region-pinned to the application, so this command takes no region flag — the
    # project IS the boundary, which is exactly the isolation assumption the rest of this file makes.
    ("app_services", ["gcloud", "app", "services", "list"], appengine_app_absent),
)


def live_gcloud_runner() -> Callable[[list], Any]:
    """The production `run` seam: `run(argv) -> (rc, stdout, stderr)`. The subprocess call is the only
    impure line in this module, so it is excluded from offline coverage."""

    def _run(argv: list) -> Any:  # pragma: no cover — the live subprocess; the pure body is tested
        import subprocess  # noqa: PLC0415,S404 — argv is a fixed list, never shell=True

        # compute: a zone that could not be read is a failure, not a shorter list. Verbosity: Cloud Run has no such
        # switch, only a warning, which a quieter gcloud config would hide. No stdin: with an API off, gcloud asks
        # whether to ENABLE it, and an audit never answers.
        p = subprocess.run(list(argv), capture_output=True, text=True, timeout=60,  # noqa: S603
                           check=False, stdin=subprocess.DEVNULL,
                           env={**os.environ, "CLOUDSDK_COMPUTE_ALLOW_PARTIAL_ERROR": "false",
                                "CLOUDSDK_CORE_VERBOSITY": "warning"})
        return p.returncode, (p.stdout or ""), (p.stderr or "")

    return _run


def _list(run: Callable[[list], Any], kind: str, args: list, project: str, errors: list,
          absent_when: Optional[Callable[[str, str], bool]] = None) -> list:
    """One `gcloud … list --project <p> --format=json`, through the injected `run` seam. Appends to
    `errors` (and returns `[]`) on any failure, so a caller can tell a failed listing from an empty one.

    `absent_when(stderr, project)` — an optional predicate naming the ONE non-zero exit that means the resource
    type genuinely does not exist in this project (see `appengine_app_absent`). It turns that exit into an
    empty listing; every other non-zero exit stays an error. An exit 0 that warns its listing is partial is an
    error too: what it did return is kept, and the error stops it from being read as the whole."""
    try:
        rc, stdout, stderr = run(list(args) + ["--project", project, "--format=json"])
        if rc != 0:
            if absent_when is not None and absent_when(stderr or "", project):
                return []
            errors.append((kind, _reason(stderr, rc)))
            return []
        if any(m in (stderr or "").lower() for m in _PARTIAL_LISTING_MARKERS):
            errors.append((kind, _reason(stderr, rc)))
        return json.loads(stdout or "[]")
    except Exception as e:  # noqa: BLE001 — a failed list is recorded, not swallowed
        errors.append((kind, f"{type(e).__name__}: {e}"))
        return []


def discover_gcp(project: str, *, run: Optional[Callable[[list], Any]] = None):
    """Enumerate the project's footprint via read-only `gcloud … list --format=json`. Returns
    `(discovered, errors)` where `errors` is `[(resource_type, reason)]` for each list that FAILED (a
    non-zero exit or exception — auth, a disabled API, a permission gap). **A failed list is NOT an empty
    one:** if gcloud can't list, the discovery is incomplete and the caller must NOT read the reconcile as
    clean — else a populated project whose listing silently failed would look empty and pass. Genuine
    emptiness (exit 0, `[]`) is not an error.

    `run` is the gcloud seam (`(argv) -> (rc, stdout, stderr)`); absent, the live subprocess runner."""
    run = run or live_gcloud_runner()
    errors: list = []
    raw = {key: _list(run, key, args, project, errors, absent_when)
           for key, args, absent_when in GCP_PROBES}
    return normalize_gcp(raw), errors
