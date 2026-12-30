"""Let in an address the custodian ALREADY APPROVED BY HAND, without asking them a second time (`invite_address`'s tick).

THE APPROVAL. `invite_address(let_in=True)` (and `workstation=True` where a namespace is read and write) is one approval by
a human. After the invite is filed and its link sealed, `make_ready` does the two sudo acts for that ONE address
(`scribe_add`, then `fund`), and LAST writes `auto_seat` on the invite. Nothing before that last write lets this rule seat
anybody, so an approval that stops part way leaves an ordinary invite: the join card, as without the tick. Both acts read the
chain first, so nobody is paid twice. The address keeps the permission and the funds if it never joins.

THE SEAT. `seat_invited_address` looks at one waiting join. It seats it only when `lane_refusal` finds nothing against it, on
what is true NOW: the packet's own signatures verify; the invite is for one address, carries `auto_seat`, is open and
unexpired; the packet is from that address (by the chain's key); the address is NEW to the archive (or this same seat, begun
and not finished); the joining machine does not call itself headless; the asker may still ask, nobody asked to cancel, and
each namespace is what the invite was filed with (`address_seat_refusal`). The seat itself (`join_accept`, `auto_seat`) asks
all of that again before its first write, before it makes a book, and before it gives anything. IT SIGNS NO SUDO ACT
(`onboarding.NO_SUDO`): an address that is not already a funded scribe stops before anything is written.

Everything else ROUTES: the join waits for the custodian exactly as it would without the rule. It never declines. Any other
kind of invite is `not_mine`, and is left to whoever it belongs to. `enabled` must be exactly True; the autoapprover passes its
own switch (`AUTOAPPROVER_ADDRESS_INVITES`)."""
from __future__ import annotations

from typing import Any, Callable, Optional

from ..registry import tool
from ..signing import WalletSigner
from . import invites as inv
from . import machine_invites as mt
from .address_invites import address_seat_refusal, standing

RULE = "address_invite"
#: the intake's count of declines only goes up; a lower one says nothing about the order
COUNT_LOST = "the intake counts fewer declines than when this was approved, so a later one could be missed"
#: how `still_wanted` says the custodian declined a join from this address since they approved the invite
DECLINED = "the custodian declined this join"
#: a follow-up that does not leave the seat unfinished: the directory's and the invite's own rows are reported, not retried
_STANDS = ("invite_used",)


# ---- at the approval --------------------------------------------------------------------------------------------

def make_ready(ctx: Any, *, invite: dict, workstation: bool, deployment: dict, now: str, declines_seen: Any = None) -> dict:
    """The two sudo acts for the invite's address, then `auto_seat` on the invite. `{ready: True}`, or `{ready: False,
    reason}` in words for the custodian. NEVER raises: the invite stands either way."""
    from content import invites as iv  # noqa: PLC0415

    from ..sudo_acts import parks  # noqa: PLC0415
    from . import chain as chain_tools  # noqa: PLC0415
    from .onboarding import DEFAULT_FUND_PLANCKS, ConcurrentChange  # noqa: PLC0415

    def no(why: str) -> dict:
        return {"ready": False, "reason": f"{why}. The invite stands; you will be asked again when they join"}
    address = invite["for_address"]
    if any(n["seat"] == "actant" for n in invite["grants"]["namespaces"]):
        if workstation is not True:
            return no("they would be able to write, and you did not say this is a person's own computer")
    else:
        workstation = False                     # only a machine that may write needs the custodian's word on what it is
    hand = getattr(ctx, "sudo_signer", None)
    if parks(hand) or isinstance(hand, WalletSigner) or (hand is None and getattr(ctx, "sudo_parked", False)):
        return no("this archive's sudo key is kept apart, so the chain permission and funds need your own signature")
    if type(declines_seen) is not int or declines_seen < 0:     # before anything is paid
        return no("it could not be read whether you declined this address before, so a later \"no\" could not be told from an "
                  "earlier one")
    try:
        chain_tools.scribe_add(ctx, address=address)
    except Exception as exc:  # noqa: BLE001
        return no(f"giving {address} permission on the chain failed ({type(exc).__name__})")
    try:
        chain_tools.fund(ctx, address=address, plancks=DEFAULT_FUND_PLANCKS)
    except Exception as exc:  # noqa: BLE001
        return no(f"{address} has permission on the chain, but sending it funds failed ({type(exc).__name__})")
    raw = inv._raw(ctx.stack)
    for _ in range(3):
        try:
            db, root = mt._directory(raw, deployment)
            fresh = inv._load_invite(db, invite["invite_id"])
            if fresh is None or iv.status_of(fresh, now) != "open" or \
                    iv.grants_summary(fresh) != iv.grants_summary(invite) or iv.address_refusal(fresh, address):
                return no(f"{address} has permission and funds on the chain, but the invite changed meanwhile")
            inv._file_invite(db, iv.with_auto_seat(fresh, by=ctx.signer.ss58_address, now=now, workstation=workstation,
                                                   declines=declines_seen),
                             signer=ctx.signer, now=now, root=root)
            return {"ready": True}
        except ConcurrentChange:
            continue
        except Exception as exc:  # noqa: BLE001
            return no(f"{address} has permission and funds on the chain, but writing your approval on the invite failed "
                      f"({type(exc).__name__})")
    return no(f"{address} has permission and funds on the chain, but the directory kept changing while your approval was written")


# ---- the rule ---------------------------------------------------------------------------------------------------

def is_let_in(invite: Any) -> bool:
    """Is this an invite the custodian said to let in without asking again?"""
    return isinstance(invite, dict) and bool(invite.get("for_address")) and isinstance(invite.get("auto_seat"), dict)


def says_headless(packet: dict) -> bool:
    """Does the joining room say what kind of machine it is, and is that anything but a person's own computer? Not signed, so
    it is only ever a reason to ask the custodian."""
    said = packet.get("profile")
    kind = said.get("machine") if isinstance(said, dict) else None
    return kind not in (None, "workstation")


def lane_refusal(ctx: Any, *, packet: Any, invite: dict, deployment: dict, resumed: bool, verify: Callable[..., bool],
                 now: str) -> Optional[str]:
    """None when this join may be seated without asking the custodian, else why not. READS only. Fails closed."""
    from content import invites as iv  # noqa: PLC0415
    from content.joinpackets import principal_from_join_request  # noqa: PLC0415
    joiner = packet.get("address") if isinstance(packet, dict) else None
    try:
        signed = isinstance(joiner, str) and principal_from_join_request(packet, verify=verify) is not None
    except Exception:  # noqa: BLE001 — a packet that cannot be checked does not verify
        signed = False
    if not signed:
        return "the join packet's signatures do not verify"
    if not is_let_in(invite):
        return "the custodian did not say this address may be let in without asking them again"
    why = iv.address_refusal(invite, joiner)
    if why:
        return why
    status = iv.status_of(invite, now)
    if status != "open" and not (resumed and status == "used"):
        return f"the invite is {status}"
    if says_headless(packet):
        return "the joining machine says it is not a person's own computer"
    try:
        raw = inv._raw(ctx.stack)
        if not resumed:
            db, _root = mt._directory(raw, deployment)
            where, _why = standing(raw, deployment, joiner, people=inv._open_people(raw, deployment, db=db), db=db)
            if where != "new":
                return "the joining address is already known to this archive"
        return address_seat_refusal(ctx, ctx.stack, deployment, invite, joiner, now=now,
                                    request_book=deployment.get("custodian_request_book"),
                                    request_channel=deployment.get("custodian_request_channel"),
                                    inventory_book_uuid=deployment.get("custodian_principal_book"),
                                    inventory_channel=deployment.get("custodian_principal_channel"))
    except Exception as exc:  # noqa: BLE001
        return f"the archive could not be read to check this join ({type(exc).__name__})"


@tool("undo_declined_address")
def undo_declined_address(ctx: Any, *, invite_id: str, joiner: str, declines: int, deployment: dict,
                          kept_by: Optional[str] = None) -> dict:
    """A seat of `seat_invited_address` that began and whose join the custodian then DECLINED: take the joiner off every
    namespace the invite names. Only for an invite the custodian said to let in, only for its own address, and only when
    the intake counts more declines (`declines`) than that approval saw. `kept_by`: another invite they were let in through since;
    what that one names is left alone. `{status: done|failed|not_declined, reason}`; `failed` is to be run again. It only takes
    access off, so it runs with the lane's switch off too. Never raises, and signs no sudo act."""
    from content import invites as iv  # noqa: PLC0415

    from .address_invites import _take_off  # noqa: PLC0415

    def out(status: str, reason: str) -> dict:
        return {"tool": "undo_declined_address", "status": status, "reason": reason, "invite_id": invite_id, "joiner": joiner}
    try:
        raw = inv._raw(ctx.stack)
        db = mt._directory(raw, deployment)[0]
        invite = inv._load_invite(db, str(invite_id))
        if invite is None or not is_let_in(invite) or iv.address_refusal(invite, joiner):
            return out("failed", f"the custodian declined {joiner}, and invite {invite_id} does not read as theirs any more: look "
                                 "at what they hold")
        seen = invite["auto_seat"]["declines"]
        if declines == seen:
            return out("not_declined", "nothing was declined after this approval")
        if type(declines) is not int or declines < seen:
            return out("failed", f"{COUNT_LOST}: nothing was taken off. Look at what {joiner} holds")
        other = inv._load_invite(db, str(kept_by)) if kept_by else None
        if kept_by and (other is None or iv.address_refusal(other, joiner)):
            other = None                                        # an ordinary link names nothing for them to keep
        keep = {int(n["channel"]): n["seat"] for n in ((other or {}).get("grants") or {}).get("namespaces") or ()}
        mine = invite["grants"]["namespaces"]
        left = _take_off(ctx, raw.mnembook, joiner, [n for n in mine if int(n["channel"]) not in keep])
        for n in mine:                                          # the newer one lets them read only: the write goes, the read stays
            ch = int(n["channel"])
            if n["seat"] == "actant" and keep.get(ch) == "listener":
                if joiner in (raw.mnembook.channel_actants(ch) or []):
                    raw.mnembook.remove_actant(ch, joiner, signer=inv._book_signer(ctx, raw.mnembook, ch))
                if joiner in (raw.mnembook.channel_actants(ch) or []):
                    left.append(n["path"])
        if left:
            return out("failed", f"the custodian declined {joiner}, and IT STILL HAS ACCESS to {', '.join(left)}: run revoke_access "
                                 "for it")
        return out("done", f"the custodian declined {joiner} after their seat had begun: what it gave was taken off again. "
                           + _holds(ctx, joiner, invite, deployment, None))
    except Exception as exc:  # noqa: BLE001
        return out("failed", f"the custodian declined {joiner}, and what they were given could not be taken off "
                             f"({type(exc).__name__}); it is tried again")


def _off_their_book(raw: Any, existing: dict, joiner: str) -> Optional[str]:
    """A seat that began goes on only while the joiner still writes to the book it made: `revoke_access` takes them off it."""
    try:
        on = joiner in (raw.mnembook.channel_actants(int(existing["channel_id"])) or [])
    except Exception as exc:  # noqa: BLE001
        return f"their book's access list could not be read ({type(exc).__name__})"
    return None if on else "they were taken off the book that was made for them, so their access was ended"


def _holds(ctx: Any, joiner: Any, invite: dict, deployment: dict, book: Optional[dict]) -> str:
    """What a joiner whose seat stopped holds NOW, for the custodian, and the ways out. Never raises."""
    from .seat_terms import seat_tier  # noqa: PLC0415
    has, unread = [], []
    channel = int(book["channel_id"]) if book else None
    places = [(f"channel {channel}, their own book", channel)] if book else []
    places += [("the request book", deployment.get("custodian_request_channel"))]
    places += [(n["path"], n["channel"]) for n in invite["grants"].get("namespaces") or ()]
    for name, ch in places:
        try:
            tier = seat_tier(ctx, joiner, int(ch))
        except Exception:  # noqa: BLE001
            tier = None
        if tier is None:
            unread.append(name)
        elif tier in ("actant", "listener"):
            has.append(f"{name} ({'read and write' if tier == 'actant' else 'read'})")
    said = f"They hold now: {', '.join(has) or 'nothing'}." + (f" Not read: {', '.join(unread)}." if unread else "")
    return said + " To end that: revoke_access." + (
        f" Only if you still want them in and nobody has admitted them yet: admit them by hand, and name channel {channel} as their "
        "principal book, or a second one is made. If their access was taken off, give it to them separately" if book else "")


@tool("seat_invited_address")
def seat_invited_address(ctx: Any, *, packet: dict, invite_id: str, deployment: dict, custodian: str, enabled: bool = False,
                         invite_first_use: Any = None, existing: Optional[dict] = None,
                         on_provisioned: Optional[Callable[[dict], None]] = None,
                         still_wanted: Optional[Callable[[int], Optional[str]]] = None,
                         on_begin: Optional[Callable[[], None]] = None, on_give: Optional[Callable[[], None]] = None,
                         verify: Optional[Callable[..., bool]] = None, now: Optional[str] = None) -> dict:
    """THE RULE for one waiting join (module docstring). Returns `{tool, status: seated|routed|failed|not_mine, reason,
    decision, ...}`; `seated` carries `join_response` (for the intake) and `applied`. `existing` / `on_provisioned`: as for
    `join_accept`, so a seat that stopped after it made the joiner's book goes on with that book. `still_wanted(declines)` asks the intake whether
    this same join still waits and the custodian has not declined it since (None, or why not; `DECLINED` when they did): before
    the seat, before a book is made, before each thing given and once after. Without it nothing is seated. `on_begin()` is called right before a book is made, so a run
    whose answer is lost there is known (when it raises, no book is made), and `on_give()` before each namespace is given. Never raises."""
    from .governance import _now_iso  # noqa: PLC0415
    from .onboarding import SudoRefused, _live_sr25519_verify, join_accept_in  # noqa: PLC0415
    from .seat_records import SeatRefused  # noqa: PLC0415

    now = now or _now_iso()
    verify = verify or _live_sr25519_verify
    joiner = packet.get("address") if isinstance(packet, dict) else None

    def out(status: str, reason: str, **more: Any) -> dict:
        decision = {"rule": RULE, "decision": {"seated": "seat", "routed": "route"}.get(status, status), "reason": reason,
                    "invite_id": invite_id, "joiner": joiner, "at": now}
        return {"tool": "seat_invited_address", "status": status, "reason": reason, "decision": decision, **more}

    def stopped(reason: str) -> dict:
        """A seat that had begun and may not go on: what the person holds already is named, with the way out."""
        return out("failed", f"{reason}. {_holds(ctx, joiner, invite, deployment, existing)}", begun=True)

    def asked() -> Optional[str]:
        if still_wanted is None:
            return "the intake was not asked whether this join still waits"
        try:
            return still_wanted(invite["auto_seat"]["declines"])
        except Exception as exc:  # noqa: BLE001
            return f"the intake could not be asked whether this join still waits ({type(exc).__name__})"

    if enabled is not True:
        return out("routed", "letting approved addresses in is off: the custodian admits everybody by hand")
    try:
        raw = inv._raw(ctx.stack)
        invite = inv._load_invite(mt._directory(raw, deployment)[0], str(invite_id))
    except Exception as exc:  # noqa: BLE001
        return out("routed", f"the invite could not be read ({type(exc).__name__}); the custodian decides by hand")
    if invite is None or not is_let_in(invite):
        return out("not_mine", "not an invite the custodian said to let in without asking again")
    why = lane_refusal(ctx, packet=packet, invite=invite, deployment=deployment, resumed=existing is not None, verify=verify, now=now)
    why = why or (_off_their_book(raw, existing, joiner) if existing else None) or asked()
    if why:
        return stopped(why) if existing else out("routed", f"{why}; the custodian decides by hand")
    params: dict = {"packet": packet, "custodian": custodian, "deployment": deployment, "tier": "reader", "invite_id": invite_id,
                    "invite_first_use": invite_first_use, "auto_seat": True,
                    "inventory_book_uuid": deployment.get("custodian_principal_book"),
                    "inventory_channel": deployment.get("custodian_principal_channel")}
    if invite["auto_seat"].get("machine_kind"):
        params["machine_kind"] = invite["auto_seat"]["machine_kind"]
    if existing:
        params["existing"] = existing
    made: list = []
    began: list = []

    def gate(step: str) -> Optional[str]:
        refused = asked()
        if refused is None and step == "grants" and on_give is not None:
            on_give()
        return refused

    def provisioned(coords: dict) -> None:
        made.append(coords)
        if on_provisioned is not None:
            on_provisioned(coords)

    def begin() -> None:
        if on_begin is not None:
            on_begin()
        began.append(True)
    try:
        res = join_accept_in(ctx, params, on_provisioned=provisioned, on_begin=begin, auto_gate=gate, verify=verify)
    except SudoRefused as exc:
        return out("routed", str(exc))
    except Exception as exc:  # noqa: BLE001
        said = f"{type(exc).__name__}: {str(exc)[:600]}"
        if made or existing:
            existing = existing or made[-1]
            return stopped(f"the seat began and did not finish ({said}); the next run goes on with their book")
        if began:
            return out("failed", f"making their book was started and its answer was lost ({said}): a channel may have been made "
                                 "for them. It is not tried again by itself. Look for a new channel they can write to, then "
                                 "admit them by hand", begun=True, lost=True)
        kind = "was refused" if isinstance(exc, (SeatRefused, ValueError, PermissionError)) else "could not run"
        return out("routed", f"the seat {kind} before a book was made for them ({said}); the custodian decides by hand")
    left = [f for f in res.get("followups") or [] if not (isinstance(f, dict) and f.get("step") in _STANDS)]
    if left:
        said = "; ".join(f"{f.get('step')}: {f.get('reason')}" if isinstance(f, dict) else str(f) for f in left)
        existing = existing or (made[-1] if made else None)
        return stopped(f"the seat did not finish ({said[:400]}); its answer was not sent; the next run goes on with it")
    grants = (res.get("join_response") or {}).get("grants") or []
    got = sorted((g.get("path"), g.get("seat"), g.get("outcome")) for g in grants if g.get("kind") == "namespace")
    if got != sorted((n["path"], n["seat"], "granted") for n in invite["grants"]["namespaces"]):
        return out("failed", f"what they were given is not exactly what was approved ({got}); its answer was not sent; the "
                             "custodian must look", begun=True)
    return out("seated", "let in on " + ", ".join(f"{p} ({s})" for p, s, _o in got), join_response=res.get("join_response"),
               applied=grants, declines=invite["auto_seat"]["declines"])


__all__ = ["seat_invited_address", "lane_refusal", "make_ready", "undo_declined_address", "is_let_in", "says_headless", "RULE"]
