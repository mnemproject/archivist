"""Decommission an app SAFELY — the inverse of the creator flow (docs/mnem-application-runtime.md).

The custodian's rule makes teardown safe by construction: an app's infra is EPHEMERAL (rebuildable from its
code book + the core media + chain), and the app must always push its durable state to the CORE store. So
decommission is: (1) the DURABILITY GATE — verify every book the app owns has its anchored root fully present
in the core durable store (nothing unpushed) BEFORE anything is torn down; (2) retire the app's ephemeral
infra; (3) retire the app's book registrations + the application record. Core/derived platform infra (the
shared media + index) is NEVER touched here — it is not this app's to remove.

Fail-closed: if durability can't be verified (no checker) or a book has unpushed content, decommission is
BLOCKED — the operator must push to core first, or pass `force=True` (a deliberate, recorded override). The
data itself is never deleted (it lives on the core media + chain); decommission retires the RECORDS + tears
down the app's compute. The actual cloud delete is an optional injected `teardown` (like commission's)."""
from __future__ import annotations

from typing import Any, Callable, Optional, Tuple


class DecommissionBlocked(Exception):
    """Raised when the durability gate fails — the app has unpushed core data, or durability is unverifiable,
    and `force` was not set. Nothing has been torn down (the gate runs before any change)."""


def decommission_app(stack: Any, *, app_id: str, signer: Any, committed_at: str,
                     is_book_durable: Optional[Callable[[dict], bool]] = None, force: bool = False,
                     teardown: Optional[Callable[[dict], Any]] = None, inventory: Any = None) -> dict:
    """Retire `app_id`: durability-gate its books, then retire its ephemeral infra + its registrations + the
    application record. `is_book_durable(book_registration) -> bool` proves a book's root is on the core store
    (inject the live impl over `physical.durability.audit_book_durability`; omit it and decommission BLOCKS
    unless `force`). `teardown(service_record)` optionally does the real cloud delete, and it runs BEFORE the
    record is filed retired (#437 review — see step 2). A dry teardown
    (`make_platform_teardown(..., dry_run=True)`, which publishes `.dry_run`) makes the whole sweep inert: no
    record is filed, so an operator previewing a decommission cannot permanently retire records while touching
    no cloud. Returns a summary. Raises `DecommissionBlocked` (before any change) if the gate fails."""
    dry_run = bool(getattr(teardown, "dry_run", False))
    from physical.app_fleet import EPHEMERAL, durability_of
    from physical.cloudrun import check_cloudrun_record
    from physical.commission import retire_with_teardown
    from physical.app_registry import (APPLICATION_YTYPE, build_application, build_book_registration,
                                        build_project, project_id_of, project_uuid)

    inv = inventory if inventory is not None else stack.inventory
    apps = inv.list_projects()   # sees BOTH project(kind=application) AND legacy application records
    # Per-project read (O(project), not O(all-books)): decommission scopes to ONE project's books, so read
    # only that project's grouped subfolder. The grouped dir is keyed by the record's `project_uuid`, and
    # the one book_registration builder always sets `project_uuid == project_uuid(<owning id>)` with
    # `app_id == <owning id>` — so this app's group key is `project_uuid(app_id)`. The residual
    # `app_id == app_id` filter is a harmless exact-match guard (the read already scopes to this project);
    # the status filter still drops retired regs (the per-project read returns every status).
    # ACTIVE books only. A `pooled` copy under this project is a channel already released to the custodian's
    # POOL (plan §7) — it no longer belongs to the project, holds nothing, and must stay reusable, so a
    # decommission neither gates on it nor retires it.
    regs = [r for r in inv.list_book_registrations(project_uuid=project_uuid(app_id))
            if r.get("app_id") == app_id and r.get("status", "active") not in ("retired", "pooled")]
    services = [s for s in inv.list_cloudrun_services() if s.get("commissioned_by") == app_id]

    # 1 · DURABILITY GATE — every book must have its durable state on core BEFORE we tear anything down.
    undurable, unverified = [], []
    for r in regs:
        if is_book_durable is None:
            unverified.append(r["book_uuid"])
        elif not is_book_durable(r):
            undurable.append(r["book_uuid"])
    if not force and (undurable or unverified):
        raise DecommissionBlocked(
            (f"books with unpushed core data: {undurable}; " if undurable else "")
            + (f"durability unverified (no checker) for: {unverified}; " if unverified else "")
            + "push to the core media+chain first, or pass force=True")

    # 2 · retire the app's EPHEMERAL infra (core/derived is never this app's to remove).
    #
    # THE ORDERING IS `physical.commission.retire_with_teardown`, CALLED — not restated. It used to be an
    # inline copy of it, with this comment naming `physical.commission.decommission` as the sequence it was
    # copying; two derivations of one rule, and the one an operator actually reaches (`ops/app.py
    # cmd_decommission`) was the copy. The copy had the teardown-before-file reversal and the `dry_run`
    # inference, and was MISSING the up-front vocabulary check: `check_cloudrun_record` ran inside
    # `file_cloudrun_service`, i.e. AFTER the delete, so a status the record type would refuse left the
    # resource gone, the book saying `active`, and no trace that a teardown had run.
    #
    # The checker is passed EXPLICITLY. `cloudrun_service` registers no `content.record_vocab` entry (its own
    # filer names its checker directly, which is that module's documented shape for a typed filer), so the
    # core's default registry lookup would find nothing and the new guard would be inert here — registered,
    # green, and checking nothing, which is the failure mode this whole pass exists to stop.
    retired_services, kept = [], []
    for s in services:
        if durability_of(s) == EPHEMERAL and s.get("status") != "retired":
            rec = {k: v for k, v in s.items() if k != "health"}   # health is a fleet annotation, not a field
            retire_with_teardown(
                rec, status="retired", teardown=teardown, dry_run=dry_run, check=check_cloudrun_record,
                # `file_cloudrun_service` anchors itself, so the core never does — see its docstring.
                file=lambda r: inv.file_cloudrun_service(r, signer=signer, committed_at=committed_at))
            retired_services.append(s["provider_ref"])
        else:
            kept.append(s["provider_ref"])

    # A DRY sweep stops here having written nothing at all. Steps 3 and 4 retire the book registrations and the
    # owning record, and a "preview" that did those while issuing no cloud delete would leave the app
    # unreachable and its infra live — the strictly worse half of both worlds (#437 review, finding 5).
    if dry_run:
        return {"app_id": app_id, "retired_services": retired_services, "kept_services": kept,
                "retired_books": [r["book_uuid"] for r in regs],
                "durability": "forced" if force else "verified",
                "application_retired": False, "dry_run": True}

    # 3 · retire the book registrations (the data persists on core; the app no longer owns the books)
    for r in regs:
        # carry the fields the registration already had (its namespace, role, origin stamps and archive
        # lifecycle + history, O17 R3) — a retire changes the status, nothing else about the record
        inv.file_book_registration(
            build_book_registration(r["book_uuid"], r["channel_id"], app_id,
                                    purpose=r.get("purpose", ""), status="retired",
                                    **{k: r[k] for k in ("namespace_channel", "role", "origin_request",
                                                         "origin_requester", "namespace_pending",
                                                         "lifecycle", "history")
                                       if r.get(k) is not None}),
            signer=signer, committed_at=committed_at)

    # 4 · retire the owning record IN THE TYPE IT WAS FILED UNDER (list_projects normalizes both): a pre-unify
    #     app filed as a legacy `application` record → file_application; a native project (incl. an installed
    #     app, kind=application) → file_project. The owning type was defined in the book at install time, so no
    #     re-define is needed — and filing the OTHER type would fail (its schema isn't defined in this book).
    app = next((a for a in apps if project_id_of(a) == app_id), None)
    if app is not None:
        dn = app.get("display_name", app_id)
        _fields = dict(kind=app.get("kind", "application"), status="retired", owner=app.get("owner"))
        # Retire the owning record in EVERY type that has one, so NOTHING is left active. list_projects dedups
        # (native wins), so `app` is the native project when one exists → retire it via file_project; AND a
        # legacy `application` record if one exists (a pre-unify app, or a re-install straddling the rename) →
        # file_application. Each file_* runs only when that type's record — hence its book-local schema — is
        # present, so neither raises "no schema for ytype".
        has_legacy = any(a.get("app_id") == app_id for a in inv.list_applications())
        if app.get("ytype") != APPLICATION_YTYPE:
            inv.file_project(build_project(app_id, dn, **_fields), signer=signer, committed_at=committed_at)
        if has_legacy:
            inv.file_application(build_application(app_id, dn, **_fields),
                                 signer=signer, committed_at=committed_at)

    return {"app_id": app_id, "retired_services": retired_services, "kept_services": kept,
            "retired_books": [r["book_uuid"] for r in regs],
            "durability": "forced" if force else "verified",
            "application_retired": app is not None, "dry_run": False}


def build_decommission_teardown(*, execute: bool, project: Optional[str] = None,
                                region: Optional[str] = None,
                                run: Optional[Callable[[list], Tuple[int, str]]] = None,
                                emit: Callable[[str], Any] = print) -> Callable[[dict], dict]:
    """The `teardown(record) -> dict` an operator-driven decommission hands to `decommission_app(...,
    teardown=…)`, built from the platform-aware `physical.service_teardown.make_platform_teardown` and wrapped
    to EMIT the exact `gcloud` deletes each record would (or did) issue.

    **DRY-RUN IS THE DEFAULT** — `dry_run = not execute`. Without `execute`, `make_platform_teardown` issues no
    command, and because `decommission_app` reads the published `.dry_run`, the WHOLE sweep files nothing: a
    decommission is a safe PREVIEW that prints precisely what `--execute` would delete, changing neither cloud
    nor book. This closes the gap this builder exists for — before it, the operator entry point injected NO
    teardown at all (`ops/app.py cmd_decommission`), so a decommission retired the book records while leaving
    the App Engine / Cloud Run infra up and billing. The teardown STILL runs before any record is filed
    (`decommission_app` step 2), so a delete that fails aborts with the record active and true.

    `project`/`region` are OPTIONAL operator overrides passed straight to `make_platform_teardown`. Since #458
    PR 2e, `commission_cloudrun` STAMPS both onto the `cloudrun_service` record (when the caller knows them), so
    the common case needs no override: `make_platform_teardown` resolves the tenant from the record itself. The
    override remains for records filed before that landed (or by a call site that lacked the coordinates) —
    `make_platform_teardown` REFUSES to delete a resource whose tenant it cannot confirm (`resolve_project`: a
    delete is not the place to guess which tenant), so teardown of a coordinate-less record safely REFUSES
    rather than deletes — surfaced, not silent. The override lets an operator supply the coordinates for this
    decommission; `resolve_project` still cross-checks and refuses on a DISAGREEMENT with a record that does
    name a project.

    `run` (the gcloud subprocess seam) and `emit` (the line printer) are injected so this is exercised fully
    offline; the live defaults are `service_teardown.subprocess_run` and `print`. `.dry_run` is republished on
    the returned callable because that attribute — not the closure — is how `decommission_app` learns a dry
    run must file nothing (the #437 finding-5 contract)."""
    from physical.service_teardown import make_platform_teardown, subprocess_run
    base = make_platform_teardown(run=run or subprocess_run, project=project, region=region,
                                  dry_run=not execute, on_warning=lambda w: emit(f"  ⚠ {w}"))

    def teardown(record: dict) -> dict:
        result = base(record)
        tag = "WOULD DELETE" if result.get("dry_run") else "DELETED"
        for argv in result.get("argvs", ()):
            emit(f"  [{tag}] {' '.join(argv)}")
        if not result.get("argvs"):
            # A legitimate outcome, not a failure: an App Engine `default` service is un-deletable, so the plan
            # is empty and the reason rode out through `on_warning` above — name the record so the log ties them.
            emit(f"  (no delete command for {record.get('provider_ref')!r} — see the warning above)")
        return result

    teardown.dry_run = base.dry_run
    return teardown
