"""`retire_leftover_channel`: a person says that nobody needs a channel that a stopped make left behind.

`bootstrap.making` cannot prove whose such a channel is and asks a person. A retired registration ACCOUNTS for a channel, so
on the wrong one it hides a book whose record was lost, and nothing takes it back. So this looks first: a channel that is
known to be anything, that ever held anything, or that nobody could tell about is refused. A stopped join's principal book is
as empty as any leftover, and its joiner is all that gives it away: with somebody else on it, only a channel that the ledger's
own note says was made for a request may go, and the plan shows for which and who is on it.

A dry run unless `apply=true` with the `plan_digest` of the plan a person read."""
from __future__ import annotations

import hashlib
import json
from typing import Any

from ..registry import tool
from .reads import _routed
from .request_book_records import request_book_view

RETIRE = "retire_leftover_channel"


def _look(ctx: Any, dep: dict, channel: int) -> tuple:
    """`(why it may not be retired, or None; what a person should see)`. RAISES when it cannot be told."""
    from content.book_id import book_uuid  # noqa: PLC0415

    from ..seat_record import _raw  # noqa: PLC0415
    raw = _raw(ctx.stack)
    mb = raw.mnembook
    ledger, chain = request_book_view(ctx, dep)
    what = chain.explained(channel)
    owner = next((b["operator_address"] for b in ledger.operator_request_books() if b["channel"] == channel), None)
    if what or owner:
        return f"it is {what or f'the request book of {owner}'}", {}
    if not chain.ours(channel):
        return "it is not this custodian's", {}
    if not mb.is_never_anchored(channel):
        return "something was saved in it, so it is a book that is off the record: look at check_request_books", {}
    uuid, writers = book_uuid(mb.genesis_hash(), channel), chain.writers(channel)
    others = [a for a in chain.seated(channel) if a != ctx.signer.ss58_address]
    made_for = sorted(str(n["key"]) for n in ledger.list_channel_notes() if n.get("channel_id") == channel)
    if others and not made_for:          # a stopped make seats nobody before its note names the channel
        return (f"{', '.join(others)} may use it, and nothing on record says what it was made for: it may be a book of theirs "
                "that is off the record. Look at check_request_books"), {}
    if any(m["stage"] in ("building", "undoing") and m["baseline"] < channel for m in ledger.list_design_marks()):
        return "a namespace design that is not finished may have made it: finish or undo that design first", {}
    return None, {"channel": channel, "book_uuid": uuid, "writers": writers,
                  "readers": [a for a in chain.seated(channel) if a not in writers],
                  "others": others,
                  "parent": mb.channel_parent(channel) if mb.supports_namespaces() else None,
                  "key_kept": uuid in raw.keyring.book_uuids(),
                  "made_for": made_for}


@tool(RETIRE)
def retire_leftover_channel(ctx: Any, *, channel_id: Any, deployment: Any = None, note: str = "", apply: bool = False,
                            plan_digest: Any = None) -> dict:
    """Put a channel that nobody needs on record as retired, in the custodian's ch1. `apply` false is the plan, nothing
    written: `{status: planned, plan_digest, channel, book_uuid, writers, readers, others, parent, key_kept, made_for,
    notes}`. `made_for`: the requests it was made for, `others`: whoever but the custodian is on it. `status: refused` for a
    channel that is anything on record, is not this custodian's, ever held anything, or has somebody else on it while no
    note says what it was made for. There is no undoing it."""
    if apply is not True and apply is not False:
        raise ValueError("apply must be true or false")
    if type(channel_id) is not int or channel_id <= 0:
        raise ValueError("channel_id is the number of one channel")
    if not (getattr(ctx, "signer", None) and ctx.stack is not None):
        return _routed(RETIRE, "this hand has no signer or no archive to work on")
    dep = deployment if isinstance(deployment, dict) else {}
    base = {"tool": RETIRE, "channel": channel_id}

    def planned() -> dict:
        try:
            why, view = _look(ctx, dep, channel_id)
        except Exception as exc:  # noqa: BLE001 — unread is never "nobody needs it"
            return {**base, "status": "refused", "reason": f"what channel {channel_id} is could not be read "
                                                           f"({type(exc).__name__}: {str(exc)[:200]}); nothing was written"}
        if why:
            return {**base, "status": "refused", "reason": f"channel {channel_id} cannot be retired: {why}. Nothing was written"}
        digest = hashlib.sha256(json.dumps(view, sort_keys=True).encode()).hexdigest()[:16]
        notes = [f"it was made for {', '.join(view['made_for'])}: asking for that again may still finish it, and once this "
                 "channel is retired it needs a new request"] if view["made_for"] else []
        if view["others"]:
            notes.append(f"{', '.join(view['others'])} may use it")
        return {**base, **view, "status": "planned", "plan_digest": digest,
                "notes": [*notes, "once it is retired it cannot be put back in use"]}
    if not apply:
        return planned()
    from .migration import register_existing_book  # noqa: PLC0415
    from .seat_terms import _chain_lock  # noqa: PLC0415
    with _chain_lock(dep.get("genesis", "")):
        plan = planned()
        if plan["status"] != "planned":
            return plan
        if plan_digest != plan["plan_digest"]:
            return {**plan, "status": "refused", "reason": f"the plan is not the one you read (it is {plan['plan_digest']} "
                                                           "now); nothing was written"}
        out = register_existing_book(
            ctx, channel_id=channel_id, project_id="arann", purpose="data", status="retired",
            note=str(note or "left by a make that stopped; nobody needs it")[:500],
            inventory_book_uuid=dep["custodian_principal_book"], inventory_channel=dep["custodian_principal_channel"])
        return {**plan, "status": out.get("status"), **{k: out[k] for k in ("reason", "audit") if k in out}}
