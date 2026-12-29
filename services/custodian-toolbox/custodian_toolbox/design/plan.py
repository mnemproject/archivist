"""The PLANNER: one `design_namespaces` request, the chain and the ledger → ordered steps. It writes nothing.

`build(world, request, …)` answers `(plan, problems)`. With any problem there is no plan: a design is approved whole or
sent back whole. The plan holds everything the runner needs and no clock time, so planning twice over an unchanged
archive gives the same `plan_digest`; that digest is what the custodian approves.

A place is `{"channel": n}` for something that exists and `{"made": <op id>}` for something this design makes."""
from __future__ import annotations

from typing import Any, Optional

from . import contents, contract
from .contract import digest
from .facts import ACTANT, Addresses, World, channel_of, op_refusal

VERSION = 1
DEPTH_MAX = 8
NAMESPACE_BOOK_PROJECT = "arann"      # `tools.migration.NAMESPACE_BOOK_PROJECT`, the owner of every namespace's own book


def origin(request_uuid: str, job_id: str, op_id: str) -> str:
    """What the ledger records carry for a thing a design made: how a later call finds it again. The job id is the
    toolbox's own (and in the request's claim): a requester picks the request's uuid and the op ids, so those two alone
    would let one design take over what another made."""
    return f"design:{request_uuid}:{job_id}:{op_id}"


def book_role(purpose: str) -> str:
    from ..tools.governance import _book_role  # noqa: PLC0415
    return _book_role(purpose)


def _parent_path(path: str) -> Optional[str]:
    return path.rsplit("/", 1)[0] or None


def _depth(path: str) -> int:
    return len(path.strip("/").split("/"))


class _Planner:
    def __init__(self, w: World, request: dict, *, wrap_keys: Any, custody: bool, book: Any) -> None:
        self.w, self.request, self.wrap_keys, self.custody, self.request_book = w, request, wrap_keys, custody, book
        self.problems: list = []
        self.warnings: list = []
        self.changes: list = []
        self.steps: list = []
        self.gains: list = []
        self.loses: list = []
        self.rests_on: dict = {}           # channel -> its place now (compared again before a step)
        self.seen: dict = {}               # everything else the plan was drawn from
        self.made_ns: dict = {}            # path -> the make_namespace op
        self.new_ns: dict = {}             # the same, and what a move with contents makes: no other change may use those
        self.made_books: dict = {}         # (namespace path, name) -> the make_book op
        self.leaving: dict = {}            # channel -> the op that moves or retires it
        self.carry: dict = {}              # a move with contents -> {"spaces": [channel], "books": [(channel, namespace)]}
        self.retiring: set = set()         # every old namespace that is gone once this design is built
        self.carried: list = []            # as `moved`: the books that go along with a namespace
        self.copied: set = set()           # the addresses whose seats go along
        self.moves: list = []              # the moves with contents, planned
        self.kids: dict = {}               # place key -> {"at", "path", "channels": [place]}
        self.seats: dict = {}              # (place key, address) -> op
        self.moved: list = []              # (what, channel's old parent, where it goes)
        self.arriving: dict = {}           # the path a moved namespace gets -> op
        self.new_actants: list = []        # (namespace path, address) this design seats
        self.groups = 0
        self.sealed_writes: list = []      # the sealed namespaces the custodian writes in, for new books only

    def bad(self, op: Any, why: str) -> None:
        self.problems.append({"id": op.get("id") if isinstance(op, dict) else None, "why": why})

    # ---- places ----
    def rest(self, channel: Optional[int]) -> list:
        """The namespace and everything above it, each recorded as the plan found it."""
        spine = self.w.spine(channel)
        for c in spine:
            if str(c) not in self.rests_on:
                self.rests_on[str(c)] = self.w.place(c)
        return spine

    def namespace_at(self, op: dict, path: str) -> Optional[dict]:
        """`{"place", "path", "sealed", "channel"}` of the namespace a design puts something in, or None (a problem was
        recorded)."""
        if path in self.made_ns:
            made = self.made_ns[path]
            return {"place": {"made": made["id"]}, "path": path, "sealed": self.sealed_made(path), "channel": None}
        found = self.w.namespaces_at(path)
        if len(found) != 1:
            self.bad(op, f"{path} is what this design moves a namespace to, so nothing else in it may use it"
                     if path in self.new_ns else f"{path} is not a namespace here, and this design does not make it")
            return None
        return self.existing(op, channel_of(found[0].get("channel_id")))

    def existing(self, op: dict, channel: int) -> Optional[dict]:
        reg = self.w.namespace(channel)
        path = reg.get("path")
        if channel in self.leaving:
            self.bad(op, f"{path} is moved or retired by this design, so nothing else in it may use it")
            return None
        if not self.within(channel):
            self.bad(op, f"{path} is not under the base on the chain")
            return None
        why = self.w.disagreement(channel)
        if why:
            self.bad(op, why)
            return None
        frozen = self.w.frozen(channel)
        if frozen:
            self.bad(op, f"{path} is archived; activate it first" if frozen == path else
                     f"{path} is in {frozen}, which is archived; activate that first")
            return None
        spine = self.rest(channel)
        return {"place": {"channel": channel}, "path": path, "channel": channel,
                "sealed": any(self.rests_on[str(c)]["sealed"] for c in spine)}

    def within(self, channel: int) -> bool:
        return self.base is None or self.base in self.w.spine(channel)

    def sealed_made(self, path: str) -> bool:
        """Is a namespace this design makes sealed, or beneath a sealed one?"""
        cur: Optional[str] = path
        while cur in self.new_ns:
            if self.new_ns[cur].get("sealed"):
                return True
            cur = _parent_path(cur)
        if cur is None:
            return False
        found = self.w.namespaces_at(cur)
        return bool(found) and self.w.sealed_over(channel_of(found[0].get("channel_id")))

    def add(self, op: dict, do: str, text: str, writes: int = 1, **fields: Any) -> None:
        self.steps.append({"id": f"{op['id']}:{do}", "op": op["id"], "do": do, "text": text, "writes": writes, **fields})

    def listed(self, place: dict, path: str, child: dict) -> None:
        """`child`'s entry in the book of the namespace at `place` has to be brought in line with the ledger. Not in the
        book of a namespace this design retires: nobody reads that list again."""
        if place.get("channel") in self.retiring:
            return
        row = self.kid_row(place, path)
        if child not in row["channels"]:
            row["channels"].append(child)

    def kid_row(self, place: dict, path: str) -> dict:
        return self.kids.setdefault(str(sorted(place.items())), {"at": place, "path": path, "channels": []})

    # ---- the whole ----
    def run(self) -> tuple:
        w, req = self.w, self.request
        params = req.get("params")
        try:
            contract.load().validate_design(params, target=req.get("target"))
        except ValueError as exc:
            self.bad(None, str(exc))
            return None, self.problems
        ops, base_path = params["ops"], params["base"]["path"]
        self.base: Optional[int] = None
        self.base_path = base_path
        if base_path != "/":
            found = w.namespaces_at(base_path)
            if len(found) != 1:
                self.bad(None, f"the base {base_path} is not a namespace here")
                return None, self.problems
            self.base = channel_of(found[0].get("channel_id"))
            why = w.disagreement(self.base)
            if why or w.archived(found[0]):
                self.bad(None, why or f"the base {base_path} is archived; activate it first")
                return None, self.problems
            self.rest(self.base)
        self.standing = w.standing(req.get("requester"), self.base)
        if not self.standing["role"]:
            self.bad(None, "only the custodian may design from the root" if self.base is None else
                     f"the requester holds no seat on {base_path} or on a live namespace above it")
            return None, self.problems

        by = {k: [o for o in ops if o["op"] == k] for k in
              ("make_namespace", "make_book", "move_book", "move_namespace", "seat", "retire_namespace")}
        for op in by["move_book"] + by["move_namespace"] + by["retire_namespace"]:
            self.leaving[op["channel"]] = op
        for op in by["make_namespace"]:
            self.made_ns[op["path"]] = self.new_ns[op["path"]] = op
        self.retiring = {o["channel"] for o in by["retire_namespace"]}
        contents.survey(self, by["move_namespace"])
        makes = sorted(by["make_namespace"], key=lambda o: _depth(o["path"]))
        self.claim_steps()
        self.addresses = Addresses(w, sorted({o["address"] for o in by["seat"]} | contents.addresses(self)))
        for op in makes:
            self.guarded(op, self.make_namespace)
        for op in by["make_book"]:
            self.guarded(op, self.make_book)
        for op in by["move_book"]:
            self.guarded(op, self.move_book)
        for op in sorted(by["move_namespace"], reverse=True,      # a child leaves before what holds it moves
                         key=lambda o: _depth(str((w.namespace(o["channel"]) or {}).get("path") or "/"))):
            self.guarded(op, self.move_namespace)
        self.child_records()
        # an agent sits only where its person does, so agents' seats come after everybody else's
        seats = sorted(by["seat"], key=lambda o: self.addresses.kind(o["address"]).get("kind") == "agent")
        placed = [(o, self.seat_place(o)) for o in seats]
        for op, at in placed:
            if at is not None:
                self.guarded(op, self.seat, at)
        self.arrivals()
        for m in self.moves:
            m.access()
        retires = [(o["channel"], self.guarded, (o, self.retire_namespace)) for o in by["retire_namespace"]]
        retires += [(ns, m.retire, (ns,)) for m in self.moves for ns in m.paths]
        for _ns, retire, args in sorted(retires, reverse=True,      # what is inside goes before what holds it
                                        key=lambda r: _depth(str((w.namespace(r[0]) or {}).get("path") or "/"))):
            retire(*args)
        self.child_records()               # a retired namespace's own entry in its parent's book, when it has one
        self.unseated_books(by["make_book"])
        self.reply_steps(by["make_book"])
        if self.problems:
            return None, self.problems
        flags = [f for f in (self.addresses.flag(a) for a in sorted({o["address"] for o in by["seat"]} | self.copied)) if f]
        plan = {"v": VERSION,
                "request": {"uuid": req["uuid"], "requester": req["requester"], "created_at": req["created_at"],
                            "design_digest": params["digest"]},
                "title": params["design"]["title"],
                "base": {"path": base_path, "channel": self.base, "seen": params["base"]["seen"]},
                "authority": {"role": self.standing["role"], "via": self.standing["via"]},
                "changes": self.changes, "steps": self.steps, "writes": sum(s["writes"] for s in self.steps),
                "access": {"gains": self.gains, "loses": self.loses}, "warnings": self.warnings, "flags": flags,
                "sealed_writes": self.sealed_writes,
                "facts": {"places": self.rests_on, "touched": self.seen}}
        if "note" in params["design"]:
            plan["note"] = params["design"]["note"]
        return plan, []

    def guarded(self, op: dict, fn: Any, *args: Any) -> None:
        if op["op"] != "seat":                          # a seat is checked with its place (`seat_place`)
            why = op_refusal(self.standing, op["op"])
            if why:
                self.bad(op, why)
                return
        fn(op, *args)

    # ---- the request ----
    def claim_steps(self) -> None:
        req, others = {"id": "@request"}, self.w.other_ledger_writers()
        if others:
            self.bad(None, "somebody besides the custodian can write the ledger, so what it says of a design proves nothing: "
                           f"take {', '.join(others)} off channel {self.w.ledger.channel_id} or the namespace above it first")
        from .steps import request_type_current  # noqa: PLC0415 — call-time (cycle)
        if not request_type_current(self.request_book):
            self.add(req, "request_type", "Bring the request book's record type up to date")
        self.add(req, "claim", "Mark the request in progress")
        self.add(req, "begin", "Record in the ledger that this design is being built")

    def reply_steps(self, books: list) -> None:
        req, who = {"id": "@request"}, self.request["requester"]
        if who != self.w.me:
            if books:
                why = ("this hand cannot wrap keys, so the new books could not be handed over" if self.wrap_keys is None
                       else self.wrap_keys.wrap_refusal(who))
                if why:
                    self.bad(None, f"the requester could not be given the new books' keys: {why}")
            self.add(req, "answer_begin", "Record in the ledger that the reply is being sent")
            self.add(req, "deliver_reply", "Send the one reply to the requester")
        self.add(req, "over", "Record in the ledger that this design is done")
        self.add(req, "close_request", "Close the request with the same reply")

    # ---- making ----
    def new_channel(self, op: dict, parent: Optional[dict], what: str) -> None:
        under = parent["place"] if parent else None
        self.add(op, "create", f"Make a channel for {what}", under=under,
                 rests=self.standing_under(parent))
        self.add(op, "bind", f"Give {what} its book id")
        escrow = 1 if getattr(self.w.stack, "escrow", None) else 0
        self.add(op, "mint", f"Make and save the key of {what}", escrow)
        if self.custody:
            self.add(op, "custody", f"Record where the key of {what} is kept")

    def parent_ours(self, op: dict, at: dict) -> bool:
        if at["channel"] is not None and not self.w.ours(at["channel"]):
            self.bad(op, f"{at['path']} (channel {at['channel']}) is not this custodian's to change")
            return False
        return True

    def make_namespace(self, op: dict) -> None:
        path, up = op["path"], _parent_path(op["path"])
        if self.w.namespaces_at(path):
            self.bad(op, f"{path} is already a namespace")
            return
        if _depth(path) > DEPTH_MAX:
            self.bad(op, f"{path} is deeper than {DEPTH_MAX} levels")
            return
        parent = None
        if up is not None:
            parent = self.namespace_at(op, up)
            if parent is None or not self.parent_ours(op, parent):
                return
        under = parent["place"] if parent else None
        sealed = bool(op.get("sealed"))
        display = op.get("display")
        text = f"Make namespace {path}" + (f", shown as \"{display}\"" if display else "") + (", sealed" if sealed else "")
        self.changes.append({"id": op["id"], "op": op["op"], "text": text, "path": path,
                             "governed_by": self.governors_of(parent) if parent else []})
        self.new_channel(op, parent, path)
        self.add(op, "file_book", f"Record the book of {path}", under=under, path=path, kind="namespace")
        self.add(op, "mark", f"Mark {path} as a namespace")
        if sealed:
            self.add(op, "seal", f"Seal {path}")
        self.add(op, "file_namespace", f"Record {path} in the ledger", under=under, path=path, sealed=sealed,
                 **({"display": op["display"]} if op.get("display") else {}))

    def name_taken(self, op: dict, at: dict, name: Any) -> bool:
        if not name:
            return False
        if at["channel"] is not None and any(
                r.get("name") == name and channel_of(r.get("namespace_channel")) == at["channel"]
                and (r.get("status") or "active") == "active" for r in self.w.books):
            self.bad(op, f"{at['path']} already has a book called {name}")
            return True
        key = (at["path"], name)
        if self.made_books.setdefault(key, op) is not op:
            self.bad(op, f"two books called {name} would end up in {at['path']}")
            return True
        return False

    def make_book(self, op: dict) -> None:
        at = self.namespace_at(op, op["namespace"])
        if at is None or not self.parent_ours(op, at) or self.name_taken(op, at, op["name"]):
            return
        what = f"{op['name']} in {at['path']}"
        self.changes.append({"id": op["id"], "op": op["op"], "text": f"Make {op['purpose']} book {what}",
                             "path": at["path"], "name": op["name"], "governed_by": self.governors_of(at)})
        self.new_channel(op, at, what)
        self.add(op, "seat_custodian", f"Seat the custodian on {what}, so it can be served")
        triage = getattr(self.w.stack, "triage_agent", None)
        if triage and triage != self.w.me:
            self.add(op, "triage", f"Let the archive's triage agent read {what}", address=triage)
        self.add(op, "file_book", f"Record {what} in the ledger", under=at["place"], kind="book", name=op["name"],
                 purpose=op["purpose"])
        self.listed(at["place"], at["path"], {"made": op["id"]})

    # ---- moving ----
    def movable(self, op: dict, channel: int) -> bool:
        """The checks a move and a retirement share: ours, under the base, and never one of the archive's own."""
        why = self.w.protected_refusal(channel)
        if why:
            self.bad(op, why)
        elif not self.w.ours(channel):
            self.bad(op, f"channel {channel} is not this custodian's to change")
        elif channel == self.base:
            self.bad(op, "a design never moves or retires its own base")
        elif not self.within(channel):
            self.bad(op, f"channel {channel} is not under the base")
        else:
            return True
        return False

    def govern_change(self, what: str, before: list, after: list) -> None:
        for a in sorted(set(after) - set(before)):
            self.gains.append({"address": a, "on": what, "tier": ACTANT, "power": "governs", "by": "move"})
        for a in sorted(set(before) - set(after)):
            self.loses.append({"address": a, "on": what, "tier": ACTANT, "power": "governs", "by": "move"})

    def move_book(self, op: dict) -> None:
        w, ch = self.w, op["channel"]
        reg = w.book(ch)
        if reg is None or reg.get("role") == "namespace" or w.client.is_namespace(ch):
            self.bad(op, f"channel {ch} is not a book in this archive's ledger")
            return
        if not self.movable(op, ch):
            return
        from physical.app_registry import project_id_of  # noqa: PLC0415

        from ..tools.migration import _system_apps  # noqa: PLC0415
        project = project_id_of(reg)
        if project and project in _system_apps():
            self.bad(op, f"channel {ch} belongs to the archive's own project {project}")
            return
        if w.archived(reg):
            self.bad(op, f"channel {ch} is archived; activate it first")
            return
        was = w.client.channel_parent(ch)
        if w.frozen(was):
            self.bad(op, f"channel {ch} is in {w.frozen(was)}, which is archived; activate that first")
            return
        if channel_of(reg.get("namespace_channel")) != was:
            self.bad(op, f"channel {ch} sits somewhere else on the chain than in the ledger")
            return
        at = self.namespace_at(op, op["to"])
        if at is None or not self.parent_ours(op, at):
            return
        if at["channel"] is not None and at["channel"] == was:
            self.bad(op, f"channel {ch} is already in {at['path']}")
            return
        old = self.w.namespace(was) if was is not None else None
        for path, sealed in ((old["path"] if old else f"channel {was}", was is not None and w.sealed_over(was)), (at["path"], at["sealed"])):
            if sealed:                              # whatever else becomes of that namespace, also when it is retired
                self.bad(op, f"{path} is sealed. The custodian writes in a sealed namespace only to list a new book, so no "
                             f"book is moved into it or out of it")
                return
        if self.name_taken(op, at, reg.get("name")):
            return
        name = contents.shown(reg, ch)
        self.seen[str(ch)] = {"kind": "book", "book_uuid": reg["book_uuid"], "parent": was, "name": reg.get("name"),
                              "governors": w.governors(was), "actants": sorted(w.client.channel_actants(ch))}
        self.changes.append({"id": op["id"], "op": op["op"], "channel": ch, "path": at["path"],
                             "text": f"Move book {name} from {old['path'] if old else 'the root'} to {at['path']}"})
        governors = self.governors_of(at)
        self.moved.append((f"book {name}", ch, was, at))
        self.add(op, "place", f"Move {name} to {at['path']} on the chain", at={"channel": ch}, to=at["place"], was=was,
                 empty=False, governors=governors, rests=self.standing_under(at))
        self.add(op, "refile_book", f"Record {name} in {at['path']}", at={"channel": ch}, to=at["place"],
                 was=was, role=reg.get("role") or book_role(reg.get("purpose") or ""))
        self.listed(at["place"], at["path"], {"channel": ch})
        if was is not None:
            self.listed({"channel": was}, old["path"], {"channel": ch})
        if project:
            self.warnings.append(f"Book {name} belongs to project {project}; the project's own record stays where it is.")

    def governors_of(self, at: dict) -> list:
        """Who governs a place by the chain as it is now: a place this design makes has the governors of the nearest
        existing namespace above it."""
        near = self.standing_under(at)
        return self.w.governors(near[0]) if near else []

    def standing_under(self, at: Optional[dict]) -> list:
        """The existing namespaces a place stands under, nearest first: what a step that builds there rests on."""
        if at is None:
            return []
        if at["channel"] is not None:
            return self.w.spine(at["channel"])
        cur: Optional[str] = at["path"]
        while cur in self.new_ns:
            cur = _parent_path(cur)
        found = self.w.namespaces_at(cur) if cur else []
        return self.w.spine(channel_of(found[0].get("channel_id"))) if found else []

    def emptiness(self, op: dict, channel: int, path: str) -> bool:
        """Will the namespace hold nothing once this design's moves and retirements are made? The chain and the ledger
        must both say so, and agree."""
        def goes(c: int) -> bool:                          # retirements come last, so a move cannot wait for one
            return c in self.leaving and (op["op"] == "retire_namespace" or c not in self.retiring)
        left = [c for c in self.w.inside(channel) if not goes(c)]
        gone = [c for c in self.w.inside(channel) if goes(c)]
        on_chain = self.w.client.namespace_child_count(channel)
        if left:
            self.bad(op, f"{path} still holds {len(left)} book(s) or namespace(s) (channels "
                         f"{', '.join(map(str, left))}); it must be empty" +
                     (", or say with_contents to move it with what is in it" if op["op"] == "move_namespace" else ""))
            return False
        if on_chain != len([c for c in gone if self.w.client.channel_parent(c) == channel]):
            self.bad(op, f"the chain counts {on_chain} channel(s) in {path} and the ledger knows {len(gone)}; "
                         f"reconcile first")
            return False
        return True

    def existing_namespace(self, op: dict) -> Optional[dict]:
        ch = op["channel"]
        reg = self.w.namespace(ch)
        if reg is None or not self.w.client.is_namespace(ch):
            self.bad(op, f"channel {ch} is not a namespace here")
            return None
        if not self.movable(op, ch):
            return None
        why = self.w.disagreement(ch)
        if why:
            self.bad(op, why)
            return None
        frozen = self.w.frozen(ch)
        if frozen:
            self.bad(op, f"{reg['path']} is archived; activate it first" if frozen == reg["path"] else
                     f"{reg['path']} is in {frozen}, which is archived; activate that first")
            return None
        return reg if self.emptiness(op, ch, reg["path"]) else None

    def move_namespace(self, op: dict) -> None:
        if op["id"] in self.carry:
            contents.move(self, op)
            return
        w, ch = self.w, op["channel"]
        reg = self.existing_namespace(op)
        if reg is None:
            return
        at = self.namespace_at(op, op["to"])
        if at is None or not self.parent_ours(op, at):
            return
        was = w.client.channel_parent(ch)
        old, new = reg["path"], f"{at['path']}/{reg['path'].rsplit('/', 1)[-1]}"
        if at["channel"] is not None and at["channel"] == was:
            self.bad(op, f"{old} is already in {at['path']}")
            return
        if w.namespaces_at(new) or new in self.made_ns or new in self.arriving:
            self.bad(op, f"{new} would be taken twice")
            return
        self.arriving[new] = op
        if _depth(new) > DEPTH_MAX:
            self.bad(op, f"{new} is deeper than {DEPTH_MAX} levels")
            return
        self.seen[str(ch)] = {"kind": "namespace", "book_uuid": reg["book_uuid"], "path": old, "parent": was,
                              "governors": w.governors(was), "actants": sorted(w.client.channel_actants(ch))}
        self.changes.append({"id": op["id"], "op": op["op"], "channel": ch, "path": new,
                             "text": f"Move namespace {old} to {new}"})
        self.moved.append((new, ch, was, at))
        self.add(op, "place", f"Move {old} to {at['path']} on the chain", at={"channel": ch}, to=at["place"], was=was,
                 empty=True, governors=self.governors_of(at), rests=self.standing_under(at))
        self.add(op, "refile_namespace", f"Record it as {new}", at={"channel": ch}, to=at["place"], was=was, path=new,
                 old_path=old)
        self.add(op, "refile_book", f"Record the book of {new} there too", at={"channel": ch}, to=at["place"], was=was,
                 role="namespace")
        self.forget_entry(op, was, ch)

    def forget_entry(self, op: dict, holder: Optional[int], channel: int) -> None:
        """A namespace has an entry in its parent's book only once it was archived or activated. Take a stale one off."""
        if holder is None:
            return
        from .steps import open_namespace_book  # noqa: PLC0415
        from physical.namespace_book import list_children  # noqa: PLC0415
        if any(channel_of(c.get("channel_id")) == channel for c in list_children(open_namespace_book(self.w, holder))):
            self.listed({"channel": holder}, self.w.namespace(holder)["path"], {"channel": channel})

    def arrivals(self) -> None:
        """Who gains and loses the power to govern what moved, and what a seal left behind or entered changes."""
        for what, ch, was, at in self.moved:
            self.seal_change(what, ch, was, at)
            seated = {a for p, a in self.new_actants if at["path"] == p or at["path"].startswith(p + "/")}
            self.govern_change(what, self.w.governors(was), sorted(seated | set(self.governors_of(at))))

    def levels(self, at: dict) -> list:
        """`[{path, sealed, actants, seated}]` of a place and everything above it, nearest first, as this design leaves
        it."""
        def given(place: dict, tier: Optional[str] = None) -> set:
            key = str(sorted(place.items()))
            return {who for (p, who), o in self.seats.items() if p == key and tier in (None, o["tier"])}
        out, cur = [], at["path"] if at["channel"] is None else None
        while cur in self.new_ns:
            made = self.new_ns[cur]
            out.append({"path": cur, "sealed": bool(made.get("sealed")), "actants": given({"made": made["id"]}, ACTANT),
                        "seated": given({"made": made["id"]})})
            cur = _parent_path(cur)
        c = self.w.client
        for ns in self.standing_under(at):
            actants = set(c.channel_actants(ns)) | given({"channel": ns}, ACTANT)
            out.append({"path": (self.w.namespace(ns) or {}).get("path"), "sealed": c.is_sealed(ns), "actants": actants,
                        "seated": actants | set(c.channel_listeners(ns)) | given({"channel": ns})})
        return out

    def seal_change(self, what: str, ch: int, was: Optional[int], at: dict) -> None:
        """A seal keeps a book's key from those who only govern from above it (`tools.seat_keys`). Moving out of one ends
        that, so the custodian is told whom it ends for."""
        def withheld(levels: list) -> set:
            out: set = set()
            for i, lv in enumerate(levels):
                if lv["sealed"]:
                    out |= {a for up in levels[i + 1:] for a in up["actants"]} - lv["seated"]
            return out & here
        c = self.w.client
        here = (set(c.channel_actants(ch)) | set(c.channel_listeners(ch)) |
                {who for (p, who) in self.seats if p == str(sorted({"channel": ch}.items()))}) - {self.w.me}
        old = self.levels({"channel": was, "path": None}) if was is not None else []
        new = self.levels(at)
        before, after = [{lv["path"] for lv in side if lv["sealed"]} for side in (old, new)]
        for path in sorted(before - after):
            self.warnings.append(f"{what} leaves the seal of {path}: those who govern from above it and hold a seat on "
                                 f"what moves can get its key.")
        for path in sorted(after - before):
            self.warnings.append(f"{what} goes under the seal of {path}: those who only govern from above it no longer "
                                 f"get its key.")
        for a in sorted(withheld(old) - withheld(new)):
            self.gains.append({"address": a, "on": what, "tier": "key", "power": "reads", "by": "move"})
        for a in sorted(withheld(new) - withheld(old)):
            self.loses.append({"address": a, "on": what, "tier": "key", "power": "reads", "by": "move"})

    # ---- the namespaces' own books ----
    def child_records(self) -> None:
        rows, self.kids = list(self.kids.values()), {}
        for row in rows:
            at, path = row["at"], row["path"]
            ch = at.get("channel")
            seated = ch is not None and self.w.me in self.w.client.channel_actants(ch)
            if ch is not None and not self.w.ours(ch):
                self.problems.append({"id": None, "why": f"{path} (channel {ch}) is not this custodian's to change"})
                continue
            if ch is not None:
                from .steps import open_namespace_book  # noqa: PLC0415
                try:
                    open_namespace_book(self.w, ch)
                except Exception as exc:  # noqa: BLE001 — found now, not when the design is half built
                    self.problems.append({"id": None, "why": f"the book of {path} cannot be opened, so its list could not "
                                                             f"be kept ({type(exc).__name__}: {exc})"})
                    continue
            sealed, left, others = self.w.sealed_over(ch) if ch is not None else self.sealed_made(path), [], []
            if sealed and any("made" not in c for c in row["channels"]):
                self.problems.append({"id": None, "why": f"{path} is sealed. The custodian writes in a sealed namespace only to "
                                                         f"list a new book, so nothing is moved into it or out of it, and "
                                                         f"no old entry is taken off its list"})
                continue
            if ch is not None and (sealed or seated):
                left, others = self.w.left_behind(ch)
            if seated and left:                        # a seat another run could not give back: used, then taken off
                seated = False
                self.warnings.append(f"The custodian still holds a seat on {path} that was meant to be temporary. This "
                                     f"design uses it and takes it off.")
            for a in others:
                self.warnings.append(f"Another key ({a}) still holds a seat on {path} that was meant to be temporary.")
            self.groups += 1
            group = {"id": f"@records-{self.groups}"}
            mark = {"group": at["made"].split("/")[0]} if "/" in str(at.get("made")) else {}      # a move's own list
            # every seat is noted; `in_undo`: an undo may take this one again, for a note of its own (never on a sealed one)
            again = {} if sealed else {"in_undo": True, **({"left": True} if left else {}), **mark}
            if sealed:
                self.sealed_writes.append(path)
                self.warnings.append(f"{path} is sealed. The custodian takes a seat on it for one write and leaves."
                                     if not seated else
                                     f"{path} is sealed. The custodian holds a seat on it and keeps it.")
            if not seated:
                self.add(group, "note_hand", f"Note in the ledger that the custodian's seat on {path} is temporary", at=at,
                         **again)
                self.add(group, "seat_hand", f"Seat the custodian on {path} for one write", at=at, **mark)
            self.add(group, "write_children", f"List what {path} now holds in its own book", at=at,
                     channels=row["channels"], sealed=sealed,
                     **({"manifests": row["manifests"]} if "manifests" in row else {}), **mark)
            if not seated:
                self.add(group, "unseat_hand", f"Take the custodian's seat off {path} again", at=at, **mark)
                self.add(group, "close_note", f"Note in the ledger that the seat on {path} is gone", at=at, **again)

    # ---- seats ----
    def seat_place(self, op: dict) -> Optional[dict]:
        """Where a seat goes: `{"place", "channel", "what", "namespace": bool}`, or None (a problem was recorded)."""
        w, on = self.w, op["on"]
        at: Optional[dict] = None
        if "path" in on:
            ns = self.namespace_at(op, on["path"])
            at = ns and {**ns, "what": ns["path"], "namespace": True}
        elif "book" in on:
            b = on["book"]
            made = self.made_books.get((b["namespace"], b["name"]))
            if made is not None and made["op"] == "make_book":
                at = {"place": {"made": made["id"]}, "channel": None, "namespace": False,
                      "sealed": self.sealed_path(b["namespace"]), "what": f"{b['name']} in {b['namespace']}"}
            else:
                self.bad(op, f"this design makes no book called {b['name']} in {b['namespace']}")
        else:
            ch = on["channel"]
            if w.namespace(ch) is not None:
                ns = self.existing(op, ch)
                at = ns and {**ns, "what": ns["path"], "namespace": True}
            else:
                reg = w.book(ch)
                if reg is None or reg.get("role") == "namespace":
                    self.bad(op, f"channel {ch} is not in this archive's ledger")
                elif not self.within(ch):
                    self.bad(op, f"channel {ch} is not under the base")
                elif w.archived(reg):
                    self.bad(op, f"channel {ch} is archived; activate it first")
                else:
                    to = next((m for m in (*self.moved, *self.carried) if m[1] == ch), None)       # this design moves it first
                    parent = w.client.channel_parent(ch)
                    if to is None and w.frozen(parent):
                        self.bad(op, f"channel {ch} is in {w.frozen(parent)}, which is archived; activate that first")
                        return None
                    if to is None:
                        self.rest(parent)
                    at = {"place": {"channel": ch}, "channel": ch, "namespace": False, "sealed": w.sealed_over(ch),
                          "what": f"book {contents.shown(reg, ch)}",
                          "under": to[3]["place"] if to else None if parent is None else {"channel": parent},
                          "rests": self.standing_under(to[3]) if to else w.spine(parent)}
        if at is None:
            return None
        key = (str(sorted(at["place"].items())), op["address"])
        if key in self.seats:
            self.bad(op, f"the same seat is asked for twice (also in {self.seats[key]['id']})")
            return None
        self.seats[key] = op
        why = op_refusal(self.standing, "seat", tier=op["tier"], sealed=at["sealed"],
                         on_base=self.base is not None and at["channel"] == self.base)
        if why:
            self.bad(op, why)
            return None
        return at

    def sealed_path(self, path: str) -> bool:
        if path in self.made_ns:
            return self.sealed_made(path)
        found = self.w.namespaces_at(path)
        return bool(found) and self.w.sealed_over(channel_of(found[0].get("channel_id")))

    def seat(self, op: dict, at: dict) -> None:
        w, who, tier, ch = self.w, op["address"], op["tier"], at["channel"]
        if ch is not None:
            why = w.protected_refusal(ch) or (None if w.ours(ch) else
                                              f"channel {ch} is not this custodian's to change")
            if why:
                self.bad(op, why)
                return
        held = ch is not None and who in (w.client.channel_actants(ch) if tier == ACTANT
                                          else w.client.channel_listeners(ch))
        place = str(sorted(at["place"].items()))

        def seats_of(holder: str) -> dict:                 # the chain's seats and the ones this design gives
            here = self.seats.get((place, holder))
            actants = w.client.channel_actants(ch) if ch is not None else []
            listeners = w.client.channel_listeners(ch) if ch is not None else []
            return {"writer": holder in actants or bool(here and here["tier"] == ACTANT),
                    "reader": holder in listeners or bool(here)}

        why = self.addresses.refusal(who, tier, namespace=at["namespace"], seats_of=seats_of)
        if why:
            self.bad(op, f"{who} cannot be seated on {at['what']}: {why}")
            return
        if not w.client.is_node_in_scribe_set(who):
            self.bad(op, f"{who} is not registered on this chain, so it can hold no seat")
            return
        if who != self.request["requester"] and not w.client.principal_channel_of(who):
            self.warnings.append(f"{who} has no principal book, so no key can be sent to it yet.")
        power = ("governs" if at["namespace"] else "writes") if tier == ACTANT else "reads"
        kind = str(self.addresses.kind(who).get("kind") or "unknown")
        self.changes.append({"id": op["id"], "op": "seat", "address": who, "tier": tier, "kind": kind,
                             "text": f"Seat {who} ({kind}) as {tier} on {at['what']}"})
        if ch is not None:
            self.seen.setdefault(f"seats:{ch}", {"actants": sorted(set(w.client.channel_actants(ch)) - {w.me}),
                                                 "listeners": sorted(w.client.channel_listeners(ch))})
        if held:
            self.warnings.append(f"{who} already is {tier} on {at['what']}.")
        else:
            self.gains.append({"address": who, "on": at["what"], "tier": tier, "power": power, "by": "seat"})
        if at["namespace"] and tier == ACTANT:
            self.new_actants.append((at["path"], who))
        self.add(op, "seat", f"Seat {who} as {tier} on {at['what']}", at=at["place"], address=who, tier=tier,
                 namespace=at["namespace"], held=held,
                 rests=at["rests"] if "rests" in at else self.standing_under(at) if at["namespace"] else [],
                 **({"under": at["under"]} if "under" in at else {}),
                 on_base=self.base is not None and at["channel"] == self.base)

    def unseated_books(self, books: list) -> None:
        for op in books:
            place = str(sorted({"made": op["id"]}.items()))
            if not any(k[0] == place and s["tier"] == ACTANT for k, s in self.seats.items()):
                self.warnings.append(f"Nobody is seated to write to {op['name']} in {op['namespace']}; those who govern "
                                     f"{op['namespace']} can seat someone later.")

    # ---- retiring ----
    def retire_namespace(self, op: dict) -> None:
        w, ch = self.w, op["channel"]
        reg = self.existing_namespace(op)
        if reg is None:
            return
        path, was = reg["path"], w.client.channel_parent(ch)
        named = w.projects_named(ch)
        if named:
            self.bad(op, f"{path} is still where {named} is recorded; the custodian records that in another namespace first "
                         "(set_project_namespace), then this can be planned again")
            return
        actants = sorted(set(w.client.channel_actants(ch)) - {w.me})
        self.seen[str(ch)] = {"kind": "namespace", "book_uuid": reg["book_uuid"], "path": path, "parent": was,
                              "governors": w.governors(was), "actants": actants}
        self.changes.append({"id": op["id"], "op": op["op"], "channel": ch, "path": path,
                             "text": f"Retire namespace {path}"})
        for a in sorted(set(actants) | set(w.governors(was))):
            self.loses.append({"address": a, "on": path, "tier": ACTANT, "power": "governs", "by": "retire"})
        if not w.client.is_never_anchored(ch):
            self.warnings.append(f"The book of {path} holds records. They and its key are kept, and the channel is "
                                 f"never used again.")
        self.add(op, "unplace", f"Take {path} out of the tree on the chain", at={"channel": ch}, was=was)
        self.add(op, "unmark", f"Stop {path} being a namespace", at={"channel": ch})
        self.add(op, "retire_book", f"Record the book of {path} as retired", at={"channel": ch})
        self.add(op, "retire_namespace", f"Record {path} as retired", at={"channel": ch}, path=path)
        self.forget_entry(op, was, ch)


def build(world: World, request: dict, *, wrap_keys: Any, custody: bool, request_book: Any) -> tuple:
    """`(plan, problems)`: exactly one of them is empty. Raises when the chain, the ledger or the directory cannot be
    read."""
    return _Planner(world, request, wrap_keys=wrap_keys, custody=custody, book=request_book).run()


def plan_digest(plan: dict) -> str:
    return digest(plan)


def before_notes(plan: dict) -> dict:
    """The plan as this toolbox drew it before every seat was noted. One a person approved then is still the plan they
    approved: it is built as it is. It has a note only where the namespace is sealed or a seat was `left` behind."""
    steps = [{k: v for k, v in s.items() if k not in ("in_undo", "left")} if s["do"] in ("note_hand", "close_note") else s
             for s in plan["steps"] if "in_undo" not in s or "left" in s]
    return {**plan, "steps": steps, "writes": sum(s["writes"] for s in steps)}


__all__ = ["build", "plan_digest", "before_notes", "origin", "book_role", "VERSION"]
