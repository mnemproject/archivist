"""The custodian's FLEET view — everything it runs, organized by APPLICATION (docs/mnem-application-runtime.md).

The custodian's principal book is the control plane for a fleet of applications: SYSTEM apps (`operator`,
`arann` — the operator's own books + the custodian devops books, including the CORE media server + index) and
OPERATOR apps (loops, notes, …). This module is the READ-SIDE organizer that rolls the scattered records —
`application`, `book_registration`, `cloudrun_service` — into ONE coherent per-app footprint + a fleet summary,
so the custodian loop can supervise system-level AND operator-app-level infra uniformly.

DURABILITY is the load-bearing classification (the operator's rule: "the media server is the core repo of
non-losable data; application infra is temp — it's the app's job to always push to chain + core media"):

  • **core**      — holds the ONLY copy of non-losable data. The media server (sealed blobs). Losing it loses
                    content. The durability audit (`physical.durability`) is the safety net that keeps every
                    book's closure present here.
  • **derived**   — rebuildable from core + chain (no unique data). The index (path→kuri projection). Losing
                    it costs a rebuild, never data.
  • **ephemeral** — an app's own compute, rebuildable from its CODE book + core media + chain. A runtime
                    service, a relay. Losing it is a redeploy. The app MUST push durable state to core, so
                    its ephemeral infra is always safe to tear down (that is what makes decommission safe).

Pure functions over records the caller reads from the book — no chain, no I/O — so the fleet view is testable
and the same shape for system apps and operator apps (the generic ability)."""
from __future__ import annotations

from typing import Any, Optional

from .app_registry import SYSTEM_APPS, app_uuid, project_id_of
from .infra import PLATFORM, is_shared

# durability classes, most-durable first (see the module docstring).
CORE, DERIVED, EPHEMERAL = "core", "derived", "ephemeral"
DURABILITY = (CORE, DERIVED, EPHEMERAL)

# default durability BY service_kind when a record carries no explicit `durability` — the media server is the
# core store-of-record; the index is a rebuildable projection; everything else is app compute (ephemeral).
_DEFAULT_DURABILITY = {"media": CORE, "index": DERIVED}

# the custodian devops SYSTEM app owns the shared platform infra (the core media server + the index) — so
# unattributed/platform-shared services roll up under exactly ONE app, not every system app.
PLATFORM_OWNER = "arann"  # rebrand-ok: app_id, NOT the skill name — app_uuid() is a uuid5 OVER app_id, so renaming it re-keys the store


def _owns(app_id: str, service: dict) -> bool:
    """Does `app_id` own `service`? Its explicit `commissioned_by`, OR — for the platform-owner system app —
    the shared platform infra (commissioned_by=PLATFORM, or a bare media/index with no owner yet)."""
    by = service.get("commissioned_by")
    if by == app_id:
        return True
    if app_id == PLATFORM_OWNER and (by == PLATFORM or (by is None and is_shared(service))):
        return True
    return False


def durability_of(service: dict) -> str:
    """The durability class of a service record — an explicit `durability` field wins; otherwise derived from
    `service_kind` (media→core, index→derived, else ephemeral). So an app's runtime is ephemeral by default,
    the shared media is core, and a custom record can override (e.g. an app that legitimately holds core data
    of its own must SAY so, and then the durability audit must cover it)."""
    d = service.get("durability")
    if d in DURABILITY:
        return d
    return _DEFAULT_DURABILITY.get(service.get("service_kind"), EPHEMERAL)


def is_system_app(app_id: Optional[str]) -> bool:
    """True for the built-in system apps (operator, arann) — the custodian's OWN infra, not an operator app."""
    return app_id in SYSTEM_APPS or app_id == PLATFORM


def app_footprint(app_id: str, *, applications: Any = (), book_registrations: Any = (),
                  services: Any = (), app_runtimes: Any = (), health: Any = ()) -> dict:
    """Everything ONE application consists of, rolled up from the custodian's records:

      {app_id, app_uuid, system, application (the record|None),
       books:    [book_registration, …],
       services: [{**service, durability, health}, …],
       runtimes: [app_runtime, …],
       durability: {core: n, derived: n, ephemeral: n},
       health: <worst status across the app's services>}

    The per-app answer to "what is this app, what does it own, what can I lose vs never lose, and is it up?".
    `health` is an optional list of `service_health` records (keyed by provider_ref) to annotate + roll up."""
    from .service_health import UNKNOWN, worst
    # key on project_id_of so BOTH native `project` records (incl. installed apps, kind=application) AND
    # legacy `application` records / book_registrations resolve — the caller may feed either (list_projects).
    app = next((a for a in applications if project_id_of(a) == app_id), None)
    books = [r for r in book_registrations if project_id_of(r) == app_id]
    health_by_ref = {h.get("provider_ref"): h.get("status") for h in health}
    svcs = [{**s, "durability": durability_of(s),
             "health": health_by_ref.get(s.get("provider_ref"), UNKNOWN)}
            for s in services if _owns(app_id, s)]
    runtimes = [rt for rt in app_runtimes if rt.get("app_id") == app_id]
    dur: dict = {CORE: 0, DERIVED: 0, EPHEMERAL: 0}
    for s in svcs:
        dur[s["durability"]] += 1
    return {"app_id": app_id, "app_uuid": app_uuid(app_id), "system": is_system_app(app_id),
            "application": app, "books": books, "services": svcs, "runtimes": runtimes, "durability": dur,
            "health": worst(s["health"] for s in svcs)}


def fleet(*, applications: Any = (), book_registrations: Any = (), services: Any = (),
          app_runtimes: Any = (), health: Any = ()) -> dict:
    """The WHOLE fleet, organized by application — the custodian loop's supervision surface:

      {apps: {app_id: app_footprint, …},
       system_apps: [app_id, …], operator_apps: [app_id, …],
       shared_core: [service, …],                 # the non-losable store-of-record (media)
       health: <worst status across the whole fleet>,
       unattributed_books: [reg, …],              # books with an app_id no application record backs
       namespace_books: {namespace_channel: [reg, …]},  # books IN a namespace with NO project (D7) —
                                                  # attributed to their namespace, never "unattributed"
       orphan_services: [service, …],             # services with no commissioned_by (attribution gap)
       unlinked_services: [service, …]}           # services with no code_book (provenance gap)

    Every app_id seen in ANY record (application, book_registration, service) gets a footprint — including
    the system apps — so nothing the custodian runs is outside the view. `health` (optional service_health
    records) rolls up per app + fleet-wide."""
    from .service_health import worst
    seen = {project_id_of(a) for a in applications}
    seen |= {project_id_of(r) for r in book_registrations}
    seen |= {s.get("commissioned_by") for s in services if s.get("commissioned_by")}
    seen |= set(SYSTEM_APPS)
    seen.discard(None)
    seen.discard(PLATFORM)   # platform-shared infra rolls up under the system apps' footprints, not its own

    apps = {aid: app_footprint(aid, applications=applications, book_registrations=book_registrations,
                               services=services, app_runtimes=app_runtimes, health=health)
            for aid in sorted(seen)}
    known_app_ids = {project_id_of(a) for a in applications} | set(SYSTEM_APPS)
    # A book in a namespace with no project (book_registration 1.4.0, NS2b) is attributed to its NAMESPACE: it
    # belongs somewhere, so it is not a gap for operator-status or the build panel to flag.
    namespace_books: dict = {}
    for r in book_registrations:
        if project_id_of(r) is None and r.get("namespace_channel") is not None:
            namespace_books.setdefault(r["namespace_channel"], []).append(r)
    projectless = {id(r) for regs in namespace_books.values() for r in regs}
    return {
        "apps": apps,
        "system_apps": sorted(a for a in apps if apps[a]["system"]),
        "operator_apps": sorted(a for a in apps if not apps[a]["system"]),
        "shared_core": [s for s in services if is_shared(s) and durability_of(s) == CORE],
        "health": worst(apps[a]["health"] for a in apps),
        "unattributed_books": [r for r in book_registrations
                               if project_id_of(r) not in known_app_ids and id(r) not in projectless],
        "namespace_books": namespace_books,
        "orphan_services": [s for s in services if not s.get("commissioned_by") and not is_shared(s)],
        # The SECOND gap class, and a different question from `orphan_services`. That one is about
        # ATTRIBUTION — which app commissioned this infrastructure — and shared platform defaults (media,
        # index) legitimately answer it with `shared`, so they are excluded. This one is about PROVENANCE:
        # a filed service carrying no `code_book` is running code that no codebook in the ledger accounts
        # for — "running code nobody approved". Every service runs something, so nothing is excluded here:
        # a shared platform service with no codebook edge is exactly as unaccounted-for as an app's, and
        # excluding it would hide the largest, longest-lived services from the audit that exists to find
        # them. Expected to be non-empty until the fleet is re-filed: the edge is additive, records predate
        # it, and a missing one is deliberately never defaulted (physical.cloudrun).
        "unlinked_services": [s for s in services if not s.get("code_book")],
    }
