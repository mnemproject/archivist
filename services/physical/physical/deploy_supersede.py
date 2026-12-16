"""AD7 (pure part): the supersede rule for deploy requests (docs/design-first-run-research-and-publish.md §6.5, Q12).

INERT. Pure functions over a list of request dicts; nothing here reads a request book, closes a request, takes a lock
or runs a deploy. Nothing imports it: it is not wired into arann, the console, the autoapprover or the toolbox.

THE RULE (Q12, 13 Dec 2026). Deploy requests are keyed by TARGET = (the codebook, the service). Only the LATEST live
request for a target is the one that may go forward. Every OLDER request that is still `pending` is superseded: it is
CLOSED (not a new status, not `rejected`) with the decision `{reason: "superseded", superseded_by: <the latest uuid>}`.

  * Only `redeploy_service` requests are coalesced (`COALESCED_KINDS`). `deploy_service` (a first deploy, always the
    person's call), `rollback_service`, `stop_service` and every other kind are neither superseded nor superseding; they are
    ignored even when they share a target. So an in-flight rollback or first deploy on the same target does not show up in
    `queued_behind` either: not interrupting a running deploy rests on the toolbox's per-target lock, not on this function.
  * LATEST = the greatest `(created_at, uuid)`: the time first, the uuid as the tiebreak. This is a clock order, a
    documented departure from the design's ancestry order: a clock that ran backwards would close the truly newer request,
    which is why the toolbox's ancestry check stays the authority. A request whose `created_at` cannot be read is `unordered`:
    never closed and never chosen as the latest (a request we cannot place is not run on a guess); it is reported.
  * LIVE = `pending`, plus the PROTECTED ones. The repo's real shapes (a request record has no `decision` field): an
    APPROVED request has `status: in_progress` (`APPROVED_STATUS` in the toolbox and the autoapprover, `CONNECT_APPROVED_STATUS`),
    and a decided one carries `decided_by` and `decision_proof` (`physical.decision_proof`). So a request is protected when
    its status is `in_progress`, or it is still `pending` yet carries both `decided_by` and `decision_proof` (in practice only
    `in_progress` marks an approved request in flight). A signed REJECT and an approved-and-closed request carry the same
    two fields but are FINISHED (`rejected`, `closed`): they take no part, whatever they carry. `routed` (relayed to another desk, NOT
    approved) is protected too, on purpose: it is on its way to someone, and closing it under them is the worse mistake.
    A protected request is NEVER closed by this rule, even when a newer one exists. Every other status (`done`, `closed`,
    `rejected`, `failed`, `answered`) takes no part.
  * `approvable` is the latest live request when it is still `pending`: the one a card may be shown for. NOTHING here runs
    anything: deploys are ALWAYS the person's approval by default (Q8), the toolbox still takes the per-target lock and
    re-checks head and ancestry, and this function replaces none of that. When the latest is already protected, `approvable`
    is None. `queued_behind` lists the protected `redeploy_service` requests older than a pending latest.
  * Older PENDING requests are closed with `superseded_by` = the latest live request, whether it is pending or protected.
  * The same uuid listed twice is one request only when the two entries are identical; two different requests under one
    uuid are a ValueError (the answer must not depend on which came first). A target or codebook that is not a string
    (or absent) is a ValueError too.

[U] THE RECORD HAS NO HOME FOR THE DECISION. A request record's properties are kind, target, amount, requester, status,
result, params, created_at, response, responded_at, decided_by, decision_proof, in_reply_to, routed_to, routed_at. There is
no `decision`; `respond_to_request(..., status="closed", decision=...)` requires a signed `decided_by`/`decision_proof` and
RAISES (`BadDecisionProof`) for anything else. So today a superseded request closed with `response` text would look the
same as an approved-and-closed one, and `{reason, superseded_by}` has nowhere to live. Q12 needs a record or YIP change
(an optional `superseded_by` and a machine-readable reason); that is the person's step, and `closed_preview` below only
shows the shape it would take. This module does not file anything.

IDEMPOTENT. Planning, closing what the plan says and planning again gives the same `latest` and an empty `close`.
The inputs are never modified.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Iterable, Optional

COALESCED_KINDS = ("redeploy_service",)
PENDING = "pending"
PROTECTED_STATUSES = frozenset({"in_progress", "routed"})
REASON = "superseded"


def target_key(request: dict) -> tuple:
    """(codebook, service): the codebook is `params.code_book` (None when the request names none)."""
    params = request.get("params") if isinstance(request.get("params"), dict) else {}
    key = (params.get("code_book"), request.get("target"))
    if any(v is not None and not isinstance(v, str) for v in key):
        raise ValueError("a request's target and params.code_book must be strings")
    return key


def _sort_key(request: dict) -> Optional[tuple]:
    raw = request.get("created_at")
    if not isinstance(raw, str):
        return None
    try:
        when = datetime.fromisoformat(raw.strip())
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return (when.astimezone(timezone.utc), request["uuid"])


def _decided(request: dict) -> bool:
    """A signed decision is on the request (`physical.decision_proof`: `decided_by` and `decision_proof`)."""
    return bool(request.get("decided_by")) and bool(request.get("decision_proof"))


def _is_protected(request: dict) -> bool:
    status = request.get("status")
    # a signed decision protects only while the request is still open: a signed REJECT, or an approval already closed,
    # carries the same two fields and is finished (`decision_proof.check_decision` signs both outcomes)
    return status in PROTECTED_STATUSES or (status == PENDING and _decided(request))


def superseded_decision(superseded_by: str) -> dict:
    """The decision a superseded request is closed with (Q12): the machine-readable reason and the newer request."""
    return {"reason": REASON, "superseded_by": superseded_by}


def superseded_response(superseded_by: str) -> str:
    """The plain sentence that goes with it."""
    return f"superseded by a newer version: request {superseded_by}"


def plan_target(requests: Iterable[dict]) -> dict:
    """The plan for ONE target's requests (the caller has already grouped them; a mixed list is a ValueError).
    Returns `{"latest": uuid|None, "approvable": uuid|None, "close": [{"uuid", "decision"}], "queued_behind": [uuid],
    "unordered": [uuid]}`, the `close` list oldest first."""
    seen: dict = {}
    for r in requests:
        if not isinstance(r, dict) or not isinstance(r.get("uuid"), str) or not r["uuid"]:
            raise ValueError("every request needs a uuid")
        if r.get("kind") not in COALESCED_KINDS:
            continue
        if r["uuid"] in seen and seen[r["uuid"]] != r:
            raise ValueError(f"two different requests share the uuid {r['uuid']!r}")
        seen.setdefault(r["uuid"], r)                    # the same request listed twice is one request
    if len({target_key(r) for r in seen.values()}) > 1:
        raise ValueError("plan_target takes the requests of ONE target; use plan_supersede for a mixed list")
    live, unordered = [], []
    for r in seen.values():
        if r.get("status") != PENDING and not _is_protected(r):
            continue
        key = _sort_key(r)
        (unordered if key is None else live).append((key, r))
    live.sort(key=lambda kr: kr[0])
    plan = {"latest": None, "approvable": None, "close": [], "queued_behind": [],
            "unordered": sorted(r["uuid"] for _, r in unordered)}
    if not live:
        return plan
    latest = live[-1][1]
    plan["latest"] = latest["uuid"]
    latest_protected = _is_protected(latest)
    if not latest_protected:
        plan["approvable"] = latest["uuid"]
    for _, r in live[:-1]:
        if _is_protected(r):
            if not latest_protected:
                plan["queued_behind"].append(r["uuid"])
        else:
            plan["close"].append({"uuid": r["uuid"], "decision": superseded_decision(latest["uuid"])})
    return plan


def plan_supersede(requests: Iterable[dict]) -> dict:
    """The plan for a mixed list: `{target_key: plan_target(...)}` for every target with a coalesced request in it."""
    groups: dict = {}
    by_uuid: dict = {}
    for r in requests:
        if not isinstance(r, dict) or not isinstance(r.get("uuid"), str) or not r["uuid"]:
            raise ValueError("every request needs a uuid")
        if r.get("kind") in COALESCED_KINDS:
            if r["uuid"] in by_uuid and by_uuid[r["uuid"]] != r:
                raise ValueError(f"two different requests share the uuid {r['uuid']!r}")
            by_uuid[r["uuid"]] = r
            groups.setdefault(target_key(r), []).append(r)
    return {k: plan_target(v) for k, v in groups.items()}


def closed_preview(request: dict, superseded_by: str, *, at: str) -> dict:
    """The SHAPE Q12 asks for, not a fileable record: a copy with status `closed`, the sentence, and the decision under a
    `decision` key the record does not have today (see the [U] note above: filing needs a record/YIP change). It exists so
    the rule can be tested end to end, idempotence included, without a request book."""
    out = dict(request)
    out.update({"status": "closed", "response": superseded_response(superseded_by), "responded_at": at,
                "decision": superseded_decision(superseded_by)})
    return out
