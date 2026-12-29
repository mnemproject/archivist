"""`give_request_book`: an operator who is SEATED already gets a request book of their own
(docs/design/request-books-post-quantum.md, RB5). A new joiner gets theirs in `join_accept` (RB4).

Two people need it: one born post-quantum native who still asks in the shared book, and the successor of a rotated
address that had its own book, which is never passed on.

THE ORDER, and why. Every step may be the last one of a run that stopped:

  1. the book: on record in ch1, its key made and escrowed, the console's reader and the operator seated
     (`own_request_book.make`);
  2. its key is delivered into their principal book, post-quantum or not at all, and read back;
  3. only then does their whoami name it. The Reading Room files where the whoami says, and files NOTHING while it holds no
     key for that book. So a run that stops earlier leaves them asking in the shared book, exactly as before.

Nothing is moved and nobody leaves the shared book: what they asked there is answered there, and pull requests stay there.
No ask is ever copied (a copy the custodian signs would read as the custodian's own).

A dry run unless `apply=true` with the `plan_digest` of the plan a person read. The digest covers who it is for and who
will read the book, not how far an earlier run got, so a stopped run is finished on the same approval."""
from __future__ import annotations

import copy
import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from .. import own_request_book as orb
from ..registry import tool
from ..seat_record import _raw
from .reads import _routed
from .seat_records import SeatRefused, UnexplainedChannels

GIVE = "give_request_book"
_WHOAMI = "/whoami.yobj"


def _refuse(why: str) -> SeatRefused:
    return SeatRefused(f"{why}; nothing was written")


def _principal_book(ctx: Any, seat: dict) -> tuple:
    """`(uuid, channel, book)` of the operator's principal book, based on its anchored root: what is filed from it is a
    change to THAT version, so another writer's change to the same record is never undone (`ChangedOnBothSides`)."""
    from content.book_id import book_uuid  # noqa: PLC0415
    raw, channel = _raw(ctx.stack), int(seat["principal_channel"])
    uuid = book_uuid(raw.mnembook.genesis_hash(), channel)
    book = raw.conversation_book(uuid, channel, key=raw.key_for(uuid))
    if not book.base_on_anchored()["anchored"]:
        raise LookupError("their principal book holds nothing yet")
    return uuid, channel, book


def _whoami(book: Any, operator: str) -> tuple:
    """`(the whoami or None when there is none, whether it is public)`. RAISES when there is one that cannot be read."""
    if not book.has_path(_WHOAMI):
        return None, False
    try:
        leaf, public = book.read_record(_WHOAMI), False
    except Exception:  # noqa: BLE001 — one filed in the clear by an old path
        leaf, public = json.loads(book.read_public(_WHOAMI)), True
    if not isinstance(leaf, dict) or leaf.get("operator_address") != operator or not isinstance(leaf.get("custodian"), dict):
        raise LookupError("the whoami in their principal book is not theirs, or names no custodian")
    return leaf, public


def _names(leaf: Optional[dict]) -> Optional[tuple]:
    who = (leaf or {}).get("custodian") or {}
    channel = who.get("request_channel")
    return (who.get("request_book"), int(channel)) if str(channel or "").isdigit() else None


def _plan(ctx: Any, dep: dict, operator: str, params: dict, deliver: Any) -> dict:
    """What would be done for `operator`, from a fresh read. Raises `SeatRefused` with the reason when it may not be."""
    from bootstrap.home_move import home_not_post_quantum  # noqa: PLC0415
    from physical.request_books import request_book_before  # noqa: PLC0415

    from .request_book_records import request_book_view  # noqa: PLC0415
    hand = getattr(getattr(ctx, "signer", None), "ss58_address", None)
    on = dep.get(orb.SWITCH)
    if on is not None and type(on) is not bool:
        raise _refuse(f"the deployment's {orb.SWITCH} is true or false, got {on!r}")
    try:
        ledger, chain = request_book_view(ctx, dep)
        seats = {state: ledger.list_operator_seats(subtree=state) for state in ("active", "rotated")}
        pair = orb.recorded(ctx, dep, operator, hand)
    except Exception as exc:  # noqa: BLE001 — unread is never "they have none"
        raise _refuse(f"the operators' seats could not be read ({type(exc).__name__}: {str(exc)[:200]})") from None
    if any(s.get("operator_address") == operator for s in seats["rotated"]):
        raise _refuse(f"{operator} is a rotated address: its successor is the one who needs a book")
    seat = next((s for s in seats["active"] if s.get("operator_address") == operator), None)
    if seat is None:
        raise _refuse(f"{operator} has no seat on record: a new operator gets their request book as they join")
    if operator in (hand, chain.reader):
        raise _refuse(f"{operator} is the archive's own service, not somebody who asks")
    before = request_book_before(seats["rotated"], operator)
    claim = params.get(orb.CLAIM)
    if not (pair or claim is not None or on or before):
        raise _refuse(f"this archive does not give operators a request book of their own ({orb.SWITCH} is off)")
    if pair and claim not in (None, pair[1]):
        raise _refuse(f"{operator}'s request book is on record already, on channel {pair[1]}, not {claim}")
    if chain.reader_problem:
        raise _refuse(chain.reader_problem)
    wrong = pair and chain.pair_problem(*pair, operator)          # the plan says who reads it: nobody else may
    if wrong:
        raise _refuse(f"{operator}'s request book is on record, and {wrong}. Put that right first: take off the "
                      "book whoever should not read it any more, also an earlier console reader (check_request_books names them)")
    why = None if pair else home_not_post_quantum(_raw(ctx.stack))
    if why:
        raise _refuse(f"a request book of one's own would protect nothing yet: {why}")
    keys = getattr(deliver, "__self__", None)
    if not (hasattr(keys, "native_recipient") and hasattr(keys, "has_grant")):
        raise _refuse("this hand has no key deliverer, so the operator could not be given the key")
    why, enc_key = keys.native_recipient(operator)
    if why:
        raise _refuse(f"{operator} cannot be given a request book: {why}")
    try:
        uuid, channel, book = _principal_book(ctx, seat)
        leaf, _public = _whoami(book, operator)
    except Exception as exc:  # noqa: BLE001
        raise _refuse(f"what their principal book says of them could not be read ({type(exc).__name__}: {str(exc)[:200]})") from None
    heard = {**params, "existing": {"channel_id": channel, "book_uuid": uuid}}
    said = orb.answers(ctx, dep, operator, heard)
    if not pair:
        orb._refuse_unlisted(ctx, dep, operator, heard)
    reader = chain.reader if chain.reader != hand else None
    view = {"operator_address": operator, "seat": {k: seat.get(k) for k in ("name", "tier", "binds_to", "machine_of")},
            "principal_channel": channel, "enc_key": enc_key, "read_by": [operator, hand, *([reader] if reader else [])],
            "after": before, **({"channel_answers": said} if said else {})}
    digest = hashlib.sha256(json.dumps(view, sort_keys=True).encode()).hexdigest()[:16]
    names = _names(leaf)
    notes = ["they stay on the shared request book: what they asked there is answered there, and pull requests stay there"]
    if not seat.get("binds_to"):
        notes.append("their seat names no person: check that this is a person or an agent, not a service that signs by itself")
    if seat.get("machine_of"):
        notes.append(f"this seat is a machine of {seat['machine_of']}: one that only reads asks for nothing, and needs no book")
    if chain.reader is None:
        notes.append("no service is named to read the request books: where a hosted console answers them, it would not see "
                     "what is asked in this one")
    if leaf is None:
        notes.append("they have no whoami, so nothing can tell their Reading Room to use the book: file one afterwards "
                     "(ops/seed-whoami.py)")
    return {"view": {**view, "asks_in": names and list(names), "request_book": pair and list(pair), "notes": notes},
            "digest": digest, "seat": seat, "claim": claim, "hand": hand,
            "finished": bool(pair) and names == pair and _usable(chain, keys, operator, pair)}


def _usable(chain: Any, keys: Any, operator: str, pair: tuple) -> bool:
    """Is everybody seated on the book, and does the operator hold its key, sealed post-quantum? A whoami that names it
    proves neither: another tool may have written it from the record of a run that stopped."""
    uuid, channel = pair
    return ({operator, chain.custodian} <= set(chain.writers(channel)) and operator in chain.mb.channel_listeners(channel)
            and not chain.unread_by_reader(channel) and keys.has_grant(uuid, operator, post_quantum=True) is True)


def _said(exc: Exception) -> str:
    """A refusal of the shared making step, in this tool's words."""
    text = str(exc).replace("join_accept", GIVE).replace("They were sent nothing. ", "")
    return text.replace("Run the join again", "Run this again").replace("run the join again", "run this again")


def _tell(ctx: Any, seat: dict, operator: str, pair: tuple, now: str) -> Optional[str]:
    """The operator's whoami names `pair`, everything else in it as it was: "named", or None when they have no whoami."""
    _uuid, _channel, book = _principal_book(ctx, seat)
    leaf, public = _whoami(book, operator)
    if leaf is None:
        return None
    if _names(leaf) != pair:
        leaf = copy.deepcopy(leaf)
        leaf["custodian"].update(request_book=pair[0], request_channel=pair[1])
        leaf["updated_at"] = now
        book.file_record(leaf, _WHOAMI, signer=ctx.signer, ytype="/ytypes/whoami/", public=public, anchor=True,
                         committed_at=now)
        _uuid, _channel, book = _principal_book(ctx, seat)
        if _names(_whoami(book, operator)[0]) != pair:
            raise LookupError("it was written and does not read back")
    return "named"


@tool(GIVE)
def give_request_book(ctx: Any, *, operator_address: str, deployment: Any = None,
                      their_request_book: Optional[int] = None, not_request_books: Optional[list] = None,
                      apply: bool = False, plan_digest: Any = None,
                      deliver: Optional[Callable[[str, str], bool]] = None) -> dict:
    """Give ONE seated operator a request book of their own, or finish giving it. `apply` false is the plan, nothing
    written: `{status: planned, plan_digest, seat, read_by, asks_in, request_book, notes}`; `status: nothing_to_do` when
    they ask in their own book already. `their_request_book` / `not_request_books`: what a person says of a channel no
    record explains, as in a join (`status: refused` with `unexplained_channels` asks for it).

    `apply=true` needs the plan's `plan_digest`. `status: done` when their whoami names the book; `needs_whoami` when they have
    none to name it; `stopped` when a step failed: they still ask where they did, and running it again finishes it."""
    if apply is not True and apply is not False:
        raise ValueError("apply must be true or false")
    dep = deployment if isinstance(deployment, dict) else {}
    said = {k: v for k, v in ((orb.CLAIM, their_request_book), (orb.WAIVED, not_request_books)) if v is not None}
    base = {"tool": GIVE, "operator_address": operator_address}

    def planned() -> tuple:
        try:
            return _plan(ctx, dep, operator_address, said, deliver), None
        except UnexplainedChannels as exc:
            return None, {**base, "status": "refused", "reason": str(exc),
                          "unexplained_channels": orb.unexplained_info(ctx, dep, exc.joiner, exc.channels)}
        except SeatRefused as exc:
            return None, {**base, "status": "refused", "reason": _said(exc)}
    if not (getattr(ctx, "signer", None) and ctx.stack is not None):
        return _routed(GIVE, "this hand has no signer or no archive to work on")
    if not apply:
        plan, no = planned()
        return no or {**base, **plan["view"], "plan_digest": plan["digest"],
                      "status": "nothing_to_do" if plan["finished"] else "planned"}
    from .seat_terms import _chain_lock  # noqa: PLC0415
    with _chain_lock(dep.get("genesis", "")):
        plan, no = planned()
        if no:
            return no
        out = {**base, **plan["view"], "plan_digest": plan["digest"]}
        if plan_digest != plan["digest"]:
            return {**out, "status": "refused", "reason": f"the plan is not the one you read (it is {plan['digest']} now); "
                                                          "nothing was written"}
        if plan["finished"]:
            return {**out, "status": "nothing_to_do"}
        now, here = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "They still ask where they did before. "
        try:
            uuid, channel, _key, audit = orb.make(ctx, dep, plan["seat"], custodian=plan["hand"], now=now, claim=plan["claim"],
                                                  only=orb.PAIR)
        except Exception as exc:  # noqa: BLE001 — some of it may be on the chain: the record finds it again
            why = _said(exc) if isinstance(exc, SeatRefused) else f"{type(exc).__name__}: {str(exc)[:200]}. Run this again"
            return {**out, "status": "stopped", "at": "book",
                    "reason": f"{here}{why.rstrip('.')}. If it says the same again, run check_request_books"}
        out.update(request_book=[uuid, channel], audit=audit)
        try:
            held = lambda: deliver.__self__.has_grant(uuid, operator_address, post_quantum=True) is True  # noqa: E731
            given = held() or (deliver(uuid, operator_address) is True and held())
        except Exception as exc:  # noqa: BLE001
            given, why = False, f" ({type(exc).__name__})"
        else:
            why = ""
        if not given:
            return {**out, "status": "stopped", "at": "key", "reason": f"{here}The book is made (channel {channel}), and its key "
                    f"could not be delivered to them{why}. Run this again"}
        try:
            told = _tell(ctx, plan["seat"], operator_address, (uuid, channel), now)
        except Exception as exc:  # noqa: BLE001
            return {**out, "status": "stopped", "at": "whoami", "reason": f"The book is made (channel {channel}) and they hold its "
                    f"key, but their whoami could not be changed to name it ({type(exc).__name__}: {str(exc)[:200]}). Run this again"}
        return {**out, "status": "done" if told else "needs_whoami",
                "asks_in": [uuid, channel] if told else out["asks_in"]}


__all__ = ["GIVE", "give_request_book"]
