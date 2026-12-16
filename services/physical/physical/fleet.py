"""The services & applications WINDOW — who runs what, who asked for what, and control
(docs/cloud-orchestration-plan.md §4; the operator's fleet-visibility requirement).

Two views over data that already exists — no new state:

- **The CUSTODIAN's fleet** (`custodian_fleet`): every managed service/application they run (Cloud Run
  or App Engine — see `physical.cloudrun`), from
  their inventory's `cloudrun/` records — status, ingress tier, owner, endpoints, request lineage.
  The whole fleet in one list; the footprint reconcile is its honesty check (orphans/stale).
- **An OPERATOR's own services** (`member_services`): what THEY initiated + its state, derived from
  the REQUEST BOOK (the one surface a member can read): their run_service / stop_service /
  resume_service / publish_application requests, grouped by target, latest per target, with the
  `result` the fulfilment attached (endpoints). Control is REQUESTS: `stop_request` / `resume_request`
  are new request yObjs the custodian's loop fulfils — a member never touches Cloud Run directly.
"""
from __future__ import annotations

from typing import Any, Optional

from .cloudrun import platform_of
from .requests import REQUEST_KINDS, build_request, canonical_kind

# The service request kinds that surface in a member's services WINDOW (grouped by target).
# Every entry MUST be a real REQUEST_KINDS member — the assertion below is the anti-drift guard (a kind
# named here but absent from REQUEST_KINDS can never be filed, so it would silently match nothing).
# The legacy names (run_service, publish_application) were retired in Phase 4; `member_services` filters on
# `canonical_kind(kind)`, so a HISTORICAL run_service/publish_application request still resolves into this
# window (append-only history keeps its legacy string).
ORCHESTRATION_KINDS = ("deploy_service", "expose_service", "stop_service", "resume_service")
assert set(ORCHESTRATION_KINDS) <= set(REQUEST_KINDS), (
    f"ORCHESTRATION_KINDS has non-request kinds: {set(ORCHESTRATION_KINDS) - set(REQUEST_KINDS)}")


def custodian_fleet(inventory: Any, *, status: Optional[str] = None) -> list:
    """Every cloud-run service/application this custodian runs (their WINDOW): the `cloudrun/`
    records, applications (public_host) first, then by name. Filter with `status=`."""
    recs = inventory.list_cloudrun_services(status=status)
    return sorted(recs, key=lambda r: (0 if r.get("public_host") else 1,
                                       r.get("service_kind") or "", r.get("name") or ""))


def fleet_summary(records: list) -> dict:
    """The panel's one-line shape: counts by status + tier + PLATFORM.

    `by_platform` is here because the platforms cost differently AT REST: a Cloud Run service and an
    App-Engine-STANDARD service both scale to zero, while an App-Engine-FLEX service holds >=1 VM
    continuously. A fleet panel that cannot tell them apart cannot show where idle spend goes. Read through
    `platform_of`, so records filed before the field existed count as `cloud_run` rather than `?`."""
    out = {"total": len(records), "by_status": {}, "by_ingress": {}, "by_platform": {}, "applications": 0}
    for r in records:
        out["by_status"][r.get("status", "?")] = out["by_status"].get(r.get("status", "?"), 0) + 1
        out["by_ingress"][r.get("ingress", "?")] = out["by_ingress"].get(r.get("ingress", "?"), 0) + 1
        plat = platform_of(r)
        out["by_platform"][plat] = out["by_platform"].get(plat, 0) + 1
        if r.get("public_host"):
            out["applications"] += 1
    return out


def member_services(request_book: Any, requester: str) -> list:
    """What `requester` initiated, from the request book they can read: one entry per target —
    the LATEST orchestration request for it (stop supersedes run in the view), carrying status,
    params, and the fulfilment's `result` (endpoints). This is the member's window AND their
    audit trail — it never requires reading the custodian's inventory."""
    mine = [r for r in request_book.list_requests()
            if r.get("requester") == requester and canonical_kind(r.get("kind") or "") in ORCHESTRATION_KINDS]
    # `list_requests` orders by leaf PATH = requests/<YYYY-MM>/<DD>/<uuid>, and the uuid is a
    # content hash with NO time component — so same-day requests to a target arrive in arbitrary
    # order and a naive last-wins would pick the wrong one (a stopped service could show running).
    # Sort by the ASSERTED time (created_at) first, so "latest per target" is truly the latest;
    # ties (same-resolution created_at) fall back to uuid for determinism. Give the ops layer a
    # sub-day `created_at` (ops/services.py) so a same-day run→stop orders correctly.
    mine.sort(key=lambda r: (r.get("created_at") or "", r.get("uuid") or ""))
    latest: dict = {}
    for r in mine:                                   # sorted chronologically — last (latest) wins
        latest[r.get("target")] = r
    out = []
    for target, r in latest.items():
        out.append({"target": target, "kind": r.get("kind"), "status": r.get("status"),
                    "params": r.get("params") or {}, "result": r.get("result") or {},
                    "created_at": r.get("created_at"), "request_uuid": r.get("uuid")})
    return sorted(out, key=lambda e: e["created_at"] or "", reverse=True)


def stop_request(target: str, requester: str, *, created_at: str) -> dict:
    """The member's STOP control — a `stop_service` request yObj to file into the custodian's
    request book (locally via `file_request`, remotely via the `request` ingest filer). `target`
    = the service's provider_ref (from their window's `result`)."""
    return build_request("stop_service", target, requester, created_at=created_at)


def resume_request(target: str, requester: str, *, created_at: str) -> dict:
    """The member's RESUME control — the inverse of `stop_request`: a `resume_service` request yObj
    to bring a suspended service back. `target` = the service's provider_ref (from their window's
    `result`), same as the stop it reverses."""
    return build_request("resume_service", target, requester, created_at=created_at)
