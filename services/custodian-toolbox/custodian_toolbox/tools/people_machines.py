"""Phase 1 of docs/actants-and-invites-design.md (§3, "Migration of what exists"; §10 row F): People and Machines as
a DERIVED, READ-ONLY view of the identity directory, for the custodian console (mnem-cloud's People and Machines
pages read this tool).

`list_people_and_machines` answers, from what the directory already holds and nothing new:

* **People**: one row per person, a pending person (active, no address yet) included. A person is the 2.x identity
  document behind the person pointer, read from both path families through mnem-core's read-both
  `IdentityDirectory` (PR A): where the two copies differ the most restrictive value wins and a finding is reported.
  A person known only from a 1.x per-address record (a directory that was never migrated) is listed too, with no
  handle. Shown by slug, else full name, else the handle. `addresses` are the ones the identity lists;
  `record_addresses` are the ones attributed to the person only through a machine or agent record.
* **Machines**: one row per address (an actant). The owner is the identity whose `addresses[]` lists the address:
  that wins (`resolve()` follows it). A machine or agent address no identity lists is attributed through its
  record's owner (the person's root address today, or a `machine` 1.3.0 `owner.handle` when PR B's record is
  present) and marked so. An owner the records disagree on and an address two identities list are NO owner, each
  with a finding. An address two records list (two machines, or a machine and an agent) is CONTESTED: a finding,
  no record's name or kind is shown, and its owner is the identity's when an identity lists it (identity.addresses[]
  wins), else no one. The `machine` record (both families merged by
  `content.directory_machine.directory_records`: the stricter status and kind) gives the name and kind; an address
  no record lists is a machine of unknown kind. A record with no `kind` reads as a workstation that **no custodian
  has ticked** (`kind_source: "absent"`, §7.7 item 2), so the console can ask for the tick. Shown by nickname (the
  address row's `device`), else the machine record's name, else the address.
* **Status, most restrictive wins.** A machine row's `status` is the stricter of the identity's address row, the
  machine record's entry for the address, and the machine (or agent) record's own status; each is also given as is,
  and a disagreement is a finding; a contested address folds in EVERY claimant's entry and record status, so it is
  never more active than its strictest claimant. `person_status` is the owner's: the stricter of their identity's
  status and their pointer's (a person merged into someone else, pointer `retired`, has no active machine).
  `effective_status` is the stricter of the two, and only the exact value `active` means active: a null
  `effective_status` (no source carries a status) is NOT active.

READ ONLY. The book is read through `directory_cache.directory_snapshot` (the loaded book reused while its anchored root
is unchanged; see that module), which has no write verb; the identity directory is given a
transport whose write and blob-upload REFUSE, nothing is anchored, nothing is seated. A directory that cannot be read
is `routed` with the reason, never an empty list.

THIS RETURNS PERSONAL DATA (full names, emails, slugs) to the custodian's own console session, as `directory_people`
does. Nothing here logs a value; an error names its type."""
from __future__ import annotations

from typing import Any, Iterable, Optional

from ..directory_cache import directory_snapshot as directory_book  # a READ-ONLY snapshot; tests swap this seam
from ..registry import tool
from .machines import DirectoryUnavailable

TOOL = "list_people_and_machines"

#: The kind `machine` 1.3.0 adds (PR B): read when present, before mnem-core's `MACHINE_KINDS` lists it.
UNCLASSIFIED = "unclassified"

#: One order over every status word a machine row can carry (address rows, machine entries, machines, agents,
#: people). Higher is stricter; a word not listed is stricter than all of them (fail closed).
_RANK = {"active": 0, "pending": 1, "suspended": 2, "retired": 2, "rotated": 2, "revoked": 3}


def known_kinds() -> tuple:
    """mnem-core's `MACHINE_KINDS`, plus `unclassified` until mnem-core lists it. Any other value reads as
    `unclassified` (never interactive) with a finding."""
    from content import directory_machine as dm  # noqa: PLC0415
    return tuple(dm.MACHINE_KINDS) + (() if UNCLASSIFIED in dm.MACHINE_KINDS else (UNCLASSIFIED,))


def stricter(statuses: Iterable[Any]) -> Optional[str]:
    """The most restrictive of `statuses` (None ignored; ties: the first). None when none is given."""
    out = None
    for s in statuses:
        if s is None:
            continue
        if out is None or _RANK.get(s, len(_RANK)) > _RANK.get(out, len(_RANK)):
            out = s
    return out


class ReadOnlyDirectory(RuntimeError):
    """Raised by the read-only transport if anything tries to write: this tool never writes."""


def _refuse(*_a: Any, **_k: Any) -> Any:
    raise ReadOnlyDirectory(f"{TOOL} is read only: a write was attempted")


def _open(stack: Any, deployment: dict) -> tuple:
    """`(paths, people, book)`: the directory book's leaf paths, a read-both `IdentityDirectory` over it whose
    transport cannot write, and the book itself (for the machine records). A seam: tests swap it."""
    from content import directory_identity as di  # noqa: PLC0415
    db = directory_book(stack, deployment)
    t = di.databook_transport(db, signer=None)
    people = di.IdentityDirectory(di.Transport(read=t.read, write=_refuse, put_blob=_refuse, read_kuri=t.read_kuri),
                                  key=db.key, genesis=deployment.get("genesis") or "",
                                  deployment=deployment.get("deployment_name") or "")
    return list(db.leaf_map()), people, db


def _person_display(doc: dict, handle: Optional[str]) -> tuple:
    from content import directory_identity as di  # noqa: PLC0415
    if doc.get("slug"):
        return doc["slug"], "slug"
    name = di.person_name(doc)
    if name:
        return name, "full_name"
    return handle, "handle"


def _kind(rec: Optional[dict], findings: list) -> tuple:
    """`(kind, kind_source)`: `"record"` (the record names it), `"absent"` (no `kind`: reads as a workstation no
    custodian ticked), `"no_machine_record"` (kind unknown)."""
    if rec is None:
        return None, "no_machine_record"
    k = rec.get("kind")
    if k is None:
        return "workstation", "absent"
    if k not in known_kinds():
        findings.append({"kind": "machine_kind_unknown", "machine": rec.get("machine")})
        return UNCLASSIFIED, "record"
    return k, "record"


def _record_owner(rec: dict, root_handle: dict) -> tuple:
    """`(handle or None, disagrees)`: who a machine or agent record names as its owner, as a handle. A 1.3.0
    `owner.handle` (PR B) is read as is; otherwise the owner's root address is followed to the identity listing it.
    A record whose two copies disagree on the owner (`owner_disagrees`) has none."""
    from content import directory_machine as dm  # noqa: PLC0415
    if rec.get("owner_disagrees"):
        return None, True
    owner = rec.get("owner")
    if isinstance(owner, dict) and isinstance(owner.get("handle"), str):
        return owner["handle"], False
    o = dm.owner_of(rec) if rec.get("ytype") == dm.MACHINE_YTYPE else (
        ("person", rec["person"]) if isinstance(rec.get("person"), str) else None)
    if o is None or o[0] != "person":
        return None, False
    return root_handle.get(dm.address_key(o[1])), False


def _merge_agents(agents: list, findings: list) -> list:
    """One agent record per `uuid` (an agent filed under both path families is one agent): where the copies differ,
    the stricter status, and a finding."""
    out: list = []
    where: dict = {}
    for a in agents:
        u = a.get("uuid")
        if isinstance(u, str) and u in where:
            i = where[u]
            if out[i] != a:
                findings.append({"kind": "agent_copies_differ", "agent": a.get("agent")})
                if a.get("address") != out[i].get("address"):
                    # the second copy names another address: that address gets its own row (never dropped)
                    findings.append({"kind": "agent_copies_differ_in_address", "agent": a.get("agent")})
                    out.append(a)
                    continue
                out[i] = dict(out[i], status=stricter([out[i].get("status"), a.get("status")]))
            continue
        if isinstance(u, str):
            where[u] = len(out)
        out.append(a)
    return out


def derive(paths: list, people: Any, records: list) -> dict:
    """PURE over its inputs (the leaf paths, a read-both directory, the merged machine records): the People and
    Machines view. See the module docstring for the shape's rules."""
    from content import directory_identity as di  # noqa: PLC0415
    from content import directory_machine as dm  # noqa: PLC0415

    findings: list = []
    people_rows: list = []
    owner_of_addr: dict = {}             # address key -> handle (identity.addresses[] wins); None: two identities
    row_of_addr: dict = {}               # address key -> the identity's row for it
    for handle in di.handles_in(paths):
        pointer, doc = people.actant(handle), people.identity(handle)
        if doc is None:
            findings.append({"kind": "pointer_without_identity", "handle": handle})
            continue
        status = doc.get("status") or "active"
        rows = [a for a in doc.get("addresses") or [] if isinstance(a, dict) and isinstance(a.get("address"), str)]
        display, source = _person_display(doc, handle)
        people_rows.append({
            "handle": handle, "display": display, "display_source": source, "slug": doc.get("slug"),
            "full_name": di.person_name(doc), "email": doc.get("email"), "status": status,
            "pending": status == "active" and not rows,
            # merged into someone else (directory_merge_people): a kept record, never a current person
            "retired": (pointer or {}).get("status") == "retired",
            "addresses": [a["address"] for a in rows], "record_addresses": [], "updated_at": doc.get("updated_at")})
        for a in rows:
            k = dm.address_key(a["address"])
            if k in owner_of_addr and owner_of_addr[k] != handle:
                if owner_of_addr[k] is not None:
                    findings.append({"kind": "address_in_two_identities", "address": a["address"]})
                owner_of_addr[k] = None              # two owners is no owner
                continue
            owner_of_addr[k], row_of_addr[k] = handle, a
    person_by_handle = {p["handle"]: p for p in people_rows}

    # the machine and agent records (machines merged across the families by directory_records; agents here)
    claims: dict = {}                    # address key -> [(record, its machine entry or None)]
    roots: dict = {}                     # address key -> [machine names whose records it owns]
    agents: list = []
    legacy_1x: list = []
    for r in records:
        yt = r.get("ytype")
        if yt == dm.MACHINE_YTYPE:
            for e in dm.machine_address_entries(r):
                if isinstance(e.get("address"), str):
                    claims.setdefault(dm.address_key(e["address"]), []).append((r, e))
            o = dm.owner_of(r)
            if o and o[0] == "person" and not r.get("owner_disagrees"):
                roots.setdefault(dm.address_key(o[1]), []).append(r.get("machine"))
        elif yt == dm.AGENT_IDENTITY_YTYPE and isinstance(r.get("address"), str):
            agents.append(r)
        elif yt == dm.ACTANT_YTYPE and isinstance(r.get("address"), str):
            legacy_1x.append(r)
    for a in _merge_agents(agents, findings):
        claims.setdefault(dm.address_key(a["address"]), []).append((a, None))
    root_handle = {k: h for k, h in owner_of_addr.items() if h}

    def claim_of(k: str, address: str) -> tuple:
        """`(record, entry, contested)`: the one record listing the address, or none when two do. A contested
        address's claimants' statuses are folded in by `add_row` (`claims[k]`), never dropped."""
        mine = claims.get(k) or []
        if len(mine) > 1:
            findings.append({"kind": "address_in_two_records", "address": address})
            return None, None, True
        return (mine[0][0], mine[0][1], False) if mine else (None, None, False)

    machine_rows: list = []
    seen: set = set()

    def add_row(address: str, handle: Optional[str], owner_from: Optional[str], row: Optional[dict],
                rec: Optional[dict], entry: Optional[dict], contested: bool) -> None:
        k = dm.address_key(address)
        if k in seen:
            return
        seen.add(k)
        is_agent = rec is not None and rec.get("ytype") == dm.AGENT_IDENTITY_YTYPE
        machine = None if is_agent else rec
        kind, kind_source = _kind(machine, findings)
        address_status = (row or {}).get("status")
        entry_status = (entry or {}).get("status")
        record_status = (rec or {}).get("status")
        claimants = [s for r, e in (claims.get(k) or []) if contested
                     for s in ((e or {}).get("status"), r.get("status"))]
        status = stricter([address_status, entry_status, record_status, *claimants])
        if address_status is not None and (rec is not None or contested) and status != address_status:
            findings.append({"kind": "machine_status_differs_from_identity", "address": address})
        person = person_by_handle.get(handle) if handle else None
        person_status = stricter([person["status"], "retired" if person["retired"] else None]) if person else None
        out = {"address": address, "person": handle, "owner_from": owner_from,
               "status": status, "address_status": address_status, "entry_status": entry_status,
               "machine_status": record_status if machine is not None else None,
               "person_status": person_status, "effective_status": stricter([status, person_status]),
               "added_at": (row or {}).get("added_at") or (entry or {}).get("added_at"),
               "via": (row or {}).get("via"), "nickname": (row or {}).get("device"),
               "machine": (machine or {}).get("machine"),
               "kind": kind, "kind_source": "contested" if contested else kind_source,
               "holds_root": bool(machine and dm.machine_holds_root(machine)),
               "root_of": sorted(n for n in roots.get(k, []) if n),
               "record": "agent" if is_agent else ("machine" if machine is not None else None)}
        if is_agent:
            out.update({"agent": rec.get("agent"), "machine": rec.get("machine"), "agent_status": record_status,
                        "kind": None, "kind_source": "agent"})
        if out["nickname"]:
            out["display"], out["display_source"] = out["nickname"], "nickname"
        elif out["record"] == "machine" and out["machine"]:
            out["display"], out["display_source"] = out["machine"], "machine_name"
        else:
            out["display"], out["display_source"] = address, "address"
        # identity.addresses[] wins; a record naming another owner is a finding, never a guess
        if rec is not None and handle is not None and owner_from == "identity":
            named, disagrees = _record_owner(rec, root_handle)
            if disagrees or (named is not None and named != handle):
                findings.append({"kind": "machine_owner_differs", "address": address})
        machine_rows.append(out)

    for p in people_rows:
        for a in p["addresses"]:
            k = dm.address_key(a)
            if k in seen:
                continue
            owner = owner_of_addr.get(k)
            rec, entry, contested = claim_of(k, a)
            add_row(a, owner, "identity" if owner else None, row_of_addr.get(k) if owner else None,
                    rec, entry, contested)

    # addresses only a machine or agent record lists: attributed through the record's owner, and marked
    for k, mine in claims.items():
        address = mine[0][0]["address"] if mine[0][1] is None else mine[0][1]["address"]
        if k in seen:
            continue
        findings.append({"kind": "address_in_record_only", "address": address})
        rec, entry, contested = claim_of(k, address)
        named = None
        if rec is not None:
            named, disagrees = _record_owner(rec, root_handle)
            if disagrees:
                findings.append({"kind": "machine_owner_differs", "address": address})
        person = person_by_handle.get(named) if named is not None else None
        if named is not None and person is None:
            findings.append({"kind": "record_owner_not_in_directory", "address": address})
            named = None
        add_row(address, named, "record" if named else None, None, rec, entry, contested)
        if person is not None:
            person["record_addresses"].append(address)
            person["pending"] = False

    # a person known only from a 1.x per-address record (a directory never migrated): listed, with no handle
    for r in legacy_1x:
        addrs = [r["address"]] + [a for a in r.get("addresses") or [] if isinstance(a, str)]
        if any(dm.address_key(a) in seen for a in addrs):
            continue
        name = r.get("display_name") or None
        status = "active" if r.get("status") == "active" else "revoked"     # 1.x: active or retired
        people_rows.append({"handle": None, "legacy_address": r["address"],
                            "display": name or r["address"], "display_source": "legacy_name" if name else "address",
                            "slug": None, "full_name": name, "email": None, "status": status, "pending": False,
                            "retired": r.get("status") != "active", "addresses": addrs, "record_addresses": [],
                            "updated_at": None})
        for a in addrs:
            row = {"status": status}
            add_row(a, None, "legacy_1x", row, None, None, False)
            machine_rows[-1].update(person_status=status, effective_status=stricter([status]))

    return {"people": people_rows, "machines": machine_rows, "findings": findings}


@tool(TOOL)
def list_people_and_machines(ctx: Any, *, deployment: dict) -> dict:
    """`{tool, status: "ok"|"routed", read_only: True, reason?, people: [...], machines: [...], findings: [...]}`.

    people: `{handle (None for a 1.x-only person), display, display_source: "slug"|"full_name"|"handle"|
    "legacy_name"|"address", slug, full_name, email, status, pending, retired, addresses: [the identity's],
    record_addresses: [attributed only through a machine or agent record], updated_at, legacy_address? (1.x only)}`.
    machines: `{address, person (handle or None), owner_from: "identity"|"record"|"legacy_1x"|None, status (the
    stricter of the three below), address_status (the identity's row), entry_status (the machine record's entry),
    machine_status, agent_status? (agents), person_status, effective_status (the stricter of status and
    person_status; only "active" is active, and null is NOT active), added_at, via, nickname, display, display_source: "nickname"|"machine_name"|"address", record:
    "machine"|"agent"|None, machine, kind, kind_source: "record"|"absent"|"no_machine_record"|"agent"|"contested",
    holds_root, root_of: [machine names whose records this address owns], agent?}`.
    findings: every disagreement between the two copies and every attribution that was not straightforward
    (`{kind, handle|address|machine|agent}`), never a value."""
    from content import directory_machine as dm  # noqa: PLC0415
    stack = getattr(ctx.stack, "raw", ctx.stack)
    try:
        paths, people, book = _open(stack, deployment)
        core_findings: list = []
        records = list(dm.directory_records(book, findings=core_findings))
        out = derive(paths, people, records)
    except DirectoryUnavailable as exc:
        return {"tool": TOOL, "status": "routed", "read_only": True, "reason": str(exc)}
    except Exception as exc:  # noqa: BLE001
        return {"tool": TOOL, "status": "routed", "read_only": True,
                "reason": f"the directory could not be read ({type(exc).__name__})"}
    findings = people.drain_findings() + core_findings + out["findings"]
    return {"tool": TOOL, "status": "ok", "read_only": True, "people": out["people"], "machines": out["machines"],
            "findings": findings}
