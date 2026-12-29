"""A namespace moved WITH ITS CONTENTS (`move_namespace`, `with_contents: true`), as ordinary steps.

The chain moves a namespace only while it is empty. So the plan makes a new namespace at the new path, gives it the old
one's seats, moves the books into it one by one and retires the old one; a namespace inside goes the same way. The order
is what keeps access right: every new namespace has its seats before any book arrives, and nothing is retired before
everything has left. So whoever can reach a book at some moment could reach it before the move, or can after it.

Every step carries `group`, the change's id. Its `op` is the toolbox's own and holds a `/`, which no requester's id can:
`<id>/<channel>` for what is made in place of that namespace, or for that book; `<id>/<channel>/seat-<n>` for a seat;
`<id>/<channel>/old` for the retirement."""
from __future__ import annotations

from typing import Any, Optional

from .facts import ACTANT, LISTENER, channel_of

#: books and namespaces in one move, the moved one included
MOST = 100
DATED = "the seat has an end date, and the end date would not go along: give it again"


# ---- shared with the steps -----------------------------------------------------------------------------------------

def own_book(w: Any, channel: int, book_uuid: str) -> Any:
    """The own book of a namespace that may be retired by now, at the root the chain anchored."""
    from .readcache import remember  # noqa: PLC0415
    book = w.stack.open_book(str(book_uuid), int(channel))
    remember(book).base_on_anchored()
    return book


def manifests_of(w: Any, channel: int, book_uuid: str) -> list:
    """The project manifests in a namespace's own book that are that namespace's."""
    from physical.namespace_book import list_manifests  # noqa: PLC0415
    if w.client.is_never_anchored(int(channel)):
        return []
    return sorted((m for m in list_manifests(own_book(w, channel, book_uuid))
                   if channel_of(m.get("namespace_channel")) == int(channel)), key=lambda m: str(m["project_id"]))


def manifest_at(m: dict, path: str, channel: int) -> dict:
    """The same manifest, of the namespace that takes over: every field it carries stays (its status and history above all:
    an archived project stays archived), and only what names the namespace changes."""
    from physical.app_registry import build_manifest  # noqa: PLC0415
    fresh = build_manifest(m["project_id"], m.get("display_name") or m["project_id"], namespace=path,
                           namespace_channel=int(channel), books=m.get("books") or ())
    return {**fresh, **{k: v for k, v in m.items() if k != "ytype_version"},
            **{k: fresh[k] for k in ("namespace", "namespace_channel", "description")}}


def seats_on(w: Any, channel: int) -> dict:
    return {"actants": sorted(set(w.client.channel_actants(channel)) - {w.me}),
            "listeners": sorted(w.client.channel_listeners(channel))}


# ---- the plan ------------------------------------------------------------------------------------------------------

def survey(p: Any, ops: list) -> None:
    """What goes along with each such move, and which old namespaces are retired for it. Before anything is planned: a
    namespace inside one that moves is as good as moved, whatever change comes first."""
    w = p.w
    for op in ops:
        if op.get("with_contents") is not True or w.namespace(op["channel"]) is None:
            continue
        spaces, books, seen = [op["channel"]], [], {op["channel"]}
        for ns in spaces:                              # grows as it goes, so parents come first
            for c in w.inside(ns):
                if c in seen or c in p.leaving:        # a change of its own takes it somewhere else, or retires it
                    continue
                seen.add(c)
                (spaces if w.namespace(c) is not None else books).append(c if w.namespace(c) is not None else (c, ns))
        # one that leaves by a retirement does so last, and the chain moves nothing that still holds it
        late = any(p.leaving[c]["op"] == "retire_namespace" or (p.leaving[c].get("with_contents") and w.inside(c))
                   for c in w.inside(op["channel"]) if c in p.leaving)
        if len(spaces) > 1 or books or late:
            p.carry[op["id"]] = {"spaces": spaces, "books": books}
            for c in spaces[1:]:
                p.leaving[c] = op
            p.retiring.update(spaces)


def _count(n: int, one: str) -> str:
    return f"{n} {one}{'' if n == 1 else 's'}"


def shown(reg: dict, ch: int) -> str:
    """A book's name as a person can read it: one that is empty or only spaces is told by its channel."""
    return reg.get("name") if str(reg.get("name") or "").strip() else f"channel {ch}"


def _may_go(p: Any, op: dict, spaces: list, books: list) -> bool:
    """Every refusal about what is inside: each is said, and none is worked around."""
    from physical.app_registry import project_id_of  # noqa: PLC0415

    from ..tools.migration import _system_apps  # noqa: PLC0415
    w, c, before = p.w, p.w.client, len(p.problems)
    for ns in spaces:
        reg = w.namespace(ns)
        path = reg["path"]
        if not c.is_namespace(ns):
            p.bad(op, f"channel {ns} is not a namespace here")
        elif not p.movable(op, ns):
            pass
        elif w.disagreement(ns):
            p.bad(op, w.disagreement(ns))
        elif w.frozen(ns):
            p.bad(op, f"{w.frozen(ns)} is archived; activate it first")
        elif w.sealed_over(ns):
            p.bad(op, f"{path} is sealed, or in a sealed namespace. No book is moved out of a sealed namespace, so one moves "
                      f"with its contents only when nothing in it or above it is sealed")
        else:
            inside = w.inside(ns)
            strays = [x for x in inside if c.channel_parent(x) != ns]
            on_chain = c.namespace_child_count(ns)
            if strays or on_chain != len(inside):
                p.bad(op, f"the chain counts {on_chain} channel(s) in {path} and the ledger knows {len(inside)}"
                          f"{', but not the same ones' if on_chain == len(inside) else ''}; reconcile first")
    for ch, _ns in books:
        reg = w.book(ch)
        name = shown(reg, ch)
        why = w.protected_refusal(ch)
        if why:
            p.bad(op, why)
        elif c.is_namespace(ch):
            p.bad(op, f"channel {ch} is a namespace on the chain and a book in the ledger; reconcile first")
        elif not w.ours(ch):
            p.bad(op, f"book {name} (channel {ch}) is not this custodian's to change")
        elif project_id_of(reg) and project_id_of(reg) in _system_apps():
            p.bad(op, f"book {name} belongs to the archive's own project {project_id_of(reg)}")
        elif w.archived(reg):
            p.bad(op, f"book {name} is archived; activate it first")
    return len(p.problems) == before


def move(p: Any, op: dict) -> None:
    from .plan import DEPTH_MAX  # noqa: PLC0415 — call-time (cycle)
    w, ch, carry = p.w, op["channel"], p.carry[op["id"]]
    spaces, books = carry["spaces"], carry["books"]
    old = w.namespace(ch)["path"]
    if len(spaces) + len(books) > MOST:
        p.bad(op, f"{old} holds more than one move may take: {len(spaces) + len(books)} books and namespaces, itself "
                  f"included, and the most is {MOST}. Move parts of it first")
        return
    if op["to"] == old or op["to"].startswith(old + "/"):
        p.bad(op, f"{old} cannot be moved into itself")
        return
    if not _may_go(p, op, spaces, books):
        return
    at = p.namespace_at(op, op["to"])
    if at is None or not p.parent_ours(op, at):
        return
    if at["channel"] is not None and at["channel"] == w.client.channel_parent(ch):
        p.bad(op, f"{old} is already in {at['path']}")
        return
    if at["sealed"]:
        p.bad(op, f"{at['path']} is sealed. No book is moved into a sealed namespace")
        return
    top = f"{at['path']}/{old.rsplit('/', 1)[-1]}"
    paths = {ns: top + w.namespace(ns)["path"][len(old):] for ns in spaces}
    for ns, new in paths.items():
        if w.namespaces_at(new) or new in p.made_ns or new in p.arriving:
            p.bad(op, f"{new} would be taken twice")
            return
        if len(new.strip("/").split("/")) > DEPTH_MAX:
            p.bad(op, f"{new} is deeper than {DEPTH_MAX} levels")
            return
    for ns, new in paths.items():
        p.arriving[new] = op
        p.new_ns[new] = {"id": f"{op['id']}/{ns}"}
    _Move(p, op, at, paths, books).plan()


class _Move:
    """One move that nothing speaks against, written out."""

    def __init__(self, p: Any, op: dict, at: dict, paths: dict, books: list) -> None:
        self.p, self.w, self.op, self.at, self.paths, self.books = p, p.w, op, at, paths, books
        self.top = op["channel"]
        self.lost: list = []                           # (path, address, tier, why)
        self.actants: dict = {}                        # old namespace -> the actants that go along
        self.read: dict = {}                           # what every book of a namespace shares, read once

    def add(self, sub: str, do: str, text: str, writes: int = 1, **fields: Any) -> None:
        self.p.add({"id": f"{self.op['id']}/{sub}"}, do, text, writes, group=self.op["id"], **fields)

    def place(self, ns: int) -> dict:
        """The new namespace that takes over from `ns`, as the planner names a place."""
        return {"place": {"made": f"{self.op['id']}/{ns}"}, "path": self.paths[ns], "sealed": False, "channel": None}

    def above(self, ns: int) -> dict:
        return self.at if ns == self.top else self.place(self.w.client.channel_parent(ns))

    def olds(self, ns: int) -> list:
        """`ns` and the namespaces above it that move with it."""
        return self.once("olds", ns, lambda: [c for c in self.w.spine(ns) if c in self.paths])

    def rests(self, ns: int) -> list:
        """What a step for the content of `ns` stands on: the old place as well as the new."""
        return self.once("rests", ns, lambda: sorted(set(self.p.rest(ns)) | set(self.p.standing_under(self.at))))

    def once(self, what: str, ns: int, read: Any) -> Any:
        if (what, ns) not in self.read:
            self.read[what, ns] = read()
        return self.read[what, ns]

    def plan(self) -> None:
        p, w = self.p, self.w
        for ns in self.paths:
            p.seen[f"seats:{ns}"] = seats_on(w, ns)
            reg, was = w.namespace(ns), w.client.channel_parent(ns)
            p.seen[str(ns)] = {"kind": "namespace", "book_uuid": reg["book_uuid"], "path": reg["path"], "parent": was,
                               "governors": w.governors(was), "actants": p.seen[f"seats:{ns}"]["actants"],
                               "display": reg.get("display")}
        p.changes.append(self.change())
        for ns in self.paths:
            self.make(ns)
        for ns in self.paths:                          # all of them before the first book
            self.seats(ns)
        for ch, ns in self.books:
            self.book(ch, ns)
        for ns in self.paths:
            self.records(ns)
        p.moves.append(self)
        for ns in self.paths:
            if not w.client.is_never_anchored(ns):
                p.warnings.append(f"The book of {w.namespace(ns)['path']} is kept with its key and stays readable there; "
                                  f"{self.paths[ns]} gets a new one.")
        p.warnings.append(f"Links by path to {w.namespace(self.top)['path']} stop working. Links to a book keep working.")
        p.warnings.append(f"The new namespace's own book has a new key, which nobody gets by itself: those seated on "
                          f"{self.paths[self.top]} ask for it with request_keys.")

    # ---- making and seating ----
    def make(self, ns: int) -> None:
        p, w, path, reg = self.p, self.w, self.paths[ns], self.w.namespace(ns)
        under, rests = self.above(ns)["place"], self.rests(ns)
        self.add(str(ns), "create", f"Make a channel for {path}", under=under, rests=rests, as_was=[ns])
        self.add(str(ns), "bind", f"Give {path} its book id")
        self.add(str(ns), "mint", f"Make and save the key of {path}", 1 if getattr(w.stack, "escrow", None) else 0)
        if p.custody:
            self.add(str(ns), "custody", f"Record where the key of {path} is kept")
        self.add(str(ns), "file_book", f"Record the book of {path}", under=under, path=path, kind="namespace")
        self.add(str(ns), "mark", f"Mark {path} as a namespace")
        self.add(str(ns), "file_namespace", f"Record {path} in the ledger", under=under, path=path, sealed=False,
                 **({"display": reg["display"]} if reg.get("display") else {}))

    def seats(self, ns: int) -> None:
        p, w, path = self.p, self.w, self.paths[ns]
        have, noted = p.seen[f"seats:{ns}"], set(w.left_behind(ns)[1])
        wanted, taken = [], []
        for tier, whom in ((ACTANT, have["actants"]), (LISTENER, have["listeners"])):
            for who in whom:
                if who in noted:
                    self.lost.append((ns, who, tier, "the seat was meant to be temporary"))
                elif who == w.me:
                    pass                               # said below
                elif w.seat_ends(who, ns):
                    self.lost.append((ns, who, tier, DATED))
                elif not w.client.is_node_in_scribe_set(who):
                    self.lost.append((ns, who, tier, "the address is not registered on this chain any more"))
                else:
                    wanted.append((who, tier))

        if not w.left_behind(ns)[0] and w.me in (*w.client.channel_actants(ns), *have["listeners"]):
            p.warnings.append(f"The custodian's own seat on {w.namespace(ns)['path']} does not go along. It governs there anyway.")

        def seats_of(holder: str) -> dict:
            return {"writer": (holder, ACTANT) in taken, "reader": any(h == holder for h, _t in taken)}

        while True:                                    # an agent sits only where its person already does
            fits = [s for s in wanted if p.addresses.refusal(*s, namespace=True, seats_of=seats_of) is None]
            if not fits:
                break
            taken += fits
            wanted = [s for s in wanted if s not in fits]
        for who, tier in wanted:
            self.lost.append((ns, who, tier, "it may not be seated any more: " +
                              str(p.addresses.refusal(who, tier, namespace=True, seats_of=seats_of))))
        self.actants[ns] = {who for who, tier in taken if tier == ACTANT}
        for n, (who, tier) in enumerate(taken, 1):
            p.copied.add(who)
            p.seats[(str(sorted(self.place(ns)["place"].items())), who)] = {"id": self.op["id"], "tier": tier}
            self.add(f"{ns}/seat-{n}", "seat", f"Seat {who} as {tier} on {path}, as on {w.namespace(ns)['path']}",
                     at=self.place(ns)["place"], address=who, tier=tier, namespace=True, held=False, on_base=False,
                     rests=self.rests(ns), copies=ns, as_was=[ns])

    # ---- moving ----
    def book(self, ch: int, ns: int) -> None:
        from .plan import book_role  # noqa: PLC0415
        p, w, reg, at, sub = self.p, self.w, self.w.book(ch), self.place(ns), str(ch)
        name = shown(reg, ch)
        p.seen[str(ch)] = {"kind": "book", "book_uuid": reg["book_uuid"], "parent": ns, "name": reg.get("name"),
                           "governors": self.once("governors", ns, lambda: w.governors(ns)), "actants": sorted(w.client.channel_actants(ch))}
        govern = set(self.once("new governors", self.top, lambda: p.governors_of(self.at))).union(*(self.actants[c] for c in self.olds(ns)))
        self.add(sub, "place", f"Move {name} to {at['path']} on the chain", at={"channel": ch}, to=at["place"], was=ns,
                 empty=False, governors=sorted(govern), rests=self.rests(ns), as_was=self.olds(ns))
        self.add(sub, "refile_book", f"Record {name} in {at['path']}", at={"channel": ch}, to=at["place"], was=ns,
                 role=reg.get("role") or book_role(reg.get("purpose") or ""))
        p.carried.append((f"book {name}", ch, ns, at))
        p.listed(at["place"], at["path"], {"channel": ch})

    def records(self, ns: int) -> None:
        """What else names the namespace: the ledger's records of projects, and the manifests in its own book."""
        p, w, at, reg = self.p, self.w, self.place(ns), self.w.namespace(ns)
        for n, project in enumerate(sorted(str(x.get("project_id")) for x in w.projects_in(ns)), 1):
            self.add(f"{ns}/project-{n}", "refile_project", f"Record that project {project} is in {at['path']}",
                     project=project, to=at["place"], was=ns)
        if manifests_of(w, ns, reg["book_uuid"]):
            p.kid_row(at["place"], at["path"])["manifests"] = {"channel": ns, "book_uuid": reg["book_uuid"]}

    def retire(self, ns: int) -> None:
        w, path, was, sub = self.w, self.w.namespace(ns)["path"], self.w.client.channel_parent(ns), f"{ns}/old"
        at = {"channel": ns}
        # at the root there is nothing to take it out of, so the next write is the one that shows whose act it was
        root = {"told": True} if was is None else {}
        self.add(sub, "unplace", f"Take the old {path} out of the tree on the chain", at=at, was=was,
                 rests=self.p.rest(ns), as_was=[ns])
        self.add(sub, "unmark", f"Stop the old {path} being a namespace", at=at, as_was=[ns], **root)
        self.add(sub, "retire_book", f"Record the old book of {path} as retired", at=at, as_was=[ns])
        self.add(sub, "retire_namespace", f"Record the old {path} as retired", at=at, path=path, as_was=[ns])
        self.p.forget_entry({"id": self.op["id"]}, was, ns)

    # ---- what the custodian is told ----
    def change(self) -> dict:
        w, old = self.w, self.w.namespace(self.top)["path"]
        inner = [ns for ns in self.paths if ns != self.top]
        items = [{"kind": "namespace", "name": w.namespace(ns)["path"], "channel": ns,
                  "from": w.namespace(w.client.channel_parent(ns))["path"],
                  "to": self.paths[w.client.channel_parent(ns)]} for ns in inner]
        items += [{"kind": "book", "name": shown(w.book(ch), ch), "channel": ch,
                   "from": w.namespace(ns)["path"], "to": self.paths[ns]} for ch, ns in self.books]
        what = " and ".join(t for t in (_count(len(self.books), "book") if self.books else "",
                                        _count(len(inner), "namespace") if inner else "") if t) or "nothing"
        return {"id": self.op["id"], "op": self.op["op"], "with_contents": True, "group": self.op["id"],
                "text": f"Move namespace {old} to {self.paths[self.top]} with {what} inside",
                "channel": self.top, "old_path": old, "path": self.paths[self.top],
                "goes_along": {"books": len(self.books), "namespaces": len(inner), "items": items},
                "paths": [{"from": w.namespace(ns)["path"], "to": new} for ns, new in self.paths.items()],
                "stays_behind": self.stays_behind(), "not_carried": self.not_carried()}

    def stays_behind(self) -> list:
        from physical.app_registry import MANIFEST_FOLDER, NAMESPACE_CHILD_FOLDER  # noqa: PLC0415
        from physical.namespace_book import NAMESPACE_LIFECYCLE_PATH  # noqa: PLC0415
        carried, out = (f"/{MANIFEST_FOLDER}/", f"/{NAMESPACE_CHILD_FOLDER}/", "/.ytypes/", NAMESPACE_LIFECYCLE_PATH), []
        for ns in self.paths:
            if self.w.client.is_never_anchored(ns):
                continue
            reg = self.w.namespace(ns)
            n = sum(1 for path in own_book(self.w, ns, reg["book_uuid"]).leaf_map() if not path.startswith(carried))
            if n:
                out.append({"path": reg["path"], "channel": ns, "book_uuid": reg["book_uuid"], "records": n})
        return out

    def not_carried(self) -> list:
        w, by_path, out = self.w, {self.w.namespace(ns)["path"]: ns for ns in self.paths}, []

        def row(kind: str, path: str, count: int, why: str) -> None:
            if count:
                out.append({"kind": kind, "path": path, "count": count, "why": why})

        invites, db = [], w.directory()
        if db is not None:
            from ..tools.machine_invites import all_invites  # noqa: PLC0415
            invites = [i for i in all_invites(db) if i.get("state") == "open"]
        routes = w.ledger.list_email_routes()
        for path, ns in by_path.items():
            row("invitation", path, sum(1 for i in invites if any(
                channel_of(n.get("channel")) == ns for n in (i.get("grants") or {}).get("namespaces") or ())),
                f"an invitation to {path} that nobody accepted yet gives no seat on it any more: send a new one")
            row("email_route", path, sum(1 for r in routes if r.get("namespace") == path),
                f"mail to an address that leads to {path} is held back: point the address at the new path")
        return out

    def access(self) -> None:
        """Who gains and who loses, said once for the whole move."""
        p, w, op = self.p, self.w, self.op["id"]
        old, new = w.namespace(self.top)["path"], self.paths[self.top]
        seated = {a for path, a in p.new_actants if self.at["path"] == path or self.at["path"].startswith(path + "/")}
        keep = self.actants[self.top]
        before = set(w.governors(w.client.channel_parent(self.top))) | keep
        after = set(p.governors_of(self.at)) | seated | keep
        for a in sorted(after - before):
            p.gains.append({"address": a, "on": new, "tier": ACTANT, "power": "governs", "by": "move", "group": op,
                            "why": f"governs {self.at['path']}, or a namespace above it, and so what moves into it"})
        for a in sorted(before - after):
            p.loses.append({"address": a, "on": new, "tier": ACTANT, "power": "governs", "by": "move", "group": op,
                            "why": f"governs from above {old}, and does not govern {self.at['path']}"})
        row = next(c for c in p.changes if c["id"] == op)
        for ns, who, tier, why in self.lost:
            if who in seated.union(*(self.actants[c] for c in self.olds(ns))) or any(
                    who in w.client.channel_actants(c) and not w.seat_ends(who, c) and who not in w.left_behind(c)[1]
                    for c in p.standing_under(self.at)):       # a seat that ends, too, is no reason to call it no loss
                row["not_carried"].append({
                    "kind": "seat", "path": w.namespace(ns)["path"], "count": 1,
                    "why": f"{who}'s seat as {tier}: {why}. They keep their access, for they govern {self.paths[ns]} from another seat"})
                continue
            p.loses.append({"address": who, "on": self.paths[ns], "tier": tier, "why": why,
                            "power": "governs" if tier == ACTANT else "reads", "by": "not_copied", "group": op})


def addresses(p: Any) -> set:
    """Every address with a seat on a namespace that is made anew: the directory is asked about them all in one read."""
    out: set = set()
    for carry in p.carry.values():
        for ns in carry["spaces"][:MOST]:
            out |= {*p.w.client.channel_actants(ns), *p.w.client.channel_listeners(ns)} - {p.w.me}
    return out


__all__ = ["MOST", "survey", "move", "addresses", "manifests_of", "manifest_at", "own_book", "seats_on"]
