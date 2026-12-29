"""`design_plan`, `design_start`, `design_step`, `design_control`: one approved namespace design, built one chain write
per call (docs/design/design-namespaces-toolbox.md, contract v1).

The custodian approves one plan. The console then calls `design_step` until the job is over, saving the job it answers
every time. Any call can be repeated. The caller holds the archive's one-writer lock across a call, as for every other
writing tool; inside one process the calls also run one at a time."""
from __future__ import annotations

import copy
import json
import re
import threading
import uuid as _uuid
from typing import Any, Optional

from ..design import contract
from ..registry import tool

_ONE = threading.Lock()


def _now() -> str:
    from .onboarding import _now_iso  # noqa: PLC0415
    return _now_iso()


def _routed(kind: str, reason: str) -> dict:
    reason = re.sub(r"[.;] (nothing|no key) was (made|written)\.?$", "", reason, flags=re.I)        # the stack's own ending: said once is enough
    return {"tool": kind, "status": "routed", "reason": f"{reason}. Nothing was written"}


def _request_leaf(ctx: Any, request: Any, request_book: Any, request_channel: Any, *, kind: str,
                  gone_ok: bool = False) -> tuple:
    """`(book, live leaf, why not)`. The copy the caller sends only ADDRESSES the leaf; what counts is the leaf. `gone_ok`: a
    leaf that is no longer this design's answers `{}`."""
    from ..design.readcache import remember  # noqa: PLC0415
    from ..design.steps import design_leaf  # noqa: PLC0415
    from .governance import _close_coords, _live_request_book  # noqa: PLC0415
    if not isinstance(request, dict) or not isinstance(request.get("uuid"), str) \
            or not isinstance(request.get("created_at"), str) or len(request["created_at"]) < 10:
        return None, None, "name the request by its uuid and created_at"
    channel, why = _close_coords(request_book, request_channel, tool=kind)
    if why or channel is None:
        return None, None, why or "name the request book and its channel"
    try:
        book = remember(_live_request_book(getattr(ctx.stack, "raw", ctx.stack), request_book, channel))
        book.base_on_anchored()                            # never a claim or an answer whose own commit failed
        if gone_ok:
            return book, design_leaf(book, request), None
        live = book.get_request(request["uuid"], created_at=request["created_at"])
    except Exception as exc:  # noqa: BLE001
        return None, None, f"the request could not be read ({type(exc).__name__}: {exc})"
    if live is None:
        return None, None, "there is no such request in the request book"
    if live.get("kind") != contract.KIND:
        return None, None, f"the request is a {live.get('kind')} request, not a namespace design"
    return book, live, None


def _world(ctx: Any, kind: str, *, deployment: Any, inventory_book_uuid: Any, inventory_channel: Any) -> tuple:
    """`(world, routed answer)`: the hand is armed, the chain knows namespaces, and the ledger is open."""
    from ..design.facts import World  # noqa: PLC0415
    from ..design.readcache import remember  # noqa: PLC0415
    from .migration import _client_and_signer  # noqa: PLC0415
    from .reads import _ledger  # noqa: PLC0415
    contract.load()
    stack, _client, refused = _client_and_signer(ctx, kind)
    if refused:
        return None, refused
    _s, ledger, routed, _stamp = _ledger(ctx, kind, inventory_book_uuid=inventory_book_uuid,
                                         inventory_channel=inventory_channel)
    if routed:
        return None, routed
    return World(ctx, stack, remember(ledger), deployment), None


def _custody_book(world: Any, book: Any, channel: Any) -> Any:
    from .governance import _dedicated_custody_inventory  # noqa: PLC0415
    return _dedicated_custody_inventory(world.stack, custody_book_uuid=book, custody_channel=channel)


def _plan(ctx: Any, kind: str, *, request: Any, request_book: Any, request_channel: Any, deployment: Any,
          inventory_book_uuid: Any, inventory_channel: Any, custody_book_uuid: Any, custody_channel: Any,
          wrap_keys: Any, bind_requester: Any, requester_bound: Any) -> tuple:
    """`(world, leaf, plan, problems, routed answer)`."""
    from ..design.plan import build  # noqa: PLC0415
    none = (None, None, None, None)
    try:
        world, routed = _world(ctx, kind, deployment=deployment, inventory_book_uuid=inventory_book_uuid,
                               inventory_channel=inventory_channel)
        if routed:
            return (*none, routed)
        book, live, why = _request_leaf(ctx, request, request_book, request_channel, kind=kind)
        if why:
            return (*none, _routed(kind, why))
        mark = world.ledger.get_design_mark(str(book.book_uuid), live["uuid"], live["created_at"])
        if (live.get("status") == "in_progress" and (live.get("result") or {}).get("design_job")) or \
                (mark is not None and mark["stage"] not in ("done", "undone")):      # the ledger's, whatever the request says
            return world, live, None, [{"id": None, "why": "a job already works on this request"}], None
        if live.get("status") not in ("pending", "in_progress"):
            return world, live, None, [{"id": None, "why": f"the request is {live.get('status')}"}], None
        if bind_requester is not None:
            try:
                bind_requester(live)
            except Exception as exc:  # noqa: BLE001 — not proved is a refusal, whatever the reason
                if getattr(exc, "not_yet", False) is True:      # the index is behind: the same call may do in a moment
                    return world, live, None, [{"id": None, "code": "not_yet", "why": str(exc)}], None
                return world, live, None, [{"id": None, "why": f"the request is not proved to be the requester's own: "
                                                               f"{exc}"}], None
        elif requester_bound is not True:
            return (*none, _routed(kind, "nothing here proves who filed the request: pass bind_requester, or "
                                         "requester_bound: true once the caller has proved it"))
        custody = _custody_book(world, custody_book_uuid, custody_channel) is not None
        plan, problems = build(world, live, wrap_keys=wrap_keys, custody=custody, request_book=book)
        return world, live, plan, problems, None
    except contract.ContractUnavailable as exc:
        return (*none, _routed(kind, str(exc)))
    except Exception as exc:  # noqa: BLE001 — a read that failed is never a plan
        return (*none, _routed(kind, f"the archive could not be read ({type(exc).__name__}: {exc})"))


def _escrow_says(world: Any, kind: str) -> Optional[str]:
    """Why a new key could not be put in escrow, or None. Raises what `require_escrow` raises."""
    if hasattr(world.stack, "require_escrow"):
        world.stack.require_escrow(kind)
    raw = getattr(world.stack, "raw", world.stack)
    if not getattr(raw, "escrow", None) or not hasattr(raw, "escrow_home") or raw.escrow_home() is not None:
        return None
    ledger = int(world.ledger.channel_id)
    # Under 550 characters each: see `bootstrap.stack.EscrowRefused`.
    first = ("this archive has no escrow home yet (the custodian's principal book), and new keys must be put in escrow. The "
             "node may be behind: ask again first. ")
    if raw.fit_for_escrow_home(ledger):
        return (f"{first}Only if it never had one, and nobody else was ever given the key of the custodian's ledger (ch{ledger}; "
                "the chain shows only who is seated now), the custodian points its address at that book: "
                f"set_principal_channel({ledger}), signed with its own key. That replaces its pointer. Every key in the "
                "keyring is then put in escrow with the next new one")
    # The design tools take the ledger for the principal book, so there is no other book to name.
    return (f"{first}The custodian must not point at its ledger (ch{ledger}) as it is: it is not the custodian's alone, or its key is "
            "not its own, so others could open every key. A person has to look at it (ops/home-key-successor.py gives the escrow "
            "a home of its own), with everything that makes keys stopped")


def _mints(plan: dict) -> bool:
    return any(s["do"] == "mint" for s in plan["steps"])


@tool("design_plan")
def design_plan(ctx: Any, *, request: dict, request_book: str, request_channel: Any,
                deployment: Optional[dict] = None, inventory_book_uuid: Optional[str] = None,
                inventory_channel: Any = None, keyring_path: Optional[str] = None,
                custody_book_uuid: Optional[str] = None, custody_channel: Any = None, wrap_keys: Any = None,
                bind_requester: Any = None, requester_bound: Any = False) -> dict:
    """What an approved design would do, in order. Reads only.

    `{status: "planned", plan, plan_digest}`, or `{status: "refused", problems: [{id, why}]}` with every problem found
    (`id` is the change's own id, or null). A design that needs new keys is refused here too when the archive could not put
    them in escrow; the reason says what to do."""
    from ..design.plan import plan_digest  # noqa: PLC0415
    _w, _live, plan, problems, routed = _plan(
        ctx, "design_plan", request=request, request_book=request_book, request_channel=request_channel,
        deployment=deployment, inventory_book_uuid=inventory_book_uuid, inventory_channel=inventory_channel,
        custody_book_uuid=custody_book_uuid, custody_channel=custody_channel, wrap_keys=wrap_keys,
        bind_requester=bind_requester, requester_bound=requester_bound)
    if routed:
        return routed
    if problems:
        return {"tool": "design_plan", "status": "refused", "problems": problems}
    # What `design_start` would refuse, before anybody approves. A hand with no escrow set up is that hand's matter, and only
    # said there.
    if _mints(plan) and getattr(getattr(_w.stack, "raw", _w.stack), "escrow", None):
        from bootstrap.stack import EscrowRefused  # noqa: PLC0415
        try:
            why = _escrow_says(_w, "design_plan")
        except EscrowRefused as exc:
            why = str(exc)
        except Exception as exc:  # noqa: BLE001 — not known is not refused
            return _routed("design_plan", f"the check that new keys can be put in escrow failed ({type(exc).__name__}: {exc})")
        if why:
            return {"tool": "design_plan", "status": "refused", "problems": [{"id": None, "why": why}]}
    return {"tool": "design_plan", "status": "planned", "plan": plan, "plan_digest": plan_digest(plan)}


@tool("design_start")
def design_start(ctx: Any, *, request: dict, plan_digest: str, request_book: str, request_channel: Any,
                 accept_flags: Any = False, sealed_namespace_ok: Any = False, deployment: Optional[dict] = None,
                 inventory_book_uuid: Optional[str] = None, inventory_channel: Any = None,
                 keyring_path: Optional[str] = None, custody_book_uuid: Optional[str] = None,
                 custody_channel: Any = None, wrap_keys: Any = None, deliver_response: Any = None,
                 bind_requester: Any = None, requester_bound: Any = False, save_keys: Any = None) -> dict:
    """Start the plan the custodian approved. Writes nothing: it plans again and answers a job only when the plan is
    still the approved one, else `refused` with `code: "drift"` and the new plan. The first `design_step` claims the
    request.

    `sealed_namespace_ok: true`: a PERSON approved that the custodian writes in the sealed namespaces the plan names
    (`plan["sealed_writes"]`), to list this design's new books there. Without it such a plan is refused, `code: "sealed"`."""
    from ..design import job as jobs  # noqa: PLC0415
    from ..design.plan import before_notes  # noqa: PLC0415
    from ..design.plan import plan_digest as digest_of  # noqa: PLC0415
    kind = "design_start"

    def refused(code: str, why: str, **extra: Any) -> dict:
        return {"tool": kind, "status": "refused", "code": code, "reason": why, **extra}

    world, live, plan, problems, routed = _plan(
        ctx, kind, request=request, request_book=request_book, request_channel=request_channel,
        deployment=deployment, inventory_book_uuid=inventory_book_uuid, inventory_channel=inventory_channel,
        custody_book_uuid=custody_book_uuid, custody_channel=custody_channel, wrap_keys=wrap_keys,
        bind_requester=bind_requester, requester_bound=requester_bound)
    if routed:
        return routed
    if problems:
        return refused("invalid", "the design can no longer be built", problems=problems)
    now = digest_of(plan)
    if now != plan_digest and digest_of(before_notes(plan)) == plan_digest:
        plan, now = before_notes(plan), plan_digest        # approved before the toolbox noted every seat
    if now != plan_digest:
        return refused("drift", "the archive changed since this plan was approved; look at the new plan", plan=plan,
                       plan_digest=now)
    if plan["flags"] and accept_flags is not True:
        return refused("flags", "the plan seats addresses nobody could place; accept that explicitly",
                       flags=plan["flags"])
    if plan["sealed_writes"] and sealed_namespace_ok is not True:
        return refused("sealed", "the custodian would write in a sealed namespace, which a person must approve for this "
                                 "design", sealed_namespaces=plan["sealed_writes"])
    if _mints(plan):
        if not (save_keys or keyring_path or list(getattr(world.stack, "keyring_paths", None) or [])):
            return _routed(kind, "this hand has nowhere to keep new keys: no keyring_path and no save_keys")
        try:
            why = _escrow_says(world, kind)
        except Exception as exc:  # noqa: BLE001
            why = str(exc)
        if why:
            return _routed(kind, why)
    if live["requester"] != world.me and deliver_response is None:
        return _routed(kind, "this hand cannot send the requester an answer: no deliver_response")
    try:
        baseline = world.client.total_channels()
    except Exception as exc:  # noqa: BLE001
        return _routed(kind, f"the chain could not be read ({type(exc).__name__}: {exc})")
    return {"tool": kind, "status": "started", "job": jobs.new(plan, job_id=str(_uuid.uuid4()), baseline=baseline, request_book=str(request_book),
                                                                  sealed_ok=bool(plan["sealed_writes"]))}


def _comparable(plan: dict) -> dict:
    """The plan without the request book's own type upgrade, which the job itself does before it claims."""
    return {**plan, "writes": None, "steps": [s for s in plan["steps"] if s["do"] != "request_type"]}


@tool("design_step")
def design_step(ctx: Any, *, job: dict, request_book: str, request_channel: Any, deployment: Optional[dict] = None,
                inventory_book_uuid: Optional[str] = None, inventory_channel: Any = None,
                keyring_path: Optional[str] = None, custody_book_uuid: Optional[str] = None,
                custody_channel: Any = None, wrap_keys: Any = None, deliver_response: Any = None,
                save_keys: Any = None) -> dict:
    """Do the job's next step: AT MOST ONE chain write. Answers the whole job again; save it before the next call.

    `{status: "stepped", job, step: {step, state, wrote, why?}, wrote: 0|1}`; `{status: "idle", job}` when there is
    nothing to do; `{status: "refused", reason}` when the job record is not a good one. In a paused or stopped job it
    only takes off a temporary custodian seat an interruption left on, and closes the ledger's note of it."""
    from ..design import job as jobs  # noqa: PLC0415
    from ..design.plan import before_notes, build  # noqa: PLC0415
    from ..design.steps import Run  # noqa: PLC0415
    kind = "design_step"
    with _ONE:
        try:
            contract.load()
            job = json.loads(json.dumps(job))              # ours to change, and plain JSON
            jobs.check(job)
        except contract.ContractUnavailable as exc:
            return _routed(kind, str(exc))
        except (ValueError, TypeError) as exc:
            return {"tool": kind, "status": "refused", "reason": str(exc)}
        if str(request_book) != job["request_book"]:
            return {"tool": kind, "status": "refused", "reason": "this design's request is in another request book"}
        try:
            world, routed = _world(ctx, kind, deployment=deployment, inventory_book_uuid=inventory_book_uuid,
                                   inventory_channel=inventory_channel)
            if routed:
                return routed
            book, live, why = _request_leaf(ctx, job["plan"]["request"], request_book, request_channel, kind=kind,
                                            gone_ok=True)      # a request that became another one stops a build, and
                                                               # never holds up an undo or the end
            if why:
                return _routed(kind, why)
            custody = _custody_book(world, custody_book_uuid, custody_channel)
        except Exception as exc:  # noqa: BLE001 — nothing was tried: the same call can be made again
            return _routed(kind, f"the archive could not be read ({type(exc).__name__}: {exc})")

        def replan() -> Optional[str]:
            plan, problems = build(world, live, wrap_keys=wrap_keys, custody=custody is not None, request_book=book)
            if problems:
                return "the design can no longer be built: " + "; ".join(p["why"] for p in problems)
            if _comparable(job["plan"]) not in (_comparable(plan), _comparable(before_notes(plan))):
                return "the archive changed since this plan was approved: plan it again and approve that"
            return None

        try:
            run = Run(world, job, request_book=book, leaf=live, custody=custody, keyring_path=keyring_path,
                      save_keys=save_keys, wrap_keys=wrap_keys, deliver_response=deliver_response, replan=replan,
                      now=_now())
            out = jobs.advance(run)
        except Exception as exc:  # noqa: BLE001 — a read outside any step failed: the job is unchanged for the caller
            return _routed(kind, f"the archive could not be read ({type(exc).__name__}: {exc})")
        job["rev"] = int(job.get("rev") or 0) + 1
        if out.get("idle"):
            return {"tool": kind, "status": "idle", "job": job, "wrote": 0}
        return {"tool": kind, "status": "stepped", "job": job, "step": out, "wrote": out["wrote"]}


@tool("design_control")
def design_control(ctx: Any, *, job: dict, action: str, look: Optional[dict] = None) -> dict:
    """The custodian's own acts on a job: `pause`, `resume`, `stop`, `undo`. Writes nothing.

    A step that `needs_look` goes on only with `look`: `{step, outcome: "landed"|"not_landed", channel?}`, what the
    custodian found; `channel` for a make step whose channel is there."""
    from ..design import job as jobs  # noqa: PLC0415
    kind = "design_control"
    try:
        contract.load()
        job = copy.deepcopy(job)
        jobs.check(job)
    except contract.ContractUnavailable as exc:
        return _routed(kind, str(exc))
    except (ValueError, TypeError) as exc:
        return {"tool": kind, "status": "refused", "reason": str(exc)}
    before = copy.deepcopy(job)
    why = jobs.control(job, action, look)
    if why:
        return {"tool": kind, "status": "refused", "reason": why, "job": before}
    job["rev"] = int(job.get("rev") or 0) + 1
    return {"tool": kind, "status": "ok", "job": job}
