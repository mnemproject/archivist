"""`list_deployments` and `assign_deployment_namespace` — every GCP deployment and the namespace it points to
(actants-and-invites design §9 and Q23, PR J).

**What a deployment is here.** A `cloudrun_service` record in the custodian's inventory book. App Engine services are
the SAME ytype (`platform: app_engine`, `platform_of` reads an absent platform as `cloud_run`), so one listing covers both.

**The namespace is DERIVED, never stored.** The record has `code_book` and `code_channel` but no namespace field. The
namespace is read from the ledger's registrations: the active namespace whose channel IS `code_channel`; failing that, the
namespace the code book's own active registration names (`namespace_channel`), since a code book normally lives on a
channel of its own, inside a namespace. A record with no `code_book` has no code channel, so it reads
"no code book, no namespace yet"; one whose code book is in no namespace reads "no namespace yet". Neither is ever
assigned by a guess.

**Q23: NOTHING HERE REFUSES A DEPLOY.** A deployment may have no namespace (at an archive's start most do). `deploy_service`
is untouched and refuses nothing for it; this module only shows them and offers the act that brings one under a namespace.

`list_deployments` is a READ: it writes nothing and takes no signer.

`assign_deployment_namespace` is a custodian chain write. It re-files the record with `code_book`/`code_channel` set.
`Inventory.file_cloudrun_service` MOVES the leaf to the code-book placement and retires its legacy twins in the same
commit; the tool then redelivers the record's copy to its owner and every actant over `code_channel`. The dry run (the
default) shows ALL of it (the record change, the path it lands on, the leaves retired, each redelivery recipient) and a
`plan_digest` over all of it; an apply carries that digest and is refused when the plan moved. The write is one commit,
pinned to the root read before it (`_pinned_anchor`), so an interleaved writer fails the apply instead of being clobbered.

Refused in the dry run, with the reason: a record with no `project_uuid` (it has no deployment placement, so nothing would
move and nothing could be delivered); a code book that is not an active registered code book, or whose channel is not the
one given; a code book registered in no active namespace; a deployment already under a code book (re-assigning rewrites
provenance, and a redeploy would move it back); and a target path already held by ANOTHER deployment (filing would overwrite
it, and that service would drop out of the ledger while still running).
"""
from __future__ import annotations

from typing import Any, Callable, Optional

from ..registry import tool
from .audit import _actor, _refuse_hand_stamped
from .deploy import platform_of
from .inventory import _inventory_cfg, live_inventory
from .onboarding import AnchorRaised, ConcurrentChange, _now_iso, _pinned_anchor, _settled, anchor_failure
from .reads import _ns_channel
from .seat_records import digest_of

NO_CODE_BOOK = "no code book, no namespace yet"
NO_NAMESPACE = "no namespace yet"


def _active(rows: Any) -> list:
    return [r for r in rows if r.get("status", "active") == "active"]


def namespace_of(record: dict, *, namespaces: list, books: list) -> dict:
    """`{namespace, namespace_channel, note}` for one deployment record. `namespace` is a path or None; `note` says why
    it is None (the label a custodian reads)."""
    if not record.get("code_book"):
        return {"namespace": None, "namespace_channel": None, "note": NO_CODE_BOOK}
    channel = _ns_channel(record.get("code_channel"))
    held = [n for n in namespaces if channel is not None and _ns_channel(n.get("channel_id")) == channel]
    if not held:
        for b in books:
            if b.get("book_uuid") == record["code_book"]:
                ns_ch = _ns_channel(b.get("namespace_channel"))
                held = [n for n in namespaces if ns_ch is not None and _ns_channel(n.get("channel_id")) == ns_ch]
                break
    if len(held) == 1:
        return {"namespace": held[0].get("path"), "namespace_channel": _ns_channel(held[0].get("channel_id")),
                "note": None}
    return {"namespace": None, "namespace_channel": None,
            "note": NO_NAMESPACE if not held else f"{NO_NAMESPACE} (ambiguous: {len(held)} namespaces match)"}


def _row(record: dict, ns: dict) -> dict:
    return {"uuid": record.get("uuid"), "service": record.get("service") or record.get("name"),
            "name": record.get("name"), "provider_ref": record.get("provider_ref"),
            "platform": platform_of(record), "project": record.get("project"), "region": record.get("region"),
            "status": record.get("status"), "endpoint": record.get("endpoint"),
            "code_book": record.get("code_book"), "code_channel": record.get("code_channel"),
            "namespace": ns["namespace"], "namespace_channel": ns["namespace_channel"],
            "no_namespace_yet": ns["namespace"] is None, "note": ns["note"]}


def list_deployments(*, inventory: Any) -> dict:
    """Every deployment in the inventory book (Cloud Run and App Engine), with its derived namespace. Writes nothing."""
    namespaces = _active(inventory.list_namespace_registrations())
    books = _active(inventory.list_book_registrations())
    rows = []
    for rec in inventory.list_cloudrun_services():
        rows.append(_row(rec, namespace_of(rec, namespaces=namespaces, books=books)))
    rows.sort(key=lambda r: (str(r["project"] or ""), str(r["region"] or ""), str(r["service"] or ""),
                             str(r["uuid"] or "")))
    return {"tool": "list_deployments", "deployments": rows,
            "counts": {"total": len(rows), "no_namespace_yet": sum(1 for r in rows if r["no_namespace_yet"])}}


class PlanMoved(RuntimeError):
    """The inventory changed between the dry run the custodian read and this apply."""


TOOL = "assign_deployment_namespace"


def _routed(reason: str) -> dict:
    return {"tool": TOOL, "status": "routed", "reason": reason}


def _find(inventory: Any, ref: str) -> tuple:
    """The ONE record named by `ref` (uuid, then provider_ref, then name), or a reason it is not exactly one."""
    recs = list(inventory.list_cloudrun_services())
    for field in ("uuid", "provider_ref", "name"):
        hits = [r for r in recs if r.get(field) == ref]
        if len(hits) == 1:
            return hits[0], None
        if len(hits) > 1:
            return None, f"{ref!r} names {len(hits)} deployments (by {field}); name one by its uuid"
    return None, f"no deployment is recorded as {ref!r}"


def _code_book_registration(books: list, code_book: str) -> Optional[dict]:
    for b in books:
        if b.get("book_uuid") == code_book:
            return b
    return None


def _plan(inventory: Any, *, service_ref: Any, code_book: Any, code_channel: Any,
          recipients_of: Callable[[dict], list]) -> tuple:
    """`(planned, refusal)`. `planned["plan"]` is exactly what an apply does; `planned["after"]` is the record it files."""
    if not (isinstance(service_ref, str) and service_ref.strip()):
        return None, "name the deployment (`service_ref`: its uuid, provider_ref or name)"
    if not (isinstance(code_book, str) and code_book.strip()):
        return None, "name the code book (its uuid) to assign"
    code_book = code_book.strip()
    rec, why = _find(inventory, service_ref.strip())
    if rec is None:
        return None, why
    label = rec.get("service") or rec.get("name") or rec.get("uuid")
    if not rec.get("project_uuid"):
        return None, (f"{label!r} has no project_uuid, so it has no deployment placement: nothing would move and no "
                      f"actant could be sent its copy. Re-deploy or re-file it with its project first")
    if rec.get("code_book"):
        return None, (f"{label!r} is already under code book {rec['code_book']!r}. Re-assigning would rewrite its "
                      f"provenance, a later redeploy would move it back, and the old namespace would keep a stale copy; "
                      f"this act only brings a deployment with no code book under one")
    namespaces = _active(inventory.list_namespace_registrations())
    books = _active(inventory.list_book_registrations())
    reg = _code_book_registration(books, code_book)
    if reg is None:
        return None, f"code book {code_book!r} is not an active registered book in this ledger; register it first"
    if not (reg.get("role") == "repo" or reg.get("purpose") == "code"):
        return None, f"book {code_book!r} is registered as {reg.get('role') or reg.get('purpose')!r}, not a code book"
    channel = _ns_channel(reg.get("channel_id"))
    if channel is None or channel <= 0:
        return None, f"the registration of {code_book!r} names no usable channel"
    if code_channel is not None and _ns_channel(code_channel) != channel:
        return None, (f"code book {code_book!r} is registered on channel {channel}, not {code_channel!r}; the "
                      f"channel is taken from the registration, so name none or the right one")
    ns_ch = _ns_channel(reg.get("namespace_channel"))
    home = [n for n in namespaces if ns_ch is not None and _ns_channel(n.get("channel_id")) == ns_ch]
    if len(home) != 1:
        return None, (f"code book {code_book!r} is registered in no (single) active namespace, so assigning it would "
                      f"bring {label!r} under nothing. Put the book in a namespace first")
    after = dict(rec, code_book=code_book, code_channel=channel)
    derived = namespace_of(after, namespaces=namespaces, books=books)
    if derived["namespace"] != home[0].get("path"):
        return None, (f"the list would show {label!r} under {derived['namespace']!r} but the book is registered in "
                      f"{home[0].get('path')!r} (a namespace channel equals the code channel); resolve that first")
    try:
        placed = inventory.plan_cloudrun_filing(after)
    except ValueError as exc:
        return None, f"{label!r} cannot be placed under that code book: {exc}"
    if placed["occupied_by"]:
        return None, (f"the placement {placed['path']} already holds ANOTHER deployment ({placed['occupied_by']}); filing "
                      f"{label!r} there would overwrite it and it would drop out of the ledger while still running. "
                      f"Give the services distinct `service` names first")
    plan = {"deployment": rec.get("uuid"), "service": label, "project": rec.get("project"), "region": rec.get("region"),
            "record_digest": digest_of(rec),
            "from": {"code_book": None, "code_channel": None, "namespace": None},
            "to": {"code_book": code_book, "code_channel": channel, "namespace": home[0].get("path")},
            "ledger": {"files": placed["path"], "retires": placed["retires"],
                       "changes": "code_book and code_channel on one cloudrun_service record; one commit"},
            "redelivery": sorted(set(recipients_of(after))),
            "redelivery_note": "after the commit, the record's copy is filed on each recipient's own book "
                               "(signed by the custodian); a recipient that fails is retried at the next change",
            "redeploys": False}
    return {"plan": plan, "record": rec, "after": after}, None


def assign_deployment_namespace(*, inventory: Any, signer: Any, service_ref: Any, code_book: Any,
                                code_channel: Any = None, apply: bool = False, plan_digest: Optional[str] = None,
                                committed_at: Optional[str] = None,
                                recipients_of: Callable[[dict], list] = lambda rec: []) -> dict:
    """Dry run (default) or apply the assignment. An apply needs the dry run's `plan_digest`, covering everything the
    dry run showed, and is refused if the plan moved. Only `code_book` and `code_channel` change on the record."""
    ask = dict(service_ref=service_ref, code_book=code_book, code_channel=code_channel, recipients_of=recipients_of)
    planned, refusal = _plan(inventory, **ask)
    if refusal:
        return _routed(refusal)
    digest = digest_of(planned["plan"])
    if not apply:
        return {"tool": TOOL, "status": "planned", "plan": planned["plan"], "plan_digest": digest}
    moved = {"tool": TOOL, "status": "refused", "plan_digest": digest,
             "reason": "the plan moved since the dry run (or the digest is not its): read it again — nothing was written"}
    if plan_digest != digest:
        return moved
    stamp = committed_at or _now_iso()
    inventory.ensure_cloudrun_type(signer=signer, committed_at=stamp)     # may write a type upgrade: before the pin
    changed = {"tool": TOOL, "status": "failed", "plan_digest": digest,
               "reason": "the inventory book changed while this was being written; nothing of it landed — "
                         "read the dry run again and re-run"}

    def at_the_chain() -> Any:
        inventory.refresh()
        return inventory
    try:
        _inv, root = _settled(at_the_chain)                               # the base the one anchor is pinned to
    except ConcurrentChange:
        return changed
    planned, refusal = _plan(inventory, **ask)                            # re-read at that base
    if refusal or digest_of(planned["plan"]) != digest:
        return moved
    kuri, path = inventory.file_cloudrun_service(planned["after"], signer=signer, committed_at=stamp, anchor=False)
    try:
        commit = _pinned_anchor(inventory, root, signer=signer, now=stamp)
    except ConcurrentChange:
        return changed
    except AnchorRaised as exc:                       # never let it out of the tool, and never call it nothing
        return {"tool": TOOL, "status": "failed", "plan_digest": digest, "landed": exc.landed,
                "reason": anchor_failure(exc, "")}
    return {"tool": TOOL, "status": "done", "plan": planned["plan"], "plan_digest": digest,
            "record": planned["after"], "kuri": kuri, "path": path, "anchored": True, "commit_kuri": commit,
            "filed_by": _actor(signer)}


def _recipients_of(ctx: Any) -> Callable[[dict], list]:
    """Who the record's copy goes to, asked of the seam the redelivery itself uses: the owner and every actant over
    `code_channel` (`DeploymentDeliverer.recipients`); the owner alone when only the single-owner seam is wired."""
    copies = getattr(ctx, "service_copies", None)

    def recipients(rec: dict) -> list:
        if copies is not None and callable(getattr(copies, "recipients", None)):
            return list(copies.recipients(rec))
        return [rec["owner"]] if rec.get("owner") else []
    return recipients


@tool("list_deployments")
def _list_deployments_tool(ctx: Any) -> dict:
    return list_deployments(inventory=live_inventory(_inventory_cfg(ctx), ctx))


@tool(TOOL)
def _assign_deployment_namespace_tool(ctx: Any, **params: Any) -> dict:
    _refuse_hand_stamped(TOOL, params)
    inventory = live_inventory(_inventory_cfg(ctx), ctx)
    out = assign_deployment_namespace(inventory=inventory, signer=getattr(ctx, "signer", None),
                                      recipients_of=_recipients_of(ctx), **params)
    if out.get("status") == "done":
        # the copy every actant holds must follow the record, as after a retire
        from .deploy import redeliver_report  # noqa: PLC0415 — deploy imports this package's siblings
        rep = redeliver_report(ctx, out["record"])
        out["delivered"] = rep["owner"]
        if rep["failed"]:
            out["delivery_failed"] = rep["failed"]
    return out
