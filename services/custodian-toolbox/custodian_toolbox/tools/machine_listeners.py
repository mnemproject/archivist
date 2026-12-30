"""The narrow listener rule (docs/actants-and-invites-design.md §7.3 option 2, Q7, §10 row G): seat a SELF-INVITED,
`unclassified` machine of an active person as a LISTENER on the namespaces its invite names, without waiting for the
custodian. It never seats an actant (Q7: the custodian approves every actant seat by hand, permanently; Q10: a headless
machine is an actant only by hand), and it is OFF unless the custodian turns it on (the autoapprover's
`AUTOAPPROVER_MACHINE_LISTENERS`, `autoapprover.machine_listeners`). A listener governs nothing: it reads.

`seat_machine_listener` decides in two halves, so every case is testable on its own:

  * `listener_facts` READS what is true now (the join packet, the invite, the directory, the ledger, the chain, the
    request book), never trusting the copy it is handed. Anything it cannot read is a fact (`unreadable`), and refuses.
  * `listener_rule_refusal` is PURE: None when the rule may seat, else the first reason it may not. Every condition of
    §7.3 option 2 must hold: the packet's own signatures verify; the deposit was the link's first use; the invite is an
    OPEN, unexpired, SELF-INVITED machine invite (`request_uuid`, `machine_of`) for an `unclassified` machine (never a
    headless or agent kind), granting namespaces only; its person is ACTIVE (not suspended, revoked or merged); the
    joining address is NEW to the directory (no identity, machine or agent record lists it: an address two records
    list is contested); the creator is an active, INTERACTIVE address of that person, listed by one machine record
    and no agent record; the caps hold (Q5); each namespace is still active, on the channel the invite was filed
    with, and neither founding nor protected; and the seat's own machine-invite checks pass
    (`invites.machine_of_refusal`): the cool-off has passed, no cancel is pending, the creator is still DIRECTLY an
    actant of each namespace on the chain, and a valid confirmation names this address.

When it may, the seat is `join_accept` with `listener_only` (`seat_records.listener_only_refusal`): every namespace at
LISTENER whatever the invite asked for, the machine written `unclassified` (only a human ticks it), and NO SUDO ACT
(`onboarding.NO_SUDO`: a joiner who is not yet a funded scribe stops before anything is signed, and routes). Anything
else ROUTES to the custodian, who decides by hand, exactly as with the rule off. Every decision is returned as a
`decision` record for the caller to log: `{rule, decision: seat|route|failed, reason, invite_id, joiner, at}`.

WHAT A LISTENER-ONLY SEAT STILL GIVES. Everything every join gives (`join_accept` steps 2a-6): the joiner's own
principal book, and an ACTANT (write) and listener seat on the CUSTODIAN'S REQUEST BOOK, its mailbox up, so the new
machine can file requests (`request_keys` for each namespace book's key, first of all) and read their status. That
seat governs no namespace and seats no one: a request is only an ask the custodian (or a narrow rule) answers. On
every namespace the invite names it is a listener; it is never an actant of a namespace channel.

WHO MAY RUN IT. `seat_machine_listener` is a REGISTERED tool (`dispatch("seat_machine_listener", ctx, ...)`), so any
caller holding the custodian's tool context can run it with `enabled=True`: that is the custodian's own capability
(they can seat a listener by hand anyway), not a way around the flag. The flag (`AUTOAPPROVER_MACHINE_LISTENERS`)
governs the AUTOMATIC path only: the autoapprover's lane, which passes it as `enabled`."""
from __future__ import annotations

from typing import Any, Callable, Optional

from ..registry import tool
from . import invites as inv

RULE = "machine_listener"
#: Every fact the rule decides on past the packet and the invite's shape. Each must be PRESENT (None is a value: no
#: one resolves the joiner, no seat refusal); an absent one refuses, so a reader that forgot a fact never seats.
#: `caps` is checked on its own (absent: `caps_error` says why).
REQUIRED_FACTS = ("now", "joiner", "first_use", "resumed", "invite_note", "identity", "person_retired",
                  "joiner_resolved", "records", "other_open_invites", "namespace_refusals", "seat_refusal")


# ---- the pure rule ---------------------------------------------------------------------------------------------

def _active_addresses(identity: Optional[dict]) -> list:
    return [a["address"] for a in (identity or {}).get("addresses") or () if isinstance(a, dict)
            and a.get("status") == "active" and isinstance(a.get("address"), str)]


def listener_rule_refusal(facts: dict) -> Optional[str]:
    """None when the narrow listener rule may seat this joiner as a listener, else why not (the first reason).
    `facts` is `listener_facts`' output; a missing fact refuses (`REQUIRED_FACTS`, and `packet_ok`, `invite`,
    `caps`), and so does a malformed one. PURE."""
    from content import directory_machine as dm  # noqa: PLC0415
    from content import invites as iv  # noqa: PLC0415
    from content import machine_invite as mi  # noqa: PLC0415
    from content import machine_seat as ms  # noqa: PLC0415
    from physical.policy import is_listed_agent  # noqa: PLC0415

    if facts.get("unreadable"):
        return f"{facts['unreadable']}: the rule seats nothing it cannot check"
    if facts.get("packet_ok") is not True:
        return "the join packet's signatures do not verify"
    joiner = facts.get("joiner")
    invite = facts.get("invite")
    if not isinstance(invite, dict):
        return facts.get("invite_note") or "this join came through no invite"
    if facts.get("first_use") is not True:
        return "this deposit is not known to be the first through the invite's link"
    if iv.invite_kind(invite) != "machine" or not invite.get("request_uuid") or not invite.get("invited_by"):
        return "the invite is not a self-invite for a machine of a person (no request, no machine_of)"
    kind = invite.get("machine_kind") or "unclassified"
    if kind != dm.UNCLASSIFIED_KIND:
        return (f"the invite is for a {kind} machine: a headless or agent kind is never seated by the rule, only by "
                f"the custodian, by hand (Q10)")
    grants = invite.get("grants") or {}
    if grants.get("projects") or grants.get("books") or not grants.get("namespaces"):
        return "the invite grants something other than namespaces, or none: the rule seats namespaces only"
    missing = [k for k in REQUIRED_FACTS if k not in facts]
    if missing:
        return f"the rule was not given {', '.join(missing)}: it seats nothing it has not checked"
    if type(facts["resumed"]) is not bool or not isinstance(facts["records"], list) \
            or not isinstance(facts["namespace_refusals"], list) or type(facts["other_open_invites"]) is not int \
            or type(facts["person_retired"]) is not bool:
        return "a fact the rule was given is malformed: it seats nothing it has not checked"
    resumed = facts["resumed"]
    status = iv.status_of(invite, facts.get("now") or "")
    if status != "open" and not (resumed and status == "used" and invite.get("address") == joiner):
        return f"the invite is {status}"
    handle = invite["machine_of"]
    identity = facts.get("identity")
    if not isinstance(identity, dict):
        return f"the invite's person {handle} is not in the directory"
    if identity.get("status", "active") != "active":
        return f"the invite's person {handle} is {identity.get('status')}"
    if facts.get("person_retired"):
        return f"the invite's person {handle} was merged into someone else"
    records = facts.get("records") or []
    # THE JOINER: new to the directory (a resumed seat may find itself, filed by this same seat, unclassified)
    if is_listed_agent(records, joiner):
        return "the joining address is listed as an agent's"
    listing = ms.machines_listing(records, joiner)
    known = facts.get("joiner_resolved")
    if not resumed:
        if known is not None or listing:
            return "the joining address is already in the directory (known, or contested by another record)"
    elif (known is not None and known.get("handle") != handle) or len(listing) > 1 or any(
            dm.handle_of_machine(r) != handle or dm.kind_of(r) != dm.UNCLASSIFIED_KIND for r in listing):
        return "the joining address is contested: the directory lists it for someone or something else"
    # THE CREATOR: an active, interactive machine of this person, one record, never an agent's
    creator = invite["invited_by"]
    if creator not in _active_addresses(identity):
        return f"the invite's creator {mi.short(creator)} is not an active address of {handle}"
    if len(ms.machines_listing(records, creator)) != 1 or is_listed_agent(records, creator):
        return f"the invite's creator {mi.short(creator)} is contested: more than one record lists it"
    if not ms.is_interactive_address(records, creator):
        return f"the invite's creator {mi.short(creator)} is not an interactive workstation"
    # THE CAPS (Q5): after this seat, the person's active machines and open invites stay within the cap
    caps = facts.get("caps")
    if not isinstance(caps, mi.Caps):
        return f"the caps could not be read ({facts.get('caps_error') or 'none'})"
    active = [a for a in _active_addresses(identity) if not (resumed and a == joiner)]
    others = int(facts.get("other_open_invites") or 0)
    if len(active) + 1 + others > caps.active_machines_per_person:
        return (f"cap: {handle} would have {len(active) + 1 + others} active machines and open invites; at most "
                f"{caps.active_machines_per_person}")
    for why in facts.get("namespace_refusals") or ():
        return why
    if facts.get("seat_refusal"):
        return facts["seat_refusal"]
    return None


# ---- what is true now ------------------------------------------------------------------------------------------

def listener_facts(ctx: Any, *, packet: Any, invite_id: Any, deployment: dict, invite_first_use: Any,
                   resumed: bool, verify: Callable[..., bool], now: str) -> dict:
    """Everything `listener_rule_refusal` decides on, read NOW. Never raises: what cannot be read is `unreadable`."""
    from content.joinpackets import principal_from_join_request  # noqa: PLC0415

    from .machine_invites import all_invites  # noqa: PLC0415
    from .machines import read_directory  # noqa: PLC0415
    from .onboarding import _open_loaded  # noqa: PLC0415

    joiner = packet.get("address") if isinstance(packet, dict) else None
    facts: dict = {"now": now, "joiner": joiner, "first_use": invite_first_use, "resumed": bool(resumed)}
    try:
        facts["packet_ok"] = isinstance(joiner, str) and principal_from_join_request(packet, verify=verify) is not None
    except Exception:  # noqa: BLE001 — a packet that cannot be checked does not verify
        facts["packet_ok"] = False
    if not facts["packet_ok"]:
        return facts
    stack, raw = ctx.stack, inv._raw(ctx.stack)
    invite, note = inv.read_invite_for(stack, {"invite_id": invite_id, "deployment": deployment,
                                               "invite_first_use": invite_first_use}, now=now, joiner=joiner)
    facts["invite"], facts["invite_note"] = invite, note
    if not isinstance(invite, dict) or not invite.get("machine_of") or not invite.get("invited_by"):
        return facts
    handle, creator = invite["machine_of"], invite["invited_by"]
    from content import machine_invite as mi  # noqa: PLC0415
    try:
        facts["caps"] = mi.caps_of(deployment)
    except ValueError as exc:
        facts["caps_error"] = str(exc)
    try:
        people = inv._open_people(raw, deployment)
        facts["identity"] = people.identity(handle)
        facts["person_retired"] = (people.actant(handle) or {}).get("status") == "retired"
        facts["joiner_resolved"] = people.resolve(joiner)
        facts["records"] = read_directory(raw, deployment, [joiner, creator])
        d_book, d_ch = inv._directory_coords(deployment)
        facts["other_open_invites"] = sum(
            1 for d in all_invites(_open_loaded(raw, d_book, d_ch)) if d.get("machine_of") == handle
            and d.get("invite_id") != invite.get("invite_id") and mi.is_open(d, now))
    except Exception as exc:  # noqa: BLE001
        facts["unreadable"] = f"the directory could not be read ({type(exc).__name__})"
        return facts
    refusals: list = []
    ns = (invite.get("grants") or {}).get("namespaces") or ()
    if ns:
        rows, err = inv._namespace_registrations(ctx, inventory_book_uuid=deployment.get("custodian_principal_book"),
                                                 inventory_channel=deployment.get("custodian_principal_channel"))
        for n in ns:
            if err:
                refusals.append(f"namespace {n.get('path')}: {err}")
                continue
            reg, why = inv._active_namespace(rows, n.get("path"))
            if why:
                refusals.append(f"namespace {n.get('path')}: {why}")
                continue
            if (n.get("channel"), n.get("book_uuid")) != (int(reg["channel_id"]), str(reg["book_uuid"])):
                refusals.append(f"namespace {n.get('path')} is not on the channel the invite was filed with")
                continue
            why = inv.namespace_refusal(stack, deployment, n["path"], int(n["channel"]))
            if why:
                refusals.append(f"namespace {n.get('path')}: {why}")
    facts["namespace_refusals"] = refusals
    facts["seat_refusal"] = inv.machine_of_refusal(stack, deployment, invite, joiner, None, verify, now)
    return facts


# ---- the tool --------------------------------------------------------------------------------------------------

_FOLLOWUPS_THAT_STAND = ("directory", "invite_grants", "invite_used")


@tool("seat_machine_listener")
def seat_machine_listener(ctx: Any, *, packet: dict, invite_id: str, deployment: dict, custodian: str,
                          enabled: bool = False, invite_first_use: Any = None, existing: Optional[dict] = None,
                          on_provisioned: Optional[Callable[[dict], None]] = None, on_begin: Optional[Callable[[], None]] = None,
                          verify: Optional[Callable[..., bool]] = None, now: Optional[str] = None) -> dict:
    """THE NARROW LISTENER RULE for one pending join (module docstring). `enabled` must be exactly True (the caller's
    explicit setting; the autoapprover passes its flag): otherwise nothing is read and the join routes. A custodian-side
    `dispatch` with `enabled=True` is the custodian's own capability (module docstring, "Who may run it"). Returns
    `{tool, status: seated|routed|failed, reason, decision, ...}`; `seated` carries `join_response` (Packet 2, for
    the intake) and `applied`. `existing` / `on_provisioned`: as for `join_accept`, so a seat that failed after its
    principal book was made adopts that book on the next run instead of making another. `on_begin()` is called right before a book is made, so a run
    whose answer is lost there is known (`lost`); when it raises, no book is made. Never raises."""
    from .governance import _now_iso  # noqa: PLC0415
    from .onboarding import SudoRefused, _live_sr25519_verify, join_accept_in  # noqa: PLC0415
    from .seat_records import SeatRefused  # noqa: PLC0415

    now = now or _now_iso()
    verify = verify or _live_sr25519_verify
    joiner = packet.get("address") if isinstance(packet, dict) else None

    def out(status: str, reason: str, **more: Any) -> dict:
        decision = {"rule": RULE, "decision": {"seated": "seat", "routed": "route"}.get(status, status),
                    "reason": reason, "invite_id": invite_id, "joiner": joiner, "at": now}
        return {"tool": "seat_machine_listener", "status": status, "reason": reason, "decision": decision, **more}

    if enabled is not True:
        return out("routed", "the narrow listener rule is off: the custodian seats every machine by hand")
    facts = listener_facts(ctx, packet=packet, invite_id=invite_id, deployment=deployment,
                           invite_first_use=invite_first_use, resumed=existing is not None, verify=verify, now=now)
    why = listener_rule_refusal(facts)
    if why:
        return out("routed", f"{why}; the custodian decides by hand")
    params: dict = {"packet": packet, "custodian": custodian, "deployment": deployment, "tier": "reader",
                    "invite_id": invite_id, "invite_first_use": invite_first_use, "listener_only": True,
                    "inventory_book_uuid": deployment.get("custodian_principal_book"),
                    "inventory_channel": deployment.get("custodian_principal_channel")}
    if existing:
        params["existing"] = existing
    made: list = []
    began: list = []

    def begin() -> None:
        if on_begin is not None:
            on_begin()
        began.append(True)

    def provisioned(coords: dict) -> None:
        made.append(coords)
        if on_provisioned is not None:
            on_provisioned(coords)

    try:
        res = join_accept_in(ctx, params, on_provisioned=provisioned, on_begin=begin, verify=verify)
    except SudoRefused as exc:
        return out("routed", f"{exc}")
    except Exception as exc:  # noqa: BLE001
        if made or existing:
            return out("failed", f"the seat began and did not finish ({type(exc).__name__}: {str(exc)[:200]}); "
                                 f"the next run adopts its principal book, or the custodian finishes it by hand",
                       begun=True)
        if began:
            return out("failed", f"making their book was started and its answer was lost ({type(exc).__name__}: {str(exc)[:200]}): a "
                                 "channel may have been made for them. It is not tried again by itself. Look for a new channel "
                                 "they can write to, then admit them by hand", begun=True, lost=True)
        kind = "refused" if isinstance(exc, (SeatRefused, ValueError, PermissionError)) else "could not run"
        return out("routed", f"the seat {kind} before it made the joiner's book ({type(exc).__name__}: "
                             f"{str(exc)[:200]}); the custodian decides by hand")
    followups = [f for f in (res.get("followups") or []) if not (isinstance(f, dict) and f.get("step")
                                                                  in _FOLLOWUPS_THAT_STAND)]
    if followups:
        said = "; ".join(f"{f.get('step')}: {f.get('reason')}" if isinstance(f, dict) else str(f) for f in followups)
        return out("failed", f"the seat did not finish ({said[:400]}); its answer was not sent; the next run "
                             f"finishes it, or the custodian does by hand", begun=True)
    grants = (res.get("join_response") or {}).get("grants") or []
    seats = [(g.get("path"), g.get("seat"), g.get("outcome")) for g in grants if g.get("kind") == "namespace"]
    if any(s != "listener" for _p, s, _o in seats):                  # never: the seat itself forces listener
        return out("failed", "a namespace seat other than listener was reported; the custodian must look", begun=True)
    return out("seated", "seated as a listener on " + ", ".join(f"{p} ({o})" for p, _s, o in seats),
               join_response=res.get("join_response"), applied=grants)


__all__ = ["seat_machine_listener", "listener_rule_refusal", "listener_facts", "RULE", "REQUIRED_FACTS"]
