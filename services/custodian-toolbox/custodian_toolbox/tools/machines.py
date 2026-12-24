"""Machines and their agents in the directory, as custodian tools (organization build plan B1, B1c; O16 M1; O17 R1).

  * `register_machine` fulfils B1's request: the person's new machine (its own addresses, O16) and its agents are
    filed in the directory.
  * `add_machine_address` fulfils M1's request: one new address on an existing machine of the person.
  * `retire_machine` retires a lost or replaced machine and every agent on it in the directory, then takes EVERY
    address on that machine (each of the machine's own addresses and each agent's) off every channel through the
    toolbox's `revoke_access` path (read back). The retirement is never refused: a lost machine is a security case.

O16: the person's ROOT address (their recovery words) keys them and approves machines; it is never a machine's
address, so retiring a machine never touches it.

O17 R1 removed the role-based supervision this module used to enforce (role ceilings, their cascade through
`revoke_role` leaves, and the by-hand reconcile): the only access there is is the chain's seats, and supervision
is B1d's seat check (`physical.agent_supervision.seat_refusal`) at seating time.

Accountability stays FLAT: every agent names its person in `responsible`."""
from __future__ import annotations

from typing import Any, Iterable, Optional

from ..registry import tool
from .governance import _now_iso, _settle_leaf, read_live_leaf


class DirectoryUnavailable(Exception):
    """The deployment names no directory book, or it could not be read."""


def directory_book(stack: Any, deployment: Any) -> Any:
    """The deployment's directory Databook (`deployment.directory_databook` {uuid, channel}), opened through the
    stack. A seam: tests swap it for a double."""
    d = deployment.get("directory_databook") if isinstance(deployment, dict) else None
    if not isinstance(d, dict) or not d.get("uuid"):
        raise DirectoryUnavailable("the deployment names no directory book (deployment.directory_databook)")
    from .onboarding import _open_loaded  # noqa: PLC0415 — call-time (cycle)
    try:
        return _open_loaded(stack, str(d["uuid"]), int(d["channel"]))
    except Exception as exc:  # noqa: BLE001
        raise DirectoryUnavailable(f"the directory book could not be opened ({type(exc).__name__})") from None


def read_directory(stack: Any, deployment: Any, addresses: Iterable[str] = (), *, db: Any = None) -> list:
    """`content.directory_machine.directory_records` over the deployment's directory: every machine and agent
    record, plus the 2.0 address entries of `addresses`. `db`: the directory book a writer already has open, so that it
    decides from the very read it saves on. Raises `DirectoryUnavailable`."""
    from content.directory_machine import directory_records  # noqa: PLC0415
    db = directory_book(stack, deployment) if db is None else db
    try:
        return list(directory_records(db, addresses=[a for a in addresses if isinstance(a, str)]))
    except Exception as exc:  # noqa: BLE001
        raise DirectoryUnavailable(f"the directory could not be read ({type(exc).__name__}: {exc})") from None


def install_seat_guard(stack: Any, deployment: Any) -> bool:
    """Put O18′ on the stack's chain client (`MnembookClient.actant_guard`, `content.machine_seat.actant_seat_guard`):
    from then on EVERY actant seat any path adds (`join_flow`, `Stack.grant_on_book`, `Stack.add_actant`, app install,
    the tools) is refused, on a namespace channel, for an address whose `machine` record does not read as an
    interactive workstation (unless the custodian seats a headless one by hand), and anywhere for a retired machine's
    address. Returns True when installed. Only a deployment that NAMES a directory book can have machine records: any
    other installs nothing and removes a guard this function installed before. Idempotent."""
    from content import machine_seat  # noqa: PLC0415
    raw = getattr(stack, "raw", stack)
    mb = getattr(raw, "mnembook", None)
    if mb is None or not hasattr(mb, "actant_guard"):
        return False
    d = deployment.get("directory_databook") if isinstance(deployment, dict) else None
    if not (isinstance(d, dict) and d.get("uuid")):
        if getattr(mb.actant_guard, "_machine_seat_guard", False):
            mb.actant_guard = None
        return False
    mb.actant_guard = machine_seat.actant_seat_guard(mb.is_namespace,
                                                     lambda address: read_directory(raw, deployment, [address]))
    mb.actant_guard._machine_seat_guard = True
    return True


def machine_addresses(person_records: Iterable[dict], person: str, machine: str) -> list:
    """Every address on `person`'s `machine`, from the directory's records (`content.directory_machine
    .person_records`): EVERY one of the machine's own addresses (`machine_address_entries`: `addresses[]`, or a
    1.0.0 record's `machine_address`), then each agent's `address` on it, of ANY status (so a re-run after a partial
    retirement finds them again). In order, without repeats (compared by public key)."""
    from content.directory_machine import (AGENT_IDENTITY_YTYPE, MACHINE_YTYPE, machine_addresses_of,  # noqa: PLC0415
                                          same_address)
    out: list = []

    def add(a: Any) -> None:
        if isinstance(a, str) and a and not any(_same(a, b, same_address) for b in out):
            out.append(a)
    recs = [r for r in person_records or () if isinstance(r, dict) and r.get("person") == person
            and r.get("machine") == machine]
    for r in recs:
        if r.get("ytype") == MACHINE_YTYPE:
            for a in machine_addresses_of(r):
                add(a)
    for r in recs:
        if r.get("ytype") == AGENT_IDENTITY_YTYPE:
            add(r.get("address"))
    return out


def _same(a: Any, b: Any, same_address: Any) -> bool:
    try:
        return bool(same_address(a, b))
    except Exception:  # noqa: BLE001
        return a == b


# ---- retire_machine: a lost or replaced machine, never refused --------------------------------------------------

@tool("retire_machine")
def retire_machine(ctx: Any, *, person: str, machine: str, deployment: dict, reason: Optional[str] = None,
                   committed_at: Optional[str] = None, filed_by_person: bool = False) -> dict:
    """Retire `person`'s `machine`, every address on it and every agent on it in the directory (`content
    .directory_machine.retire_machine`, one anchor), then remove the seats of EVERY address on that machine — each
    of the machine's own addresses and each agent's (`machine_addresses`) — from every channel, through `revocation.revoke_access` (each read back;
    the address is also marked `revoked` in the 2.0 directory when it is listed there). The retirement is NEVER
    refused: a lost machine is a security case. The custodian runs it (no request kind: it is the custodian's own
    act, recorded by the directory anchor).

    `filed_by_person` defaults to False, and that default is safe only because no request kind reaches this tool
    today: it is dispatched by the custodian's own surfaces, whose retire is the custodian's act and so sends each
    address its cleanup command (Q12). A request path that lets a PERSON'S OWN MACHINE file a retire must pass
    `filed_by_person=True` (no cleanup command: a thief holding one machine can take the others off, never wipe
    their keys); `test_key_cleanup_tools.py::test_no_request_kind_reaches_retire_machine` fails the day one is added.

    The PERSON's ROOT address is never revoked here: under O16 it is never a machine's address (a machine the root
    was entered on is only marked `holds_root`), and retiring a machine is not revoking a person. A 1.0.0 record
    whose `machine_address` WAS the root (B1's first machine) is still retired, with its agents; the root is listed
    under `kept` and the status is `incomplete`, never `done`. Retiring a `holds_root` machine adds a `note`: the
    recovery words may be exposed, and the person should consider re-keying.
    Agents on OTHER machines that reported to a retired agent (`broken_chains`) keep the seats they already
    hold; only new seats are refused (`seat_refusal`) until they are re-filed.

    Emits `{"tool", "status": done|incomplete|routed, "person", "machine", "anchor", "addresses", "revoked",
    "kept", "broken_chains", "reason"}`. `revoked` holds one `revoke_access` result per address, each with the ONE
    cleanup command the custodian's retire sends that address (Q12). A retire FILED BY THE PERSON'S OWN MACHINE
    (`filed_by_person=True`) sends none: a thief holding one machine can retire the others, never wipe their keys.
    A removal that
    did not finish leaves the machine retired and says so (`incomplete`); a re-run finishes it."""
    from content import directory_machine as dm  # noqa: PLC0415

    from .revocation import revoke_access  # noqa: PLC0415
    name = "retire_machine"
    base = {"tool": name, "person": person, "machine": machine}
    now = committed_at or _now_iso()
    stack = getattr(ctx.stack, "raw", ctx.stack)
    try:
        dm._address(person, "person")
        dm.check_name(machine)
        db = directory_book(stack, deployment)
        recs = dm.person_records(db, person)
        addresses = machine_addresses(recs, person, machine)
        mrec = next((r for r in recs if r.get("ytype") == dm.MACHINE_YTYPE and r.get("machine") == machine), None)
        # the root sat as this machine: a 1.0.0 record whose machine_address IS the root, or that record after its
        # first retirement (retired 1.1.0, holds_root, no address) — so a re-run still keeps the root and says so
        legacy_root = dm.machine_holds_root(mrec) and (
            dm.is_legacy_machine(mrec)
            or (mrec.get("status") == "retired" and not dm.machine_address_entries(mrec)))
        holds_root = dm.machine_holds_root(mrec)
        anchor = dm.retire_machine(db, person, machine, retired_at=now, signer=ctx.signer, committed_at=now)
    except (ValueError, DirectoryUnavailable) as exc:
        return {**base, "status": "routed", "reason": f"{exc} — nothing was written"}
    except Exception as exc:  # noqa: BLE001
        return {**base, "status": "routed", "reason": f"the machine could not be retired ({type(exc).__name__}: "
                                                      f"{exc})"}
    why = reason or f"{person}'s machine {machine!r} was retired"
    revoked: list = []
    kept: list = []
    if legacy_root:
        # a 1.0.0 record whose machine_address WAS the root (B1's first-machine wall): the root sat as this machine
        # and still holds those seats; retiring a machine never revokes the root (R1)
        kept.append({"address": person,
                     "reason": "this machine's 1.0.0 record names the person's own ROOT address as its address (B1's "
                               "first machine): the root still holds its seats. Retiring a machine never revokes the "
                               "root — the custodian must run revoke_person, or have the person rotate to a new "
                               "root address"})
    for address in addresses:
        if _same(address, person, dm.same_address):
            kept.append({"address": address,
                         "reason": "the person's own ROOT address is listed on this machine: it is never revoked by "
                                   "retiring a machine (O16) and still holds its seats — the custodian must run "
                                   "revoke_person if the person is to go"})
            continue
        try:
            out = revoke_access(ctx, address=address, deployment=deployment,
                                directory=deployment.get("directory_databook") if isinstance(deployment, dict)
                                else None, reason=why, committed_at=now, send_cleanup=not filed_by_person)
        except Exception as exc:  # noqa: BLE001 — never raise past a retirement that has landed
            out = {"tool": "revoke_access", "address": address, "status": "failed",
                   "reason": f"{type(exc).__name__}: {exc}"}
        revoked.append(out)
    try:
        broken = dm.broken_chains(read_directory(stack, deployment, [person]), person)
    except Exception:  # noqa: BLE001
        broken = None
    unfinished = [r for r in revoked if r.get("status") != "done"]
    unmarked = [r for r in revoked if r.get("status") == "done"
                and str(r.get("directory") or "").startswith(("deferred", "not known"))]
    status = "incomplete" if unfinished or unmarked or kept else "done"
    seats = sum(len(r.get("removed") or []) for r in revoked)
    text = (f"{person}'s machine {machine!r} is retired" + (" (it already was)" if anchor is None else "")
            + f"; {len(revoked)} address(es) on it taken off every channel ({seats} seat(s) removed)")
    if unfinished:
        text += (f"; {len(unfinished)} address(es) NOT fully removed — "
                 + "; ".join(f"{r.get('address')}: {r.get('reason')}" for r in unfinished)
                 + " — re-run to finish")
    if unmarked:
        text += (f"; {len(unmarked)} address(es) off every channel but not known to be marked revoked in the "
                 "directory — " + ", ".join(str(r.get("address")) for r in unmarked) + " — re-run to finish")
    if kept:
        text += (f"; NOT done: {person}'s own root address is listed on this machine and still holds its seats "
                 f"— retiring a machine never revokes the root; the custodian must run revoke_person if the "
                 f"person is to go")
    if broken:
        text += (f"; {len(broken)} active agent(s) on other machines report to an agent that was retired: their "
                 f"chain no longer resolves, so they KEEP the seats they already hold and only new seats are "
                 f"refused until they are re-filed with a live reports_to")
    out = {**base, "status": status, "anchor": anchor, "addresses": addresses, "revoked": revoked, "kept": kept,
           "broken_chains": broken, "reason": text}
    if holds_root:
        out["note"] = ("the person's recovery words were entered on this machine (holds_root): if the machine was "
                       "lost or compromised the words may be exposed, and the person should consider re-keying "
                       "(a new root from new words)")
        out["reason"] += "; " + out["note"]
    return out


# ---- register_machine: B1's request, fulfilled -------------------------------------------------------------------

REGISTER_MACHINE_KIND = "register_machine"
REGISTER_APPROVED_STATUS = "in_progress"


def _principal_bundle(stack: Any, deployment: dict, person: str, path: str) -> Optional[bytes]:
    """The raw bytes at `path` in `person`'s OWN principal book, found through the 2.0 directory (the row of their
    address, as `update_whoami` reads a proposal). A seam: tests swap it. None when there is nothing there."""
    from content import directory_identity as di  # noqa: PLC0415

    from .onboarding import _open_loaded  # noqa: PLC0415
    db = directory_book(stack, deployment)
    people = di.IdentityDirectory(di.databook_transport(db, signer=None), key=db.key,
                                  genesis=deployment["genesis"], deployment=deployment["deployment_name"])
    who = people.resolve(person)
    if who is None:
        return None
    row = next((a for a in who["identity"]["addresses"] if a["address"] == person), None)
    coords = (row or {}).get("principal_book") or {}
    if not coords.get("uuid"):
        return None
    pb = _open_loaded(stack, coords["uuid"], int(coords["channel"]))
    return pb.retrieve(path) if pb.has_path(path) else None


def _verifier() -> Any:
    """The sr25519 verifier bundles are checked with. A seam: tests swap it."""
    from content.reqauth import sr25519_verifier  # noqa: PLC0415
    return sr25519_verifier()


@tool("register_machine")
def register_machine(ctx: Any, *, request: dict, request_book: str, request_channel: Any, deployment: dict,
                     committed_at: Optional[str] = None, inventory_book_uuid: Optional[str] = None,
                     inventory_channel: Any = None) -> dict:
    """Fulfil ONE APPROVED `register_machine` (organization plan B1, O3–O6): file the person's new machine and its
    agents in the directory, and settle.

    POINTER-ONLY, the `update_whoami` pattern: the leaf names the machine, the bundle's path in the person's OWN
    principal book and its sha256. The bundle is read from there, must hash to exactly that sha256
    (`check_bundle_digest`, the bytes as filed), and is re-walled in full by `read_machine_bundle` against the
    directory (`directory_records` of the person, the machine and every agent address): shapes, the address
    claims, every signature (each machine address's and each agent's, over their own `bundle_signing_message`), and
    each agent's `reports_to` chain. O6 under O16 (`may_register_machine`): the person's FIRST machine is approved by
    the ROOT only (the requester is the person's own address); after that by the root or an active machine address
    of the person; never by an agent. No machine address is ever the root; `holds_root` says the root was entered
    on the machine.

    Then, in that order, each its own anchor: the machine (`file_machine`), the agents in `filing_order` (a
    supervisor before the agents that report to it — each is walled against the directory as it stands, so a bad
    order would half-register), the availability record when `main`. A wall that refuses midway settles `failed`
    naming what landed.

    NO DEPARTMENT FORM (docs/actants-and-invites-design.md §0): a request whose `params.owner` names a department is
    refused; a machine belongs to a person. THE KIND (O18′, §7.7): the record is always written WITH its kind, and
    never `workstation` from the request (the requester is the creator, and only the custodian's tick says a person
    sits at a machine): a headless `params.kind` (`cloud_vm`, `cloud_run`) is written as asked, anything else as
    `unclassified`, so the new machine is never read as interactive until the custodian ticks it.

    NOT HERE: seating the new machine or its agents anywhere. Under O17 a machine's address is seated on the
    channels the person's other machines sit on only on the person's word (O6), and an agent only where its person
    and supervisors already sit (B1d's `seat_refusal`, at seating time).

    THE DESCRIPTION (MC2, machine 1.4.0): an optional free-form `good_at` in the bundle (what the machine is good at, in
    the person's words) is recorded on the machine as the bundle carries it, with no new request kind. The pinned
    mnem-core's `description_refusal` walls it twice (reading the bundle and building the record): text that looks like
    a spec, a number or a hostname makes the bundle not well-formed, so nothing is written. A bundle without it
    registers exactly as before. Changing it later is `directory_edit_machine`, never this tool.

    Emits `{"tool", "status": done|failed|routed, "uuid", "person", "machine", "filed", "reason"}`."""
    import json  # noqa: PLC0415

    from content import directory_machine as dm  # noqa: PLC0415

    name = REGISTER_MACHINE_KIND

    def routed(reason: str, **extra: Any) -> dict:
        return {"tool": name, "status": "routed", "reason": reason, **extra}

    stack, book, live, gate_error = read_live_leaf(
        ctx, tool=name, request=request, request_book=request_book, request_channel=request_channel,
        kind=REGISTER_MACHINE_KIND,
        needs_book_because="a machine whose registration cannot be settled is a machine nobody can audit",
        wrong_kind_because="this tool registers a person's machine in the directory, and nothing else")
    if gate_error:
        return routed(gate_error)
    uuid, created_at = request["uuid"], request["created_at"]
    now = committed_at or _now_iso()
    person, requester, params = live.get("target"), live.get("requester"), live.get("params")
    try:
        from physical.requests import _validate_register_machine_params  # noqa: PLC0415
        _validate_register_machine_params(params, person)
    except ValueError as exc:
        return routed(f"the live leaf's ask is not one this tool may fulfil: {exc} — nothing was written", uuid=uuid)
    machine, path, digest = params["machine"], params["bundle_path"], params["bundle_sha256"]
    base = {"tool": name, "uuid": uuid, "person": person, "machine": machine}
    if isinstance(params.get("owner"), dict) and "department" in params["owner"]:
        return routed("departments are gone (a machine belongs to a person); a department machine is not registered "
                      "— nothing was written", uuid=uuid)

    # every read and every wall before any write
    try:
        db = directory_book(stack, deployment)
        raw = _principal_bundle(stack, deployment, person, path)
    except DirectoryUnavailable as exc:
        return routed(f"{exc} — nothing was written", **base)
    except Exception as exc:  # noqa: BLE001
        return routed(f"could not read the bundle ({type(exc).__name__}) — nothing was written", **base)
    if raw is None:
        return routed(f"no bundle at {path} in {person}'s principal book — nothing was written", **base)
    if not dm.check_bundle_digest(raw, digest):
        return routed("the bundle in the person's book is not the one this request names (sha256 differs) — "
                      "nothing was written", **base)
    try:
        doc = json.loads(raw)
        records = list(dm.directory_records(db, addresses=[person, *dm.bundle_addresses(doc)]))
        bundle = dm.read_machine_bundle(raw, person=person, machine=machine, verify=_verifier(),
                                        directory_records=records)
    except Exception as exc:  # noqa: BLE001
        return routed(f"the bundle could not be read ({type(exc).__name__}) — nothing was written", **base)
    if bundle is None:
        return routed("the bundle is not a well-formed, signed bundle of this person for this machine, or a "
                      "directory wall refuses it (a claimed address, a broken reports_to chain) — nothing was "
                      "written", **base)
    if not dm.may_register_machine(dm.person_records(db, person), requester, person):
        return routed(f"{requester} may not register a machine for {person}: their FIRST machine is approved by "
                      f"their root address only; after that by the root or an active machine address of theirs; "
                      f"never by an agent (O6, O16) — nothing was written", **base)
    try:
        mrec = dm.build_machine(person, machine, addresses=[e["address"] for e in bundle["addresses"]],
                                spec=bundle["spec"], fingerprint=bundle["fingerprint"], joined_at=now,
                                holds_root=bundle["holds_root"], owner=params.get("owner"),
                                good_at=bundle.get("good_at"),      # MC2: the person's own words, walled by MC1
                                kind=(params.get("kind") if params.get("kind") in dm.HEADLESS_KINDS
                                      else dm.UNCLASSIFIED_KIND))
        arecs = [dm.build_agent_identity(person, machine, a["agent"], address=a["address"],
                                         environment=a["environment"], responsible=person, created_at=now,
                                         reports_to=a.get("reports_to")) for a in bundle["agents"]]
        arecs = dm.filing_order(arecs)
        avail = dm.build_availability(person, main=machine, updated_at=now) if bundle["main"] else None
    except ValueError as exc:
        return routed(f"the records could not be built ({exc}) — nothing was written", **base)

    try:
        book.update_request_status(uuid, REGISTER_APPROVED_STATUS, created_at=created_at, signer=ctx.signer,
                                   committed_at=now, result={"phase": "filing", "machine": machine}, expect_status=live.get("status"))
    except Exception as exc:  # noqa: BLE001
        return routed(f"could not record the approval on request {uuid!r} ({type(exc).__name__}) — nothing was "
                      f"written", **base)

    filed: list = []
    failure: Optional[str] = None
    steps = [("machine", machine, dm.file_machine, mrec)] + \
        [("agent", a["agent"], dm.file_agent_identity, a) for a in arecs] + \
        ([("availability", machine, dm.file_availability, avail)] if avail else [])
    for what, label, fn, rec in steps:
        try:
            anchor = fn(db, rec, signer=ctx.signer, committed_at=now)
        except Exception as exc:  # noqa: BLE001
            failure = f"the directory refused the {what} {label!r} ({type(exc).__name__}: {exc})"
            break
        filed.append({"what": what, "name": label, "anchor": anchor})

    status = "failed" if failure else "done"
    reason = (f"{failure}. Filed before it: {', '.join(f['what'] + ' ' + f['name'] for f in filed) or 'nothing'}"
              if failure else
              f"{person}'s machine {machine!r} is registered with {len(bundle['addresses'])} address(es) and "
              f"{len(arecs)} agent(s)"
              + ("; it is their main machine" if avail else ""))
    result = {"phase": "settled", "machine": machine, "outcome": "registered" if not failure else "failed",
              "filed": filed, "addresses": len(bundle["addresses"]), "agents": [a["agent"] for a in arecs]}
    settled = _settle_leaf(book, uuid, created_at, status, ctx.signer, now, result, expect_status="in_progress")
    out = {**base, "status": status, "filed": filed, "reason": reason}
    if settled is not None:
        out["leaf_unsettled"] = settled
    return out


# ---- add_machine_address: M1's request, fulfilled ----------------------------------------------------------------

ADD_MACHINE_ADDRESS_KIND = "add_machine_address"


@tool("add_machine_address")
def add_machine_address(ctx: Any, *, request: dict, request_book: str, request_channel: Any, deployment: dict,
                        committed_at: Optional[str] = None) -> dict:
    """Fulfil ONE APPROVED `add_machine_address` (M1, organization plan O16: a machine has 1..N addresses, and adding
    one is its own act): add the new address to the person's existing ACTIVE machine in the directory, and settle.

    POINTER-ONLY, as `register_machine`: the leaf names the machine, the address bundle's path in the person's OWN
    principal book (`address_bundle_path`) and its sha256. The bundle must hash to exactly that sha256 and is
    re-walled by `read_address_bundle` against the directory (`directory_records` of the person and the new
    address): the machine is the person's and active, the new address is not the root and is unclaimed anywhere,
    and the NEW address's own signature verifies over `address_signing_message`. AUTHORITY
    (`may_add_machine_address`): the requester is the person's root or an active machine address of theirs; never an
    agent.

    One anchor (`file_machine_address`). NOT HERE: seating the new address anywhere (the person's word, O6).

    Emits `{"tool", "status": done|failed|routed, "uuid", "person", "machine", "anchor", "reason"}`."""
    from content import directory_machine as dm  # noqa: PLC0415

    name = ADD_MACHINE_ADDRESS_KIND

    def routed(reason: str, **extra: Any) -> dict:
        return {"tool": name, "status": "routed", "reason": reason, **extra}

    stack, book, live, gate_error = read_live_leaf(
        ctx, tool=name, request=request, request_book=request_book, request_channel=request_channel,
        kind=ADD_MACHINE_ADDRESS_KIND,
        needs_book_because="an address added to a machine without a settled request is a key nobody can audit",
        wrong_kind_because="this tool adds one address to a person's existing machine, and nothing else")
    if gate_error:
        return routed(gate_error)
    uuid, created_at = request["uuid"], request["created_at"]
    now = committed_at or _now_iso()
    person, requester, params = live.get("target"), live.get("requester"), live.get("params")
    try:
        from physical.requests import _validate_add_machine_address_params  # noqa: PLC0415
        _validate_add_machine_address_params(params, person)
    except ValueError as exc:
        return routed(f"the live leaf's ask is not one this tool may fulfil: {exc} — nothing was written", uuid=uuid)
    machine, path, digest = params["machine"], params["bundle_path"], params["bundle_sha256"]
    base = {"tool": name, "uuid": uuid, "person": person, "machine": machine}

    try:
        db = directory_book(stack, deployment)
        raw = _principal_bundle(stack, deployment, person, path)
    except DirectoryUnavailable as exc:
        return routed(f"{exc} — nothing was written", **base)
    except Exception as exc:  # noqa: BLE001
        return routed(f"could not read the address bundle ({type(exc).__name__}) — nothing was written", **base)
    if raw is None:
        return routed(f"no address bundle at {path} in {person}'s principal book — nothing was written", **base)
    if not dm.check_bundle_digest(raw, digest):
        return routed("the address bundle in the person's book is not the one this request names (sha256 differs) "
                      "— nothing was written", **base)
    try:
        import json  # noqa: PLC0415
        doc = json.loads(raw)
        new = doc.get("address") if isinstance(doc, dict) else None
        records = list(dm.directory_records(db, addresses=[a for a in (person, new) if isinstance(a, str)]))
        bundle = dm.read_address_bundle(raw, person=person, machine=machine, verify=_verifier(),
                                        directory_records=records)
    except Exception as exc:  # noqa: BLE001
        return routed(f"the address bundle could not be read ({type(exc).__name__}) — nothing was written", **base)
    if bundle is None:
        return routed("the address bundle is not a well-formed bundle of this person for this machine signed by the "
                      "new address itself, or a directory wall refuses it (no such active machine, the root, a "
                      "claimed address) — nothing was written", **base)
    if not dm.may_add_machine_address(dm.person_records(db, person), requester, person):
        return routed(f"{requester} may not add an address to {person}'s machine: only their root address or an "
                      f"active machine address of theirs may; never an agent (O6, O16) — nothing was written",
                      **base)
    try:
        book.update_request_status(uuid, REGISTER_APPROVED_STATUS, created_at=created_at, signer=ctx.signer,
                                   committed_at=now, result={"phase": "filing", "machine": machine}, expect_status=live.get("status"))
    except Exception as exc:  # noqa: BLE001
        return routed(f"could not record the approval on request {uuid!r} ({type(exc).__name__}) — nothing was "
                      f"written", **base)
    try:
        anchor = dm.file_machine_address(db, person, machine, bundle["address"], added_at=now, signer=ctx.signer,
                                         committed_at=now)
        status, reason = "done", (f"{bundle['address']} is now an address of {person}'s machine {machine!r}"
                                  + (" (it already was)" if anchor is None else ""))
    except Exception as exc:  # noqa: BLE001
        anchor, status = None, "failed"
        reason = f"the directory refused the address ({type(exc).__name__}: {exc})"
    result = {"phase": "settled", "machine": machine, "outcome": "added" if status == "done" else "failed",
              "anchor": anchor}
    settled = _settle_leaf(book, uuid, created_at, status, ctx.signer, now, result, expect_status="in_progress")
    out = {**base, "status": status, "anchor": anchor, "reason": reason}
    if settled is not None:
        out["leaf_unsettled"] = settled
    return out
