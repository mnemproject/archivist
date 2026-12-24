"""Reads of a person's machines for the custodian console (organization plan O16, F1).

`list_person_machines` answers "who are the people, which machines does each have, which one is primary, and which
addresses sit on each machine" from the deployment's identity directory: the B1 `machine` and `agent_identity`
records under `/actants/` and `/people/` (both families are read; PR A of docs/actants-and-invites-design.md), each
person's `availability.yobj` (`main`; two copies that disagree name no primary), and the 2.0 address entries (the
handle). `list_actant_machines` is the same tool under its old name, kept for one release (the console calls it
until its own change lands). READ ONLY: nothing is written, nothing is seated. The directory is read through
`directory_cache` with its root PINNED for the call: one anchored-root read and one book for every person, reused
across calls while the root is unchanged.

O16 (decided 2026-12-07): every identity is used on a machine. The person is keyed by their ROOT address (the
recovery words); the root is never one of a machine's addresses, and a machine it was entered on is marked
`holds_root`. A machine lists its own addresses (`addresses[]`, M1); a 1.0.0 record's single `machine_address` is
read as a one-item list, and one whose `machine_address` IS the person's root (B1's first-machine wall) reads as
`holds_root` with no address of its own (`content.directory_machine.machine_address_entries`).

The primary machine is `content.directory_machine.primary_of`: `availability.main` when the person filed one
(`primary_source: "availability"`), else the person's first ACTIVE machine by `joined_at` (`"first_machine"`), else
none. An availability record naming a machine the person does not have, or a retired one, names no primary
(`primary_source: null`, with a note), never a guess.
"""
from __future__ import annotations

from typing import Any, Iterable, Optional

from .. import directory_cache
from ..directory_cache import directory_snapshot as directory_book  # a READ-ONLY snapshot; tests swap this seam
from ..registry import tool
from .machines import DirectoryUnavailable


def _handle_display(stack: Any, deployment: dict, person: str) -> tuple:
    """`(handle, display)` for `person` from the 2.0 directory, or `(None, None)`. A seam: tests swap it. Never
    raises: a person the 2.0 directory does not know is still listed by their address."""
    try:
        from content import directory_identity as di  # noqa: PLC0415
        db = directory_book(stack, deployment)
        people = di.IdentityDirectory(di.databook_transport(db, signer=None), key=db.key,
                                      genesis=deployment.get("genesis") or "",
                                      deployment=deployment.get("deployment_name") or "")
        who = people.resolve(person)
        if who is None:
            return None, None
        return who.get("handle"), di.person_name(who.get("identity"))
    except Exception:  # noqa: BLE001
        return None, None


def _availability(book: Any, person: str, handle: Optional[str] = None, others: Iterable[str] = ()) -> Optional[dict]:
    """The person's availability record from BOTH path families (the `/people/` one needs the handle). Two
    records that name different `main` machines disagree, and a disagreement names no primary: it raises, which
    the caller reports as `unreadable` (never a guess).

    A handle can have several addresses (a person with two roots after a merge): the `/people/` record is of the root
    it names, so one that names another of `others` (the persons with machines of their own) is not this one's."""
    from content import directory_machine as dm  # noqa: PLC0415
    paths = [dm.availability_path(person)] + ([dm.people_availability_path(handle)] if handle else [])
    found = []
    for path in paths:
        if not book.has_path(path):
            continue
        rec = book.read_record(path)
        if not (isinstance(rec, dict) and rec.get("ytype") == dm.AVAILABILITY_YTYPE):
            # a record IS there but is not an availability record: never fall back to a guessed primary
            raise ValueError(f"the record at {path} is not an availability record")
        of = rec.get("person")
        if (path != paths[0] and isinstance(of, str) and not dm.same_address(of, person)
                and any(dm.same_address(of, o) for o in others)):
            continue
        found.append(rec)
    if len(found) == 2 and found[0].get("main") != found[1].get("main"):
        raise ValueError("the two availability records (/actants/ and /people/) name different main machines")
    return found[0] if found else None


def _agent_row(r: dict) -> dict:
    row = {"address": r.get("address"), "kind": "agent", "status": r.get("status")}
    for k in ("agent", "environment", "reports_to", "responsible"):
        if r.get(k) is not None:
            row[k] = r[k]
    return row


def actant_machines(records: Iterable[dict], person: str, availability: Optional[dict]) -> dict:
    """PURE: the machines entry for one person from the directory's records. See the module docstring."""
    from content import directory_machine as dm  # noqa: PLC0415
    records = [r for r in records if isinstance(r, dict) and dm.same_address(r.get("person"), person)]
    machines = sorted((r for r in records if r.get("ytype") == dm.MACHINE_YTYPE),
                      key=lambda r: (str(r.get("joined_at") or ""), str(r.get("machine") or "")))
    agents = [r for r in records if r.get("ytype") == dm.AGENT_IDENTITY_YTYPE]
    names = [m.get("machine") for m in machines]
    # the availability record read for THIS person (its path is the person's), whatever spelling it carries
    avail = [dict(availability, ytype=dm.AVAILABILITY_YTYPE, person=person)] if availability is not None else []
    primary, source, note = dm.primary_of(machines + avail, person)
    notes = [note] if note else []
    out_machines = []
    for m in machines:
        addrs = [{"address": a.get("address"), "kind": "machine", "status": a.get("status"),
                  "added_at": a.get("added_at")} for a in dm.machine_address_entries(m)]
        addrs += [_agent_row(a) for a in agents if a.get("machine") == m.get("machine")]
        out_machines.append({"machine": m.get("machine"), "status": m.get("status"),
                             "primary": m.get("machine") == primary, "holds_root": dm.machine_holds_root(m),
                             "addresses": addrs})
    entry = {"person": person, "primary": primary, "primary_source": source, "machines": out_machines}
    orphans = [a for a in agents if a.get("machine") not in names]
    if orphans:
        notes.append(f"{len(orphans)} agent record(s) name a machine this person has no record of")
    if notes:
        entry["notes"] = notes
    return entry


def _list_person_machines(ctx: Any, name: str, *, deployment: dict, persons: Optional[list] = None) -> dict:
    with directory_cache.pinned():          # every open in this call is one snapshot, its root read once
        return _list_person_machines_pinned(ctx, name, deployment=deployment, persons=persons)


def _list_person_machines_pinned(ctx: Any, name: str, *, deployment: dict, persons: Optional[list] = None) -> dict:
    """Every person the directory's B1 records name (or only `persons`, root addresses), each with their machines
    (the primary marked, `holds_root`, each machine's addresses: EVERY one of the machine's own, then its agents'), as
    `{tool, status: "ok"|"routed", reason?, actants: [{person, handle?, display?, primary, primary_source,
    machines: [{machine, status, primary, holds_root, addresses: [{address, kind: "machine"|"agent", status,
    added_at? (machine), agent?, environment?, reports_to?, responsible?}]}], notes?, unreadable?}]}`.

    A directory that cannot be read is `routed` with the reason, never an empty list. One person whose
    availability record cannot be read is listed with `unreadable` and no primary; the others are unaffected."""
    from content import directory_machine as dm  # noqa: PLC0415
    if persons is not None and (not isinstance(persons, list) or not all(isinstance(p, str) for p in persons)):
        return {"tool": name, "status": "routed", "reason": "persons must be a list of root addresses"}
    stack = getattr(ctx.stack, "raw", ctx.stack)
    try:
        book = directory_book(stack, deployment)
        records = list(dm.directory_records(book))
    except DirectoryUnavailable as exc:
        return {"tool": name, "status": "routed", "reason": str(exc)}
    except Exception as exc:  # noqa: BLE001
        return {"tool": name, "status": "routed",
                "reason": f"the directory could not be read ({type(exc).__name__}: {exc})"}
    found: list = []
    for r in records:
        p = r.get("person") if r.get("ytype") in (dm.MACHINE_YTYPE, dm.AGENT_IDENTITY_YTYPE) else None
        if isinstance(p, str) and not any(dm.same_address(p, q) for q in found):
            found.append(p)
    if persons is None:
        wanted = found
    else:
        # a person asked for under another ss58 spelling is the person the records name (their availability path
        # is keyed by that spelling); one key asked for twice is listed once
        wanted = []
        for p in persons:
            canon = next((q for q in found if dm.same_address(q, p)), p)
            if not any(dm.same_address(canon, w) for w in wanted):
                wanted.append(canon)
    actants = []
    for person in wanted:
        handle, display = _handle_display(stack, deployment, person)
        try:
            avail, why = _availability(book, person, handle, found), None
        except Exception as exc:  # noqa: BLE001
            avail, why = None, f"the availability record could not be read ({type(exc).__name__}: {exc})"
        try:
            entry = actant_machines(records, person, avail)
        except Exception as exc:  # noqa: BLE001
            entry = {"person": person, "primary": None, "primary_source": None, "machines": []}
            why = f"{type(exc).__name__}: {exc}"
        if why:
            # never a guessed primary when the record that names it could not be read
            entry.update({"primary": None, "primary_source": None, "unreadable": why})
            for m in entry["machines"]:
                m["primary"] = False
        if handle:
            entry["handle"] = handle
        if display:
            entry["display"] = display
        actants.append(entry)
    return {"tool": name, "status": "ok", "actants": actants}


@tool("list_person_machines")
def list_person_machines(ctx: Any, *, deployment: dict, persons: Optional[list] = None) -> dict:
    """The machines of every person in the directory (see `_list_person_machines`)."""
    return _list_person_machines(ctx, "list_person_machines", deployment=deployment, persons=persons)


@tool("list_actant_machines")
def list_actant_machines(ctx: Any, *, deployment: dict, persons: Optional[list] = None) -> dict:
    """DEPRECATED alias of `list_person_machines`, kept for one release: the same answer, its `tool` field still
    says `list_actant_machines` so a caller that checks it keeps working."""
    return _list_person_machines(ctx, "list_actant_machines", deployment=deployment, persons=persons)
