"""Let ONE ADDRESS into namespaces (`invite_address`, mnem-core request 1.26.0; invite 1.5.0 `for_address`).

A new person makes their identity first, and sends their address to someone in the archive. That person asks the
custodian to invite the address to one or more namespaces, each as actant or listener. The custodian approves by hand,
once. The link comes back sealed to the ASKER, who passes it on. Only that address can join through it, once.

The address may also be ALREADY IN THE ARCHIVE, the asker's own included. The same ask, the same approval by hand, and no
link: the approval seats it on the namespaces and files their keys in its own book (`_seat_here`). Which case it is, is
read when the approval acts, never taken from the ask. A read that fails stops it; it is never taken for a new address.

`invite_address` fulfils ONE APPROVED request, re-reading everything when it acts and writing nothing until all of it holds:
  1. the asker is an ACTIVE address of an ACTIVE person;
  2. where the address stands (`standing`): new (no directory record of any status lists it and no principal book on the
     chain is its own), or an active address of an active person here. One that was ended, or is neither, is refused;
  3. each namespace is one an invite may grant (`invites._check_namespaces`, exactly as `create_invite` checks it:
     never a founding or protected one), and not archived. The asker's own seat there does not decide: the custodian sees it on the card;
  4. the expiry is at most 7 days on;
  5. the machine invites' caps, counted for the asker's person over their address invites; and the address has no open
     invite already.
Then `machine_invites.issue_invite` mints the door, files the invite and seals the link to the asker, as for a machine.

AT THE SEAT: `address_seat_refusal` refuses the whole join, before anything is written, when it comes from another address
(compared by the chain's address key), when the invite is used, revoked or expired, when its asker is no longer active,
when a cancel is pending, or when a namespace is no longer the one it was filed with. A join it refuses is not turned into a plain one.

NON-DELEGABLE (`physical.policy.NON_DELEGABLE_KINDS`), and no autoapprover rule fulfils it: a human approves each."""
from __future__ import annotations

from typing import Any, Callable, Optional

from ..registry import tool
from . import invites as inv
from . import machine_invites as mt
from .governance import _now_iso, _settle_leaf, read_live_leaf
from .onboarding import ConcurrentChange

KIND = "invite_address"


def _all_addresses(identity: dict) -> set:
    """Every address the person ever had here (a cap is not escaped by retiring the address that asked)."""
    return {a["address"] for a in identity.get("addresses") or () if isinstance(a, dict)
            and isinstance(a.get("address"), str)}


def asker_refusal(people: Any, asker: Any) -> tuple:
    """`(who, None)` when `asker` is an active address of an active person, else `(None, why)`. Raises on a failed read."""
    who = people.resolve(asker)
    if who is None:
        return None, f"the asker {asker} is not in the directory"
    status = who["identity"].get("status", "active")
    if who.get("status") != "active" or status != "active":
        return None, (f"only an active address of an active person asks ({asker} is {who.get('status')}, the person is "
                      f"{status})")
    return who, None


def standing(raw: Any, deployment: dict, address: str, *, people: Any, db: Any) -> tuple:
    """Where `address` stands NOW: `("new", None)`, `("here", None)` (an active address of an active person),
    `("ended", why)` (the directory says its access was ended), or `("no", why)`. Raises on a failed read: a caller never takes one for "new"."""
    from content import directory_identity as di  # noqa: PLC0415
    from content import directory_machine as dm  # noqa: PLC0415

    from .machines import read_directory  # noqa: PLC0415
    who = people.resolve(address)
    if who:
        status, person = who.get("status"), who["identity"].get("status", "active")
        if status == "active" and person == "active":
            return "here", None
        if status == "pending" and person == "active":
            return "no", f"{address} has not finished joining this archive; ask again when they have"
        if status not in ("revoked", "rotated") and person != "revoked":
            return "no", f"{address} is a person's whose place in this archive is {person} now"
        return "ended", (f"{address} was in this archive and its access was ended; it is not invited again. The person can make a "
                         f"new identity and send you that address")
    listed = any(isinstance(r, dict) and any(dm.same_address(a, address) for a in _addresses_of(r))
                 for r in read_directory(raw, deployment, [address], db=db))
    if db.has_path(di.address_path(address)) or listed or raw.mnembook.principal_channel_of(address):
        return "no", (f"{address} is known to this archive and is no active person's address there: an agent's, or one whose "
                      f"join stopped part way. The custodian finishes such a join with an ordinary join link")
    return "new", None


def _addresses_of(record: dict) -> list:
    """Every address a machine or agent record names."""
    from content import directory_machine as dm  # noqa: PLC0415
    out = [record.get(k) for k in ("address", "agent_address", "machine_address")]
    if record.get("ytype") == dm.MACHINE_YTYPE:
        out += list(dm.machine_addresses_of(record))
    for row in record.get("addresses") or ():
        out.append(row.get("address") if isinstance(row, dict) else row)
    return [a for a in out if isinstance(a, str) and a]


@tool("invite_address")
def invite_address(ctx: Any, *, request: dict, request_book: str, request_channel: Any, deployment: dict,
                   mint_link: Optional[Callable[..., dict]] = None, deliver: Optional[Callable[[str, str], bool]] = None,
                   inventory_book_uuid: Optional[str] = None, inventory_channel: Any = None,
                   committed_at: Optional[str] = None, live_book: Any = None, let_in: Any = False,
                   workstation: Any = False,
                   declines_seen: Any = None) -> dict:
    """Fulfil ONE APPROVED `invite_address`. For an address already here: `_seat_here`, with `deliver(book_uuid, address)`
    the hand's key delivery, and `outcome` `seated` or `already` in the answer; no invite and no link. For a new one: an
    invite only `params.address` can join through, granting exactly the namespaces and seats asked. `mint_link(deployment=, ttl_seconds=)` as for `invite_machine`. The link is sealed to
    the asker and NEVER returned or written in the clear. `let_in` / `workstation`: the custodian's ticks on the card, True or
    absent, never read from the request; for a new address they let it in without a second approval (`address_lane.make_ready`,
    answered as `let_in: {ready, reason?}`). `declines_seen`: the intake's count of declines for the address, read as the custodian
    clicked; without it they are asked again. Emits `{"tool", "status": done|failed|routed, "uuid",
    "address", "invite_id", "expires_at", "namespaces", "invite", "joiner_preview", "reason"}`. See the module docstring
    for every check."""
    from content import directory_identity as di  # noqa: PLC0415
    from content import invites as iv  # noqa: PLC0415
    from content import machine_invite as mi  # noqa: PLC0415

    def routed(reason: str, **extra: Any) -> dict:
        return {"tool": KIND, "status": "routed", "reason": reason, **extra}

    if type(let_in) is not bool or type(workstation) is not bool:
        return routed("let_in and workstation are true or false; nothing was written")
    stack, book, live, gate_error = read_live_leaf(
        ctx, tool=KIND, request=request, request_book=request_book, request_channel=request_channel, kind=KIND,
        needs_book_because="an invite minted for a request nobody can settle is a door nobody can audit",
        wrong_kind_because="this tool answers a request to let one address into namespaces", book=live_book)
    if gate_error:
        return routed(gate_error)
    uuid, created_at = request["uuid"], request["created_at"]
    now = committed_at or _now_iso()
    asker, params = live.get("requester"), live.get("params")
    base = {"tool": KIND, "uuid": uuid, "requester": asker}
    try:
        from physical.requests import _validate_invite_address_params  # noqa: PLC0415
        _validate_invite_address_params(params, live.get("target"), asker)
        caps = mi.caps_of(deployment)
        expires_at = mi.address_invite_expiry(now, params["expires_at"])
    except (ValueError, KeyError) as exc:
        return routed(f"{exc}; nothing was written", **base)
    address = params["address"]
    base["address"] = address
    why = mi.created_at_refusal(live.get("created_at"), now)
    if why:
        return routed(why, refused="created_at", **base)
    if not isinstance(deployment, dict) or not deployment.get("genesis") or not deployment.get("deployment_name"):
        return routed("the deployment names no genesis or deployment_name; nothing was written", **base)
    raw = inv._raw(stack)

    # 1 · the asker; 2 · the address. ONE settled read of the directory answers both and the caps, and the invite is
    # saved on it: a revocation that lands meanwhile stops the invite
    try:
        db, root = mt._directory(raw, deployment)
        people = inv._open_people(raw, deployment, db=db)
        if _begun(live):                    # a run that seated this address stopped part way
            # The asker can write their own request, so "begun" alone proves nothing: only an address the DIRECTORY says was
            # ended is taken off anything, never an agent's or one still joining
            where, why = standing(raw, deployment, address, people=people, db=db)
            if where not in ("here", "new", "ended"):
                return routed(f"{why}. The request says an earlier run began to let it in: look at what it holds; nothing was "
                              f"written", refused="address", **base)
            if where == "ended":
                return _undo(ctx, raw=raw, book=book, live=live, base=base, deployment=deployment, now=now,
                             gone=why,
                             inventory_book_uuid=inventory_book_uuid, inventory_channel=inventory_channel)
        who, why = asker_refusal(people, asker)
        if why:
            return routed(f"{why}; nothing was written", **base)
        where, why = standing(raw, deployment, address, people=people, db=db)
        invites = mt.all_invites(db)
    except ConcurrentChange:
        return routed("the directory kept changing while the ask was being checked; nothing was written; try again",
                      **base)
    except Exception as exc:  # noqa: BLE001 — cannot check → refuse
        return routed(f"the directory or the chain could not be read to check the ask ({type(exc).__name__}); nothing "
                      f"was written", **base)
    if why:
        return routed(f"{why}; nothing was written", refused="address", **base)
    base["standing"] = where
    held = None if where == "here" else next((d for d in invites if d.get("for_address") and mi.is_open(d, now)
                 and not iv.address_refusal(d, address)), None)
    if held:
        return routed(f"{address} already has an open invite ({held['invite_id']}, until {held['expires_at']}); revoke "
                      f"that one first; nothing was written", refused="open_invite", **base)

    # 3 · each namespace, exactly as `create_invite` checks it
    resolved, why = inv._check_namespaces(ctx, stack, deployment, [dict(n) for n in params["namespaces"]],
                                          inventory_book_uuid=inventory_book_uuid, inventory_channel=inventory_channel,
                                          refuse_archived=True)
    if why:
        return routed(f"{why}; nothing was written", **base)

    # 5 · the caps, at the request
    mine = _all_addresses(who["identity"]) | {asker}
    try:
        books = mt._every_request_book(raw, [(request_book, request_channel),
                                             (deployment.get("custodian_request_book"),
                                              deployment.get("custodian_request_channel"))],
                                       deployment.get("custodian_principal_channel"),
                                       getattr(ctx.signer, "ss58_address", None), held=book)
    except Exception as exc:  # noqa: BLE001
        return routed(f"the request books could not be opened to count today's invite requests ({type(exc).__name__}); "
                      f"nothing was written", **base)
    today = mt._requests_today(books, mine, now, (KIND,))
    if today is None:
        return routed("the request book could not be listed to count today's invite requests, so the cap cannot be "
                      "checked; nothing was written", **base)
    asked = [d for d in invites if d.get("for_address") and d.get("invited_by") in mine]
    minted = sum(1 for d in asked if mi.within_a_day(d.get("invited_at"), now))
    door = where == "new"                   # an address already here leaves no invite open: only the day's asks count
    why = mi.cap_refusal(open_for_person=sum(1 for d in asked if door and mi.is_open(d, now)),
                         requests_today=max(today, minted + 1, 1), active_machines=0,
                         open_in_archive=sum(1 for d in invites if door and mi.is_open(d, now)), caps=caps, machines=False)
    if why:
        return routed(f"{why}; refused at the request, nothing was written", refused="cap", **base)
    if where == "here":
        return _seat_here(ctx, raw=raw, book=book, live=live, base=base, deployment=deployment, db=db, root=root, now=now,
                          resolved=resolved, deliver=deliver, inventory_book_uuid=inventory_book_uuid,
                          inventory_channel=inventory_channel)
    if mint_link is None:       # LAST: a caller asks once without a door, and mints one only when this is all that is missing
        return routed("no intake capability is wired to mint the door (mint_link); nothing was written", **base)

    def build(invite_id: str) -> dict:
        return iv.build_invite(invite_id, genesis=deployment["genesis"], deployment=deployment["deployment_name"],
                               invited_by=asker, invited_at=now, expires_at=expires_at, namespaces=resolved,
                               request_uuid=uuid, for_address=address,
                               invited_by_name=di.person_name(who["identity"]))      # the directory's, never the ask's

    def link_text(invite_id: str, url: str) -> str:
        return (f"Address invite {invite_id}: your custodian approved your invite for {address}. It can be used once, by "
                f"that address only, until {expires_at}. Send this link to the person who holds it: {url}")
    doc, failed = mt.issue_invite(ctx, raw=raw, book=book, live=live, base=base, deployment=deployment, db=db, root=root,
                                  now=now, expires_at=expires_at, mint_link=mint_link, build=build, resolved=resolved,
                                  link_text=link_text, seal=mt._reply_sealer(ctx))
    if failed:
        return failed
    invite_id = doc["invite_id"]
    given = [{"path": n["path"], "seat": n["seat"]} for n in resolved]
    settled = _settle_leaf(book, uuid, created_at, "done", ctx.signer, now,
                           {"phase": "settled", "outcome": "invited", "invite_id": invite_id, "expires_at": expires_at,
                            "namespaces": given, "link": "sealed to the requester's principal book (correspondence)"},
                           expect_status=mt.APPROVED_STATUS)
    out = {**base, "status": "done", "invite_id": invite_id, "expires_at": expires_at, "namespaces": given,
           "invite": iv.public_view(doc, now), "joiner_preview": iv.joiner_preview(doc, now),
           "reason": f"invite {invite_id} filed for {address}; the link was sealed to {asker}"}
    if settled is not None:
        out["leaf_unsettled"] = settled
    if let_in:                                  # last: whatever becomes of it, the invite and its link stand
        from .address_lane import make_ready  # noqa: PLC0415 — it imports this module
        out["let_in"] = make_ready(ctx, invite=doc, workstation=workstation, deployment=deployment, now=now,
                                   declines_seen=declines_seen)
        out["reason"] += ("; they are let in without asking you again" if out["let_in"]["ready"] else
                          f". NOT set to let them in without asking you again: {out['let_in']['reason']}")
    return out


# ---- an address already in the archive -------------------------------------------------------------------------------

WORDS = {"actant": "read and write", "listener": "read"}


def _begun(live: dict) -> bool:
    """Did an earlier run of this request begin to seat an address already here, and stop before it settled?"""
    return live.get("status") == mt.APPROVED_STATUS and (live.get("result") or {}).get("phase") == "seating"


def _undo(ctx: Any, *, raw: Any, book: Any, live: dict, base: dict, deployment: dict, now: str, gone: str,
          inventory_book_uuid: Any, inventory_channel: Any) -> dict:
    """An address whose access ended after a run stopped part way: take it off every namespace this request named, and settle
    the request as failed. What could not be taken off is named, and the request stays open for another run."""
    address, wanted = base["address"], [dict(n) for n in live["params"]["namespaces"]]
    left, asked = [], [{"path": n["path"], "seat": n["seat"], "outcome": "failed"} for n in wanted]
    for n in wanted:                        # one by one: a namespace that no longer resolves does not keep the others
        try:
            found, why = inv._check_namespaces(ctx, ctx.stack, deployment, [n], inventory_book_uuid=inventory_book_uuid,
                                               inventory_channel=inventory_channel)
        except Exception:  # noqa: BLE001 — not known: named below
            found, why = [], "unread"
        left += [n["path"]] if why else _take_off(ctx, raw.mnembook, address, found)
    if left:
        return {**base, "status": "failed", "outcome": "failed", "namespaces": asked,
                "reason": f"{gone}. An earlier run may have let it in, and IT MAY STILL HAVE ACCESS to {', '.join(left)}: "
                          "run revoke_access for it again"}
    settled = _settle_leaf(book, live["uuid"], live["created_at"], "failed", ctx.signer, now,
                           {"phase": "settled", "outcome": "failed", "namespaces": asked,
                            "reason": "the access could not be given; ask your custodian"}, expect_status=mt.APPROVED_STATUS)
    return {**base, "status": "failed", "outcome": "failed", "namespaces": asked,
            "reason": f"{gone}. What an earlier run gave it here was taken off again",
            **({"leaf_unsettled": settled} if settled is not None else {})}


def _seat_here(ctx: Any, *, raw: Any, book: Any, live: dict, base: dict, deployment: dict, db: Any, root: str, now: str,
               resolved: list, deliver: Any, inventory_book_uuid: Any, inventory_channel: Any) -> dict:
    """Give an address already here the approved namespaces, with the same steps an invite's seat runs
    (`invites.apply_invite_grants`). A seat it already holds is never lowered and never touched. Everything is checked for
    EVERY namespace before the first write. That the address is still active is read again before each seat and each key, and
    once more at the end: if it was ended meanwhile, it is taken off those namespaces again.

    A seat held already, even without its key, is left: whether a key was given is not always on record, and `request_keys` is
    how a person asks for one. The exception is a run of THIS request that stopped part way (`phase: seating`): its keys are sent again.
    The person, and the asker when that is somebody else, are told. What the address held before is said to the custodian and to
    the address itself, never on the request or to the asker."""
    address, asker, uuid, created_at = base["address"], base["requester"], live["uuid"], live["created_at"]
    resumed = _begun(live)

    def routed(reason: str) -> dict:
        return {**base, "status": "routed", "reason": f"{reason}; nothing was written"}
    from .seat_terms import seat_tier  # noqa: PLC0415
    need, rows, had = [], [], {}
    for n in resolved:
        held = had[n["path"]] = seat_tier(ctx, address, n["channel"])
        if held is None:
            return routed(f"what {address} already holds on {n['path']} could not be read")
        there = {"path": n["path"], "seat": n["seat"], "holds": held, "outcome": "already"}
        if (held == "actant" or held == n["seat"]) and not resumed:
            rows.append(there)
            continue
        why = inv.agent_refusal(ctx.stack, deployment, address, "writer" if n["seat"] == "actant" else "reader", n["channel"],
                                namespace=True, joining=True)
        if why and (held == "actant" or held == n["seat"]):     # resumed, and it held this before: that stops nothing else
            rows.append(there)
            continue
        if why:
            return routed(f"{n['path']}: {why}")
        need.append(n)
    if need and deliver is None:
        return routed("no key delivery is wired, and access without the key opens nothing")
    try:
        if mt._settled_root(db) != root:
            return routed("the directory changed while the ask was being checked; try again")
        if need and not resumed:
            book.update_request_status(uuid, mt.APPROVED_STATUS, created_at=created_at, signer=ctx.signer, committed_at=now,
                                       result={"phase": "seating"}, expect_status=live.get("status"))
    except Exception as exc:  # noqa: BLE001 — cannot check or cannot record: refuse
        return routed(f"the approval could not be recorded ({type(exc).__name__})")
    failed = None

    def ended() -> Optional[str]:
        """None while the address is an active one of an active person, else why not. Raises on a failed read."""
        db2, _root = mt._directory(raw, deployment)
        where, why = standing(raw, deployment, address, people=inv._open_people(raw, deployment, db=db2), db=db2)
        return None if where == "here" else why or f"{address} is no longer in the archive"

    def still_here() -> None:
        why = ended()
        if why:
            raise PermissionError(why)

    def give(book_uuid: str, who: str) -> bool:
        still_here()
        return bool(deliver(book_uuid, who))
    if need:
        grant = {"invite_id": uuid, "request_uuid": uuid, "invited_by": asker, "for_address": address, "state": "open",
                 "grants": {"namespaces": need}}
        try:
            applied = inv.apply_invite_grants(
                ctx, invite=grant, joiner=address, custodian=getattr(ctx.signer, "ss58_address", None), enc_key="",
                principal_book="", principal_channel=0, principal_key=None, now=now, deployment=deployment,
                inventory_book_uuid=inventory_book_uuid, inventory_channel=inventory_channel, deliver=give,
                before_seat=still_here)["applied"]
        except Exception as exc:  # noqa: BLE001 — some may have landed: said, and the ask can be made again
            applied, failed = [], f"giving the access stopped part way ({type(exc).__name__})"
        got = {r.get("path"): r for r in applied if r.get("kind") == "namespace"}
        for n in need:
            r = got.get(n["path"]) or {}
            rows.append({"path": n["path"], "seat": n["seat"], "holds": "actant" if had[n["path"]] == "actant" else n["seat"],
                         "outcome": r.get("outcome") or "failed"})
            if r.get("outcome") != "granted" and failed is None:
                failed = f"{n['path']}: {r.get('detail') or r.get('reason') or 'it did not land'}"
        try:
            gone = ended()
        except Exception as exc:  # noqa: BLE001 — not known to be ended: nothing is taken off, and the custodian is told
            gone, failed = None, (f"{failed}; " if failed else "") + (
                f"whether {address} was ended meanwhile could not be read ({type(exc).__name__}): check it")
        if gone:
            left = _take_off(ctx, raw.mnembook, address, need)
            for r in rows:
                if r["outcome"] != "already":
                    r["outcome"] = "failed"
            failed = (f"{address} lost its access to the archive while this was being done ({gone}). " + (
                f"IT STILL HAS ACCESS to {', '.join(left)}: run revoke_access for it again" if left else
                "What this gave was taken off again"))
    rows.sort(key=lambda r: r["path"])
    outcome = "failed" if failed else "seated" if need else "already"
    unkeyed = any(r["outcome"] == "seated_no_key" for r in rows)
    # what goes on the request can be read by everyone in the request book: the paths and seats ASKED FOR and what became of each
    leaf = {"phase": "settled", "outcome": outcome, "namespaces": [{k: r[k] for k in ("path", "seat", "outcome")} for r in rows],
            **({"reason": "not all of the access could be given; " + (
                "where only the key is missing, ask for that key" if unkeyed else "ask your custodian")} if failed else {})}
    settled = _settle_leaf(book, uuid, created_at, "failed" if failed else "done", ctx.signer, now, leaf,
                           expect_status=mt.APPROVED_STATUS if need else live.get("status"))
    ends = _end_dates(ctx, deployment, address, [n for n in need if had[n["path"]] == "listener"])
    out = {**base, "status": "failed" if failed else "done", "outcome": outcome, "namespaces": rows,
           "notices": _tell_seated(ctx, address=address, asker=asker, uuid=uuid, created_at=created_at, rows=rows, ends=ends, now=now),
           "reason": failed or (f"{address} was already in the archive and now has what was asked; there is no link" if need else
                                f"{address} was already let in to all of it; nothing was changed. If it lacks a key, it can "
                                f"ask for that key (request_keys)") + ends}
    if settled is not None:
        out["leaf_unsettled"] = settled
    return out


def _take_off(ctx: Any, mb: Any, address: str, need: list) -> list:
    """Take an address whose access was ended off every namespace this run seated it on: both seats, whatever it held before.
    Returns the paths where it still holds one, or where that could not be read. Never raises."""
    left = []
    for n in need:
        ch = int(n["channel"])
        try:
            signer = inv._book_signer(ctx, mb, ch)
            if address in (mb.channel_actants(ch) or []):
                mb.remove_actant(ch, address, signer=signer)
            if address in (mb.channel_listeners(ch) or []):
                mb.remove_listener(ch, address, signer=signer)
        except Exception:  # noqa: BLE001, S110 — the read back decides
            pass
        try:
            on = address in (mb.channel_actants(ch) or []) or address in (mb.channel_listeners(ch) or [])
        except Exception:  # noqa: BLE001
            on = True
        if on:
            left.append(n["path"])
    return left


def _end_dates(ctx: Any, deployment: dict, address: str, upgraded: list) -> str:
    """A sentence for each seat that had an end date and keeps it (a wider seat does not move it), or "". Never raises."""
    if not upgraded:
        return ""
    from .seat_terms import list_seat_terms  # noqa: PLC0415
    try:
        found = list_seat_terms(ctx, deployment=deployment)
        if found.get("status") != "done":
            raise RuntimeError("unread")
        ends = {int(t["channel"]): t["ends_at"] for t in found["terms"] if t.get("address") == address}
        said = [f"{n['path']} until {ends[int(n['channel'])]}" for n in upgraded if int(n["channel"]) in ends]
        return f" The end date it had stays: {', '.join(said)}." if said else ""
    except Exception:  # noqa: BLE001
        return " Whether that access has an end date could not be read."


def _tell_seated(ctx: Any, *, address: str, asker: str, uuid: str, created_at: str, rows: list, ends: str, now: str) -> list:
    """Tell the person what they were given, and the asker what came of the ask (once, when it is the same address). Only the
    person is told what they held before; the asker is told that what was asked for is there. Sealed. Never raises."""
    def words(who: str, has: str, *, own: bool) -> str:
        def said(outcome: str) -> str:
            return ", ".join(f"{r['path']} ({WORDS[r['holds' if own else 'seat']]})" for r in rows if r["outcome"] == outcome)
        given, had, no_key, missing = said("granted"), said("already"), said("seated_no_key"), said("failed")
        return " ".join(x for x in (
            given and f"{who} now {has} access to: {given}.", had and f"Already there, and left as it was: {had}.",
            had and own and "If one of them does not open for you, ask for its key.",
            no_key and f"Let in, but the key could not be sent: {no_key}. Ask for that key.", missing and f"Not given: {missing}.",
            own and ends.strip()) if x)
    try:
        seal, out = mt._reply_sealer(ctx), []
        if asker != address and any(r["outcome"] in ("granted", "seated_no_key") for r in rows):
            out += mt._send_notices(seal, [(address, "invitee")], request_uuid=uuid, phase="seat", now=now, created_at=created_at,
                                    text_for=lambda _r: f"You were given access. {words('You', 'have', own=True)}")
        ok = bool(seal(asker, uuid, created_at, words("You", "have", own=True) if asker == address else
                       f"{address} is already in this archive, so there is no link. {words('It', 'has', own=False)}", now))
        return [*out, {"address": asker, "role": "asker", "delivered": ok}]
    except Exception as exc:  # noqa: BLE001 — the access stands; an untold person is reported
        return [{"delivered": False, "error": type(exc).__name__}]


# ---- the seat's half ---------------------------------------------------------------------------------------------

def namespaces_changed(ctx: Any, stack: Any, deployment: dict, invite: dict, *, inventory_book_uuid: Any,
                       inventory_channel: Any) -> Optional[str]:
    """None when every namespace the invite grants is still what it was filed with (active, same channel and book, and
    one an invite may grant), else why not. FAILS CLOSED."""
    want = (invite.get("grants") or {}).get("namespaces") or ()
    now_, why = inv._check_namespaces(ctx, stack, deployment, [dict(n) for n in want],
                                      inventory_book_uuid=inventory_book_uuid, inventory_channel=inventory_channel,
                                      refuse_archived=True)
    if why:
        return why
    for a, b in zip(want, now_):
        if (a.get("channel"), a.get("book_uuid")) != (b["channel"], b["book_uuid"]):
            return f"namespace {a['path']} is not on the channel the invite was filed with"
    return None


def address_seat_refusal(ctx: Any, stack: Any, deployment: dict, invite: Optional[dict], joiner: str, *, now: str,
                         request_book: Any = None, request_channel: Any = None, inventory_book_uuid: Any = None,
                         inventory_channel: Any = None) -> Optional[str]:
    """None when an invite for one address may seat `joiner` now (or `invite` is for no address in particular), else why
    not (module docstring, AT THE SEAT). One already used by this same joiner (their own seat, run again) is only held to
    its address: the grants' own re-run guard decides the rest. FAILS CLOSED on anything it cannot read."""
    from content import invites as iv  # noqa: PLC0415
    if not invite or not invite.get("for_address"):
        return None
    why = iv.address_refusal(invite, joiner) or inv._usable(invite, joiner=joiner, now=now)
    if why:
        return why
    if invite.get("state") != "open":
        return None
    try:
        who, why = asker_refusal(inv._open_people(inv._raw(stack), deployment), invite["invited_by"])
    except Exception as exc:  # noqa: BLE001
        return f"the directory could not be read to check who asked for this invite ({type(exc).__name__})"
    if why:
        return f"the person who asked for this invite can no longer ask for one: {why}"
    why = mt.pending_cancel_refusal(stack, invite, request_book=request_book, request_channel=request_channel,
                                    ch1_channel=deployment.get("custodian_principal_channel"),
                                    person_addresses=mt._active_addresses(who["identity"]))
    return why or namespaces_changed(ctx, stack, deployment, invite, inventory_channel=inventory_channel,
                                     inventory_book_uuid=inventory_book_uuid)


def joined_notice(ctx: Any, *, invite: dict, joiner: str, applied: list, now: str) -> list:
    """Tell the ASKER, once, that the address has joined and what it has. Sealed like the link. Never raises."""
    from content import machine_invite as mi  # noqa: PLC0415
    try:
        words = {"actant": "read and write", "listener": "read"}
        landed = [f"{r.get('path')} ({words.get(r.get('seat'), r.get('seat'))})" for r in applied
                  if r.get("kind") == "namespace" and r.get("outcome") != "failed"]
        missing = [str(r.get("path")) for r in applied if r.get("kind") == "namespace" and r.get("outcome") == "failed"]
        text = f"Address invite {invite['invite_id']}: {joiner} has joined. " + (
            f"It has: {', '.join(landed)}." if landed else "It has no namespace yet.") + (
            f" Not finished: {', '.join(missing)}; your custodian has been told." if missing else "")
        return mt._send_notices(mt._reply_sealer(ctx), [(invite["invited_by"], "asker")],
                                request_uuid=invite["request_uuid"], phase="seat", now=now, text_for=lambda _role: text,
                                created_at=invite.get("used_at"))     # a seat run again another day: the same leaf
    except Exception as exc:  # noqa: BLE001 — the seat stands; the notice is reported
        return [{"delivered": False, "error": type(exc).__name__}]


__all__ = ["invite_address", "address_seat_refusal", "standing", "asker_refusal", "namespaces_changed",
           "joined_notice", "KIND"]
