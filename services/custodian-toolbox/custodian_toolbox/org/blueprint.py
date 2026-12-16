"""The ORG BLUEPRINT: a declarative, versioned description of an organization (organization plan O1-O17; version 2
follows the actants-and-invites design, §0: there are no departments).

An archive is an organization; its org chart is the namespace tree. A blueprint says, in one file:

* the org root and the `namespaces` below it (nested; `residencies` expand to named cohorts below a namespace),
* named books and the namespace each belongs to,
* the first people: a name and the seats the custodian grants them (on their invite; nothing comes from placement),
* machines (owned by a person, a kind, an optional named agent) and the book seats they hold,
* the separation-of-duties rules the validator checks,
* `assumptions` (what the author did not know, for the person to correct) and `notes`.

A SEAT is the only access there is (O17): an `actant` (read and write) or a `listener` (read), on a namespace channel
(`{"namespace": "/path"}`) or on a named book (`{"book": "name"}`). Nothing is inherited and nothing is granted by
where a person "is": a person holds exactly the seats the custodian grants. Machines and agents get BOOK seats only;
the validator (`check.py`) reports a blueprint that breaks that, so the loader accepts it.

VERSION 1 named departments (a top-level `departments` tree, a person's `departments` shorthand, a machine owned by a
department). A version 1 file is REFUSED with every change it needs listed (`BlueprintError`): the tree is renamed
`namespaces`, a person's departments are written as their namespace `seats`, and a department's machine is given to a
person. Nothing is read from a department field, and nothing is dropped silently.

Founding stays `/system` and `/directory` (`bootstrap.founding`): a blueprint never creates or sits under them. The org
root and its namespaces are OFFERED by setup and made on the person's yes; this module only describes them.

`load()` reads JSON (the toolbox depends on nothing, so no YAML reader), checks the
SHAPE and every reference, expands residencies, and returns the normalized dict the planner and the validator read.
It raises `BlueprintError` (with `.problems`, every problem found, not the first) and never touches a chain. Whether
the blueprint is a GOOD organization is `check.check_blueprint`'s question, not this module's.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Optional

VERSION = 2
TIERS = ("actant", "listener")
MACHINE_KINDS = ("workstation", "cloud_vm", "cloud_run")
BOOK_KINDS = ("code", "data", "staging", "releases", "archive", "common", "work", "research", "finance", "general")
RULES = ("cannot_write", "cannot_seat", "only_seats", "distinct")
RESIDENCY_STATUSES = ("active", "ended")
FOUNDING = ("/system", "/directory")
COMMON = "common"

_KEY = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,62})")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_TOP = {"blueprint", "name", "title", "summary", "org", "namespaces", "books", "people", "machines", "residencies",
        "rules", "assumptions", "notes"}


class BlueprintError(ValueError):
    """A blueprint that is malformed. `problems` lists every one found."""

    def __init__(self, problems: list):
        self.problems = list(problems)
        super().__init__("; ".join(self.problems))


def _path_problem(path: Any) -> Optional[str]:
    from physical.app_registry import validate_namespace_path  # noqa: PLC0415 — pure, lazy
    try:
        validate_namespace_path(path)
    except ValueError as exc:
        return str(exc)
    return None


def _no_duplicates(pairs: list) -> dict:
    out: dict = {}
    for k, v in pairs:
        if k in out:
            raise ValueError(f"the key {k!r} appears twice in one object (the last would silently win)")
        out[k] = v
    return out


def _read_text(source: Any) -> Any:
    if isinstance(source, dict):
        return source
    path = None
    if isinstance(source, Path) or (isinstance(source, str) and "\n" not in source and len(source) < 1024
                                    and not source.lstrip().startswith("{")):
        path = Path(source)
        if not path.is_file():
            raise BlueprintError([f"no blueprint file at {source}"])
    text = path.read_text(encoding="utf-8") if path is not None else str(source)
    try:
        return json.loads(text, object_pairs_hook=_no_duplicates)
    except ValueError as exc:
        raise BlueprintError([f"not valid JSON: {exc}"]) from exc


def _split_name(full: str) -> tuple:
    parts = full.split()
    return (parts[0], " ".join(parts[1:]) or None) if parts else ("", None)


def load(source: Any) -> dict:
    """Read, check and normalize a blueprint from a path, JSON/YAML text or a dict. See the module docstring."""
    return normalize(_read_text(source))


def normalize(raw: Any) -> dict:
    try:
        return _normalize(raw)
    except (TypeError, AttributeError, KeyError) as exc:   # a shape the checks did not foresee is still a bad blueprint
        raise BlueprintError([f"malformed blueprint ({type(exc).__name__}: {exc})"]) from exc


def _department_fields(raw: dict) -> list:
    """Every place a (version 1) blueprint names a department, each as the change that replaces it."""
    out: list = []
    if "departments" in raw:
        out.append("the top-level `departments` tree is now `namespaces` (the same shape: name, display?, sealed?, "
                   "note?, assumption?, children?)")
    for i, d in enumerate(raw.get("people") or []):
        if isinstance(d, dict) and "departments" in d:
            out.append(f"people[{i}].departments: write each as a seat, {{\"on\": {{\"namespace\": PATH}}, "
                       f"\"tier\": \"actant\"|\"listener\"}}, in `seats`; a person holds only the seats the custodian "
                       f"grants on their invite")
    for i, m in enumerate(raw.get("machines") or []):
        if isinstance(m, dict) and isinstance(m.get("owner"), dict) and "department" in m["owner"]:
            out.append(f"machines[{i}].owner: a machine belongs to a person, {{\"person\": KEY}}; a department owns "
                       f"nothing. Choose a person whose seats reach the machine's books and any namespace it "
                       f"listens to (a headless machine may stay a LISTENER of a namespace inside that reach; an "
                       f"actant seat is refused by the validator)")
    return out


def _normalize(raw: Any) -> dict:
    p: list = []
    if not isinstance(raw, dict):
        raise BlueprintError(["a blueprint is an object"])
    legacy = _department_fields(raw)
    if raw.get("blueprint") == 1 or legacy:
        raise BlueprintError([f"this blueprint is version 1 or names departments; departments are gone and "
                              f"nothing is granted by placement. Set `blueprint` to {VERSION} and make these changes "
                              f"(docs/orgs/README.md):"] + (legacy or ["no department field was found: setting the "
                                                                        "version is the only change"]))
    for k in sorted(set(raw) - _TOP):
        p.append(f"unknown top-level field {k!r}")
    if raw.get("blueprint") != VERSION:
        p.append(f"`blueprint` must be {VERSION} (this reader's version), not {raw.get('blueprint')!r}")
    name = raw.get("name")
    if not (isinstance(name, str) and _KEY.fullmatch(name)):
        p.append("`name` is a short lowercase key (a-z, 0-9, hyphens)")

    assumptions = _id_list(raw.get("assumptions"), "assumptions", p)
    notes = _id_list(raw.get("notes"), "notes", p)
    assumption_ids = {a["id"] for a in assumptions}

    def tag(item: dict, where: str) -> Optional[str]:
        a = item.get("assumption")
        if a is not None and a not in assumption_ids:
            p.append(f"{where}: names assumption {a!r}, which `assumptions` does not list")
        return a

    org = raw.get("org")
    root, root_display = None, None
    if not isinstance(org, dict) or set(org) - {"root", "display", "goal", "assumption"}:
        p.append("`org` is {root, display?, goal?, assumption?}")
    else:
        root = org.get("root")
        bad = _path_problem(root)
        if bad:
            p.append(f"org.root: {bad}")
            root = None
        elif any(root == f or root.startswith(f + "/") for f in FOUNDING):
            p.append(f"org.root {root} is the founding namespace or below it; the org is its own root")
            root = None
        root_display = org.get("display")

    # namespaces (the tree below the root) --------------------------------------------------------------------
    namespaces: list = []
    if root:
        namespaces.append({"path": root, "parent": None, "display": root_display or root.lstrip("/"), "sealed": False,
                           "meta": {}, "note": None, "assumption": tag(org, "org")})
    seen_paths = {root} if root else set()

    def walk(nodes: Any, parent: Optional[str], where: str) -> None:
        if nodes is None:
            return
        if not isinstance(nodes, list):
            p.append(f"{where} is a list of namespaces")
            return
        for i, d in enumerate(nodes):
            here = f"{where}[{i}]"
            if not isinstance(d, dict) or set(d) - {"name", "display", "sealed", "note", "assumption", "children"}:
                p.append(f"{here} is {{name, display?, sealed?, note?, assumption?, children?}}")
                continue
            seg = d.get("name")
            if not (isinstance(seg, str) and _KEY.fullmatch(seg)):
                p.append(f"{here}.name must be one lowercase path segment, not {seg!r}")
                continue
            path = f"{parent}/{seg}" if parent else None
            if path is None:
                continue
            bad = _path_problem(path)
            if bad:
                p.append(f"{here}: {bad}")
                continue
            if path in seen_paths:
                p.append(f"{here}: {path} is listed twice")
                continue
            seen_paths.add(path)
            sealed = d.get("sealed", False)
            if type(sealed) is not bool:
                p.append(f"{here}.sealed must be true or false")
                sealed = False
            namespaces.append({"path": path, "parent": parent, "display": d.get("display") or seg.replace("-", " ").title(),
                               "sealed": sealed, "meta": {}, "note": d.get("note"), "assumption": tag(d, here)})
            walk(d.get("children"), path, f"{here}.children")

    if root:
        walk(raw.get("namespaces"), root, "namespaces")
    ns_paths = {n["path"] for n in namespaces}

    # books ------------------------------------------------------------------------------------------------------
    books: list = []
    book_names: set = set()
    for i, b in enumerate(_list(raw.get("books"), "books", p)):
        here = f"books[{i}]"
        if not isinstance(b, dict) or set(b) - {"name", "namespace", "kind", "display", "note", "assumption"}:
            p.append(f"{here} is {{name, namespace, kind, display?, note?, assumption?}}")
            continue
        n = b.get("name")
        if not (isinstance(n, str) and _KEY.fullmatch(n)):
            p.append(f"{here}.name must be a lowercase key, not {n!r}")
            continue
        if n in book_names:
            p.append(f"{here}: book {n!r} is listed twice")
            continue
        if b.get("kind") not in BOOK_KINDS:
            p.append(f"{here}.kind must be one of {', '.join(BOOK_KINDS)}")
        books.append({"name": n, "namespace": b.get("namespace"), "kind": b.get("kind"),
                      "display": b.get("display") or n, "note": b.get("note"), "assumption": tag(b, here)})
        book_names.add(n)

    # people and machines ------------------------------------------------------------------------------------
    people: list = []
    person_keys: set = set()
    machines: list = []

    def seats_of(value: Any, where: str) -> list:
        out: list = []
        for j, s in enumerate(_list(value, f"{where}.seats", p)):
            if (not isinstance(s, dict) or set(s) - {"on", "tier"} or not isinstance(s.get("on"), dict)
                    or len(s["on"]) != 1 or next(iter(s["on"])) not in ("namespace", "book")):
                p.append(f"{where}.seats[{j}] is {{on: {{namespace|book: …}}, tier}}")
                continue
            if s.get("tier") not in TIERS:
                p.append(f"{where}.seats[{j}].tier must be actant or listener")
                continue
            out.append({"on": dict(s["on"]), "tier": s["tier"]})
        return out

    for i, d in enumerate(_list(raw.get("people"), "people", p)):
        here = f"people[{i}]"
        if not isinstance(d, dict) or set(d) - {"key", "name", "first_name", "last_name", "email", "seats", "note",
                                                 "assumption"}:
            p.append(f"{here} is {{key, name, email?, seats?, note?, assumption?}}")
            continue
        k = d.get("key")
        if not (isinstance(k, str) and _KEY.fullmatch(k)) or k in person_keys:
            p.append(f"{here}.key must be a unique lowercase key, not {k!r}")
            continue
        full = d.get("name")
        if not (isinstance(full, str) and full.strip()):
            p.append(f"{here}.name is the person's full name")
            continue
        first, last = d.get("first_name") or _split_name(full)[0], d.get("last_name") or _split_name(full)[1]
        people.append({"key": k, "name": full.strip(), "first_name": first, "last_name": last, "email": d.get("email"),
                       "seats": seats_of(d.get("seats"), here),
                       "note": d.get("note"), "assumption": tag(d, here)})
        person_keys.add(k)

    for i, m in enumerate(_list(raw.get("machines"), "machines", p)):
        here = f"machines[{i}]"
        if not isinstance(m, dict) or set(m) - {"key", "name", "owner", "kind", "agent", "address", "seats", "note",
                                                 "assumption"}:
            p.append(f"{here} is {{key, name, owner, kind, agent?, address?, seats?, note?, assumption?}}")
            continue
        machines.append(_machine(m, here, p, seats_of(m.get("seats"), here), tag(m, here)))

    # residencies expand to cohorts, people, books, machines and rules ---------------------------------------------
    rules: list = []
    residencies = _expand_residencies(raw.get("residencies"), namespaces, ns_paths, books, book_names, people,
                                      person_keys, machines, rules, p, seats_of, tag)
    ns_paths = {n["path"] for n in namespaces}

    for i, r in enumerate(_list(raw.get("rules"), "rules", p)):
        rules.append(_rule(r, f"rules[{i}]", p, tag))
    ids = [r.get("id") for r in rules if r.get("id")]
    for dup in sorted({x for x in ids if ids.count(x) > 1}):
        p.append(f"rule id {dup!r} is used twice")

    # references -----------------------------------------------------------------------------------------------
    by_book = {b["name"]: b for b in books}
    for b in books:
        if b["namespace"] not in ns_paths:
            p.append(f"book {b['name']!r}: namespace {b['namespace']!r} is not in this blueprint")
    machine_keys: set = set()
    for m in machines:
        if m["key"] in machine_keys or m["key"] in person_keys:
            p.append(f"machine {m['key']!r}: the key is already a person or machine")
        machine_keys.add(m["key"])
        owner = m["owner"]
        if "person" in owner and owner["person"] not in person_keys:
            p.append(f"machine {m['key']!r}: its person {owner['person']!r} is not in `people`")
    names_by_owner: dict = {}
    for m in machines:
        owner = tuple(m["owner"].items())[0] if m["owner"] else None
        if (owner, m["name"]) in names_by_owner:
            p.append(f"machine {m['key']!r}: its name {m['name']!r} is already used by that owner (O4)")
        names_by_owner[(owner, m["name"])] = True
    for holder, seats in [(d["key"], d["seats"]) for d in people] + [(m["key"], m["seats"]) for m in machines]:
        for s in seats:
            ref = next(iter(s["on"].values()))
            kind = next(iter(s["on"]))
            if kind == "namespace" and ref not in ns_paths:
                p.append(f"{holder!r}: seat on namespace {ref!r}, which is not in this blueprint")
            if kind == "book" and ref not in by_book:
                p.append(f"{holder!r}: seat on book {ref!r}, which is not in `books`")
    holders = person_keys | machine_keys
    for r in rules:
        for h in ([r["holder"]] if "holder" in r else r.get("holders", [])):
            if h not in holders:
                p.append(f"rule {r.get('id')!r}: holder {h!r} is not a person or machine here")
        for b in r.get("books", []) + ([r["book"]] if "book" in r else []):
            if b not in by_book:
                p.append(f"rule {r.get('id')!r}: book {b!r} is not in `books`")
        on = r.get("on")
        if on and next(iter(on.values())) not in (ns_paths if "namespace" in on else set(by_book)):
            p.append(f"rule {r.get('id')!r}: `on` names {next(iter(on.values()))!r}, which this blueprint lacks")
    if p:
        raise BlueprintError(p)

    namespaces.sort(key=lambda n: (n["path"].count("/"), n["path"]))
    return {"version": VERSION, "name": name, "title": raw.get("title"), "summary": raw.get("summary"),
            "org": {"root": root, "display": root_display, "goal": (org or {}).get("goal")},
            "assumptions": assumptions, "notes": notes, "namespaces": namespaces, "books": books,
            "people": people, "machines": machines, "rules": rules, "residencies": residencies}


def _list(value: Any, where: str, p: list) -> list:
    if value is None:
        return []
    if not isinstance(value, list):
        p.append(f"`{where}` is a list")
        return []
    return value


def _id_list(value: Any, where: str, p: list) -> list:
    out: list = []
    for i, a in enumerate(_list(value, where, p)):
        if not (isinstance(a, dict) and set(a) <= {"id", "text"} and isinstance(a.get("id"), str)
                and isinstance(a.get("text"), str) and a["text"].strip()):
            p.append(f"{where}[{i}] is {{id, text}}")
            continue
        if any(x["id"] == a["id"] for x in out):
            p.append(f"{where}[{i}]: id {a['id']!r} is used twice")
            continue
        out.append({"id": a["id"], "text": a["text"]})
    return out


def _machine(m: dict, here: str, p: list, seats: list, assumption: Optional[str]) -> dict:
    k, name = m.get("key"), m.get("name")
    if not (isinstance(k, str) and _KEY.fullmatch(k)):
        p.append(f"{here}.key must be a lowercase key, not {k!r}")
    if not (isinstance(name, str) and _KEY.fullmatch(name)):
        p.append(f"{here}.name must be a lowercase machine name, not {name!r}")
    owner = m.get("owner")
    if not (isinstance(owner, dict) and set(owner) == {"person"}):
        p.append(f"{here}.owner is {{person: key}}: a machine belongs to a person")
        owner = {}
    if m.get("kind") not in MACHINE_KINDS:
        p.append(f"{here}.kind must be one of {', '.join(MACHINE_KINDS)}")
    agent = m.get("agent")
    if agent is not None and not (isinstance(agent, str) and _KEY.fullmatch(agent)):
        p.append(f"{here}.agent is a lowercase agent name")
    return {"key": k, "name": name, "owner": dict(owner), "kind": m.get("kind"), "agent": agent,
            "address": m.get("address"), "seats": seats, "note": m.get("note"), "assumption": assumption}


def _rule(r: Any, here: str, p: list, tag: Any) -> dict:
    if not isinstance(r, dict) or r.get("rule") not in RULES or not isinstance(r.get("id"), str):
        p.append(f"{here} is {{id, rule: {'|'.join(RULES)}, …}}")
        return {"id": None, "rule": None}
    shape = {"cannot_write": {"holder", "book"}, "cannot_seat": {"holder", "on", "tier"},
             "only_seats": {"holder", "books"}, "distinct": {"holders"}}[r["rule"]]
    extra = set(r) - shape - {"id", "rule", "text", "assumption"}
    if extra or not (shape - {"tier"}) <= set(r):
        p.append(f"{here}: a `{r['rule']}` rule is {{id, rule, {', '.join(sorted(shape))}, text?}}")
        return {"id": r.get("id"), "rule": None}
    out = {k: v for k, v in r.items() if k != "assumption"}
    out["assumption"] = tag(r, here)
    if r.get("tier") is not None and r["tier"] not in TIERS:
        p.append(f"{here}.tier must be actant or listener")
    if isinstance(r.get("on"), dict) and set(r["on"]) - {"namespace", "book"}:
        p.append(f"{here}.on is {{namespace|book: …}}")
    for f in ("holder", "book"):
        if f in r and not isinstance(r[f], str):
            p.append(f"{here}.{f} is a name")
    if r["rule"] == "distinct" and not isinstance(r["holders"], list):
        p.append(f"{here}.holders is a list")
    if r["rule"] == "only_seats" and not isinstance(r["books"], list):
        p.append(f"{here}.books is a list")
    if r["rule"] == "distinct" and not (isinstance(r["holders"], list) and len(r["holders"]) >= 2):
        p.append(f"{here}.holders names at least two")
    if r["rule"] == "cannot_seat" and not (isinstance(r["on"], dict) and len(r["on"]) == 1):
        p.append(f"{here}.on is {{namespace|book: …}}")
        out["on"] = None
    return out


def _expand_residencies(value: Any, namespaces: list, ns_paths: set, books: list, book_names: set, people: list,
                        person_keys: set, machines: list, rules: list, p: list, seats_of: Any, tag: Any) -> list:
    """Named cohorts (O7): `<under>/<cohort>` with `common` and one namespace per resident. A resident is an ACTANT of
    their own namespace and of their own book, a LISTENER of `<cohort>/common` and an ACTANT of its book, and holds
    NOTHING on the cohort (a `cannot_seat` rule says so). An `ended` residency (O8) gives its residents no seats:
    access ends totally; the namespaces and books stay (the planner archives them)."""
    out: list = []
    by_key = {d["key"]: d for d in people}
    declared = set(ns_paths)                                  # `under` is a declared namespace, never a cohort's own
    for i, r in enumerate(_list(value, "residencies", p)):
        here = f"residencies[{i}]"
        allowed = {"under", "cohort", "starts", "ends", "status", "residents", "note", "assumption"}
        if not isinstance(r, dict) or set(r) - allowed:
            p.append(f"{here} is {{under, cohort, starts, ends, status?, residents, note?, assumption?}}")
            continue
        under, cohort = r.get("under"), r.get("cohort")
        if under not in declared:
            p.append(f"{here}.under {under!r} is not a namespace of this blueprint")
            continue
        if not (isinstance(cohort, str) and _KEY.fullmatch(cohort)):
            p.append(f"{here}.cohort must be a lowercase segment, not {cohort!r}")
            continue
        for f in ("starts", "ends"):
            if not (isinstance(r.get(f), str) and _DATE.fullmatch(r[f])):
                p.append(f"{here}.{f} is a date YYYY-MM-DD")
        status = r.get("status", "active")
        if status not in RESIDENCY_STATUSES:
            p.append(f"{here}.status must be active or ended")
            continue
        if isinstance(r.get("starts"), str) and isinstance(r.get("ends"), str) and r["ends"] < r["starts"]:
            p.append(f"{here}: ends before it starts")
        cpath, common = f"{under}/{cohort}", f"{under}/{cohort}/{COMMON}"
        if cpath in ns_paths or _path_problem(common):
            p.append(f"{here}: {cpath} is already a namespace or not a valid path")
            continue
        meta = {"cohort": cohort, "starts": r.get("starts"), "ends": r.get("ends"), "status": status}
        a = tag(r, here)
        namespaces.append({"path": cpath, "parent": under, "display": f"Cohort {cohort}", "sealed": False,
                           "meta": dict(meta), "note": r.get("note"), "assumption": a})
        namespaces.append({"path": common, "parent": cpath, "display": f"{cohort} common", "sealed": False,
                           "meta": dict(meta), "note": None, "assumption": a})
        ns_paths |= {cpath, common}
        cbook = f"{cohort}-common"
        if cbook in book_names:
            p.append(f"{here}: book {cbook!r} already exists")
        books.append({"name": cbook, "namespace": common, "kind": "common", "display": f"{cohort} common",
                      "note": None, "assumption": a})
        book_names.add(cbook)
        residents = []
        for j, d in enumerate(_list(r.get("residents"), f"{here}.residents", p)):
            rh = f"{here}.residents[{j}]"
            if not isinstance(d, dict) or set(d) - {"key", "name", "email", "machines", "note", "assumption"}:
                p.append(f"{rh} is {{key, name, email?, machines?, note?, assumption?}}")
                continue
            k = d.get("key")
            if not (isinstance(k, str) and _KEY.fullmatch(k)) or k == COMMON:
                p.append(f"{rh}.key must be a lowercase segment other than {COMMON!r}")
                continue
            own, obook = f"{cpath}/{k}", f"{cohort}-{k}"
            if _path_problem(own):
                p.append(f"{rh}: {_path_problem(own)}")
                continue
            if own in ns_paths or obook in book_names:
                p.append(f"{rh}: {k!r} is already in this cohort")
                continue
            ra = tag(d, rh) or a
            namespaces.append({"path": own, "parent": cpath, "display": d.get("name") or k, "sealed": False,
                               "meta": dict(meta), "note": d.get("note"), "assumption": ra})
            ns_paths.add(own)
            books.append({"name": obook, "namespace": own, "kind": "work", "display": f"{d.get('name') or k}'s work",
                          "note": None, "assumption": ra})
            book_names.add(obook)
            held = [] if status == "ended" else [
                {"on": {"namespace": own}, "tier": "actant"}, {"on": {"book": obook}, "tier": "actant"},
                {"on": {"namespace": common}, "tier": "listener"}, {"on": {"book": cbook}, "tier": "actant"}]
            if k in by_key:                                  # staff who are also in residence: seats are added
                by_key[k]["seats"].extend(held)
            else:
                full = d.get("name")
                if not (isinstance(full, str) and full.strip()):
                    p.append(f"{rh}.name is the resident's full name")
                    continue
                person = {"key": k, "name": full.strip(), "first_name": _split_name(full)[0],
                          "last_name": _split_name(full)[1], "email": d.get("email"), "seats": held,
                          "note": d.get("note"), "assumption": ra}
                people.append(person)
                by_key[k] = person
                person_keys.add(k)
            for n, mm in enumerate(_list(d.get("machines"), f"{rh}.machines", p)):
                mh = f"{rh}.machines[{n}]"
                if not isinstance(mm, dict) or set(mm) - {"key", "name", "kind", "agent", "address", "seats", "note"}:
                    p.append(f"{mh} is {{key, name, kind, agent?, address?, seats?, note?}}")
                    continue
                # access ends totally (O8): an ended residency's machines hold no seat either
                machines.append(_machine(dict(mm, owner={"person": k}), mh, p,
                                         [] if status == "ended" else seats_of(mm.get("seats"), mh), ra))
            rules.append({"id": f"{cohort}-{k}-not-on-cohort", "rule": "cannot_seat", "holder": k,
                          "on": {"namespace": cpath}, "text": f"{k} holds nothing on the cohort itself (O7)",
                          "assumption": None})
            residents.append(k)
        out.append({"under": under, "cohort": cohort, "path": cpath, "common": common, "common_book": cbook,
                    "starts": r.get("starts"), "ends": r.get("ends"), "status": status, "residents": residents})
    return out
