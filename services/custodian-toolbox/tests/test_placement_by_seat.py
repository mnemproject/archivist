"""A3 by CHAIN SEAT, at the toolbox (O17 R1): `create_book(own_namespace_only=True)`, a standing rule's fulfilment,
places a book when the requester is a PERSON and an ACTANT of the namespace's own channel, read from the chain. A
listener is routed, an agent is never placed by this rule (Q2), and a chain read that fails routes. D13 stays as
the project bridge until projects go (R4). Every refusal comes before any write.

The doubles are NS2a's (`test_namespace_placement`); the namespace channel's actants are set on the chain double."""
from __future__ import annotations

import pytest

import custodian_toolbox.registry  # noqa: F401
from custodian_toolbox import ToolContext
from custodian_toolbox import placement
from custodian_toolbox.tools import governance

from test_namespace_placement import ALICE, CUST, SIGNER, Chain, Ledger, Stack, _Live  # noqa: E402

ORG, ORG_CH, TEAM, TEAM_CH = "/org", 6, "/org/team", 7
BOT = "5Bot"
NOW = "2026-12-07T00:00:00Z"
ACTIVE = lambda _r: ("active", [{"ytype": "/ytypes/actant/", "address": ALICE}])  # noqa: E731 — a listed person


def _setup(*, project_ns=None, owner=ALICE):
    chain = Chain()
    chain.writers = {}
    chain.ns |= {ORG_CH, TEAM_CH}
    chain.parent[TEAM_CH] = ORG_CH
    nss = [{"path": ORG, "channel_id": ORG_CH, "book_uuid": "bk-org", "status": "active"},
           {"path": TEAM, "channel_id": TEAM_CH, "book_uuid": "bk-team", "status": "active",
            "parent_channel": ORG_CH}]
    project = {"project_id": "films", "status": "active", "owner": owner}
    if project_ns is not None:
        project["namespace_channel"] = project_ns
    ledger = Ledger([project], nss)
    stack = Stack(ledger, chain)
    chain.log = stack.calls
    return ToolContext(stack=_Live(stack), signer=SIGNER), stack, chain


def _seat(chain, ch, who):
    chain.writers = {**chain.writers, ch: set(chain.writers.get(ch, set())) | {who}}


def _book(ctx, who=ALICE, **kw):
    args = dict(requester=who, owning_project="films", configurator=CUST, purpose="data", request_uuid="req-1",
                namespace=TEAM, keyring_path="/k.json", own_namespace_only=True, committed_at=NOW,
                requester_directory=ACTIVE)
    args.update(kw)
    return governance.create_book(ctx, **args)


def _nothing_written(stack, chain):
    return stack.calls == [] and chain.writes == []


def _made_in_team(out, chain):
    return out["status"] in ("in_progress", "delivered") and chain.parent[out["book"]["channel_id"]] == TEAM_CH


# ---- the rule ---------------------------------------------------------------------------------------------------

def test_an_actant_of_the_namespace_channel_is_placed():
    ctx, _stack, chain = _setup()
    _seat(chain, TEAM_CH, ALICE)
    assert _made_in_team(_book(ctx), chain)


@pytest.mark.parametrize("standing", ["active", "revoked"])
def test_a_standing_rules_book_with_no_namespace_is_routed_before_anything_is_written(standing):
    """Nothing about the requester is read without a namespace: a project member whose access was revoked would get a
    book. The custodian's own approval (no flag) still makes one."""
    ctx, stack, chain = _setup()
    kw = dict(namespace=None, requester_directory=lambda _r: (standing, [{"ytype": "/ytypes/actant/", "address": ALICE}]))
    out = _book(ctx, **kw)
    assert out["status"] == "routed" and "names none" in out["reason"] and "no book was made" in out["reason"]
    assert _nothing_written(stack, chain)
    assert _book(ctx, **kw, own_namespace_only=False)["status"] in ("in_progress", "delivered")


@pytest.mark.parametrize("first_ns", [TEAM, None], ids=["in-a-namespace", "in-none"])
def test_a_rule_running_a_request_again_gives_no_key_to_a_person_revoked_since(first_ns):
    """The first run made the book and stopped before its key went out; the person's access was revoked; the rule runs
    the same request again. It hands over nothing. The custodian's own approval still finishes it."""
    ctx, _stack, chain = _setup()
    _seat(chain, TEAM_CH, ALICE)
    first = _book(ctx, namespace=first_ns, own_namespace_only=False)
    given, before, wrote = [], list(_stack.calls), list(chain.writes)
    kw = dict(deliver=lambda bk, who: given.append((bk, who)) or True)
    revoked = lambda _r: ("revoked", [{"ytype": "/ytypes/actant/", "address": ALICE}])  # noqa: E731
    out = _book(ctx, requester_directory=revoked, **kw)
    assert out["status"] == "routed" and "hands over no key" in out["reason"] and given == [], out
    assert _stack.calls == before and chain.writes == wrote                     # refused before anything is written
    assert first["book"]["book_uuid"] not in out["reason"]                     # named to the custodian only
    if first_ns:                                                               # still active: the rule finishes it
        out = _book(ctx, **kw)
        assert out["status"] == "delivered" and out["adopted"] is True and out["book"] == first["book"]
    out = _book(ctx, namespace=first_ns, own_namespace_only=False, requester_directory=revoked, **kw)
    assert out["adopted"] is True and out["book"] == first["book"] and given[-1] == (first["book"]["book_uuid"], ALICE)


def test_a_rule_running_a_request_again_gives_no_key_to_someone_no_longer_in_the_project():
    """Placed by the project bridge (the project's own namespace, no seat there). The project is someone else's by the
    re-run: a new request is routed as not a member's, and so is this one. Nothing at all is written first."""
    ctx, stack, chain = _setup(project_ns=TEAM_CH)
    first = _book(ctx)
    assert _made_in_team(first, chain)
    ledger = stack.inventory
    given, kw = [], {}
    kw["deliver"] = lambda bk, who: given.append((bk, who)) or True
    project = next(p for p in ledger.list_projects() if p["project_id"] == "films")
    project["owner"] = "5Someone"
    assert next(p for p in ledger.list_projects() if p["project_id"] == "films")["owner"] == "5Someone"
    before, wrote = list(stack.calls), list(chain.writes)
    out = _book(ctx, **kw)
    assert out["status"] == "routed" and "not a member" in out["reason"] and given == [], out
    assert stack.calls == before and chain.writes == wrote
    project["owner"] = ALICE
    out = _book(ctx, **kw)
    assert out["status"] == "delivered" and out["adopted"] is True and out["book"] == first["book"]


def test_a_stranger_running_a_request_again_cannot_tell_it_was_fulfilled():
    """Whose request it was is settled before the rule's own check, so its sentence never reaches anyone else."""
    ctx, _stack, chain = _setup()
    _seat(chain, TEAM_CH, ALICE)
    _book(ctx)
    revoked = lambda _r: ("revoked", [{"ytype": "/ytypes/actant/", "address": "5Mallory"}])  # noqa: E731
    known, unknown = (_book(ctx, who="5Mallory", request_uuid=u, requester_directory=revoked)
                      for u in ("req-1", "req-never"))
    assert known["status"] == unknown["status"] == "routed" and known["reason"] == unknown["reason"]


def test_a_listener_of_the_namespace_channel_is_routed():
    ctx, stack, chain = _setup()
    chain.channel_listeners = lambda ch: [ALICE] if ch == TEAM_CH else []
    out = _book(ctx)
    assert out["status"] == "routed" and f"not an actant of ch{TEAM_CH}" in out["reason"]
    assert "no book was made" in out["reason"] and _nothing_written(stack, chain)


def test_an_actant_of_the_parent_only_is_routed():
    """Runtime 108 lets an ancestor's actants govern the child, but this rule reads the namespace's OWN channel."""
    ctx, stack, chain = _setup()
    _seat(chain, ORG_CH, ALICE)
    out = _book(ctx)
    assert out["status"] == "routed" and _nothing_written(stack, chain)


def test_an_agent_is_never_placed_even_when_seated_as_an_actant():
    ctx, stack, chain = _setup(owner=BOT)
    _seat(chain, TEAM_CH, BOT)
    recs = [{"ytype": "/ytypes/agent_identity/", "address": BOT, "person": ALICE, "machine": "mac", "agent": "a",
             "responsible": ALICE, "status": "active"}]
    out = _book(ctx, who=BOT, requester_directory=lambda _r: ("active", recs))
    assert out["status"] == "routed" and "plan Q2" in out["reason"] and _nothing_written(stack, chain)


def test_no_directory_at_all_is_the_capped_kind_and_routes():
    """With no directory the requester cannot be shown to be a person: fail-closed, never placed by this rule."""
    ctx, stack, chain = _setup()
    _seat(chain, TEAM_CH, ALICE)
    out = _book(ctx, requester_directory=None, deployment=None)
    assert out["status"] == "routed" and _nothing_written(stack, chain)


def test_a_chain_that_cannot_be_read_routes():
    ctx, stack, chain = _setup(project_ns=TEAM_CH)          # even where D13's bridge would hold

    def boom(_ch):
        raise ConnectionError("rpc down")
    chain.channel_actants = boom
    out = _book(ctx)
    assert out["status"] == "routed" and "could not be read from the chain" in out["reason"]
    assert _nothing_written(stack, chain)


def test_one_key_spelled_as_hex_is_the_same_actant(monkeypatch):
    from content import directory_machine as dm
    ctx, _stack, chain = _setup()
    monkeypatch.setattr(dm, "address_key", lambda a: "k" if a in (ALICE, "0xALICE") else f"raw:{a}")
    _seat(chain, TEAM_CH, "0xALICE")
    assert _made_in_team(_book(ctx), chain)


@pytest.mark.parametrize("standing", ["absent", "revoked", "retired"])
def test_a_requester_not_active_in_the_directory_is_routed(standing):
    ctx, stack, chain = _setup()
    _seat(chain, TEAM_CH, ALICE)
    out = _book(ctx, requester_directory=lambda _r: (standing, None))
    assert out["status"] == "routed" and "not active" in out["reason"] and _nothing_written(stack, chain)


def test_a_directory_that_cannot_be_read_routes():
    ctx, stack, chain = _setup()
    _seat(chain, TEAM_CH, ALICE)

    def boom(_r):
        raise RuntimeError("relay down")
    out = _book(ctx, requester_directory=boom)
    assert out["status"] == "routed" and "identity directory" in out["reason"] and _nothing_written(stack, chain)


def test_an_actant_who_is_not_a_project_member_is_not_placed():
    """The membership gate runs FIRST: an actant of the namespace still needs to be a member of the book's project."""
    ctx, stack, chain = _setup(owner="5Bob")
    _seat(chain, TEAM_CH, ALICE)
    out = _book(ctx)
    assert out["status"] == "routed" and "member" in out["reason"] and _nothing_written(stack, chain)


def test_a_human_approval_does_not_consult_seats():
    ctx, _stack, chain = _setup()
    assert _made_in_team(_book(ctx, own_namespace_only=False), chain)


# ---- D13, the project bridge, until projects go (R4) --------------------------------------------------------------

def test_an_agent_project_member_is_never_placed_by_the_bridge():
    ctx, stack, chain = _setup(project_ns=TEAM_CH, owner=BOT)
    recs = [{"ytype": "/ytypes/agent_identity/", "address": BOT, "person": ALICE, "machine": "mac", "agent": "a",
             "responsible": ALICE, "status": "active"}]
    out = _book(ctx, who=BOT, requester_directory=lambda _r: ("active", recs))
    assert out["status"] == "routed" and "plan Q2" in out["reason"] and _nothing_written(stack, chain)


# ---- the drive exemption on the bridge (decided 2026-12-07; REMOVED BY R4) -------------------------------------

DRIVE = "5DriveSeat"


@pytest.mark.parametrize("where", ["env", "deployment"])
def test_the_configured_drive_identity_is_placed_in_its_projects_own_namespace(monkeypatch, where):
    """The hosted drive space: the drive seat is a project member, listed nowhere in the directory."""
    _directory(monkeypatch, [], {})
    ctx, _stack, chain = _setup(project_ns=TEAM_CH, owner=DRIVE)
    dep = dict(DEP)
    if where == "env":
        monkeypatch.setenv("MNEM_DRIVE_SEAT", DRIVE)
    else:
        monkeypatch.delenv("MNEM_DRIVE_SEAT", raising=False)
        dep["drive_seat"] = DRIVE
    assert _made_in_team(_book(ctx, who=DRIVE, requester_directory=None, deployment=dep), chain)


def test_with_no_directory_the_configured_drive_is_placed_too(monkeypatch):
    monkeypatch.setenv("MNEM_DRIVE_SEAT", DRIVE)
    ctx, _stack, chain = _setup(project_ns=TEAM_CH, owner=DRIVE)
    assert _made_in_team(_book(ctx, who=DRIVE, requester_directory=None, deployment=None), chain)


@pytest.mark.parametrize("who", [BOT, "5OtherService"])
def test_another_agent_or_service_is_still_routed_when_a_drive_is_configured(monkeypatch, who):
    _directory(monkeypatch, [], {})
    monkeypatch.setenv("MNEM_DRIVE_SEAT", DRIVE)
    ctx, stack, chain = _setup(project_ns=TEAM_CH, owner=who)
    out = _book(ctx, who=who, requester_directory=None, deployment=DEP)
    assert out["status"] == "routed" and _nothing_written(stack, chain)


def test_with_no_drive_configured_the_drive_seat_is_routed(monkeypatch):
    monkeypatch.delenv("MNEM_DRIVE_SEAT", raising=False)
    ctx, stack, chain = _setup(project_ns=TEAM_CH, owner=DRIVE)
    out = _book(ctx, who=DRIVE, requester_directory=None, deployment=None)
    assert out["status"] == "routed" and "plan Q2" in out["reason"] and _nothing_written(stack, chain)


def test_two_configurations_naming_different_drives_give_no_exemption(monkeypatch):
    monkeypatch.setenv("MNEM_DRIVE_SEAT", "5AnotherDrive")
    ctx, stack, chain = _setup(project_ns=TEAM_CH, owner=DRIVE)
    out = _book(ctx, who=DRIVE, requester_directory=None, deployment={**DEP, "drive_seat": DRIVE})
    assert out["status"] == "routed" and _nothing_written(stack, chain)


def test_a_failed_chain_read_still_routes_the_configured_drive(monkeypatch):
    monkeypatch.setenv("MNEM_DRIVE_SEAT", DRIVE)
    ctx, stack, chain = _setup(project_ns=TEAM_CH, owner=DRIVE)

    def boom(_ch):
        raise ConnectionError("rpc down")
    chain.channel_actants = boom
    out = _book(ctx, who=DRIVE, requester_directory=None, deployment=None)
    assert out["status"] == "routed" and "could not be read from the chain" in out["reason"]
    assert _nothing_written(stack, chain)


def test_the_drive_outside_its_projects_own_namespace_is_routed(monkeypatch):
    monkeypatch.setenv("MNEM_DRIVE_SEAT", DRIVE)
    ctx, stack, chain = _setup(project_ns=8, owner=DRIVE)
    _seat(chain, TEAM_CH, DRIVE)
    out = _book(ctx, who=DRIVE, requester_directory=None, deployment=None)
    assert out["status"] == "routed" and _nothing_written(stack, chain)


def test_the_projects_own_namespace_is_still_placed_by_the_project_bridge():
    ctx, _stack, chain = _setup(project_ns=TEAM_CH)
    assert _made_in_team(_book(ctx), chain)


@pytest.mark.parametrize("project_ns", [8, None], ids=["project-elsewhere", "project-in-no-namespace-yet"])
def test_no_seat_and_not_the_projects_own_namespace_is_routed(project_ns):
    ctx, stack, chain = _setup(project_ns=project_ns)
    out = _book(ctx)
    assert out["status"] == "routed" and "actant seat" in out["reason"] and _nothing_written(stack, chain)


# ---- the default directory reader (unchanged by R1) ----------------------------------------------------------------

class _Dir:
    """A directory book: `list_records` over B1's machine / agent records and 1.x actant leaves."""

    def __init__(self, recs):
        self.recs = recs

    def list_records(self, folder, *, where=None):
        return [r for r in self.recs if where is None or where(r)]

    def has_path(self, _p):
        return False


DEP = {"directory_databook": {"uuid": "bk-dir", "channel": 9}, "deployment_name": "d", "genesis": "0xg"}


def _directory(monkeypatch, recs, standings):
    from custodian_toolbox.tools import onboarding, restore
    asked = []

    def status(*, stack, address, deployment, genesis):
        asked.append((address, genesis))
        return standings.get(address, "absent")
    monkeypatch.setattr(restore, "read_directory_status", status)
    monkeypatch.setattr(onboarding, "_open_loaded", lambda *_a, **_k: _Dir(recs))
    return asked


def test_the_default_directory_reader_person_and_no_directory(monkeypatch):
    asked = _directory(monkeypatch, [{"ytype": "/ytypes/actant/", "address": ALICE}], {ALICE: "active"})
    standing, records = placement.read_requester_directory(object(), ALICE, DEP)
    assert standing == "active" and asked == [(ALICE, "0xg")] and records[0]["address"] == ALICE
    assert placement.read_requester_directory(object(), ALICE, None) == (None, None)


def test_unreadable_records_make_an_agent_whose_standing_is_unreadable(monkeypatch):
    from custodian_toolbox.tools import onboarding
    _directory(monkeypatch, [], {ALICE: "active"})
    monkeypatch.setattr(onboarding, "_open_loaded", lambda *_a, **_k: (_ for _ in ()).throw(OSError("x")))
    assert placement.read_requester_directory(object(), ALICE, DEP) == ("unreadable", None)


def test_a_key_this_hand_holds_is_exempt_from_the_standing(monkeypatch):
    asked = _directory(monkeypatch, [], {})
    standing, _records = placement.read_requester_directory(object(), CUST, DEP, hand={CUST})
    assert standing is None and asked == []


def test_the_default_reader_places_an_active_person_who_is_an_actant(monkeypatch):
    _directory(monkeypatch, [{"ytype": "/ytypes/actant/", "address": ALICE}], {ALICE: "active"})
    ctx, _stack, chain = _setup()
    _seat(chain, TEAM_CH, ALICE)
    assert _made_in_team(_book(ctx, requester_directory=None, deployment=DEP), chain)


def test_a_service_identity_with_no_directory_record_is_routed_when_a_directory_is_configured(monkeypatch):
    _directory(monkeypatch, [], {})
    monkeypatch.delenv("MNEM_DRIVE_SEAT", raising=False)          # not the configured drive: no exemption
    ctx, stack, chain = _setup(owner="5DriveSeat")
    _seat(chain, TEAM_CH, "5DriveSeat")
    out = _book(ctx, who="5DriveSeat", requester_directory=None, deployment=DEP)
    assert out["status"] == "routed" and "absent" in out["reason"] and _nothing_written(stack, chain)
