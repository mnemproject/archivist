"""The custodian's directory edit of a MACHINE's description and an AGENT's commission text (machine-agents design,
PT2 and MC2; Q61).

  * `directory_edit_machine` — the machine's free-form description (`good_at`, machine 1.4.0): what it is good at, in
    the person's words. There is NO "update machine" request kind (`plan()` refuses re-registering a listed machine
    name), so a change after registration is this custodian act, which the person asks the custodian for.
  * `directory_edit_agent` — the editable commission fields of a COMMISSIONED agent's `agent_identity` record
    (1.2.0): `role`, `purpose`, `scope`, `capabilities`. The agent edits its own principal book, so whatever limits it
    lives here, written by the custodian and never by the agent. `commissioned_by`, the address, the environment, the
    status and `reports_to` are closed: other tools own them.

Both are PREVIEW then CONFIRM, as `directory_edit_person`: without `preview_digest` they read the directory and answer
the before and after of the editable fields with a digest, writing nothing; with the digest of that preview they write
exactly that, refused if the record changed since. The write is ONE batch under ONE pinned anchor: every copy of the
record is staged (`anchor=False`) and a single anchor, pinned to the root read first (`_pinned_anchor`), lands them
all, so a writer that got in between fails this edit instead of being overwritten, and a record that fails a wall
stages nothing that anchors.

WHO ASKS (`requested_by`, the address of the person who asked the custodian, passed by the custodian's own surface
and never read from the record being edited): an address on an interactive workstation of the person (active, on a
machine ticked as a workstation, read over the merged directory), or their root address when no machine lists it; a
root that IS a machine's address follows the same rule as any machine address. NEVER an agent, and never a retired or
headless machine's address. An agent can never edit itself, and a machine can never edit its own description: the
requester may not be the target agent's own address, nor any address of the target machine (for an agent: the machine
it runs on). Nothing here seats anyone or grants anything: a directory, never a
permission."""
from __future__ import annotations

from typing import Any, Optional

from ..registry import tool
from .machines import DirectoryUnavailable, directory_book
from .onboarding import ConcurrentChange, _now_iso, _pinned_anchor, _settled, anchor_failure
from .seat_records import digest_of

#: The fields each tool may change; every other key of a record is closed to it.
MACHINE_EDITABLE = ("good_at",)
AGENT_EDITABLE = ("role", "purpose", "scope", "capabilities")
#: Why a closed field is closed, for the answer (a field in neither list is just "not an editable field").
CLOSED_BECAUSE = {
    "commissioned_by": "who commissioned an agent is written once, by the commission",
    "address": "an agent's address is its identity",
    "reports_to": "who an agent reports to is changed when it is re-filed under its supervisor",
    "environment": "where an agent runs is part of its registration",
    "status": "a machine or agent is retired with retire_machine, never edited",
    "description": "a machine's description is stored as `good_at`",
}

EDIT_AGENT, EDIT_MACHINE = "directory_edit_agent", "directory_edit_machine"


def _clip(value: Any, n: int = 200) -> str:
    """A bounded echo: no refusal reason carries more of the caller's input than this."""
    return str(value)[:n]


def _out(tool_name: str, status: str, reason: Optional[str] = None, **extra: Any) -> dict:
    out = {"tool": tool_name, "status": status, **extra}
    if reason:
        out["reason"] = reason
    return out


def _view(rec: dict, fields: tuple) -> dict:
    return {k: rec.get(k) for k in fields}


def _edit(ctx: Any, tool_name: str, *, person: Any, machine: Any, agent: Optional[str], changes: Any,
          requested_by: Any, deployment: Any, preview_digest: Optional[str], now: Optional[str]) -> dict:
    from content import directory_machine as dm  # noqa: PLC0415
    from content import machine_seat  # noqa: PLC0415

    is_agent = tool_name == EDIT_AGENT
    editable = AGENT_EDITABLE if is_agent else MACHINE_EDITABLE
    base = {"person": _clip(person, 80), "machine": _clip(machine, 80), **({"agent": _clip(agent, 80)} if is_agent else {})}

    def refused(reason: str, status: str = "refused") -> dict:
        return _out(tool_name, status, f"{reason} — nothing was written", **base)

    try:
        dm._address(person, "person")
        dm._address(requested_by, "requested_by")
        dm.check_name(machine)
        if is_agent:
            dm.check_name(agent, "agent")
    except ValueError as exc:
        return refused(_clip(exc))
    if not isinstance(changes, dict) or not changes:
        return refused("nothing to change")
    if not all(isinstance(k, str) for k in changes):
        return refused("every field name is text")
    closed = sorted(k for k in changes if k not in editable)
    if closed:
        why = "; ".join(f"{_clip(k, 40)}: {CLOSED_BECAUSE.get(k, 'not an editable field')}" for k in closed[:8])
        return refused(f"{[_clip(k, 40) for k in closed[:8]]} cannot be changed here (only {list(editable)}: {why})")
    if not is_agent:
        value = changes["good_at"]
        if value is not None and value != "":
            why = dm.description_refusal(value)
            if why:
                return refused(f"that description is not accepted: {why}")

    try:
        # loaded AT the root the one anchor is pinned to
        db, root = _settled(lambda: directory_book(getattr(ctx.stack, "raw", ctx.stack), deployment))
        records = dm.person_records(db, person)
        # the requester is judged on the MERGED directory (every copy of a record, the legacy path and /people/, one
        # reading, retired wins), as the invites and seats do, never on the one copy `person_records` returns
        merged = dm.directory_records(db, addresses=[requested_by, person])
    except ConcurrentChange:
        return refused("the directory changed while it was being read; try again. Nothing was written", "routed")
    except DirectoryUnavailable as exc:
        return refused(str(exc), "routed")
    except Exception as exc:  # noqa: BLE001
        return refused(f"the directory could not be read ({type(exc).__name__})", "routed")

    mrec = next((r for r in records if r.get("ytype") == dm.MACHINE_YTYPE and r.get("machine") == machine), None)
    if is_agent:
        rec = next((r for r in records if r.get("ytype") == dm.AGENT_IDENTITY_YTYPE and r.get("machine") == machine
                    and r.get("agent") == agent), None)
        own = [rec.get("address")] if rec else []
        if mrec:
            own += dm.machine_addresses_of(mrec)
        what = f"agent {agent!r} on {person}'s machine {machine!r}"
    else:
        rec = mrec
        own = dm.machine_addresses_of(rec) if rec else []
        what = f"{person}'s machine {machine!r}"
    if rec is None:
        return refused(f"{person} has no such {'agent' if is_agent else 'machine'} in the directory", "routed")
    # WHO: a target never edits itself, and an agent never edits anything; then an address on an interactive workstation
    # (or a root that no machine record lists)
    if any(dm.same_address(requested_by, a) for a in own if isinstance(a, str)):
        return refused(f"{requested_by} is {what} or one of its own machine's addresses: " + (
            "an agent's commission is never edited by the agent, or by the machine it runs on"
            if is_agent else "a machine's description is never edited by the machine itself"))
    if not dm.may_add_machine_address(records, requested_by, person):
        return refused(f"{requested_by} may not edit {what}: only {person}'s root address or an active address of "
                       f"one of their machines may ask, never an agent")
    # an address a machine record lists is a MACHINE address, never "the root" (a handle-owned person's key is the
    # first machine's own address, and `may_add_machine_address` reads it as the root even once that machine is
    # retired): it must be active on an INTERACTIVE workstation (a headless box never asks, as an invite's asker)
    listed = any(dm.same_address(requested_by, a) for r in merged if r.get("ytype") == dm.MACHINE_YTYPE
                 for a in dm.machine_addresses_of(r))
    if listed and not machine_seat.is_interactive_address(merged, requested_by):
        return refused(f"{requested_by} is on a retired, headless or unticked machine: only {person}'s root address "
                       f"or an address on one of their interactive workstations may ask")
    if rec.get("status") != "active":
        return refused(f"{what} is retired and can no longer be edited")
    if is_agent and not all(k in rec for k in dm.AGENT_COMMISSION_KEYS):
        return refused(f"{what} has no commission yet: it is commissioned first, then edited")

    try:
        current = dm.upgrade_machine(rec) if (not is_agent and dm.is_legacy_machine(rec)) else rec
        new = dict(current)
        for k, v in changes.items():
            if v is None or v == "":
                new.pop(k, None)
            else:
                new[k] = v
        new = dm._rebuilt(new)                       # every builder wall runs on the edited record
    except (ValueError, KeyError, TypeError) as exc:
        return refused(f"the record would not be valid: {_clip(exc)}")

    view = {"tool": tool_name, **base, "requested_by": requested_by,
            "before": _view(current, editable), "after": _view(new, editable)}
    digest = digest_of(view)
    unchanged = view["before"] == view["after"]
    if not preview_digest:
        return _out(tool_name, "preview", **base, before=view["before"], after=view["after"], unchanged=unchanged,
                    digest=digest)
    if preview_digest != digest:
        return refused("this record changed, or this is not the edit that was previewed; preview it again")
    if unchanged:
        return _out(tool_name, "done", f"{what} already reads that way — nothing was written", **base,
                    anchor=None, unchanged=True)
    stamp = now or _now_iso()
    signer = getattr(ctx, "signer", None)
    try:
        # ONE batch: stage every copy, then ONE anchor pinned to the root read before the records
        (dm.file_agent_identity if is_agent else dm.file_machine)(db, new, signer=signer, committed_at=stamp,
                                                                   anchor=False)
        anchor = _pinned_anchor(db, root, signer=signer, now=stamp)
    except Exception as exc:  # noqa: BLE001 — a wall, a concurrent writer, or an anchor that raised
        return _out(tool_name, "failed", anchor_failure(exc, f"the directory refused the edit "
                                                              f"({type(exc).__name__}: {_clip(exc)}) — nothing was written"),
                    **base)
    return _out(tool_name, "done", **base, anchor=anchor, before=view["before"], after=view["after"])


@tool(EDIT_MACHINE)
def directory_edit_machine(ctx: Any, *, person: str, machine: str, changes: dict, requested_by: str, deployment: dict,
                           preview_digest: Optional[str] = None, now: Optional[str] = None) -> dict:
    """Preview (no `preview_digest`) or apply (with the digest of that preview) a change to `person`'s `machine`
    description (`changes={"good_at": "text"}`; `""` or None removes it). `requested_by` is the address that asked the
    custodian: never one of the machine's own addresses and never an agent. Checked by the pinned mnem-core's
    `description_refusal` (prose only; no specs, numbers or hostnames). Emits `{"tool", "status": preview|done|refused|
    routed|failed, "person", "machine", "before", "after", "digest"|"anchor", "reason"}`."""
    return _edit(ctx, EDIT_MACHINE, person=person, machine=machine, agent=None, changes=changes,
                 requested_by=requested_by, deployment=deployment, preview_digest=preview_digest, now=now)


@tool(EDIT_AGENT)
def directory_edit_agent(ctx: Any, *, person: str, machine: str, agent: str, changes: dict, requested_by: str,
                         deployment: dict, preview_digest: Optional[str] = None, now: Optional[str] = None) -> dict:
    """Preview or apply a change to the commission text of `agent` on `person`'s `machine`: any of `role`, `purpose`,
    `scope`, `capabilities`, checked against the closed lists by the record's own builder (`capabilities` from the
    role's list, an author never also a reviewer). The agent must already be commissioned. `requested_by` is the
    address that asked the custodian: never the agent itself, never an agent, never the machine it runs on."""
    return _edit(ctx, EDIT_AGENT, person=person, machine=machine, agent=agent, changes=changes,
                 requested_by=requested_by, deployment=deployment, preview_digest=preview_digest, now=now)
