"""`seat_status` (SR2 of docs/design/seat-answer-resend.md): did this seat land? A READ: it writes nothing, signs
nothing, mints nothing. It answers from the chain, the custodian's ch1 book and the joiner's new book:

    state:   landed | not_landed | partial | unknown
    steps:   [{step, done: True|False|None, evidence}]      None = could not be read, never guessed
    book:    {channel_id, book_uuid} | None
    answer:  none | kept | kept_delivered | rebuildable
    intake:  pending | accepted | unknown                   (as the caller read it; this tool has no intake)
    next:    resend | re_approve | finish | wait | ask_a_person | none
    words:   one plain sentence for the person at the console

WHAT A STEP'S EVIDENCE IS. Only reads this repo's own code already makes: the on-chain ACL of the request channel
and of the new book (`mnembook.channel_actants` / `channel_listeners`), the joiner's principal pointer
(`principal_channel_of`), the book's anchored root (`channel_custodian_metadata`), the leaves of the new book and of
ch1 (opened with the custodian's own key and LOADED to the anchored root, `onboarding._open_loaded`: a freshly
opened Databook answers every read as empty until it is loaded), and the index projection (`verify_projection`).
`scribe` and `fund` have no direct read in the toolbox's chain surface: a joiner who holds an ACL seat IS a
scribe (the pallet refuses the seat otherwise), so that step is reported done by that evidence, and `fund` is
reported `None` ("not read"), which never blocks `landed`. The directory step is NOT read here (it is a follow-up
of a seat, not part of `landed`): it is listed `None`.

HOLDS THE CUSTODIAN'S BOOK KEYS to open the books, so it is not for the lock-free read lane (design 4/7.4).
"""
from __future__ import annotations

from typing import Any, Optional

from ..registry import tool
from .. import seat_answer as sa
from .onboarding import _open_loaded
from .reads import _principal_book_uuid, _raw

_REQUIRED = ("request_seat", "book", "whoami", "principal", "anchored")
_SOURCES = ("ch1", "operator_seat", "principal_pointer", "stored_answer")   # reads that can name a candidate book


def _chan(v: Any) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def _safe(fn: Any, default: Any = None) -> tuple[Any, Optional[str]]:
    """(value, error-type). A read that raises is `unknown`, never a guess."""
    try:
        return fn(), None
    except Exception as exc:  # noqa: BLE001 — a failed read is an answer ("unknown"), not a crash
        return default, type(exc).__name__


def _words(state: str, nxt: str, missing: list[str], answer: str, intake: str, ambiguous: bool = False,
           seated: bool = False) -> str:
    if state == "landed":
        if intake == "accepted" or answer == "kept_delivered":
            return "The seat is complete and the answer has already been delivered. Nothing to do."
        if answer in ("none", "rebuildable"):      # no answer was kept, so nothing says the last steps ran
            return ("Their book and its records are in place, and the answer to this person did not arrive. The directory "
                    "record and an invite's access come after them, and were not checked.")
        return "The seat is complete. Only the answer to this person did not arrive."
    if state == "not_landed" and seated:
        return "No book of this archive has this person on it. Approving again is safe."
    if state == "not_landed":
        return "Nothing was made for this person yet. Approving again is safe."
    if state == "partial":
        return ("Some steps of the seat are done and some are not (" + ", ".join(missing)
                + "). Finishing the seat adopts the book that exists and makes nothing twice.")
    if nxt == "ask_a_person" and not ambiguous:
        return ("The seat was started (this person is on a book) but no record names the book made for "
                "them, so it may exist and may not. Nothing was changed. Do not approve again until a person has "
                "looked: that could make a second book.")
    if nxt == "ask_a_person":
        return "More than one book could be this person's. Nothing was changed; a person must pick one."
    return "We could not read the chain just now. Nothing was changed."


def _own_request_book(mb: Any, seat: dict) -> Optional[dict]:
    """`{uuid, channel}` of the seat's own request book, or None. RAISES on half a book or two different ones."""
    from physical.app_role import own_request_book  # noqa: PLC0415
    pair = own_request_book(seat)
    if pair is None:
        return None
    if pair[0] != _principal_book_uuid(mb, pair[1]):        # the canonical uuid of a channel, whatever the book is for
        raise ValueError("the request book on the seat names two different books")
    return {"uuid": pair[0], "channel": pair[1]}


def seat_status_in(ctx: Any, *, request_uuid: str, joiner: str, deployment: dict, intake_pending: Optional[bool] = None,
                   packet_available: bool = False, index_url: Optional[str] = None) -> dict:
    stack = _raw(ctx)
    mb = stack.mnembook
    ch1_book, ch1_channel = deployment.get("custodian_principal_book"), _chan(deployment.get("custodian_principal_channel"))
    rb_channel = _chan(deployment.get("custodian_request_channel"))
    steps: list[dict] = []
    errors: list[str] = []

    def step(name: str, done: Optional[bool], evidence: str) -> None:
        steps.append({"step": name, "done": done, "evidence": evidence})

    intake = "unknown" if intake_pending is None else ("pending" if intake_pending else "accepted")

    # candidate books for this joiner, from every source that can name one
    cands: dict[int, set] = {}
    stored = None
    ch1 = None
    own, own_err = None, None              # the joiner's OWN request book, as their seat in ch1 names it
    if ch1_book and ch1_channel > 0:
        ch1, err = _safe(lambda: _open_loaded(stack, ch1_book, ch1_channel, key=stack.key_for(ch1_book)))
        if err:
            errors.append("ch1")
        else:
            stored, serr = _safe(lambda: sa.SeatAnswerStore(ch1, signer=None).read(request_uuid))
            if serr:
                errors.append("stored_answer")
            if stored and stored.get("joiner") == joiner:
                cands.setdefault(_chan(stored["book"]["channel_id"]), set()).add("stored coordinates")
            else:
                stored = None
            from physical.app_role import MEMBERS_FOLDER, operator_seat_uuid  # noqa: PLC0415
            from physical.inventory import _uuid_shard  # noqa: PLC0415
            path = _uuid_shard(f"{MEMBERS_FOLDER}/active", operator_seat_uuid(joiner))
            seat, err = _safe(lambda: ch1.read_record(path) if ch1.has_path(path) else None)
            if err:
                errors.append("operator_seat")
            elif seat and _chan(seat.get("principal_channel")) > 0:
                cands.setdefault(_chan(seat["principal_channel"]), set()).add("operator_seat in ch1")
            if seat:
                own, own_err = _safe(lambda: _own_request_book(mb, seat))
            step("registry", bool(seat) if not err else None,
                 "operator_seat is filed in ch1" if seat else ("ch1 could not be read" if err else "no operator_seat in ch1"))
    else:
        step("registry", None, "the deployment names no ch1 book")
    if ch1 is None and ch1_book and ch1_channel > 0:
        step("registry", None, "ch1 could not be read")

    # request-book seat (2a): actant AND listener on their own request book when their seat names one, else the shared one.
    # First in the list, though read here: which book it is, only ch1 can say.
    request_book = own or {"uuid": deployment.get("custodian_request_book"), "channel": rb_channel}
    rb_channel = request_book["channel"]
    if own_err:
        errors.append("request_seat")
        step("request_seat", None, f"which request book is theirs could not be told ({own_err})")
    elif rb_channel > 0:
        acts, e1 = _safe(lambda: list(mb.channel_actants(rb_channel)))
        lis, e2 = _safe(lambda: list(mb.channel_listeners(rb_channel)))
        if e1 or e2:
            errors.append("request_seat")
            step("request_seat", None, f"read failed ({e1 or e2})")
        else:
            ok = joiner in acts and joiner in lis
            step("request_seat", ok, "actant and listener on the request channel" if ok else "not seated on the request channel")
    else:
        step("request_seat", None, "the deployment names no request channel")
    steps.insert(0, steps.pop())

    ptr, err = _safe(lambda: mb.principal_channel_of(joiner))
    if err:
        errors.append("principal_pointer")
    elif ptr:
        cands.setdefault(_chan(ptr), set()).add("chain principal pointer")

    # the kept answer, as the console should say it
    if stored and stored.get("status") == sa.STATUS_ANSWERED:
        answer = "kept_delivered" if stored.get("delivered") else "kept"
    else:
        answer = "none"

    book = None
    missing: list[str] = []
    if len(cands) > 1:
        out = {"state": "unknown", "steps": steps, "book": None, "answer": answer, "intake": intake,
               "next": "ask_a_person", "errors": sorted(set(errors)), "request_book": request_book, "candidates": [{"channel_id": c, "found_by": sorted(w)} for c, w in sorted(cands.items())]}
        out["words"] = _words("unknown", "ask_a_person", [], answer, intake, ambiguous=True)
        return {"tool": "seat_status", **out}

    if not cands:
        step("book", False, "no book names this joiner")
    else:
        (channel, found_by), = cands.items()
        bu, err = _safe(lambda: stored["book"]["book_uuid"] if stored and _chan(stored["book"]["channel_id"]) == channel
                        else _principal_book_uuid(mb, channel))
        if err:
            errors.append("book_uuid")
            step("book", None, f"book id could not be worked out ({err})")
        else:
            book = {"channel_id": channel, "book_uuid": bu}
            acts, e1 = _safe(lambda: list(mb.channel_actants(channel)))
            if e1:
                errors.append("book_acl")
                step("book", None, f"ACL read failed ({e1})")
            else:
                ok = joiner in acts           # a writer reads too: `provision_book` gives them no listener seat
                step("book", ok, f"found by {', '.join(sorted(found_by))}; joiner is actant" if ok
                     else f"found by {', '.join(sorted(found_by))}; joiner lacks a seat on it")
            root, err = _safe(lambda: mb.channel_custodian_metadata(channel))
            step("anchored", None if err else bool(root), "the book has an anchored root on the chain" if root
                 else ("root could not be read" if err else "the book has no anchored root"))
            if err:
                errors.append("root")
            db, err = _safe(lambda: _open_loaded(stack, bu, channel, key=stack.key_for(bu)))
            if err:
                errors.append("open_book")
                step("whoami", None, f"the book could not be opened ({err})")
                step("principal", None, "the book could not be opened")
            else:
                who, e = _safe(lambda: db.has_path("/whoami.yobj"))
                step("whoami", None if e else bool(who), "/whoami.yobj is in the book" if who else "/whoami.yobj is missing")
                lm, e = _safe(lambda: db.leaf_map())
                has_p = None if e else any(p.startswith("/principals/") for p in lm)
                step("principal", has_p, "a principal record is in the book" if has_p else "no principal record in the book")
            vp = getattr(getattr(ctx, "stack", None), "verify_projection", None)
            if callable(vp) and index_url:
                landed, e = _safe(lambda: bool(vp(bu, channel, index_url)))
                step("projection", None if e else landed,
                     "the index holds the book at its anchored root" if landed
                     else "the index does not hold it yet (the cascade reconciles; not a failure)")
            else:
                step("projection", None, "not read (no index to ask)")
    step("scribe", True if any(s["step"] in ("request_seat", "book") and s["done"] for s in steps) else None,
         "implied: the pallet seats only a scribe" if any(s["step"] in ("request_seat", "book") and s["done"] for s in steps)
         else "no seat to imply it")
    step("fund", None, "not read (a seated joiner needs no more)")
    step("directory", None, "not read here (a follow-up of a seat, not part of landed)")

    done = {s["step"]: s["done"] for s in steps}
    loose: list = []                      # channels they write to that no record explains
    # a read that could have NAMED a candidate book failed: a second book may exist that we cannot see
    source_errors = [e for e in errors if e in _SOURCES]
    if source_errors:
        state, nxt = "unknown", "wait"
    elif errors and not (book and all(done.get(r) for r in _REQUIRED)):
        state, nxt = "unknown", "wait"
    elif not cands:
        started, err = (None, None)
        seated, elsewhere, unlisted = done.get("request_seat") is True, True, None
        if seated:                  # they are on the shared request book: is there any other channel they write to?
            elsewhere, err = _safe(lambda: any(int(c) != rb_channel and joiner in mb.channel_actants(int(c))
                                               for c, _role in mb.books_for_address(joiner) or []))
        if not err and done.get("request_seat") is not None and elsewhere and ch1_book and ch1_channel > 0:
            # (no ch1, no own request books)
            # A joiner who gets their own request book as they join is not on the shared one, so not being on it proves nothing, and
            # whether they were to get one is not ours to know: the switch may have changed since, and callers do not send
            # it. The chain does know: a join that died before the seat was recorded left them writing to a channel of the
            # custodian's that no record explains.
            from .request_book_records import unexplained_for  # noqa: PLC0415
            started, err = _safe(lambda: unexplained_for(ctx, deployment, joiner))
            if err and seated:      # a channel of theirs is there and nothing says what it is
                unlisted, err = err, None
        if err:
            errors.append("memberships")
            state, nxt = "unknown", "wait"
        elif started:
            state, nxt = "unknown", "ask_a_person"
            loose = [{"channel_id": int(c), "found_by": ["writes to it"]} for c in started]
        elif done.get("request_seat") is False or (seated and (started is not None or not elsewhere)):
            # the request-book seat (2a) comes BEFORE provision (3), so no book can exist yet: nothing to adopt. Or they are
            # on it, and on no other channel: a join that stopped before it seated them left at most an empty channel of the
            # custodian's own, which is nobody's book
            state, nxt = "not_landed", "re_approve"
        else:
            # They write to another channel and nothing could say which it is: approving again could provision a SECOND
            # principal book, so a person must look.
            if unlisted:
                errors.append("memberships")
            state, nxt = "unknown", "ask_a_person"
    elif all(done.get(r) for r in _REQUIRED):
        state, nxt = "landed", ("none" if (intake == "accepted" or answer == "kept_delivered") else "resend")
    else:
        state, nxt = "partial", "finish"
        missing = [r for r in _REQUIRED if not done.get(r)]
    if state == "landed" and answer == "none" and packet_available:
        answer = "rebuildable"
    return {"tool": "seat_status", "state": state, "steps": steps, "book": book, "answer": answer, "intake": intake,
            "request_book": request_book, "next": nxt, "errors": sorted(set(errors)),
            "words": _words(state, nxt, missing, answer, intake, seated=done.get("request_seat") is True),
            **({"candidates": loose} if loose else {})}


@tool("seat_status")
def _seat_status_tool(ctx: Any, *, request_uuid: str, joiner: str, deployment: dict, intake_pending: Optional[bool] = None,
                      packet_available: bool = False, index_url: Optional[str] = None) -> dict:
    """Dispatch adapter. `{request_uuid, joiner, deployment: {custodian_principal_book, custodian_principal_channel,
    custodian_request_channel}, intake_pending?, packet_available?, index_url?}`. Writes nothing."""
    return seat_status_in(ctx, request_uuid=request_uuid, joiner=joiner, deployment=deployment or {},
                          intake_pending=intake_pending, packet_available=packet_available,
                          index_url=index_url or (deployment or {}).get("index_url"))
