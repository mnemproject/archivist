"""What a design rests on, read from the CHAIN and the LEDGER at the moment of asking.

One `World` serves one tool call. The ledger is read once, from the root the chain anchored (never a local copy that a
failed write left behind); chain facts are read when asked. A read that fails RAISES: no answer here ever turns "could
not read" into "not sealed", "no children" or "not seated"."""
from __future__ import annotations

from typing import Any, Optional

from .readcache import remember

ACTANT, LISTENER, CUSTODIAN = "actant", "listener", "custodian"
#: what a listener of the base may ask for (contract, Authority)
LISTENER_OPS = ("make_namespace", "make_book", "seat")


def signer_address(signer: Any) -> Any:
    return getattr(signer, "ss58_address", signer)


def channel_of(value: Any) -> Optional[int]:
    from ..tools.reads import _ns_channel  # noqa: PLC0415 — call-time (cycle)
    return _ns_channel(value)


def _active(reg: dict) -> bool:
    return (reg.get("status") or "active") == "active"


class World:
    def __init__(self, ctx: Any, stack: Any, ledger: Any, deployment: Any) -> None:
        self.ctx, self.stack, self.ledger, self.deployment = ctx, stack, ledger, deployment
        self.client = stack.mnembook
        self.signer = ctx.signer
        self.me = signer_address(ctx.signer)
        self._protected: Optional[set] = None
        self._above: Optional[set] = None
        self._rotated: Optional[set] = None
        self._directory: Any = None
        self.reload()

    def reload(self) -> None:
        self.ledger.base_on_anchored()
        self.books = [r for r in self.ledger.list_book_registrations()]
        self.namespaces = list(self.ledger.list_namespace_registrations(include_retired=True))

    # ---- the ledger ----
    def namespace(self, channel: int) -> Optional[dict]:
        """The ACTIVE registration of namespace `channel`; more than one raises."""
        found = [n for n in self.namespaces if _active(n) and channel_of(n.get("channel_id")) == int(channel)]
        if len(found) > 1:
            raise ValueError(f"channel {channel} has {len(found)} active namespace registrations; reconcile first")
        return found[0] if found else None

    def namespaces_at(self, path: str) -> list:
        return [n for n in self.namespaces if _active(n) and n.get("path") == path]

    def book(self, channel: int) -> Optional[dict]:
        """The ACTIVE registration of the book on `channel` (a namespace's own book included)."""
        found = [r for r in self.books if _active(r) and channel_of(r.get("channel_id")) == int(channel)]
        if len(found) > 1:
            raise ValueError(f"channel {channel} has {len(found)} active registrations; reconcile first")
        return found[0] if found else None

    def registrations(self, channel: int) -> list:
        """Every registration, of any status, that names `channel`."""
        return [r for r in (*self.books, *self.namespaces) if channel_of(r.get("channel_id")) == int(channel)]

    def made_by(self, origin: str) -> list:
        """The book registrations (any status) stamped with `origin`."""
        return [r for r in self.books if r.get("origin_request") == origin]

    def inside(self, channel: int) -> list:
        """The channels of every active book and namespace the ledger puts directly in namespace `channel`."""
        ch = int(channel)
        out = [channel_of(r.get("channel_id")) for r in self.books
               if _active(r) and r.get("role") != "namespace" and channel_of(r.get("namespace_channel")) == ch]
        out += [channel_of(n.get("channel_id")) for n in self.namespaces
                if _active(n) and channel_of(n.get("parent_channel")) == ch]
        return sorted(set(out))

    def archived(self, reg: Any) -> bool:
        from physical.archive_lifecycle import is_archived  # noqa: PLC0415
        return is_archived(reg)

    def projects_in(self, channel: int) -> list:
        """The active project records that name namespace `channel` as theirs."""
        return [p for p in self.ledger.list_projects()
                if _active(p) and channel_of(p.get("namespace_channel")) == int(channel)]

    def projects_named(self, channel: int) -> str:
        """Those projects in words, or "" for none: "project apollo", "projects apollo, zeus"."""
        ids = sorted(str(p.get("project_id")) for p in self.projects_in(channel))
        return f"project{'s' if len(ids) > 1 else ''} {', '.join(ids)}" if ids else ""

    # ---- the directory ----
    def directory(self) -> Any:
        """The directory book as the chain anchored it, read once a call, or None where the archive has none. Raises when it
        cannot be read."""
        dep = self.deployment if isinstance(self.deployment, dict) else {}
        if dep.get("directory_model") == "none" and not dep.get("directory_databook"):
            return None
        if self._directory is None:
            from ..tools.seat_terms import _directory  # noqa: PLC0415
            self._directory = _directory(self.ctx, dep)[0]
        return self._directory

    def seat_ends(self, address: str, channel: int) -> bool:
        """Has `address`'s seat on `channel` an end date? A record nobody can read counts as one."""
        from ..tools.seat_terms import _read_leaf  # noqa: PLC0415
        db = self.directory()
        if db is None:
            return False
        _path, term, present = _read_leaf(db, address, int(channel))
        return present and (term is None or term["status"] == "open")

    # ---- the chain ----
    def spine(self, channel: Optional[int]) -> list:
        """`channel` and every namespace above it, nearest first."""
        return [] if channel is None else [int(channel), *self.client.namespace_ancestors(int(channel))]

    def sealed_over(self, channel: Optional[int]) -> bool:
        return any(self.client.is_sealed(c) for c in self.spine(channel))

    def left_behind(self, channel: int) -> tuple:
        """`(mine, others)`: the open `temporary_seat` notes on namespace `channel`: this hand's own, and the addresses of
        other keys whose noted seat is still on. A seat with an open note was to be given back; one without was given to
        the custodian on purpose (`physical.temporary_seat`)."""
        notes, on = self.ledger.list_temporary_seats(int(channel)), set(self.client.channel_actants(int(channel)))
        return ([n for n in notes if n.get("address") == self.me],
                sorted({str(n.get("address")) for n in notes if n.get("address") in on} - {self.me}))

    def place(self, channel: int) -> dict:
        """What a step rests on for one existing namespace: compared again right before the step."""
        reg = self.namespace(channel)
        return {"path": reg.get("path") if reg else None, "parent": self.client.channel_parent(channel),
                "namespace": self.client.is_namespace(channel), "sealed": self.client.is_sealed(channel),
                "archived": self.archived(reg) if reg else None}

    def disagreement(self, channel: int) -> Optional[str]:
        """Why the chain and the ledger do not agree on where namespace `channel` sits, or None. Walks to the root:
        authority is read on the chain and paths in the ledger, so the two must be one tree."""
        for c in self.spine(channel):
            reg = self.namespace(c)
            if reg is None:
                return f"channel {c} is a namespace above this on the chain, but not in the ledger"
            if not self.client.is_namespace(c):
                return f"{reg.get('path')} (channel {c}) is not marked a namespace on the chain"
            if channel_of(reg.get("parent_channel")) != self.client.channel_parent(c):
                return f"{reg.get('path')} (channel {c}) sits somewhere else on the chain than in the ledger"
        return None

    def governors(self, parent: Optional[int]) -> list:
        """Who governs something placed under `parent`: the actants of every namespace from there up. An archived one
        counts: archiving is the ledger's word, and the chain still lets its actants govern. The custodian is left out
        (its hand comes and goes, and it may do everything anyway)."""
        out: set = set()
        for c in self.spine(parent):
            out |= set(self.client.channel_actants(c))
        return sorted(out - {self.me})

    def frozen(self, channel: Optional[int]) -> Optional[str]:
        """The path of the nearest ARCHIVED namespace at or above `channel`, or None: nothing is made in it, moved into
        it or out of it, or seated there, until it is active again."""
        for c in self.spine(channel):
            reg = self.namespace(c)
            if reg is not None and self.archived(reg):
                return str(reg.get("path"))
        return None

    def seals_over(self, channel: Optional[int]) -> list:
        return [c for c in self.spine(channel) if self.client.is_sealed(c)]

    def ours(self, channel: int) -> bool:
        return (self.client.channel_custodian_of(channel) == self.me
                and self.client.channel_configurator(channel) == self.me)

    def other_ledger_writers(self) -> list:
        """Who, besides the custodian, can write the ledger: its own actants and those of every namespace above it."""
        return sorted({a for c in self.spine(self.ledger.channel_id) for a in self.client.channel_actants(c)} - {self.me})

    # ---- the books nobody hands out ----
    def protected(self) -> set:
        """Channels a design never touches: the ledger, request books, the directory, principal books, the escrow
        home. Raises when the deployment does not say where one is."""
        if self._protected is None:
            from ..tools.invites import _protected_channels  # noqa: PLC0415
            if not isinstance(self.deployment, dict):
                raise ValueError("this call passed no deployment, so the custodian's own books cannot be told apart")
            self._protected = {int(c) for c in _protected_channels(self.stack, self.deployment)}
        return self._protected

    def protected_refusal(self, channel: int) -> Optional[str]:
        """Why nobody is seated on `channel` and it is never moved or retired, or None."""
        from ..tools.invites import _founding_paths  # noqa: PLC0415
        if int(channel) in self.protected():
            return f"channel {channel} is one of the archive's own books"
        if self._above is None:
            self._above = {int(a) for p in self.protected() for a in self.client.namespace_ancestors(p)}
        if int(channel) in self._above:
            return f"channel {channel} stands above one of the archive's own books"
        for c in self.spine(channel):
            reg = self.namespace(c)
            path = str((reg or {}).get("path") or "")
            if any(path == f or path.startswith(f + "/") for f in _founding_paths()):
                return f"channel {channel} is in {path}, which a design never touches"
        return None

    # ---- who may ask ----
    def rotated(self, who: Any) -> bool:
        """Was `who`'s operator seat ROTATED (the custodian's ch1)? Its key may be stolen, so nothing more is built for
        it, whatever seat it still holds on the chain. Raises when ch1 cannot be read."""
        if self._rotated is None:
            from physical.request_books import ch1_channel  # noqa: PLC0415
            from content.book_id import book_uuid  # noqa: PLC0415
            ch = ch1_channel(self.stack, (self.deployment or {}).get("custodian_principal_channel"), self.me)
            root = self.client.channel_custodian_metadata(ch)
            if not root:
                raise LookupError(f"the custodian's principal book (channel {ch}) has no anchored root")
            uuid = book_uuid(self.client.genesis_hash(), ch)
            ch1 = remember(self.stack.conversation_book(uuid, ch, key=self.stack.key_for(uuid)))
            ch1.load(root)
            self._rotated = {s.get("operator_address") for s in ch1.list_operator_seats(subtree="rotated")}
        return who in self._rotated

    def standing(self, who: Any, base: Optional[int]) -> dict:
        """`{role, via, above}` of `who` over the base, from the chain now. `role` None: nobody. `above`: an actant of
        a live namespace ABOVE the base, which an actant seat on the base itself needs."""
        if who == self.me:
            return {"role": CUSTODIAN, "via": None, "above": True}
        if base is None or self.rotated(who):
            return {"role": None, "via": None, "above": False}
        seats = []
        for c in self.spine(base):
            reg = self.namespace(c)
            if reg is not None and not self.archived(reg) and who in self.client.channel_actants(c):
                seats.append(c)
        if seats:
            return {"role": ACTANT, "via": seats[-1], "above": seats[-1] != int(base)}
        reg = self.namespace(base)
        if reg is not None and not self.archived(reg) and who in self.client.channel_listeners(base):
            return {"role": LISTENER, "via": int(base), "above": False}
        return {"role": None, "via": None, "above": False}


def op_refusal(standing: dict, op: str, *, tier: Optional[str] = None, on_base: bool = False,
               sealed: bool = False) -> Optional[str]:
    """Why this standing does not allow the op, or None (contract, Authority). `on_base`: a seat on the base itself;
    `sealed`: the seat's place is a sealed namespace or beneath one."""
    role = standing.get("role")
    if role == CUSTODIAN:
        return None
    if role == ACTANT:
        if op == "seat" and tier == ACTANT and on_base and not standing.get("above"):
            return "an actant seat on the base itself needs someone who is an actant above it"
        return None
    if role == LISTENER:
        if op not in LISTENER_OPS:
            return "a listener of the base may make namespaces and books and seat listeners, nothing more"
        if op == "seat" and tier != LISTENER:
            return "a listener of the base may only seat listeners"
        if op == "seat" and sealed:
            return "a listener never seats anyone on a sealed namespace or beneath one"
        return None
    return "the requester holds no seat on the base namespace or above it"


class Addresses:
    """What the directory says about the addresses a design seats: ONE read of it per call."""

    def __init__(self, world: World, addresses: list) -> None:
        self.world = world
        dep = world.deployment if isinstance(world.deployment, dict) else {}
        self.none = dep.get("directory_model") == "none" and not dep.get("directory_databook")
        self.records: list = []
        self.kinds: dict = {}
        if addresses and not self.none:
            from ..tools.directory_address_kind import address_kinds  # noqa: PLC0415
            from ..tools.machines import read_directory  # noqa: PLC0415
            self.kinds = address_kinds(world.ctx, dep, addresses)
            self.records = read_directory(world.stack, dep, addresses)

    def kind(self, address: str) -> dict:
        if self.none:
            return {"kind": "unknown", "reason": "this archive has no directory, so nothing says whose it is"}
        return self.kinds.get(address) or {"kind": "unknown", "reason": "the directory does not list it"}

    def flag(self, address: str) -> Optional[dict]:
        k = self.kind(address)
        if k.get("kind") in ("person", "machine", "agent"):
            return None
        return {"address": address, "kind": str(k.get("kind") or "unknown"),
                "why": str(k.get("reason") or "the directory does not list it")}

    def refusal(self, address: str, tier: str, *, namespace: bool, seats_of: Any) -> Optional[str]:
        """Why this address may not take this seat, or None. `seats_of(holder)` -> `{writer, reader}` on the same
        channel (an agent sits only where its person and its superiors do)."""
        from content import directory_machine as dm  # noqa: PLC0415
        from content.machine_seat import machines_listing  # noqa: PLC0415
        from content.machine_seat import seat_refusal as machine_refusal  # noqa: PLC0415
        from physical.agent_supervision import seat_refusal as agent_refusal  # noqa: PLC0415
        from physical.policy import is_listed_agent  # noqa: PLC0415
        if address == self.world.me:
            return "it is the custodian's own address, which needs no seat"
        if self.world.rotated(address):
            return "its operator seat was rotated to another address, so its key may be stolen"
        known = self.kind(address)
        for field, what in (("status", "this address"), ("person_status", "the person it belongs to")):
            if known.get("kind") in ("person", "machine", "agent") and known.get(field) not in (None, "active"):
                return f"the directory says {what} is {known[field]}"
        word = "writer" if tier == ACTANT else "reader"
        if namespace and tier == ACTANT and is_listed_agent(self.records, address):
            return "it is an agent, and an agent is never an actant of a namespace"
        if namespace and tier == ACTANT and (known.get("kind") == "department_machine" or any(
                dm.handle_of_machine(r) is None for r in machines_listing(self.records, address))):
            return "it is a machine that belongs to no person, and such a machine is never an actant of a namespace"
        return (machine_refusal(self.records, address, word, namespace=namespace, headless_by_hand=False)
                or agent_refusal(self.records, address, word, seats_of))
