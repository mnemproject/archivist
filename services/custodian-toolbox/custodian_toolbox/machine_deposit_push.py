"""`push_deposit_notices`: tell a person's OTHER interactive machines that a machine is waiting to join as theirs
(docs/design/admit-this-address.md §3.6, VA3). The custodian FORWARDS, it never admits: the notice carries no authority
and no secret, and the admission stays a signature from a machine the person holds.

Not a tool, not a request kind, nothing written to the request book: for each deposit THROUGH A MACHINE INVITE that is
still open, one sealed notice per recipient, filed in that machine's own principal book on the correspondence lane the
room's mailbox already reads (`machine_invites._send_notices`, the self-invite notices' own path).

  * RECIPIENTS are the active addresses of the person's INTERACTIVE machines (`machine_seat.interactive_addresses`),
    never the depositor and never a headless or unticked machine. (`notice_recipients` does not filter by machine kind,
    so it is not used here.)
  * ONCE per (deposit, recipient): the id is derived from both (`machine_invite.deposit_notice_uuid`), so a re-run
    re-delivers the SAME leaf. A nudge (`nudge=k`) has its own id and is a new item.
  * CAP: at most `DEPOSIT_NOTICES_PER_INVITE` of an invite's PENDING deposits are told: the first two by the intake's
    receipt time and the newest; the rest fold into the row's `deposits_on_invite` and get no notice. It is a cap on
    what is pending, not on a day (see `deposits_to_tell`), and the newest place can rotate as deposits arrive.
  * EVERY FIELD comes from the custodian's own records (the invite, the directory, the intake's row) except the
    nickname, which is the depositor's claim and passes the one nickname validator or is dropped.
Returns `{"told": [...], "folded": n, "skipped": [...]}`; a notice that cannot be sealed is reported, never raised."""
from __future__ import annotations

from typing import Any, Callable, Optional

from .tools import invites as inv


def push_deposit_notices(ctx: Any, *, deployment: dict, deposits: list, now: str,
                         seal: Optional[Callable[..., bool]] = None, nudge: int = 0,
                         only_invite: Optional[str] = None, skip: Optional[set] = None,
                         limit: Optional[int] = None) -> dict:
    """See the module doc. `deposits` is `[{uuid, address, nickname?, deposited_at, invite_id, machine?}]` (the lane
    builds it from the intake's pending list). `only_invite` limits the push to one invite (a console "Nudge them"). `skip`: deposit uuids already told (see above).
    `limit`: tell at most this many deposits in this call (the rest are counted in `deferred`, told on a later call)."""
    from content import directory_machine as dm  # noqa: PLC0415
    from content import invites as iv  # noqa: PLC0415
    from content import machine_invite as mi  # noqa: PLC0415
    from content import machine_seat  # noqa: PLC0415

    from .tools.machine_invites import _directory, _reply_sealer, _send_notices, all_invites  # noqa: PLC0415
    from .tools.machines import directory_book  # noqa: PLC0415

    out: dict = {"told": [], "folded": 0, "skipped": [], "deferred": 0}
    skip = set(skip or ())
    newly = 0
    by_invite: dict = {}
    for d in deposits or ():
        if isinstance(d, dict) and d.get("invite_id") and (only_invite in (None, d["invite_id"])):
            by_invite.setdefault(d["invite_id"], []).append(d)
    if not by_invite:
        return out
    seal = seal or _reply_sealer(ctx)
    raw = inv._raw(ctx.stack)
    people = inv._open_people(raw, deployment)
    db, _root = _directory(ctx.stack, deployment)          # LOADED before its first read (`_open_loaded`)
    for doc in all_invites(db):
        mine = by_invite.get(doc.get("invite_id"))
        if not mine:
            continue
        if iv.invite_kind(doc) != "machine" or iv.status_of(doc, now) != "open":
            out["skipped"].append({"invite_id": doc.get("invite_id"), "reason": "not an open machine invite"})
            continue
        handle = doc["machine_of"]
        identity = people.identity(handle) or {}
        addresses = [a["address"] for a in identity.get("addresses") or () if isinstance(a, dict)
                     and isinstance(a.get("address"), str)]
        records = list(dm.directory_records(directory_book(raw, deployment), addresses=addresses))
        tell, folded = mi.deposits_to_tell(mine)
        out["folded"] += folded
        origin = "self" if doc.get("request_uuid") else "console"
        paths = [n["path"] for n in ((doc.get("grants") or {}).get("namespaces") or ()) if isinstance(n, dict)
                 and isinstance(n.get("path"), str)]
        for dep in tell:
            if dep.get("uuid") in skip:
                continue
            if limit is not None and newly >= limit:
                out["deferred"] += 1
                continue
            recipients = [(a, "person") for a in machine_seat.interactive_addresses(records, handle)
                          if not dm.same_address(a, dep.get("address"))]
            if not recipients:
                out["skipped"].append({"invite_id": doc["invite_id"], "deposit_uuid": dep.get("uuid"),
                                       "reason": "the person has no other interactive machine to tell"})
                continue
            if not isinstance(dep.get("deposited_at"), str) or not dep["deposited_at"]:
                out["skipped"].append({"invite_id": doc["invite_id"], "deposit_uuid": dep.get("uuid"),
                                       "reason": "the intake gave no receipt time for the deposit"})
                continue
            text = mi.deposit_notice_text(
                invite_id=doc["invite_id"], deposit_uuid=dep["uuid"], address=dep["address"],
                nickname=dep.get("nickname"), fingerprint=dep.get("machine"),
                machine_kind=doc.get("machine_kind", "unclassified"), namespaces=paths,
                deposited_at=dep["deposited_at"], invite_expires_at=doc["expires_at"], handle=handle, origin=origin)
            if mi.parse_deposit_notice(text) is None:         # what the room would ignore is not "delivered"
                out["skipped"].append({"invite_id": doc["invite_id"], "deposit_uuid": dep.get("uuid"),
                                       "reason": "the notice would not pass the room's parser; nothing was sealed"})
                continue
            key = dep["uuid"] if nudge == 0 else f"{dep['uuid']}:n{nudge}"
            sent = _send_notices(seal, recipients, request_uuid=key, phase="deposit", now=now,
                                 text_for=lambda _role, _t=text: _t, created_at=dep["deposited_at"])
            newly += 1
            out["told"].extend({"invite_id": doc["invite_id"], "deposit_uuid": dep["uuid"], **s} for s in sent)
    return out


__all__ = ["push_deposit_notices"]
