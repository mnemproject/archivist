"""Pre-approved invites — the custodian's tools, and the part of the seat that applies one.

`create_invite` / `list_invites` / `revoke_invite` keep the invite records (`content.invites`) SEALED in the
deployment's directory book. The intake link itself is minted by the caller (the console, or
`ops/intake-invite.py`) exactly as before — an HMAC door whose id (`jti`) is the `invite_id` here.

`read_invite_for`, `confirm_invite_at_seat` and `apply_invite_grants` are the seat's half: `join_accept` reads
the invite for the join's `invite_id` up front (so the approval card and the seat agree, and the preview digest
covers the grants), reads it AGAIN once the joiner's principal book exists (a revoke or edit made during the
seat wins), and applies every grant in the same run — project membership through the SAME `join_project` tool
a filed request uses, book seats on the chain, and each book's content key sealed to the joiner's verified
enc_key, into the SAME Packet-2 keyring as their principal book's. One approval; no discover, no join_project,
no grant_read/grant_write afterwards.

NAMESPACES (O17: the only access is a chain seat; a namespace is a channel). An invite may
name `namespaces: [{path, seat: actant|listener}]`: each path must be an ACTIVE namespace in the custodian's
ledger (read as `reads.list_namespaces` reads it), resolved to its channel and its own book (`book_uuid`) when the
invite is filed and checked again when it is applied. At the seat the joiner's address is seated on that CHANNEL
through the same `seat_only` path a book grant takes (actant → actant + listener; listener → listener), and the
namespace book's key is sealed into Packet 2 the same way.

THE PERSON (`attach_handle`): the handle of a person `directory_add_person` made before they had any address. The
seat binds the joiner's address to that person (`IdentityDirectory.add_address`, via "invite") instead of
creating a new one. The handle is custodian-only: `list_invites` shows it, the joiner's preview never does.
An invite carries no name (1.2.0, docs/actants-and-invites-design.md §6): the person is the record Add person made.

ONE MORE MACHINE (`kind: "machine"`, `machine_of`, 1.2.0; design §7): an invite for another machine of an existing,
active person. The seat adds the joining address to that person and files a `machine` record for it, and it
REFUSES, here before any grant as in `join_accept`, unless a valid confirmation names the joining address
(`content.machine_confirm`): a leaked link seats nobody.

DRY RUNS: `create_invite(dry_run=True)` runs every check the real call runs and writes nothing (no chain call, no
book write, no key minted); it answers `status: "planned"` with the invite as the joiner would see it and the
custodian's view.

NEVER HANDED OUT through an invite (refused when the invite is made, and again when it is applied): the
keyring escrow home, the custodian's ch1 ledger, its request book, the directory book, and any address's
principal book. Those keys open other people's content or the custodian's own records. For the same reason no
invite seats anyone on a FOUNDING namespace (`/system`, `/directory`, `bootstrap.founding.FOUNDING_NAMESPACES`) or
below one, or on any namespace whose subtree holds one of those books' channels: under runtime 108 an actant of a
namespace governs every channel below it, sealed ones included (`namespace_refusal`).

AGENTS (plan Q2, B1d): before any seat the directory is read for the joiner. An agent is never seated as an ACTANT
of a namespace, and an agent's listener seat or book seat passes B1d's `seat_refusal` (its person and every agent
it reports to already hold that tier there). A directory that cannot be read fails the grant closed, unless the
deployment says `directory_model: "none"` and names no directory book.

docs/preapproved-invites-plan.md."""

from __future__ import annotations

import copy
import dataclasses
import sys
from typing import Any, Callable, Optional

from ..registry import tool
from . import seat_records as sr
from .onboarding import (ConcurrentChange, _now_iso, _open_loaded, _open_settled, _pinned_anchor, anchor_failure,
                         refuse_escrow_home, seal_book_key_entry)

#: The note prefix that says the invite could not be READ (a fault, not a decision): the seat records a
#: follow-up for it rather than seating quietly without the grants.
UNREADABLE = "the invite could not be read"
#: How `confirm_invite_at_seat`'s note starts when the directory bars the joiner themselves (not the invite).
BARRED = "the directory bars this joiner"
#: How `read_invite_for`'s note starts when the invite is for ONE ADDRESS (`for_address`) and may not be used by this joiner
#: now. The seat is then REFUSED (`seat_records.plan_seat`): such a join never becomes a plain one.
ADDRESS_BOUND = "this invite is for one address"
DIRECTORY_UNREAD = "the directory could not be read"       # a fault, not a word against the joiner

#: What the JOINER sees about a grant that did not land (Packet 2, the room). The detail — chain text, a
#: configurator address — stays in the custodian's audit and the invite record (`grant_book`'s rule: a varying
#: failure text handed to the requester is an oracle).
_JOINER_REASON = {"project": "the project join did not complete; your custodian has been told",
                  "book": "access to this book did not complete; your custodian has been told",
                  "namespace": "your seat in this namespace did not complete; your custodian has been told",
                  "key": "you were given access, but the book's key could not be sealed to you yet"}


_SEAT_GONE = "ended after this invite was used; a new invite or the custodian re-seats"
_UNREADABLE_SEAT = "the seat could not be read; retry"
_SEAT_CHANGED = "the custodian changed this seat after the invite"


class _SeatRefused(Exception):
    """A used invite's seat is gone (ended or removed since), or could not be read: a re-run must not re-seat it."""


class _SeatKept(Exception):
    """A used invite's seat is held at ANOTHER tier (the custodian promoted or demoted): a re-run leaves it as it is."""


def _rerun_guard(ctx: Any, joiner: str, channel: int, want_tier: str) -> None:
    """A re-run of a used invite is idempotent only when the joiner still holds the seat AT THE TIER THE INVITE GAVE.
    Not held is refused (`_SeatRefused`), never re-made. Held at another tier (a demotion, a promotion) is the
    custodian's change: `_SeatKept`, the seat is left as it is and no seat call is made. An unreadable seat is
    refused with its own reason: retry."""
    from .seat_terms import seat_tier  # noqa: PLC0415
    have = seat_tier(ctx, joiner, channel)
    if have is None:
        raise _SeatRefused(_UNREADABLE_SEAT)
    if not have:
        raise _SeatRefused(_SEAT_GONE)
    if have != want_tier:
        raise _SeatKept(_SEAT_CHANGED)


def _routed(reason: str, **extra: Any) -> dict:
    return {"status": "routed", "reason": reason, **extra}


def _directory_coords(dep: dict) -> tuple[str, int]:
    directory, model = sr.directory_model(dep)
    if not directory or model == "none":
        raise ValueError("this archive has no directory book; invites are kept there")
    channel = int(directory["channel"])
    if channel <= 0:
        raise ValueError("the directory book's channel is not a real channel")
    return str(directory["uuid"]), channel


def _load_invite(db: Any, invite_id: str) -> Optional[dict]:
    from content import invites as iv  # noqa: PLC0415

    path = iv.invite_path(invite_id)
    if not db.has_path(path):
        return None
    return iv.read_invite(db.retrieve(path), invite_id=invite_id)


def _damaged_address_invite(db: Any, invite_id: str) -> bool:
    """True when something is filed for `invite_id` that does not read as an invite and MAY be one for a single address:
    all but a record that still says it is an ordinary invite (it names no address and answers no request). Such a join is
    refused, never seated as if it had come with no invite."""
    import json  # noqa: PLC0415

    from content import invites as iv  # noqa: PLC0415
    path = iv.invite_path(invite_id)
    if not db.has_path(path):
        return False
    raw = db.retrieve(path)
    if iv.read_invite(raw, invite_id=invite_id) is not None:
        return False
    try:
        doc = json.loads(raw)
    except Exception:  # noqa: BLE001
        return True
    return not (isinstance(doc, dict) and doc.get("ytype") == iv.INVITE_YTYPE and doc.get("state") in iv.INVITE_STATES
                and "for_address" not in doc and doc.get("request_uuid") is None)


def _file_invite(db: Any, doc: dict, *, signer: Any, now: str, root: str) -> str:
    from content import invites as iv  # noqa: PLC0415

    path = iv.invite_path(doc["invite_id"])
    db.file_leaf(path, iv.invite_bytes(doc), signer=signer, ytype=iv.INVITE_YTYPE)
    _pinned_anchor(db, root, signer=signer, now=now)
    return path


def _raw(stack: Any) -> Any:
    raw = getattr(stack, "raw", None)
    return raw() if callable(raw) else (raw or stack)


# ---- what an invite may name -------------------------------------------------------------------------

def _check_projects_exist(ctx: Any, stack: Any, projects: list, *, inventory_book_uuid: Any,
                          inventory_channel: Any) -> Optional[str]:
    """None when every project is registered in the custodian's ledger, else the refusal."""
    if not projects:
        return None
    from bootstrap.join_flow import _resolve_project_id  # noqa: PLC0415

    from .governance import _open_ledger_from_coords  # noqa: PLC0415
    from .reads import open_estate_ledger  # noqa: PLC0415

    inv, err = _open_ledger_from_coords(stack, inventory_book_uuid=inventory_book_uuid,
                                        inventory_channel=inventory_channel)
    if inv is None and not err:
        inv, err = open_estate_ledger(stack, ctx)
    if err:
        return err
    if inv is None:
        return "this hand configures no ledger to look the projects up in; name inventory_book_uuid/_channel"
    for p in projects:
        try:
            _resolve_project_id(inv, project_id=p["project_id"], project_uuid=p.get("project_uuid"))
        except ValueError:
            return (f"project {p['project_id']!r} is not registered under this custodian; create it (or "
                    f"approve its new_project request) before inviting anyone to it")
    return None


def book_refusal(stack: Any, deployment: dict, book_uuid: str, channel: int) -> Optional[str]:
    """None when `book_uuid` on `channel` may be granted through an invite, else why not. Checks that the book
    is the one its channel says (canonical uuid) and that it is none of the books whose key must never be handed
    out: the escrow home, the custodian's ch1 ledger and request book, the directory book, and any address's
    principal book. FAILS CLOSED: a check that cannot be made is a refusal."""
    from content.book_id import book_uuid as canonical  # noqa: PLC0415

    raw = _raw(stack)
    mb = raw.mnembook
    try:
        if canonical(mb.genesis_hash(), int(channel)) != book_uuid:
            return f"book {book_uuid} is not the book on channel {channel}; check its coordinates"
    except Exception as exc:  # noqa: BLE001
        return f"could not check book {book_uuid}'s channel ({type(exc).__name__})"
    try:
        refuse_escrow_home(stack, book_uuid, where="invite")
    except ValueError as exc:
        return f"book {book_uuid} is never handed out ({exc})"
    own = {deployment.get("custodian_principal_book"): "the custodian's ch1 ledger",
           deployment.get("custodian_request_book"): "the custodian's request book"}
    d = deployment.get("directory_databook")
    if isinstance(d, dict) and d.get("uuid"):
        own[str(d["uuid"])] = "the directory book"
    own.pop(None, None)
    try:
        from physical.request_books import own_request_books  # noqa: PLC0415
        theirs = own_request_books(_raw(stack), deployment.get("custodian_principal_channel"))
    except Exception as exc:  # noqa: BLE001
        return f"could not read which books are operators' own request books ({type(exc).__name__}); refusing"
    own.update({b["uuid"]: "an operator's own request book" for b in theirs})
    if book_uuid in own:
        return f"book {book_uuid} is {own[book_uuid]}; its key is never handed out through an invite"
    snapshot = getattr(mb, "principal_channels_snapshot", None)
    if snapshot is None:
        return (f"this hand cannot list principal books, so it cannot tell that book {book_uuid} is nobody's "
                f"principal book; refusing")
    try:
        principals = snapshot() or {}
    except Exception as exc:  # noqa: BLE001
        return f"could not read the principal books ({type(exc).__name__}); refusing"
    if int(channel) in {int(c) for c in principals.values() if c}:
        return f"book {book_uuid} (channel {channel}) is a principal book; it is never handed out through an invite"
    return None


def _founding_paths() -> tuple:
    from bootstrap.founding import FOUNDING_NAMESPACES  # noqa: PLC0415
    return tuple(p for p, _display in FOUNDING_NAMESPACES)


def _protected_channels(raw: Any, deployment: dict) -> set:
    """The channels of the books an invite never hands out: the ch1 ledger, the request books (shared and own), the directory (unless
    the deployment says `directory_model: "none"` and names none), the keyring escrow home, and every principal
    book. Raises naming what is missing: a deployment key that is absent or not a real channel is a refusal, never
    a book quietly left out of the walk."""
    out: set = set()
    wanted = [("custodian_principal_channel", deployment.get("custodian_principal_channel")),
              ("custodian_request_channel", deployment.get("custodian_request_channel"))]
    d = deployment.get("directory_databook")
    if not (deployment.get("directory_model") == "none" and not d):
        wanted.append(("directory_databook.channel", d.get("channel") if isinstance(d, dict) else None))
    for name, value in wanted:
        try:
            ch = int(value)
        except (TypeError, ValueError):
            ch = 0
        if isinstance(value, bool) or ch <= 0:
            raise ValueError(f"the deployment names no {name}, so that book's channel cannot be checked")
        out.add(ch)
    from physical.request_books import own_request_books  # noqa: PLC0415
    out |= {b["channel"] for b in own_request_books(raw, deployment.get("custodian_principal_channel"))}
    # the ESCROW HOME, explicitly (its key opens every escrowed key): the escrow custodian's principal channel
    escrow = getattr(raw, "escrow", None)
    if escrow:
        home = raw.mnembook.principal_channel_of(escrow.custodian)
        if home:
            out.add(int(home))
    pinned = getattr(raw, "pinned_escrow_home", None)
    successor = pinned() if callable(pinned) else None              # PQ4: the home the escrow moved to
    if successor:
        out.add(int(raw.mnembook.channel_for_book(successor)))
    snapshot = getattr(raw.mnembook, "principal_channels_snapshot", None)
    if snapshot is None:
        raise RuntimeError("this hand cannot list principal books")
    out |= {int(c) for c in (snapshot() or {}).values() if c}
    return out


def namespace_refusal(stack: Any, deployment: dict, path: str, channel: int) -> Optional[str]:
    """None when an invite may seat someone on namespace `path` (channel `channel`), else why not. Refused: a
    founding namespace (`/system`, `/directory`) or anything below one, and any namespace whose subtree holds a
    channel whose book is never handed out (`_protected_channels`), read up the chain's parents from each of them.
    An actant of a namespace governs every channel below it, sealed ones included. FAILS CLOSED."""
    for root in _founding_paths():
        if path == root or path.startswith(root + "/"):
            return (f"namespace {path} is (under) the founding namespace {root}, which holds the custodian's own "
                    f"books; it is never granted through an invite")
    raw = _raw(stack)
    try:
        protected = _protected_channels(raw, deployment)
        parent_of = getattr(raw.mnembook, "channel_parent", None)
        if not callable(parent_of):
            return f"this hand cannot read the chain's parents, so it cannot tell what is below {path}; refusing"
        for ch in protected:
            cur, steps = ch, 0
            while cur is not None and steps < 32:
                if int(cur) == int(channel):
                    return (f"namespace {path} holds a book that is never handed out (channel {ch}) below it; an "
                            f"actant there would govern it, so it is never granted through an invite")
                cur, steps = parent_of(int(cur)), steps + 1
    except Exception as exc:  # noqa: BLE001
        said = f": {exc}" if isinstance(exc, ValueError) else ""
        return f"could not check what is below namespace {path} ({type(exc).__name__}{said}); refusing"
    return None


def _directory_records(stack: Any, deployment: dict, joiner: str) -> list:
    """The directory's machine and agent records (and the joiner's address entry): a seam over
    `machines.read_directory`. Raises `DirectoryUnavailable`."""
    from .machines import read_directory  # noqa: PLC0415
    return read_directory(stack, deployment, [joiner])


def agent_refusal(stack: Any, deployment: dict, joiner: str, tier: str, channel: int, *,
                  namespace: bool, joining: bool = False) -> Optional[str]:
    """None when `joiner` may be seated at `tier` on `channel`, as far as agents and machines go (plan Q2, B1d; O18′),
    else why not. An agent is never an actant of a namespace; a machine is one only when its `machine` record reads as
    an interactive workstation, or a headless one the custodian seats by hand (`content.machine_seat`); otherwise
    B1d's `seat_refusal`. `joining` (the invite's grants at the seat): an ACTANT seat on a namespace also needs a
    `machine` record that lists the joiner, since every identity-model seat files one (a seat whose directory step
    did not land gets none, and so no actant seat). FAIL-CLOSED on an unreadable
    directory, unless the deployment says `directory_model: "none"` and names no directory book."""
    if not isinstance(deployment, dict):
        return "the seat passed no deployment, so the directory cannot say whether the joiner is an agent"
    if deployment.get("directory_model") == "none" and not deployment.get("directory_databook"):
        return None
    from physical.agent_supervision import seat_refusal  # noqa: PLC0415
    from physical.policy import is_listed_agent  # noqa: PLC0415

    from .governance import channel_seats  # noqa: PLC0415
    raw = _raw(stack)
    try:
        records = _directory_records(raw, deployment, joiner)
    except Exception as exc:  # noqa: BLE001
        return f"the directory could not be read to tell whether the joiner is an agent ({exc}); refusing"
    if namespace and tier == "writer" and is_listed_agent(records, joiner):
        return f"{joiner} is an agent: an agent is never an actant of a namespace (plan Q2)"
    from content.machine_seat import machines_listing  # noqa: PLC0415
    from content.machine_seat import seat_refusal as _machine_seat_refusal  # noqa: PLC0415
    if joining and namespace and tier == "writer" and deployment.get("directory_databook") \
            and not machines_listing(records, joiner):
        return (f"{joiner} has no machine record in the directory, so nothing says it is an interactive workstation: "
                f"it is not seated as a namespace actant (O18′; the seat files the record, ticked or unclassified)")
    why = _machine_seat_refusal(records, joiner, tier, namespace=namespace)    # O18′: the machine record's kind
    if why:
        return why
    return seat_refusal(records, joiner, tier, channel_seats(raw.mnembook, int(channel)))


def _check_books(stack: Any, deployment: dict, books: list) -> Optional[str]:
    """None when every book may be granted and this hand holds its key, else the refusal."""
    for b in books:
        why = book_refusal(stack, deployment, b["book_uuid"], int(b["channel"]))
        if why:
            return why
        try:
            key = stack.key_for(b["book_uuid"])
        except Exception:  # noqa: BLE001
            key = None
        if not isinstance(key, (bytes, bytearray)) or len(key) != 32:
            return (f"this hand holds no content key for book {b['book_uuid']} (channel {b['channel']}), so the "
                    f"seat could not hand it to the joiner")
    return None


def _namespace_registrations(ctx: Any, *, inventory_book_uuid: Any,
                             inventory_channel: Any) -> tuple[Optional[list], Optional[str]]:
    """`(every namespace registration, retired included | None, refusal | None)` from the custodian's ledger,
    opened exactly as `reads.list_namespaces` opens it (coords given, else the estate's, else the stack's)."""
    from .reads import _ledger  # noqa: PLC0415

    try:
        _stack, inv, routed, _stamp = _ledger(ctx, "create_invite", inventory_book_uuid=inventory_book_uuid,
                                              inventory_channel=inventory_channel)
        if routed:
            return None, routed.get("reason") or "the ledger could not be read"
        return list(inv.list_namespace_registrations(include_retired=True)), None
    except Exception as exc:  # noqa: BLE001 — a read that cannot be made is a refusal, never "no namespaces"
        return None, f"the ledger's namespaces could not be read ({type(exc).__name__})"


def _active_namespace(rows: list, path: str) -> tuple[Optional[dict], Optional[str]]:
    """`(the ACTIVE registration of `path`, None)` or `(None, why not)`: unknown, retired, or held twice."""
    from .reads import _ns_channel  # noqa: PLC0415

    held = [r for r in rows if r.get("path") == path]
    active = [r for r in held if (r.get("status") or "active") == "active"]
    if len(active) > 1:
        return None, f"namespace {path} is held by more than one active registration; reconcile the ledger first"
    if not active:
        if held:
            return None, f"namespace {path} is {held[0].get('status') or 'retired'}; it can no longer be granted"
        return None, f"namespace {path} is not registered under this custodian; create it first"
    reg = active[0]
    if not _ns_channel(reg.get("channel_id")) or not reg.get("book_uuid"):
        return None, f"namespace {path}'s registration names no channel or book"
    return reg, None


def _check_namespaces(ctx: Any, stack: Any, deployment: dict, namespaces: list, *, inventory_book_uuid: Any,
                      inventory_channel: Any, refuse_archived: bool = False) -> tuple[list, Optional[str]]:
    """`(the grants resolved to `{path, seat, channel, book_uuid}`, None)`, or `([], refusal)` when a path is not
    an ACTIVE registered namespace, or its book may not be granted, or this hand holds no key for it. An ARCHIVED one is
    still `status: active` in the ledger (its `lifecycle` says archived): `refuse_archived` refuses it too."""
    if not namespaces:
        return [], None
    from .reads import _ns_channel  # noqa: PLC0415

    rows, err = _namespace_registrations(ctx, inventory_book_uuid=inventory_book_uuid,
                                         inventory_channel=inventory_channel)
    if err:
        return [], err
    out = []
    for n in namespaces:
        reg, why = _active_namespace(rows, n["path"])
        if why:
            return [], why
        if refuse_archived:
            from physical.archive_lifecycle import ARCHIVED, lifecycle_of  # noqa: PLC0415
            if lifecycle_of(reg) == ARCHIVED:
                return [], f"namespace {n['path']} is archived; nobody new is given access to it"
        entry = {"path": n["path"], "seat": n["seat"], "channel": _ns_channel(reg["channel_id"]),
                 "book_uuid": str(reg["book_uuid"])}
        if n.get("ends_at"):                    # 1.4.0: carried into the record; refused here if it can never hold
            entry["ends_at"] = n["ends_at"]
            from .seat_terms import invite_term_refusal  # noqa: PLC0415
            why = invite_term_refusal(ctx, deployment, address=None, path=n["path"], channel=entry["channel"],
                                      ends_at=n["ends_at"])
            if why:
                return [], f"namespace {n['path']}: {why}"
        why = namespace_refusal(stack, deployment, n["path"], entry["channel"])
        if why:
            return [], why
        why = _check_books(stack, deployment, [entry])
        if why:
            return [], f"namespace {n['path']}: {why}"
        out.append(entry)
    return out, None


def _open_people(stack: Any, deployment: dict, *, db: Any = None) -> Any:
    """The deployment's IDENTITY directory, for reads (no signer), over `db` when the caller has the directory book open.
    Raises naming why there is none."""
    from content import directory_identity as di  # noqa: PLC0415

    directory, model = sr.directory_model(deployment)
    if model != "identity":
        raise ValueError("attach_handle needs the archive's identity directory (directory_model \"identity\")")
    db = _open_loaded(stack, directory["uuid"], int(directory["channel"])) if db is None else db
    return di.IdentityDirectory(di.databook_transport(db, signer=None), key=db.key,
                                genesis=deployment["genesis"], deployment=deployment["deployment_name"])


def _check_machine_of(stack: Any, deployment: dict, handle: Optional[str], *, db: Any = None) -> Optional[str]:
    """None when a machine invite may add a machine to the person `handle` names (or names none), else the refusal:
    the directory must know them, and they must be active. Whether a machine of theirs confirms the joiner is the
    seat's check (`machine_confirm`), made when someone arrives."""
    if not handle:
        return None
    try:
        identity = _open_people(stack, deployment, db=db).identity(handle)
    except Exception as exc:  # noqa: BLE001 — cannot check → refuse (fail closed)
        return str(exc) if isinstance(exc, ValueError) else \
            f"the directory could not be read to check machine_of ({type(exc).__name__})"
    if identity is None:
        return f"machine_of {handle} names no one in the directory"
    if identity.get("status", "active") != "active":
        return f"the person {handle} is {identity.get('status')} in the directory; no machine is added to them"
    # Nobody could admit the new machine if the person has no interactive workstation (docs/design/admit-this-address.md
    # §6.1): refuse at creation, not after the link is out. A person with no active address at all is a new-person or
    # recovery invite (`attach_handle`); one with only a headless or unticked machine needs the custodian to tick one.
    try:
        from content import machine_seat  # noqa: PLC0415

        from .machines import read_directory  # noqa: PLC0415
        addresses = [a["address"] for a in identity.get("addresses") or () if isinstance(a, dict)
                     and a.get("status") == "active" and isinstance(a.get("address"), str)]
        if not machine_seat.interactive_addresses(read_directory(stack, deployment, addresses, db=db), handle):
            if not addresses:
                return (f"the person {handle} has no active address; a machine of theirs cannot be admitted. Use a "
                        f"new-person or recovery invite for them (attach_handle) instead")
            return (f"the person {handle} has no interactive machine to admit a new one: open one of their machines in "
                    f"the console (Machines) and choose \"Mark as a workstation\" first, if a person sits at it (a "
                    f"headless or unticked machine cannot admit)")
    except Exception as exc:  # noqa: BLE001 — cannot check → refuse (fail closed)
        return f"the directory could not be read to check the person's machines ({type(exc).__name__})"
    return None


def machine_of_refusal(stack: Any, deployment: dict, invite: dict, joiner: str, confirmation: Any,
                       verify: Any, now: Optional[str] = None) -> Optional[str]:
    """The confirmation check (`content.machine_confirm.confirmation_refusal`) against the directory as it stands
    now: None for an invite with no `machine_of`. A REQUESTED machine invite (1.3.0) is also held until its cool-off
    has passed and while its creator is no longer directly seated (`machine_invites.seat_hold_refusal`). With no
    `confirmation` given, the one `confirm_machine` stored on the invite is checked. FAILS CLOSED on an unreadable
    directory."""
    if not invite.get("machine_of"):
        return None
    from content.machine_confirm import confirmation_refusal  # noqa: PLC0415

    from .machine_invites import seat_hold_refusal  # noqa: PLC0415
    from .machines import read_directory  # noqa: PLC0415
    held = seat_hold_refusal(stack, invite, now or _now_iso())
    if held:
        return held
    confirmation = confirmation or invite.get("confirmation")
    raw = _raw(stack)
    try:
        identity = _open_people(raw, deployment).identity(invite["machine_of"])
        conf = confirmation if isinstance(confirmation, dict) else None
        records = read_directory(raw, deployment, [joiner] + ([conf.get("confirmer")] if conf else []))
    except Exception as exc:  # noqa: BLE001
        return f"the directory could not be read to check the machine confirmation ({type(exc).__name__}); refusing"
    from .machine_invites import pending_cancel_refusal  # noqa: PLC0415
    cancelled = pending_cancel_refusal(
        stack, invite, request_book=deployment.get("custodian_request_book"),
        request_channel=deployment.get("custodian_request_channel"),
        ch1_channel=deployment.get("custodian_principal_channel"),
        person_addresses=[a["address"] for a in (identity or {}).get("addresses") or ()
                          if isinstance(a, dict) and a.get("status") == "active"])
    if cancelled:
        return cancelled
    return confirmation_refusal(confirmation, invite=invite, joiner=joiner, identity=identity, records=records,
                                verify=verify)


def _check_attach(stack: Any, deployment: dict, handle: Optional[str], *, db: Any = None) -> Optional[str]:
    """None when the invite may bind its joiner to the person `handle` names (or names none), else the refusal."""
    if not handle:
        return None
    from content import invites as iv  # noqa: PLC0415

    try:
        people = _open_people(stack, deployment, db=db)
        identity = people.identity(handle)
    except Exception as exc:  # noqa: BLE001 — cannot check → refuse (fail closed)
        return str(exc) if isinstance(exc, ValueError) else \
            f"the directory could not be read to check attach_handle ({type(exc).__name__})"
    return iv.attach_refusal(identity, handle)


# ---- the custodian's tools --------------------------------------------------------------------------

@tool("create_invite")
def create_invite(ctx: Any, *, deployment: dict, invite_id: str, invited_by: str, expires_at: str,
                  first_name: Optional[str] = None, last_name: Optional[str] = None, email: Optional[str] = None,
                  projects: Optional[list] = None, books: Optional[list] = None,
                  namespaces: Optional[list] = None, attach_handle: Optional[str] = None,
                  kind: Optional[str] = None, machine_of: Optional[str] = None,
                  machine_kind: Optional[str] = None,
                  inventory_book_uuid: Optional[str] = None, inventory_channel: Any = None,
                  dry_run: bool = False, now: Optional[str] = None) -> dict:
    """Record a pre-approved invite (1.2.0) for the intake link `invite_id` (its `jti`): what the seat will create
    and the projects (`[{project_id, role}]`), books (`[{book_uuid, channel, access: read|write}]`) and namespaces
    (`[{path, seat: actant|listener}]`, O17) it will grant. NO NAME is needed (the person is the record Add person
    made); the old `first_name`, `last_name` and `email` are still accepted, all optional. Every project must be
    registered, every book grantable with its key held, and every namespace an ACTIVE registration in the ledger
    whose book this hand holds the key to, or NOTHING is filed (routed, naming what is wrong). `attach_handle`
    (optional) names the directory person the joiner is (one `directory_add_person` made): the directory must know
    them, active and with no active address yet, or nothing is filed. `kind: "machine"` with `machine_of` (a
    handle) is an invite for one more machine of that ACTIVE person, with `machine_kind` `unclassified` (the
    default), `cloud_vm` or `cloud_run` (never `workstation`) and namespace grants only; its seat refuses without a
    confirmation of the joining address. `expires_at` is at most 30 days on (the link's own ceiling). Re-filing an
    OPEN invite replaces it (an edit); a used or revoked one is refused.

    `dry_run=True` runs every check above and writes NOTHING: it answers `status: "planned"` with the path the
    invite would be filed at, whether it would replace an open one, the custodian's view (`invite`) and the
    invite as its joiner would see it (`joiner_preview`).
    The caller must not log these params: they carry a person's name and email."""
    from content import invites as iv  # noqa: PLC0415

    now = now or _now_iso()
    stack = ctx.stack
    if type(dry_run) is not bool:
        return _routed("dry_run must be true or false; nothing was filed")
    try:
        doc = iv.build_invite(invite_id, genesis=deployment["genesis"],
                              deployment=deployment["deployment_name"], first_name=first_name,
                              last_name=last_name, email=email, invited_by=invited_by, invited_at=now,
                              expires_at=expires_at, projects=projects or (), books=books or (),
                              namespaces=namespaces or (), attach_handle=attach_handle, kind=kind,
                              machine_of=machine_of, machine_kind=machine_kind)
        d_book, d_ch = _directory_coords(deployment)
    except (ValueError, KeyError) as exc:
        return _routed(str(exc) if isinstance(exc, ValueError) else f"deployment is missing {exc}")
    refusal = (_check_projects_exist(ctx, _raw(stack), doc["grants"]["projects"],
                                     inventory_book_uuid=inventory_book_uuid, inventory_channel=inventory_channel)
               or _check_books(stack, deployment, doc["grants"]["books"]))
    if not refusal and doc["grants"].get("namespaces"):
        resolved, refusal = _check_namespaces(ctx, stack, deployment, doc["grants"]["namespaces"],
                                              inventory_book_uuid=inventory_book_uuid,
                                              inventory_channel=inventory_channel)
        if not refusal:
            doc["grants"]["namespaces"] = resolved
    if refusal:
        return _routed(refusal + "; nothing was filed")
    try:
        db, root = _open_settled(stack, d_book, d_ch)
    except ConcurrentChange:
        return _routed("the directory kept changing while this was being filed; nothing was filed; try again")
    except Exception as exc:  # noqa: BLE001 — cannot check the person → refuse (fail closed)
        return _routed(f"the directory could not be read ({type(exc).__name__}); nothing was filed")
    # the PERSON is checked on the very read the invite is saved on: a revocation before it is seen here, and one after
    # it makes the pinned save fail
    refusal = (_check_attach(stack, deployment, doc.get("attach_handle"), db=db)
               or _check_machine_of(stack, deployment, doc.get("machine_of"), db=db))
    if refusal:
        return _routed(refusal + "; nothing was filed")
    existing = _load_invite(db, invite_id)
    if existing is None and _damaged_address_invite(db, invite_id):
        return _routed(f"the record of invite {invite_id} is damaged, so nothing says whom it is for; nobody can join through it: "
                       "make a new link; nothing was filed")
    if (existing or {}).get("for_address"):
        return _routed(f"invite {invite_id} is for one address, and filing it again would open it to anyone with the link; "
                       "revoke it and ask for a new one; nothing was filed")
    if existing is not None and existing.get("state") != "open":
        return _routed(f"invite {invite_id} is already {existing['state']}; mint a new link; nothing was filed")
    if existing is not None:
        doc["invited_at"] = existing["invited_at"]
    if dry_run:
        return {"tool": "create_invite", "status": "planned", "path": iv.invite_path(invite_id),
                "replaced": existing is not None, "invite": iv.public_view(doc, now),
                "joiner_preview": iv.joiner_preview(doc, now)}
    try:
        path = _file_invite(db, doc, signer=ctx.signer, now=now, root=root)
    except ConcurrentChange:
        return _routed("the directory kept changing while this was being filed; nothing was filed; try again")
    return {"tool": "create_invite", "status": "done", "path": path, "replaced": existing is not None,
            "invite": iv.public_view(doc, now), "joiner_preview": iv.joiner_preview(doc, now)}


@tool("invite_preview")
def invite_preview(ctx: Any, *, deployment: dict, invite_id: str, now: Optional[str] = None) -> dict:
    """What the invite `invite_id` brings, as its JOINER may see it before they deposit (A1): each project with
    its role, each book's label, channel and access, each namespace's path and seat. Never the person it binds
    (`attach_handle`): that is the custodian's, and `list_invites` shows it. Read from the invite entry `create_invite` filed in the
    directory book. `preview` is None when the invite is used, revoked, expired or not there: it brings nothing.
    Nothing else from the directory (no name, email, inviter or uuid) is ever in the answer. The custodian's side
    publishes it to the intake (`PUT /invites/{deployment}/{invite_id}/preview`), where the joiner's room asks."""
    from content import invites as iv  # noqa: PLC0415

    now = now or _now_iso()
    try:
        iv.invite_path(str(invite_id))
        d_book, d_ch = _directory_coords(deployment)
    except ValueError as exc:
        return _routed(str(exc))
    doc = _load_invite(_open_loaded(ctx.stack, d_book, d_ch), str(invite_id))
    return {"tool": "invite_preview", "status": "done", "invite_id": invite_id,
            "preview": iv.joiner_preview(doc, now) if doc is not None else None}


@tool("list_invites")
def list_invites(ctx: Any, *, deployment: dict, now: Optional[str] = None) -> dict:
    """Every invite in the directory, newest first, with its status (open / used / revoked / expired)."""
    from content import invites as iv  # noqa: PLC0415

    now = now or _now_iso()
    try:
        d_book, d_ch = _directory_coords(deployment)
    except ValueError as exc:
        return _routed(str(exc))
    db = _open_loaded(ctx.stack, d_book, d_ch)
    out = []
    for path in sorted(db.leaf_map()):
        if not (path.startswith(iv.INVITES_FOLDER + "/") and path.endswith(".yobj")):
            continue
        invite_id = path.rsplit("/", 1)[-1][: -len(".yobj")]
        try:
            doc = iv.read_invite(db.retrieve(path), invite_id=invite_id)
        except Exception:  # noqa: BLE001 — one unreadable leaf must not hide the rest
            doc = None
        if doc is not None:
            out.append(iv.public_view(doc, now))
    out.sort(key=lambda v: v.get("invited_at") or "", reverse=True)
    return {"tool": "list_invites", "status": "done", "invites": out}


@tool("revoke_invite")
def revoke_invite(ctx: Any, *, deployment: dict, invite_id: str, revoked_by: str,
                  now: Optional[str] = None) -> dict:
    """Close an open invite: a join through its link is still a join, but it brings no grants and the
    approval card says the invite was revoked. A seat already under way re-reads the invite before it grants,
    so a revoke made during it wins. A used invite cannot be revoked (revoke the access instead)."""
    from content import invites as iv  # noqa: PLC0415

    now = now or _now_iso()
    try:
        d_book, d_ch = _directory_coords(deployment)
        db, root = _open_settled(ctx.stack, d_book, d_ch)
        doc = _load_invite(db, invite_id)
        if doc is None:
            return _routed(f"no invite {invite_id} in the directory")
        if doc.get("state") == "revoked":
            return {"tool": "revoke_invite", "status": "done", "already": True, "invite": iv.public_view(doc, now)}
        doc = iv.mark_revoked(doc, by=revoked_by, now=now)
        _file_invite(db, doc, signer=ctx.signer, now=now, root=root)
    except ConcurrentChange:
        return _routed("the directory kept changing while this was being filed; the invite was NOT revoked; try again")
    except ValueError as exc:
        return _routed(str(exc))
    return {"tool": "revoke_invite", "status": "done", "invite": iv.public_view(doc, now)}


# ---- the seat's half ---------------------------------------------------------------------------------

def _usable(doc: dict, *, joiner: Optional[str], now: str) -> Optional[str]:
    """None when `doc` may be applied to `joiner` now, else why not. An OPEN, unexpired invite may; so may one
    already USED BY THIS JOINER (a re-run of their own seat: the grants are idempotent and the keys must be
    sealed again into the Packet 2 that is being re-built)."""
    from content import invites as iv  # noqa: PLC0415

    why = iv.address_refusal(doc, joiner)
    if why:
        return why
    status = iv.status_of(doc, now)
    if status == "open":
        return None
    if status == "used" and joiner and doc.get("address") == joiner:
        return None
    if status == "used":
        return f"invite {doc['invite_id']} was already used by another arrival; this join brings no grants"
    return f"invite {doc['invite_id']} is {status}; this join brings no pre-approved grants"


def read_invite_for(stack: Any, params: dict, *, now: str, joiner: Optional[str] = None) -> tuple:
    """`(invite | None, note | None)` for this join: the invite its `invite_id` names when it may be applied
    (open, or already used by this same joiner), else a note saying why there is none to apply. A deposit the
    intake says was NOT the link's first use (`params.invite_first_use is False`) brings no grants: a forwarded
    or shared link seats whoever arrives, but the grants were decided for the person invited. A note starting with
    `ADDRESS_BOUND` or `UNREADABLE` stops the seat (`seat_records.plan_seat`): an invite that cannot be read may be for
    another address. READS only. Never raises."""
    invite_id = params.get("invite_id")
    if not invite_id:
        return None, None
    try:
        d_book, d_ch = _directory_coords(params["deployment"])
    except Exception:  # noqa: BLE001
        return None, None              # no directory: invites cannot exist here; the prefill lane still runs
    try:
        db = _open_loaded(stack, d_book, d_ch)
        doc = _load_invite(db, str(invite_id))
        damaged = doc is None and _damaged_address_invite(db, str(invite_id))
    except Exception as exc:  # noqa: BLE001
        return None, f"{UNREADABLE} ({type(exc).__name__}); no pre-approved grants were applied"
    if damaged:
        return None, (f"{ADDRESS_BOUND}: the record of invite {invite_id} is damaged, so nothing says which; decline this "
                      f"join and have them ask for a new invite")
    if doc is None:
        return None, None
    why = _usable(doc, joiner=joiner, now=now)
    if why:
        return None, f"{ADDRESS_BOUND}: {why}" if doc.get("for_address") else why
    if doc.get("for_address"):       # the address says who it is for, so which deposit came first does not matter
        return doc, None
    if params.get("invite_first_use") is False and doc.get("state") == "open":
        return None, (f"this deposit was not the first through invite {invite_id}'s link (it was forwarded or "
                      "used twice); it brings no pre-approved grants — approve it as a plain join, or have the "
                      "invited person use a fresh link")
    return doc, None


def joiner_refused_now(stack: Any, deployment: dict, joiner: str, *, db: Any = None,
                       binds_to: Optional[str] = None) -> Optional[str]:
    """Why `joiner` may be given nothing right now, or None. Read from the identity directory (`db` when the caller has it
    open) at step 6e, minutes after the seat was planned: an address it lists as anything but `pending` or `active`
    (revoked, rotated), or whose person is not active, is refused, and so is one whose record names nobody (damaged: it may
    be a revoked one). One it does not list is NOT refused here: the directory step may only have been deferred
    (a book that moved, an RPC fault), and on mnem.com a seat cannot be run again to pick the grants up. When that step
    was adding the address to a person already here (`binds_to`), it is THEIR status that counts. A directory that cannot
    be read refuses. Never raises."""
    from content import directory_identity as di  # noqa: PLC0415

    try:
        if db is None:
            db = _open_loaded(stack, *_directory_coords(deployment))
        people = _open_people(stack, deployment, db=db)
        who = people.resolve(joiner)
        if who is None and db.has_path(di.address_path(joiner)):
            return "the directory's record of this address cannot be read"
        person = who["identity"] if who else people.identity(binds_to) if binds_to else None
    except Exception as exc:  # noqa: BLE001
        return f"{DIRECTORY_UNREAD} to check this address is not revoked ({type(exc).__name__})"
    if who is None and binds_to is None:
        return None
    if who is not None and who["status"] not in ("pending", "active"):
        return f"this address is {who['status']} in the directory"
    if person is None:
        return f"the person {binds_to} this address was being added to is not in the directory"
    status = person.get("status", "active")
    return None if status == "active" else (f"the person this address {'belongs' if who else 'was being added'} to is "
                                            f"{status} in the directory")


def confirm_invite_at_seat(stack: Any, *, deployment: dict, invite_id: str, joiner: str, approved: list,
                           now: str, approved_attach: Optional[str] = None,
                           approved_machine_of: Optional[str] = None,
                           approved_for_address: Optional[str] = None, binds_to: Optional[str] = None) -> tuple:
    """`(fresh invite | None, note | None)` read again at step 6e, minutes after the seat began: still
    usable for this joiner, and still granting EXACTLY what the custodian approved (`approved` = the preview's
    `grants_summary`, `approved_attach` = the person it bound). A revoke, an edit, an expiry, or another
    arrival's seat in between → None with the reason, and nothing is granted. So does a joiner whose address or person
    was revoked meanwhile (`joiner_refused_now`, from the same read), whatever the invite names. `binds_to`: the person
    the directory step was adding this address to, when that did not land. Never raises."""
    from content import invites as iv  # noqa: PLC0415

    try:
        d_book, d_ch = _directory_coords(deployment)
        db = _open_loaded(stack, d_book, d_ch)
        doc = _load_invite(db, invite_id)
        asker_why = None
        if doc is not None and doc.get("for_address") and doc.get("state") == "open":
            from .address_invites import asker_refusal  # noqa: PLC0415 — it imports this module
            from .machine_invites import _active_addresses, pending_cancel_refusal  # noqa: PLC0415
            who, asker_why = asker_refusal(_open_people(stack, deployment, db=db), doc["invited_by"])
            asker_why = asker_why or pending_cancel_refusal(
                stack, doc, request_book=deployment.get("custodian_request_book"),
                request_channel=deployment.get("custodian_request_channel"),
                ch1_channel=deployment.get("custodian_principal_channel"),
                person_addresses=_active_addresses(who["identity"]))
        barred = (joiner_refused_now(stack, deployment, joiner, db=db, binds_to=binds_to)
                  if sr.directory_model(deployment)[1] == "identity" else None)
    except Exception as exc:  # noqa: BLE001
        return None, f"{UNREADABLE} again at seat time ({type(exc).__name__}); nothing was granted"
    if barred:
        said = barred if barred.startswith(DIRECTORY_UNREAD) else f"{BARRED}: {barred}"
        return None, f"{said}; nothing was granted"
    if doc is None:
        return None, f"invite {invite_id} is gone from the directory; nothing was granted"
    why = _usable(doc, joiner=joiner, now=now)
    if why:
        return None, why + " (it changed while the seat ran); nothing was granted"
    if asker_why:
        return None, f"{asker_why} (it changed while the seat ran); nothing was granted"
    if (iv.grants_summary(doc) != approved or doc.get("attach_handle") != approved_attach
            or doc.get("machine_of") != approved_machine_of or doc.get("for_address") != approved_for_address):
        return None, (f"invite {invite_id} was edited after it was approved; nothing was granted — preview the "
                      "invite again and grant what it says now")
    return doc, None


class _SeatOnlyStack:
    """The raw stack, except `grant_on_book` only SEATS. A joiner at seat time has no `PrincipalChannelOf`
    yet (they bind it themselves from Packet 2's first acts), and `Stack.grant_on_book` provisions a principal
    for an address without one — which would give the joiner a SECOND principal book. Here the principal
    book was just provisioned by the seat, so the grant must never provision; it adds the ACL seats only."""

    def __init__(self, raw: Any):
        self._raw = raw

    def __getattr__(self, name: str) -> Any:
        return getattr(self._raw, name)

    @property
    def raw(self) -> "_SeatOnlyStack":
        return self

    def grant_on_book(self, content_channel_id: int, addr: str, *, tier: str, content_signer: Any,
                      **_ignored: Any) -> None:
        seat_only(self._raw.mnembook, int(content_channel_id), addr, tier, content_signer)
        return None


def seat_only(mb: Any, channel_id: int, addr: str, tier: str, signer: Any) -> None:
    """reader → listener; writer → actant + listener. Idempotent per set. Never provisions."""
    if tier not in ("reader", "writer"):
        raise ValueError(f"tier must be reader or writer, got {tier!r}")
    if tier == "writer" and addr not in mb.channel_actants(channel_id):
        mb.add_actant(channel_id, addr, signer=signer)
    if not mb.is_listener(channel_id, addr):
        mb.add_listener(channel_id, addr, signer=signer)


def _book_signer(ctx: Any, mb: Any, channel_id: int) -> Any:
    """The channel's configurator key, as `grant_book` resolves it — refusing (raising) when the configurator
    cannot be read or is a key this hand does not hold, rather than signing with the custodian on doubt."""
    from .governance import _channel_configurator  # noqa: PLC0415

    conf = _channel_configurator(mb, channel_id)
    ours = getattr(ctx.signer, "ss58_address", None)
    if not conf:
        raise PermissionError(f"channel {channel_id}'s configurator could not be read")
    if conf == ours:
        return ctx.signer
    held = ctx.signer_for(conf) if hasattr(ctx, "signer_for") else None
    if held is None:
        raise PermissionError(f"channel {channel_id} is configured by {conf}, a key this hand does not hold")
    return held


def apply_invite_grants(ctx: Any, *, invite: dict, joiner: str, custodian: str, enc_key: str,
                        principal_book: str, principal_channel: int, principal_key: Any, now: str,
                        recipient: Optional[dict] = None,
                        deployment: Optional[dict] = None, inventory_book_uuid: Optional[str] = None,
                        inventory_channel: Any = None, confirmation: Any = None, verify: Any = None,
                        headless_actant: bool = False, listener_only: bool = False,
                        deliver: Optional[Callable[[str, str], bool]] = None,
                        before_seat: Optional[Callable[[], None]] = None) -> dict:
    """Apply every grant of an invite to a joiner whose principal book now exists. Returns
    `{applied: [...], keyring: [...]}`: one `applied` row per grant (`granted` / `seated_no_key` / `failed`;
    `reason` is fixed wording the JOINER may see, `detail` is the custodian's), and the sealed key entries for
    every book the joiner was seated on, for Packet 2. Books are re-checked here (`book_refusal`) before any
    seat. A namespace is re-read from the ledger (still ACTIVE, still on the channel and book the invite was
    filed with) and its book re-checked before the joiner is seated on its channel; its book's key is sealed like
    a book grant's. Re-run for the same joiner, every seat is idempotent and every key is sealed again.

    A `machine_of` invite is checked AGAIN here (`machine_of_refusal`: a valid `confirmation` naming `joiner`, with
    `verify`), before any grant: without one every grant is `failed` and nothing is seated. `headless_actant` is the
    custodian's by-hand approval of a headless machine as a namespace actant (Q10), already in the approved digest.
    `listener_only` is the narrow listener rule's seat (§10 row G, `seat_records.listener_only_refusal`): every
    namespace is seated at LISTENER whatever the invite names, and anything else the invite grants (a project, a book)
    is `failed`, never applied; it never goes with `headless_actant`.
    `recipient` is the joiner's VERIFIED record (the seat's principal from Packet 1): every key is sealed by it (build
    plan N3b, `onboarding.seal_book_key_entry`), v2 to a PQ-native joiner and never v1 (a refusal is a `failed` row).
    Without it the keys are sealed v1 to `enc_key` [transition].
    `deliver(book_uuid, joiner) -> bool` is for an address ALREADY in the archive (`address_invites`): each key is filed in
    its own book, sealed to the encryption key on record there, and `keyring` stays empty. `before_seat()` is then asked before
    each namespace seat, and what it raises stops that one.
    NEVER raises — a grant that fails is reported, and the seat stands."""
    from content import invites as iv  # noqa: PLC0415

    from .governance import join_project as join_project_tool  # noqa: PLC0415

    keys = ctx.stack                               # the stack that holds the custodian's keyring
    raw = _raw(keys)
    seat_stack = _SeatOnlyStack(raw)
    if dataclasses.is_dataclass(ctx):
        jctx = dataclasses.replace(ctx, stack=seat_stack)
    else:                                          # a plain test double: a copy, never the caller's ctx
        jctx = copy.copy(ctx)
        jctx.stack = seat_stack
    dep = deployment or {}
    applied: list = []
    keyring: list = []
    sealed: set = set()

    def _seal(book_uuid: str, channel: int, label: str) -> Optional[str]:
        """None when sealed (or already), else the custodian-side detail."""
        if book_uuid in sealed:
            return None
        why = book_refusal(keys, dep, book_uuid, channel) if dep else None
        if why:
            return why
        try:
            if deliver is not None:
                if not deliver(book_uuid, joiner):
                    return "the key could not be delivered into their own book"
                sealed.add(book_uuid)
                return None
            keyring.append(seal_book_key_entry(book_uuid, channel, enc_key, keys.key_for(book_uuid),
                                               book_label=label, recipient=recipient))
            sealed.add(book_uuid)
            return None
        except Exception as exc:  # noqa: BLE001
            return f"the key could not be sealed ({type(exc).__name__})"

    grants = invite.get("grants") or {}
    lo_why = None
    if listener_only is not False:
        if listener_only is not True:
            lo_why = "listener_only is true or false"
        elif headless_actant:
            lo_why = "a listener-only seat never seats a headless actant"
        elif not invite.get("machine_of"):
            lo_why = "a listener-only seat is only for a machine invite"
    if lo_why:
        return {"applied": [{"kind": "invite", "outcome": "failed", "reason": "the invite was not applied",
                             "detail": lo_why}], "keyring": []}
    if listener_only and (grants.get("projects") or grants.get("books")):
        failed = [{"kind": k, "outcome": "failed", "reason": "the invite was not applied",
                   "detail": "a listener-only seat grants namespaces only"} for k in ("project", "book")
                  if grants.get(k + "s")]
        return {"applied": failed, "keyring": []}
    why = iv.address_refusal(invite, joiner)
    if why:                                     # the last check before any grant: never another address's invite
        return {"applied": [{"kind": "namespace", "path": n["path"], "seat": n["seat"], "outcome": "failed",
                             "reason": _JOINER_REASON["namespace"], "detail": why}
                            for n in grants.get("namespaces") or ()], "keyring": []}
    if invite.get("machine_of"):
        why = (machine_of_refusal(keys, dep, invite, joiner, confirmation, verify, now) if dep else
               "the seat passed no deployment to check the machine confirmation against")
        if why:
            failed = [{"kind": "namespace", "path": n["path"], "seat": n["seat"], "outcome": "failed",
                       "reason": _JOINER_REASON["namespace"], "detail": why} for n in grants.get("namespaces") or ()]
            return {"applied": failed or [{"kind": "invite", "outcome": "failed",
                                           "reason": "the invite was not applied", "detail": why}],
                    "keyring": []}
    def _kept(row: dict, why: str, book_uuid: str, channel: int, label: str) -> None:
        """A seat the custodian changed after the invite stays as it is (no seat call, no term). The joiner holds a
        seat, so the book key is still sealed into this Packet 2."""
        sealed_why = _seal(book_uuid, channel, label)
        row.update(outcome="granted" if sealed_why is None else "seated_no_key", status="kept", reason=why)
        if sealed_why:
            row.update(reason=_JOINER_REASON["key"], detail=sealed_why)

    for p in grants.get("projects") or ():
        row: dict = {"kind": "project", "project_id": p["project_id"], "role": p["role"]}
        try:
            res = join_project_tool(jctx, operator=joiner, custodian=custodian,
                                    operator_principal_book=principal_book,
                                    operator_principal_channel=int(principal_channel),
                                    inventory_book_uuid=inventory_book_uuid, inventory_channel=inventory_channel,
                                    project_id=p["project_id"], project_uuid=p.get("project_uuid"),
                                    role=p["role"], operator_book_key=principal_key, committed_at=now)
        except Exception as exc:  # noqa: BLE001
            res = {"status": "routed", "reason": f"{type(exc).__name__}: {str(exc)[:160]}"}
        if not isinstance(res, dict) or res.get("status") == "routed":
            row.update(outcome="failed", reason=_JOINER_REASON["project"],
                       detail=(res.get("reason") if isinstance(res, dict) else None) or "no result")
            applied.append(row)
            continue
        books, missing = [], []
        for g in ((res.get("assignment") or {}).get("grants") or ()):
            why = _seal(str(g["book_uuid"]), int(g["channel_id"]), f"{p['project_id']} {g['purpose']} book")
            books.append({"purpose": g["purpose"], "book_uuid": g["book_uuid"], "channel": g["channel_id"],
                          "tier": g["tier"], "key": why is None})
            if why:
                missing.append(why)
        row.update(outcome="seated_no_key" if missing else "granted", books=books)
        if missing:
            row.update(reason=_JOINER_REASON["key"], detail="; ".join(missing)[:300])
        applied.append(row)

    mb = raw.mnembook
    # A RE-RUN OF A USED INVITE is a retry, not a new grant (see the namespaces below): a seat this invite already gave
    # the joiner (a namespace, or a book) that is not held NOW, at the tier the invite gave, is refused, never re-made.
    # A row that failed or was never applied is a half-applied join, and its retry still completes.
    used_rows = [r for r in (invite.get("applied") or ()) if isinstance(r, dict)
                 and r.get("outcome") in ("granted", "seated_no_key")] if invite.get("state") == "used" else []
    seated_before = {r.get("path") for r in used_rows if r.get("kind") == "namespace"}
    books_before = {(str(r.get("book_uuid")), r.get("channel")) for r in used_rows if r.get("kind") == "book"}
    for b in grants.get("books") or ():
        tier = iv.ACCESS_TIER[b["access"]]
        row = {"kind": "book", "book_uuid": b["book_uuid"], "channel": int(b["channel"]), "access": b["access"]}
        try:
            if (str(b["book_uuid"]), int(b["channel"])) in books_before:
                _rerun_guard(ctx, joiner, int(b["channel"]), "actant" if b["access"] == "write" else "listener")
            why = book_refusal(keys, dep, b["book_uuid"], int(b["channel"])) if dep else \
                "the seat passed no deployment to check the book against"
            if why:
                raise PermissionError(why)
            why = agent_refusal(keys, dep, joiner, tier, int(b["channel"]), namespace=False)
            if why:
                raise PermissionError(why)
            seat_only(mb, int(b["channel"]), joiner, tier, _book_signer(ctx, mb, int(b["channel"])))
        except _SeatRefused as exc:
            row.update(outcome="failed", status="refused", reason=str(exc), detail=str(exc))
            applied.append(row)
            continue
        except _SeatKept as exc:
            _kept(row, str(exc), b["book_uuid"], int(b["channel"]), b.get("label") or f"book on channel {b['channel']}")
            applied.append(row)
            continue
        except Exception as exc:  # noqa: BLE001
            row.update(outcome="failed", reason=_JOINER_REASON["book"],
                       detail=f"{type(exc).__name__}: {str(exc)[:200]}")
            applied.append(row)
            continue
        why = _seal(b["book_uuid"], int(b["channel"]), b.get("label") or f"book on channel {b['channel']}")
        row["outcome"] = "granted" if why is None else "seated_no_key"
        if why:
            row.update(reason=_JOINER_REASON["key"], detail=why)
        applied.append(row)

    ns_grants = list(grants.get("namespaces") or ())
    rows_now, ns_err = (_namespace_registrations(ctx, inventory_book_uuid=inventory_book_uuid,
                                                 inventory_channel=inventory_channel) if ns_grants else ([], None))
    for n in ns_grants:
        seat = "listener" if listener_only else n["seat"]          # the narrow rule never seats an actant
        tier = iv.SEAT_TIER[seat]
        row = {"kind": "namespace", "path": n["path"], "seat": seat}
        try:
            if ns_err:
                raise PermissionError(ns_err)
            reg, why = _active_namespace(rows_now, n["path"])
            if why:
                raise PermissionError(why)
            channel, book = int(reg["channel_id"]), str(reg["book_uuid"])
            if (n.get("channel"), n.get("book_uuid")) != (channel, book):
                raise PermissionError(f"namespace {n['path']} is on ch{channel} now, not the ch{n.get('channel')} "
                                      "the invite was filed with")
            row["channel"] = channel
            if n["path"] in seated_before:
                _rerun_guard(ctx, joiner, channel, seat)
            why = (book_refusal(keys, dep, book, channel) or namespace_refusal(keys, dep, n["path"], channel)) \
                if dep else "the seat passed no deployment to check the namespace's book against"
            if why:
                raise PermissionError(why)
            if n.get("ends_at"):                # a seat that cannot end as granted is not made
                from .seat_terms import invite_term_refusal  # noqa: PLC0415
                why = invite_term_refusal(ctx, dep, address=joiner, path=n["path"], channel=channel,
                                          ends_at=n["ends_at"], now=now)
                if why:
                    raise PermissionError(f"the invite's end date cannot be kept: {why}")
            from content.machine_seat import headless_actant_by_hand  # noqa: PLC0415
            with headless_actant_by_hand(joiner if headless_actant else None):
                why = agent_refusal(keys, dep, joiner, tier, channel, namespace=True, joining=True)
                if why:
                    raise PermissionError(why)
                if before_seat is not None:
                    before_seat()
                from .seat_terms import close_on_reseat, seat_held  # noqa: PLC0415
                held = seat_held(ctx, joiner, channel) if dep else True
                seat_only(mb, channel, joiner, tier, _book_signer(ctx, mb, channel))
            closed = close_on_reseat(ctx, dep, joiner, channel, held_before=held)   # a seat by hand, none before
            if closed is not None:
                row["term_close"] = closed
        except _SeatRefused as exc:
            row.update(outcome="failed", status="refused", reason=str(exc), detail=str(exc))
            applied.append(row)
            continue
        except _SeatKept as exc:
            _kept(row, str(exc), book, channel, f"namespace {n['path']}")
            applied.append(row)
            continue
        except Exception as exc:  # noqa: BLE001
            row.update(outcome="failed", reason=_JOINER_REASON["namespace"],
                       detail=f"{type(exc).__name__}: {str(exc)[:200]}")
            applied.append(row)
            continue
        if n.get("ends_at"):
            # the seat landed: its end is written now (`set_seat_term`'s own checks and digest), in the invite's
            # name. A failure is reported on the row (`term`), never hidden: the seat stands, without its end.
            from .seat_terms import set_term_for_invite_seat  # noqa: PLC0415
            row["ends_at"] = n["ends_at"]
            row["term"] = set_term_for_invite_seat(
                ctx, deployment=dep, address=joiner, path=n["path"], channel=channel, ends_at=n["ends_at"],
                set_by=str(invite.get("invited_by") or "invite"), set_in=f"invite:{invite.get('invite_id')}",
                inventory_book_uuid=inventory_book_uuid, inventory_channel=inventory_channel)
        why = _seal(book, channel, f"namespace {n['path']}")
        row["outcome"] = "granted" if why is None else "seated_no_key"
        if why:
            row.update(reason=_JOINER_REASON["key"], detail=why)
        if tier == "writer" and (deliver is None or why is None):
            # a seat the custodian makes itself catches the actant up in the same run (namespaces-and-services
            # §4): the services under this namespace, delivered to their principal book. A listener gets none.
            from .deploy import catch_up_services  # noqa: PLC0415 — deploy imports this package's siblings
            # (not written on the row: `applied` rows are the invite record's and Packet 2's own shape)
            catch_up_services(ctx, joiner, channel=channel)
        applied.append(row)
    # a book given back is owed no cleanup command any more (a namespace's seat says so through `close_on_reseat`)
    back = [int(r["channel"]) for r in applied if r["kind"] == "book" and r["outcome"] != "failed"]
    back += [int(b["channel"]) for r in applied if r["kind"] == "project" for b in r.get("books") or ()]
    if back and dep.get("directory_databook"):
        from .key_cleanup import forget_regranted  # noqa: PLC0415
        why = forget_regranted(ctx, address=joiner, channels=back, deployment=dep, now=now)
        if why:
            print(f"[invite_grants] {why}", file=sys.stderr, flush=True)
    return {"applied": applied, "keyring": keyring}


def for_the_joiner(applied: list) -> list:
    """The applied rows as Packet 2 carries them: no custodian-side `detail`."""
    out = []
    for row in applied:
        row = {k: v for k, v in row.items() if k != "detail"}
        if row.get("status") == "kept" and row.get("outcome") == "granted":
            row.pop("reason", None)             # a neutral `kept`: what the custodian did is not the joiner's to read
        if isinstance(row.get("term"), dict):       # the date, and whether it was kept; never the failure's text
            row["term"] = {k: v for k, v in row["term"].items() if k in ("status", "ends_at")}
        if isinstance(row.get("term_close"), dict):  # #1424's close of a stale term: its status, never the term
            row["term_close"] = {k: v for k, v in row["term_close"].items() if k == "status"}
        out.append(row)
    return out


def _row_key(row: Any) -> Optional[tuple]:
    if not isinstance(row, dict):
        return None
    k = row.get("kind")
    if k == "namespace":
        return (k, row.get("path"))
    if k == "book":
        return (k, str(row.get("book_uuid")), row.get("channel"))
    if k == "project":
        return (k, row.get("project_id"))
    return None


def _merge_applied(old: list, new: list) -> list:
    """The invite's `applied` record with what a same-joiner re-run LANDED added: a row that landed (granted,
    seated_no_key) replaces a row of the same grant that did not (failed, or none), and is appended when there was none.
    A refused or failed row never replaces one that landed; the record is otherwise as it was."""
    landed = ("granted", "seated_no_key")
    out = [dict(r) if isinstance(r, dict) else r for r in old]
    index = {_row_key(r): i for i, r in enumerate(out) if _row_key(r) is not None}
    for row in new:
        key = _row_key(row)
        if key is None or row.get("outcome") not in landed:
            continue
        row = {k: v for k, v in row.items() if k != "status"}
        if key in index:
            if out[index[key]].get("outcome") not in landed:
                out[index[key]] = row
        else:
            index[key] = len(out)
            out.append(row)
    return out


def mark_invite_used(stack: Any, *, deployment: dict, invite: dict, joiner: str, handle: Optional[str],
                     applied: list, signer: Any, now: str) -> dict:
    """Write the invite back as `used`, with the joiner's address, their directory handle and what each grant
    came to — from a copy read FRESH under the pinned root, so a concurrent write is never overwritten: if the
    invite is no longer open (revoked, or another seat used it) the record is left as it is and the audit says
    so. A re-run for the same joiner (already used by them) changes nothing. One retry on a concurrent change.
    Returns an audit entry; never raises (the seat and its keys stand either way)."""
    from content import invites as iv  # noqa: PLC0415

    invite_id = invite["invite_id"]
    for attempt in (1, 2):
        try:
            d_book, d_ch = _directory_coords(deployment)
            db, root = _open_settled(stack, d_book, d_ch)
            fresh = _load_invite(db, invite_id)
            if fresh is None:
                return {"step": "invite_used", "skipped": True, "deferred": True,
                        "detail": "the invite is gone from the directory; nothing was marked"}
            if fresh.get("state") == "used" and fresh.get("address") == joiner:
                # a retry that landed more rows is recorded, so a later re-run sees them as applied before
                merged = _merge_applied(fresh.get("applied") or [], applied)
                if merged == list(fresh.get("applied") or []):
                    return {"step": "invite_used", "skipped": True, "detail": "already used by this joiner"}
                path = _file_invite(db, {**fresh, "applied": merged}, signer=signer, now=now, root=root)
                return {"step": "invite_used", "skipped": False, "landed": True, "path": path,
                        "detail": "already used by this joiner; the rows a retry landed were added"}
            if fresh.get("state") != "open":
                return {"step": "invite_used", "skipped": True, "deferred": True,
                        "detail": f"the invite is {fresh.get('state')} now; the record was left as it is"}
            path = _file_invite(db, iv.mark_used(fresh, address=joiner, handle=handle, applied=applied, now=now),
                                signer=signer, now=now, root=root)
            return {"step": "invite_used", "skipped": False, "landed": True, "path": path}
        except ConcurrentChange:
            if attempt == 2:
                break
        except Exception as exc:  # noqa: BLE001
            print(f"[join_accept] invite_used deferred: {type(exc).__name__}", file=sys.stderr, flush=True)
            return {"step": "invite_used", "skipped": True, "deferred": True,
                    "detail": anchor_failure(exc, f"{type(exc).__name__}; the grants landed, the invite still "
                                                  "reads open")}
    return {"step": "invite_used", "skipped": True, "deferred": True,
            "detail": "the directory kept changing under the write; the grants landed, the invite still reads open"}


__all__ = ["create_invite", "list_invites", "revoke_invite", "invite_preview", "read_invite_for", "confirm_invite_at_seat",
           "machine_of_refusal",
           "apply_invite_grants", "joiner_refused_now", "for_the_joiner", "mark_invite_used", "book_refusal", "namespace_refusal",
           "agent_refusal", "seat_only",
           "UNREADABLE"]
