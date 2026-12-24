"""P1 — the channel pool (docs/namespaces-and-channel-pool-plan.md §7, option (a), the operator 2026-12-03).

A channel enters the pool only if the chain says it never held anything; reuse keeps its book uuid, clears
every seat, mints a fresh key, and retires the old ledger copy only after the new one lands."""
from __future__ import annotations

import custodian_toolbox.registry  # noqa: F401 — import registers the @tool side effects
import pytest

from custodian_toolbox import ToolContext
from custodian_toolbox.registry import TOOLS
from custodian_toolbox.tools import governance, reads
from physical.inventory import PrincipalBook

SIGNER = object()
CUST = "5Cust"


class FakeChainClient:
    """The slice of MnembookClient the pool uses, with the pallet's facts: seats per channel, and whether
    each channel ever held anything (root, root history, arikuris)."""

    def __init__(self):
        self.actants = {}
        self.listeners = {}
        self.configurator = {}            # channel -> configurator; absent = this custodian (SIGNER)
        self.used = set()
        self.unreadable = set()
        self.removed = []
        self.anchor_when_writers_seated = set()   # channels a still-seated writer anchors into, if allowed

    def _gate(self, cid, signer):
        # the pallet: seat changes are signed by the channel's configurator
        if self.configurator.get(cid, SIGNER) is not signer:
            raise RuntimeError("CallForbidden")

    def channel_configurator(self, cid):
        return self.configurator.get(cid, SIGNER)

    def add_actant(self, cid, a, *, signer):
        self._gate(cid, signer)
        self.actants.setdefault(cid, set()).add(a)

    def channel_actants(self, cid):
        return sorted(self.actants.get(cid, set()))

    def channel_listeners(self, cid):
        return sorted(self.listeners.get(cid, set()))

    def remove_actant(self, cid, a, *, signer):
        self._gate(cid, signer)
        self.actants[cid].discard(a)
        self.removed.append(("actant", cid, a))

    def remove_listener(self, cid, l, *, signer):
        self._gate(cid, signer)
        self.listeners[cid].discard(l)
        self.removed.append(("listener", cid, l))

    def is_never_anchored(self, cid):
        if cid in self.unreadable:
            raise ConnectionError("socket closed")
        # a writer still seated at the moment of the check gets to anchor first (the ordering rule's window)
        if cid in self.anchor_when_writers_seated and self.actants.get(cid):
            self.used.add(cid)
        return cid not in self.used


class FakeLedger:
    """Grouped registrations keyed (project, book) like the real grouped layout, read back through the REAL
    dedupe (`PrincipalBook._dedup_book_registrations`), so 'the active copy wins' is the production rule."""

    def __init__(self, regs, projects=()):
        self.grouped = {(r.get("project_id"), r["book_uuid"]): dict(r) for r in regs}
        self._projects = list(projects)

    def list_projects(self):
        return list(self._projects)

    def list_app_roles(self, *, app_id=None, operator=None, subtree="active"):  # noqa: ARG002
        return []

    def file_book_registration(self, reg, *, signer, committed_at, anchor=True):  # noqa: ARG002
        self.grouped[(reg["project_id"], reg["book_uuid"])] = dict(reg)
        return ("kuri", "/book_registrations/x.yobj")

    def list_book_registrations(self, project_uuid=None):  # noqa: ARG002
        return PrincipalBook._dedup_book_registrations(list(self.grouped.values()), [])


class FakeStack:
    def __init__(self, ledger, client):
        self.inventory = ledger
        self.mnembook = client
        self.keyring = self
        self.calls = []
        self.triage = []
        self._next = (50, "bk-fresh")

    def conversation_book(self, book_uuid, channel):  # noqa: ARG002
        return self.inventory

    def create_book(self, configurator, *, signer):
        self.calls.append(("create_book", configurator))
        return self._next

    def mint_book_key(self, bk):
        self.calls.append(("mint_book_key", bk))
        return b"\x01" * 32

    def save(self, path, *, merge=False):
        self.calls.append(("keyring.save", path))

    def has(self, bk):  # noqa: ARG002
        return False

    def grant_on_book(self, cid, addr, *, tier, content_signer, sudo_signer, addr_signer):  # noqa: ARG002
        self.calls.append(("grant_on_book", cid, addr))

    def register_book(self, bk, cid, app_id, *, signer, committed_at, purpose, inventory,
                      origin_request=None, origin_requester=None):  # noqa: ARG002
        self.calls.append(("register_book", bk, cid, app_id))
        inventory.grouped[(app_id, bk)] = {"book_uuid": bk, "channel_id": cid, "project_id": app_id,
                                            "purpose": purpose, "status": "active"}
        return ("kuri:reg", "/r.yobj")

    def _grant_triage(self, cid, *, signer, configurator):  # noqa: ARG002
        self.triage.append(cid)


class _Live:
    def __init__(self, raw):
        self.raw = raw


def _reg(cid, project="old-proj", status="active", role=None):
    r = {"book_uuid": f"bk-{cid}", "channel_id": cid, "project_id": project, "purpose": "data",
         "status": status}
    if role:
        r["role"] = role
    return r


def _ctx(regs, client=None, projects=({"project_id": "new-proj", "status": "active", "owner": "5Joiner"},)):
    client = client or FakeChainClient()
    stack = FakeStack(FakeLedger(regs, projects), client)
    return ToolContext(stack=_Live(stack), signer=SIGNER), stack, client


COORDS = {"inventory_book_uuid": "inv-book", "inventory_channel": 3}


def test_the_tools_are_registered():
    assert "release_channel" in TOOLS and "list_pool" in TOOLS


def test_release_refuses_a_channel_that_held_anything_and_restores_it():
    ctx, stack, client = _ctx([_reg(13)])
    client.used.add(13)
    client.actants[13] = {"5Someone"}
    out = governance.release_channel(ctx, channel_id=13, **COORDS)
    assert out["status"] == "routed" and "retired, never pooled" in out["reason"]
    assert client.channel_actants(13) == ["5Someone"]       # the writer taken off for the check is back
    assert stack.inventory.list_book_registrations()[0]["status"] == "active"


def test_release_refuses_unregistered_namespaces_bad_ids_and_an_unreadable_chain():
    ctx, stack, client = _ctx([_reg(13), _reg(20, role="namespace"), _reg(21)])
    assert "no active registration" in governance.release_channel(ctx, channel_id=99, **COORDS)["reason"]
    assert "namespace" in governance.release_channel(ctx, channel_id=20, **COORDS)["reason"]
    assert "positive integer" in governance.release_channel(ctx, channel_id=True, **COORDS)["reason"]
    assert "positive integer" in governance.release_channel(ctx, channel_id="x", **COORDS)["reason"]
    client.unreadable.add(21)
    client.actants[21] = {"5Writer"}
    out = governance.release_channel(ctx, channel_id=21, **COORDS)
    assert "socket closed" in out["reason"] and client.channel_actants(21) == ["5Writer"]


def test_release_clears_every_seat_and_files_the_copy_pooled():
    ctx, stack, client = _ctx([_reg(13)])
    client.actants[13] = {"5Artist", CUST}
    client.listeners[13] = {"5Triage", "5Reader"}
    out = governance.release_channel(ctx, channel_id=13, **COORDS)
    assert out["status"] == "done" and out["book_uuid"] == "bk-13"
    assert sorted(out["seats_cleared"]["actants"]) == ["5Artist", CUST]
    assert client.channel_actants(13) == [] and client.channel_listeners(13) == []
    pool = reads.list_pool(ctx, **COORDS)["books"]
    assert pool == [{"book_uuid": "bk-13", "channel_id": 13, "purpose": "data", "from_project": "old-proj"}]


def test_create_book_takes_the_pool_first_keeps_the_uuid_rekeys_and_retires_the_old_copy():
    ctx, stack, client = _ctx([_reg(19, status="pooled"), _reg(13, status="pooled")])
    client.listeners[13] = {"5Lingering"}                    # anything seated since is cleared again
    out = governance.create_book(ctx, requester="5Joiner", owning_project="new-proj", configurator=CUST,
                                 purpose="notes", committed_at="2026-12-03T00:00:00Z", use_pool=True,
                                 **COORDS)
    assert out["book"] == {"channel_id": 13, "book_uuid": "bk-13"} and out["from_pool"] is True
    assert ("create_book", CUST) not in stack.calls          # no new channel
    assert ("mint_book_key", "bk-13") in stack.calls         # a FRESH key under the kept uuid
    assert client.channel_listeners(13) == [] and stack.triage == [13]
    # claimed by the new writer, and by the custodian that made the channel (it is an actant on every book it
    # creates, or the index never serves the book) — nobody else
    assert client.channel_actants(13) == [CUST, "5Joiner"]
    regs = {(r["project_id"], r["book_uuid"]): r["status"] for r in stack.inventory.grouped.values()}
    assert regs[("new-proj", "bk-13")] == "active" and regs[("old-proj", "bk-13")] == "retired"
    listed = {r["book_uuid"]: r for r in stack.inventory.list_book_registrations()}
    assert listed["bk-13"]["project_id"] == "new-proj"       # the active copy wins the dedupe
    assert [b["channel_id"] for b in reads.list_pool(ctx, **COORDS)["books"]] == [19]
    order = [c[0] for c in stack.calls]
    assert order.index("mint_book_key") < order.index("register_book")


@pytest.mark.parametrize("autosave", [False, True])              # the tool saves, or the stack does at the mint
def test_a_pooled_channel_whose_old_key_is_on_file_fails_cleanly(tmp_path, autosave):
    """Refused before a key is minted. The claim comes off and this process can still make the next book."""
    from content.keyring import KeyRing
    path = str(tmp_path / "dep-keyring.json")
    KeyRing({"bk-13": b"\x05" * 32}).save(path)
    ctx, stack, client = _ctx([_reg(13, status="pooled")])
    ring = stack.keyring = KeyRing({"bk-1": b"\x01" * 32})        # loaded before bk-13's key was saved

    def mint(bk):
        ring.set(bk, b"\x07" * 32)
        if autosave:
            ring.save(path, merge=True)
    stack.mint_book_key = mint
    if autosave:
        stack.keyring_paths = (path,)
    ask = dict(requester="5Joiner", owning_project="new-proj", configurator=CUST,
               keyring_path=None if autosave else path, **COORDS)
    with pytest.raises(ValueError, match="already holds a key for the pooled book"):
        governance.create_book(ctx, use_pool=True, **ask)
    assert client.channel_actants(13) == [] and KeyRing.load(path).key_for("bk-13") == b"\x05" * 32
    assert [b["channel_id"] for b in reads.list_pool(ctx, **COORDS)["books"]] == [13]
    out = governance.create_book(ctx, **ask)
    assert out["book"]["channel_id"] == 50
    assert KeyRing.load(path).book_uuids() == ["bk-1", "bk-13", "bk-fresh"]


def test_a_pooled_channel_anchored_since_is_skipped_never_reused():
    ctx, stack, client = _ctx([_reg(13, status="pooled"), _reg(14, status="pooled")])
    client.used.add(13)
    out = governance.create_book(ctx, requester="5Joiner", owning_project="new-proj", configurator=CUST,
                                 use_pool=True, **COORDS)
    assert out["book"]["channel_id"] == 14
    assert any(a.get("step") == "pool_skip" and a.get("channel_id") == 13 for a in out["audit"])


def test_pool_reuse_is_off_unless_the_caller_opts_in():
    ctx, stack, client = _ctx([_reg(13, status="pooled")])
    out = governance.create_book(ctx, requester="5Joiner", owning_project="new-proj", configurator=CUST,
                                 **COORDS)
    assert out["book"]["channel_id"] == 50 and out["from_pool"] is False
    assert [b["channel_id"] for b in reads.list_pool(ctx, **COORDS)["books"]] == [13]


def test_a_refused_gate_leaves_the_pool_untouched():
    ctx, stack, client = _ctx([_reg(13, status="pooled")])
    out = governance.create_book(ctx, requester="5Stranger", owning_project="new-proj", configurator=CUST,
                                 use_pool=True, **COORDS)
    assert out["status"] == "routed" and client.removed == [] and client.channel_actants(13) == []


def test_a_channel_another_fulfilment_is_claiming_is_skipped():
    ctx, stack, client = _ctx([_reg(13, status="pooled"), _reg(14, status="pooled")])
    client.actants[13] = {"5OtherRequester"}                # a claim in flight on ch13
    out = governance.create_book(ctx, requester="5Joiner", owning_project="new-proj", configurator=CUST,
                                 use_pool=True, **COORDS)
    assert out["book"]["channel_id"] == 14
    assert client.channel_actants(13) == ["5OtherRequester"]   # never cleared away from under them


def test_losing_a_race_backs_off_and_takes_the_next_channel():
    ctx, stack, client = _ctx([_reg(13, status="pooled"), _reg(14, status="pooled")])
    real_add = client.add_actant

    def racing_add(cid, a, *, signer):
        real_add(cid, a, signer=signer)
        if cid == 13:
            client.actants[13].add("5RacingRequester")      # the other fulfilment seated itself too
    client.add_actant = racing_add
    out = governance.create_book(ctx, requester="5Joiner", owning_project="new-proj", configurator=CUST,
                                 use_pool=True, **COORDS)
    assert out["book"]["channel_id"] == 14
    assert "5Joiner" not in client.channel_actants(13)      # backed off: our seat taken off again


def test_a_pooled_channel_this_custodian_does_not_configure_never_wedges_create_book():
    ctx, stack, client = _ctx([_reg(13, status="pooled")])
    client.configurator[13] = "5SomeoneElse"
    out = governance.create_book(ctx, requester="5Joiner", owning_project="new-proj", configurator=CUST,
                                 use_pool=True, **COORDS)
    assert out["book"]["channel_id"] == 50                   # skipped and reported, a new channel made
    assert any(a.get("step") == "pool_skip" and a.get("channel_id") == 13 for a in out["audit"])


def test_release_takes_writers_off_before_checking_and_puts_them_back_if_content_landed():
    ctx, stack, client = _ctx([_reg(13)])
    client.actants[13] = {"5Artist"}
    client.anchor_when_writers_seated.add(13)              # checked FIRST, the artist would anchor in the window
    out = governance.release_channel(ctx, channel_id=13, **COORDS)
    assert out["status"] == "done" and 13 not in client.used   # writers were off before the check


def test_release_refuses_with_nothing_changed_for_a_legacy_record_or_another_configurator():
    legacy = {"book_uuid": "bk-13", "channel_id": 13, "app_id": "", "purpose": "", "status": "active"}
    ctx, stack, client = _ctx([legacy])
    client.actants[13] = {"5Artist"}
    out = governance.release_channel(ctx, channel_id=13, **COORDS)
    assert out["status"] == "routed" and client.removed == []
    ctx, stack, client = _ctx([_reg(14)])
    client.configurator[14] = "5SomeoneElse"
    client.actants[14] = {"5Artist"}
    out = governance.release_channel(ctx, channel_id=14, **COORDS)
    assert "not configured by this custodian" in out["reason"] and client.removed == []


def test_release_puts_the_writers_back_when_the_channel_held_content():
    ctx, stack, client = _ctx([_reg(13)])
    client.actants[13] = {"5Artist"}
    client.used.add(13)
    out = governance.release_channel(ctx, channel_id=13, **COORDS)
    assert out["status"] == "routed" and client.channel_actants(13) == ["5Artist"]


def test_a_registered_namespace_is_never_pooled_even_without_the_role():
    ctx, stack, client = _ctx([_reg(20)])
    stack.inventory.list_namespace_registrations = lambda include_retired=False: [{"channel_id": 20}]
    out = governance.release_channel(ctx, channel_id=20, **COORDS)
    assert "namespace" in out["reason"]


def test_an_empty_pool_creates_a_new_channel_as_before():
    ctx, stack, client = _ctx([_reg(13)])
    out = governance.create_book(ctx, requester="5Joiner", owning_project="new-proj", configurator=CUST,
                                 **COORDS)
    assert out["book"] == {"channel_id": 50, "book_uuid": "bk-fresh"} and out["from_pool"] is False
    assert ("create_book", CUST) in stack.calls


def test_a_stray_writer_left_by_a_failed_back_off_is_removed_before_registering():
    ctx, stack, client = _ctx([_reg(13, status="pooled")])
    real_grant = stack.grant_on_book

    def grant_then_stray(cid, addr, **kw):
        real_grant(cid, addr, **kw)
        client.actants.setdefault(cid, set()).add("5LostRacer")     # a racer whose back-off failed
    stack.grant_on_book = grant_then_stray
    out = governance.create_book(ctx, requester="5Joiner", owning_project="new-proj", configurator=CUST,
                                 use_pool=True, **COORDS)
    assert out["book"]["channel_id"] == 13 and client.channel_actants(13) == [CUST, "5Joiner"]
    removed = [a for a in out["audit"] if a.get("step") == "pool_stray_writers_removed"]
    assert removed and removed[0]["removed"] == ["5LostRacer"]        # the racer goes; the custodian stays


def test_a_failed_namespace_read_refuses_the_release_instead_of_failing_open():
    ctx, stack, client = _ctx([_reg(13)])

    def broken(include_retired=False):
        raise ConnectionError("ledger read failed")
    stack.inventory.list_namespace_registrations = broken
    try:
        out = governance.release_channel(ctx, channel_id=13, **COORDS)
    except ConnectionError:
        out = {"status": "raised"}
    assert out["status"] != "done" and client.removed == []
