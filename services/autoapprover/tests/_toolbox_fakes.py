"""Shared offline fakes for the create_book path — the SHARED custodian_toolbox `create_book` tool drives a
raw bootstrap Stack + the custodian's inventory, NOT the autoapprover's granter. These mirror the toolbox's
own `services/custodian-toolbox/tests/test_governance.py` (`_FakeCreateStack` + `_FakeInventory`) so the
Executor-delegation tests here assert the SAME composition the tool's own suite verifies, one layer up:
the loop maps request → tool params, and the tool executes against this fake stack.

The stack records every act into `.calls` (a list of tuples) and returns known coords `(11, "bk-new")`; the
inventory's `list_projects()` feeds the tool's membership gate. Build a ToolContext with `toolbox_ctx(...)`.
"""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from custodian_toolbox import ToolContext


class FakeInventory:
    """A custodian inventory (ch3) whose `list_projects()` drives the create_book membership gate and whose
    `list_book_registrations()` feeds the tool's request-uuid DEDUP read (the stack's `register_book` fake
    appends here, so a second dispatch of the same request finds the first one's registration).

    It NAMES A CHANNEL, mirroring the toolbox's own fake: the gate's ledger resolution treats `channel_id`
    in (None, 0) as the unset sentinel a deployed hand produces and REFUSES to read such a book, so a fake
    without one would exercise the loop against a ledger the tool would decline to open."""

    def __init__(self, projects, channel_id: int = 1, namespaces=()):
        self._projects = list(projects)
        self.channel_id = channel_id
        self.registrations: list[dict] = []
        self.seat_notes: dict = {}
        self.namespaces = list(namespaces)      # active namespace_registrations (NS2a resolves against these)

    def list_namespace_registrations(self, *_, include_retired=False, **__):
        return [n for n in self.namespaces if include_retired or n.get("status", "active") == "active"]

    def list_projects(self):
        return list(self._projects)

    def list_book_registrations(self, project_uuid=None):  # noqa: ARG002 — the fake keeps one flat ledger
        return list(self.registrations)

    def file_temporary_seats(self, recs, **_):
        self.seat_notes = {**self.seat_notes, **{r["uuid"]: dict(r) for r in recs}}

    def list_temporary_seats(self, channel_id):
        return [r for r in self.seat_notes.values() if r["channel_id"] == channel_id and r["status"] == "open"]


class FakeCreateStack:
    """A raw bootstrap Stack recording the create_book composition's acts + returning known coords.

    Surface mirrors what `custodian_toolbox.tools.governance.create_book` calls on `ctx.stack`:
    create_book / mint_book_key / keyring.save / grant_on_book / register_book /
    register_encryption_key / conversation_book, plus the `.inventory` the gate + register_book fall back
    to when no dedicated custody inventory is given. `.keyring is self`, so `keyring.save(path)` records here.
    """

    def __init__(self, inventory: FakeInventory):
        self.calls: list[tuple] = []
        self.inventory = inventory
        self.keyring = self          # so keyring.save(...) records here too
        self._next = (11, "bk-new")

    def open_book(self, book_uuid, channel):
        # a namespace's OWN book (NS2b): where the toolbox writes its `children/` entries and manifests
        books = self.__dict__.setdefault("ns_books", {})
        return books.setdefault(book_uuid, FakeNamespaceBook(book_uuid, channel, self.calls))

    def conversation_book(self, book_uuid, channel):
        # opening a DEDICATED custody inventory (ch3) by coords — it holds the same project ledger, so
        # return this stack's inventory (the gate reads custody_inv when coords are given).
        self.calls.append(("conversation_book", book_uuid, channel))
        return self.inventory

    def create_book(self, configurator, *, signer, namespace_channel=None):
        self.calls.append(("create_book", configurator, signer))
        cid, bk = self._next
        if namespace_channel is not None:                  # `channel_added_under`: made AND placed in one act
            self.mnembook.create_under(cid, namespace_channel)
        # advance, so a SECOND create mints visibly different coords — a double-drive test that asserted
        # "same book adopted" against a fake that always returns (11, "bk-new") would prove nothing.
        self._next = (cid + 1, f"bk-new-{cid + 1}")
        return cid, bk

    def mint_book_key(self, book_uuid):
        self.calls.append(("mint_book_key", book_uuid))
        return b"\x00" * 32

    def save(self, path):  # keyring.save
        self.calls.append(("keyring.save", path))

    def grant_on_book(self, cid, addr, *, tier, content_signer, sudo_signer, addr_signer):
        self.calls.append(("grant_on_book", cid, addr, tier, content_signer))

    def register_book(self, bk, cid, app_id, *, signer, committed_at, purpose, inventory,
                      origin_request=None, origin_requester=None, namespace_channel=None, role=None):
        self.calls.append(("register_book", bk, cid, app_id, purpose))
        # file into the inventory ledger like the real register_book, so the tool's request-uuid dedup
        # read (`list_book_registrations` → `origin_request`) sees this book on a re-dispatch — with the
        # `origin_requester` stamp the tool's adoption entitlement checks.
        inventory.registrations.append({"book_uuid": bk, "channel_id": cid, "project_id": app_id,
                                        "purpose": purpose, "status": "active",
                                        **({"origin_request": origin_request} if origin_request else {}),
                                        **({"origin_requester": origin_requester}
                                           if origin_requester else {}),
                                        **({"namespace_channel": namespace_channel, "role": role}
                                           if namespace_channel is not None else {})})
        return ("kuri:reg", "/registrations/x.yobj")

    def register_encryption_key(self, bk, *, signer, committed_at, inventory, name, stored_on):
        self.calls.append(("register_encryption_key", bk, name))
        return "kuri:custody"


class FakeNamespaceBook:
    """A namespace's own book (NS2b): keeps filed records by path; anchors only when something changed."""

    def __init__(self, book_uuid, channel, calls):
        self.book_uuid, self.channel, self._calls = book_uuid, channel, calls
        self.records, self.types, self.pending = {}, {}, []

    def define_type(self, doc, *, signer, if_absent=True):
        if if_absent and self.types.get(doc["name"]) == doc["$version"]:
            return None
        self.types[doc["name"]] = doc["$version"]
        self.pending.append(doc["name"])
        return {"path": f"/.ytypes/{doc['name']}.ytype"}

    def file_record(self, yobj, path, *, signer, ytype=None, anchor=False, committed_at=None):
        if self.records.get(path) != yobj:
            self.records[path] = dict(yobj)
            self.pending.append(path)
        return "kuri", path

    def file_records(self, records, *, signer):
        return [self.file_record(yobj, path, signer=signer)[1] for yobj, path in records]

    def list_records(self, folder, *, where=None):
        return [dict(r) for p, r in sorted(self.records.items()) if p.startswith(f"/{folder}/")]

    def anchor(self, *, signer, committed_at):
        if not self.pending:
            return None
        self.pending = []
        self._calls.append(("ns_anchor", self.channel))
        return "kuri:anchor"


class FakeNamespaceChain:
    """Runtime 108's namespace surface (NS2a): marked namespaces, and parents that only a namespace can be.
    Every parent write is ALSO recorded in the stack's `calls`, so "nothing was written" covers it."""

    def __init__(self, calls: list, namespaces=(), *, configurator: Any = None):
        self.ns, self.parent, self._calls = set(namespaces), {}, calls
        self.actants: dict = {}            # ch -> [address]: the namespace channels' actants (A3 by seat, O17 R1)
        # who may seat on a namespace: this hand (create_namespace's admin), as on a real deployment. The toolbox
        # seats itself only for the length of a namespace-book write (#1445) and takes the seat away again.
        self.configurator = configurator

    def channel_configurator(self, ch):
        return self.configurator

    def add_actant(self, ch, address, *, signer):
        self._calls.append(("add_actant", ch, address))
        self.actants[ch] = [*self.actants.get(ch, []), address]

    def remove_actant(self, ch, address, *, signer):
        self._calls.append(("remove_actant", ch, address))
        self.actants[ch] = [a for a in self.actants.get(ch, []) if a != address]

    def supports_namespaces(self):
        return True

    def is_namespace(self, ch):
        return ch in self.ns

    def channel_parent(self, ch):
        return self.parent.get(ch)

    def channel_actants(self, ch):
        return list(self.actants.get(ch, []))

    def create_under(self, ch, parent):
        if parent not in self.ns:
            raise RuntimeError("ParentNotANamespace")
        self._calls.append(("create_under", ch, parent))
        self.parent[ch] = parent

    def set_channel_parent(self, ch, parent, *, signer):
        if parent not in self.ns:
            raise RuntimeError("ParentNotANamespace")
        self._calls.append(("set_channel_parent", ch, parent))
        self.parent[ch] = parent


def toolbox_ctx(projects=(), *, signer: Any = None, namespaces=()) -> ToolContext:
    """A ToolContext wrapping a fresh fake create-stack (its inventory seeded with `projects`) + a sentinel
    signer. The create_book tool unwraps `getattr(ctx.stack, "raw", ctx.stack)` — a bare stack works."""
    # `namespaces`: (path, channel) pairs held in the ledger AND marked on the chain (NS2a)
    stack = FakeCreateStack(FakeInventory(projects, namespaces=[{"path": p, "channel_id": c, "status": "active",
                                                                 "book_uuid": f"bk-ns{c}"}
                                                                for p, c in namespaces]))
    signer = signer or SimpleNamespace(ss58_address="5Custodian")   # a real signer has an address
    stack.mnembook = FakeNamespaceChain(stack.calls, [c for _p, c in namespaces],
                                        configurator=getattr(signer, "ss58_address", signer))
    return ToolContext(stack=stack, signer=signer)
