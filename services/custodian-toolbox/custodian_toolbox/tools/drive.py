"""The custodian's own hands on the tenant's DRIVE (mnemdrive, `services/mnembyte`): which books it is on, connecting a
book, and stopping its access from now.

The drive files link records into a book as its own SEAT, so it must be a writer there and hold the book's key; with
the drive serving by grant (`MNEMBYTE_SERVE_GRANTED=1`) the chain's seats ARE the list of books it serves. These tools
change those seats for ONE address only — the drive seat the custodian's configuration names (`drive_seat`, passed by
the custodian session from `SESSION_DRIVE_SEAT`, never by a requester; and checked against this hand's own
`MNEM_DRIVE_SEAT` when the hand carries one). None of them is a general grant or revoke, and none is for a caller that
handles untrusted input.

`connect_drive` (governance.py) is the GOVERNED way in: a writer of a book asks, the custodian approves. `drive_connect`
here is the custodian acting on its own estate from the console — its click is the decision, and the record is the
console's ChainAction, which carries who clicked.

BOOKS THE DRIVE IS NEVER PUT ON, AND NEVER TAKEN OFF BY THESE TOOLS: the tenant's REQUEST BOOK (every operator's
correspondence — the drive's seat writes it to file its own asks), any PRINCIPAL book (key delivery reads there), the
custodian's estate LEDGER, and books of the SYSTEM projects. `request_book` is REQUIRED on every tool for that reason: a
guard that runs only when a caller remembers an optional argument is not a guard. Every read these gates make FAILS
CLOSED — a chain read that errors is a refusal, never a pass.

STOPPING ACCESS IS NOT REVOCATION, and the result says so. `end_drive_access` takes the drive's seat out of the book's
write and read sets: from then on the chain refuses its commits, the index refuses it read capabilities (the read gate
is actants ∪ listeners), and the drive stops serving the book within minutes, so its links stop opening. It does NOT
take back the book's content key, which the seat already holds — exactly the point `physical.connect_book` makes about
why it ships no inverse ("deletion is not revocation"). That is why this is named for what it does, from now.
"""
from __future__ import annotations

import os
from typing import Any, Optional

from ..registry import tool
from .governance import _drive_seat_refusal, _grant_seats_before, _grant_seats_landed, _now_iso, _seat_drive

#: what a COMPLETED stop does and does not do — carried on `done` results only
STOP_ACCESS_NOTE = ("From now on mnemdrive's seat can neither read nor write this book: the index refuses it read "
                    "access, the chain refuses its commits, and mnemdrive stops serving the book within minutes (at "
                    "most fifteen while the chain cannot be read), so its links stop opening. The book's key that the "
                    "seat already holds is NOT taken back.")


class _Refused(Exception):
    """A gate said no; the text is the routed reason."""


def _raw(ctx: Any) -> Any:
    return getattr(ctx.stack, "raw", ctx.stack) if ctx is not None and getattr(ctx, "stack", None) else None


def _routed(tool_name: str, reason: str, **extra: Any) -> dict:
    return {"tool": tool_name, "status": "routed", "reason": reason, **extra}


def _key_of(address: Any) -> str:
    """An address's PUBLIC KEY (hex) when it decodes as ss58, else the text itself — so a seat configured in another
    ss58 format is still the same seat (a stop that says "already off" because of a format must not happen)."""
    if not isinstance(address, str):
        return str(address)
    try:
        from scalecodec.utils.ss58 import ss58_decode
        return ss58_decode(address)
    except Exception:  # noqa: BLE001 — not ss58 (a test's short name): compare as written
        return address


def _has(members: Any, address: str) -> bool:
    want = _key_of(address)
    return any(_key_of(m) == want for m in (members or []))


def _check_seat(drive_seat: Any) -> None:
    """The seat must be the one this hand is configured for, when it carries one (`MNEM_DRIVE_SEAT`)."""
    if not isinstance(drive_seat, str) or not drive_seat.strip():
        raise _Refused("this custodian names no drive seat (the tenant's drive is not configured)")
    mine = (os.environ.get("MNEM_DRIVE_SEAT") or "").strip()
    if mine and _key_of(mine) != _key_of(drive_seat):
        raise _Refused("that is not this tenant's drive seat (MNEM_DRIVE_SEAT names another)")


def _channel_of(mb: Any, book_uuid: Any, what: str = "book") -> int:
    if not isinstance(book_uuid, str) or not book_uuid.strip():
        raise _Refused(f"name the {what} (its uuid)")
    try:
        cid = mb.channel_for_book(book_uuid)
    except Exception as exc:  # noqa: BLE001
        raise _Refused(f"could not resolve {what} {book_uuid!r} to a channel on chain ({type(exc).__name__}: {exc})")
    if not cid:
        raise _Refused(f"{what} {book_uuid!r} resolves to no channel on chain — this chain does not know it")
    return int(cid)


def _signer_for_channel(ctx: Any, mb: Any, channel_id: int, book_uuid: str) -> tuple:
    """`(signer, configurator)`: the key the pallet accepts for this channel's ACL — its configurator's."""
    ours = getattr(ctx.signer, "ss58_address", None)
    try:
        configurator = mb.channel_configurator_of(channel_id)
    except Exception as exc:  # noqa: BLE001
        raise _Refused(f"could not read channel {channel_id}'s configurator ({type(exc).__name__}: {exc}) — refusing "
                       f"rather than acting on doubt")
    if configurator and configurator != ours:
        held = ctx.signer_for(configurator) if hasattr(ctx, "signer_for") else None
        if held is None:
            raise _Refused(f"book {book_uuid} (channel {channel_id}) is configured by {configurator}, and only the "
                           f"configurator may change its seats — this hand signs as {ours} and holds no key for it")
        return held, configurator
    return ctx.signer, configurator


def _hand_addresses(ctx: Any) -> list:
    out = []
    for kp in (getattr(ctx, "signer", None), getattr(ctx, "sudo_signer", None),
               *dict(getattr(ctx, "signers", {}) or {}).values()):
        a = getattr(kp, "ss58_address", None)
        if a:
            out.append(a)
    out.extend(k for k in dict(getattr(ctx, "signers", {}) or {}) if isinstance(k, str))
    return out


def _own_request_channels(ctx: Any, mb: Any) -> set:
    """The channels of the operators' own request books, from the custodian's ch1. Refuses when they cannot be read."""
    from physical.request_books import own_request_books

    from .reads import _estate_coords
    raw = getattr(ctx.stack, "raw", ctx.stack)
    try:
        return {b["channel"] for b in own_request_books(
            raw, _estate_coords(ctx)[1], getattr(ctx.signer, "ss58_address", None))}
    except Exception as exc:  # noqa: BLE001
        raise _Refused(f"could not read which books are operators' own request books ({type(exc).__name__}: {exc}) — "
                       f"refusing rather than risk one")


def _forbidden_book(ctx: Any, mb: Any, cid: int, book_uuid: str, *, request_channel: int, drive_seat: str,
                    configurator: Optional[str]) -> None:
    """Raise when `cid` is a book the drive tools never touch. EVERY read fails closed."""
    if cid == request_channel:
        raise _Refused("that is the tenant's request book — every operator's correspondence; the drive tools never "
                       "touch it")
    if cid in _own_request_channels(ctx, mb):
        raise _Refused("that is an operator's own request book — their correspondence; the drive tools never touch it")
    try:
        from .reads import _estate_coords
        ledger_uuid, ledger_channel = _estate_coords(ctx)
    except Exception:  # noqa: BLE001 — no configured ledger is not a reason to refuse
        ledger_uuid, ledger_channel = "", ""
    if (ledger_uuid and ledger_uuid == book_uuid) or (ledger_channel and str(ledger_channel) == str(cid)):
        raise _Refused("that is the custodian's estate ledger — the drive tools never touch it")
    # A PRINCIPAL BOOK, whoever's: ask every address that could own it — its writers, its configurator, the drive
    # seat, and every key this hand holds (the custodian's own principal may list no writer but its configurator).
    try:
        writers = list(mb.channel_actants(cid) or [])
    except Exception as exc:  # noqa: BLE001
        raise _Refused(f"could not read channel {cid}'s writers ({type(exc).__name__}: {exc}) — refusing rather than "
                       f"risk a principal book")
    candidates = dict.fromkeys(a for a in [*writers, configurator, drive_seat, *_hand_addresses(ctx)] if a)
    for addr in candidates:
        try:
            pc = mb.principal_channel_of(addr)
        except Exception as exc:  # noqa: BLE001
            raise _Refused(f"could not read {addr}'s principal book ({type(exc).__name__}: {exc}) — refusing rather "
                           f"than risk a principal book")
        if pc and int(pc) == cid:
            raise _Refused(f"book {book_uuid} is {addr}'s principal book — a principal book is never touched by the "
                           f"drive tools (key delivery reads there)")
    # SYSTEM projects' books (the custodian's own: operator / arann …) — read from the ledger when it can be read
    try:
        from physical.app_registry import SYSTEM_APPS
        from .reads import _ledger
        _s, inv, routed, _stamp = _ledger(ctx, "drive_tools", inventory_book_uuid=None, inventory_channel=None)
        rows = [] if routed or inv is None else list(inv.list_book_registrations())
    except Exception:  # noqa: BLE001 — no readable ledger: the chain gates above are the guard
        rows = []
    for r in rows:
        if r.get("book_uuid") == book_uuid and str(r.get("project_id") or r.get("app_id") or "") in SYSTEM_APPS:
            raise _Refused(f"book {book_uuid} belongs to the system project {r.get('project_id') or r.get('app_id')!r} "
                           f"— the drive tools never touch the custodian's own books")


# ---- drive_books ----------------------------------------------------------------------------------------------

@tool("drive_books")
def drive_books(ctx: Any, *, drive_seat: Any, request_book: Any) -> dict:
    """Every book the drive's seat is on, from the CHAIN (`ChannelMembership` for the seat, each channel's actant and
    listener sets read back), with what the custodian's ledger says about it when it can be read.

    Emits `{"tool", "seat", "principal_channel", "books": [{"channel_id", "book_uuid", "writer", "listener",
    "kind": "book"|"principal"|"request_book", "purpose"?, "status"?}]}`. The seat's own principal book and the
    request book are listed and MARKED (a console offers no action on them), never hidden."""
    stack = _raw(ctx)
    try:
        _check_seat(drive_seat)
        if stack is None:
            raise _Refused("this hand has no chain reader")
        mb = stack.mnembook
        request_channel = _channel_of(mb, request_book, "request book")
        principal = mb.principal_channel_of(drive_seat)
        rows = list(mb.books_for_address(drive_seat) or [])
    except _Refused as e:
        return _routed("drive_books", str(e))
    except Exception as exc:  # noqa: BLE001
        return _routed("drive_books", f"could not read the drive seat's books on chain ({type(exc).__name__}: {exc})")
    principal = int(principal) if principal else None

    ledger: dict = {}
    try:                                     # names and purposes: the custodian's ledger, best effort
        from .reads import list_books
        for b in list_books(ctx, scope="all").get("books") or []:
            if b.get("book_uuid"):
                ledger[b["book_uuid"]] = b
    except Exception:  # noqa: BLE001 — a missing ledger costs names, never the chain's answer
        ledger = {}

    books, seen = [], set()
    for ch, _role in rows:
        try:
            cid = int(ch)
        except (TypeError, ValueError):
            continue
        if cid in seen:
            continue
        seen.add(cid)
        try:
            uuid = mb.book_uuid_of(cid)
            writer = _has(mb.channel_actants(cid), drive_seat)
            listener = _has(mb.channel_listeners(cid), drive_seat)
        except Exception as exc:  # noqa: BLE001
            books.append({"channel_id": cid, "book_uuid": None, "error": f"{type(exc).__name__}: {exc}"})
            continue
        if not (writer or listener):
            continue                         # a stale membership row: the sets are the truth
        kind = "principal" if principal == cid else "request_book" if cid == request_channel else "book"
        row = {"channel_id": cid, "book_uuid": uuid, "writer": writer, "listener": listener, "kind": kind}
        reg = ledger.get(uuid or "")
        if reg:
            row["purpose"], row["status"] = reg.get("purpose", ""), reg.get("status", "active")
        books.append(row)
    books.sort(key=lambda b: b["channel_id"])
    return {"tool": "drive_books", "seat": drive_seat, "principal_channel": principal, "books": books}


# ---- drive_connect --------------------------------------------------------------------------------------------

@tool("drive_connect")
def drive_connect(ctx: Any, *, book_uuid: Any, drive_seat: Any, request_book: Any,
                  committed_at: Optional[str] = None, deliver: Optional[Any] = None) -> dict:
    """The CUSTODIAN connects a book of its estate to the drive: seat the drive's seat as a writer and seal the book's
    key to it. Same seat-and-key act as `connect_drive`, without a request leaf — the custodian's console click is the
    decision (and its ChainAction the record).

    Refused, with nothing written: no configured drive seat (or one with no principal book to deliver into); a book
    the chain does not know; the request book, any principal book, the estate ledger, a system project's book; a
    channel whose configurator's key this hand does not hold; any read those gates need that fails.

    Emits `{"tool", "status": "done"|"failed"|"routed", "book_uuid", "channel_id", "drive", "seats", "reason"}`;
    `done` only when the drive got the key (seated without it is `failed`, naming what landed)."""
    stack = _raw(ctx)
    try:
        _check_seat(drive_seat)
        refused = _drive_seat_refusal(stack, drive_seat)
        if refused:
            raise _Refused(refused)
        mb = stack.mnembook
        request_channel = _channel_of(mb, request_book, "request book")
        cid = _channel_of(mb, book_uuid)
        signer, configurator = _signer_for_channel(ctx, mb, cid, book_uuid)
        _forbidden_book(ctx, mb, cid, book_uuid, request_channel=request_channel, drive_seat=drive_seat,
                        configurator=configurator)
        try:
            seats = _grant_seats_before(mb, cid, drive_seat, "writer")
        except Exception as exc:  # noqa: BLE001
            raise _Refused(f"could not read channel {cid}'s seats ({type(exc).__name__}: {exc})")
    except _Refused as e:
        return _routed("drive_connect", f"{e}; nothing was written")

    drive = _seat_drive(stack, cid, book_uuid, drive_seat, signer, deliver)
    base = {"tool": "drive_connect", "book_uuid": book_uuid, "channel_id": cid, "seats": seats,
            "at": committed_at or _now_iso()}
    if not drive["seated"]:
        landed = _grant_seats_landed(mb, cid, drive_seat, "writer", seats)
        if landed is None:
            what = "the chain refused seating the drive and the seats could not be re-read — check the book's ACL"
        elif landed:
            what = f"the chain refused part of seating the drive — {', '.join(landed)} landed"
        else:
            what = "the chain refused seating the drive — nothing was seated"
        return {**base, "status": "failed", "drive": {k: v for k, v in drive.items() if k != "chain_detail"},
                "landed": landed, "chain_detail": drive.get("chain_detail"), "reason": what}
    if not drive["key_delivered"]:
        return {**base, "status": "failed", "drive": drive,
                "reason": (f"seated the drive on book {book_uuid} (channel {cid}) — ITS KEY WAS NOT DELIVERED, so it "
                           f"cannot open the book yet: {drive.get('detail') or 'delivery failed'}")}
    return {**base, "status": "done", "drive": drive,
            "reason": f"connected book {book_uuid} (channel {cid}) to the drive: its seat writes it and holds its key"}


# ---- end_drive_access -----------------------------------------------------------------------------------------

def _seats_on(mb: Any, cid: int, seat: str) -> Optional[dict]:
    try:
        return {"writer": _has(mb.channel_actants(cid), seat), "reader": _has(mb.channel_listeners(cid), seat)}
    except Exception:  # noqa: BLE001
        return None


@tool("end_drive_access")
def end_drive_access(ctx: Any, *, book_uuid: Any, drive_seat: Any, request_book: Any,
                     committed_at: Optional[str] = None) -> dict:
    """STOP THE DRIVE'S ACCESS TO A BOOK FROM NOW: take the drive's seat out of the book's write and read sets.

    Acts on the configured drive seat only, and never on the books the drive tools never touch (the request book,
    any principal book — the seat's own included —, the estate ledger, a system project's book). A seat already off
    is `done` with `already_off: true` and nothing written. What came off is READ BACK from the chain, never inferred
    from whether a call raised: a removal that landed and then lost its socket is reported as landed. A partial stop
    is `failed`, names the seats still on, and a re-run finishes it. `note` (`STOP_ACCESS_NOTE`) rides `done` results
    only; a `failed` one says what access remains.

    Emits `{"tool", "status": "done"|"failed"|"routed", "book_uuid", "channel_id", "removed": [...]|None,
    "still_on": [...]|None, "already_off", "note", "reason"}`."""
    stack = _raw(ctx)
    try:
        _check_seat(drive_seat)
        if stack is None:
            raise _Refused("this hand has no chain reader")
        mb = stack.mnembook
        request_channel = _channel_of(mb, request_book, "request book")
        cid = _channel_of(mb, book_uuid)
        before = _seats_on(mb, cid, drive_seat)
        if before is None:
            raise _Refused(f"could not read channel {cid}'s seats")
        if not (before["writer"] or before["reader"]):
            return {"tool": "end_drive_access", "status": "done", "book_uuid": book_uuid, "channel_id": cid,
                    "removed": [], "still_on": [], "already_off": True, "note": STOP_ACCESS_NOTE,
                    "at": committed_at or _now_iso(),
                    "reason": f"the drive's seat is not on book {book_uuid} (channel {cid}) — nothing to stop"}
        signer, configurator = _signer_for_channel(ctx, mb, cid, book_uuid)
        _forbidden_book(ctx, mb, cid, book_uuid, request_channel=request_channel, drive_seat=drive_seat,
                        configurator=configurator)
    except _Refused as e:
        return _routed("end_drive_access", f"{e}; nothing was written")

    failure = None
    # THE WRITE SEAT FIRST: once it is gone the drive stops serving the book (it serves by write seat) and the chain
    # refuses its commits, which is the part that matters most if the second step fails.
    for seat, call in (("writer", mb.remove_actant), ("reader", mb.remove_listener)):
        if not before[seat]:
            continue
        try:
            call(cid, drive_seat, signer=signer)
        except Exception as exc:  # noqa: BLE001 — what landed is read back below, not guessed from the raise
            failure = f"{type(exc).__name__}: {exc}"
            break
    after = _seats_on(mb, cid, drive_seat)
    base = {"tool": "end_drive_access", "book_uuid": book_uuid, "channel_id": cid, "already_off": False,
            "at": committed_at or _now_iso()}
    if after is None:
        return {**base, "status": "failed", "removed": None, "still_on": None, "chain_detail": failure,
                "reason": (f"the seats on book {book_uuid} could not be read back after the stop — check the book's "
                           f"access, then run it again")}
    removed = [s for s in ("writer", "reader") if before[s] and not after[s]]
    still_on = [s for s in ("writer", "reader") if after[s]]
    if still_on:
        remains = ("it can still read the book" if still_on == ["reader"] else
                   "it can still write and read the book")
        return {**base, "status": "failed", "removed": removed, "still_on": still_on, "chain_detail": failure,
                "reason": (f"the drive's access to book {book_uuid} is NOT fully stopped — {remains} (still on as "
                           f"{', '.join(still_on)}); run it again to finish")}
    return {**base, "status": "done", "removed": removed, "still_on": [], "note": STOP_ACCESS_NOTE,
            "reason": f"the drive's access to book {book_uuid} (channel {cid}) is stopped from now"}
