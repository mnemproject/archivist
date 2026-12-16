"""The seat MODEL, the people x namespaces MATRIX and the VALIDATOR (the directory plan, §2 and §6.2; no departments,
actants-and-invites design §0).

One model, two sources:

* `intended_model(blueprint)`: the seats a blueprint declares (holders are blueprint keys, no addresses). A person's
  namespace seats are the GRANTS the custodian puts on their invite; nothing is granted by placement.
* `observed_model(blueprint, ...)`: the same shape read off the CHAIN: `list_namespace_seats` (who sits on each
  namespace's channel), `list_actant_machines` (each person's machines, their addresses and agents),
  `IdentityDirectory.resolve` (address -> handle) and the books' seats (`list_book_access`). Membership is never stored
  on the person: it is the seats, rolled up from every address of theirs to the person (the matrix).

`matrix(model)` computes who holds a seat on which namespace. `validate(model, intended=None)` reports violations:

| code | meaning |
|---|---|
| `agent_namespace_actant` | an agent holds an actant seat on a namespace channel (Q2: never) |
| `machine_namespace_seat` | (blueprint) a workstation's OWN seats name a namespace; a person's workstation holds the person's seats |
| `headless_machine_namespace_actant` | a headless machine (`cloud_vm`, `cloud_run`) is an actant of a namespace (blueprint or chain; O18′: a listener at most) |
| `machine_beyond_person` | a headless machine listening to a namespace outside its person's reach (a listener inside it is allowed, O18′) |
| `agent_namespace_listener` | (warning) an agent is a listener of a namespace channel |
| `book_outside_namespace` | a seat on a book whose namespace the holder has no seat in or under |
| `grant_without_seat` | a namespace seat the blueprint grants a person that the chain lacks (an info until they join) |
| `seat_without_person` | a seat held by an address that is no person, machine or agent we know |
| `seat_missing` | a book seat the blueprint declares that the chain lacks (an info while the holder has no address yet) |
| `seat_not_in_blueprint` | (warning) a seat on chain the blueprint does not declare, or held by someone it does not name |
| `seat_tier_above_blueprint` | read access turned into write access on chain |
| `seat_after_residency_end` | a seat left in an ended residency (access ends totally, O8) |
| `agent_beyond_person` | an agent listening where its person has no seat |
| `namespace_unreadable` | (warning) a namespace whose seats could not be read |
| `person_without_namespace` | (warning) a person granted no namespace seat: their invite would grant nothing |
| `duty_cannot_write` / `duty_cannot_seat` / `duty_only_seats` / `duty_not_distinct` | a separation-of-duties rule of the blueprint is broken |

READ ONLY and pure: the readers are passed in (the toolbox's own tools, or doubles), nothing is written.
"""
from __future__ import annotations

from typing import Any, Callable, Iterable, Optional

ERROR, WARNING, INFO = "error", "warning", "info"
RANK = {"actant": 2, "listener": 1}


# ---- the model --------------------------------------------------------------------------------------------------

def _seat(holder: str, on: dict, tier: str, address: Optional[str] = None) -> dict:
    out = {"holder": holder, "on": dict(on), "tier": tier}
    if address:
        out["address"] = address
    return out


def _base(bp: dict, source: str) -> dict:
    return {"source": source, "blueprint": bp["name"],
            "namespaces": {n["path"]: {"parent": n["parent"], "display": n["display"],
                                       "ended": n["meta"].get("status") == "ended"} for n in bp["namespaces"]},
            "books": {b["name"]: {"namespace": b["namespace"], "kind": b["kind"]} for b in bp["books"]},
            "holders": {}, "seats": [], "grants": [], "unknown_seats": [], "unreadable": [], "rules": list(bp["rules"]),
            # people whose only place was a residency that has ended (O8): no seat, and rightly none
            "ended_people": {k for r in bp["residencies"] if r["status"] == "ended" for k in r["residents"]
                             if not any(d["seats"] for d in bp["people"] if d["key"] == k)}}


def own_holder(m: dict) -> bool:
    """Whether a blueprint machine is a holder of its own, apart from its person: an agent, or a headless machine
    (`cloud_vm`, `cloud_run`), which has its own address and its own book seats. A person's workstation is not: its
    addresses roll up to the person. (A department owned the headless machines before; a person does now.)"""
    return bool(m["agent"]) or m["kind"] != "workstation"


def _declared_holders(bp: dict, model: dict) -> None:
    for d in bp["people"]:
        model["holders"][d["key"]] = {"kind": "person", "name": d["name"], "addresses": []}
    for m in bp["machines"]:
        kind = "agent" if m["agent"] else "machine"
        owner = dict(m["owner"])
        model["holders"][m["key"]] = {"kind": kind, "name": m["name"], "agent": m["agent"], "owner": owner,
                                      "machine_kind": m["kind"], "addresses": [m["address"]] if m["address"] else []}


def intended_model(bp: dict) -> dict:
    """What the blueprint declares. A person's namespace seats are the grants on their invite."""
    model = _base(bp, "blueprint")
    _declared_holders(bp, model)
    for d in bp["people"]:
        for s in d["seats"]:
            model["seats"].append(_seat(d["key"], s["on"], s["tier"]))
            if "namespace" in s["on"]:
                model["grants"].append({"person": d["key"], "path": s["on"]["namespace"], "tier": s["tier"]})
    for m in bp["machines"]:
        for s in m["seats"]:
            model["seats"].append(_seat(m["key"], s["on"], s["tier"]))
    return model


def observed_model(bp: dict, *, namespace_seats: dict, machines: dict, resolve: Callable[[str], Optional[dict]],
                   book_seats: Optional[dict] = None, handles: Optional[dict] = None,
                   machine_addresses: Optional[dict] = None, ignore: Iterable[str] = ()) -> dict:
    """The model as the CHAIN holds it.

    `namespace_seats`: `list_namespace_seats`'s answer. `machines`: `list_actant_machines`'s answer.
    `resolve(address) -> {"handle", "display"?} | None` (`IdentityDirectory.resolve`'s shape, reduced).
    `book_seats`: `{book_name: {"actants": [...], "listeners": [...]}}` (`list_book_access`, by the blueprint's names).
    `handles`: `{person_key: handle}` (what `directory_add_person` made); a person not named is matched on display name.
    `machine_addresses`: `{machine_key: [addresses]}` for the blueprint's agents and headless machines, which are their
    own holders (`own_holder`). `ignore`: addresses that are infrastructure (the custodian, service seats)."""
    model = _base(bp, "chain")
    _declared_holders(bp, model)
    ignore = set(ignore)
    by_handle = {h: k for k, h in (handles or {}).items()}
    by_name = {d["name"].strip().lower(): d["key"] for d in bp["people"]}
    index: dict = {}                               # address -> holder id
    placed_machine = {}
    for k, addrs in (machine_addresses or {}).items():
        for a in addrs:
            index[a] = k
            model["holders"][k]["addresses"].append(a)
            placed_machine[a] = k
    for m in bp["machines"]:
        if m["address"] and m["address"] not in index and own_holder(m):
            index[m["address"]] = m["key"]

    def person_key(handle: Optional[str], root: str, display: Optional[str]) -> str:
        if handle and handle in by_handle:
            return by_handle[handle]
        k = by_name.get((display or "").strip().lower())
        if k is not None and k not in (handles or {}) and not (handle and handle in by_handle):
            return k
        return handle or root

    for entry in machines.get("actants", []):
        who = person_key(entry.get("handle"), entry["person"], entry.get("display"))
        model["holders"].setdefault(who, {"kind": "person", "name": entry.get("display") or who, "addresses": []})
        model["holders"][who].setdefault("addresses", [])
        index.setdefault(entry["person"], who)
        if entry["person"] not in model["holders"][who]["addresses"]:
            model["holders"][who]["addresses"].append(entry["person"])
        for m in entry.get("machines", []):
            if m.get("status") not in (None, "active"):
                continue
            for a in m.get("addresses", []):
                if a.get("status") not in (None, "active"):
                    continue
                if a.get("kind") == "agent":
                    known = index.get(a["address"])
                    if known is None:                  # the blueprint's agent of this person with this name
                        known = next((m["key"] for m in bp["machines"] if m["agent"] and m["agent"] == a.get("agent")
                                      and m["owner"].get("person") == who), None)
                        if known is not None:
                            index[a["address"]] = known
                            model["holders"][known]["addresses"].append(a["address"])
                    if known is not None and model["holders"][known]["kind"] != "person":
                        model["holders"][known].setdefault("owner", {"person": who})
                        continue
                    aid = f"agent:{a['address']}"
                    model["holders"][aid] = {"kind": "agent", "name": a.get("agent") or aid, "agent": a.get("agent"),
                                             "owner": {"person": who}, "addresses": [a["address"]]}
                    index[a["address"]] = aid
                else:
                    index.setdefault(a["address"], who)
                    model["holders"][who]["addresses"].append(a["address"])

    def holder_of(address: str) -> Optional[str]:
        if address in index:
            return index[address]
        who = resolve(address)
        if who:
            k = person_key(who.get("handle"), address, who.get("display"))
            model["holders"].setdefault(k, {"kind": "person", "name": who.get("display") or k, "addresses": []})
            model["holders"][k]["addresses"].append(address)
            index[address] = k
            return k
        return None

    def take(on: dict, actants: Iterable[str], listeners: Iterable[str]) -> None:
        actants, listeners = list(actants), list(listeners)
        for tier, addrs in (("actant", actants), ("listener", [a for a in listeners if a not in actants])):
            for a in addrs:
                if a in ignore:
                    continue
                h = holder_of(a)
                if h is None:
                    model["unknown_seats"].append({"address": a, "on": dict(on), "tier": tier})
                else:
                    model["seats"].append(_seat(h, on, tier, a))

    root = bp["org"]["root"]
    model["unreadable"] = []
    for row in namespace_seats.get("namespaces", []):
        path = row.get("path")
        if path not in model["namespaces"]:
            if not (isinstance(path, str) and root and (path == root or path.startswith(root + "/"))):
                continue                                         # not this organization's (the founding two, others)
            model["namespaces"][path] = {"parent": None, "display": path, "ended": False, "extra": True}
        if row.get("unreadable"):
            model["unreadable"].append({"path": path, "why": row["unreadable"]})
            continue
        take({"namespace": path}, row.get("actants", []), row.get("listeners", []))
    for name, seats in (book_seats or {}).items():
        if name in model["books"]:
            take({"book": name}, seats.get("actants", []), seats.get("listeners", []))
    # the intent: the namespace seats the blueprint grants (so a grant with no seat can be told from a seat with none)
    model["grants"] = intended_model(bp)["grants"]
    return model


# ---- the matrix -------------------------------------------------------------------------------------------------

def matrix(model: dict) -> dict:
    """People x namespaces, computed from seats: a cell is filled when any seat held by the person (any of their
    addresses) is on that namespace's channel; the cell is the strongest tier. Several namespaces are several cells.
    Machines and agents are listed apart (`machines`), never as people."""
    paths = sorted(model["namespaces"])
    cells: dict = {}
    for s in model["seats"]:
        if "namespace" not in s["on"]:
            continue
        if model["holders"].get(s["holder"], {}).get("kind") != "person":
            continue                    # an agent's or a machine's own seat is shown against it, not the person
        who = s["holder"]
        cur = cells.setdefault(who, {})
        p = s["on"]["namespace"]
        if RANK[s["tier"]] > RANK.get(cur.get(p), 0):
            cur[p] = s["tier"]
    people = []
    for k, h in sorted(model["holders"].items()):
        if h["kind"] != "person":
            continue
        people.append({"key": k, "name": h.get("name"), "cells": dict(cells.get(k, {})),
                       "namespaces": sorted(cells.get(k, {})), "addresses": len(h.get("addresses", []))})
    machines = []
    for k, h in sorted(model["holders"].items()):
        if h["kind"] == "person":
            continue
        machines.append({"key": k, "kind": h["kind"], "name": h.get("name"), "owner": h.get("owner"),
                         "seats": [{"on": s["on"], "tier": s["tier"]} for s in model["seats"] if s["holder"] == k]})
    return {"namespaces": paths, "people": people, "machines": machines}


def render_matrix(m: dict) -> str:
    """A plain-text table (A = actant, L = listener) for a terminal or a note."""
    deps = m["namespaces"]
    width = max([len(p["key"]) for p in m["people"]] + [6])
    head = " " * width + "  " + " ".join(str(i + 1).rjust(2) for i in range(len(deps)))
    lines = [head]
    for p in m["people"]:
        row = " ".join(" " + {"actant": "A", "listener": "L"}.get(p["cells"].get(d), ".") for d in deps)
        lines.append(f"{p['key'].ljust(width)}  {row}")
    lines += ["", *[f"{i + 1:>2}  {d}" for i, d in enumerate(deps)]]
    return "\n".join(lines)


# ---- the validator ----------------------------------------------------------------------------------------------

def _v(code: str, severity: str, message: str, **where: Any) -> dict:
    return {"code": code, "severity": severity, "message": message, **{k: v for k, v in where.items() if v is not None}}


def _subtree(model: dict, root: str) -> set:
    return {p for p in model["namespaces"] if p == root or p.startswith(root + "/")}


def reach(model: dict, holder: str, _seen: frozenset = frozenset()) -> set:
    """The namespaces a holder may be given books in. A PERSON: where they have a seat (any tier) and below it. An
    agent, or a machine of a person: its PERSON's reach (an agent holds no more than its person; its own namespace
    seats never widen it)."""
    h = model["holders"].get(holder, {})
    owner = h.get("owner") or {}
    if "person" in owner:
        if owner["person"] in _seen | {holder}:
            return set()                                  # a loop in odd chain data reaches nothing
        return reach(model, owner["person"], _seen | {holder})
    out: set = set()
    for s in model["seats"]:
        if s["holder"] == holder and "namespace" in s["on"]:
            out |= _subtree(model, s["on"]["namespace"])
    return out


def validate(model: dict, intended: Optional[dict] = None) -> dict:
    """Every violation of the structural rules and of the blueprint's duty rules in `model`; with `intended` (the
    blueprint's own model) also the gaps between its grants and the seats. Returns `{ok, errors, violations}`;
    `ok` means no ERROR (warnings and infos are advice)."""
    out: list = []
    holders = model["holders"]
    blueprint_side = model.get("source") == "blueprint"
    for s in model["seats"]:
        h = holders.get(s["holder"], {})
        kind, on, tier = h.get("kind"), s["on"], s["tier"]
        who = s["holder"]
        if "namespace" in on:
            ns = on["namespace"]
            if kind == "agent" and tier == "actant":
                out.append(_v("agent_namespace_actant", ERROR,
                              f"agent {who} is an actant of {ns}: an actant governs everything below it, and agents "
                              f"are seated on books only", holder=who, on=on))
            elif kind == "agent":
                if ns not in reach(model, who):
                    out.append(_v("agent_beyond_person", ERROR, f"agent {who} listens to {ns}, where its person has no "
                                  f"seat", holder=who, on=on))
                out.append(_v("agent_namespace_listener", WARNING, f"agent {who} is a listener of {ns}; "
                              f"agents are seated on books", holder=who, on=on))
            elif kind == "machine" and h.get("machine_kind") not in (None, "workstation"):
                # a headless machine (O18', design §7.7 item 3): a namespace LISTENER by default, inside its person's
                # reach; never an actant of a namespace by a blueprint or the chain (only the custodian's own hand
                # may seat one, and the blueprint does not)
                if tier == "actant":
                    out.append(_v("headless_machine_namespace_actant", ERROR,
                                  f"machine {who} ({h['machine_kind']}) is an actant of {ns}: an actant governs "
                                  f"everything below it, and a headless machine is a listener of a namespace at "
                                  f"most", holder=who, on=on))
                elif ns not in reach(model, who):
                    out.append(_v("machine_beyond_person", ERROR,
                                  f"machine {who} ({h['machine_kind']}) listens to {ns}, where its person has no "
                                  f"seat", holder=who, on=on))
            elif kind == "machine" and blueprint_side and "person" in (h.get("owner") or {}):
                out.append(_v("machine_namespace_seat", ERROR,
                              f"machine {who} names a seat on {ns}; a person's workstation holds the person's seats "
                              f"(state it on the person)", holder=who, on=on))
        else:
            book = model["books"].get(on["book"])
            if book is None:
                continue
            if book["namespace"] not in reach(model, s["holder"]):
                out.append(_v("book_outside_namespace", ERROR,
                              f"{who} holds a seat on book {on['book']!r} in {book['namespace']}, which is outside "
                              f"everything {who} has a seat in", holder=who, on=on))
    for u in model.get("unreadable", []):
        out.append(_v("namespace_unreadable", WARNING, f"the seats of {u['path']} could not be read ({u['why']}); "
                      f"nothing is said about it", on={"namespace": u["path"]}))
    for u in model["unknown_seats"]:
        out.append(_v("seat_without_person", ERROR,
                      f"address {u['address']} holds a {u['tier']} seat on {next(iter(u['on'].values()))} and is no "
                      f"person, machine or agent we know", on=u["on"], address=u["address"]))
    if blueprint_side:
        granted = {p["person"] for p in model["grants"]}
        for k, h in sorted(holders.items()):
            if h["kind"] == "person" and k not in granted and k not in model["ended_people"]:
                out.append(_v("person_without_namespace", WARNING, f"{k} is granted no namespace seat, so their "
                              f"invite would grant nothing (they are not added)", holder=k))
    out.extend(_duties(model))
    if intended is not None:
        out.extend(_reconcile(model, intended))
    errors = [v for v in out if v["severity"] == ERROR]
    return {"ok": not errors, "errors": len(errors), "violations": out}


def _held(model: dict, holder: str) -> list:
    return [s for s in model["seats"] if s["holder"] == holder]


def _duties(model: dict) -> list:
    out: list = []
    for r in model["rules"]:
        kind, rid = r.get("rule"), r.get("id")
        if kind == "cannot_write":
            book_ns = model["books"].get(r["book"], {}).get("namespace")
            direct = any(s["on"] == {"book": r["book"]} and s["tier"] == "actant" for s in _held(model, r["holder"]))
            governs = [s["on"]["namespace"] for s in _held(model, r["holder"])
                       if s["tier"] == "actant" and "namespace" in s["on"] and book_ns
                       and (book_ns == s["on"]["namespace"] or book_ns.startswith(s["on"]["namespace"] + "/"))]
            if direct or governs:
                out.append(_v("duty_cannot_write", ERROR, f"rule {rid}: {r['holder']} may not write book "
                              f"{r['book']!r}, and " + ("holds an actant seat there" if direct else
                              f"is an actant of {governs[0]}, which governs it"), rule=rid, holder=r["holder"]))
        elif kind == "cannot_seat":
            hit = [s for s in _held(model, r["holder"]) if s["on"] == r["on"]
                   and (r.get("tier") is None or s["tier"] == r["tier"])]
            if hit:
                out.append(_v("duty_cannot_seat", ERROR, f"rule {rid}: {r['holder']} may hold no "
                              f"{r.get('tier') or 'seat'} on {next(iter(r['on'].values()))}", rule=rid,
                              holder=r["holder"]))
        elif kind == "only_seats":
            extra = [s for s in _held(model, r["holder"]) if s["on"].get("book") not in r["books"]]
            for s in extra:
                out.append(_v("duty_only_seats", ERROR, f"rule {rid}: {r['holder']} may be seated only on "
                              f"{', '.join(r['books'])}, and holds a {s['tier']} seat on "
                              f"{next(iter(s['on'].values()))}", rule=rid, holder=r["holder"], on=s["on"]))
        elif kind == "distinct":
            hs = r["holders"]
            seen: dict = {}
            for h in hs:
                info = model["holders"].get(h, {})
                for label, val in [("address", a) for a in info.get("addresses", [])] + \
                        ([("agent", info["agent"])] if info.get("agent") else []):
                    if val in seen and seen[val] != h:
                        out.append(_v("duty_not_distinct", ERROR,
                                      f"rule {rid}: {h} and {seen[val]} share the {label} {val!r}; each must be its "
                                      f"own", rule=rid, holder=h))
                    seen.setdefault(val, h)
    return out


def _reconcile(observed: dict, intended: dict) -> list:
    out: list = []

    def key(s: dict) -> tuple:
        return (s["holder"], tuple(sorted(s["on"].items())))

    def strongest(seats: Iterable[dict], holder: Callable[[str], str] = lambda h: h) -> dict:
        got: dict = {}
        for s in seats:
            k = (holder(s["holder"]), tuple(sorted(s["on"].items())))
            if RANK[s["tier"]] > RANK.get(got.get(k), 0):
                got[k] = s["tier"]
        return got

    def holder(h: str) -> str:
        """A person's own workstation is the person on chain (its addresses roll up to them); an agent and a headless
        machine are their own holders (`own_holder`)."""
        info = intended["holders"].get(h, {})
        rolls_up = info.get("kind") == "machine" and info.get("machine_kind") == "workstation"
        return info["owner"]["person"] if rolls_up and "person" in info.get("owner", {}) else h

    seat_on = strongest(observed["seats"])
    declared = strongest(intended["seats"], holder)
    ended = {p for p, n in observed["namespaces"].items() if n.get("ended")}
    ended_books = {b for b, v in observed["books"].items() if v["namespace"] in ended}
    for p in intended["grants"]:
        who, k = p["person"], (p["person"], (("namespace", p["path"]),))
        if p["path"] in ended:
            continue
        got = seat_on.get(k)
        if got is None or RANK[got] < RANK[p["tier"]]:
            joined = bool(observed["holders"].get(who, {}).get("addresses"))
            out.append(_v("grant_without_seat", ERROR if joined else INFO,
                          f"{who} is granted {p['tier']} of {p['path']} and " +
                          ("holds no such seat on chain" if joined else "has not joined yet, so holds no seat"),
                          holder=who, on={"namespace": p["path"]}))
    for k, tier in declared.items():                          # a BOOK seat the blueprint declares and the chain lacks
        if k[1][0][0] != "book":
            continue
        got = seat_on.get(k)
        if got is None or RANK[got] < RANK[tier]:
            h = observed["holders"].get(k[0], {})
            out.append(_v("seat_missing", ERROR if h.get("addresses") else INFO,
                          f"{k[0]} should be a {tier} of book {k[1][0][1]!r} and " +
                          ("holds no such seat on chain" if h.get("addresses") else "has no address yet"),
                          holder=k[0], on=dict(k[1])))
    for k, tier in seat_on.items():
        what, name = k[1][0]
        where = name if what == "namespace" else observed["books"].get(name, {}).get("namespace")
        if what == "namespace" and name in ended or what == "book" and name in ended_books:
            out.append(_v("seat_after_residency_end", ERROR,
                          f"{k[0]} still holds a {tier} seat on {name}, in a residency that has ended: access ends "
                          f"totally (O8)", holder=k[0], on=dict(k[1])))
        elif k[0] not in intended["holders"]:
            out.append(_v("seat_not_in_blueprint", ERROR if tier == "actant" else WARNING,
                          f"{k[0]} (not in the blueprint) holds a {tier} seat on {name}", holder=k[0], on=dict(k[1])))
        elif k not in declared:
            out.append(_v("seat_not_in_blueprint", WARNING,
                          f"{k[0]} holds a {tier} seat on {name}, which the blueprint does not declare",
                          holder=k[0], on=dict(k[1])))
        elif RANK[tier] > RANK[declared[k]]:
            out.append(_v("seat_tier_above_blueprint", ERROR,
                          f"{k[0]} is a {tier} of {name}, and the blueprint declares only {declared[k]}",
                          holder=k[0], on=dict(k[1])))
    return out
