"""Revocation — taking an address off the chain's access lists, and recording it in the directory
(docs/directory-and-team-roles-plan.md §2.4, A5; the design carried over from #984 §3.4).

THREE TOOLS, ONE CORE.
  - `revoke_access`  — the custodian revokes ONE address (a lost or compromised device).
  - `revoke_person`  — the custodian revokes EVERY active address of a person, then the person.
  - `remove_address` — a person's own request to remove one of their addresses (a `remove_address` request
                       in the request book, approved by the custodian; non-delegable).

THE CHAIN IS THE TRUTH. Every channel the address sits on is found ON CHAIN by reading every channel's actant
and listener sets (plus the listener reverse index and its principal channel, as a cross-check). The pallet has
no reverse index for WRITERS, and write-only seats are real (`Stack.provision_book` seats a project's writers
with `add_actant` alone), so the listener index on its own would miss them and report a revocation done while
the address could still write. Revocation is rare; one read per channel is the price of being complete; it is removed from each
channel's actant and listener sets with the channel CONFIGURATOR's signature; and then every set is READ BACK.
What landed is decided from that read, never from whether a call raised (a removal that landed and then lost
its socket is a removal). Only when nothing is left does the directory mark the address `revoked`; a partial
revoke is `failed`, names exactly what is still on, and a re-run finishes it.

DELETION IS NOT REVOCATION OF KEYS. Taking an address off a book's ACL stops the chain accepting its writes
and the index serving it reads; it does not take back a content key it already holds. Every result lists the
channels whose keys it may hold (`key_exposure`) — re-keying them is a separate, explicit act.

THE CLEANUP COMMAND (docs/actants-and-invites-design.md §3, Q12). `revoke_access` and `revoke_person` are the
custodian's own acts: once an address is fully off, each sends that address ONE signed cleanup command naming the
books it lost (`tools.key_cleanup.issue_key_cleanup`), reported under `cleanup`. `remove_address` (a person's own
request) and the `_revoke` core send none, and the autoapprover dispatches no removal.

NEVER: the custodian's own principal book (ch1), the address this hand signs with, or the tenant's drive seat
(that is `end_drive_access`). Each is refused before anything is written. `dry_run=True` returns the exact
removals without making them.
"""
from __future__ import annotations

from typing import Any, Optional

from ..registry import tool
from .onboarding import SETTLE_TRIES, AnchorRaised, ConcurrentChange, _now_iso, _open_loaded, _open_settled, _pinned_anchor

NOTE = ("taking an address off a book's ACL does not take back a content key it already holds — the books in "
        "key_exposure may need re-keying; that is a separate, explicit act")


class Refused(Exception):
    """A gate refusal: nothing was written."""


def _hand_addresses(ctx: Any) -> set:
    """Every address this hand signs with — its signer, sudo signer and any session runtime keys (`ctx.signers`),
    the same set drive.py guards. None of them is ever revoked through this path."""
    from .drive import _hand_addresses as _drive_hand  # noqa: PLC0415
    return set(_drive_hand(ctx))


def _signer_for(ctx: Any, mb: Any, channel_id: int) -> Any:
    """The key the pallet accepts for this channel's ACL: its configurator's. Refused when this hand holds none."""
    ours = getattr(ctx.signer, "ss58_address", None)
    configurator = mb.channel_configurator_of(channel_id)
    if configurator and configurator != ours:
        held = ctx.signer_for(configurator) if hasattr(ctx, "signer_for") else None
        if held is None:
            raise Refused(f"channel {channel_id} is configured by {configurator}; this hand holds no key for it")
        return held
    return ctx.signer


def _seats(mb: Any, address: str, channels: list) -> list:
    """Every (channel, seat) the address holds among `channels`, read now."""
    out = []
    for cid in channels:
        if address in set(mb.channel_actants(cid) or []):
            out.append((cid, "writer"))
        if address in set(mb.channel_listeners(cid) or []):
            out.append((cid, "reader"))
    return out


def plan_revocation(ctx: Any, mb: Any, address: str, *, deployment: dict) -> dict:
    """What revoking `address` would remove: `{channels, seats, protected}` — refused (Refused) for an address
    this path must never touch."""
    if address in _hand_addresses(ctx):
        raise Refused("this is the address the custodian's hand signs with — it is never revoked here")
    if deployment.get("drive_seat") and address == deployment["drive_seat"]:
        raise Refused("this is the tenant's drive seat — stop it with end_drive_access, not here")
    candidates = set(int(c) for c in (mb.channels_for_listener(address) or []))
    own = mb.principal_channel_of(address)
    if own:
        candidates.add(int(own))
    total = int(mb.total_channels() or 0)
    candidates.update(range(1, total + 1))            # every channel: writers have no reverse index
    seated = sorted({c for c, _s in _seats(mb, address, sorted(candidates))})
    protected = set()
    ch1 = deployment.get("custodian_principal_channel")
    if ch1:
        protected.add(int(ch1))
    keep = sorted(set(seated) & protected)
    channels = sorted(set(seated) - protected)
    return {"channels": channels, "seats": _seats(mb, address, channels), "protected": keep,
            "protected_seats": _seats(mb, address, keep)}


def _remove(ctx: Any, mb: Any, address: str, seats: list, *, receipts: Optional[list] = None) -> list:
    """Submit every removal; return what refused to submit (type names only). What landed is READ BACK after.
    `receipts`, when given, gets `{address, channel_id, seat, tx}` for each removal the chain accepted (`tx` is the
    receipt's extrinsic hash, None when the client gives none)."""
    failures = []
    for cid, seat in seats:
        try:
            signer = _signer_for(ctx, mb, cid)
            call = mb.remove_actant if seat == "writer" else mb.remove_listener
            receipt = call(cid, address, signer=signer)
            if receipts is not None:
                tx = getattr(receipt, "extrinsic_hash", None)
                receipts.append({"address": address, "channel_id": cid, "seat": seat,
                                 "tx": str(tx) if tx else None})
        except Refused as exc:
            failures.append({"channel_id": cid, "seat": seat, "why": str(exc)})
        except Exception as exc:  # noqa: BLE001 — decided by the read-back, not by the raise
            failures.append({"channel_id": cid, "seat": seat, "why": type(exc).__name__})
    return failures


def _open_directory(ctx: Any, directory: dict, deployment: dict):
    from content import directory_identity as di  # noqa: PLC0415

    stack = getattr(ctx.stack, "raw", ctx.stack)
    stack = stack() if callable(stack) else stack
    db, root = _open_settled(stack, str(directory["uuid"]), int(directory["channel"]))
    people = di.IdentityDirectory(di.databook_transport(db, signer=ctx.signer), key=db.key,
                                  genesis=deployment["genesis"], deployment=deployment["deployment_name"])
    return db, root, people


class _Unread(Refused):
    """The chain could not be read: nothing was judged and nothing removed, so the same request may simply run again."""


def _close_invites(ctx: Any, directory: dict, deployment: dict, address: str, *, now: str) -> list:
    """Revoke every OPEN invite made for `address` alone (`for_address`, matched by key), and return their ids. The address
    may not be in the directory yet, so nothing else would keep it from joining after its access was ended."""
    from content import invites as iv  # noqa: PLC0415

    from .invites import _file_invite  # noqa: PLC0415 — it imports this module's siblings
    def find(db: Any) -> Optional[dict]:
        for path in sorted(p for p in db.leaf_map() if p.startswith(iv.INVITES_FOLDER + "/") and p.endswith(".yobj")):
            doc = iv.read_invite(db.retrieve(path), invite_id=path.rsplit("/", 1)[-1][: -len(".yobj")])
            if doc and doc.get("for_address") and doc.get("state") == "open" and iv.address_refusal(doc, address) is None:
                return doc
        return None
    closed: list = []
    stack = getattr(ctx.stack, "raw", ctx.stack)
    stack = stack() if callable(stack) else stack
    if find(_open_loaded(stack, str(directory["uuid"]), int(directory["channel"]))) is None:
        return closed                       # looking needs no settled directory; only closing one does
    for left in reversed(range(SETTLE_TRIES)):
        db, root, _people = _open_directory(ctx, directory, deployment)
        found = find(db)
        if found is None:
            return closed
        by = getattr(ctx.signer, "ss58_address", None) or "custodian"
        try:
            _file_invite(db, iv.mark_revoked(found, by=by, now=now), signer=ctx.signer, now=now, root=root)
            closed.append(found["invite_id"])
        except ConcurrentChange:
            if not left:
                raise
    raise ConcurrentChange("more invites are open for this address than one run closes")


def _revoke(ctx: Any, address: str, *, deployment: dict, dry_run: bool, first: Optional[Any] = None) -> dict:
    """The core: plan, remove, read back. Returns `{status, address, removed, still_on, key_exposure, ...}`;
    `status` is "done" only when nothing is left on any channel."""
    stack = getattr(ctx.stack, "raw", ctx.stack)
    stack = stack() if callable(stack) else stack
    mb = stack.mnembook
    try:
        plan = plan_revocation(ctx, mb, address, deployment=deployment)
    except Refused:
        raise
    except Exception as exc:  # noqa: BLE001 — a chain read that failed is a refusal, never a traceback
        raise _Unread(f"could not read the chain's access lists ({type(exc).__name__})") from None
    base = {"address": address, "key_exposure": sorted(set(plan["channels"]) | set(plan["protected"])),
            "protected": plan["protected"], "note": NOTE}
    if dry_run:
        return {**base, "status": "planned",
                "removals": [{"channel_id": c, "seat": s,
                              "extrinsic": "node_removed_from_channel_" + ("actant_set" if s == "writer"
                                                                         else "listener_set")}
                             for c, s in plan["seats"]]}
    if first is not None:                   # what must be done before a seat comes off, once nothing refuses this
        first()
    failures = _remove(ctx, mb, address, plan["seats"])
    try:
        after = _seats(mb, address, plan["channels"])
    except Exception as exc:  # noqa: BLE001
        return {**base, "status": "failed", "removed": None, "still_on": None, "unread_channels": plan["channels"],
                "reason": f"the access lists could not be read back ({type(exc).__name__}) — check them before "
                          f"re-driving"}
    removed = [{"channel_id": c, "seat": s} for c, s in plan["seats"] if (c, s) not in after]
    still_on = [{"channel_id": c, "seat": s} for c, s in after]
    kept = [{"channel_id": c, "seat": s, "protected": True} for c, s in plan["protected_seats"]]
    out = {**base, "removed": removed, "still_on": still_on + kept}
    if still_on:
        return {**out, "status": "failed", "refused": failures,
                "reason": f"{len(still_on)} seat(s) are still on — re-run to finish"}
    if kept:
        # NOT done: the address still sits on a channel this path never touches (the custodian's ch1). Saying
        # "done" — and marking the directory — would be a record the chain contradicts.
        return {**out, "status": "failed",
                "reason": "the address also sits on the custodian's own principal book, which this path never "
                          "touches — remove that seat by hand, then re-run"}
    return {**out, "status": "done"}


def _mark(people: Any, handle: str, address: str, *, actor: str, now: str, reason: Optional[str],
          request: Optional[str]) -> None:
    doc = people.identity(handle)
    row = next((a for a in doc["addresses"] if a["address"] == address), None)
    if row is not None and row["status"] != "revoked":
        people.set_address_status(handle, address, "revoked", actor=actor, now=now, reason=reason,
                                  request=request)


def _record_revoked(ctx: Any, directory: dict, deployment: dict, address: str, *, now: str, reason: Optional[str],
                    request: Optional[str]) -> Optional[str]:
    """Mark `address`, already off the chain, `revoked` in the directory AS IT NOW STANDS, and anchor. Returns its
    person's handle, or None when the directory does not hold it. The removals take blocks, so the directory often
    moves meanwhile: a lost anchor opens it again and marks again, up to `SETTLE_TRIES` times (the mark only ever says
    `revoked`), then `ConcurrentChange`."""
    for left in reversed(range(SETTLE_TRIES)):
        db, root, people = _open_directory(ctx, directory, deployment)
        who = people.resolve(address)
        if who is None:
            return None
        _mark(people, who["handle"], address, actor=getattr(ctx.signer, "ss58_address", None) or "custodian",
              now=now, reason=reason, request=request)
        try:
            _pinned_anchor(db, root, signer=ctx.signer, now=now)
            return who["handle"]
        except ConcurrentChange:
            if not left:
                raise
    raise AssertionError("unreachable")


def _merged_away(people: Any, handle: str) -> Optional[str]:
    """Why `handle`, merged into someone else, cannot be revoked here, or None: their addresses are that person's now,
    beside ones this act would never look at, and marking them again would overwrite the record of the merge."""
    if (people.actant(handle) or {}).get("status") != "retired":
        return None
    into = people.merged_into(handle)
    return f"this person was merged into {into or 'someone else'}: revoke {into or 'that person'} instead"


def _record_person_revoked(ctx: Any, directory: dict, deployment: dict, handle: str, off: list, *, now: str,
                           reason: Optional[str]) -> Optional[str]:
    """Mark every address in `off` (all already off the chain) and then the person `revoked`, in the directory AS IT NOW
    STANDS, and anchor; a lost anchor does it again, as `_record_revoked` does. None when recorded, else why nothing
    was: the person was merged into someone else meanwhile, or given another address, whose seats nobody has looked
    at."""
    actor = getattr(ctx.signer, "ss58_address", None) or "custodian"
    for left in reversed(range(SETTLE_TRIES)):
        db, root, people = _open_directory(ctx, directory, deployment)
        doc = people.identity(handle)
        if doc is None:
            return "the directory no longer lists this person"
        merged = _merged_away(people, handle)
        if merged:
            return merged
        new = [a["address"] for a in doc["addresses"] if a["address"] not in off]
        if new:
            return f"{len(new)} address(es) were added to this person meanwhile and may still have access: run it again to finish"
        for addr in off:
            _mark(people, handle, addr, actor=actor, now=now, reason=reason, request=None)
        if people.identity(handle).get("status") != "revoked":
            people.update(handle, actor=actor, now=now, status="revoked")
        try:
            _pinned_anchor(db, root, signer=ctx.signer, now=now)
            return None
        except ConcurrentChange:
            if not left:
                raise
    raise AssertionError("unreachable")


def _says_revoked(ctx: Any, directory: dict, deployment: dict, address: str) -> Optional[bool]:
    """Whether the directory, read again, shows `address` revoked; None when it cannot be read."""
    try:
        who = _open_directory(ctx, directory, deployment)[2].resolve(address)
    except Exception:  # noqa: BLE001
        return None
    return who is not None and who["status"] == "revoked"


def _cleanup(ctx: Any, result: dict, deployment: dict, now: str) -> dict:
    """The cleanup step of a custodian's revocation of ONE address, by its END STATE (never raises): fully off
    (`done`) → ONE command for this run's removals plus the carry of earlier runs that did not finish, even when
    this run removed nothing; not off yet → this run's removals go into the carry, and nothing is sent."""
    from .key_cleanup import issue_key_cleanup, note_removed, removed_channels  # noqa: PLC0415
    chans = removed_channels(result)
    try:
        if result.get("status") == "done":
            return issue_key_cleanup(ctx, address=result["address"], removed_channels=chans, deployment=deployment,
                                     now=now)
        return note_removed(ctx, address=result["address"], removed_channels=chans, deployment=deployment, now=now)
    except Exception as exc:  # noqa: BLE001 — the revocation stands
        return {"address": result.get("address"), "status": "failed", "reason": type(exc).__name__}


@tool("revoke_access")
def revoke_access(ctx: Any, *, address: str, deployment: dict, directory: Optional[dict] = None,
                  reason: Optional[str] = None, dry_run: bool = False,
                  committed_at: Optional[str] = None, send_cleanup: bool = True) -> dict:
    """The custodian revokes ONE address: every open invite made for it alone is closed (`invites_closed`), it is taken
    off every channel (read back), then marked `revoked` in the directory when it is there, and sent ONE cleanup command
    (`cleanup`). An invite that could not be closed makes the answer `failed`: re-run it. `dry_run` returns the exact removals and
    writes nothing. `send_cleanup=False` is for a removal that is not the custodian's own act (a retire filed by the
    person's own machine): it sends none."""
    now = committed_at or _now_iso()
    closed: dict = {}
    listed = directory or (deployment or {}).get("directory_databook")       # the invites are there, whether or not it is marked

    def close() -> None:
        try:
            closed["ids"] = _close_invites(ctx, listed, deployment, address, now=now)
        except Exception as exc:  # noqa: BLE001 — the seats come off anyway; the answer says what is left
            closed["why"] = type(exc).__name__
    try:
        out = _revoke(ctx, address, deployment=deployment, dry_run=dry_run, first=close if listed else None)
    except Refused as exc:
        return {"tool": "revoke_access", "status": "routed", "address": address, "reason": f"{exc}; nothing was written"}
    out["tool"] = "revoke_access"
    if not dry_run and send_cleanup and out.get("address"):
        out["cleanup"] = _cleanup(ctx, out, deployment, now)
    if closed.get("ids"):
        out["invites_closed"] = closed["ids"]
    open_still = f"an invite made for this address may still be open and let it in again ({closed.get('why')})"
    if closed.get("why") and out["status"] != "done":
        out["reason"] = f"{out.get('reason')}; and {open_still}"
    if dry_run or out["status"] != "done":
        return out
    if not directory:
        if closed.get("why"):
            out.update(status="failed", reason=f"{open_still} — re-run to finish")
        return out
    try:
        handle = _record_revoked(ctx, directory, deployment, address, now=now, reason=reason, request=None)
        if handle is None:
            out["directory"] = "not in the directory"
        else:
            out["directory"] = "marked revoked"
            out["handle"] = handle
    except ConcurrentChange:
        out["directory"] = "deferred: the directory changed concurrently — re-run to record it"
    except AnchorRaised as exc:
        out["directory"] = "marked revoked (the anchor then raised)" if exc.landed else f"not known: {exc}"
    except Exception as exc:  # noqa: BLE001 — the chain revocation stands; the record is re-runnable
        out["directory"] = f"deferred ({type(exc).__name__}) — re-run to record it"
    if closed.get("why"):
        out.update(status="failed", reason=f"{open_still} — re-run to finish")
    return out


@tool("revoke_person")
def revoke_person(ctx: Any, *, handle: str, deployment: dict, directory: dict, reason: Optional[str] = None,
                  dry_run: bool = False, committed_at: Optional[str] = None) -> dict:
    """The custodian revokes a PERSON: every active address off every channel, each marked `revoked`, then the
    person's status. Done only when every address is fully off and that is recorded; otherwise `failed`, re-runnable.
    The removals take blocks, so the record is made on the directory as it then stands."""
    now = committed_at or _now_iso()
    try:
        people = _open_directory(ctx, directory, deployment)[2]
        doc = people.identity(handle)
        merged = _merged_away(people, handle) if doc is not None else None
    except ConcurrentChange:
        return {"tool": "revoke_person", "status": "routed",
                "reason": "the directory kept changing while it was read — nothing was written; run it again"}
    except Exception as exc:  # noqa: BLE001
        return {"tool": "revoke_person", "status": "routed",
                "reason": f"could not open the directory ({type(exc).__name__}) — nothing was written"}
    if doc is None:
        return {"tool": "revoke_person", "status": "routed", "reason": f"no one with handle {handle} here"}
    if merged:
        return {"tool": "revoke_person", "status": "routed", "reason": f"{merged}; nothing was written"}
    # EVERY address, whatever the directory says: a status marked by hand never touched the chain, so an address
    # shown `revoked` may still be seated. The chain is checked for all of them.
    addresses = [a["address"] for a in doc["addresses"]]
    results = []
    for addr in addresses:
        try:
            results.append(_revoke(ctx, addr, deployment=deployment, dry_run=dry_run))
        except Refused as exc:
            results.append({"address": addr, "status": "routed", "reason": str(exc)})
    out = {"tool": "revoke_person", "handle": handle, "addresses": results, "note": NOTE}
    if dry_run:
        return {**out, "status": "planned"}

    def cleanup() -> None:
        # AFTER the person's directory write: the cleanup ledger lives in the same book, and writing it first would
        # move the root this tool's pinned anchor holds
        for r in results:
            if r.get("status") in ("done", "failed") and r.get("address"):
                r["cleanup"] = _cleanup(ctx, r, deployment, now)
    if any(r["status"] != "done" for r in results):
        cleanup()
        return {**out, "status": "failed", "reason": "not every address is off — re-run to finish"}
    why = None
    try:
        why = _record_person_revoked(ctx, directory, deployment, handle, addresses, now=now, reason=reason)
    except ConcurrentChange:
        cleanup()                                       # every address is off the chain: the commands go anyway
        return {**out, "status": "failed",
                "reason": "every address is off the chain; the directory changed concurrently — re-run to record it"}
    except Exception as exc:  # noqa: BLE001 — the chain removals stand; the record is re-runnable
        if not (isinstance(exc, AnchorRaised) and exc.landed):          # landed: it is recorded, only the call raised
            cleanup()
            return {**out, "status": "failed",
                    "reason": "every address is off the chain; " + (
                        f"recording it: {exc}" if isinstance(exc, AnchorRaised)
                        else f"recording it failed ({type(exc).__name__}) — re-run")}
    cleanup()
    if why:
        return {**out, "status": "failed",
                "reason": f"every address looked at is off the chain, but {why}"}
    return {**out, "status": "done"}


@tool("remove_address")
def remove_address(ctx: Any, *, request: dict, request_book: str, request_channel: Any, directory: dict,
                   deployment: dict, committed_at: Optional[str] = None) -> dict:
    """Fulfil ONE APPROVED `remove_address`: the requester asked to remove one of THEIR OWN addresses (a lost
    device). Both must resolve to the same active person; the target must be active. Then the same revocation
    as `revoke_access`, recorded in the directory with the request's uuid, and the leaf settled — `done` only
    when the address is fully off.

    A request found again `in_progress` (an earlier run did not finish) can be refused by nobody else: with the target
    already `revoked` it is finished whatever became of the requester since, and one that can no longer be fulfilled is
    settled `failed` with its reason. It stays open while a seat is still on, and when an address is not in the directory
    at all (it may be the wrong directory, and `failed` cannot be run again)."""
    from .governance import GRANT_APPROVED_STATUS, _settle_leaf, read_live_leaf  # noqa: PLC0415

    def routed(reason: str, **extra: Any) -> dict:
        return {"tool": "remove_address", "status": "routed", "reason": reason, **extra}

    stack, book, live, gate_error = read_live_leaf(
        ctx, tool="remove_address", request=request, request_book=request_book,
        request_channel=request_channel, kind="remove_address",
        needs_book_because="a revocation whose request cannot be settled is a revocation nobody can audit",
        wrong_kind_because="this tool removes one of the requester's own addresses, and nothing else")
    if gate_error:
        return routed(gate_error)
    uuid, created_at = request["uuid"], request["created_at"]
    now = committed_at or _now_iso()
    target, requester = live.get("target"), live.get("requester")
    try:
        _db, _root, people = _open_directory(ctx, directory, deployment)
        asker, gone = people.resolve(requester), people.resolve(target)
    except ConcurrentChange:
        return routed("the directory kept changing while it was read — nothing was written; run it again", uuid=uuid)
    except Exception as exc:  # noqa: BLE001
        return routed(f"could not open the directory ({type(exc).__name__}) — nothing was written")
    approved = live.get("status") == GRANT_APPROVED_STATUS

    def refused(reason: str) -> dict:
        if not approved:
            return routed(f"{reason}; nothing was written", uuid=uuid)
        why = (f"{reason}; an earlier run of this request may have taken some of its seats off — use revoke_access if "
               "the rest must go too")
        result = {"address": target, "outcome": "refused", "reason": why}
        unsettled = _settle_leaf(book, uuid, created_at, "failed", ctx.signer, now, result,
                                 expect_status=GRANT_APPROVED_STATUS)
        return {"tool": "remove_address", "status": "failed", "uuid": uuid, "result": result, "reason": why,
                **({"leaf_unsettled": "the request could not be settled as failed — run it again "
                                      f"({unsettled.rpartition('(')[2]}"} if unsettled is not None else {})}
    not_theirs = ("a person removes only their own addresses — the requester and the address do not belong to the same "
                  "person here")
    if asker is None or gone is None:
        return routed(f"{not_theirs} (the directory does not list {requester if asker is None else target}); nothing was "
                      "written", uuid=uuid)
    if asker["handle"] != gone["handle"]:
        return refused(not_theirs)
    # an approved request found again: the mark landed and the settle did not, or the custodian revoked the address
    # meanwhile. It goes on, so the leaf can be settled for what is true: the address is revoked
    # already, so neither the requester's own standing nor the person's other addresses matter any more.
    resumed = approved and gone["status"] == "revoked"
    if not resumed and (asker["status"] != "active" or asker["identity"].get("status", "active") != "active"):
        return refused("only an active address of an active person may remove an address")
    if gone["status"] not in ("active", "pending") and not resumed:
        return refused(f"{target} is already {gone['status']}")
    left = [a for a in gone["identity"]["addresses"] if a["status"] == "active" and a["address"] != target]
    if not left and not resumed:
        return refused("this is the person's last active address — removing it would lock them out; the custodian "
                       "revokes a person with revoke_person instead")
    try:
        book.update_request_status(uuid, GRANT_APPROVED_STATUS, created_at=created_at,
                                   signer=ctx.signer, committed_at=now, result=None, expect_status=live.get("status"))
    except Exception as exc:  # noqa: BLE001
        return routed(f"could not record the approval on request {uuid!r} ({type(exc).__name__}) — nothing removed")
    try:
        out = _revoke(ctx, target, deployment=deployment, dry_run=False)
    except _Unread as exc:
        return {"tool": "remove_address", "status": "failed", "uuid": uuid,
                "result": {"address": target, "outcome": "not_run", "reason": str(exc)},
                "reason": f"{exc}; nothing was removed in this run — the request stays in progress; run it again"}
    except Refused as exc:
        result = {"address": target, "outcome": "refused", "reason": str(exc)}
        _settle_leaf(book, uuid, created_at, "failed", ctx.signer, now, result, expect_status="in_progress")
        return {"tool": "remove_address", "status": "failed", "uuid": uuid, "result": result,
                "reason": result["reason"]}
    result = {"handle": gone["handle"], "address": target, "outcome": "removed" if out["status"] == "done"
              else "partial", "removed": len(out.get("removed") or []), "still_on": len(out.get("still_on") or [])}
    if out["status"] == "done":
        try:
            if _record_revoked(ctx, directory, deployment, target, now=now, reason="removed at the person's request",
                               request=uuid) is None:
                result["directory"] = "not in the directory any more"
        except Exception as exc:  # noqa: BLE001 — the chain revocation stands
            landed = isinstance(exc, AnchorRaised) and (
                exc.landed or _says_revoked(ctx, directory, deployment, target))
            if landed:
                result["directory"] = "marked revoked (the anchor then raised)"
            else:
                # The directory shows the lost device ACTIVE, or may. The leaf stays `in_progress`, so running the
                # request again removes nothing more and makes the mark.
                result["directory"] = (f"not known: {exc}" if landed is None else f"deferred ({type(exc).__name__})"
                                       ) + " — run the request again to record it"
                return {"tool": "remove_address", "status": "failed", "uuid": uuid, "result": result, "detail": out,
                        "reason": "every seat is off, but the directory " + (
                            "could not be read back to see the address marked" if landed is None
                            else "still shows the address active")
                        + " — the request stays in progress; run it again to record it"}
    if out["status"] != "done":
        # A PARTIAL revoke leaves the leaf `in_progress` (fulfillable), so a re-run of this request finishes it.
        return {"tool": "remove_address", "status": "failed", "uuid": uuid, "result": result, "detail": out,
                "reason": f"not every seat is off yet ({out.get('reason') or 'see detail'}) — the request stays in "
                          "progress; re-run it to finish"}
    settled = _settle_leaf(book, uuid, created_at, "done", ctx.signer, now, result, expect_status="in_progress")
    final = {"tool": "remove_address", "status": "done", "uuid": uuid, "result": result, "detail": out}
    if settled is not None:
        final["leaf_unsettled"] = settled
    return final
