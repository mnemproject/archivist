"""NS2a — fulfilment PLACES a book or a project in the namespace its request names (plan §A.1, §A.2; D7; Q-A3).

The chain double carries the rules the placement depends on (only a marked namespace is a parent; a channel
already under another parent does not move silently), and every WRITE it or the stack takes is recorded, so a
refusal can be pinned as "nothing at all was written" rather than "the recipe did not run"."""
from __future__ import annotations

import pytest

import custodian_toolbox.registry  # noqa: F401
from custodian_toolbox import ToolContext
from custodian_toolbox.tools import governance

CUST = "5Cust"
ALICE = "5Alice"


class Signer:
    ss58_address = CUST


SIGNER = Signer()


class Chain:
    """Runtime 108's namespace surface. `writes` holds every mutating call."""

    def __init__(self, supports=True):
        self.parent, self.ns, self.supports, self.writes = {}, set(), supports, []
        self.log = self.writes        # `_ctx` points this at the stack's call list, so order is one timeline

    def supports_namespaces(self):
        return self.supports

    def is_namespace(self, ch):
        return ch in self.ns

    def channel_parent(self, ch):
        return self.parent.get(ch)

    # -- the pool claim's surface (`_take_from_pool`): writers, listeners, "never anchored" ------------------
    writers: dict = {}
    fail_parent_set = False
    strict_ns = False           # opt in: the namespace's own book takes a write only from an actant, as the chain does
    sealed: set = set()
    fail_remove = False

    def is_sealed(self, ch):
        return ch in self.sealed

    def namespace_ancestors(self, ch, limit=8):
        out, cur = [], self.parent.get(ch)
        while cur is not None and len(out) < limit:
            out, cur = out + [cur], self.parent.get(cur)
        return out

    def channel_configurator(self, ch):
        return CUST

    def channel_actants(self, ch):
        return sorted(self.writers.get(ch, set()))

    def channel_listeners(self, ch):
        return []

    def is_never_anchored(self, ch):
        return True

    def add_actant(self, ch, a, *, signer):
        self.writers = {**self.writers, ch: self.writers.get(ch, set()) | {a}}
        self.log.append(("add_actant", ch, a))

    def remove_actant(self, ch, a, *, signer):
        if self.fail_remove:
            raise RuntimeError("the chain refused remove_actant")
        self.writers[ch].discard(a)
        self.log.append(("remove_actant", ch, a))

    def set_channel_parent(self, ch, parent, *, signer):
        assert signer is SIGNER
        if self.fail_parent_set:
            raise RuntimeError("the chain refused channel_parent_set")
        if parent is not None and parent not in self.ns:
            raise RuntimeError("ParentNotANamespace")
        self.writes.append(("parent", ch, parent))
        if self.log is not self.writes:
            self.log.append(("parent", ch, parent))
        self.parent[ch] = parent


class Ledger:
    channel_id = 1

    def __init__(self, projects=(), namespaces=()):
        self.projects = list(projects)
        self.namespaces = list(namespaces)
        self.registrations: list = []

    def list_projects(self):
        return list(self.projects)

    def list_app_roles(self, **_):
        return []

    def list_book_registrations(self, project_uuid=None):  # noqa: ARG002
        return list(self.registrations)

    def list_namespace_registrations(self, *_, include_retired=False, **__):
        return [n for n in self.namespaces if include_retired or n.get("status", "active") == "active"]

    def file_temporary_seats(self, recs, **_):
        self.seat_notes = {**getattr(self, "seat_notes", {}), **{r["uuid"]: dict(r) for r in recs}}

    def list_temporary_seats(self, channel_id):
        return [r for r in getattr(self, "seat_notes", {}).values()
                if r["status"] == "open" and r["channel_id"] == channel_id]

    def file_book_registration(self, reg, **_):
        # appended, as the real ledger keeps each project's copy (its dedupe answers "active wins")
        self.registrations.append(dict(reg))


class NamespaceBook:
    """A namespace's OWN book (NS2b): the typed-record surface `physical.namespace_book` writes through. It keeps
    what was filed by path and anchors only when something changed, as `Databook.anchor` does."""

    def __init__(self, book_uuid, channel, log, chain=None):
        self.book_uuid, self.channel, self.log, self.chain = book_uuid, channel, log, chain
        self.records, self.types, self.pending, self.anchors = {}, {}, [], 0
        self.fail = False

    def _actant_gate(self):
        if self.chain is not None and CUST not in self.chain.channel_actants(self.channel):
            raise RuntimeError("NodeDoesNotExistInChannelActantSet")

    def define_type(self, doc, *, signer, if_absent=True):
        self._actant_gate()
        if if_absent and self.types.get(doc["name"]) == doc["$version"]:
            return None
        self.types[doc["name"]] = doc["$version"]
        self.pending.append(doc["name"])
        return {"path": f"/.ytypes/{doc['name']}.ytype"}

    def file_record(self, yobj, path, *, signer, ytype=None, anchor=False, committed_at=None):
        self._actant_gate()
        if self.fail:
            raise RuntimeError("the namespace book refused the write")
        assert yobj["ytype"] == ytype
        if self.records.get(path) != yobj:
            self.records[path] = dict(yobj)
            self.pending.append(path)
        return "kuri", path

    def file_records(self, records, *, signer):
        return [self.file_record(y, p, signer=signer, ytype=y["ytype"])[1] for y, p in records]

    def list_records(self, folder, *, where=None):
        return [dict(r) for p, r in sorted(self.records.items()) if p.startswith(f"/{folder}/")]

    def anchor(self, *, signer, committed_at):
        if not self.pending:
            return None
        self.pending, self.anchors = [], self.anchors + 1
        self.log.append(("ns_anchor", self.channel))
        return f"kuri:anchor-{self.anchors}"


class Stack:
    """The raw bootstrap Stack surface create_book drives. Every act lands in `calls`."""

    def __init__(self, ledger, chain):
        self.inventory, self.mnembook, self.calls = ledger, chain, []
        self.keyring = self
        self._next = 40
        self.ns_books: dict = {}

    def open_book(self, book_uuid, channel):
        return self.ns_books.setdefault(book_uuid, NamespaceBook(
            book_uuid, channel, self.calls, chain=self.mnembook if self.mnembook.strict_ns else None))

    def conversation_book(self, book_uuid, channel):
        return self.inventory

    def create_book(self, configurator, *, signer, namespace_channel=None):
        cid, self._next = self._next, self._next + 1
        if namespace_channel is not None:              # `channel_added_under`: made AND placed in one act
            if namespace_channel not in self.mnembook.ns:
                raise RuntimeError("ParentNotANamespace")
            self.mnembook.parent[cid] = namespace_channel
            self.calls.append(("create_book_under", cid, namespace_channel))
        else:
            self.calls.append(("create_book", cid))
        return cid, f"bk-{cid}"

    def mint_book_key(self, bk):
        self.calls.append(("mint_book_key", bk))

    def save(self, path, *, merge=False):
        self.calls.append(("keyring.save", path))

    def has(self, bk):  # noqa: ARG002
        return False

    def grant_on_book(self, cid, addr, *, tier, content_signer, sudo_signer, addr_signer):
        self.calls.append(("grant_on_book", cid, addr))

    def register_book(self, bk, cid, app_id, *, signer, committed_at, purpose, inventory,
                      origin_request=None, origin_requester=None, namespace_channel=None, role=None):
        self.calls.append(("register_book", bk, cid, app_id))
        rec = {"book_uuid": bk, "channel_id": cid, "project_id": app_id, "purpose": purpose, "status": "active",
               "origin_request": origin_request, "origin_requester": origin_requester}
        if namespace_channel is not None:
            rec.update(namespace_channel=namespace_channel, role=role)
        inventory.registrations.append(rec)
        return ("kuri:reg", "/x")

    def register_encryption_key(self, bk, *, signer, committed_at, inventory, name, stored_on):
        self.calls.append(("register_encryption_key", bk))
        return "kuri:custody"


class _Live:
    def __init__(self, raw):
        self.raw = raw


NS_PATH, NS_CH = "/team", 7


def _ctx(projects=({"project_id": "films", "status": "active", "owner": ALICE},), *, marked=True,
         registered=True, supports=True):
    chain = Chain(supports=supports)
    if marked:
        chain.ns.add(NS_CH)
    ledger = Ledger(projects, [{"path": NS_PATH, "channel_id": NS_CH, "book_uuid": "bk-ns", "status": "active"}]
                    if registered else [])
    stack = Stack(ledger, chain)
    chain.log = stack.calls
    return ToolContext(stack=_Live(stack), signer=SIGNER), stack, chain


def _book(ctx, **kw):
    args = dict(requester=ALICE, owning_project="films", configurator=CUST, purpose="data",
                request_uuid="req-1", namespace=NS_PATH, keyring_path="/k.json")
    args.update(kw)
    return governance.create_book(ctx, **args)


# -- create_book places --------------------------------------------------------------------------------------

def test_a_book_with_a_project_is_placed_under_its_namespace_and_registered_there():
    ctx, stack, chain = _ctx()
    out = _book(ctx)
    cid = out["book"]["channel_id"]
    assert chain.parent[cid] == NS_CH                                   # the chain's answer
    reg = stack.inventory.registrations[-1]
    assert (reg["project_id"], reg["namespace_channel"], reg["role"]) == ("films", NS_CH, "volume")
    assert (out["namespace"], out["namespace_channel"], out["project"]) == (NS_PATH, NS_CH, "films")
    # placed BEFORE the key was minted and before the registration: "registered here" means "placed"
    order = [c[0] for c in stack.calls]
    # created UNDER the namespace in one act (no separate parent-set that could fail and leave a root channel),
    # before the key is minted and before the registration
    assert "parent" not in order and stack.calls[0] == ("create_book_under", cid, NS_CH)
    assert order.index("create_book_under") < order.index("mint_book_key") < order.index("register_book")


def test_a_code_book_is_a_repo_in_its_namespace():
    ctx, stack, _chain = _ctx()
    out = _book(ctx, purpose="code")
    assert out["role"] == "repo" and stack.inventory.registrations[-1]["role"] == "repo"


def test_a_book_in_a_namespace_with_no_project_is_made_on_the_custodians_approval():
    """D7 + Q-A3: the toolbox is reached only by a human approval (the autoapprover routes such an ask), so no
    membership gate applies. Since NS2b the registration names NO project at all — the namespace is its home."""
    ctx, stack, chain = _ctx(projects=())
    out = _book(ctx, owning_project=None)
    assert out["status"] in ("in_progress", "delivered")
    cid = out["book"]["channel_id"]
    assert chain.parent[cid] == NS_CH and out["project"] is None
    reg = stack.inventory.registrations[-1]
    assert reg["project_id"] is None and reg["namespace_channel"] == NS_CH


class _Tripwire:
    """A stack that fails the test on ANY touch: the Q-A3 refusal must come before every ledger/stack/chain read."""

    def __getattr__(self, name):
        raise AssertionError(f"the stack was touched ({name}) before the Q-A3 refusal")


@pytest.mark.parametrize("member_of_a_project_there", [False, True])
def test_a_standing_rules_fulfilment_never_makes_a_book_with_no_project_and_reads_nothing(member_of_a_project_there):
    """NS1c, Q-A3 beats D13: `own_namespace_only` is the autoapprover's (a standing rule's) flag. A namespace-only
    book is routed BEFORE any ledger, stack or chain access — even when the requester is a member of a project
    whose OWN namespace it is (D13's role is for a book of that project; this one names none)."""
    tripwire = ToolContext(stack=_Tripwire(), signer=SIGNER)
    out = _book(tripwire, owning_project=None, own_namespace_only=True)
    assert out["status"] == "routed" and "by hand" in out["reason"] and NS_PATH in out["reason"]
    assert "no book was made" in out["reason"]
    # the same ask against a REAL ledger where Alice owns `films`, living in /team: still routed, nothing touched
    ctx, stack, chain = _ctx(projects=({"project_id": "films", "status": "active", "owner": ALICE,
                                        **({"namespace_channel": NS_CH} if member_of_a_project_there else {})},))
    out = _book(ctx, owning_project=None, own_namespace_only=True)
    assert out["status"] == "routed" and "by hand" in out["reason"]
    assert stack.calls == [] and chain.writes == [] and stack.inventory.registrations == []
    # and the human approval of that SAME ask (the flag off) makes it
    out = _book(ctx, owning_project=None)
    assert out["status"] in ("in_progress", "delivered") and out["project"] is None


def test_no_project_and_no_namespace_is_still_refused():
    ctx, stack, chain = _ctx()
    out = _book(ctx, owning_project=None, namespace=None)
    assert out["status"] == "routed" and "no owning project" in out["reason"]
    assert stack.calls == [] and chain.writes == []


def test_without_a_namespace_nothing_is_placed():
    ctx, stack, chain = _ctx()
    out = _book(ctx, namespace=None)
    assert chain.writes == [] and "namespace_channel" not in stack.inventory.registrations[-1]
    assert "namespace" not in out


@pytest.mark.parametrize("why, kw, needle", [
    ("not in the ledger", {"registered": False}, "not (uniquely) active in the ledger"),
    ("not marked on chain", {"marked": False}, "not marked a namespace on chain"),
    ("pre-108 chain", {"supports": False}, "does not support namespaces"),
])
def test_a_namespace_that_cannot_be_honoured_refuses_before_anything_is_written(why, kw, needle):
    ctx, stack, chain = _ctx(**kw)
    out = _book(ctx)
    assert out["status"] == "routed" and needle in out["reason"] and "no book was made" in out["reason"], why
    assert stack.calls == [] and chain.writes == []                     # no channel, no key, no parent


def test_a_malformed_namespace_refuses_before_anything_is_written():
    ctx, stack, chain = _ctx()
    out = _book(ctx, namespace="Team")
    assert out["status"] == "routed" and "malformed" in out["reason"]
    assert stack.calls == [] and chain.writes == []


def test_a_pooled_channel_under_another_namespace_is_skipped_before_it_is_claimed():
    class PoolChain(Chain):
        def __init__(self):
            super().__init__()
            self.parent = {90: 3}

        def is_never_anchored(self, ch):
            return True

        def add_actant(self, *a, **k):
            self.writes.append(("add_actant", *a))

    chain = PoolChain()
    ledger = Ledger()
    ledger.registrations = [{"book_uuid": "bk-90", "channel_id": 90, "project_id": "old", "status": "pooled"}]
    audit: list = []
    got = governance._take_from_pool(type("S", (), {"mnembook": chain})(), ledger, signer=SIGNER,
                                     configurator=CUST, seated=ALICE, audit=audit, place_under=NS_CH)
    assert got is None and chain.writes == []                           # never claimed
    assert audit == [{"step": "pool_skip", "channel_id": 90, "reason": "it sits under another namespace on chain"}]


# -- create_project -------------------------------------------------------------------------------------------

def _record_recipe(monkeypatch):
    calls = []

    def _cp(stack, **kw):
        calls.append(kw)
        return {"project_id": kw["project_id"], "project_uuid": "u", "codebook_source": "empty",
                "code_book": {"book_uuid": "bk-code", "channel_id": 21},
                "data_book": {"book_uuid": "bk-data", "channel_id": 22}, "adopted": []}

    monkeypatch.setattr(governance, "_live_create_project", lambda: _cp)
    monkeypatch.setattr(governance, "_live_existing_project_books", lambda: lambda inv, pid, purposes: {})
    return calls


def _project_ctx(projects=(), **kw):
    ctx, stack, chain = _ctx(projects=projects, **kw)
    stack.save_keyring = lambda *p, verify=True: list(p)
    return ctx, stack, chain


def test_a_project_in_a_namespace_derives_its_id_from_it_and_hands_the_recipe_the_channel(monkeypatch):
    calls = _record_recipe(monkeypatch)
    ctx, _stack, _chain = _project_ctx()
    out = governance.create_project(ctx, requester=ALICE, configurator=CUST, display="Films",
                                    namespace=NS_PATH, keyring_path="/k.json")
    assert out["project_id"] == "team-films" and calls[0]["project_id"] == "team-films"
    assert calls[0]["namespace_channel"] == NS_CH and out["namespace_channel"] == NS_CH
    # NS2b: the manifest is WRITTEN into the namespace's own book, with a child entry per book (see
    # test_namespace_book_records.py for the record's contents)
    step = next(a for a in out["audit"] if a["step"] == "namespace_records")
    assert step["written"] is True and step["manifest"] == "/manifests/team-films.yobj"


@pytest.mark.parametrize("kw", [{"registered": False}, {"marked": False}, {"supports": False}])
def test_a_project_whose_namespace_cannot_be_honoured_is_refused_before_the_recipe(monkeypatch, kw):
    calls = _record_recipe(monkeypatch)
    ctx, stack, chain = _project_ctx(**kw)
    out = governance.create_project(ctx, requester=ALICE, configurator=CUST, display="Films",
                                    namespace=NS_PATH, keyring_path="/k.json")
    assert out["status"] == "routed" and "no project was made" in out["reason"]
    assert calls == [] and stack.calls == [] and chain.writes == []


def test_the_same_owner_under_another_namespace_is_refused_never_moved(monkeypatch):
    calls = _record_recipe(monkeypatch)
    ctx, _stack, _chain = _project_ctx(projects=[{"project_id": "team-films", "status": "active", "owner": ALICE,
                                                  "namespace_channel": 99}])
    out = governance.create_project(ctx, requester=ALICE, configurator=CUST, project_id="team-films",
                                    namespace=NS_PATH, keyring_path="/k.json")
    assert out["status"] == "routed" and "set_project_namespace" in out["reason"]
    assert calls == []


def test_an_existing_book_under_another_parent_is_refused_before_the_recipe(monkeypatch):
    calls = _record_recipe(monkeypatch)
    monkeypatch.setattr(governance, "_live_existing_project_books", lambda: lambda inv, pid, purposes: {
        "code": {"book_uuid": "bk-c", "channel_id": 50}})
    ctx, _stack, chain = _project_ctx(projects=[{"project_id": "team-films", "status": "active", "owner": ALICE,
                                                 "namespace_channel": NS_CH}])
    chain.parent[50] = 3
    out = governance.create_project(ctx, requester=ALICE, configurator=CUST, project_id="team-films",
                                    namespace=NS_PATH, keyring_path="/k.json")
    assert out["status"] == "routed" and "sits under ch3" in out["reason"] and calls == []


def test_derive_project_id_takes_the_namespace_as_its_prefix():
    assert governance.derive_project_id("5Owner", "Films", namespace="/team") == "team-films"
    assert governance.derive_project_id("5OwnerABCDEF", None, namespace="/a/b") == "a-b-5ownerab"
    assert governance.derive_project_id("5Owner", "Films") == "proj-films"          # unchanged without one


def test_with_only_custody_coords_the_namespace_is_looked_up_in_the_ledger_not_the_custody_book(monkeypatch):
    """The autoapprover passes custody coords alone, so the gate reads the ch3 custody book — which holds no
    namespace registrations. The namespace is looked up in the ch1 ledger the estate configures instead."""
    ctx, stack, chain = _ctx()
    custody = Ledger(projects=stack.inventory.projects)              # same projects, NO namespaces
    stack.conversation_book = lambda bk, ch: custody if bk == "bk-custody" else stack.inventory
    ledger_book = stack.inventory
    import custodian_toolbox.tools.reads as reads
    monkeypatch.setattr(reads, "_ledger", lambda c, kind, **kw: (stack, ledger_book, None, {"source": "estate"}))
    chain.writers = {ledger_book.channel_id: {CUST}}                 # the custodian writes its own ledger
    out = _book(ctx, custody_book_uuid="bk-custody", custody_channel=3)
    assert out["namespace_channel"] == NS_CH and chain.parent[out["book"]["channel_id"]] == NS_CH


# -- the gate's findings on ae647952 ---------------------------------------------------------------------------

def _first_run_died_after_register(ctx, stack, **kw):
    """The #411 F1 at-least-once shape: the first drive registered the book, then died — the re-drive must
    adopt it."""
    out = _book(ctx, **kw)
    assert out["status"] in ("in_progress", "delivered")
    return out


def test_B1_a_no_project_books_rerun_adopts_it_for_the_same_requester():
    ctx, stack, _chain = _ctx(projects=())
    first = _first_run_died_after_register(ctx, stack, owning_project=None)
    again = _book(ctx, owning_project=None)
    assert again.get("adopted") is True and again["book"] == first["book"]
    assert [c[0] for c in stack.calls].count("create_book_under") == 1          # no second book


def test_B1_a_no_project_books_rerun_by_another_requester_is_refused_without_naming_the_system_project():
    ctx, stack, _chain = _ctx(projects=())
    _first_run_died_after_register(ctx, stack, owning_project=None)
    out = _book(ctx, owning_project=None, requester="5Mallory")
    assert out["status"] == "routed" and "different requester" in out["reason"]
    assert governance.PROJECTLESS_BOOK_PROJECT not in out["reason"] and "bk-" not in out["reason"]
    assert [c[0] for c in stack.calls].count("create_book_under") == 1


def test_item2_a_rerun_after_the_namespace_was_retired_reports_the_book_it_made():
    ctx, stack, chain = _ctx()
    first = _book(ctx)
    chain.ns.discard(NS_CH)                                  # unmarked on chain since the first drive
    stack.inventory.namespaces[0]["status"] = "retired"      # and retired in the ledger
    again = _book(ctx)
    assert again.get("adopted") is True and again["book"] == first["book"]


def _pooled(stack, ch, parent=None):
    stack.inventory.registrations.append({"book_uuid": f"bk-{ch}", "channel_id": ch, "project_id": "old",
                                          "purpose": "data", "status": "pooled"})
    if parent is not None:
        stack.mnembook.parent[ch] = parent


def test_B2_a_pooled_channel_is_placed_under_the_namespace_end_to_end():
    ctx, stack, chain = _ctx()
    _pooled(stack, 90)
    out = _book(ctx, use_pool=True)
    assert out["from_pool"] is True and out["book"]["channel_id"] == 90
    assert chain.parent[90] == NS_CH                          # the chain's answer, through create_book itself
    order = [c[0] for c in stack.calls]
    assert order.index("parent") < order.index("mint_book_key") < order.index("register_book")
    active = [r for r in stack.inventory.registrations if r["status"] == "active"]
    assert [(r["channel_id"], r["namespace_channel"]) for r in active] == [(90, NS_CH)]


def test_item1_a_book_with_no_namespace_never_takes_a_pooled_channel_that_sits_under_one():
    ctx, stack, chain = _ctx()
    _pooled(stack, 90, parent=3)                              # released from some namespace, still under it
    _pooled(stack, 91)                                        # at the root
    out = _book(ctx, namespace=None, use_pool=True)
    assert out["book"]["channel_id"] == 91 and chain.parent.get(91) is None
    assert {"step": "pool_skip", "channel_id": 90, "reason": "it sits under another namespace on chain"} \
        in out["audit"]


def test_item3_a_failed_move_of_a_pooled_channel_releases_the_claim_and_raises():
    ctx, stack, chain = _ctx()
    _pooled(stack, 90)
    chain.fail_parent_set = True
    with pytest.raises(RuntimeError, match="refused channel_parent_set"):
        _book(ctx, use_pool=True)
    assert chain.writers[90] == set()                         # the writer seat the claim gave it is off again
    assert ("remove_actant", 90, ALICE) in stack.calls
    assert "mint_book_key" not in [c[0] for c in stack.calls]  # no key, no registration
    assert not [r for r in stack.inventory.registrations if r["status"] == "active"]


def test_T17_a_namespace_held_by_two_active_registrations_is_refused():
    ctx, stack, chain = _ctx()
    stack.inventory.namespaces.append({"path": NS_PATH, "channel_id": 8, "status": "active"})
    out = _book(ctx)
    assert out["status"] == "routed" and "not (uniquely)" in out["reason"]
    assert stack.calls == [] and chain.writes == []


def test_T3_livestack_forwards_the_namespace_to_the_stack():
    from custodian_toolbox.livestack import LiveStack
    seen = {}

    class Raw:
        def provision_book(self, configurator, **kw):
            seen.update(kw)
            return 1, "bk", b"k"

    live = LiveStack.__new__(LiveStack)
    live._stack = Raw()
    live.provision_book(CUST, signer=SIGNER, committed_at="t", writers=(), readers=(), purpose="data",
                        namespace_channel=NS_CH, role="volume")
    assert (seen["namespace_channel"], seen["role"]) == (NS_CH, "volume")
    seen.clear()
    live.provision_book(CUST, signer=SIGNER, committed_at="t", writers=(), readers=(), purpose="data")
    assert "namespace_channel" not in seen                    # a stack that predates it is called as before


def test_a_derived_project_id_that_is_not_a_valid_id_is_refused_before_the_recipe(monkeypatch):
    calls = _record_recipe(monkeypatch)
    ctx, stack, chain = _project_ctx()
    stack.inventory.namespaces = [{"path": "/1a", "channel_id": NS_CH, "status": "active"}]
    out = governance.create_project(ctx, requester=ALICE, configurator=CUST, display="Films",
                                    namespace="/1a", keyring_path="/k.json")
    assert out["status"] == "routed" and "'1a-films'" in out["reason"] and "nothing was made" in out["reason"]
    assert calls == [] and chain.writes == []


# -- a namespace made by create_namespace has no custodian seat: seat it for the write only -------------------------

def _strict_ctx(*, admin_only=True):
    """The namespace as `create_namespace` leaves it: the chain takes a write to its own book only from an actant,
    and the only actant is the admin who asked for it (not the custodian)."""
    ctx, stack, chain = _ctx()
    chain.strict_ns = True
    chain.sealed, chain.fail_remove = set(), False
    chain.writers = {NS_CH: {ALICE}} if admin_only else {NS_CH: {ALICE, CUST}}
    return ctx, stack, chain


def _seat_calls(stack):
    return [c for c in stack.calls if c[0] in ("add_actant", "remove_actant") and c[1] == NS_CH]


def test_create_book_in_a_fresh_namespace_seats_the_custodian_only_for_the_write():
    ctx, stack, chain = _strict_ctx()
    out = _book(ctx)
    assert out["namespace_channel"] == NS_CH
    assert _seat_calls(stack) == [("add_actant", NS_CH, CUST), ("remove_actant", NS_CH, CUST)]
    assert chain.writers[NS_CH] == {ALICE}                      # the admin's seat untouched, ours gone
    steps = [a["step"] for a in out["audit"]]
    assert steps.index("seat_custodian") < steps.index("unseat_custodian")          # both audited
    assert stack.ns_books["bk-ns"].records                                          # and the children/ entry landed


def test_a_custodian_already_seated_on_an_older_namespace_adds_and_removes_nothing():
    ctx, stack, chain = _strict_ctx(admin_only=False)
    out = _book(ctx)
    assert _seat_calls(stack) == []
    assert chain.writers[NS_CH] == {ALICE, CUST}                # left exactly as found
    assert not {"seat_custodian", "unseat_custodian"} & {a["step"] for a in out["audit"]}


def test_the_seat_comes_off_when_the_write_fails_and_the_message_says_the_book_was_made():
    ctx, stack, chain = _strict_ctx()
    ns_book = stack.open_book("bk-ns", NS_CH)
    ns_book.fail = True
    with pytest.raises(RuntimeError) as e:
        _book(ctx)
    assert "the book was made" in str(e.value) and "approving the same request again is safe" in str(e.value)
    assert "the namespace book refused the write" in str(e.value)
    assert _seat_calls(stack) == [("add_actant", NS_CH, CUST), ("remove_actant", NS_CH, CUST)]
    assert chain.writers[NS_CH] == {ALICE}


def test_a_rerun_after_the_failed_write_adopts_the_registered_book_and_ends_unseated():
    ctx, stack, chain = _strict_ctx()
    ns_book = stack.open_book("bk-ns", NS_CH)
    ns_book.fail = True
    with pytest.raises(RuntimeError):
        _book(ctx)
    ns_book.fail = False
    made = len([c for c in stack.calls if c[0] == "create_book_under"])
    out = _book(ctx)
    assert len([c for c in stack.calls if c[0] == "create_book_under"]) == made          # no second channel
    assert out["status"] in ("in_progress", "delivered")
    assert chain.writers[NS_CH] == {ALICE}
    assert any(c[0] == "register_book" for c in stack.calls)


def test_a_seat_that_will_not_come_off_after_a_good_write_fails_loudly():
    ctx, stack, chain = _strict_ctx()
    chain.fail_remove = True
    with pytest.raises(RuntimeError) as e:
        _book(ctx)
    assert "STILL seated" in str(e.value) and f"ch{NS_CH}" in str(e.value) and CUST in str(e.value)
    assert "safe" not in str(e.value) and isinstance(e.value, governance.NamespaceSeatLeft)   # review B2


def test_an_add_actant_that_landed_but_raised_is_still_unseated(monkeypatch):
    ctx, stack, chain = _strict_ctx()
    real = chain.add_actant

    def landed_then_raised(ch, a, *, signer):
        real(ch, a, signer=signer)
        raise RuntimeError("timeout after inclusion")
    monkeypatch.setattr(chain, "add_actant", landed_then_raised)
    with pytest.raises(RuntimeError):
        _book(ctx)
    assert chain.writers[NS_CH] == {ALICE}                                                   # review B1b


def test_a_kill_signal_mid_write_still_takes_the_seat_off():
    ctx, stack, chain = _strict_ctx()

    class Boom(BaseException):
        pass
    book = stack.open_book("bk-ns", NS_CH)
    real = book.file_record

    def die(*a, **k):
        raise Boom()
    book.file_record = die
    with pytest.raises(Boom):
        _book(ctx)
    assert chain.writers[NS_CH] == {ALICE}                                                   # review B1a
    book.file_record = real


def test_an_already_held_seat_is_said_in_the_audit_as_not_ours():
    ctx, stack, chain = _strict_ctx(admin_only=False)
    out = _book(ctx)
    assert any(a["step"] == "custodian_already_seated" for a in out["audit"])


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch):
    monkeypatch.setattr(governance, "_SEAT_RECHECK_S", (0.0, 0.0))


def _sealed_ctx(*, asked_by=CUST, **kw):              # both consoles' "new namespace" act files the custodian
    ctx, stack, chain = _strict_ctx(**kw)
    chain.sealed = {NS_CH}
    stack.inventory.namespaces = [{**n, "origin_requester": asked_by} for n in stack.inventory.namespaces]
    return ctx, stack, chain


def _made(stack):
    return [c for c in stack.calls if c[0] == "create_book_under"]


def test_a_sealed_namespace_is_refused_before_any_book_is_made():
    ctx, stack, chain = _sealed_ctx()
    out = _book(ctx)
    assert out["status"] == "routed" and "sealed" in out["reason"] and "no book was made" in out["reason"]
    assert _made(stack) == [] and stack.inventory.registrations == [] and chain.writes == []
    assert _seat_calls(stack) == [] and chain.writers[NS_CH] == {ALICE}


def test_a_persons_approval_seats_the_custodian_on_a_sealed_namespace_for_the_write_only():
    ctx, stack, chain = _sealed_ctx()
    out = _book(ctx, sealed_namespace_ok=True)
    assert out["namespace_channel"] == NS_CH and stack.ns_books["bk-ns"].records
    assert _seat_calls(stack) == [("add_actant", NS_CH, CUST), ("remove_actant", NS_CH, CUST)]
    assert chain.writers[NS_CH] == {ALICE} and chain.sealed == {NS_CH}
    seat = next(a for a in out["audit"] if a["step"] == "seat_custodian")
    assert seat["sealed"] is True and seat["temporary"] is True and "approval" in seat["by"]
    assert any(a["step"] == "unseat_custodian" for a in out["audit"])
    assert f"sealed namespace ch{NS_CH}" in out["reason"] and "gone again" in out["reason"]     # said to the person


class _Killed(BaseException):
    pass


@pytest.mark.parametrize("how", [RuntimeError, _Killed])
def test_the_seat_on_a_sealed_namespace_comes_off_when_the_write_fails_or_is_interrupted(how):
    ctx, stack, chain = _sealed_ctx()

    def die(*a, **k):
        raise how("stopped")
    stack.open_book("bk-ns", NS_CH).file_record = die
    with pytest.raises(how):
        _book(ctx, sealed_namespace_ok=True)
    assert _seat_calls(stack) == [("add_actant", NS_CH, CUST), ("remove_actant", NS_CH, CUST)]
    assert chain.writers[NS_CH] == {ALICE}


def test_a_seat_that_will_not_come_off_a_sealed_namespace_fails_loudly():
    ctx, stack, chain = _sealed_ctx()
    chain.fail_remove = True
    with pytest.raises(governance.NamespaceSeatLeft) as e:
        _book(ctx, sealed_namespace_ok=True)
    assert "STILL seated" in str(e.value)
    # the seat that stayed is NOT permission: nothing unapproved may write there, this request or another
    with pytest.raises(RuntimeError, match="human decision"):
        _book(ctx)
    other = _book(ctx, request_uuid="req-2")
    assert other["status"] == "routed" and "human decision" in other["reason"] and len(_made(stack)) == 1
    # and the next approved run uses it and takes it away
    chain.fail_remove = False
    out = _book(ctx, sealed_namespace_ok=True)
    assert out["status"] in ("in_progress", "delivered") and chain.writers[NS_CH] == {ALICE}
    assert any(a["step"] == "custodian_seat_left_behind" for a in out["audit"])
    assert "gone again" in out["reason"]


def _note(status="open", address=CUST):
    from physical.temporary_seat import build_temporary_seat
    return build_temporary_seat(NS_CH, address, status, at="2026-12-22T00:00:00Z")


@pytest.mark.parametrize("asked_by", [ALICE, CUST, None])
def test_a_seat_left_by_a_run_that_was_killed_is_removed_by_the_next_approved_run(asked_by):
    ctx, stack, chain = _sealed_ctx(asked_by=asked_by)
    chain.writers = {NS_CH: {ALICE, CUST}}
    stack.inventory.file_temporary_seats([_note()])
    out = _book(ctx, sealed_namespace_ok=True)
    assert _seat_calls(stack) == [("remove_actant", NS_CH, CUST)] and chain.writers[NS_CH] == {ALICE}
    assert stack.ns_books["bk-ns"].records and "gone again" in out["reason"]
    assert stack.inventory.list_temporary_seats(NS_CH) == []


@pytest.mark.parametrize("asked_by", [ALICE, CUST, None])
@pytest.mark.parametrize("note", [None, _note("closed"), _note(address="5OldKey")])
def test_a_seat_with_no_open_note_of_ours_is_left_and_said(asked_by, note):
    ctx, stack, chain = _sealed_ctx(asked_by=asked_by)
    chain.writers = {NS_CH: {ALICE, CUST}}
    if note:
        stack.inventory.file_temporary_seats([note])
    out = _book(ctx, sealed_namespace_ok=True)
    assert _seat_calls(stack) == [] and chain.writers[NS_CH] == {ALICE, CUST}
    assert "HOLDS A SEAT" in out["reason"] and "HOLDS A SEAT" in out["sealed_seat"]


def test_a_seat_the_custodians_old_key_left_is_reported_and_its_note_kept():
    ctx, stack, chain = _sealed_ctx()
    chain.writers = {NS_CH: {ALICE, "5OldKey"}}
    stack.inventory.file_temporary_seats([_note(address="5OldKey")])
    out = _book(ctx, sealed_namespace_ok=True)
    assert "ANOTHER KEY (5OldKey) STILL HOLDS A SEAT" in out["reason"] and "gone again" in out["reason"]
    assert [n["address"] for n in stack.inventory.list_temporary_seats(NS_CH)] == ["5OldKey"]


def test_a_noted_seat_comes_off_even_after_the_namespace_was_unsealed():
    ctx, stack, chain = _sealed_ctx()
    chain.sealed.discard(NS_CH)
    chain.writers = {NS_CH: {ALICE, CUST}}
    stack.inventory.file_temporary_seats([_note()])
    assert "gone again" in _book(ctx)["reason"] and chain.writers[NS_CH] == {ALICE}


def test_a_note_that_cannot_be_closed_is_said(monkeypatch):
    ctx, stack, chain = _sealed_ctx()
    real = stack.inventory.file_temporary_seats

    def only_open(recs, **k):
        if recs[0]["status"] == "closed":
            raise RuntimeError("declined")
        return real(recs, **k)
    stack.inventory.file_temporary_seats = only_open
    out = _book(ctx, sealed_namespace_ok=True)
    assert "could not be closed" in out["sealed_seat"] and chain.writers[NS_CH] == {ALICE}


def test_a_note_that_cannot_be_closed_is_said_where_nothing_is_sealed():
    ctx, stack, chain = _strict_ctx()
    real = stack.inventory.file_temporary_seats

    def only_open(recs, **k):
        if recs[0]["status"] == "closed":
            raise RuntimeError("declined")
        return real(recs, **k)
    stack.inventory.file_temporary_seats = only_open
    out = _book(ctx)
    assert "could not be closed" in out["reason"] and "the next write in it" in out["reason"]
    assert "sealed" not in out["reason"] and chain.writers[NS_CH] == {ALICE}


def test_a_namespace_under_a_sealed_one_is_sealed_too(monkeypatch):
    ctx, stack, chain = _sealed_ctx()
    chain.sealed = {77}
    monkeypatch.setattr(chain, "namespace_ancestors", lambda ch, limit=8: [77] if ch == NS_CH else [])
    out = _book(ctx)
    assert out["status"] == "routed" and "under sealed namespace ch77" in out["reason"] and _seat_calls(stack) == []
    assert "gone again" in _book(ctx, sealed_namespace_ok=True)["reason"]


def test_the_note_is_open_before_the_seat_is_asked_for_and_a_note_that_cannot_be_filed_seats_nobody(monkeypatch):
    ctx, stack, chain = _sealed_ctx()
    real, seen = chain.add_actant, []

    def add(ch, a, *, signer):
        if ch == NS_CH:
            seen.append([n["status"] for n in stack.inventory.list_temporary_seats(NS_CH)])
        return real(ch, a, signer=signer)
    monkeypatch.setattr(chain, "add_actant", add)
    _book(ctx, sealed_namespace_ok=True)
    assert seen == [["open"]] and stack.inventory.list_temporary_seats(NS_CH) == []

    ctx, stack, chain = _sealed_ctx()

    def cannot(recs, **_):
        raise RuntimeError("the ledger is unreadable")
    stack.inventory.file_temporary_seats = cannot
    with pytest.raises(RuntimeError, match="unreadable"):
        _book(ctx, sealed_namespace_ok=True)
    assert _seat_calls(stack) == [] and chain.writers[NS_CH] == {ALICE}


def test_a_removal_that_failed_because_the_seat_was_already_gone_is_not_a_seat_left(monkeypatch):
    ctx, stack, chain = _sealed_ctx()

    def beaten(ch, a, *, signer):
        chain.writers[ch].discard(a)                         # another run took it away first
        raise RuntimeError("NodeDoesNotExistInChannelActantSet")
    monkeypatch.setattr(chain, "remove_actant", beaten)
    out = _book(ctx, sealed_namespace_ok=True)
    assert out["status"] in ("in_progress", "delivered") and chain.writers[NS_CH] == {ALICE}


def test_an_interrupt_while_waiting_for_a_lost_answer_still_says_the_seat_may_land(monkeypatch):
    ctx, stack, chain = _sealed_ctx()
    real = chain.add_actant

    def lost(ch, a, *, signer):
        if ch != NS_CH:
            return real(ch, a, signer=signer)
        raise TimeoutError("no answer")

    def stop(_s):
        raise KeyboardInterrupt()
    monkeypatch.setattr(chain, "add_actant", lost)
    monkeypatch.setattr(governance, "_sleep", stop)
    with pytest.raises(governance.NamespaceSeatLeft, match="may still land"):
        _book(ctx, sealed_namespace_ok=True)
    assert len(stack.inventory.list_temporary_seats(NS_CH)) == 1          # the next approved run knows whose it is


def _refusals():
    from custodian_toolbox.signing import SigningError
    from mnem_core.mnembook.client import ApprovalDenied, ChainError, ExtrinsicNotSent, ExtrinsicSentUnread, SeatRefused
    return SigningError, ApprovalDenied, ChainError, ExtrinsicNotSent, SeatRefused, ExtrinsicSentUnread


def test_only_a_real_refusal_is_an_answer():
    *refused, unread = _refusals()
    assert not any(governance._may_still_land(k.__new__(k)) for k in refused) and not governance._may_still_land(None)
    assert governance._may_still_land(unread.__new__(unread)) and governance._may_still_land(TimeoutError())


def test_a_seat_that_lands_after_its_answer_was_lost_is_found_and_removed(monkeypatch):
    ctx, stack, chain = _sealed_ctx()
    real, looks = chain.add_actant, []

    def lost(ch, a, *, signer):
        if ch != NS_CH:
            return real(ch, a, signer=signer)               # the book's own seat is not the one under test
        raise TimeoutError("no answer")

    def lands_late(_s):
        looks.append(1)
        if len(looks) == 2:
            real(NS_CH, CUST, signer=SIGNER)
    monkeypatch.setattr(chain, "add_actant", lost)
    monkeypatch.setattr(governance, "_sleep", lands_late)
    with pytest.raises(RuntimeError) as e:
        _book(ctx, sealed_namespace_ok=True)
    assert not isinstance(e.value, governance.NamespaceSeatLeft) and chain.writers[NS_CH] == {ALICE}


def test_a_seat_whose_answer_was_lost_and_never_showed_is_never_called_safe(monkeypatch):
    ctx, stack, chain = _sealed_ctx()
    real = chain.add_actant

    def lost(ch, a, *, signer):
        if ch != NS_CH:
            return real(ch, a, signer=signer)
        raise TimeoutError("no answer")
    monkeypatch.setattr(chain, "add_actant", lost)
    with pytest.raises(governance.NamespaceSeatLeft, match="may still land"):
        _book(ctx, sealed_namespace_ok=True)


def test_a_seat_the_chain_refused_is_an_answer_and_waits_for_nothing(monkeypatch):
    ctx, stack, chain = _sealed_ctx()

    class ChainError(Exception):
        pass

    real = chain.add_actant

    def refused(ch, a, *, signer):
        if ch != NS_CH:
            return real(ch, a, signer=signer)
        raise ChainError("BadOrigin")
    monkeypatch.setattr(chain, "add_actant", refused)
    monkeypatch.setattr(governance, "_sleep", lambda s: pytest.fail("waited for a seat the chain refused"))
    with pytest.raises(RuntimeError, match="BadOrigin") as e:
        _book(ctx, sealed_namespace_ok=True)
    assert not isinstance(e.value, governance.NamespaceSeatLeft)


def test_a_book_left_half_made_in_a_sealed_namespace_is_adopted_and_finished_by_an_approval():
    """Seen live 2026-12-22: the book was made and registered, then the sealed namespace refused its listing."""
    ctx, stack, chain = _sealed_ctx()
    ns_book = stack.open_book("bk-ns", NS_CH)
    ns_book.fail = True
    with pytest.raises(RuntimeError):
        _book(ctx, sealed_namespace_ok=True)
    ns_book.fail = False
    with pytest.raises(RuntimeError, match="sealed"):           # without the approval the re-drive changes nothing
        _book(ctx)
    before = _seat_calls(stack)
    delivered = []
    ns = next(n for n in stack.inventory.list_namespace_registrations() if int(n["channel_id"]) == NS_CH)
    ns["path"] = "/renamed"                                     # the ledger's word for where it is, never the ask's
    out = _book(ctx, sealed_namespace_ok=True, deliver=lambda bk, who: delivered.append((bk, who)) or True)
    assert len(_made(stack)) == 1 and ns_book.records
    assert out["status"] == "delivered" and delivered == [(out["book"]["book_uuid"], ALICE)]
    assert (out["namespace"], out["namespace_channel"]) == ("/renamed", NS_CH)      # a re-drive's reply says where it is
    assert out["role"] and "project" in out
    assert _seat_calls(stack)[len(before):] == [("add_actant", NS_CH, CUST), ("remove_actant", NS_CH, CUST)]
    assert chain.writers[NS_CH] == {ALICE}


@pytest.mark.parametrize("kw, why", [({"own_namespace_only": True}, "standing rule"),
                                     ({"request_uuid": None}, "no request_uuid")])
def test_the_approval_cannot_ride_a_standing_rule_or_name_no_request(kw, why):
    ctx, stack, chain = _sealed_ctx()
    out = _book(ctx, sealed_namespace_ok=True, **kw)
    assert out["status"] == "routed" and why in out["reason"]
    assert _made(stack) == [] and _seat_calls(stack) == []


@pytest.mark.parametrize("value", ["true", 1, None, "false"])
def test_only_a_plain_true_is_an_approval(value):
    ctx, stack, chain = _sealed_ctx()
    with pytest.raises(ValueError):
        _book(ctx, sealed_namespace_ok=value)
    assert _made(stack) == [] and _seat_calls(stack) == []


def test_a_sealed_namespace_this_hand_does_not_configure_is_refused_even_with_the_approval(monkeypatch):
    ctx, stack, chain = _sealed_ctx()
    monkeypatch.setattr(chain, "channel_configurator", lambda ch: "5Someone")
    out = _book(ctx, sealed_namespace_ok=True)
    assert out["status"] == "routed" and "only its configurator" in out["reason"]
    assert _made(stack) == [] and _seat_calls(stack) == []


@pytest.mark.parametrize("approved", [False, True])
def test_a_seal_that_cannot_be_read_makes_no_book(monkeypatch, approved):
    ctx, stack, chain = _sealed_ctx()

    def unreadable(ch):
        raise RuntimeError("rpc is down")
    monkeypatch.setattr(chain, "is_sealed", unreadable)
    with pytest.raises(RuntimeError, match="rpc is down"):
        _book(ctx, sealed_namespace_ok=approved)
    assert _made(stack) == [] and _seat_calls(stack) == []


def test_a_seat_on_a_sealed_namespace_is_not_an_approval():
    ctx, stack, chain = _sealed_ctx(admin_only=False)
    for kw in ({}, {"own_namespace_only": True, "requester_directory": lambda who: ("active", [])}):
        out = _book(ctx, **kw)
        assert out["status"] == "routed" and _made(stack) == [] and _seat_calls(stack) == []


def test_a_namespace_this_hand_does_not_configure_is_refused_with_nothing_seated(monkeypatch):
    ctx, stack, chain = _strict_ctx()
    monkeypatch.setattr(chain, "channel_configurator", lambda ch: "5Someone")
    out = _book(ctx)
    assert out["status"] == "routed" and "only its configurator" in out["reason"] and _made(stack) == []
    assert _seat_calls(stack) == []
