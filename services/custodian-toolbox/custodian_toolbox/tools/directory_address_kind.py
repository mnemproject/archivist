"""`directory_address_kind`: what an address IS, from the directory only (organization build plan, Q2).

The rule Q2 says an agent address is never an actant of a namespace channel. The Reading Room cannot tell whether an
address is an agent (a whoami has no kind and is sealed to its owner), so it asks here. The answer comes from the
custodian's directory databook and never from a key.

READ ONLY. No signer, nothing written, nothing anchored. The custodian's hand reads the directory book, as
`directory_resolve` and `list_actant_machines` do. An answer carries a HANDLE, a machine name and kind,
addresses (public on the chain) and statuses. Never a name, an email, a profile, a device label, a spec or a
fingerprint: nothing sealed or personal leaves this module. (The signed address-kind lane, `address_kind_ask`, adds a
`slug` and a `nickname` of its own, from the directory, for an active co-seated person or machine; this tool does not.)

WHERE EACH CLAIM COMES FROM (one listing of the directory serves the whole batch; each identity document is fetched once):
  * identity: `IdentityDirectory.resolve` (the 2.0 address entry -> actant -> the identity document's address row);
    a 1.x actant leaf (`address` / `addresses`) is read as a person with no handle, only when the identity has
    nothing;
  * machine: a `machine` record's addresses (`addresses[]`, or a 1.0.0 `machine_address`); its owner is a person,
    named by root address (records filed before machine 1.3.0) or by handle (1.3.0), and its `machine_kind` is read
    as `directory_machine.kind_of` reads it (absent: workstation; `unclassified` until the custodian ticks it). A
    department-owned record is IGNORED (departments are gone, docs/actants-and-invites-design.md §0);
  * agent: an `agent_identity` record's `address`, with its host machine, its `responsible` person and `reports_to`.

A machine or agent claim is more specific than the identity claim, which only says "this is one of that person's
addresses" (a person's identity may list their machines' and agents' addresses). So the more specific claim names
the kind, and it must agree with the identity claim about WHO the person is. Any two claims that disagree make the
answer `conflict`, listing both; this module never picks one.

`unknown` means the directory does not know the address: the caller must read it as "cannot tell", never as "not an
agent". A directory that could not be read is `routed` for the whole call, never `unknown`.

STATUS. A pending, revoked or rotated address (the identity row) answers that status, else a retired address, machine or
agent (a retired host machine retires its addresses and agents) answers `retired`, else `active`. The kind is
answered all the same. `person_status` is the person's own status (active, suspended, revoked, retired)."""
from __future__ import annotations

import hashlib
from typing import Any, Optional

from ..registry import tool
from .machines import DirectoryUnavailable, directory_book

MAX_ADDRESSES = 200
KINDS = ("person", "machine", "agent", "unknown", "conflict")


def _people(db: Any, deployment: dict) -> Any:
    """The identity directory over the opened book. A seam: tests swap it."""
    from content import directory_identity as di  # noqa: PLC0415
    return di.IdentityDirectory(di.databook_transport(db, signer=None), key=db.key,
                                genesis=deployment["genesis"], deployment=deployment["deployment_name"])


def canonical(address: Any) -> Optional[str]:
    """The prefix-42 spelling of a key address given under any ss58 prefix or as `0x` + 64 hex, else None. The
    directory's identity entries are filed under that one spelling only."""
    from content import directory_machine as dm  # noqa: PLC0415
    if not dm.is_key_address(address):
        return None
    key = dm.address_key(address)
    if key.startswith("raw:"):
        return None
    body = bytes([42]) + bytes.fromhex(key)
    raw = body + hashlib.blake2b(b"SS58PRE" + body, digest_size=64).digest()[:2]
    n, out = int.from_bytes(raw, "big"), ""
    while n:
        n, r = divmod(n, 58)
        out = dm._B58[r] + out
    return "1" * (len(raw) - len(raw.lstrip(b"\0"))) + out


class _World:
    """One directory read: its machine/agent/legacy records and a cache of identity resolutions."""

    def __init__(self, db: Any, people: Any, records: list):
        from content import directory_machine as dm  # noqa: PLC0415
        self.dm, self.people = dm, people
        self.machines = [r for r in records if isinstance(r, dict) and r.get("ytype") == dm.MACHINE_YTYPE]
        self.agents = [r for r in records if isinstance(r, dict) and r.get("ytype") == dm.AGENT_IDENTITY_YTYPE]
        self.legacy = [r for r in records if isinstance(r, dict) and r.get("ytype") == dm.ACTANT_YTYPE
                       and isinstance(r.get("address"), str)]
        self._resolved: dict = {}
        self._docs: dict = {}
        inner = getattr(people, "identity", None)
        if callable(inner):                          # one fetch + unseal per person, however many addresses
            def identity(handle, _inner=inner):
                if handle not in self._docs:
                    self._docs[handle] = _inner(handle)
                return self._docs[handle]
            people.identity = identity

    def resolve(self, address: Any) -> Optional[dict]:
        c = canonical(address)                       # any spelling of the key finds the same entry
        if c is None:
            return None
        if c not in self._resolved:
            self._resolved[c] = self.people.resolve(c)
        return self._resolved[c]

    def handle_of(self, root: Any) -> Optional[str]:
        r = self.resolve(root)
        return r["handle"] if r else None

    def machine_named(self, person: Any, name: Any) -> Optional[dict]:
        return next((m for m in self.machines if m.get("machine") == name and isinstance(m.get("person"), str)
                     and self.dm.same_address(m.get("person"), person)), None)


def _identity_claim(w: _World, address: str) -> Optional[dict]:
    r = w.resolve(address)
    if r is None:
        return None
    doc = r.get("identity") or {}
    return {"kind": "person", "handle": r["handle"], "status": r.get("status") or "active",
            "person_status": doc.get("status", "active"), "_src": "identity"}


def _machine_claims(w: _World, address: str) -> list:
    dm, out = w.dm, []
    for m in w.machines:
        entry = next((e for e in dm.machine_address_entries(m)
                      if isinstance(e.get("address"), str) and dm.same_address(e["address"], address)), None)
        if entry is None:
            continue
        who = dm.owner_of(m)
        if who is None:
            continue
        retired = m.get("status") != "active" or entry.get("status") != "active"
        c = {"kind": "machine", "machine": m.get("machine"), "machine_kind": dm.kind_of(m),
             "status": "retired" if retired else "active", "_src": "machine"}
        if who[0] == "department":
            continue                          # departments are gone (§0): their machine records are ignored
        if who[0] == "handle":                # machine 1.3.0: owned by handle; `person` is only the old-path key
            c.update(owner={"handle": who[1]}, handle=who[1], _root=m.get("person"))
        else:
            c.update(owner={"person": who[1]}, person=who[1], _root=who[1])
            h = w.handle_of(who[1])
            if h:
                c["handle"] = h
        out.append(c)
    return out


def _agent_claims(w: _World, address: str) -> list:
    dm, out = w.dm, []
    for a in w.agents:
        if not (isinstance(a.get("address"), str) and dm.same_address(a["address"], address)):
            continue
        host = w.machine_named(a.get("person"), a.get("machine"))
        retired = a.get("status") != "active" or (host is not None and host.get("status") != "active")
        c = {"kind": "agent", "_agent": a.get("agent"), "status": "retired" if retired else "active", "_src": "agent",
             "person": a.get("person"), "_root": a.get("person"), "machine": a.get("machine"),
             "responsible": a.get("responsible"), "reports_to": a.get("reports_to")}
        h = w.handle_of(a.get("person"))
        if h:
            c["handle"] = h
        out.append(c)
    return out


def _legacy_claims(w: _World, address: str) -> list:
    dm = w.dm
    return [{"kind": "person", "status": "active", "person_status": r.get("status", "active"), "_src": "actant-1",
             "_root": r["address"]}
            for r in w.legacy
            if any(isinstance(x, str) and dm.same_address(x, address)
                   for x in [r["address"], *(r.get("addresses") if isinstance(r.get("addresses"), list) else [])])]


def _same_slot(a: dict, b: dict) -> bool:
    keys = ("kind", "machine", "owner", "person", "responsible", "reports_to", "_agent")
    return all(a.get(k) == b.get(k) for k in keys)


def _public(c: dict) -> dict:
    return {k: v for k, v in c.items() if not k.startswith("_") and v is not None}


def _answer(w: _World, address: str) -> dict:
    dm = w.dm
    ident = _identity_claim(w, address)
    specific: list = []
    for c in _machine_claims(w, address) + _agent_claims(w, address):
        if not any(_same_slot(c, s) for s in specific):
            specific.append(c)
    # 1.x leaves count only when the identity has nothing; two leaves of two people are a disagreement
    legacy: list = []
    if ident is None:
        for c in _legacy_claims(w, address):
            if not any(dm.same_address(c["_root"], x["_root"]) for x in legacy):
                legacy.append(c)
    if not specific and not legacy and ident is None:
        return {"kind": "unknown", "status": "unknown",
                "reason": "the directory does not know this address: cannot tell what it is"}
    problems = []
    if len(specific) > 1:
        problems.append("two records claim this address as different things")
    elif len(legacy) > 1:
        problems.append("two 1.x records give this address to different people")
    elif specific and ident is not None:
        c = specific[0]
        if c.get("handle") != ident["handle"]:
            problems.append("the identity lists this address under one person and its record names another"
                            if c.get("handle") else
                            "the identity lists this address under a person its record's person cannot be tied to")
    elif specific and legacy:
        c = specific[0]
        if not dm.same_address(c.get("_root"), legacy[0]["_root"]):
            problems.append("a 1.x record gives this address to a person other than its machine or agent record's")
    if problems:
        claims = specific + ([ident] if ident else legacy)
        return {"kind": "conflict", "status": "conflict", "reason": problems[0] + ": cannot tell what it is",
                "claims": [_public(c) for c in claims]}
    if not specific:
        return _public(ident or legacy[0])
    c = dict(specific[0])
    if ident is not None:
        c["person_status"] = ident["person_status"]
        if ident["status"] != "active":
            c["status"] = ident["status"]     # a pending/revoked/rotated address answers that, and its kind too
    elif c.get("_root"):
        r = w.resolve(c["_root"])
        if r is not None:
            c["person_status"] = (r.get("identity") or {}).get("status", "active")
    return _public(c)


def _valid(address: Any) -> bool:
    from content import directory_machine as dm  # noqa: PLC0415
    return dm.is_key_address(address)


def address_kinds(ctx: Any, deployment: dict, addresses: list) -> dict:
    """`{address: answer}` for `addresses` from ONE directory read. Raises `DirectoryUnavailable`."""
    from content import directory_machine as dm  # noqa: PLC0415
    stack = getattr(ctx.stack, "raw", ctx.stack)
    stack = stack() if callable(stack) else stack
    db = directory_book(stack, deployment)
    try:
        records = list(dm.directory_records(db, addresses=[]))
        w = _World(db, _people(db, deployment), records)
        return {a: (_answer(w, a) if _valid(a) else
                    {"kind": "unknown", "status": "unknown", "reason": "not an address: cannot tell what it is"})
                for a in addresses}
    except DirectoryUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001
        raise DirectoryUnavailable(f"the directory could not be read ({type(exc).__name__})") from None


@tool("directory_address_kind")
def directory_address_kind(ctx: Any, *, deployment: dict, address: Optional[str] = None,
                           addresses: Optional[list] = None) -> dict:
    """What an address is, from the directory only. One of `address` (a string) or `addresses` (a list of at most
    200, one listing of the directory).

    Single: `{tool, status: "done", address, answer}`. Batch: `{tool, status: "done", answers: {address: answer}}`.
    Not done: `{tool, status: "routed", reason}` (bad input, or a directory that could not be read; never an empty
    answer).

    `answer` = `{kind: person|machine|agent|unknown|conflict, status, handle?, person?, machine?,
    machine_kind?, owner?, responsible?, reports_to?, person_status?, reason?, claims?}`:
      * person: `handle`, `status` (active|revoked|rotated), `person_status`;
      * machine: `owner: {person: <root address>}` (a record filed before machine 1.3.0) with `person` (that root)
        and `handle` when the directory ties the root to a person, or `owner: {handle: <handle>}` (1.3.0) with
        `handle`; `machine`, `machine_kind` (workstation, cloud_vm, cloud_run or unclassified);
      * agent: `handle` and `person` (the responsible person), `responsible`, `machine` (its host), `reports_to`;
      * `status` is pending/revoked/rotated (the identity row), else retired (the address, its machine or the agent), else
        active; the kind is answered whatever the status;
      * conflict: `status: "conflict"`, `claims: [...]` each shaped like an answer, never a guess;
      * unknown: `status: "unknown"`. READ IT AS "CANNOT TELL", NEVER AS "NOT AN AGENT"."""
    name = "directory_address_kind"
    if (address is None) == (addresses is None):
        return {"tool": name, "status": "routed", "reason": "give exactly one of `address` or `addresses`"}
    if address is not None:
        if not isinstance(address, str):
            return {"tool": name, "status": "routed", "reason": "`address` must be a string"}
        wanted = [address]
    else:
        if not isinstance(addresses, list) or not all(isinstance(a, str) for a in addresses):
            return {"tool": name, "status": "routed", "reason": "`addresses` must be a list of strings"}
        wanted = list(dict.fromkeys(addresses))
        if len(wanted) > MAX_ADDRESSES:
            return {"tool": name, "status": "routed", "reason": f"at most {MAX_ADDRESSES} addresses per call"}
    try:
        got = address_kinds(ctx, deployment, wanted)
    except DirectoryUnavailable as exc:
        return {"tool": name, "status": "routed", "reason": str(exc)}
    if address is not None:
        return {"tool": name, "status": "done", "address": address, "answer": got[address]}
    return {"tool": name, "status": "done", "answers": got}
