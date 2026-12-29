"""An operator's OWN request book, made as they join (docs/design/request-books-post-quantum.md, option D, RB4c).

Every step can be the last one of a run that stopped, so the order is the rule:

  1. their seat is on record in ch1, naming their principal book: the next run finds that book and makes no second one;
  2. the channel is made. Stopping here leaves an empty channel with no key and nobody on it: harmless, and
     `check_request_books` names it;
  3. the seat names the channel. From here every guard treats it as an operator's own request book;
  4. only then is its key made and escrowed, and only after that is anyone seated. A key is never made over one that may
     exist: the keyring is asked, then the escrow, and a channel in use whose key is in neither is refused. Of two runs
     each making one, the first to reach the escrow wins, and both go on with that one (`Stack.settle_escrow`).

ch1 has other writers, and some do not check what they overwrite. So the record is written pinned to what was read, and
`confirm` reads it back, before the operator is told anything, and puts it back if another writer dropped it.
"""
from __future__ import annotations

import time
from typing import Any, Optional

from .seat_record import _raw
from .tools import chain as chain_tools
from .tools.reads import _estate_coords
from .tools.seat_records import SeatRefused, UnexplainedChannels

#: The deployment's switch. It decides only which book a NEW join gets.
SWITCH = "own_request_books"
#: The two fields of a seat that name its operator's request book.
PAIR = ("request_book", "request_channel")
#: What a person may say of a channel no record explains (`answers`).
PRINCIPAL, CLAIM, WAIVED = ANSWERS = ("their_principal_book", "their_request_book", "not_request_books")


def recorded(ctx: Any, dep: dict, joiner: str, custodian: str) -> Optional[tuple]:
    """`(uuid, channel)` of the request book already on `joiner`'s active seat, or None. RAISES when it cannot be read.
    ch1 is the deployment's, else this hand's own, as `chain.grant` finds it."""
    from physical.request_books import own_request_books  # noqa: PLC0415
    ch1 = dep.get("custodian_principal_channel") or _estate_coords(ctx)[1]
    return next(((b["uuid"], int(b["channel"])) for b in own_request_books(_raw(ctx.stack), ch1, custodian)
                 if b["operator_address"] == joiner and b["state"] == "active"), None)


def due(ctx: Any, dep: dict, principal: dict, *, joiner: str, custodian: str, shared_only: bool,
        params: Optional[dict] = None) -> bool:
    """Whether this join is seated on the joiner's own request book. Always when their seat names one already, or a person
    says which one is theirs, whatever the switch says now: nobody is moved back to the shared book. Else when the
    archive makes them, the joiner was born post-quantum native, and they are not on the shared book already: running a
    finished join again moves nobody (RB5 does). `shared_only`: a service seat, or a listener-only machine. The preview
    and the seat both ask here."""
    from content.keydelivery import carries_pq_seed_entry  # noqa: PLC0415
    on = dep.get(SWITCH)
    if on is not None and type(on) is not bool:
        raise SeatRefused(f"the deployment's {SWITCH} is true or false, got {on!r}; nothing was written")
    try:
        there, claim = recorded(ctx, dep, joiner, custodian), (params or {}).get(CLAIM)
        if there:
            if claim not in (None, there[1]):
                raise SeatRefused(f"{joiner}'s request book is on record already, on channel {there[1]}, not {claim}. Nothing "
                                  "was written")
            return True
        if claim is None and (not on or shared_only or not carries_pq_seed_entry(principal)):
            return False
        mb, shared = _raw(ctx.stack).mnembook, int(dep.get("custodian_request_channel") or 0)
        if claim is None and shared and joiner in {*mb.channel_actants(shared), *mb.channel_listeners(shared)}:
            return False
    except SeatRefused:
        raise
    except Exception as exc:  # noqa: BLE001
        raise SeatRefused(f"join_accept cannot seat {joiner} on the request book: which operators have their own could "
                          f"not be read ({exc}). Nothing was written") from None
    if not (dep.get("custodian_principal_book") and dep.get("custodian_principal_channel")):
        raise SeatRefused("an own request book is recorded in the custodian's principal book, and the deployment names "
                          "none; nothing was written")
    refuse_rotated(ctx.stack, dep, joiner, custodian)
    _refuse_unlisted(ctx, dep, joiner, params or {})             # with a claim too: their principal book may be lost as well
    return True


def usual_spelling(address: Any) -> bool:
    """The ONE spelling an address may join under. Never a list of the others: the chain and the signature check decode some
    that our own decoder does not know, so a list would always miss one."""
    from content.directory_machine import is_canonical_address  # noqa: PLC0415
    return is_canonical_address(address)


def refuse_rotated(stack: Any, dep: dict, joiner: str, custodian: Optional[str] = None) -> None:
    """A rotated address can never be seated again: its key was replaced, maybe because it was stolen. Said before anything is
    written, on every join: the seat's record is the last write, and would only fail after the keys were given out. One key has
    many spellings, and every record is kept by the usual one, so any other is refused too."""
    from content.book_id import book_uuid  # noqa: PLC0415
    from content.directory_machine import same_address  # noqa: PLC0415
    from physical.request_books import ch1_channel, seats_at  # noqa: PLC0415
    if not usual_spelling(joiner):
        raise SeatRefused(f"{joiner} is not the usual spelling of an address, and every record here is kept by the usual one; "
                          "nothing was written")
    try:
        raw = _raw(stack)
        channel = ch1_channel(raw, dep.get("custodian_principal_channel") or _estate_coords(None)[1], custodian)   # as `recorded`
        uuid = book_uuid(raw.mnembook.genesis_hash(), channel)       # the channel's own, as `own_request_books` reads it
        book = raw.conversation_book(uuid, channel, key=raw.key_for(uuid))
        gone = any(same_address(s.get("operator_address"), joiner) for _state, s in
                   seats_at(book, raw.mnembook.channel_custodian_metadata(channel), states=("rotated",)))
    except Exception as exc:  # noqa: BLE001
        raise SeatRefused(f"the custodian's seats could not be read ({type(exc).__name__}: {str(exc)[:200]}); nothing was "
                          "written") from None
    if gone:
        raise SeatRefused(f"{joiner} is a rotated address and can never be seated again; nothing was written")


def file_seat(stack: Any, dep: dict, seat: dict, *, signer: Any, now: str, **only: Any) -> str:
    """File the joiner's seat in ch1, or stop the join. `only`: as `file_operator_seat_pinned` takes it."""
    try:
        return stack.file_operator_seat(dep["custodian_principal_book"], int(dep["custodian_principal_channel"]), seat,
                                        signer=signer, committed_at=now, **only)
    except Exception as exc:  # noqa: BLE001
        raise SeatRefused(f"join_accept stopped: the seat of {seat['operator_address']} could not be recorded "
                          f"({type(exc).__name__}: {exc}). They were sent nothing. Run it again") from exc


def heard(ctx: Any, dep: dict, joiner: str, params: dict) -> tuple:
    """`(params, answers)`: what a person said, checked (`answers`), and the seat's params with a principal book they named
    put where one that is being adopted goes (`existing`). The preview and the seat both start here."""
    from content.book_id import book_uuid  # noqa: PLC0415
    said, mine = answers(ctx, dep, joiner, params), params.get(PRINCIPAL)
    if mine is None:
        return params, said
    return {**params, "existing": {"channel_id": mine,
                                   "book_uuid": book_uuid(_raw(ctx.stack).mnembook.genesis_hash(), mine)}}, said


def answers(ctx: Any, dep: dict, joiner: str, params: dict) -> list:
    """What a person said of channels no record explains, checked, as the preview shows it and its digest covers it:
    `[{channel, said, writers, holds, may_be_their_request_book}]`, or `[]` when nothing was said. `their_request_book` is
    the ONE channel that is this joiner's request book, off the record; `their_principal_book` the one that is their
    principal book, left by a join that stopped or whose seat was lost; `not_request_books` are channels that are none of
    theirs. `holds`: its top folders. `may_be…` and `holds` are None for a channel that cannot be looked into: such a one
    can still be waved through (the joiner can make a channel of theirs unreadable), and never claimed."""
    claim, waived, mine = params.get(CLAIM), params.get(WAIVED) or [], params.get(PRINCIPAL)
    if not isinstance(waived, list) or any(type(c) is not int for c in waived):
        raise SeatRefused(f"{WAIVED} is a list of channel numbers; nothing was written")
    if claim is not None and (type(claim) is not int or claim in waived):
        raise SeatRefused(f"{CLAIM} is one channel number, and not one of {WAIVED}; nothing was written")
    if mine is not None and (type(mine) is not int or mine == claim or mine in waived):
        raise SeatRefused(f"{PRINCIPAL} is one channel number, and is not named as anything else; nothing was written")
    if mine is not None and params.get("existing") and str(params["existing"].get("channel_id")) != str(mine):
        raise SeatRefused(f"their principal book is channel {params['existing'].get('channel_id')} already, not {mine}; "
                          "nothing was written")
    if claim is not None and str((params.get("existing") or {}).get("channel_id")) == str(claim):
        raise SeatRefused(f"channel {claim} is named both as their principal book and as their request book; nothing was "
                          "written")
    if str((params.get("existing") or {}).get("channel_id")) in map(str, waived):
        raise SeatRefused(f"channel {params['existing']['channel_id']} is the principal book this join already works on: it "
                          f"cannot be in {WAIVED}; nothing was written")
    if claim is None and mine is None and not waived:
        return []
    if dep.get("custodian_principal_book") and dep.get("custodian_principal_channel"):
        refuse_rotated(ctx.stack, dep, joiner)      # what is said of their channels is not looked into for one
    from .tools.request_book_records import request_book_view  # noqa: PLC0415 — it imports the toolbox's own tools
    out, why = [], None
    try:
        ledger, chain = request_book_view(ctx, dep)
        owners = {b["channel"]: b["operator_address"] for b in ledger.operator_request_books()}
        on_record = next((s.get("principal_channel") for s in ledger.list_operator_seats()
                          if s.get("operator_address") == joiner), None)
        if on_record and str(on_record) in map(str, waived):     # or a second one is made, and the seat moved to it
            raise SeatRefused(f"channel {on_record} is the principal book of {joiner}: their seat names it. It cannot be in "
                              f"{WAIVED}. Nothing was written")
        if mine is not None:
            why, holds = _principal_looked_into(ctx, chain, owners, joiner, mine)
            if why:
                raise SeatRefused(f"channel {mine} cannot be the principal book of {joiner}: {why}. Nothing was written")
            if on_record and str(on_record) != str(mine):
                raise SeatRefused(f"channel {mine} cannot be the principal book of {joiner}: their seat names channel "
                                  f"{on_record} already. Nothing was written")
            out.append({"channel": mine, "said": "their principal book", "writers": chain.seated(mine), "holds": holds,
                        "under": chain.mb.channel_parent(mine) if chain.mb.supports_namespaces() else None,
                        "may_be_their_request_book": holds is not None and set(holds) <= {".ytypes"}})
        if claim is not None:
            why, holds = _looked_into(ctx, chain, owners, joiner, claim)
            # as it will be, not as far as a stopped run got: the custodian is seated on it, and the reader (whom the plan
            # names) left out. A run that stopped keeps its approval
            out.append({"channel": claim, "said": "their request book", "holds": holds,
                        "writers": sorted({*chain.seated(claim), chain.custodian} - {chain.reader}),
                        "may_be_their_request_book": why is None})
    except SeatRefused:
        raise
    except Exception as exc:  # noqa: BLE001
        raise SeatRefused(f"the channels that were named could not be read ({type(exc).__name__}: {exc}); nothing was "
                          "written") from None
    if why:
        raise SeatRefused(f"channel {claim} cannot be the request book of {joiner}: {why}. Nothing was written")
    return out + [_waived_row(ctx, chain, owners, joiner, channel) for channel in sorted(set(waived))]


def _waived_row(ctx: Any, chain: Any, owners: dict, joiner: str, channel: int) -> dict:
    """A channel that is none of theirs, with what was seen in it: what it may be after all is for the person to weigh."""
    no = None
    try:
        no, holds = _looked_into(ctx, chain, owners, joiner, channel)
        may_be = no is None
    except Exception:  # noqa: BLE001 — said on the card
        may_be = holds = None
    return {"channel": channel, "said": "none of theirs", "writers": chain.seated(channel), "holds": holds,
            "may_be_their_request_book": may_be, **({"may_be_their_principal_book": True} if no == _IS_PRINCIPAL else {})}


_IS_PRINCIPAL = "it is a principal book"


def _looked_into(ctx: Any, chain: Any, owners: dict, joiner: str, channel: int) -> tuple:
    """`(why, holds)`: why `channel` cannot be `joiner`'s own request book, or None, and its top folders when it was opened.
    RAISES when it cannot be told. `owners`: whose request book each channel on record is."""
    from content.book_id import book_uuid  # noqa: PLC0415
    raw = _raw(ctx.stack)
    uuid = book_uuid(raw.mnembook.genesis_hash(), channel)
    if owners.get(channel, joiner) != joiner:
        return f"it is the request book of {owners[channel]}", None
    why = chain.pair_problem(uuid, channel, joiner)
    if why:
        return why, None
    if joiner not in raw.mnembook.channel_actants(channel):
        return f"{joiner} does not write to it", None
    key = raw.key_for(uuid) if uuid in raw.keyring.book_uuids() else raw.escrowed_key(uuid)
    if key is None:
        return "its key is in neither this custodian's keyring nor the escrow", None
    root = raw.mnembook.channel_custodian_metadata(channel)
    if not root:                                     # None: something was filed and never anchored, so nobody can list it
        return None, [] if raw.mnembook.is_never_anchored(channel) else None
    book = raw.conversation_book(uuid, channel, key=key)
    book.load(root)
    # The joiner writes here, so a whoami alone proves nothing: it counts when it says that this IS the principal book.
    whoami = book.read_record("/whoami.yobj") if book.has_path("/whoami.yobj") else {}
    if str((whoami.get("principal_book") or {}).get("channel")) == str(channel):
        return _IS_PRINCIPAL, None
    return None, sorted({p.strip("/").split("/")[0] for p in book.leaf_map()})


def _principal_looked_into(ctx: Any, chain: Any, owners: dict, joiner: str, channel: int) -> tuple:
    """`(why, holds)`: why `channel` cannot be `joiner`'s PRINCIPAL book, or None, and its top folders: `[]` when nothing was
    ever filed in it, None when something was and never anchored, so nobody can list it. RAISES when it cannot be told."""
    from content.book_id import book_uuid  # noqa: PLC0415
    raw = _raw(ctx.stack)
    uuid = book_uuid(raw.mnembook.genesis_hash(), channel)
    if channel in owners:
        return f"it is the request book of {owners[channel]}", None
    why = chain.pair_problem(uuid, channel, joiner, principal=True)
    if why:
        return why, None
    if joiner not in raw.mnembook.channel_actants(channel):
        return f"{joiner} does not write to it", None
    if raw.mnembook.is_never_anchored(channel):
        return None, []
    key = raw.key_for(uuid) if uuid in raw.keyring.book_uuids() else raw.escrowed_key(uuid)
    if key is None:
        return "its key is in neither this custodian's keyring nor the escrow", None
    root = raw.mnembook.channel_custodian_metadata(channel)
    if not root:
        return None, None
    book = raw.conversation_book(uuid, channel, key=key)
    book.load(root)
    holds = sorted({p.strip("/").split("/")[0] for p in book.leaf_map()})
    if book.has_path("/whoami.yobj"):
        whoami = book.read_record("/whoami.yobj")
        named = str((whoami.get("principal_book") or {}).get("channel"))
        if whoami.get("operator_address") != joiner or named != str(channel):
            return f"its whoami is of {whoami.get('operator_address')} and names channel {named}", None
    elif set(holds) - {"principals", ".ytypes"}:         # what a join files before the whoami, and nothing else
        return f"it holds {', '.join(holds)} and no whoami, so it may be another book of theirs", None
    return None, holds


def adopt_principal(ctx: Any, dep: dict, joiner: str, uuid: str, channel: int, *, custodian: str) -> bytes:
    """Finish the principal book a person named, whatever the join that made it had done: its key (a new one only when nothing
    was ever filed in it), then the seats."""
    raw = _raw(ctx.stack)
    key = _key(raw, joiner, uuid, channel, what="principal book",
               unused=lambda: raw.mnembook.is_never_anchored(channel))
    for who in (custodian, joiner):                          # a writer needs no reader's seat, as `provision_book` has it
        got = chain_tools.grant(ctx, channel_id=channel, address=who, tier="actant",
                                ch1_channel=dep.get("custodian_principal_channel"))
        if got.get("status") in ("routed", "failed", "refused"):
            raise SeatRefused(f"join_accept could not seat {who} on the principal book (channel {channel}): "
                              f"{got.get('reason')}. Run it again once that is fixed")
    return key


#: How much of the unexplained channels a refused preview carries: the joiner decides how many there are and what is in them.
SHOWN_CHANNELS, SHOWN_FOLDERS, SHOWN_LETTERS, SHOWN_SECONDS = 20, 20, 80, 8.0


def unexplained_info(ctx: Any, dep: dict, joiner: str, loose: list) -> dict:
    """What a console shows of them, so that a person can answer: `{joiner, total, channels}`. Never a reason to fail or to
    wait long: a channel there was no time for, or that cannot be read, is there by its number alone. `holds_total` says
    how many folders there are when `holds` is cut short."""
    from .tools.request_book_records import request_book_view  # noqa: PLC0415 — it imports the toolbox's own tools
    first, rows, until = loose[:SHOWN_CHANNELS], [], time.monotonic() + SHOWN_SECONDS
    try:
        ledger, chain = request_book_view(ctx, dep)
        owners = {b["channel"]: b["operator_address"] for b in ledger.operator_request_books()}
        for channel in first:
            if time.monotonic() > until:
                break
            row = _waived_row(ctx, chain, owners, joiner, channel)
            del row["said"]
            if row["holds"]:
                row.update(holds_total=len(row["holds"]), holds=[str(f)[:SHOWN_LETTERS] for f in row["holds"][:SHOWN_FOLDERS]])
            rows.append(row)
    except Exception:  # noqa: BLE001
        pass
    return {"joiner": joiner, "total": len(loose), "channels": rows + [{"channel": c} for c in first[len(rows):]]}


def _refuse_unlisted(ctx: Any, dep: dict, joiner: str, params: dict) -> None:
    """Before anything is written: a channel of the custodian's that this joiner writes to and that nothing explains may be a
    principal or a request book of theirs whose record was lost. Making new ones would split what they file, so a person
    looks first and says which (`answers`)."""
    from .tools.request_book_records import unexplained_for  # noqa: PLC0415 — it imports the toolbox's own tools
    named = [*(params.get(WAIVED) or []), params.get(CLAIM), (params.get("existing") or {}).get("channel_id")]
    try:
        loose = unexplained_for(ctx, dep, joiner, named=named)
    except Exception as exc:  # noqa: BLE001
        raise SeatRefused(f"which channels {joiner} writes to already could not be read ({exc}); nothing was written") from None
    if loose:
        raise UnexplainedChannels(f"{joiner} already writes to channel {', '.join(map(str, loose))}, which no record explains: it may "
                          "be a book of theirs that is off the record. Nothing was written. A person looks "
                          "(check_request_books) and previews this again, saying what it is: their principal book "
                          f"(`{PRINCIPAL}`), their request book (`{CLAIM}`), or none of theirs (`{WAIVED}`)", joiner, loose)


def _key(raw: Any, joiner: str, uuid: str, channel: int, *, what: str = "request book", unused: Any = None) -> bytes:
    """The book's one key, in this keyring and in escrow: wherever it is already, or a new one when there certainly is none.
    `unused()`: whether the channel can have no key anybody needs; by default, that nothing is in it and nobody is on it."""
    mb, held = raw.mnembook, None
    if uuid in raw.keyring.book_uuids():              # not `key_for`: a ring's default key answers for any book
        held = raw.key_for(uuid)
    try:
        if held is not None:
            key = raw.settle_escrow(uuid, held)
        else:
            key = raw.take_escrowed_key(uuid)
        if key is None and (unused() if unused else not (
                mb.channel_custodian_metadata(channel)
                or {*mb.channel_actants(channel), *mb.channel_listeners(channel)})):
            key = raw.mint_book_key_once(uuid)
    except Exception as exc:  # noqa: BLE001 — unread is never "there is none"
        raise SeatRefused(f"the key of {joiner}'s {what} (channel {channel}) could not be settled with the escrow "
                          f"({type(exc).__name__}: {exc}), so nobody was seated on it. Run the join again") from None
    if key is None:
        raise SeatRefused(f"the {what} of {joiner} (channel {channel}) is in use and its key is not in this "
                          "custodian's keyring. A new key would lose what is in it: bring the keyring up to date, then "
                          "run the join again")
    if held is not None and key != held:
        raise SeatRefused(f"this custodian's keyring and its escrow hold different keys for {joiner}'s {what} "
                          f"(channel {channel}). Nobody was seated on it: compare them with ops/keyring-escrow.py check")
    return key


def make(ctx: Any, dep: dict, seat: dict, *, custodian: str, now: str, claim: Optional[int] = None,
         only: Optional[tuple] = None) -> tuple:
    """Make, or finish making, the request book of `seat`'s operator (whose seat is on record): `(uuid, channel, key,
    audit)`. `claim`: the channel a person says it is (checked by `answers`), put on record instead of making one. Raises
    `SeatRefused` when it cannot be finished; running the join again carries on from there. `only`: `PAIR` when `seat` was
    merely READ from ch1: the rest of it stays as it is there by then. A join leaves it out: its seat comes from what the
    joiner has just proved, so what another writer put in its place is put right (`confirm`)."""
    from content.book_id import book_uuid  # noqa: PLC0415
    from physical.request_books import request_book_reader  # noqa: PLC0415
    joiner, raw, mb = seat["operator_address"], _raw(ctx.stack), _raw(ctx.stack).mnembook
    audit: list = []
    pair = recorded(ctx, dep, joiner, custodian)
    if pair and claim not in (None, pair[1]):
        raise SeatRefused(f"join_accept stopped: another run put {joiner}'s request book on record as channel {pair[1]}, and "
                          f"this one was approved for channel {claim}. They were sent nothing. Preview it again")
    made = pair is None and claim is None
    if pair is None and claim is not None:
        pair = (book_uuid(mb.genesis_hash(), claim), claim)
        _name(ctx, dep, seat, pair, now=now, only=only)
        confirm(ctx, dep, seat, pair, custodian=custodian, now=now, only=only)
    if made:
        raw.require_escrow("own request book")
        # Not `create_book`: that also seats the conversation-reading agent on every new book, and this one is private.
        channel = int(mb.create_channel(custodian, signer=ctx.signer))
        pair = (book_uuid(mb.genesis_hash(), channel), channel)
        mb.set_book_uuid(channel, pair[0], signer=ctx.signer)
        _name(ctx, dep, seat, pair, now=now, only=only)
        confirm(ctx, dep, seat, pair, custodian=custodian, now=now, only=only)       # before there is a key to protect
    uuid, channel = pair
    audit.append({"step": "request_book", "skipped": not made, "kuri": uuid})
    key = _key(raw, joiner, uuid, channel)
    # The service that reads the request books comes before the joiner: nobody is given a book to ask in that nobody sees.
    reader, _problem = request_book_reader()                 # a problem stopped the join before its first write
    for who, tier in ((custodian, "actant"), *([(reader, "listener")] if reader not in (None, custodian) else ()), (joiner, "actant"),
                      (joiner, "listener")):
        got = chain_tools.grant(ctx, channel_id=channel, address=who, tier=tier,
                                ch1_channel=dep["custodian_principal_channel"])
        if got.get("status") in ("routed", "failed", "refused"):
            raise SeatRefused(f"join_accept could not seat {who} on the request book (channel {channel}): "
                              f"{got.get('reason')}. Run it again once that is fixed")
        if who == joiner:
            audit.append({"step": f"request_seat_{tier}", "skipped": got.get("skipped", False),
                          "tx_hash": got.get("tx_hash", "")})
    confirm(ctx, dep, seat, pair, custodian=custodian, now=now, key=key, only=only)
    return uuid, channel, key, audit


def _name(ctx: Any, dep: dict, seat: dict, pair: tuple, *, now: str, only: Optional[tuple]) -> None:
    """Their seat names `pair` (`only`: as `make` takes it)."""
    file_seat(ctx.stack, dep, {**seat, "request_book": pair[0], "request_channel": pair[1]}, signer=ctx.signer, now=now,
              **({"only": only} if only else {}))


def confirm(ctx: Any, dep: dict, seat: dict, pair: tuple, *, custodian: str, now: str, key: Optional[bytes] = None,
            only: Optional[tuple] = None) -> None:
    """The record still names this book, and the escrow still holds this key. What another writer dropped is put back; a record
    that names another book, or another key, stops the join."""
    joiner = seat["operator_address"]
    try:
        there = recorded(ctx, dep, joiner, custodian)
        if there is None:
            _name(ctx, dep, seat, pair, now=now, only=only)
            there = recorded(ctx, dep, joiner, custodian)
        kept = _raw(ctx.stack).settle_escrow(pair[0], key) if key is not None else None
    except SeatRefused:
        raise
    except Exception as exc:  # noqa: BLE001
        raise SeatRefused(f"join_accept stopped: the record of {joiner}'s request book could not be read back "
                          f"({type(exc).__name__}: {exc}). They were sent nothing. Run it again") from None
    if there != pair or kept != key:
        raise SeatRefused(f"join_accept stopped: another run changed the request book of {joiner} (channel {pair[1]}). They "
                          "were sent nothing. Run check_request_books before anything else")
