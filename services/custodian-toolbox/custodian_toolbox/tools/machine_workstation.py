"""The custodian marks an already seated machine as an interactive workstation (docs/directory.md, Machines).

`directory_mark_workstation` is the ONLY writer of the kind `workstation` beside the approval card's tick
(`seat_records.seat_machine`). It is that same tick, made later: "a person sits at this machine". It exists because
a person whose first machine was seated unticked could otherwise never add another: only a workstation admits one
(docs/design/admit-this-address.md §6.1).

It seats nobody, grants nothing and hands over no key. What it does change is what the machine COUNTS AS: it may then
admit further machines of its person, ask for machine invites, and be eligible for a namespace actant seat (O18′).
So it is the custodian's OWN act, never a request's, a rule's or an agent's: there is no request kind for it, and
`test_machine_workstation.py::test_no_request_kind_reaches_it` fails the day one is added.

AN ADDRESS WITH NO MACHINE RECORD. Seats made before the seat filed one (actants PR B, 2026-12-10) left none, and
nothing files one later, so such a person could not add a machine either. For an active address of an active person that
no machine or agent record lists, the confirm CREATES the record the seat would have filed (`seat_machine_name`, owned
by the handle, joined when the address was added), as a workstation. The preview says so (`creates_record`). A record
that exists but carries no kind is another matter: it is refused.

PREVIEW then CONFIRM: with no `preview_digest` it reads and answers what would change, with a digest over the whole
stored (or to be created) record, the person and the address; with that digest it writes exactly that, refused if anything of it changed
since. Both path copies are staged and landed by ONE anchor pinned to the root the records were read from, so a
writer that got in between fails this write instead of being overwritten.

REFUSED (nothing written): any stored kind but `unclassified` (a headless kind, one this build does not know, or none
at all; `workstation` answers `already`); a retired machine or address; an agent's or a service's address; a person
who is not active; and anything CONTESTED: two records listing one of the machine's addresses, two path copies that are
not the same record, a record whose owner is not the person the directory binds the address to.
An unreadable directory is `routed`, never a guess."""
from __future__ import annotations

from typing import Any, Optional

from ..registry import tool
from . import machines
from .governance import SERVICE_LABELS, _root_refusal
from .onboarding import ConcurrentChange, _now_iso, _pinned_anchor, _settled, anchor_failure
from .seat_records import digest_of, directory_model, seat_machine_name

MARK_WORKSTATION = "directory_mark_workstation"
WORKSTATION = "workstation"
#: What the kind lets a machine do, for the preview: codes, so a console words them itself.
GAINS = ("admit_machines", "ask_machine_invites", "namespace_actant_eligible")
#: Only when a record is CREATED for an address that is not the person's first (`_profile_effect`): it may then publish
#: the person's profile. It loses nothing: `update_whoami` still reads a proposal from the address's own principal book.
PUBLISH_PROFILE = "publish_profile"


class _Refused(Exception):
    """Why this machine cannot be marked."""


def _claimed_by_another(dm: Any, people: Any, records: list, handle: str, address: str) -> bool:
    """Whether a record claims `address` as the address OF A PERSON who is not `handle`: a 1.x actant leaf listing it,
    or a machine or agent record filed under it before records named their owner by handle. The person's own such
    records are no contest (the filing wall for a NEW machine, `dm.check_new_machine`, refuses those too, which would
    refuse exactly the first machines this tool is for; nothing here adds an address to a machine that lacks it)."""
    for r in records:
        if r.get("ytype") == dm.ACTANT_YTYPE and isinstance(r.get("address"), str):
            listed = r.get("addresses") if isinstance(r.get("addresses"), list) else []
            owner = r["address"] if any(dm.same_address(a, address) for a in [r["address"], *listed]) else None
        elif r.get("ytype") in (dm.MACHINE_YTYPE, dm.AGENT_IDENTITY_YTYPE) and dm.handle_of_machine(r) is None:
            owner = r.get("person") if dm.same_address(r.get("person"), address) else None
        else:
            owner = None
        if owner is not None:
            who = people.resolve(owner)
            if who is None or who["handle"] != handle:
                return True
    return False


def _new_record(db: Any, dm: Any, records: list, person: dict, handle: str, address: str) -> dict:
    """The record the seat would have filed for `address`, as a workstation. Everything in it comes from the directory
    (no clock), so a preview and its confirm build the same one."""
    rows = person["addresses"]
    first = rows[0]
    if any(r.get("ytype") == dm.AGENT_IDENTITY_YTYPE and dm.same_address(r.get("address"), first["address"])
           for r in records):
        raise _Refused(f"{handle}'s first address, which a record of {address} would be filed under, is an agent's")
    row = next(r for r in rows if r["address"] == address)
    # Filed under the first address even when that is revoked: it is only the key, and an address with a row of its own is
    # judged by that row (`seat_keys.identity_refusal`), so a record costs this address no access.
    old = next((r for r in records if dm.machine_holds_root(r) and dm.same_address(r.get("person"), address)), None)
    if old is not None:
        raise _Refused(f"{address} is the root of the older machine record {old.get('machine')!r}, which stands for "
                       f"this machine: a second one is never created. rename_directory_people files the older one "
                       f"under its person; {address} can then be marked")
    try:
        rec = dm.build_machine(first["address"], seat_machine_name(address), addresses=[address], spec={},
                               fingerprint=None, joined_at=row.get("added_at"), owner={"handle": handle},
                               kind=WORKSTATION)
    except ValueError as exc:
        raise _Refused(f"{address} has no machine record, and one cannot be built ({str(exc)[:200]})") from None
    if any(db.has_path(p) for p in dm.machine_paths_of(rec)):
        raise _Refused(f"{address} has no machine record, but another record holds the name {rec['machine']!r}")
    return rec


def _profile_effect(dm: Any, records: list, person: dict, rec: dict, address: str) -> dict:
    """What CREATING `rec` for `address` changes for the person's profile: `{gains, loses}`, codes."""
    if dm.same_address(rec["person"], address):
        return {"gains": [], "loses": []}

    def book(a: str) -> Any:
        return next(r for r in person["addresses"] if dm.same_address(r["address"], a)).get("principal_book")
    active = next(r for r in person["addresses"] if dm.same_address(r["address"], rec["person"]))["status"] == "active"
    publishes = (active and bool(book(address) or book(rec["person"]))
                 and not _root_refusal(person, [*records, rec], rec["person"]))
    return {"gains": [PUBLISH_PROFILE] if publishes else [], "loses": []}


def _machine_to_mark(db: Any, people: Any, handle: str, address: str, ours: Any = None) -> tuple:
    """`(record, None)`: the ONE stored record of the active machine `address` is on, owned by the active person
    `handle`; or, when none lists the address, the record to create and its `_profile_effect`; else `_Refused`. `ours`
    is the custodian's own signing address. Reads only, and runs EVERY wall, so
    a preview never promises what the confirm refuses. A stored record's kind is the caller's question."""
    from content import directory_machine as dm  # noqa: PLC0415
    from content import machine_seat  # noqa: PLC0415

    person = people.identity(handle)
    if person is None:
        raise _Refused(f"no one with the handle {handle} is in the directory")
    if person.get("status", "active") != "active" or (people.actant(handle) or {}).get("status") != "active":
        raise _Refused(f"the person {handle} is not active in the directory")
    bound = people.resolve(address)
    if bound is None or bound["handle"] != handle:
        raise _Refused(f"the directory does not bind {address} to {handle}")
    if bound["status"] != "active":
        raise _Refused(f"{address} is {bound['status']} for {handle}: only an active address is marked")

    records = dm.directory_records(db, addresses=[address])

    def check_address(a: str, *, active: bool) -> None:
        """`a`, an address on the machine: no agent's, no service's, nobody else's; `active` ones not revoked."""
        if isinstance(ours, str) and dm.same_address(ours, a):
            raise _Refused(f"{a} is the custodian's own signing address, a service key")
        if any(r.get("ytype") == dm.AGENT_IDENTITY_YTYPE and dm.same_address(r.get("address"), a) for r in records):
            raise _Refused(f"{a} is an agent's address: a machine with one is never marked a workstation")
        who = people.resolve(a)
        if (who is not None and who["handle"] != handle) or _claimed_by_another(dm, people, records, handle, a):
            raise _Refused(f"{a} is contested: the directory also gives it to someone else")
        if who is None:
            if any(r.get("ytype") == dm.ADDRESS_YTYPE and dm.same_address(r.get("address"), a) for r in records):
                raise _Refused(f"{a} is contested: the directory has an entry for it that no person's identity confirms")
            return
        if active and who["status"] != "active":
            raise _Refused(f"{a}, also on this machine, is {who['status']}: the mark would cover it too")
        if str(who.get("device") or "").strip().lower() in SERVICE_LABELS:
            raise _Refused(f"{a} is labelled {who['device']!r}, a service: no person sits at it")

    listing = machine_seat.machines_listing(records, address)
    if not listing:
        check_address(address, active=True)
        rec = _new_record(db, dm, records, person, handle, address)
        return rec, _profile_effect(dm, records, person, rec, address)
    if len(listing) > 1:
        raise _Refused(f"{address} is contested: {len(listing)} machine records list it")
    rec = listing[0]
    name = rec.get("machine")
    if rec.get("owner_disagrees"):
        raise _Refused(f"machine {name!r} is contested: its two directory copies disagree on its owner")
    owner = dm.handle_of_machine(rec)
    if owner is None:
        raise _Refused(f"machine {name!r} was registered under an address, not under {handle}: run "
                       f"rename_directory_people (the copy to /people/) first, which files it under its person")
    if owner != handle:
        raise _Refused(f"machine {name!r} does not name {handle} as its owner")
    copies = [db.read_record(p) if db.has_path(p) else None for p in dm.machine_paths_of(rec)]
    if any(c != rec for c in copies):
        raise _Refused(f"machine {name!r} is contested: its two directory copies are not the same record")
    if rec.get("status") != "active":
        raise _Refused(f"machine {name!r} is {rec.get('status')}: only an active machine is marked")
    if not machine_seat._address_active_on(rec, address):
        raise _Refused(f"{address} is retired on machine {name!r}: only an active address is marked")
    # the kind is the MACHINE's, so every address on it is affected, not only the one named
    records = dm.directory_records(db, addresses=dm.machine_addresses_of(rec))        # with every address's own entry
    live = dm.machine_addresses_of(rec, active_only=True)
    for a in dm.machine_addresses_of(rec):
        if len(machine_seat.machines_listing(records, a)) != 1:
            raise _Refused(f"machine {name!r} is contested: another machine record lists its address {a}")
        check_address(a, active=a in live)
    return rec, None


def _file(db: Any, dm: Any, rec: dict, *, signer: Any, now: str) -> None:
    """Stage `rec` at both of its paths, no anchor. Not `dm.file_machine`, whose new-machine wall refuses the person's
    own older records (`_claimed_by_another`); its other walls are `dm._rebuilt` here and `_machine_to_mark`."""
    dm._define(db, signer)
    for path in dm.machine_paths_of(rec):
        db.file_record(rec, path, ytype=dm.MACHINE_YTYPE, signer=signer, anchor=False, committed_at=now)


@tool(MARK_WORKSTATION)
def directory_mark_workstation(ctx: Any, *, address: str, handle: str, deployment: dict,
                               preview_digest: Optional[str] = None, now: Optional[str] = None) -> dict:
    """Preview (no `preview_digest`) or apply (with the digest of that preview) marking the machine `address` is on,
    owned by the person `handle`, as a workstation. The custodian's own act. Emits `{"tool", "status":
    preview|done|already|refused|routed|failed, "address", "handle", "machine", "addresses", "creates_record",
    "before", "after", "gains", "loses", "digest"|"anchor", "reason"}`."""
    from content import directory_identity as di  # noqa: PLC0415
    from content import directory_machine as dm  # noqa: PLC0415

    base: dict = {"tool": MARK_WORKSTATION, "address": str(address)[:80], "handle": str(handle)[:80]}

    def answer(status: str, reason: Optional[str] = None, **extra: Any) -> dict:
        return {**base, "status": status, **extra, **({"reason": reason} if reason else {})}

    if not (isinstance(address, str) and address and isinstance(handle, str) and handle):
        return answer("refused", "a machine is named by its address and its person's handle; nothing was written")
    if preview_digest is not None and not (isinstance(preview_digest, str) and preview_digest):
        return answer("refused", "preview_digest is the digest of a preview; nothing was written")
    try:
        if directory_model(deployment)[1] != "identity":
            return answer("refused", "this archive has no identity directory; nothing was written")
        db, root = _settled(lambda: machines.directory_book(getattr(ctx.stack, "raw", ctx.stack), deployment))
        people = di.IdentityDirectory(di.databook_transport(db, signer=None), key=db.key,
                                      genesis=deployment["genesis"], deployment=deployment["deployment_name"])
        rec, effect = _machine_to_mark(db, people, handle, address,
                                       getattr(getattr(ctx, "signer", None), "ss58_address", None))
    except _Refused as exc:
        return answer("refused", f"{exc}; nothing was written")
    except ConcurrentChange:
        return answer("routed", "the directory changed while it was being read; try again. Nothing was written")
    except machines.DirectoryUnavailable as exc:
        return answer("routed", f"{exc}; nothing was written")
    except Exception as exc:  # noqa: BLE001 — cannot check, so nothing is marked
        return answer("routed", f"the directory could not be read ({type(exc).__name__}); nothing was written")

    creates = effect is not None
    effect = effect or {"gains": [], "loses": []}
    base.update(machine=rec["machine"], addresses=dm.machine_addresses_of(rec, active_only=True))
    kind = rec.get("kind")                           # as STORED, never as read: a missing kind is not `unclassified`
    if creates:
        kind = None                                  # there is no record: nothing is stored
    elif kind == WORKSTATION:
        return answer("already", f"machine {rec['machine']!r} is already a workstation; nothing was written")
    elif kind != dm.UNCLASSIFIED_KIND:
        what = f"a headless machine ({kind})" if kind in dm.HEADLESS_KINDS else f"of kind {str(kind)[:40]!r}"
        return answer("refused", f"machine {rec['machine']!r} is {what}: only an unclassified machine is marked a "
                                 f"workstation; nothing was written")

    try:
        new = dm._rebuilt({**rec, "kind": WORKSTATION})          # every builder wall, before anything is promised
    except ValueError as exc:
        return answer("refused", f"the record would not be valid ({str(exc)[:200]}); nothing was written")
    view = {"tool": MARK_WORKSTATION, "address": address, "handle": handle, "record": rec, "creates": creates,
            "after": WORKSTATION, "effect": effect}
    digest = digest_of(view)
    shown = {"creates_record": creates, "before": {"kind": kind}, "after": {"kind": WORKSTATION},
             "gains": [*GAINS, *effect["gains"]], "loses": effect["loses"]}
    if preview_digest is None:
        return answer("preview", **shown, digest=digest)
    if preview_digest != digest:
        return answer("refused", "this machine changed since it was previewed, or this is not that preview; preview it "
                                 "again. Nothing was written")
    stamp = now or _now_iso()
    signer = getattr(ctx, "signer", None)
    try:
        _file(db, dm, new, signer=signer, now=stamp)
        anchor = _pinned_anchor(db, root, signer=signer, now=stamp)
    except Exception as exc:  # noqa: BLE001 — a wall, a concurrent writer, or an anchor that raised
        return answer("failed", anchor_failure(exc, f"the directory refused the write ({type(exc).__name__}: "
                                                    f"{str(exc)[:200]}); nothing was written"))
    return answer("done", **shown, anchor=anchor)
