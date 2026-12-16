"""Infra attribution — every custodian server-side service is tracked to WHICH application commissioned it.

The rule (operator directive, docs/mnem-application-runtime.md §5): all of a custodian's server-side infra
lives as `cloudrun_service` (or `service`) records, and each record says which app it belongs to — so the
custodian can always answer "what did this app commission, and what is it costing me?". Two service records
are the custodian's SHARED DEFAULTS, stood up in this order and reused by every app:

  1. **media** — the content gateway (sealed bytes by kuri, HLS/segment serving);
  2. **index**  — the master index API (path→kuri projection, rebuildable from chain + GCS).

New apps bind to these shared defaults by default (their data book's `channel_config` points its
`media_endpoint`/`index_endpoint` at them — many apps → one endpoint). An app creator MAY commission its OWN
infra when the shared services genuinely can't serve it — but only through a custodian grant (a `run_service`
/ `publish_application` request, complex asks negotiated via the request book's `message` kind), and the new
service is filed with `commissioned_by=<app_id>` + `shared=False`, so the attribution stays complete.

This module is the read side: classify + roll up the records into the ledger the custodian reviews."""
from __future__ import annotations

from typing import Any, Optional

# `commissioned_by` sentinel for the custodian's shared platform infra (not owned by any one app).
PLATFORM = "platform"
# the two shared default services every app reuses, in stand-up order: media FIRST, then index.
SHARED_DEFAULTS = ("media", "index")


def is_shared(rec: dict) -> bool:
    """True if this service is shared default infra any app binds to. Explicit `shared` wins; otherwise a
    media/index service commissioned by the platform is shared by convention."""
    if rec.get("shared") is not None:
        return bool(rec["shared"])
    return rec.get("service_kind") in SHARED_DEFAULTS and rec.get("commissioned_by", PLATFORM) == PLATFORM


def commissioned_by(rec: dict) -> Optional[str]:
    """Which app commissioned this service — an app_id, `PLATFORM` for the shared defaults, or None if the
    record predates attribution (UNATTRIBUTED — surfaced by `unattributed` so the gap gets closed)."""
    return rec.get("commissioned_by")


def unattributed(services: Any) -> list:
    """Services with NO `commissioned_by` — the attribution gaps. The directive is that (near) every service
    is tracked to an app or the platform; this is the list the custodian must close."""
    return [s for s in services if not s.get("commissioned_by")]


def shared_defaults(services: Any) -> list:
    """The shared platform infra (media, index, …) apps bind to — the default data gate."""
    return [s for s in services if is_shared(s)]


def infra_for_app(services: Any, app_id: str) -> list:
    """Every service THIS app commissioned for itself (`commissioned_by == app_id`) — its own infra footprint,
    the app-specific services beyond the shared defaults. This is what a decommission of the app must clean up."""
    return [s for s in services if s.get("commissioned_by") == app_id]


def infra_ledger(services: Any) -> dict:
    """Roll the custodian's `cloudrun_service` records into the attribution ledger:

      {"shared":       [<shared default services>],
       "by_app":       {app_id: [<services that app commissioned>]},
       "unattributed": [<services with no commissioned_by — the gaps to close>]}

    Every running service should appear under exactly one of `shared` / `by_app` (attributed) — anything in
    `unattributed` is infra whose commissioning app is unknown, which the directive says to eliminate."""
    shared, by_app, gaps = [], {}, []
    for s in services:
        owner = s.get("commissioned_by")
        if is_shared(s):
            shared.append(s)
        elif owner and owner != PLATFORM:
            by_app.setdefault(owner, []).append(s)
        else:
            gaps.append(s)
    return {"shared": shared, "by_app": by_app, "unattributed": gaps}
