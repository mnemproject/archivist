"""`check_request_books` and `repair_request_book`: the operators' own request books on record, held against the chain
(docs/design/request-books-post-quantum.md, RB3).

The seats in the custodian's ch1 are the ONE list of those books. A bad record there stops every grant and join, and a
book off the list is neither read nor protected, so both must be findable and the first must be mendable.

`check_request_books` files nothing. `repair_request_book` is a dry run unless `apply=true` with the `plan_digest` of the
plan a person read: then it re-files ONE seat record, signed by the custodian. It never moves a seat, a key or an ask."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Optional

from ..registry import tool
from .reads import _ledger, _routed

CHECK, REPAIR = "check_request_books", "repair_request_book"


def _open(ctx: Any, kind: str, deployment: Any) -> tuple:
    """`(ledger, chain view, routed)` of the custodian's ch1, as the deployment block names it."""
    from physical.request_books import ChainView, ch1_channel  # noqa: PLC0415

    from .onboarding import escrow_homes  # noqa: PLC0415
    dep = deployment if isinstance(deployment, dict) else {}
    hand = getattr(getattr(ctx, "signer", None), "ss58_address", None)
    if not hand:
        return None, None, _routed(kind, "no signer: this hand cannot say whose request books these are")
    if not (dep.get("custodian_principal_book") and dep.get("custodian_principal_channel")
            and dep.get("custodian_request_channel")):
        return None, None, _routed(kind, "the deployment block must name custodian_principal_book, "
                                         "custodian_principal_channel and custodian_request_channel")
    stack, ledger, routed, _stamp = _ledger(ctx, kind, inventory_book_uuid=dep["custodian_principal_book"],
                                            inventory_channel=dep["custodian_principal_channel"])
    if routed:
        return None, None, routed
    try:
        ch1 = ch1_channel(stack, dep["custodian_principal_channel"], hand)      # refuses one the pointer contradicts
        proved = {ch1: "the custodian's principal book"}
        ledger.base_on_anchored()                       # what the chain holds, never a write that did not land
        claimed = {dep["custodian_request_channel"]: "the shared request book"}
        directory = dep.get("directory_databook")
        if isinstance(directory, dict):
            claimed[directory.get("channel")] = "the people directory"
        for home in escrow_homes(stack):
            if home:
                proved[stack.mnembook.channel_for_book(home)] = "an escrow home"
        return ledger, ChainView(stack, ledger, custodian=hand, proved=proved, claimed=claimed), None
    except Exception as exc:  # noqa: BLE001 — half a view would call a real book unexplained, or a wrong one fine
        return None, None, _unread(kind, exc)


def _unread(kind: str, exc: Exception) -> dict:
    return _routed(kind, f"the chain could not be read ({type(exc).__name__}: {str(exc)[:160]})")


def request_book_view(ctx: Any, deployment: Any) -> tuple:
    """`(ledger, chain view)` of the custodian's ch1. RAISES when they cannot be read."""
    ledger, chain, routed = _open(ctx, CHECK, deployment)
    if routed:
        raise LookupError(routed["reason"])
    return ledger, chain


def unexplained_for(ctx: Any, deployment: Any, address: str, *, named: Any = ()) -> list[int]:
    """The custodian's channels `address` writes to that no record explains, without the ones in `named` (what each of those
    is has been said already). RAISES when that cannot be told. The shared request book needs no record, the deployment names
    it: somebody who writes nowhere else costs a few reads, and neither the ledger nor every channel is looked through. A
    channel somebody else configures is no book of this archive, whoever is on it."""
    from ..seat_record import _raw  # noqa: PLC0415
    shared = deployment.get("custodian_request_channel") if isinstance(deployment, dict) else None
    mb, said = _raw(ctx.stack).mnembook, {str(c) for c in (*named, shared) if c is not None}
    if not any(str(ch) not in said and address in mb.channel_actants(int(ch))
               for ch, _role in mb.books_for_address(address) or []):
        return []
    ledger, chain = request_book_view(ctx, deployment)
    listed = {b["channel"] for b in ledger.operator_request_books()}
    return [row["channel"] for row in chain.unexplained(listed, writer=address) if str(row["channel"]) not in said]


@tool(CHECK)
def check_request_books(ctx: Any, *, deployment: Any = None, turning_on: bool = False) -> dict:
    """`{status, records, unexplained}`. `records`: every seat that names an own request book, with the `problem` the
    record or the chain shows, or None, and `reader_missing` when the archive's own reading service is not on that book:
    `grant` that address `listener` on the channel. `unexplained`: the custodian's channels no record accounts for, to look at by
    hand. `status` is `ok` when no record has a problem and nothing is unexplained, else `attention`.

    `turning_on`: a hosted archive is about to give new joiners a request book of their own. Adds `reader`, the address of the
    reading service this hand knows, and `blockers`, why it may not yet: the home key every book key is escrowed under is
    classical (then a book of one's own protects nothing), no reading service is set, or a
    record is wrong."""
    ledger, chain, routed = _open(ctx, CHECK, deployment)
    if routed:
        return routed
    try:
        records = ledger.request_book_records(chain)
        loose = chain.unexplained({r["request_channel"] for r in records})
    except Exception as exc:  # noqa: BLE001
        return _unread(CHECK, exc)
    more = {}
    if turning_on is not False:
        from bootstrap.home_move import home_not_post_quantum  # noqa: PLC0415

        from ..seat_record import _raw  # noqa: PLC0415
        why = home_not_post_quantum(_raw(ctx.stack))
        unread = chain.reader_problem or (None if chain.reader else "this toolbox is not told which address the console "
                                          "reads with (MNEM_REQUEST_BOOK_READER): nobody would see a new operator's asks")
        more = {"reader": chain.reader, "blockers": [w for w in (why, unread) if w] + [
            f"the record of {r['operator_address']}: {r['problem'] or 'the service that reads the request books is not on it'}"
            for r in records if r["problem"] or r.get("reader_missing")]}
    return {"tool": CHECK, **more, "status": "attention" if loose or more.get("blockers") or chain.reader_problem or any(r["problem"] or r.get("reader_missing") for r in records) else "ok",
            "records": records, "unexplained": loose}


@tool(REPAIR)
def repair_request_book(ctx: Any, *, operator_address: str, request_book: Optional[str] = None,
                        request_channel: Optional[int] = None, forget_channel: Optional[int] = None,
                        deployment: Any = None, apply: bool = False, plan_digest: Any = None) -> dict:
    """Give one operator's bad record the right pair, or take it off (both None). Refused when the record is fine, when
    the new pair is not a request book on the chain, or when a book would be left off the list. `forget_channel` is the
    person's word that the ONE channel it names is not this operator's book: for a record that points at some other real
    book, and only while giving the right pair. The plan's `drops` says what that channel is and who is seated there."""
    if apply is not True and apply is not False:
        raise ValueError("apply must be true or false")
    if forget_channel is not None and request_channel is None:
        raise ValueError("forget_channel counts only beside the right request_book and request_channel")
    if (request_book is None) != (request_channel is None):
        raise ValueError("request_book and request_channel are given together, or neither to take the pair off")
    ledger, chain, routed = _open(ctx, REPAIR, deployment)
    if routed:
        return routed
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    ask = {"request_book": request_book, "request_channel": request_channel, "signer": ctx.signer, "committed_at": now,
           "chain": chain, "forget_channel": forget_channel}
    try:
        plan = ledger.repair_operator_request_book(operator_address, dry_run=True, **ask)
    except ValueError as exc:
        return _routed(REPAIR, f"{exc}: nothing was written")
    except Exception as exc:  # noqa: BLE001 — a dry run: nothing was written
        return _unread(REPAIR, exc)
    read_at = plan.pop("read_at")
    plan["seated"] = chain.seated(request_channel)          # who can read or write the book it would name
    digest = hashlib.sha256(json.dumps([operator_address, plan], sort_keys=True).encode()).hexdigest()[:16]
    out = {"tool": REPAIR, "operator_address": operator_address, **plan, "plan_digest": digest}
    if not apply:
        return {**out, "status": "planned"}
    if plan_digest != digest:
        return _routed(REPAIR, f"the plan is not the one you read (it is {digest} now): nothing was written")
    try:
        kuri, _path = ledger.repair_operator_request_book(operator_address, read_at=read_at, **ask)
    except ValueError as exc:
        return _routed(REPAIR, f"{exc}: check the records and read the plan again")
    return {**out, "status": "done", "kuri": kuri}
