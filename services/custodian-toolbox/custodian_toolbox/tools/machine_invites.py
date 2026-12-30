"""The machine invites, fulfilled: `invite_machine`, `invite_actant`, `confirm_machine`, `revoke_machine_invite`
(docs/actants-and-invites-design.md §5, §7.1, §7.3, §7.5, §10 row C). And the pending person's invite
(`invite_pending_person`, §3 "What a custodian-created person is when there is no actant yet").

A person asks, from one of their own machines in the Reading Room, for an invite for ONE MORE MACHINE of their own
person. The room cannot mint the intake's door (that takes the custodian's capability, §7.6), so it files a signed
request and the custodian's side answers it here. Each handler RE-READS the live leaf, the directory and the chain at
the moment it acts; the copy it is handed is never trusted (`governance.read_live_leaf`).

`invite_machine` / `invite_actant` (one handler, `_fulfil_invite_ask`), in this order, everything checked before
anything is written:
  1. the asker (the requester, who is also the target) is an ACTIVE address of an ACTIVE person, on a machine whose
     record reads as an INTERACTIVE WORKSTATION (an unticked, headless or retired machine never asks);
  2. each namespace is an active registered namespace an invite may grant (`invites._check_namespaces`: never a
     founding or protected one), and the asker is an ACTANT ON THAT NAMESPACE'S OWN CHANNEL, read from the chain now
     (`content.machine_invite.direct_seat_refusal`: an inherited seat is refused);
  3. the expiry is within the self-invite's limit (72 hours at most, Q5), refused beyond it. When a cool-off holds
     the seat, the window asked for starts when the cool-off ends, still at most 72 hours from the request
     (`content.machine_invite.expiry_after_cool_off`): a 24-hour invite never expires as its 24-hour hold ends;
  4. the caps (Q5): the person's open invites, their invite requests in the last 24 hours, their active machines
     (open invites included), and the archive's open invites. A cap hit is refused AT THE REQUEST and stays in the
     custodian's inbox. The day is the CUSTODIAN's: an ask dated more than 24 hours back or 5 minutes ahead of its
     clock is refused (`created_at_refusal`), and the count is the larger of the asks in the request book and the
     invites minted for the person in the last 24 hours by their `invited_at` (`minted_in_a_day`, revoked ones
     included), so request → revoke → request cannot loop;
  5. the door is minted through the caller's `mint_link` (the intake's custodian-gated `POST /invites`), the invite
     (1.3.0) is filed in the directory: `kind: machine`, `machine_of` = the asker's person (never asked, never
     editable), `machine_kind` `unclassified` (or the headless kind asked), each namespace at seat `actant`
     (`invite_machine`) or `listener` (`invite_actant`), `invited_by` the asker, `request_uuid`, and
     `cool_off_until` (24 hours on, when the person has another active address);
  6. THE LINK is sealed to the asker's VERIFIED enc_key and filed in their OWN principal book, as the answer to
     their request on the correspondence lane (`bootstrap.correspondence_delivery.ResponseDeliverer`: the message
     path of §7.1, not `deliver_message`). It is never written to the request book, never returned by this tool,
     never logged: the leaf and the answer carry only the invite id. A link that cannot be sealed revokes the invite;
  7. a NOTICE goes to each peer, once: the creator, the person's other active addresses, and every other actant of
     each namespace named, sealed the same way (`content.machine_invite.notice_recipients`).
  Then the leaf is settled `done`. The SEAT is the custodian's by hand (`join_accept`), never here: it refuses before
  the cool-off ends (`seat_hold_refusal`), re-reads the creator's direct seat, and needs a confirmation. (The one
  exception is a LISTENER seat for an unclassified machine, by the narrow listener rule, `machine_listeners`, behind
  its own switch, off by default; an actant seat is always by hand.)

`confirm_machine`: the creator's room confirms the address that deposited through the invite. The confirmation is
checked exactly as the seat checks it (`content.machine_confirm.confirmation_refusal`: signed by an active,
interactive address of the person, never the joining one, naming that address) and recorded on the invite
(`confirmation`, invite 1.3.0), where the approval card and the seat read it.

`revoke_machine_invite`: an ACTIVE address of the invite's person closes it before use. The creator's revoke, and
the cool-off's cancel from any other address of the person: no seat is made through a revoked invite, and none
while such a cancel is still pending in the request book, fulfilled or not (`seat_hold_refusal`, `NARROWS`).

All four kinds are NON-DELEGABLE (`physical.policy.NON_DELEGABLE_KINDS`): a human approves each, unless the
autoapprover's narrow rule is turned on (`AUTOAPPROVER_MACHINE_INVITES`, OFF by default)."""
from __future__ import annotations

from typing import Any, Callable, Optional

from ..registry import tool
from . import invites as inv
from .governance import _now_iso, _settle_leaf, read_live_leaf
from .onboarding import ConcurrentChange, _open_settled, _settled_root, anchor_failure

APPROVED_STATUS = "in_progress"
#: The request kinds that only NARROW a requested invite: one still open in the request book holds the seat
#: (`seat_hold_refusal`), whether or not the custodian or the autoapprover has fulfilled it yet.
NARROWS = ("revoke_machine_invite",)


def dm_same(a: Any, b: Any) -> bool:
    from content.directory_machine import same_address  # noqa: PLC0415
    return same_address(a, b)


def _verifier() -> Any:
    """The sr25519 verifier confirmations are checked with. A seam: tests swap it."""
    from content.reqauth import sr25519_verifier  # noqa: PLC0415
    return sr25519_verifier()


def _reply_sealer(ctx: Any) -> Callable[..., bool]:
    """`seal(address, uuid, created_at, text, now) -> bool`: file `text` sealed to `address`'s VERIFIED enc_key into
    its OWN principal book, at `/correspondence/<YYYY-MM>/<DD>/<uuid>.yobj` (the correspondence lane the room's
    mailbox reads). False when it cannot be sealed (no principal book, no verified enc_key): nothing is filed.
    A seam: tests swap it."""
    from bootstrap.correspondence_delivery import ResponseDeliverer  # noqa: PLC0415

    deliverer = ResponseDeliverer(inv._raw(ctx.stack), ctx.signer, verify=_verifier())

    def seal(address: str, uuid: str, created_at: str, text: str, now: str) -> bool:
        try:
            return bool(deliverer.try_deliver({"uuid": uuid, "requester": address, "response": text,
                                               "responded_at": now, "status": "closed",
                                               "created_at": created_at}))
        except Exception:  # noqa: BLE001 — undelivered, never a traceback carrying the text
            return False
    return seal


def _directory(stack: Any, deployment: dict) -> tuple:
    """`(directory Databook, the anchored root it was loaded at)`."""
    d_book, d_ch = inv._directory_coords(deployment)
    return _open_settled(stack, d_book, d_ch)


def all_invites(db: Any) -> list:
    """Every readable invite in the directory book."""
    from content import invites as iv  # noqa: PLC0415

    out = []
    for path in sorted(db.leaf_map()):
        if not (path.startswith(iv.INVITES_FOLDER + "/") and path.endswith(".yobj")):
            continue
        invite_id = path.rsplit("/", 1)[-1][: -len(".yobj")]
        try:
            doc = iv.read_invite(db.retrieve(path), invite_id=invite_id)
        except Exception:  # noqa: BLE001 — one unreadable leaf never hides the rest
            doc = None
        if doc is not None:
            out.append(doc)
    return out


def _every_request_book(raw: Any, named: list, ch1: Any, custodian: Any = None, *, held: Any = None) -> list:
    """Every request book of the archive, open: the `named` `(uuid, channel)` pairs and each operator's own, listed in
    the custodian's ch1 (`ch1` as the deployment names it, else found on the chain). `held`: the first
    of `named`, when the caller already has it open. A person's asks may lie in several: one per address with its own. Raises on a failed read."""
    from physical.request_books import own_request_books  # noqa: PLC0415

    from .governance import _live_request_book  # noqa: PLC0415
    books = {int(c): u for u, c in named if u and c}
    own = {b["channel"]: b["uuid"] for b in own_request_books(raw, ch1, custodian)}
    if books.keys() <= own.keys():
        raise LookupError("the shared request book is not named")       # the ask came from an own book: not all of them
    books.update(own)
    first = int(named[0][1]) if held is not None else None
    return [held if channel == first else _live_request_book(raw, uuid, channel)
            for channel, uuid in sorted(books.items())]


def _requests_today(books: Any, addresses: set, now: str, kinds: Optional[tuple] = None) -> Optional[int]:
    """How many invite requests the person's addresses filed in the 24 hours up to `now`, over every request book
    (every status: a refused ask counts too), of `kinds` (default: the machine invites). None when one cannot be listed (the cap fails closed)."""
    from datetime import datetime, timedelta  # noqa: PLC0415

    from content import machine_invite as mi  # noqa: PLC0415
    try:
        since = (datetime.fromisoformat(now.replace("Z", "+00:00")) - timedelta(days=1)).strftime("%Y-%m-%d")
        rows = [r for book in books for r in book.list_requests(since=since)]
    except Exception:  # noqa: BLE001
        return None
    return sum(1 for r in rows if isinstance(r, dict) and r.get("kind") in (kinds or mi.REQUEST_KINDS)
               and r.get("requester") in addresses and mi.within_a_day(r.get("created_at"), now))


def _active_addresses(identity: dict) -> list:
    return [a["address"] for a in identity.get("addresses") or () if isinstance(a, dict)
            and a.get("status") == "active" and isinstance(a.get("address"), str)]


def _send_notices(seal: Callable[..., bool], recipients: list, *, request_uuid: str, phase: str, now: str,
                  text_for: Callable[[str], str], created_at: Optional[str] = None) -> list:
    """One notice per recipient, sealed. `[{address, role, delivered}]`; a failed one is reported, never raised.
    `created_at` dates the leaf's path (`/correspondence/<YYYY-MM>/<DD>/`); default `now`. A caller that can be re-run
    on a later day passes a date of its own (the deposit's receipt time), so a re-send lands on the SAME leaf."""
    from content import machine_invite as mi  # noqa: PLC0415

    out = []
    for address, role in recipients:
        try:
            ok = seal(address, mi.notice_uuid(request_uuid, phase, address), created_at or now, text_for(role), now)
        except Exception:  # noqa: BLE001
            ok = False
        out.append({"address": address, "role": role, "delivered": bool(ok)})
    return out


def issue_invite(ctx: Any, *, raw: Any, book: Any, live: dict, base: dict, deployment: dict, db: Any, root: str, now: str,
                 expires_at: str, mint_link: Callable[..., dict], build: Callable[[str], dict], resolved: list,
                 link_text: Callable[[str, str], str], seal: Callable[..., bool]) -> tuple:
    """Steps 5 and 6 of every ASKED-FOR invite (one more machine, or another person's address), once its asker, scope and
    caps have passed: record the approval on the leaf, mint the door, file the invite on the directory read the checks
    were made on (`db` at `root`), and seal the link to the asker (`live.requester`). `(invite, None)`, or `(None,
    result)` when it stopped: `routed` while nothing was written, else `failed` with the leaf settled so.

    The link lives in the sealed leaf alone: it is never returned, never raised, never in a reason. An invite whose
    link could not be sealed is revoked."""
    from datetime import datetime  # noqa: PLC0415

    from content import invites as iv  # noqa: PLC0415

    uuid, created_at, asker = live["uuid"], live["created_at"], live["requester"]
    # the checks above read other books and the chain: a directory that moved meanwhile stops the ask HERE, while it is
    # still open and no link exists (after this, the pinned save refuses)
    try:
        if _settled_root(db) != root:
            raise ConcurrentChange("the directory changed")
    except ConcurrentChange:
        return None, {**base, "status": "routed",
                      "reason": "the directory changed while the ask was being checked; nothing was written; try again"}
    except Exception as exc:  # noqa: BLE001 — cannot check → refuse
        return None, {**base, "status": "routed",
                      "reason": f"the directory could not be read again before the approval ({type(exc).__name__}); "
                                f"nothing was written"}
    try:
        book.update_request_status(uuid, APPROVED_STATUS, created_at=created_at, signer=ctx.signer,
                                   committed_at=now, result={"phase": "minting"}, expect_status=live.get("status"))
    except Exception as exc:  # noqa: BLE001
        return None, {**base, "status": "routed",
                      "reason": f"could not record the approval on request {uuid!r} ({type(exc).__name__}); nothing was "
                                f"written"}

    def fail(reason: str, **extra: Any) -> tuple:
        settled = _settle_leaf(book, uuid, created_at, "failed", ctx.signer, now,
                               {"phase": "settled", "outcome": "failed", "reason": reason, **extra},
                               expect_status=APPROVED_STATUS)
        out = {**base, "status": "failed", "reason": reason, **extra}
        if settled is not None:
            out["leaf_unsettled"] = settled
        return None, out

    ttl = int((datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
               - datetime.fromisoformat(now.replace("Z", "+00:00"))).total_seconds())
    try:
        door = mint_link(deployment=deployment["deployment_name"], ttl_seconds=ttl)
        url, invite_id = door["invite_url"], door["invite_id"]
        iv.check_invite_id(invite_id)
        if not isinstance(url, str) or not url:
            raise ValueError("no link")
    except Exception as exc:  # noqa: BLE001 — never echo what the minter said: it may carry the token
        return fail(f"the door could not be minted ({type(exc).__name__})")
    try:
        doc = build(invite_id)
        if resolved:
            doc["grants"]["namespaces"] = resolved
        if inv._load_invite(db, invite_id) is not None:
            raise ValueError("an invite with this id already exists")
        inv._file_invite(db, doc, signer=ctx.signer, now=now, root=root)
    except ConcurrentChange:
        return fail("the directory changed while the invite was filed; ask again")
    except Exception as exc:  # noqa: BLE001
        return fail(anchor_failure(exc, f"the invite could not be filed ({type(exc).__name__}: {str(exc)[:160]})"))
    try:
        sealed = bool(seal(asker, uuid, created_at, link_text(invite_id, url), now))
    except Exception:  # noqa: BLE001
        sealed = False
    del url, door                                   # the link lives only in the sealed leaf from here on
    if not sealed:
        try:
            db2, root2 = _directory(raw, deployment)
            fresh = inv._load_invite(db2, invite_id)
            if fresh is not None and fresh.get("state") == "open":
                inv._file_invite(db2, iv.mark_revoked(fresh, by=getattr(ctx.signer, "ss58_address", None)
                                                      or "custodian", now=now), signer=ctx.signer, now=now, root=root2)
            revoked = True
        except Exception:  # noqa: BLE001
            revoked = False
        return fail("the link could not be sealed to the asker's verified enc_key in their principal book, so it "
                    "was never handed out" + ("; the invite was revoked" if revoked else
                                              "; REVOKE the invite by hand (revoke_invite)"),
                    invite_id=invite_id)
    return doc, None


def _fulfil_invite_ask(ctx: Any, kind: str, *, request: dict, request_book: str, request_channel: Any,
                       deployment: dict, mint_link: Optional[Callable[..., dict]] = None,
                       inventory_book_uuid: Optional[str] = None, inventory_channel: Any = None,
                       committed_at: Optional[str] = None, live_book: Any = None) -> dict:
    from content import invites as iv  # noqa: PLC0415
    from content import machine_invite as mi  # noqa: PLC0415
    from content import machine_seat as ms  # noqa: PLC0415

    from .machines import read_directory  # noqa: PLC0415

    def routed(reason: str, **extra: Any) -> dict:
        return {"tool": kind, "status": "routed", "reason": reason, **extra}

    stack, book, live, gate_error = read_live_leaf(
        ctx, tool=kind, request=request, request_book=request_book, request_channel=request_channel, kind=kind,
        needs_book_because="an invite minted for a request nobody can settle is a door nobody can audit",
        wrong_kind_because="this tool answers a person's request for an invite for one more machine of their own",
        book=live_book)
    if gate_error:
        return routed(gate_error)
    uuid, created_at = request["uuid"], request["created_at"]
    now = committed_at or _now_iso()
    asker, params = live.get("requester"), live.get("params")
    base = {"tool": kind, "uuid": uuid, "requester": asker}
    try:
        from physical.requests import _validate_machine_invite_params  # noqa: PLC0415
        _validate_machine_invite_params(kind, params, live.get("target"), asker)
        caps = mi.caps_of(deployment)
        expires_at = mi.self_invite_expiry(now, params["expires_at"], caps)
    except (ValueError, KeyError) as exc:
        return routed(f"{exc}; nothing was written", **base)
    why = mi.created_at_refusal(live.get("created_at"), now)
    if why:
        return routed(why, refused="created_at", **base)
    if not isinstance(deployment, dict) or not deployment.get("genesis") or not deployment.get("deployment_name"):
        return routed("the deployment names no genesis or deployment_name; nothing was written", **base)
    raw = inv._raw(stack)
    mb = raw.mnembook

    # 1 · who asks: an active, interactive address of an active person
    # ONE settled read of the directory answers for the asker, their machine and the caps, and the invite is saved on it: a
    # revocation that lands meanwhile stops the invite
    try:
        db, root = _directory(raw, deployment)
        people = inv._open_people(raw, deployment, db=db)
        who = people.resolve(asker)
        records = read_directory(raw, deployment, [asker], db=db)
    except ConcurrentChange:
        return routed("the directory kept changing while the asker was being checked; nothing was written; try again",
                      **base)
    except Exception as exc:  # noqa: BLE001 — cannot check → refuse
        return routed(f"the directory could not be read to check the asker ({type(exc).__name__}); nothing was "
                      f"written", **base)
    if who is None:
        return routed(f"{asker} is not in the directory; only a machine of a person asks for an invite; nothing "
                      f"was written", **base)
    identity, handle = who["identity"], who["handle"]
    if who.get("status") != "active" or identity.get("status", "active") != "active":
        return routed(f"only an active address of an active person asks for an invite ({asker} is "
                      f"{who.get('status')}, the person is {identity.get('status', 'active')}); nothing was written",
                      **base)
    if not ms.is_interactive_address(records, asker):
        return routed(f"{asker} is not on an interactive workstation (a headless, unticked, retired or unrecorded "
                      f"machine never asks for an invite); nothing was written", **base)
    base["handle"] = handle

    # 2 · scope ⊆ the asker's DIRECT actant seats, each namespace one an invite may grant
    seat = mi.SEAT_OF[kind]
    resolved, why = inv._check_namespaces(ctx, stack, deployment,
                                          [{"path": p, "seat": seat} for p in params["namespaces"]],
                                          inventory_book_uuid=inventory_book_uuid,
                                          inventory_channel=inventory_channel)
    if why:
        return routed(f"{why}; nothing was written", **base)
    namespace_actants: list = []
    for n in resolved:
        try:
            actants = set(mb.channel_actants(int(n["channel"])) or ())
        except Exception as exc:  # noqa: BLE001
            return routed(f"the chain could not be read for {n['path']} ({type(exc).__name__}); nothing was "
                          f"written", **base)
        why = mi.direct_seat_refusal(asker, n["path"], int(n["channel"]), actants)
        if why:
            return routed(f"{why}; nothing was written", **base)
        namespace_actants.append(actants)

    # 4 · the caps, at the request
    mine = set(_active_addresses(identity)) | {asker}
    try:
        invites = all_invites(db)
    except Exception as exc:  # noqa: BLE001
        return routed(f"the invites could not be read to check the caps ({type(exc).__name__}); nothing was "
                      f"written", **base)
    try:
        books = _every_request_book(raw, [(request_book, request_channel), (deployment.get("custodian_request_book"),
                                    deployment.get("custodian_request_channel"))],
                                    deployment.get("custodian_principal_channel"),
                                    getattr(ctx.signer, "ss58_address", None), held=book)
    except Exception as exc:  # noqa: BLE001
        return routed(f"the request books could not be opened to count today's invite requests ({type(exc).__name__}); "
                      f"nothing was written", **base)
    today = _requests_today(books, mine, now)
    if today is None:
        return routed("the request book could not be listed to count today's invite requests, so the cap cannot be "
                      "checked; nothing was written", **base)
    open_for_person = sum(1 for d in invites if d.get("machine_of") == handle and mi.is_open(d, now))
    why = mi.cap_refusal(open_for_person=open_for_person,
                         requests_today=max(today, mi.minted_in_a_day(invites, handle, now) + 1, 1),
                         active_machines=len(_active_addresses(identity)) + open_for_person,
                         open_in_archive=sum(1 for d in invites if mi.is_open(d, now)), caps=caps)
    if why:
        return routed(f"{why}; refused at the request, nothing was written", refused="cap", **base)

    # 5 · approve, mint the door, file the invite
    if mint_link is None:
        return routed("no intake capability is wired to mint the door (mint_link); the custodian mints it by hand; "
                      "nothing was written", **base)
    from content.directory_machine import same_address  # noqa: PLC0415
    others = [a for a in _active_addresses(identity) if not same_address(a, asker)]
    cool = mi.cool_off_until(now, other_active_address=bool(others), caps=caps)
    expires_at = mi.expiry_after_cool_off(now, expires_at, cool, caps)
    def build(invite_id: str) -> dict:
        return iv.build_invite(invite_id, genesis=deployment["genesis"], deployment=deployment["deployment_name"],
                               invited_by=asker, invited_at=now, expires_at=expires_at,
                               namespaces=[{"path": n["path"], "seat": seat} for n in resolved], kind="machine",
                               machine_of=handle, machine_kind=params.get("machine_kind") or "unclassified",
                               request_uuid=uuid, cool_off_until=cool)

    # 6 · the link, sealed to the asker; 7 · the notices
    seal = _reply_sealer(ctx)
    what = "an interactive machine" if kind == "invite_machine" else f"a headless machine ({params['machine_kind']})"

    def link_text(invite_id: str, url: str) -> str:
        return (f"Your invite for one more machine of yours ({what}): invite {invite_id}, expires {expires_at}. Open this "
                f"link on the NEW machine only, and share it with no one: {url}\n"
                + (f"No seat is made before {cool}. " if cool else "")
                + "When the new machine has joined, confirm its address from this machine (its first 8 and last 4 "
                  "characters are shown on both); your custodian approves the seat.")
    doc, failed = issue_invite(ctx, raw=raw, book=book, live=live, base=base, deployment=deployment, db=db, root=root,
                               now=now, expires_at=expires_at, mint_link=mint_link, build=build, resolved=resolved,
                               link_text=link_text, seal=seal)
    if failed:
        return failed
    invite_id = doc["invite_id"]
    paths = [n["path"] for n in resolved]
    recipients = mi.notice_recipients(asker=asker, person_addresses=_active_addresses(identity),
                                      namespace_actants=namespace_actants)
    notices = _send_notices(seal, recipients, request_uuid=uuid, phase="request", now=now,
                            text_for=lambda role: mi.notice_text(phase="request", role=role, kind=kind, asker=asker,
                                                                 handle=handle, invite_id=invite_id,
                                                                 namespaces=paths, at=now, expires_at=expires_at,
                                                                 cool_off=cool))
    result = {"phase": "settled", "outcome": "invited", "invite_id": invite_id, "expires_at": expires_at,
              "cool_off_until": cool, "seat": seat, "namespaces": paths,
              "link": "sealed to the requester's principal book (correspondence)",
              "notices": {"sent": sum(1 for n in notices if n["delivered"]),
                          "failed": sum(1 for n in notices if not n["delivered"])}}
    settled = _settle_leaf(book, uuid, created_at, "done", ctx.signer, now, result, expect_status=APPROVED_STATUS)
    out = {**base, "status": "done", "invite_id": invite_id, "expires_at": expires_at, "cool_off_until": cool,
           "seat": seat, "namespaces": paths, "notices": notices, "invite": iv.public_view(doc, now),
           "joiner_preview": iv.joiner_preview(doc, now),
           "reason": f"invite {invite_id} filed for one more machine of {handle}; the link was sealed to {asker}; "
                     f"{result['notices']['sent']} notice(s) sent"
                     + (f", {result['notices']['failed']} not delivered" if result['notices']['failed'] else "")}
    if settled is not None:
        out["leaf_unsettled"] = settled
    return out


@tool("invite_machine")
def invite_machine(ctx: Any, *, request: dict, request_book: str, request_channel: Any, deployment: dict,
                   mint_link: Optional[Callable[..., dict]] = None, inventory_book_uuid: Optional[str] = None,
                   inventory_channel: Any = None, committed_at: Optional[str] = None,
                   live_book: Any = None) -> dict:
    """Fulfil ONE APPROVED `invite_machine`: an invite for one more INTERACTIVE machine of the asker's own person,
    seat `actant` on each namespace where the asker is directly actant now. `mint_link(deployment=, ttl_seconds=)`
    mints the intake's door (the custodian's capability) and returns `{invite_url, invite_id, expires_at}`. The link
    is sealed to the asker and NEVER returned or written in the clear. Emits `{"tool", "status":
    done|failed|routed, "uuid", "invite_id", "expires_at", "cool_off_until", "notices", "joiner_preview",
    "reason"}`. See the module docstring for every check."""
    return _fulfil_invite_ask(ctx, "invite_machine", request=request, request_book=request_book,
                              request_channel=request_channel, deployment=deployment, mint_link=mint_link,
                              inventory_book_uuid=inventory_book_uuid, inventory_channel=inventory_channel,
                              committed_at=committed_at, live_book=live_book)


@tool("invite_actant")
def invite_actant(ctx: Any, *, request: dict, request_book: str, request_channel: Any, deployment: dict,
                  mint_link: Optional[Callable[..., dict]] = None, inventory_book_uuid: Optional[str] = None,
                  inventory_channel: Any = None, committed_at: Optional[str] = None,
                  live_book: Any = None) -> dict:
    """Fulfil ONE APPROVED `invite_actant`: an invite for one HEADLESS machine (`cloud_vm` | `cloud_run`) of the
    asker's own person, seat `listener` only (O18′: a headless machine is a namespace actant only by the custodian's
    hand). Otherwise exactly `invite_machine`."""
    return _fulfil_invite_ask(ctx, "invite_actant", request=request, request_book=request_book,
                              request_channel=request_channel, deployment=deployment, mint_link=mint_link,
                              inventory_book_uuid=inventory_book_uuid, inventory_channel=inventory_channel,
                              committed_at=committed_at, live_book=live_book)


def _invite_leaf(ctx: Any, kind: str, *, request: dict, request_book: str, request_channel: Any, deployment: dict,
                 because: str, instead: str, live_book: Any = None) -> tuple:
    """The shared prologue of the two invite-id kinds: `(stack, book, live, params, invite db, root, invite, error)`."""
    stack, book, live, gate_error = read_live_leaf(
        ctx, tool=kind, request=request, request_book=request_book, request_channel=request_channel, kind=kind,
        needs_book_because=because, wrong_kind_because=instead, book=live_book)
    if gate_error:
        return (None,) * 7 + (gate_error,)
    params = live.get("params")
    try:
        from physical import requests as preq  # noqa: PLC0415
        if kind == "confirm_machine":
            preq._validate_confirm_machine_params(params, live.get("target"), live.get("requester"))
        else:
            preq._validate_revoke_machine_invite_params(params, live.get("target"))
    except ValueError as exc:
        return (None,) * 7 + (f"the live leaf's ask is not one this tool may fulfil: {exc}; nothing was written",)
    raw = inv._raw(stack)
    try:
        db, root = _directory(raw, deployment)
        doc = inv._load_invite(db, params["invite_id"])
    except Exception as exc:  # noqa: BLE001
        return (None,) * 7 + (f"the directory could not be read ({type(exc).__name__}); nothing was written",)
    if doc is None:
        return (None,) * 7 + (f"no invite {params['invite_id']} in the directory; nothing was written",)
    if not doc.get("machine_of") and not (kind == "revoke_machine_invite" and doc.get("for_address")):
        return (None,) * 7 + (f"invite {params['invite_id']} is not a machine invite; nothing was written",)
    return stack, book, live, params, db, root, doc, None


@tool("confirm_machine")
def confirm_machine(ctx: Any, *, request: dict, request_book: str, request_channel: Any, deployment: dict,
                    committed_at: Optional[str] = None, live_book: Any = None) -> dict:
    """Fulfil ONE APPROVED `confirm_machine`: the asker confirms that the address which deposited through a machine
    invite of their person is theirs. Checked exactly as the seat checks it (`confirmation_refusal`: an OPEN invite;
    the confirmer is the requester and an ACTIVE address of the invite's person on an INTERACTIVE workstation, never
    the joining address; the sr25519 signature verifies over the invite, the person and that address), then recorded
    on the invite (`confirmation`, invite 1.3.0) for the approval card and the seat. A later confirmation replaces an
    earlier one. It seats nobody: the custodian approves the seat by hand, after any cool-off. Emits `{"tool",
    "status": done|routed|failed, "uuid", "invite_id", "address", "reason"}`."""
    from content import invites as iv  # noqa: PLC0415
    from content.machine_confirm import confirmation_refusal, confirmation_view  # noqa: PLC0415

    from .machines import read_directory  # noqa: PLC0415
    name = "confirm_machine"
    stack, book, live, params, db, root, doc, err = _invite_leaf(
        ctx, name, request=request, request_book=request_book, request_channel=request_channel,
        deployment=deployment, live_book=live_book,
        because="a confirmation nobody can settle is a seat nobody can audit",
        instead="this tool records a confirmation of the address that joined through a machine invite")
    if err:
        return {"tool": name, "status": "routed", "reason": err}
    uuid, created_at = request["uuid"], request["created_at"]
    now = committed_at or _now_iso()
    base = {"tool": name, "uuid": uuid, "invite_id": params["invite_id"], "address": params["address"]}
    status = iv.status_of(doc, now)
    if status != "open":
        return {**base, "status": "routed", "reason": f"invite {params['invite_id']} is {status}; nothing was written"}
    raw = inv._raw(stack)
    try:
        identity = inv._open_people(raw, deployment).identity(doc["machine_of"])
        prior = doc.get("confirmation") if isinstance(doc.get("confirmation"), dict) else None
        records = read_directory(raw, deployment, [params["address"], params["confirmer"]]
                                 + ([prior["address"], prior["confirmer"]] if prior else []))
    except Exception as exc:  # noqa: BLE001
        return {**base, "status": "routed",
                "reason": f"the directory could not be read ({type(exc).__name__}); nothing was written"}
    conf = {k: params[k] for k in ("invite_id", "address", "confirmer", "signature")}
    why = confirmation_refusal(conf, invite=doc, joiner=params["address"], identity=identity, records=records,
                               verify=_verifier())
    if why:
        return {**base, "status": "routed", "reason": why}
    # A SECOND machine cannot override the first (docs/design/admit-this-address.md §3.6): an admission of ANOTHER address,
    # made by another confirmer, does not replace one that still stands. It is routed to the custodian, who sees both. The
    # same confirmer may change its own mind, and an earlier admission that no longer checks out (its confirmer was
    # retired, say) is replaced as before.
    if prior and not dm_same(prior.get("address"), params["address"]) and not dm_same(prior.get("confirmer"),
                                                                                       params["confirmer"]):
        if not confirmation_refusal(prior, invite=doc, joiner=prior["address"], identity=identity, records=records,
                                    verify=_verifier()):
            return {**base, "status": "routed",
                    "reason": (f"invite {params['invite_id']} already has an admission of {prior['address']} by "
                               f"{prior['confirmer']}; a different address admitted from another machine does not "
                               f"replace it, so the custodian decides; nothing was written")}
    try:
        book.update_request_status(uuid, APPROVED_STATUS, created_at=created_at, signer=ctx.signer,
                                   committed_at=now, result={"phase": "recording"}, expect_status=live.get("status"))
    except Exception as exc:  # noqa: BLE001
        return {**base, "status": "routed",
                "reason": f"could not record the approval ({type(exc).__name__}); nothing was written"}
    replaced = (doc.get("confirmation") or {}).get("address")
    try:
        inv._file_invite(db, iv.with_confirmation(doc, conf), signer=ctx.signer, now=now, root=root)
    except Exception as exc:  # noqa: BLE001
        reason = anchor_failure(exc, f"the confirmation could not be recorded on the invite ({type(exc).__name__}); "
                                     "confirm again")
        _settle_leaf(book, uuid, created_at, "failed", ctx.signer, now, {"phase": "settled", "outcome": "failed"},
                     expect_status=APPROVED_STATUS)
        return {**base, "status": "failed", "reason": reason}
    result = {"phase": "settled", "outcome": "confirmed", "invite_id": params["invite_id"],
              "confirmation": confirmation_view(conf)}
    settled = _settle_leaf(book, uuid, created_at, "done", ctx.signer, now, result, expect_status=APPROVED_STATUS)
    out = {**base, "status": "done",
           "reason": f"{params['address']} is confirmed for invite {params['invite_id']} by {params['confirmer']}"
                     + (f" (replacing the confirmation of {replaced})" if replaced and replaced != params["address"]
                        else "")
                     + "; the custodian approves the seat"}
    if settled is not None:
        out["leaf_unsettled"] = settled
    return out


@tool("revoke_machine_invite")
def revoke_machine_invite(ctx: Any, *, request: dict, request_book: str, request_channel: Any, deployment: dict,
                          committed_at: Optional[str] = None, live_book: Any = None) -> dict:
    """Fulfil ONE APPROVED `revoke_machine_invite`: an ACTIVE address of the invite's person closes it before use
    (the creator's revoke, or the cool-off's CANCEL from any other address of the person). Only narrows: a revoked
    invite seats nobody (`invites._usable`), and a seat under way re-reads it. A used invite is not revoked (retire
    the machine instead). Emits `{"tool", "status": done|routed|failed, "uuid", "invite_id", "reason"}`."""
    from content import invites as iv  # noqa: PLC0415
    from content import machine_invite as mi  # noqa: PLC0415
    name = "revoke_machine_invite"
    stack, book, live, params, db, root, doc, err = _invite_leaf(
        ctx, name, request=request, request_book=request_book, request_channel=request_channel,
        deployment=deployment, live_book=live_book,
        because="a revoke nobody can settle is a closing nobody can audit",
        instead="this tool closes a machine invite at its person's request")
    if err:
        return {"tool": name, "status": "routed", "reason": err}
    uuid, created_at = request["uuid"], request["created_at"]
    now = committed_at or _now_iso()
    requester = live.get("requester")
    base = {"tool": name, "uuid": uuid, "invite_id": params["invite_id"], "requester": requester}
    try:
        people = inv._open_people(inv._raw(stack), deployment)
        who = people.resolve(requester)
        owner, said = doc.get("machine_of"), "the person the invite adds a machine to"
        if owner is None:                               # an invite for an address: its ASKER's person closes it
            owner, said = (people.resolve(doc["invited_by"]) or {}).get("handle"), "the person who asked for the invite"
    except Exception as exc:  # noqa: BLE001
        return {**base, "status": "routed",
                "reason": f"the directory could not be read ({type(exc).__name__}); nothing was written"}
    if owner is None or who is None or who.get("handle") != owner or who.get("status") != "active":
        return {**base, "status": "routed",
                "reason": f"only an active address of {owner or 'their person'}, {said}, "
                          f"may revoke it; nothing was written"}
    if doc.get("state") == "used":
        return {**base, "status": "routed",
                "reason": f"invite {params['invite_id']} was already used; "
                          + ("retire the machine instead" if doc.get("machine_of") else
                             "ask your custodian to take the person's access back instead")}
    try:
        book.update_request_status(uuid, APPROVED_STATUS, created_at=created_at, signer=ctx.signer,
                                   committed_at=now, result={"phase": "revoking"}, expect_status=live.get("status"))
    except Exception as exc:  # noqa: BLE001
        return {**base, "status": "routed",
                "reason": f"could not record the approval ({type(exc).__name__}); nothing was written"}
    held = mi.hold_refusal(doc, now) is not None
    already = doc.get("state") == "revoked"
    if not already:
        try:
            inv._file_invite(db, iv.mark_revoked(doc, by=requester, now=now), signer=ctx.signer, now=now, root=root)
        except Exception as exc:  # noqa: BLE001
            _settle_leaf(book, uuid, created_at, "failed", ctx.signer, now,
                         {"phase": "settled", "outcome": "failed"}, expect_status=APPROVED_STATUS)
            return {**base, "status": "failed",
                    "reason": f"the invite could not be revoked ({type(exc).__name__}); ask again"}
    outcome = "already_revoked" if already else ("cancelled_in_cool_off" if held else "revoked")
    settled = _settle_leaf(book, uuid, created_at, "done", ctx.signer, now,
                           {"phase": "settled", "outcome": outcome, "invite_id": params["invite_id"]},
                           expect_status=APPROVED_STATUS)
    out = {**base, "status": "done", "outcome": outcome,
           "reason": f"invite {params['invite_id']} is revoked" + (" (it already was)" if already else
                                                                   " during its cool-off" if held else "")
                     + "; no seat is made through it"}
    if settled is not None:
        out["leaf_unsettled"] = settled
    return out


# ---- the seat's half -------------------------------------------------------------------------------------------

def seat_hold_refusal(stack: Any, invite: Optional[dict], now: str) -> Optional[str]:
    """None when nothing holds the seat of a REQUESTED machine invite (one filed by `invite_machine` /
    `invite_actant`, `request_uuid` set), else why it waits or is refused: the cool-off has not passed
    (`content.machine_invite.hold_refusal`), or the creator (`invited_by`) is no longer DIRECTLY an actant of each
    namespace the invite grants, read from the chain now (§7.1: "read from the chain when the request is made and
    again at the seat"). Any other invite: None. FAILS CLOSED on an unreadable chain. The pending cancel is
    `pending_cancel_refusal`, checked beside it once the person is read."""
    from content import machine_invite as mi  # noqa: PLC0415

    if not invite or not invite.get("machine_of"):
        return None
    why = mi.hold_refusal(invite, now)
    if why:
        return why
    if not invite.get("request_uuid"):
        return None
    mb = inv._raw(stack).mnembook
    creator = invite.get("invited_by")
    for n in (invite.get("grants") or {}).get("namespaces") or ():
        try:
            actants = set(mb.channel_actants(int(n["channel"])) or ())
        except Exception as exc:  # noqa: BLE001
            return (f"the chain could not be read to check the creator's seat on {n.get('path')} "
                    f"({type(exc).__name__}); nothing was written")
        why = mi.direct_seat_refusal(creator, n.get("path"), int(n["channel"]), actants)
        if why:
            return f"the invite's creator no longer holds that seat: {why}; nothing was written"
    return None


#: how `pending_cancel_refusal` begins when it could not look: a doubt, not a cancel
CANCEL_UNREAD = "whether a cancel is waiting could not be read"


def pending_cancel_refusal(stack: Any, invite: Optional[dict], *, request_book: Any, request_channel: Any,
                           ch1_channel: Any, person_addresses: Any) -> Optional[str]:
    """None unless a `revoke_machine_invite` (`NARROWS`) for this REQUESTED invite, filed by an active address of
    its person, is still open in ANY request book, the shared one or an operator's own (listed in the custodian's ch1,
    `ch1_channel`, found on the chain when None): then the seat is refused, fulfilled or not, so a
    cancel stops the seat even when nobody has actioned it yet (§10 row C). Any other invite: None. FAILS CLOSED:
    no request book named, no ch1 to be found, or one that cannot be listed, refuses a requested invite's seat."""
    from datetime import timedelta  # noqa: PLC0415

    from content import machine_invite as mi  # noqa: PLC0415
    if not invite or not invite.get("request_uuid") or not (invite.get("machine_of") or invite.get("for_address")):
        return None
    if not request_book or not request_channel:
        return (f"{CANCEL_UNREAD}: no request book is named to check for a pending cancel of this requested invite; nothing was "
                "written")
    try:
        since = (mi._utc(invite.get("invited_at"), "invited_at") - timedelta(days=2)).strftime("%Y-%m-%d")
        books = _every_request_book(inv._raw(stack), [(request_book, request_channel)], ch1_channel)
        rows = [r for book in books for r in book.list_requests(since=since)]
    except Exception as exc:  # noqa: BLE001
        return (f"{CANCEL_UNREAD}: the request books could not be listed to check for a pending cancel ({type(exc).__name__}); "
                f"nothing was written")
    hit = mi.pending_cancel([r for r in rows if isinstance(r, dict) and r.get("kind") in NARROWS],
                            invite_id=invite.get("invite_id"), person_addresses=person_addresses or ())
    if hit:
        return (f"a cancel of invite {invite.get('invite_id')} by {hit.get('requester')} is pending (request "
                f"{hit.get('uuid')}): no seat is made through it; settle the cancel first; nothing was written")
    return None


def seat_notices(ctx: Any, *, deployment: dict, invite: dict, joiner: str, now: str) -> list:
    """The notices AT THE SEAT of a requested machine invite: one per peer (the creator, the person's other active
    addresses, every other actant of each namespace), sealed the same way as at the request. Never raises."""
    from content import machine_invite as mi  # noqa: PLC0415

    if not invite.get("request_uuid") or not invite.get("machine_of"):
        return []
    try:
        raw = inv._raw(ctx.stack)
        identity = inv._open_people(raw, deployment).identity(invite["machine_of"]) or {}
        grants = (invite.get("grants") or {}).get("namespaces") or ()
        actants = [set(raw.mnembook.channel_actants(int(n["channel"])) or ()) - {joiner} for n in grants]
        recipients = mi.notice_recipients(asker=invite["invited_by"],
                                          person_addresses=[a for a in _active_addresses(identity) if a != joiner],
                                          namespace_actants=actants)
        kind = "invite_machine" if invite.get("machine_kind", "unclassified") == "unclassified" else "invite_actant"
        paths = [n["path"] for n in grants]
        return _send_notices(_reply_sealer(ctx), recipients, request_uuid=invite["request_uuid"], phase="seat",
                             now=now,
                             text_for=lambda role: mi.notice_text(phase="seat", role=role, kind=kind,
                                                                  asker=invite["invited_by"],
                                                                  handle=invite["machine_of"],
                                                                  invite_id=invite["invite_id"], namespaces=paths,
                                                                  at=now, expires_at=invite.get("expires_at", ""),
                                                                  cool_off=None, joiner=joiner))
    except Exception as exc:  # noqa: BLE001 — the seat stands; the notices are reported
        return [{"delivered": False, "error": type(exc).__name__}]


# ---- the pending person's invite (Add person, §3 steps 1–2; recovery, "Reset sign-in") ---------------------------

@tool("invite_pending_person")
def invite_pending_person(ctx: Any, *, deployment: dict, handle: str, invite_id: str, invited_by: str,
                          expires_at: Optional[str] = None, namespaces: Optional[list] = None,
                          inventory_book_uuid: Optional[str] = None, inventory_channel: Any = None,
                          dry_run: bool = False, now: Optional[str] = None) -> dict:
    """The invite for a person `directory_add_person` made (a PENDING person: active, no active address yet), or for
    the recovery of a person who lost every machine: `create_invite` with `attach_handle` = `handle`, expiring in 72
    hours by default and **7 days at most** (Q5; beyond that is refused). The seat it leads to is approved by hand,
    with the address read back to the person out of band (§3 step 3); this invite seats nothing by itself. The
    link (`invite_id` = its `jti`) is minted by the caller, as for `create_invite`. A person with an active address
    is refused (`attach_refusal`): their further machines come by their own request."""
    from content import machine_invite as mi  # noqa: PLC0415

    from .invites import create_invite  # noqa: PLC0415
    now = now or _now_iso()
    try:
        expires = mi.person_invite_expiry(now, expires_at, mi.caps_of(deployment))
    except ValueError as exc:
        return {"tool": "invite_pending_person", "status": "routed", "reason": f"{exc}; nothing was filed"}
    out = create_invite(ctx, deployment=deployment, invite_id=invite_id, invited_by=invited_by,
                        expires_at=expires, namespaces=namespaces, attach_handle=handle,
                        inventory_book_uuid=inventory_book_uuid, inventory_channel=inventory_channel,
                        dry_run=dry_run, now=now)
    return {**out, "tool": "invite_pending_person", "expires_at": expires}


__all__ = ["invite_machine", "invite_actant", "confirm_machine", "revoke_machine_invite", "invite_pending_person",
           "issue_invite", "seat_hold_refusal", "pending_cancel_refusal", "seat_notices", "all_invites", "NARROWS"]
