"""N2, the namespace migration's PLANNER (docs/namespaces-and-channel-pool-plan.md §14) — a READ.

`namespace_migration_plan` takes a chain's committed tree (`ops/namespace-trees/<chain>.toml`, parsed by the
caller and sent as JSON) and answers, from the custodian's LEDGER and the CHAIN, exactly what the migration
would do on this chain, in order, and every reason it must not start. It signs nothing, mints nothing and
writes nothing: it is the dry run the operator reads before he says yes to a chain.

What the tree says (all channels are this chain's numbers):

    {"chain": "tenant-a",
     "namespaces": [{"path": "/mnemproject", "projects": ["mnem-archivist", ...], "books": [<extra ch>, ...]}],
     "root": [<ch>, ...],        # stays directly under the root, on purpose (principal books)
     "pool": [<ch>, ...],        # P2: released into the pool after N2, on a second yes
     "retire": [<ch>, ...],      # kept read-only, never reused
     "register": [{"channel": <ch>, "project": "<id>", "purpose": "code"|"data"}, ...]}   # on chain, not in the ledger

A namespace may also list `repos` (kilai build plan K1): code books the migration MAKES in it, with no project —
`[{"name": "mnem-core", "publishers": ["<ss58>", ...]}, ...]` (a bare string is a name with no publishers). Each
is a `create_repo` step: a `create_book(namespace=path, purpose="code", name=name)` for the first publisher (the
custodian when none is named), the others seated as writers, every one handed the book's key when the hand can
deliver it. A repo the ledger already holds — an active code book of that NAME in that namespace — is `done`.

A project listed under a namespace places EVERY active book of that project there, except the channels the
tree sends to `pool` or `retire` (a pooled channel sits at the root with no purpose, §7). Placing changes a
book's chain parent and its ledger registration only: channel, uuid, key, seats and commits stay (§14.1).

The plan is split into `blockers` (any one stops `apply`), `warnings` (worth reading, not stopping), and
`actions` (the ordered steps `apply` would take, each marked `todo` or `done`, so a re-run after a partial
apply shows exactly what is left).
"""
from __future__ import annotations

from typing import Any, Callable, Optional

from ..registry import tool
from .reads import _ledger, _ns_channel, _raw

_KIND = "namespace_migration_plan"
_TREE_KEYS = {"chain", "namespaces", "root", "pool", "retire", "register"}
_NAMESPACE_KEYS = {"path", "projects", "books", "names", "roles", "repos"}

#: An estimate of extrinsics per act, ledger anchors included (each `file_*` anchors on chain), for the dry
#: run's summary — the real count is in apply's audit. A namespace: channel create + uuid bind + its book's
#: registration + parent (nested only, counted anyway) + mark + its namespace registration + key escrow ≈ 7;
#: a placement: parent + registration ≈ 2; a project re-file with its details ≈ 11 (two
#: temporary seats, noted and closed); a pool release: seat changes + re-file ≈ 3.
#: One-time type upgrades on the ledger add a few more.
_EXTRINSICS = {"create_namespace": 7, "place_book": 2, "refile_project": 11, "release_to_pool": 3,
               "retire_book": 3, "register_book": 1, "create_repo": 7}
_N2_ORIGIN = "n2:namespace:"


def _role(reg: dict) -> str:
    purpose = str(reg.get("purpose") or "").lower()
    if purpose == "code":
        return "repo"
    if purpose == "team":
        return "team"
    return "volume"


def _child_name(reg: dict) -> str:
    """The name a placed book gets in its namespace's `children/` (the name form of its links, §6.1): a code
    book is its project's id; any other book is `<project>-<purpose>`."""
    import re  # noqa: PLC0415
    project = str(reg.get("project_id") or reg.get("project") or f"ch{reg.get('channel_id')}")
    purpose = str(reg.get("purpose") or "data").lower()
    if purpose == "code":
        return project
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,31}", purpose):   # a sentence, not a word: name it by channel
        return f"{project}-ch{reg.get('channel_id')}"
    return f"{project}-{purpose}"


def _channels(value: Any, where: str, blockers: list) -> list:
    out = []
    for raw in value or []:
        ch = _ns_channel(raw)
        if ch is None or ch <= 0:
            blockers.append(f"{where}: {raw!r} is not a channel number")
        else:
            out.append(ch)
    return out


def _system_apps() -> set:
    """The custodian's own system projects (operator, arann): always active, never in a ledger's project list —
    bootstrap's register_book files books under them as it does under an active project."""
    from physical.app_registry import SYSTEM_APPS  # noqa: PLC0415 — pure, lazy

    return set(SYSTEM_APPS)


def repo_spec(entry: Any) -> Any:
    """A tree's `repos` entry, normalised to `{"name", "publishers"}` — or the reason it is not one (a str).
    A bare string is a name with no publishers."""
    from .governance import book_name_refusal  # noqa: PLC0415 — one rule for a book's name, the tool's own

    if isinstance(entry, str):
        entry = {"name": entry}
    if not isinstance(entry, dict) or set(entry) - {"name", "publishers"}:
        return f"repo {entry!r} must be a name or {{name, publishers}}"
    why = book_name_refusal(entry.get("name"), projectless=True)
    if why:
        return why
    pubs = entry.get("publishers") or []
    if not isinstance(pubs, list) or not all(isinstance(p, str) and p for p in pubs) or len(set(pubs)) != len(pubs):
        return f"repo {entry['name']!r}: publishers must be a list of distinct addresses"
    return {"name": entry["name"], "publishers": list(pubs)}


def build_plan(tree: dict, *, projects: list, books: list, namespaces: list,
               chain: Optional[Any], signer_address: Optional[str] = None) -> dict:
    """The pure planner. `projects` / `books` / `namespaces` are the ledger's records (books: ACTIVE and
    pooled/retired registrations as filed); `chain` answers `supports_namespaces()`, `channel_parent(ch)`,
    `is_namespace(ch)`, `is_never_anchored(ch)`, `channel_custodian_of(ch)` and `channel_actants(ch)` (None =
    no chain reach, which is itself a blocker). `signer_address` is the custodian that would sign apply: every
    channel the plan moves must be ITS channel on chain, because only a channel's own custodian may move it back
    to the root (runtime 108's `is_chain_custodian`) — so a plan that could be applied but never rolled back is
    refused here, before anything is written."""
    from physical.app_registry import validate_namespace_path  # noqa: PLC0415 — lazy, mirrors the tools

    blockers: list = []
    warnings: list = []
    actions: list = []

    def chain_read(what: str, fn: Callable[[], Any]) -> Any:
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 — a failed read is a blocker, never a guess
            blockers.append(f"could not read {what} from the chain: {exc!r}")
            return None

    if chain is None:
        blockers.append("this hand has no chain client, so the chain side cannot be checked")
    elif not chain_read("runtime support", chain.supports_namespaces):
        blockers.append("the chain does not support namespaces (runtime 108) — nothing can be placed")
        chain = None

    # ---- the ledger, indexed -------------------------------------------------------------------------
    # A namespace's OWN book (role `namespace`, filed by create_namespace) is part of the tree, not a book to
    # place: it is accounted for by its namespace registration, so it never reads as "left out".
    active = [b for b in books if (b.get("status") or "active") == "active" and b.get("role") != "namespace"]
    by_channel: dict = {}
    for b in books:
        ch = _ns_channel(b.get("channel_id"))
        if ch is not None:
            by_channel.setdefault(ch, []).append(b)
    active_by_channel = {_ns_channel(b.get("channel_id")): b for b in active
                         if _ns_channel(b.get("channel_id")) is not None}
    project_ids = {str(p.get("project_id")) for p in projects if p.get("project_id")
                   and (p.get("status") or "active") == "active"}
    inactive_projects = {str(p.get("project_id")) for p in projects if p.get("project_id")} - project_ids
    ns_by_path = {str(n.get("path")): n for n in namespaces if (n.get("status") or "active") == "active"}

    # ---- the tree's own shape --------------------------------------------------------------------------
    root = _channels(tree.get("root"), "root", blockers)
    pool = _channels(tree.get("pool"), "pool", blockers)
    retire = _channels(tree.get("retire"), "retire", blockers)
    register = []
    for entry in tree.get("register") or []:
        ch = _ns_channel((entry or {}).get("channel"))
        status = (entry or {}).get("status", "active")
        if ch is None or ch <= 0 or not entry.get("project") or entry.get("purpose") not in ("code", "data") \
                or status not in ("active", "retired"):
            blockers.append(f"register: {entry!r} needs a channel, a project, a purpose (code or data) and, "
                            f"optionally, a status (active or retired)")
            continue
        register.append({"channel": ch, "project": str(entry["project"]), "purpose": entry["purpose"],
                         "status": status, "note": str(entry.get("note") or "")})
    leaving = set(pool) | set(retire)

    # Unknown fields are refused, never ignored: in TOML a top-level key written after the first
    # [[namespaces]] table silently becomes a field of that table (a pool list read as a namespace's).
    for key in sorted(set(tree) - _TREE_KEYS):
        blockers.append(f"the tree has an unknown top-level field {key!r} (known: {sorted(_TREE_KEYS)})")
    for ns in tree.get("namespaces") or []:
        if isinstance(ns, dict):
            for key in sorted(set(ns) - _NAMESPACE_KEYS):
                blockers.append(f"namespace {ns.get('path')!r} has an unknown field {key!r} (known: "
                                f"{sorted(_NAMESPACE_KEYS)}) — in TOML, put top-level keys before the first "
                                f"[[namespaces]] table")

    trees = tree.get("namespaces") or []
    paths: list = []
    seen_paths: set = set()
    for ns in trees:
        try:
            path = validate_namespace_path((ns or {}).get("path"))
        except ValueError as exc:
            blockers.append(f"namespace {ns.get('path') if isinstance(ns, dict) else ns!r}: {exc}")
            continue
        if path in seen_paths:
            blockers.append(f"namespace {path} is listed twice in the tree")
        seen_paths.add(path)
        paths.append((path, ns))
    for path, _ns in paths:
        parent = path.rsplit("/", 1)[0]
        if parent and parent not in seen_paths and parent not in ns_by_path:
            blockers.append(f"namespace {path}: its parent {parent} is neither in the tree nor in the ledger")

    # ---- which book goes where ---------------------------------------------------------------------------
    placements: list = []            # (channel, path, registration)
    claimed: dict = {}               # channel -> where the tree puts it
    def claim(ch: int, where: str) -> bool:
        if ch in claimed:
            blockers.append(f"ch{ch} is placed twice in the tree ({claimed[ch]} and {where})")
            return False
        claimed[ch] = where
        return True

    for ch in root:
        claim(ch, "root")
    for ch in pool:
        claim(ch, "pool")
    for ch in retire:
        claim(ch, "retire")
    registering = {r["channel"]: r for r in register}
    # a book the tree lists by channel under a namespace's `books` goes THERE, even when its project is
    # placed elsewhere (directory's team books ch63/ch66 live in /acme and /portkey on mummai)
    listed = {}
    for path, ns in paths:
        for ch in ns.get("books") or []:
            c = _ns_channel(ch)
            if c is not None:
                listed.setdefault(c, path)
    for path, ns in paths:
        for project in ns.get("projects") or []:
            project = str(project)
            if project not in project_ids:
                blockers.append(f"namespace {path}: project {project!r} is "
                                + ("not ACTIVE in this ledger (apply could not re-file it)" if project in inactive_projects
                                   else "not in this ledger"))
                continue
            mine = [b for b in active if str(b.get("project_id")) == project]
            if not mine:
                warnings.append(f"namespace {path}: project {project!r} has no active books")
            for b in mine:
                ch = _ns_channel(b.get("channel_id"))
                if ch is None or ch in leaving or listed.get(ch, path) != path:
                    continue
                if claim(ch, path):
                    placements.append((ch, path, b))
        for ch in _channels(ns.get("books"), f"namespace {path} books", blockers):
            reg = active_by_channel.get(ch)
            if reg is None and ch in registering:
                r = registering[ch]
                reg = {"channel_id": ch, "project_id": r["project"], "purpose": r["purpose"]}
            if reg is None:
                blockers.append(f"namespace {path}: ch{ch} has no active registration in this ledger "
                                f"(list it under `register` if it is on chain but unregistered)")
                continue
            if claim(ch, path):
                placements.append((ch, path, reg))

    # ---- repos the tree MAKES (K1): a held repo is accounted for where the tree names it --------------------
    repo_actions: list = []
    for path, ns in paths:
        names_here: set = set()
        for entry in ns.get("repos") or []:
            spec = repo_spec(entry)
            if isinstance(spec, str):
                blockers.append(f"namespace {path}: {spec}")
                continue
            if spec["name"] in names_here:
                blockers.append(f"namespace {path}: repo {spec['name']!r} is listed twice")
                continue
            names_here.add(spec["name"])
            target = ns_by_path.get(path)
            target_ch = _ns_channel(target.get("channel_id")) if target else None
            named = [b for b in active if target_ch is not None and _ns_channel(b.get("namespace_channel")) == target_ch
                     and b.get("name") == spec["name"]]
            # `done` is exactly what create_repo adopts: the book ITS request made. A book of that name made any
            # other way is a conflict create_repo refuses, so the plan says so instead of calling it done.
            held = [b for b in named if b.get("origin_request") == repo_request_uuid(path, spec["name"])]
            foreign = [b for b in named if b not in held]
            if foreign:
                blockers.append(f"namespace {path}: ch{foreign[0].get('channel_id')} is already named "
                                f"{spec['name']!r} there, made outside create_repo — rename one first")
                continue
            if len(held) > 1:
                blockers.append(f"namespace {path}: {len(held)} active books are create_repo's {spec['name']!r}")
                continue
            act = {"step": "create_repo", "namespace": path, "name": spec["name"],
                   "publishers": spec["publishers"], "state": "done" if held else "todo"}
            if held:
                ch = _ns_channel(held[0].get("channel_id"))
                act["channel"] = ch
                claim(ch, path)
            repo_actions.append(act)

    # every active ledger book must be accounted for — nothing is left behind by accident
    for ch, reg in sorted(active_by_channel.items()):
        if ch not in claimed:
            blockers.append(f"ch{ch} ({reg.get('project_id')}, {reg.get('purpose') or '?'}) is in the ledger "
                            f"but not in the tree — place it, or list it under root, pool or retire")
    for ch in sorted(claimed):
        if claimed[ch] in ("pool", "retire") and ch not in by_channel and ch not in registering:
            blockers.append(f"ch{ch} is listed under {claimed[ch]} but the ledger has no registration for it")

    # ---- the actions, in apply's order ---------------------------------------------------------------
    for ch, r in sorted(registering.items()):
        filed = by_channel.get(ch) or []
        state = "done" if any((x.get("status") or "active") == r["status"] for x in filed) else "todo"
        if filed and state == "todo":
            blockers.append(f"register: ch{ch} is already in the ledger ({filed[0].get('status')}) — not registering it again")
        if r["status"] == "active" and r["project"] not in project_ids and r["project"] not in _system_apps():
            blockers.append(f"register: ch{ch}'s project {r['project']!r} is not active in this ledger")
        if r["status"] == "retired" and ch not in retire:
            blockers.append(f"register: ch{ch} is registered retired but not listed under `retire`")
        if chain is not None:
            owner = chain_read(f"ch{ch}'s custodian", lambda c=ch: chain.channel_custodian_of(c))
            if owner != signer_address:
                blockers.append(f"register: ch{ch}'s custodian on chain is {owner}, not the signing custodian")
        if r["project"] not in project_ids and r["project"] != NAMESPACE_BOOK_PROJECT:
            blockers.append(f"register: ch{ch}'s project {r['project']!r} has no record in this ledger — register it "
                            f"under the system project {NAMESPACE_BOOK_PROJECT!r} and say whose it was in `note`")
        actions.append({"step": "register_book", "channel": ch, "project": r["project"],
                        "purpose": r["purpose"], "status": r["status"], "note": r["note"], "state": state})

    for path, ns in sorted(paths, key=lambda p: (p[0].count("/"), p[0])):     # parents before children
        parent = path.rsplit("/", 1)[0] or None
        held = ns_by_path.get(path)
        act = {"step": "create_namespace", "path": path, "parent": parent,
               "state": "done" if held else "todo"}
        if held:
            act["channel"] = nch = _ns_channel(held.get("channel_id"))
            if held.get("origin_request") != _N2_ORIGIN + path:
                blockers.append(f"{path} is already a namespace on ch{nch}, made outside this migration "
                                f"(origin {held.get('origin_request')!r}) — N2 will not adopt, place into, or roll back "
                                f"a namespace it did not make; reconcile it by hand first")
            want_parent = _ns_channel(ns_by_path[parent].get("channel_id")) if parent and parent in ns_by_path else None
            if _ns_channel(held.get("parent_channel")) != want_parent:
                blockers.append(f"{path} (ch{nch}) is filed under ch{held.get('parent_channel')} in the ledger, "
                                f"not under {parent or 'the root'}")
            if chain is not None and nch:
                if not chain_read(f"ch{nch}'s namespace mark", lambda c=nch: chain.is_namespace(c)):
                    blockers.append(f"{path} is registered on ch{nch} but the chain does not mark it a namespace")
                on_chain = chain_read(f"ch{nch}'s parent", lambda c=nch: chain.channel_parent(c))
                if on_chain != want_parent:
                    blockers.append(f"{path} (ch{nch}) sits under ch{on_chain} on chain, not under the "
                                    f"{'ch' + str(want_parent) if want_parent else 'root'} its ledger record names")
                seats = chain_read(f"ch{nch}'s writers", lambda c=nch: chain.channel_actants(c)) or []
                extra = [a for a in seats if a != signer_address]
                if extra:
                    blockers.append(f"{path} (ch{nch}) has writers beyond the custodian ({', '.join(extra)}): placing "
                                    f"books under it would hand them governance of those books (runtime 108)")
                if hasattr(chain, "channel_listeners"):
                    readers = chain_read(f"ch{nch}'s readers", lambda c=nch: chain.channel_listeners(c)) or []
                    if readers:
                        blockers.append(f"{path} (ch{nch}) has readers ({', '.join(readers)}): they would become "
                                        f"members of every book placed under it")
        actions.append(act)
    actions.extend(repo_actions)             # after every namespace exists, before any book is placed

    if chain is not None:
        if not signer_address:
            blockers.append("no signing custodian on this hand, so the plan cannot check it could roll back")
        else:
            for ch, _path, _reg in placements:
                owner = chain_read(f"ch{ch}'s custodian", lambda c=ch: chain.channel_custodian_of(c))
                if owner != signer_address:
                    blockers.append(f"ch{ch}'s custodian on chain is {owner}, not the signing custodian — placing it "
                                    f"could not be rolled back (only a channel's own custodian moves it to the root)")

    overrides: dict = {}
    for path, ns in paths:
        for key in ("names", "roles"):
            for k, v in (ns.get(key) or {}).items():
                ch = _ns_channel(k)
                if ch is None or claimed.get(ch) != path:
                    blockers.append(f"namespace {path}: {key} names ch{k}, which the tree does not place there")
                    continue
                if key == "roles" and v not in ("repo", "volume", "team"):
                    blockers.append(f"namespace {path}: role {v!r} for ch{ch} is not repo, volume or team")
                    continue
                overrides.setdefault(ch, {})[key] = str(v)
    used: dict = {}
    names: dict = {}
    for ch, path, reg in sorted(placements, key=lambda p: (p[1], p[0])):
        name = overrides.get(ch, {}).get("names") or _child_name(reg)
        if name in used.setdefault(path, set()):
            if "names" in overrides.get(ch, {}):
                blockers.append(f"namespace {path}: the name {name!r} is given to two books")
            name = f"{name}-ch{ch}"
            warnings.append(f"ch{ch} in {path}: its name repeats another book's, so it is named {name!r}")
        used[path].add(name)
        names[ch] = name

    for ch, path, reg in sorted(placements, key=lambda p: (p[1], p[0])):
        target = ns_by_path.get(path)
        target_ch = _ns_channel(target.get("channel_id")) if target else None
        act = {"step": "place_book", "channel": ch, "namespace": path, "name": names[ch],
               "role": overrides.get(ch, {}).get("roles") or _role(reg), "project": reg.get("project_id"),
               "state": "todo"}
        if chain is not None:
            if chain_read(f"ch{ch}'s namespace mark", lambda c=ch: chain.is_namespace(c)):
                blockers.append(f"ch{ch} is marked a namespace on chain, so it cannot be placed as a book")
            parent = chain_read(f"ch{ch}'s parent", lambda c=ch: chain.channel_parent(c))
            if parent is not None:
                if target_ch is not None and parent == target_ch:
                    # done only when the LEDGER agrees too; otherwise apply re-files the record
                    act["state"] = "done" if _ns_channel(reg.get("namespace_channel")) == target_ch \
                        and reg.get("role") == act["role"] else "chain-only"
                else:
                    blockers.append(f"ch{ch} already has chain parent ch{parent}, not {path} — "
                                    f"someone placed it outside this plan; look before moving it")
        if act["state"] == "todo" and reg.get("namespace_channel") not in (None, "") and target_ch is not None \
                and _ns_channel(reg.get("namespace_channel")) == target_ch:
            act["state"] = "ledger-only"      # the ledger says placed, the chain does not: apply re-does the chain step
        actions.append(act)

    for path, ns in paths:
        for project in ns.get("projects") or []:
            if str(project) in project_ids:
                target = ns_by_path.get(path)
                rec = next((p for p in projects if str(p.get("project_id")) == str(project)), {})
                filed = target is not None and _ns_channel(rec.get("namespace_channel")) == \
                    _ns_channel(target.get("channel_id"))
                actions.append({"step": "refile_project", "project": str(project), "namespace": path,
                                "state": "done" if filed else "todo"})

    for ch in pool:
        regs = by_channel.get(ch) or []
        if any(r.get("status") == "pooled" for r in regs):
            actions.append({"step": "release_to_pool", "channel": ch, "state": "done", "stage": "P2"})
            continue
        if chain is not None and chain_read(f"ch{ch}'s root kuri", lambda c=ch: chain.is_never_anchored(c)) is False:
            blockers.append(f"ch{ch} is listed for the pool but has held a commit — it can only be retired")
            continue
        actions.append({"step": "release_to_pool", "channel": ch, "state": "todo", "stage": "P2",
                        "project": (regs[0].get("project_id") if regs else None)})
    if chain is not None and signer_address and hasattr(chain, "channel_configurator"):
        for ch in pool + retire:
            cfg = chain_read(f"ch{ch}'s configurator", lambda c=ch: chain.channel_configurator(c))
            if cfg != signer_address:
                blockers.append(f"ch{ch}'s configurator on chain is {cfg}, not the signing custodian — its seats "
                                f"could not be cleared")
    for ch in retire:
        regs = by_channel.get(ch) or []
        if not regs and ch not in registering:
            continue                                     # already a blocker above (no registration)
        if chain is not None and chain_read(f"ch{ch}'s root kuri", lambda c=ch: chain.is_never_anchored(c)):
            warnings.append(f"ch{ch} is listed to retire but never held a commit — it could go to the pool instead")
        retired = any(r.get("status") == "retired" for r in regs) and \
            not any((r.get("status") or "active") == "active" for r in regs)
        seated = False
        if chain is not None:
            seated = bool(chain_read(f"ch{ch}'s writers", lambda c=ch: chain.channel_actants(c))) or \
                bool(hasattr(chain, "channel_listeners")
                     and chain_read(f"ch{ch}'s readers", lambda c=ch: chain.channel_listeners(c)))
        project = regs[0].get("project_id") if regs else registering[ch]["project"]
        actions.append({"step": "retire_book", "channel": ch, "stage": "P2", "project": project,
                        "state": "done" if retired and not seated else "todo"})

    for ch in root:
        if ch in active_by_channel:
            warnings.append(f"ch{ch} ({active_by_channel[ch].get('project_id')}) stays at the root, unplaced")
        if chain is not None:
            parent = chain_read(f"ch{ch}'s parent", lambda c=ch: chain.channel_parent(c))
            if parent is not None:
                blockers.append(f"ch{ch} is listed to stay at the root but the chain has it under ch{parent}")

    # a namespace's OWN book still active while its namespace is not (an interrupted rollback, or a namespace
    # made by hand) — nothing else reports it, so the plan does
    # EXCEPT the one case create_namespace resumes: an N2 namespace book for a path this tree still has to
    # create (an interrupted create) — apply adopts that channel instead of making a second one.
    active_ns_channels = {_ns_channel(n.get("channel_id")) for n in ns_by_path.values()}
    resumable = {_N2_ORIGIN + a["path"] for a in actions if a["step"] == "create_namespace" and a["state"] == "todo"}
    for b in books:
        if b.get("role") == "namespace" and (b.get("status") or "active") == "active" \
                and _ns_channel(b.get("channel_id")) not in active_ns_channels:
            if b.get("origin_request") in resumable:
                warnings.append(f"ch{b.get('channel_id')} is the book of an interrupted create of "
                                f"{str(b['origin_request'])[len(_N2_ORIGIN):]} — apply will adopt it, not make another")
                continue
            blockers.append(f"ch{b.get('channel_id')} is an active namespace BOOK whose namespace is not active "
                            f"(origin {b.get('origin_request')!r}) — reconcile it by hand first")

    todo = [a for a in actions if a["state"] != "done"]
    n2 = [a for a in todo if a.get("stage") != "P2"]
    p2 = [a for a in todo if a.get("stage") == "P2"]
    summary = {
        "namespaces_to_create": sum(1 for a in n2 if a["step"] == "create_namespace"),
        "books_to_place": sum(1 for a in n2 if a["step"] == "place_book"),
        "projects_to_refile": sum(1 for a in n2 if a["step"] == "refile_project"),
        "books_to_register": sum(1 for a in n2 if a["step"] == "register_book"),
        "repos_to_create": sum(1 for a in n2 if a["step"] == "create_repo"),
        "p2_to_pool": sum(1 for a in p2 if a["step"] == "release_to_pool"),
        "p2_to_retire": sum(1 for a in p2 if a["step"] == "retire_book"),
        "n2_extrinsics_estimate": sum(_EXTRINSICS.get(a["step"], 0) for a in n2),
        "p2_extrinsics_estimate": sum(_EXTRINSICS.get(a["step"], 0) for a in p2),
        "ready": not blockers,
    }
    return {"chain": tree.get("chain"), "summary": summary, "blockers": blockers, "warnings": warnings,
            "actions": actions}


class _ChainView:
    """The four chain reads the planner needs, over the hand's mnembook client."""

    def __init__(self, client: Any, *, book_uuid_of: Any = None, roots: Any = None) -> None:
        self._c = client
        if book_uuid_of is not None:
            self.book_uuid_of = book_uuid_of
        if roots is not None:
            self.channel_roots_snapshot = roots

    def supports_namespaces(self) -> bool:
        return bool(self._c.supports_namespaces())

    def channel_parent(self, ch: int) -> Optional[int]:
        return self._c.channel_parent(ch)

    def is_namespace(self, ch: int) -> bool:
        return bool(self._c.is_namespace(ch))

    def is_never_anchored(self, ch: int) -> bool:
        return bool(self._c.is_never_anchored(ch))

    def channel_custodian_of(self, ch: int) -> Optional[str]:
        return self._c.channel_custodian_of(ch)

    def channel_actants(self, ch: int) -> list:
        return list(self._c.channel_actants(ch))

    def channel_listeners(self, ch: int) -> list:
        return list(self._c.channel_listeners(ch))

    def channel_configurator(self, ch: int) -> Optional[str]:
        return self._c.channel_configurator(ch)


@tool(_KIND)
def namespace_migration_plan(ctx: Any, *, tree: Any = None, inventory_book_uuid: Optional[str] = None,
                             inventory_channel: Any = None) -> dict:
    """The N2/P2 DRY RUN for this chain (plan §14): what the migration would do and every reason it must not
    start, from the ledger and the chain. A read — no signer is used, nothing is written.

    `params`:
      - `tree`                                      : the chain's tree, as JSON (see the module docstring)  [required]
      - `inventory_book_uuid` / `inventory_channel` : the ch1 LEDGER (see `list_projects`)              [optional]

    Emits `{"tool", "ledger", "chain", "summary", "blockers", "warnings", "actions"}`."""
    if not isinstance(tree, dict) or not isinstance(tree.get("namespaces"), list):
        return {"tool": _KIND, "status": "routed", "code": "invalid",
                "reason": "pass `tree`: the chain's namespace tree with a `namespaces` list"}
    _stack, inv, routed, stamp = _ledger(ctx, _KIND, inventory_book_uuid=inventory_book_uuid,
                                         inventory_channel=inventory_channel)
    if routed:
        return routed
    from .governance import _signer_address  # noqa: PLC0415
    client = getattr(_raw(ctx), "mnembook", None)
    chain = _ChainView(client) if client is not None and hasattr(client, "channel_parent") else None
    signer = getattr(ctx, "signer", None)
    plan = build_plan(tree, projects=list(inv.list_projects()), books=list(inv.list_book_registrations()),
                      namespaces=list(inv.list_namespace_registrations(include_retired=True)), chain=chain,
                      signer_address=_signer_address(signer) if signer is not None else None)
    return {"tool": _KIND, "ledger": stamp, **plan}


# =====================================================================================================
# UP24 — the SNAPSHOT: a read of every channel's namespace-relevant facts, so a move can be refused when the chain
# changed under it and a before/after can be diffed (ops/namespace-snapshot.py). Signs nothing, writes nothing.
# =====================================================================================================

SNAPSHOT_VERSION = 1
#: A hard bound on what one snapshot reads, so a runaway chain cannot make an unbounded answer.
SNAPSHOT_MAX_CHANNELS = 5000


def _seat_digest(actants: list, listeners: list) -> str:
    import hashlib  # noqa: PLC0415
    blob = "\n".join(["A"] + sorted(str(a) for a in actants) + ["L"] + sorted(str(x) for x in listeners))
    return "sha256:" + hashlib.sha256(blob.encode()).hexdigest()[:16]


def build_snapshot(chain: Any, *, books: list, namespaces: list, channels: Optional[list] = None) -> dict:
    """One row per channel, sorted by channel id: `{channel, uuid, parent, is_namespace, root_kuri, actants,
    listeners, seat_digest, registration: {namespace_registration, namespace_channel, role, project, purpose}}`.
    `chain` is a `_ChainView`-like reader (plus `book_uuid_of`, `roots` when it has them); only reads are called.
    `channels` (default: every channel the chain's roots snapshot lists, else every channel the ledger holds)."""
    roots: dict = {}
    if hasattr(chain, "channel_roots_snapshot"):
        roots = {int(k): v for k, v in (chain.channel_roots_snapshot() or {}).items()}
    if channels is None:
        known = set(roots)
        for b in books:
            if _ns_channel(b.get("channel_id")) is not None:
                known.add(_ns_channel(b.get("channel_id")))
        for n in namespaces:
            if _ns_channel(n.get("channel_id")) is not None:
                known.add(_ns_channel(n.get("channel_id")))
        channels = sorted(known)
    channels = sorted(set(int(c) for c in channels))
    if len(channels) > SNAPSHOT_MAX_CHANNELS:
        raise ValueError(f"{len(channels)} channels is over the snapshot bound ({SNAPSHOT_MAX_CHANNELS})")
    ns_by_ch: dict = {}
    for n in namespaces:                                   # an active registration wins over a retired one
        ch = _ns_channel(n.get("channel_id"))
        if ch is not None and (ch not in ns_by_ch or (n.get("status") or "active") == "active"):
            ns_by_ch[ch] = n
    book_by_ch: dict = {}
    for b in books:
        ch = _ns_channel(b.get("channel_id"))
        if ch is not None and (ch not in book_by_ch or (b.get("status") or "active") == "active"):
            book_by_ch[ch] = b
    rows, unreadable = [], []
    for ch in channels:
        try:                                       # one undecodable channel is named, not allowed to crash the read
            actants = list(chain.channel_actants(ch))
            listeners = list(chain.channel_listeners(ch))
            uuid = chain.book_uuid_of(ch) if hasattr(chain, "book_uuid_of") else None
            parent, is_ns = chain.channel_parent(ch), bool(chain.is_namespace(ch))
        except Exception as exc:  # noqa: BLE001
            unreadable.append({"channel": ch, "error": f"{type(exc).__name__}: {exc}"[:200]})
            continue
        reg = book_by_ch.get(ch) or {}
        nsr = ns_by_ch.get(ch)
        rows.append({
            "channel": ch, "uuid": uuid or reg.get("book_uuid"),
            "parent": parent, "is_namespace": is_ns,
            "root_kuri": (roots.get(ch) or {}).get("root"),
            "actants": len(actants), "listeners": len(listeners), "seat_digest": _seat_digest(actants, listeners),
            "registration": {
                "namespace_registration": ({"path": nsr.get("path"), "status": nsr.get("status") or "active",
                                            "parent_channel": _ns_channel(nsr.get("parent_channel"))}
                                           if nsr else None),
                "namespace_channel": _ns_channel(reg.get("namespace_channel")),
                "role": reg.get("role"), "project": reg.get("project_id"), "purpose": reg.get("purpose"),
                "status": reg.get("status")}})
    if unreadable:                                 # a snapshot with a hole is no before-picture: refuse, naming each
        err = SnapshotUnreadable("channel(s) the chain could not be read for: " + "; ".join(
            f"ch{u['channel']} ({u['error']})" for u in unreadable[:20]) + (" ..." if len(unreadable) > 20 else "")
            + ". No snapshot was made")
        err.unreadable = unreadable
        raise err
    return {"version": SNAPSHOT_VERSION, "channels": rows}


class SnapshotUnreadable(ValueError):
    """A channel's chain facts could not be read; `unreadable` is `[{channel, error}]`."""
    unreadable: list = []


@tool("namespace_snapshot")
def namespace_snapshot(ctx: Any, *, channels: Any = None, inventory_book_uuid: Optional[str] = None,
                       inventory_channel: Any = None) -> dict:
    """The UP24 SNAPSHOT: every channel's chain facts (uuid, parent, namespace mark, root kuri, seat counts) beside
    its ledger registration. A READ: no signer is used and nothing is written, on the chain or in the ledger.

    `params`: `channels` (optional list of channel ids to read; default every channel), and the ledger coords.
    Emits `{"tool", "status": "done", "ledger", "version", "channels": [...]}`."""
    kind = "namespace_snapshot"
    _s, inv, routed, stamp = _ledger(ctx, kind, inventory_book_uuid=inventory_book_uuid,
                                     inventory_channel=inventory_channel)
    if routed:
        return routed
    client = getattr(_raw(ctx), "mnembook", None)
    if client is None or not hasattr(client, "channel_parent"):
        return {"tool": kind, "status": "routed", "reason": "this hand has no namespace-capable chain client"}
    only = None
    if channels is not None:
        only = [_ns_channel(c) for c in channels] if isinstance(channels, (list, tuple)) else [None]
        if any(c is None or c <= 0 for c in only):
            return {"tool": kind, "status": "routed", "code": "invalid", "reason": "channels must be channel ids"}
    try:
        snap = build_snapshot(_ChainView(client, book_uuid_of=getattr(client, "book_uuid_of", None),
                                         roots=getattr(client, "channel_roots_snapshot", None)),
                              books=list(inv.list_book_registrations()),
                              namespaces=list(inv.list_namespace_registrations(include_retired=True)),
                              channels=only)
    except SnapshotUnreadable as exc:
        return {"tool": kind, "status": "routed", "code": "unreadable", "reason": str(exc),
                "unreadable": exc.unreadable}
    except ValueError as exc:
        return {"tool": kind, "status": "routed", "reason": str(exc)}
    except Exception as exc:  # noqa: BLE001 — a read that fails is answered, never a 500
        return {"tool": kind, "status": "routed", "code": "unreadable",
                "reason": f"the chain could not be read for the snapshot ({type(exc).__name__}: {exc}); no snapshot "
                          f"was made"}
    return {"tool": kind, "status": "done", "ledger": stamp, **snap}


# =====================================================================================================
# N2 part 2 — the WRITE tools the migration's `apply` and `rollback` call (plan §14.2). Each is the
# custodian's act and signs; each is IDEMPOTENT (a re-run finds what is done and does only the rest) and
# REFUSES with nothing changed rather than guessing. They take the same ledger coords as the reads.
#
# DEFERRED, ON PURPOSE: the namespace BOOK's records (`/namespace.yobj`, `/README.md`, `children/`, plan §3.1).
# Their yTypes go through a YIP first, and nothing reads the book yet — the console, mnem.com and the room
# read the LEDGER. A namespace created here has its book (channel, bound uuid, minted key, custody record)
# but no records in it; a later step writes them from the ledger, which holds everything they would say.
# =====================================================================================================

#: The system project that owns every namespace's own book (the custodian's devops project).
NAMESPACE_BOOK_PROJECT = "arann"


def _now() -> str:
    from datetime import datetime, timezone  # noqa: PLC0415
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _refuse(kind: str, reason: str, audit: Optional[list] = None, **extra: Any) -> dict:
    out = {"tool": kind, "status": "routed", "reason": reason, **extra}
    if audit:
        out["audit"] = audit
    return out


def _origin(path_or_ch: Any, step: str) -> str:
    return f"n2:{step}:{path_or_ch}"


def _active_ns(inv: Any, path: str) -> list:
    return [n for n in inv.list_namespace_registrations() if str(n.get("path")) == path]


def _active_reg_for_channel(inv: Any, ch: int) -> list:
    return [r for r in inv.list_book_registrations()
            if _ns_channel(r.get("channel_id")) == ch and (r.get("status") or "active") == "active"]


def _refile_registration(inv: Any, reg: dict, *, signer: Any, committed_at: str,
                         namespace_channel: Optional[int], role: Optional[str]) -> Any:
    """Re-file `reg` with only `namespace_channel` / `role` changed — every other field it carries is kept (its
    archive `lifecycle` / `history` too, O17 R3). Its
    NS6 `namespace_pending` marker is kept while the book stays unplaced, and dropped once it is placed (the
    placement it was waiting for is the one being recorded)."""
    from physical.app_registry import build_book_registration, project_id_of  # noqa: PLC0415
    inv.ensure_book_registration_type(signer=signer, committed_at=committed_at)
    new = build_book_registration(
        reg["book_uuid"], int(reg["channel_id"]), project_id_of(reg), purpose=reg.get("purpose") or "",
        status=reg.get("status") or "active", name=reg.get("name"), label=reg.get("label"),
        description=reg.get("description"), origin_request=reg.get("origin_request"),
        origin_requester=reg.get("origin_requester"), namespace_channel=namespace_channel, role=role,
        namespace_pending=reg.get("namespace_pending") if namespace_channel is None else None,
        lifecycle=reg.get("lifecycle"), history=reg.get("history"))
    return inv.file_book_registration(new, signer=signer, committed_at=committed_at)


def _client_and_signer(ctx: Any, kind: str) -> tuple:
    stack = _raw(ctx)
    client = getattr(stack, "mnembook", None)
    if client is None or not hasattr(client, "set_channel_parent"):
        return stack, None, _refuse(kind, "this hand has no namespace-capable chain client — nothing changed")
    try:
        if not client.supports_namespaces():
            return stack, None, _refuse(kind, "the chain does not support namespaces (runtime 108) — nothing changed")
    except Exception as exc:  # noqa: BLE001
        return stack, None, _refuse(kind, f"could not ask the chain about namespaces ({exc!r}) — nothing changed")
    if getattr(ctx, "signer", None) is None:
        return stack, None, _refuse(kind, "no signer: the custodian's key is not armed on this hand — nothing changed")
    return stack, client, None


def _planned(kind: str, stamp: Any, *, path: str, parent_path: Optional[str], parent_ch: Optional[int],
             sealed: bool, admin: bool, display: Optional[str], requester: Optional[str],
             request_uuid: Optional[str], channel_id: Optional[int], book_uuid: Optional[str], audit: list,
             steps: list, mint: dict) -> dict:
    """`create_namespace(dry_run=True)`'s answer: what the real call would make and do, with nothing written."""
    out = {"tool": kind, "status": "planned", "ledger": stamp, "path": path, "parent": parent_path,
           "parent_channel": parent_ch, "sealed": sealed, "admin": admin, "display": display,
           "channel_id": channel_id, "book_uuid": book_uuid, "mint": mint, "steps": steps, "audit": audit}
    if request_uuid or admin:
        out["requester"] = requester
    if request_uuid:
        out["request_uuid"] = request_uuid
    return out


@tool("create_namespace")
def create_namespace(ctx: Any, *, path: Any, configurator: Optional[str] = None, keyring_path: Optional[str] = None,
                     custody_book_uuid: Optional[str] = None, custody_channel: Optional[Any] = None,
                     committed_at: Optional[str] = None, inventory_book_uuid: Optional[str] = None,
                     inventory_channel: Any = None, display: Optional[str] = None, sealed: Any = False,
                     admin: Any = False, request_uuid: Optional[str] = None,
                     requester: Optional[str] = None, dry_run: Any = False,
                     deployment: Optional[dict] = None) -> dict:
    """Create the namespace `path` (plan §3, §14): a new channel with its own book (uuid bound, a fresh key
    minted and persisted, key custody filed), placed under its parent namespace on chain, MARKED a namespace,
    and recorded in the ledger as a `namespace_registration`. The channel is made with NO seats at all (not even
    the triage listener `stack.create_book` adds): under runtime 108 a namespace's actants govern, and its
    listeners will be members, of everything placed beneath it — so creating it gives nobody a new power (§14.1).
    A key-custody record is filed only when custody coords are passed (as `create_book` on mnem.com does not).
    Refused when the minted key would have nowhere to persist (no `keyring_path`).

    Idempotent and resumable, keyed on the path: an ACTIVE registration for `path` → only what is missing on
    chain (parent, mark) is done; a namespace book registered by an earlier, interrupted run (its
    `origin_request` is `n2:namespace:<path>`) is adopted rather than a second channel made. A channel made by a run that
    stopped before that is found by its note in the ledger (`bootstrap.making`), or this refuses and names it.

    Refused with nothing changed: a malformed path; a parent namespace the ledger does not hold or the chain
    does not mark; no chain support; `configurator` is not the signer.

    THE `create_namespace` REQUEST'S PERFORMER (NS2b, plan §A.3) is this same tool with the request's fields:
    `request_uuid` + `requester`, and its params `display` (a human name), `sealed` (bool: the channel is sealed
    on chain — it inherits governance but not membership — and the registration says so) and `admin` (bool: the
    requester is seated as an actant on the new namespace's channel, which under runtime 108 makes them a
    governor of everything placed in it). The request is NON-DELEGABLE (`physical.policy`): no standing rule
    reaches this; the custodian's approval is the call. With a `request_uuid` the act is keyed on the REQUEST,
    not on the N2 path key: both records carry `origin_request = <request uuid>` (the N2 migration's own
    namespaces keep `n2:namespace:<path>`, which its resume and rollback look up — so N2 never adopts, nor
    retires, a namespace a request made), a re-drive of the same request adopts what the first drive made, and a
    path already held by anything else is refused. The governor check (A.4) on the PARENT is recorded in the
    audit, never decisive.

    `dry_run=True` (the Archivist's setup shows it to the person before their yes) runs every check above and
    writes NOTHING: no chain call, no ledger write, no key minted or saved. It answers `status: "planned"` with the
    path, its parent (`parent`, `parent_channel`), `sealed`, `admin`, what would be minted (`mint`: a channel and
    its book's key, and whether a key-custody record is filed) and `steps`, the audit steps the real call would
    record, in order (the channel and book of an existing or adoptable namespace, when there is one)."""
    from physical.app_registry import validate_namespace_path  # noqa: PLC0415

    from ..design import acts  # noqa: PLC0415 — the single acts a design's steps share
    from .governance import _dedicated_custody_inventory, _signer_address  # noqa: PLC0415

    kind = "create_namespace"
    now = committed_at or _now()
    audit: list = []
    try:
        path = validate_namespace_path(path)
    except ValueError as exc:
        return _refuse(kind, f"{exc} — nothing changed", code="invalid")
    if type(dry_run) is not bool:
        return _refuse(kind, "dry_run must be true or false — nothing changed", code="invalid")
    # the request's own fields, checked before anything is read or written (strict, like the request validator)
    if type(sealed) is not bool or type(admin) is not bool:
        return _refuse(kind, "sealed and admin must each be true or false — nothing changed", code="invalid")
    if display is not None and (not isinstance(display, str) or not display.strip()):
        return _refuse(kind, "display must be a non-empty name — nothing changed", code="invalid")
    if request_uuid is not None and not _is_uuid(request_uuid):
        return _refuse(kind, "request_uuid must be the request's own uuid — nothing changed", code="invalid")
    if (admin or request_uuid) and not (isinstance(requester, str) and requester):
        return _refuse(kind, "a create_namespace request names its requester (who asked, and whom admin seats) — "
                             "nothing changed", code="invalid")
    origin = request_uuid or (_N2_ORIGIN + path)
    _s, inv, routed, stamp = _ledger(ctx, kind, inventory_book_uuid=inventory_book_uuid,
                                     inventory_channel=inventory_channel)
    if routed:
        return routed
    stack, client, refused = _client_and_signer(ctx, kind)
    if refused:
        return refused
    signer = ctx.signer
    configurator = configurator or _signer_address(signer)
    if not isinstance(configurator, str) or _signer_address(signer) != configurator:
        return _refuse(kind, "configurator is not the signing custodian — nothing changed")

    parent_path = path.rsplit("/", 1)[0] or None
    parent_ch = None
    if parent_path:
        parents = _active_ns(inv, parent_path)
        if len(parents) != 1:
            return _refuse(kind, f"the parent namespace {parent_path} is not (uniquely) in the ledger — create it "
                                 f"first; nothing changed", code="not_found")
        parent_ch = _ns_channel(parents[0].get("channel_id"))
        if not client.is_namespace(parent_ch):
            return _refuse(kind, f"the parent {parent_path} (ch{parent_ch}) is not marked a namespace on chain — "
                                 f"nothing changed")
    if request_uuid:
        from .governance import governor_audit  # noqa: PLC0415 — call-time (cycle)
        audit.append(governor_audit(stack, parent_ch, requester))

    from .governance import _as_anchored, _not_made  # noqa: PLC0415 — call-time (cycle)
    _as_anchored(inv)
    held = _active_ns(inv, path)
    if len(held) > 1:
        return _refuse(kind, f"{path} is held by more than one active registration — reconcile first",
                       code="ambiguous")
    if held:
        # A request's re-drive adopts its namespace ONLY for the requester it was made for. A request uuid is not
        # a secret (anyone seated on the request book reads them, and the filer picks the uuid), so the uuid alone
        # proves the artifact exists, never that this caller owns it — the create_book F2 lesson.
        if held[0].get("origin_request") != origin or (
                request_uuid and held[0].get("origin_requester") != requester):
            return _refuse(kind, (f"{path} is already a namespace — nothing changed" if request_uuid else
                                  f"{path} is already a namespace made outside this migration — N2 will not "
                                  f"adopt it; nothing changed"), audit, code="exists")
        cid = _ns_channel(held[0].get("channel_id"))
        bk = held[0].get("book_uuid")
        audit.append({"step": "already_registered", "channel_id": cid})
    else:
        prior = [r for r in inv.list_book_registrations()
                 if r.get("origin_request") == origin and (r.get("status") or "active") == "active"]
        if prior and request_uuid:
            # adoption of an interrupted first drive's NAMESPACE BOOK — and nothing else. The prior record must be
            # one this tool files (the system project, purpose and role `namespace`), made for THIS requester, and
            # not already the book of a registered namespace. Anything else that carries the uuid (another
            # person's create_book, another namespace) is refused naming nothing of it.
            p0 = prior[0]
            namespace_held = {_ns_channel(n.get("channel_id")) for n in inv.list_namespace_registrations()}
            if (len(prior) != 1 or p0.get("project_id") != NAMESPACE_BOOK_PROJECT
                    or p0.get("purpose") != "namespace" or p0.get("role") != "namespace"
                    or p0.get("origin_requester") != requester
                    or _ns_channel(p0.get("channel_id")) in namespace_held):
                return _refuse(kind, "this request was already used for something else — nothing changed",
                               audit, code="exists")
        if prior:
            cid, bk = int(prior[0]["channel_id"]), prior[0]["book_uuid"]
            audit.append({"step": "adopt_namespace_book", "channel_id": cid, "book_uuid": bk})
            if not dry_run and hasattr(stack, "finish_book_key"):
                stack.finish_book_key(bk, cid)         # made by the first run, maybe in another process; or not made yet
                paths = [keyring_path] if keyring_path else list(getattr(stack, "keyring_paths", None) or [])
                if paths and not all(acts.key_is_in(p, stack, bk) for p in paths):
                    acts.save_key(stack, paths)
                custody_inv = _dedicated_custody_inventory(stack, custody_book_uuid=custody_book_uuid,
                                                           custody_channel=custody_channel)
                if custody_inv is not None:            # the same record again supersedes in place
                    audit.append({"step": "register_key_custody", "adopted": True, "custody_ref": acts.record_custody(
                        stack, custody_inv, bk, signer=signer, committed_at=now)})
        else:
            keyring_paths = [keyring_path] if keyring_path else list(getattr(stack, "keyring_paths", None) or [])
            if not keyring_paths:
                return _refuse(kind, "no keyring_path: the namespace book's key would have nowhere to persist — "
                                     "nothing changed")
            from bootstrap import making  # noqa: PLC0415 — live-only, lazy
            note = None
            if making.keeps_notes(inv):
                # an earlier try may have made the channel and stopped before recording its book: that one is finished, or
                # this refuses and names it. (It is made at the root and placed later.)
                try:
                    note = making.look(inv, client, f"create_namespace:{origin}", me=configurator,
                                       requester=requester if request_uuid else configurator, signer=signer,
                                       once=bool(request_uuid) and making.for_one_request(request_uuid),
                                       done=lambda: _active_ns(inv, path) or [
                                           r for r in inv.list_book_registrations() if r.get("origin_request") == origin
                                           and (r.get("status") or "active") == "active"])
                except making.MakingRefused as exc:
                    return _not_made(kind, exc, audit)
            found = note.channel if note is not None else None
            if hasattr(stack, "require_escrow"):
                stack.require_escrow(kind)                               # a check: refuses, never writes
            if dry_run:
                # the same (read-only) decision the real call makes below
                custody = _dedicated_custody_inventory(stack, custody_book_uuid=custody_book_uuid,
                                                       custody_channel=custody_channel) is not None
                steps = [a["step"] for a in audit] + ["create_channel", "mint_book_key"] + (["register_key_custody"] if custody else []) + \
                    ["register_namespace_book"] + (["set_parent"] if parent_ch is not None else []) + \
                    ["mark_namespace"] + (["seal"] if sealed else []) + (["seat_admin"] if admin else []) + \
                    ["register_namespace"]
                return _planned(kind, stamp, path=path, parent_path=parent_path, parent_ch=parent_ch,
                                sealed=sealed, admin=admin, display=display, requester=requester,
                                request_uuid=request_uuid, channel_id=found,
                                book_uuid=acts.book_id(client, found) if found else None, audit=audit,
                                steps=steps, mint={"channel": found is None, "book_key": True, "key_custody": custody,
                                                   "keyring_paths": keyring_paths})
            def new_channel() -> int:                                    # no triage listener: see the docstring
                return client.create_channel(configurator, signer=signer)
            try:
                cid = note.run(new_channel) if note is not None else new_channel()
            except making.MakingRefused as exc:
                return _not_made(kind, exc, audit)
            bk = acts.book_id(client, cid)
            if found is None or client.book_uuid_of(cid) != bk:
                client.set_book_uuid(cid, bk, signer=signer)
            audit.append({"step": "create_channel", "channel_id": cid, "book_uuid": bk, **({"resumed": True} if found else {})})
            unkeyed = None
            try:
                stack.mint_book_key(bk)
                acts.save_key(stack, keyring_paths)
                audit.append({"step": "mint_book_key", "book_uuid": bk})
            except Exception as exc:  # noqa: BLE001 — raised below, once the book is recorded for the next run to adopt
                unkeyed = exc
            custody_inv = _dedicated_custody_inventory(stack, custody_book_uuid=custody_book_uuid,
                                                       custody_channel=custody_channel)
            if custody_inv is not None and unkeyed is None:         # no record of a key that is not there
                audit.append({"step": "register_key_custody", "custody_ref": acts.record_custody(
                    stack, custody_inv, bk, signer=signer, committed_at=now)})
            # The book's registration is stamped with the origin so an interrupted run adopts it instead of making a
            # second channel. A book whose key could not be made or saved is recorded too: the adoption finishes the key.
            inv.ensure_book_registration_type(signer=signer, committed_at=now)
            inv.file_book_registration(acts.namespace_book_record(
                bk, cid, path, parent=parent_ch, origin=origin, requester=requester if request_uuid else None),
                signer=signer, committed_at=now)
            audit.append({"step": "register_namespace_book", "channel_id": cid})
            if unkeyed is not None:
                raise RuntimeError(f"the namespace book was made (ch{cid}, {bk}) and recorded, but has no key yet; the same "
                                   f"act again adopts it and finishes: {unkeyed}") from unkeyed

    # chain: parent first (only a childless channel moves, and a fresh one is), then the mark
    current = client.channel_parent(cid)
    if current != parent_ch:
        if current is not None:
            return _refuse(kind, f"ch{cid} sits under ch{current} on chain, not under {parent_path or 'the root'} — "
                                 f"look before moving it", audit, channel_id=cid)
    if dry_run:
        # an existing or adoptable namespace: only what is missing (reads only, exactly the real call's tests)
        steps = [a["step"] for a in audit]
        adopts = any(a["step"] == "adopt_namespace_book" for a in audit)        # a first run stopped: its key and custody too
        no_key = adopts and hasattr(stack, "finish_book_key") and bk not in stack.keyring.book_uuids()
        custody = adopts and _dedicated_custody_inventory(stack, custody_book_uuid=custody_book_uuid,
                                                          custody_channel=custody_channel) is not None
        steps += (["finish_book_key"] if no_key else []) + (["register_key_custody"] if custody else [])
        steps += (["set_parent"] if current != parent_ch else []) + \
            (["mark_namespace"] if not client.is_namespace(cid) else []) + \
            (["seal"] if sealed and not (client.is_sealed(cid) if hasattr(client, "is_sealed") else False) else []) + \
            (["seat_admin"] if admin and requester not in list(client.channel_actants(cid)) else []) + \
            (["register_namespace"] if not held else [])
        return _planned(kind, stamp, path=path, parent_path=parent_path, parent_ch=parent_ch, sealed=sealed,
                        admin=admin, display=display, requester=requester, request_uuid=request_uuid,
                        channel_id=cid, book_uuid=bk, audit=audit, steps=steps,
                        mint={"channel": False, "book_key": no_key, "key_custody": custody})
    if current != parent_ch:
        client.set_channel_parent(cid, parent_ch, signer=signer)
        audit.append({"step": "set_parent", "channel_id": cid, "parent": parent_ch})
    if not client.is_namespace(cid):
        client.mark_namespace(cid, True, signer=signer)
        audit.append({"step": "mark_namespace", "channel_id": cid})
    # the request's asks, each idempotent: a re-drive finishes what an interrupted first drive left
    if sealed and not (client.is_sealed(cid) if hasattr(client, "is_sealed") else False):
        client.set_channel_sealed(cid, True, signer=signer)
        audit.append({"step": "seal", "channel_id": cid})
    if admin and requester not in list(client.channel_actants(cid)):
        if isinstance(deployment, dict) and deployment.get("directory_databook"):    # O18′: a workstation only
            from content.machine_seat import seat_refusal as _machine_seat_refusal  # noqa: PLC0415

            from .machines import read_directory  # noqa: PLC0415
            try:
                why = _machine_seat_refusal(read_directory(stack, deployment, [requester]), requester, "writer",
                                            namespace=True, headless_by_hand=False)
            except Exception as exc:  # noqa: BLE001
                why = f"the directory could not be read to tell whether the requester is a machine ({exc})"
            if why:
                return _refuse(kind, why, audit, channel_id=cid)
        client.add_actant(cid, requester, signer=signer)
        audit.append({"step": "seat_admin", "channel_id": cid, "address": requester})
    if not held:
        inv.ensure_namespace_registration_type(signer=signer, committed_at=now)
        inv.file_namespace_registration(acts.namespace_record(
            cid, bk, path, parent=parent_ch, sealed=sealed, origin=origin,
            requester=requester if request_uuid else None, display=display, created_at=now),
            signer=signer, committed_at=now)
        audit.append({"step": "register_namespace", "channel_id": cid, "path": path})
    out = {"tool": kind, "status": "done", "ledger": stamp, "path": path, "channel_id": cid,
           "book_uuid": bk, "parent_channel": parent_ch, "audit": audit}
    if request_uuid:
        out.update(request_uuid=request_uuid, requester=requester, display=display, sealed=sealed,
                   admin_seated=bool(admin))
    return out


@tool("place_in_namespace")
def place_in_namespace(ctx: Any, *, channel_id: Any, namespace_path: Any, role: Optional[str] = None,
                       committed_at: Optional[str] = None, inventory_book_uuid: Optional[str] = None,
                       inventory_channel: Any = None) -> dict:
    """Place an existing book under a namespace (plan §14.1): its chain parent becomes the namespace, and its
    ledger registration is re-filed with `namespace_channel` and `role`. Its channel, uuid, key, seats and
    commits are untouched. Idempotent: a book already under that namespace (chain) with a matching record
    (ledger) is left alone; either half missing is completed.

    Refused with nothing changed: no active registration for the channel; the channel is itself a namespace;
    it already sits under ANOTHER parent on chain; the namespace is not in the ledger or not marked on chain."""
    from physical.app_registry import BOOK_ROLES  # noqa: PLC0415

    kind = "place_in_namespace"
    now = committed_at or _now()
    audit: list = []
    cid = _ns_channel(channel_id)
    if cid is None or cid <= 0:
        return _refuse(kind, f"channel_id={channel_id!r} is not a channel — nothing changed", code="invalid")
    if role is not None and role not in BOOK_ROLES:
        return _refuse(kind, f"role={role!r} is not one of {BOOK_ROLES} — nothing changed", code="invalid")
    _s, inv, routed, stamp = _ledger(ctx, kind, inventory_book_uuid=inventory_book_uuid,
                                     inventory_channel=inventory_channel)
    if routed:
        return routed
    stack, client, refused = _client_and_signer(ctx, kind)
    if refused:
        return refused
    held = _active_ns(inv, str(namespace_path))
    if len(held) != 1:
        return _refuse(kind, f"namespace {namespace_path!r} is not (uniquely) in the ledger — nothing changed",
                       code="not_found")
    ns_ch = _ns_channel(held[0].get("channel_id"))
    if ns_ch == cid:
        return _refuse(kind, "a namespace cannot be placed inside itself — nothing changed", code="invalid")
    if not client.is_namespace(ns_ch):
        return _refuse(kind, f"{namespace_path} (ch{ns_ch}) is not marked a namespace on chain — nothing changed")
    regs = _active_reg_for_channel(inv, cid)
    if len(regs) != 1:
        return _refuse(kind, f"ch{cid} has {len(regs)} active registrations in this ledger (needs exactly one) — "
                             f"nothing changed", code="not_found")
    reg = regs[0]
    if client.is_namespace(cid):
        return _refuse(kind, f"ch{cid} is a namespace on chain, not a book — nothing changed")
    # AN OPERATOR'S OWN REQUEST BOOK NEVER SITS UNDER A NAMESPACE: whoever writes to the namespace governs every channel
    # below it. (The custodian's shared one is under /system, where founding puts it.)
    from physical.request_books import own_request_books  # noqa: PLC0415
    try:
        own = {b["channel"] for b in own_request_books(stack, stamp["channel"], getattr(ctx.signer, "ss58_address", None))}
    except Exception as exc:  # noqa: BLE001
        return _refuse(kind, f"could not read which books are operators' own request books ({type(exc).__name__}) — "
                             f"nothing changed")
    if cid in own:
        return _refuse(kind, f"ch{cid} is an operator's own request book — nothing changed", code="invalid")
    role = role or _role(reg)
    current = client.channel_parent(cid)
    if current not in (None, ns_ch):
        return _refuse(kind, f"ch{cid} already sits under ch{current} on chain — look before moving it; "
                             f"nothing changed")
    if current is None:
        client.set_channel_parent(cid, ns_ch, signer=ctx.signer)
        audit.append({"step": "set_parent", "channel_id": cid, "parent": ns_ch})
    if _ns_channel(reg.get("namespace_channel")) != ns_ch or reg.get("role") != role:
        _refile_registration(inv, reg, signer=ctx.signer, committed_at=now, namespace_channel=ns_ch, role=role)
        audit.append({"step": "refile_registration", "channel_id": cid, "namespace_channel": ns_ch, "role": role})
    return {"tool": kind, "status": "done", "ledger": stamp, "channel_id": cid, "namespace": namespace_path,
            "namespace_channel": ns_ch, "role": role, "audit": audit}


@tool("set_project_namespace")
def set_project_namespace(ctx: Any, *, project_id: Any, namespace_path: Any = None, details_from: Any = None,
                          committed_at: Optional[str] = None, inventory_book_uuid: Optional[str] = None,
                          inventory_channel: Any = None) -> dict:
    """Re-file a project's ledger record with the namespace it lives in (`namespace_channel`), or without one
    when `namespace_path` is None (the rollback). Every other field of the project record is kept. No book moves.

    The project's own details (its manifest) go along into the new namespace's own book, so it can still be archived
    there, also after the old namespace is retired (`project_details`): copy, then ledger, then the old copy leaves the old
    book's list. An old copy that could not be taken off changes nothing about the project: `done`, with a `warning`.
    A temporary seat of the custodian that did not come off is said in `seat_left`. `failed`: the details could not be
    written, and the project is where it was. A project without details is re-filed in the ledger alone, and so is one that
    goes to no namespace (its details stay where they are, and the next move finds them). `details` says which it was:
    moved, there, none or stay. `details_from` (a namespace's channel) says whose copy counts when this tool cannot
    tell; every other copy then goes. Idempotent: running it again finishes a run that died (it then reads every namespace's
    book once), and brings along the details an earlier version of this tool left behind."""
    from physical.app_registry import project_id_of  # noqa: PLC0415

    from ..design.acts import project_record_like  # noqa: PLC0415
    from ..design.contents import manifest_at  # noqa: PLC0415
    from .. import project_details as details  # noqa: PLC0415 — call-time (cycle)
    from .governance import NamespaceSeatLeft, _signer_address  # noqa: PLC0415

    kind = "set_project_namespace"
    now = committed_at or _now()
    _s, inv, routed, stamp = _ledger(ctx, kind, inventory_book_uuid=inventory_book_uuid,
                                     inventory_channel=inventory_channel)
    if routed:
        return routed
    if getattr(ctx, "signer", None) is None:
        return _refuse(kind, "no signer: the custodian's key is not armed on this hand — nothing changed")
    found = [p for p in inv.list_projects() if project_id_of(p) == str(project_id)
             and (p.get("status") or "active") == "active"]
    if len(found) != 1:
        return _refuse(kind, f"project {project_id!r} has {len(found)} active records — nothing changed",
                       code="not_found")
    ns_ch = None
    if namespace_path is None and details_from is not None:
        return _refuse(kind, "details_from says whose details go along, and to no namespace none do — nothing changed",
                       code="invalid")
    if namespace_path is not None:
        held = _active_ns(inv, str(namespace_path))
        if len(held) != 1:
            return _refuse(kind, f"namespace {namespace_path!r} is not (uniquely) in the ledger — nothing changed",
                           code="not_found")
        ns_ch = _ns_channel(held[0].get("channel_id"))
    p, pid = found[0], str(project_id)
    was = _ns_channel(p.get("namespace_channel"))
    out: dict = {"tool": kind, "status": "done", "ledger": stamp, "project_id": pid, "namespace_channel": ns_ch}
    audit: list = []
    held_at: Any = None
    stands = False                                    # the details are in the new namespace's book already
    if ns_ch is not None:
        # EVERY gate before the first write: where the details are, and whether they may go
        try:
            held_at = details.find(_s, inv, pid, was,
                                   chosen=None if details_from is None else _ns_channel(details_from) or 0,
                                   settled=was == ns_ch)
            stands = held_at.manifest is not None and held_at.channel == ns_ch and (
                was == ns_ch or manifest_at(held_at.manifest, str(namespace_path), ns_ch) == held_at.manifest)
            why = None if held_at.manifest is None or stands else \
                details.refusal(_s, inv, held_at.channel, ns_ch, _signer_address(ctx.signer))
        except details.Unclear as exc:
            return _refuse(kind, f"{exc} — nothing changed", code="details_unclear")
        except Exception as exc:  # noqa: BLE001
            return _refuse(kind, f"could not read where the details of project {pid} are, or who may write in "
                                 f"{namespace_path} ({type(exc).__name__}) — nothing changed", code="details_unclear")
        if why:
            return _refuse(kind, f"the project's own details go along with it, and they cannot: {why} — nothing changed",
                           code="namespace_not_writable")
    if held_at is None:
        out["details"] = "stay"
    elif held_at.manifest is None:
        out["details"] = "none"
        said = [f"the books of {', '.join(held_at.unread)} could not be read"] if held_at.unread else []
        if held_at.foreign:
            said.append(f"those under this id in {', '.join(held_at.foreign)} name no book of this project")
        if said:
            out["warning"] = (f"no details of project {pid} were found, and {'; '.join(said)}; without them the project "
                              f"cannot be archived")
    elif stands:
        out["details"] = "there"
    else:
        try:
            details.put(_s, inv, held_at.manifest, str(namespace_path), ns_ch, signer=ctx.signer, audit=audit,
                        committed_at=now)
        except Exception as exc:  # noqa: BLE001 — the ledger is untouched, so the old copy is still the one that counts
            left = isinstance(exc, NamespaceSeatLeft)
            return {**out, "status": "failed", "namespace_channel": was, "audit": audit,
                    **({"seat_left": str(exc)} if left else {}),
                    "reason": (f"the custodian's temporary seat on {namespace_path} did not come off, so the move stopped "
                               f"there: {exc}" if left else
                               f"the details of project {pid} could not be written in {namespace_path} "
                               f"({type(exc).__name__}: {exc})")
                              + ". The project is still recorded where it was; run this again"}
        out["details"] = "moved"
    if was == ns_ch:
        audit.append({"step": "already_filed"})
    else:
        inv.ensure_project_type(signer=ctx.signer, committed_at=now)
        inv.file_project(project_record_like(p, namespace_channel=ns_ch), signer=ctx.signer, committed_at=now)
        audit.append({"step": "refile_project", "namespace_channel": ns_ch})
    if held_at is not None and held_at.manifest is not None:
        # a run that finds it all in place may be finishing one that died: it looks everywhere
        out.update(details.settle(_s, inv, pid, str(namespace_path), ns_ch, held_at, signer=ctx.signer, audit=audit,
                                  committed_at=now, sweep=stands and was == ns_ch and details_from is None,
                                  seats=was == ns_ch))
    return {**out, "audit": audit}


@tool("unplace_from_namespace")
def unplace_from_namespace(ctx: Any, *, channel_id: Any, committed_at: Optional[str] = None,
                           inventory_book_uuid: Optional[str] = None, inventory_channel: Any = None) -> dict:
    """ROLLBACK of `place_in_namespace` (plan §14.5): the book goes back to the chain root (only the chain
    custodian may do that) and its registration is re-filed without `namespace_channel` / `role`. Idempotent.
    Refused with nothing changed when the channel is itself a namespace or has no single active registration."""
    kind = "unplace_from_namespace"
    now = committed_at or _now()
    audit: list = []
    cid = _ns_channel(channel_id)
    if cid is None or cid <= 0:
        return _refuse(kind, f"channel_id={channel_id!r} is not a channel — nothing changed", code="invalid")
    _s, inv, routed, stamp = _ledger(ctx, kind, inventory_book_uuid=inventory_book_uuid,
                                     inventory_channel=inventory_channel)
    if routed:
        return routed
    stack, client, refused = _client_and_signer(ctx, kind)
    if refused:
        return refused
    regs = _active_reg_for_channel(inv, cid)
    if len(regs) != 1:
        return _refuse(kind, f"ch{cid} has {len(regs)} active registrations (needs exactly one) — nothing changed",
                       code="not_found")
    if client.is_namespace(cid):
        return _refuse(kind, f"ch{cid} is a namespace — use retire_namespace; nothing changed")
    if client.channel_parent(cid) is not None:
        client.set_channel_parent(cid, None, signer=ctx.signer)
        audit.append({"step": "set_parent", "channel_id": cid, "parent": None})
    reg = regs[0]
    if reg.get("namespace_channel") is not None or reg.get("role") is not None:
        _refile_registration(inv, reg, signer=ctx.signer, committed_at=now, namespace_channel=None, role=None)
        audit.append({"step": "refile_registration", "channel_id": cid, "namespace_channel": None})
    return {"tool": kind, "status": "done", "ledger": stamp, "channel_id": cid, "audit": audit}


@tool("retire_namespace")
def retire_namespace(ctx: Any, *, path: Any, committed_at: Optional[str] = None,
                     inventory_book_uuid: Optional[str] = None, inventory_channel: Any = None) -> dict:
    """ROLLBACK of `create_namespace` (plan §14.5), bottom-up: refused while anything still sits under it
    (on chain, or in the ledger). Then the namespace channel goes back to the root, is UNMARKED, its
    registration is filed `retired`, and its own book's registration is filed `retired` too. The channel
    itself cannot be deleted and is never pooled (§7: it may have held the namespace book's commits)."""
    from physical.app_registry import build_namespace_registration  # noqa: PLC0415

    kind = "retire_namespace"
    now = committed_at or _now()
    audit: list = []
    _s, inv, routed, stamp = _ledger(ctx, kind, inventory_book_uuid=inventory_book_uuid,
                                     inventory_channel=inventory_channel)
    if routed:
        return routed
    stack, client, refused = _client_and_signer(ctx, kind)
    if refused:
        return refused
    held = _active_ns(inv, str(path))
    if len(held) != 1:
        return _refuse(kind, f"namespace {path!r} is not (uniquely) active in the ledger — nothing changed",
                       code="not_found")
    ns = held[0]
    if ns.get("origin_request") != _N2_ORIGIN + str(path):
        return _refuse(kind, f"{path} was not made by this migration — its rollback will not retire it; nothing changed")
    cid = _ns_channel(ns.get("channel_id"))
    inside = [r for r in inv.list_book_registrations() if (r.get("status") or "active") == "active"
              and _ns_channel(r.get("namespace_channel")) == cid and r.get("role") != "namespace"]
    kids = [n for n in inv.list_namespace_registrations() if _ns_channel(n.get("parent_channel")) == cid]
    chain_kids = client.namespace_child_count(cid) if hasattr(client, "namespace_child_count") else 0
    if inside or kids or chain_kids:
        return _refuse(kind, f"{path} still holds {len(inside)} book(s) and {len(kids)} namespace(s) in the ledger "
                             f"and {chain_kids} child channel(s) on chain — unplace them first; nothing changed")
    projects = sorted(str(p.get("project_id")) for p in inv.list_projects()
                      if (p.get("status") or "active") == "active" and _ns_channel(p.get("namespace_channel")) == cid)
    if projects:
        return _refuse(kind, f"{path} is still where project(s) {', '.join(projects)} are recorded — record them "
                             f"in another namespace first, or in none (set_project_namespace); nothing changed")
    if client.channel_parent(cid) is not None:
        client.set_channel_parent(cid, None, signer=ctx.signer)
        audit.append({"step": "set_parent", "channel_id": cid, "parent": None})
    if client.is_namespace(cid):
        client.mark_namespace(cid, False, signer=ctx.signer)
        audit.append({"step": "unmark_namespace", "channel_id": cid})
    # the namespace's OWN book first, then the namespace: a crash between the two leaves an active namespace
    # (which a re-run finishes), never an orphaned active book nothing reports
    from physical.app_registry import build_book_registration, project_id_of  # noqa: PLC0415
    for reg in _active_reg_for_channel(inv, cid):
        inv.file_book_registration(build_book_registration(
            reg["book_uuid"], cid, project_id_of(reg), purpose=reg.get("purpose") or "", status="retired",
            name=reg.get("name"), label=reg.get("label"), description=reg.get("description"),
            origin_request=reg.get("origin_request"), origin_requester=reg.get("origin_requester"),
            namespace_channel=_ns_channel(reg.get("namespace_channel")), role=reg.get("role"),
            lifecycle=reg.get("lifecycle"), history=reg.get("history")),
            signer=ctx.signer, committed_at=now)
        audit.append({"step": "retire_namespace_book", "channel_id": cid})
    inv.file_namespace_registration(build_namespace_registration(
        cid, ns["book_uuid"], str(path), parent_channel=_ns_channel(ns.get("parent_channel")),
        sealed=bool(ns.get("sealed", False)), status="retired", origin_request=ns.get("origin_request"),
        created_at=ns.get("created_at"), lifecycle=ns.get("lifecycle"), history=ns.get("history")),
        signer=ctx.signer, committed_at=now)
    audit.append({"step": "retire_registration", "channel_id": cid})
    return {"tool": kind, "status": "done", "ledger": stamp, "path": str(path), "channel_id": cid, "audit": audit}


@tool("register_existing_book")
def register_existing_book(ctx: Any, *, channel_id: Any, project_id: Any, purpose: Any, status: str = "active",
                           note: str = "", committed_at: Optional[str] = None, inventory_book_uuid: Optional[str] = None,
                           inventory_channel: Any = None) -> dict:
    """Register a book that is ON CHAIN but missing from the ledger (plan §14: mummai ch73/ch74) — a ledger write
    only. The chain must hold the channel, this custodian must be its custodian, and its bound book uuid must be
    the canonical one for the channel. `status="retired"` registers it straight into retirement (its project
    need not be in the ledger: the record exists to account for the channel, not to put it back in use); an
    `active` registration needs an active project. Idempotent; refused with nothing changed otherwise."""
    from content.book_id import book_uuid as _book_uuid  # noqa: PLC0415
    from physical.app_registry import build_book_registration, project_id_of  # noqa: PLC0415
    from .governance import _signer_address  # noqa: PLC0415

    kind = "register_existing_book"
    now = committed_at or _now()
    cid = _ns_channel(channel_id)
    if cid is None or cid <= 0:
        return _refuse(kind, f"channel_id={channel_id!r} is not a channel — nothing changed", code="invalid")
    if purpose not in ("code", "data") or status not in ("active", "retired") or not project_id:
        return _refuse(kind, "needs a project_id, a purpose (code or data) and a status (active or retired) — "
                             "nothing changed", code="invalid")
    _s, inv, routed, stamp = _ledger(ctx, kind, inventory_book_uuid=inventory_book_uuid,
                                     inventory_channel=inventory_channel)
    if routed:
        return routed
    stack, client, refused = _client_and_signer(ctx, kind)
    if refused:
        return refused
    filed = [r for r in inv.list_book_registrations() if _ns_channel(r.get("channel_id")) == cid]
    if any((r.get("status") or "active") == status and project_id_of(r) == str(project_id) for r in filed):
        return {"tool": kind, "status": "done", "ledger": stamp, "channel_id": cid,
                "audit": [{"step": "already_registered"}]}
    if filed:
        return _refuse(kind, f"ch{cid} is already in the ledger ({filed[0].get('status')}, project "
                             f"{project_id_of(filed[0])}) — nothing changed", code="exists")
    from physical.app_registry import SYSTEM_APPS  # noqa: PLC0415
    known = {project_id_of(p) for p in inv.list_projects()}
    if str(project_id) not in known and str(project_id) not in SYSTEM_APPS:
        return _refuse(kind, f"project {project_id!r} has no record in this ledger (every book belongs to a project) — "
                             f"use a system project and a note; nothing changed", code="not_found")
    if status == "active" and str(project_id) not in SYSTEM_APPS and str(project_id) not in {
            project_id_of(p) for p in inv.list_projects() if (p.get("status") or "active") == "active"}:
        return _refuse(kind, f"project {project_id!r} is not active in this ledger — nothing changed", code="not_found")
    try:
        owner = client.channel_custodian_of(cid)
        bound = client.book_uuid_of(cid) if hasattr(client, "book_uuid_of") else None
        want = _book_uuid(client.genesis_hash(), cid)
    except Exception as exc:  # noqa: BLE001
        return _refuse(kind, f"could not read ch{cid} from the chain ({exc!r}) — nothing changed")
    if owner is None:
        return _refuse(kind, f"ch{cid} does not exist on chain — nothing changed", code="not_found")
    if owner != _signer_address(ctx.signer):
        return _refuse(kind, f"ch{cid}'s custodian on chain is {owner}, not this custodian — nothing changed")
    if bound is not None and bound != want:
        return _refuse(kind, f"ch{cid} is bound to book {bound}, not the canonical {want} — nothing changed")
    if bound is None and status == "active":
        return _refuse(kind, f"ch{cid} has no book uuid bound on chain — an active registration would claim a "
                             f"binding the chain lacks; nothing changed")
    inv.ensure_book_registration_type(signer=ctx.signer, committed_at=now)
    inv.file_book_registration(build_book_registration(
        want, cid, str(project_id), purpose=purpose, status=status, origin_request=_origin(cid, "register"),
        description=(f"book {want} (ch{cid}) registered by the namespace migration under {project_id}"
                     + (f": {note}" if note else ""))),
        signer=ctx.signer, committed_at=now)
    return {"tool": kind, "status": "done", "ledger": stamp, "channel_id": cid, "book_uuid": want,
            "audit": [{"step": "register", "status": status, "bound_on_chain": bound is not None}]}


@tool("retire_book")
def retire_book(ctx: Any, *, channel_id: Any, committed_at: Optional[str] = None,
                inventory_book_uuid: Optional[str] = None, inventory_channel: Any = None) -> dict:
    """Retire a book that held content (plan §7): every seat comes off on chain (writers, then readers), and its
    registration is re-filed `retired`, every field carried. Its history stays readable to the custodian, and
    links into it keep resolving; the channel is never reused. Idempotent: an already-retired book with no seats
    is left alone; a retired one whose seats survived an interrupted run has them cleared.

    Refused with nothing changed: no registration for the channel; the channel is a namespace; this custodian is
    not the channel's configurator (the seats could not be cleared)."""
    from .governance import _namespace_channels, _registration_like, _signer_address  # noqa: PLC0415

    kind = "retire_book"
    now = committed_at or _now()
    cid = _ns_channel(channel_id)
    if cid is None or cid <= 0:
        return _refuse(kind, f"channel_id={channel_id!r} is not a channel — nothing changed", code="invalid")
    _s, inv, routed, stamp = _ledger(ctx, kind, inventory_book_uuid=inventory_book_uuid,
                                     inventory_channel=inventory_channel)
    if routed:
        return routed
    stack, client, refused = _client_and_signer(ctx, kind)
    if refused:
        return refused
    regs = [r for r in inv.list_book_registrations() if _ns_channel(r.get("channel_id")) == cid]
    if not regs:
        return _refuse(kind, f"ch{cid} has no registration in this ledger — register it first; nothing changed",
                       code="not_found")
    actives = [r for r in regs if (r.get("status") or "active") == "active"]
    if len(actives) > 1 or len({r.get("book_uuid") for r in regs}) > 1:
        return _refuse(kind, f"ch{cid} carries more than one registration ({len(regs)}) — reconcile first; "
                             f"nothing changed", code="ambiguous")
    reg = actives[0] if actives else regs[0]
    if reg.get("role") == "namespace" or cid in _namespace_channels(inv) or client.is_namespace(cid):
        return _refuse(kind, f"ch{cid} is a namespace — use retire_namespace; nothing changed")
    if client.channel_parent(cid) is not None:
        return _refuse(kind, f"ch{cid} sits under a namespace on chain — unplace it first; nothing changed")
    try:
        retired = _registration_like(reg, status="retired")
    except ValueError as exc:
        return _refuse(kind, f"ch{cid}: {exc} — nothing changed")
    me = _signer_address(ctx.signer)
    if hasattr(client, "channel_configurator") and client.channel_configurator(cid) != me:
        return _refuse(kind, f"ch{cid} is not configured by this custodian, so its seats cannot be cleared — "
                             f"nothing changed")
    audit: list = []
    for a in list(client.channel_actants(cid)):
        client.remove_actant(cid, a, signer=ctx.signer)
        audit.append({"step": "remove_writer", "address": a})
    for listener in list(client.channel_listeners(cid)):
        client.remove_listener(cid, listener, signer=ctx.signer)
        audit.append({"step": "remove_reader", "address": listener})
    if (reg.get("status") or "active") != "retired":
        inv.file_book_registration(retired, signer=ctx.signer, committed_at=now)
        audit.append({"step": "file_retired"})
    return {"tool": kind, "status": "done", "ledger": stamp, "channel_id": cid, "book_uuid": reg.get("book_uuid"),
            "from_project": project_id_of_safe(reg), "audit": audit,
            "seats_cleared": {"actants": [a["address"] for a in audit if a["step"] == "remove_writer"],
                              "listeners": [a["address"] for a in audit if a["step"] == "remove_reader"]}}


def _is_uuid(value: Any) -> bool:
    """A request's uuid, as `physical.requests` mints it: a string that parses as a UUID (never N2's path keys)."""
    import uuid as _uuid  # noqa: PLC0415
    if not isinstance(value, str) or not value:
        return False
    try:
        _uuid.UUID(value)
    except ValueError:
        return False
    return True


#: the roles a projectless book NS2a filed under the system project can carry (never `namespace`: a namespace's
#: own book belongs to the system project on purpose)
_PROJECTLESS_ROLES = ("repo", "volume", "team")


def _ns2a_projectless(reg: dict) -> bool:
    """Was `reg` filed by NS2a for a book with a namespace and NO project? NS2a had to name a project (the schema
    required one) and named the system project; it stamped the request (`origin_request`, a request uuid — never
    N2's `n2:` keys) and the requester, and the namespace and role. A book the custodian deliberately made in the
    system project looks the same, which is why the dry run lists and the apply takes channels BY NAME."""
    from .governance import PROJECTLESS_BOOK_PROJECT  # noqa: PLC0415 — call-time (cycle)
    origin = str(reg.get("origin_request") or "")
    return ((reg.get("status") or "active") == "active" and reg.get("project_id") == PROJECTLESS_BOOK_PROJECT
            and reg.get("role") in _PROJECTLESS_ROLES and reg.get("namespace_channel") is not None
            and bool(origin) and not origin.startswith("n2:") and bool(reg.get("origin_requester")))


@tool("refile_projectless_books")
def refile_projectless_books(ctx: Any, *, dry_run: bool = True, channel_ids: Any = None,
                             committed_at: Optional[str] = None, inventory_book_uuid: Optional[str] = None,
                             inventory_channel: Any = None) -> dict:
    """NS2b's one-time repair of what NS2a filed: a book with a namespace and NO project was registered under the
    system project (`arann`) because `book_registration` still required a project. Since 1.4.0 it need not, so
    each such registration is re-filed with NO project (grouped under its namespace) and its system-project copy
    is filed `retired` — the new copy first, so the ledger's dedupe (active wins) answers correctly at every
    instant. A ledger write only: no chain call, no seat or key changes; the book's channel, namespace, role,
    request stamp and requester are carried unchanged.

    `dry_run=True` (the default) lists the candidates and writes nothing. Applying needs `channel_ids` — the
    channels the operator read in the dry run and chose — because a book the custodian deliberately made in the
    system project looks the same. A channel named that is not a candidate is refused, with nothing written.
    Runs per chain, on the operator's word."""
    from physical.app_registry import build_book_registration  # noqa: PLC0415

    kind = "refile_projectless_books"
    now = committed_at or _now()
    _s, inv, routed, stamp = _ledger(ctx, kind, inventory_book_uuid=inventory_book_uuid,
                                     inventory_channel=inventory_channel)
    if routed:
        return routed
    candidates = [r for r in inv.list_book_registrations() if _ns2a_projectless(r)]
    rows = [{"channel_id": _ns_channel(r.get("channel_id")), "book_uuid": r.get("book_uuid"),
             "namespace_channel": _ns_channel(r.get("namespace_channel")), "role": r.get("role"),
             "origin_request": r.get("origin_request"), "origin_requester": r.get("origin_requester")}
            for r in candidates]
    if dry_run:
        return {"tool": kind, "status": "done", "dry_run": True, "ledger": stamp, "candidates": rows,
                "note": "nothing written; re-run with dry_run=false and the channel_ids to re-file"}
    if getattr(ctx, "signer", None) is None:
        return _refuse(kind, "no signer: the custodian's key is not armed on this hand — nothing changed")
    if not isinstance(channel_ids, (list, tuple)) or not channel_ids:
        return _refuse(kind, "applying needs channel_ids: the channels chosen from the dry run — nothing changed",
                       code="invalid")
    wanted = [_ns_channel(c) for c in channel_ids]
    by_ch = {_ns_channel(r.get("channel_id")): r for r in candidates}
    missing = [c for c in wanted if c not in by_ch]
    if None in wanted or missing:
        return _refuse(kind, f"not candidates (see the dry run): {missing or channel_ids} — nothing changed",
                       code="not_found")
    inv.ensure_book_registration_type(signer=ctx.signer, committed_at=now)
    audit: list = []
    for ch in wanted:
        reg = by_ch[ch]
        common = dict(purpose=reg.get("purpose") or "", origin_request=reg.get("origin_request"),
                      origin_requester=reg.get("origin_requester"),
                      namespace_channel=_ns_channel(reg.get("namespace_channel")), role=reg.get("role"),
                      lifecycle=reg.get("lifecycle"), history=reg.get("history"))
        inv.file_book_registration(build_book_registration(reg["book_uuid"], int(reg["channel_id"]), None,
                                                           **common), signer=ctx.signer, committed_at=now)
        inv.file_book_registration(build_book_registration(
            reg["book_uuid"], int(reg["channel_id"]), reg["project_id"], status="retired", name=reg.get("name"),
            label=reg.get("label"), description=reg.get("description"), **common),
            signer=ctx.signer, committed_at=now)
        audit.append({"step": "refile_projectless", "channel_id": ch, "book_uuid": reg["book_uuid"]})
    return {"tool": kind, "status": "done", "dry_run": False, "ledger": stamp, "audit": audit}


def project_id_of_safe(reg: dict) -> Any:
    try:
        from physical.app_registry import project_id_of  # noqa: PLC0415
        return project_id_of(reg)
    except Exception:  # noqa: BLE001
        return reg.get("project_id")


# ---- create_repo (kilai build plan K1) -------------------------------------------------------------------------

def repo_request_uuid(path: str, name: str) -> str:
    """The idempotency key of `create_repo`: deterministic on (path, name), so a re-run — after a timeout, or
    the next `namespace-migrate.py apply` — ADOPTS the book the first run made (`create_book`'s re-drive) and
    never makes a second one. Per ledger, so the same tree on two chains makes one book on each."""
    from uuid import NAMESPACE_URL, uuid5  # noqa: PLC0415

    return str(uuid5(NAMESPACE_URL, f"mnem:create_repo:{path}/{name}"))


@tool("create_repo")
def create_repo(ctx: Any, *, path: Any, name: Any, publishers: Any = (), configurator: Optional[str] = None,
                keyring_path: Optional[str] = None, custody_book_uuid: Optional[str] = None,
                custody_channel: Optional[Any] = None, committed_at: Optional[str] = None,
                inventory_book_uuid: Optional[str] = None, inventory_channel: Any = None,
                deliver: Optional[Any] = None, dry_run: Any = False, deployment: Optional[dict] = None) -> dict:
    """Make the repo `name` in namespace `path`: a code book with NO project, named `name` there (its
    registration and the namespace's `children/` entry), so `mnem::<chain>/<path>/<name>` resolves to it.

    It is `create_book(namespace=path, purpose="code", name=name)` for the FIRST publisher (the custodian when
    none is named), keyed on `repo_request_uuid(path, name)` so a re-run adopts rather than doubles. Every
    other publisher is then seated as a writer, and each is handed the book's key through `deliver` when the
    hand has one (the mnem-toolbox wrapper injects it by signature); a key that could not be delivered is
    reported per address, never hidden behind a `done`.

    Refused with nothing written: a malformed name or publisher list; a namespace the ledger does not hold or
    the chain does not mark (`create_book`'s own resolution); another active code book already holding the
    name in that namespace. `dry_run` reads only and answers `planned`."""
    from .governance import _signer_address, book_name_refusal, create_book  # noqa: PLC0415

    kind = "create_repo"
    spec = repo_spec({"name": name, "publishers": list(publishers or [])})
    if isinstance(spec, str):
        return _refuse(kind, f"{spec} — nothing changed", code="invalid")
    try:
        from physical.app_registry import validate_namespace_path  # noqa: PLC0415
        path = validate_namespace_path(path)
    except ValueError as exc:
        return _refuse(kind, f"{exc} — nothing changed", code="invalid")
    assert book_name_refusal(spec["name"], projectless=True) is None
    _stack, _client, refused = _client_and_signer(ctx, kind)
    if refused:
        return refused
    me = _signer_address(ctx.signer)
    configurator = configurator or me
    if configurator != me:
        return _refuse(kind, f"the configurator {configurator} is not the signer {me} — nothing changed")
    pubs = spec["publishers"]
    first = pubs[0] if pubs else configurator
    req = repo_request_uuid(path, spec["name"])

    _s, inv, routed, stamp = _ledger(ctx, kind, inventory_book_uuid=inventory_book_uuid,
                                     inventory_channel=inventory_channel)
    if routed:
        return routed
    held_ns = _active_ns(inv, path)
    if len(held_ns) != 1:
        return _refuse(kind, f"namespace {path} is not (uniquely) in the ledger — nothing changed", code="not_found")
    ns_ch = _ns_channel(held_ns[0].get("channel_id"))
    others = [b for b in inv.list_book_registrations()
              if (b.get("status") or "active") == "active" and _ns_channel(b.get("namespace_channel")) == ns_ch
              and b.get("name") == spec["name"] and b.get("origin_request") != req]
    if others:
        return _refuse(kind, f"{path} already holds a book named {spec['name']!r} (ch{others[0].get('channel_id')}), "
                             f"made outside create_repo — nothing changed", code="conflict")
    if dry_run:
        mine = [b for b in inv.list_book_registrations()
                if (b.get("status") or "active") == "active" and b.get("origin_request") == req]
        return {"tool": kind, "status": "planned", "ledger": stamp, "path": path, "name": spec["name"],
                "namespace_channel": ns_ch, "requester": first, "publishers": pubs,
                "exists": bool(mine), "channel_id": _ns_channel(mine[0].get("channel_id")) if mine else None,
                "request_uuid": req}

    out = create_book(ctx, requester=first, configurator=configurator, namespace=path, purpose="code",
                      name=spec["name"], request_uuid=req, keyring_path=keyring_path,
                      custody_book_uuid=custody_book_uuid, custody_channel=custody_channel,
                      committed_at=committed_at, inventory_book_uuid=inventory_book_uuid,
                      inventory_channel=inventory_channel, deliver=deliver, deployment=deployment)
    book = out.get("book") if isinstance(out.get("book"), dict) else None
    if not book or out.get("status") in ("routed", "refused", "failed"):
        return _refuse(kind, f"creating {path}/{spec['name']} did not finish: {out.get('reason') or out.get('status')}",
                       create_book=out)
    cid, bk = int(book["channel_id"]), book["book_uuid"]
    keys = {first: bool(out.get("delivered"))}
    audit = [{"step": "create_book", "channel_id": cid, "book_uuid": bk, "adopted": bool(out.get("adopted")),
              "requester": first}]
    stack = _raw(ctx)
    if len(pubs) > 1:
        seated = set(stack.mnembook.channel_actants(cid))
        for pub in pubs[1:]:
            if pub not in seated:
                stack.grant_on_book(cid, pub, tier="writer", content_signer=ctx.signer,
                                    sudo_signer=None, addr_signer=None)
                audit.append({"step": "grant_on_book", "tier": "writer", "address": pub})
            delivered = False
            if deliver is not None:
                try:
                    delivered = bool(deliver(bk, pub))
                except Exception:  # noqa: BLE001 — best-effort, reported per address below
                    delivered = False
            keys[pub] = delivered
    undelivered = sorted(a for a, ok in keys.items() if not ok)
    return {"tool": kind, "status": "done", "ledger": stamp, "path": path, "name": spec["name"],
            "remote": f"{path}/{spec['name']}", "namespace_channel": ns_ch, "channel_id": cid, "book_uuid": bk,
            "publishers": pubs or [first], "keys_delivered": keys, "keys_undelivered": undelivered,
            "request_uuid": req, "audit": audit}
