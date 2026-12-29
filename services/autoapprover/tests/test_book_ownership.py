"""create_book is fulfilled by the SHARED custodian_toolbox registry — the loop and the custodian console
run the EXACT same composition (docs/unified-custodian-toolbox-build-plan.md). These tests verify the
Executor DELEGATES correctly + maps the tool result → an ExecResult, and that the gate still ROUTEs at the
loop level, WITHOUT re-covering the tool internals (that exhaustive coverage lives in the toolbox's own
`services/custodian-toolbox/tests/test_governance.py`).

So the create_book path no longer drives a granter fake — it drives a fake RAW bootstrap Stack + inventory
injected as the tool's ToolContext (`_toolbox_fakes`). We re-assert the SAME OUTCOMES through the delegated
path: a member's owned project → IN_PROGRESS with the book registered under the named project; no owning
project / a bare uuid → the loop's own actionable ROUTE (no chain write); a foreign or reserved system
project → the tool's ROUTE ("not a member" / "reserved system project"), nothing created.
"""
import pytest

from _toolbox_fakes import toolbox_ctx
from _binding_fakes import BOUND_TO_REQUESTER  # noqa: E402
from autoapprover.execute import ExecStatus, Executor
from autoapprover.state import InMemoryStateBook
from physical.requests import build_request

CUSTODIAN = "5Custodian"
ALICE = "5Alice"
CA = "2026-07-08T10:00:00Z"

# ALICE owns "notes"; the gate reads this ledger via the injected stack's inventory.
_MEMBER_PROJECT = [{"project_id": "notes", "status": "active", "owner": ALICE}]


class _Submitter:
    def transfer_keep_alive(self, target, amount):
        return type("R", (), {"block_hash": "0xt"})()


def _exec(ctx, state, *, deliverer=None, by_hand=False):
    # The granter still backs grant_read/grant_write; create_book no longer uses it, so a bare stub is
    # enough here (the constructor only stores it). create_book runs against `toolbox_ctx`.
    return Executor(bind_requester=BOUND_TO_REQUESTER, submitter=_Submitter(), granter=object(), state=state,
                    configurator_addr=CUSTODIAN, toolbox_ctx=ctx, deliverer=deliverer, by_hand=by_hand)


def test_create_book_member_owned_project_registers_and_defers_seal():
    # A project ALICE owns → the tool creates the book, grants writer, registers it under THAT project, and
    # (no deliver seam wired) defers the key seal → IN_PROGRESS + a queued seal_task.
    ctx = toolbox_ctx(_MEMBER_PROJECT)
    state = InMemoryStateBook()
    req = build_request("create_book", "notes-data", ALICE, created_at=CA,
                        params={"app_id": "notes", "purpose": "data"})
    r = _exec(ctx, state, by_hand=True).execute(req, at=CA)
    assert r.status is ExecStatus.IN_PROGRESS
    assert r.book_uuid == "bk-new"
    assert len(state.seal_tasks) == 1                       # no deliverer → human seal queued
    # the book that was created is the one registered, under the named project (id + purpose preserved).
    reg = next(c for c in ctx.stack.calls if c[0] == "register_book")
    assert reg == ("register_book", "bk-new", 11, "notes", "data")
    # writer grant to the requester, signed by the custodian (ctx.signer).
    grant = next(c for c in ctx.stack.calls if c[0] == "grant_on_book")
    assert grant[1] == 11 and grant[2] == ALICE and grant[3] == "writer" and grant[4] is ctx.signer


def test_create_book_delivered_maps_to_delivered_status():
    # A deliver seam that succeeds → the tool returns `delivered` → the Executor maps it to DELIVERED with
    # the book uuid, and NO seal_task is queued.
    delivered = []
    ctx = toolbox_ctx(_MEMBER_PROJECT)
    state = InMemoryStateBook()

    class _Deliverer:
        def try_deliver(self, book_uuid, requester_address):
            delivered.append((book_uuid, requester_address))
            return True

    req = build_request("create_book", "notes-data", ALICE, created_at=CA, params={"project_id": "notes"})
    r = _exec(ctx, state, deliverer=_Deliverer(), by_hand=True).execute(req, at=CA)
    assert r.status is ExecStatus.DELIVERED and r.book_uuid == "bk-new"
    assert delivered == [("bk-new", ALICE)]
    assert state.seal_tasks == []


def test_create_book_with_no_owning_project_routes_and_creates_nothing():
    # No owning project named at all → the loop's own PRE-CHECK ROUTEs (an actionable reason) BEFORE the
    # tool is dispatched — no chain write. build_request rejects such a create_book, so drive a raw dict.
    ctx = toolbox_ctx(_MEMBER_PROJECT)
    req = {"kind": "create_book", "target": "orphan", "requester": ALICE,
           "status": "pending", "created_at": CA, "uuid": "req-cb-noproj"}   # no params
    r = _exec(ctx, InMemoryStateBook()).execute(req, at=CA)
    assert r.status is ExecStatus.ROUTE and "no owning project" in r.reason
    assert ctx.stack.calls == []                            # nothing created (tool never dispatched)


def test_create_book_naming_only_a_project_uuid_routes_actionably():
    # Only a project UUID (no id) → the loop's PRE-CHECK ROUTEs with an actionable reason, no chain write.
    from physical.app_registry import project_uuid
    ctx = toolbox_ctx(_MEMBER_PROJECT)
    req = build_request("create_book", "x", ALICE, created_at=CA,
                        params={"project_uuid": project_uuid("notes")})
    r = _exec(ctx, InMemoryStateBook()).execute(req, at=CA)
    assert r.status is ExecStatus.ROUTE and "uuid" in r.reason.lower()
    assert ctx.stack.calls == []


def test_create_book_naming_a_foreign_project_routes_not_misattributed():
    # ALICE names a project she is NOT a member of → the TOOL's membership gate ROUTEs ("not a member") and
    # creates NO book (attribution bound to the requester, re-checked in the tool against the ledger).
    ctx = toolbox_ctx(_MEMBER_PROJECT)                      # ledger has only ALICE's "notes"
    req = build_request("create_book", "notes-data", ALICE, created_at=CA,
                        params={"project_id": "someone-elses-project", "purpose": "data"})
    r = _exec(ctx, InMemoryStateBook(), by_hand=True).execute(req, at=CA)
    assert r.status is ExecStatus.ROUTE and "not a member" in r.reason
    assert ctx.stack.calls == []                            # never mis-attributed, nothing created


def test_create_book_naming_a_system_project_by_a_non_custodian_routes():
    # SYSTEM projects (operator/arann) are the custodian's own — a non-custodian naming one is ROUTEd by the
    # tool ("reserved system project"), never handed a book attributed to a reserved system project.
    ctx = toolbox_ctx(_MEMBER_PROJECT)
    req = build_request("create_book", "sneaky", ALICE, created_at=CA, params={"project_id": "arann"})
    r = _exec(ctx, InMemoryStateBook(), by_hand=True).execute(req, at=CA)
    assert r.status is ExecStatus.ROUTE and "reserved system project" in r.reason
    assert ctx.stack.calls == []


def test_create_book_by_the_custodian_may_use_a_system_project():
    # the custodian (configurator) CAN attribute its own books to a system project — the reservation is only
    # against OTHER requesters. Registered under the system project, IN_PROGRESS (no deliver seam).
    ctx = toolbox_ctx([])                                   # empty ledger; SYSTEM short-circuits the gate
    state = InMemoryStateBook()
    req = build_request("create_book", "sys-book", CUSTODIAN, created_at=CA, params={"project_id": "arann"})
    r = _exec(ctx, state, by_hand=True).execute(req, at=CA)
    assert r.status is ExecStatus.IN_PROGRESS and r.book_uuid == "bk-new"
    reg = next(c for c in ctx.stack.calls if c[0] == "register_book")
    assert reg[3] == "arann"


def test_create_book_re_dispatch_of_the_same_request_adopts_the_first_book():
    """The loop passes the REQUEST's uuid to the tool as its dedup key (`request_uuid` → the
    registration's `origin_request` stamp), so re-executing the same request — an at-least-once
    re-drive — ADOPTS the book the first execution made instead of minting a second one."""
    ctx = toolbox_ctx(_MEMBER_PROJECT)
    state = InMemoryStateBook()
    req = build_request("create_book", "notes-data", ALICE, created_at=CA,
                        params={"project_id": "notes", "purpose": "data"})
    first = _exec(ctx, state, by_hand=True).execute(req, at=CA)
    second = _exec(ctx, state, by_hand=True).execute(req, at=CA)
    # EXACTLY ONE book: the second dispatch created nothing on the stack.
    assert [c[0] for c in ctx.stack.calls].count("create_book") == 1
    assert second.book_uuid == first.book_uuid
    assert second.status is ExecStatus.IN_PROGRESS          # still no deliverer → still the seal path
    # ...and the stamp that made it possible is on the ledger.
    assert ctx.stack.inventory.registrations[0]["origin_request"] == req["uuid"]



def test_A_CREATE_BOOK_THAT_ALSO_CONNECTS_THE_DRIVE_IS_ROUTED_TO_THE_CUSTODIAN():
    """`drive: true` is the non-delegable `connect_drive` act riding a delegable kind: the loop never makes
    the book, the custodian approves it in the console."""
    ctx = toolbox_ctx(_MEMBER_PROJECT)
    req = build_request("create_book", "notes-data", ALICE, created_at=CA,
                        params={"project_id": "notes", "drive": True})
    r = _exec(ctx, InMemoryStateBook()).execute(req, at=CA)
    assert r.status is ExecStatus.ROUTE and "drive" in r.reason
    assert not [c for c in ctx.stack.calls if c[0] == "create_book"]


def test_a_create_book_naming_a_namespace_and_a_project_is_made_in_that_namespace(monkeypatch):
    """NS2a: with a project the requester belongs to, the loop dispatches the namespace to the tool, which places
    the book under it on chain and files the registration there (D13's bridge: the requester is a listed person)."""
    _person(monkeypatch)
    ctx = toolbox_ctx([{**_MEMBER_PROJECT[0], "namespace_channel": 7}], namespaces=[("/team", 7)])
    req = build_request("create_book", "notes-data", ALICE, created_at=CA,
                        params={"project_id": "notes", "purpose": "data", "namespace": "/team"})
    r = _exec(ctx, InMemoryStateBook()).execute(req, at=CA)
    assert r.status is ExecStatus.IN_PROGRESS
    assert ("create_under", 11, 7) in ctx.stack.calls          # created under it in one act
    reg = ctx.stack.inventory.registrations[-1]
    assert (reg["project_id"], reg["namespace_channel"], reg["role"]) == ("notes", 7, "volume")
    # the namespace-book write seats this hand only for its length (#1445): seated, then unseated, none left
    seats = [c for c in ctx.stack.calls if c[0] in ("add_actant", "remove_actant") and c[1] == 7]
    assert [c[0] for c in seats] == ["add_actant", "remove_actant"]
    assert ctx.stack.mnembook.channel_actants(7) == []


def test_a_create_book_naming_a_namespace_the_ledger_lacks_is_routed_with_nothing_made():
    ctx = toolbox_ctx(_MEMBER_PROJECT)
    req = build_request("create_book", "notes-data", ALICE, created_at=CA,
                        params={"project_id": "notes", "namespace": "/team"})
    r = _exec(ctx, InMemoryStateBook()).execute(req, at=CA)
    assert r.status is ExecStatus.ROUTE and "/team" in r.reason
    assert not [c for c in ctx.stack.calls if c[0] not in ("conversation_book",)]


def test_a_book_in_a_namespace_with_no_project_is_routed_to_the_custodian():
    """Q-A3: a projectless book is approved by the custodian by hand until roles live on namespaces — the loop
    never makes one, whatever its policy says. Routed before any dispatch."""
    ctx = toolbox_ctx(_MEMBER_PROJECT, namespaces=[("/team", 7)])
    # NS1c: a namespace alone files (the leaf is built as the filer builds it, not by hand)
    req = build_request("create_book", "team-volume", ALICE, created_at=CA,
                        params={"namespace": "/team", "purpose": "data"})
    r = _exec(ctx, InMemoryStateBook()).execute(req, at=CA)
    assert r.status is ExecStatus.ROUTE and "by hand" in r.reason and "/team" in r.reason
    assert ctx.stack.calls == []                            # nothing read or written on the stack


@pytest.mark.parametrize("namespace", [{}, {"namespace": None}], ids=["absent", "null"])
def test_a_standing_rule_never_makes_a_book_with_no_namespace(monkeypatch, namespace):
    """The directory and the chain seat are read for a namespace: with none named, a rule would make a book for a
    project member whose access was revoked. Active or not, the custodian decides; the tool is never called."""
    for standing in ("revoked", "active"):
        _person(monkeypatch, standing)
        ctx = toolbox_ctx(_MEMBER_PROJECT)
        req = {**build_request("create_book", "notes-data", ALICE, created_at=CA, params={"project_id": "notes"}),
               "params": {"project_id": "notes", **namespace}}
        r = _exec(ctx, InMemoryStateBook()).execute(req, at=CA)
        assert r.status is ExecStatus.ROUTE and "names no namespace" in r.reason
        assert ctx.stack.calls == []


def test_the_loops_executor_is_a_rules_unless_it_says_otherwise():
    """The loop never names `by_hand`, so the default is what keeps a rule from making a book with no namespace."""
    import ast
    import inspect

    from autoapprover import api
    ctx = toolbox_ctx(_MEMBER_PROJECT)
    ex = Executor(bind_requester=BOUND_TO_REQUESTER, submitter=_Submitter(), granter=object(),
                  state=InMemoryStateBook(), configurator_addr=CUSTODIAN, toolbox_ctx=ctx)
    req = build_request("create_book", "notes-data", ALICE, created_at=CA, params={"project_id": "notes"})
    assert ex.execute(req, at=CA).status is ExecStatus.ROUTE and ctx.stack.calls == []
    made = [n for n in ast.walk(ast.parse(inspect.getsource(api.live_app)))
            if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "Executor"]
    assert len(made) == 1 and all(k.arg not in ("by_hand", None) for k in made[0].keywords)


def test_an_executor_for_another_request_book_keeps_who_approves():
    book = type("Book", (), {"book_uuid": "bk-own"})()
    for by_hand, want in ((False, ExecStatus.ROUTE), (True, ExecStatus.IN_PROGRESS)):
        ex = _exec(toolbox_ctx(_MEMBER_PROJECT), InMemoryStateBook(), by_hand=by_hand)
        req = build_request("create_book", "notes-data", ALICE, created_at=CA, params={"project_id": "notes"})
        assert ex.for_book(book, bind_requester=BOUND_TO_REQUESTER).execute(req, at=CA).status is want


def test_a_create_book_without_a_namespace_that_a_person_approves_is_made():
    ctx = toolbox_ctx(_MEMBER_PROJECT)
    req = build_request("create_book", "notes-data", ALICE, created_at=CA,
                        params={"project_id": "notes", "purpose": "data"})
    r = _exec(ctx, InMemoryStateBook(), by_hand=True).execute(req, at=CA)
    assert r.status is ExecStatus.IN_PROGRESS
    assert [c[0] for c in ctx.stack.calls].count("create_book") == 1


def test_decide_routes_a_projectless_namespace_book_even_under_an_allow_rule():
    """The wall is the policy's (`physical.policy.is_projectless_namespace_book`), so `decide` — not only the
    Executor — refuses to auto-approve one, whatever rule the operator authored."""
    from autoapprover.decision import Outcome, decide
    from physical.policy import build_policy
    rule = build_policy("create_book", ALICE, effect="allow", created_at=CA)
    req = build_request("create_book", "team-volume", ALICE, created_at=CA, params={"namespace": "/team"})
    d = decide(req, [rule], today="2026-12-05", supported_kinds=frozenset({"create_book"}))
    assert d.outcome is Outcome.ROUTE and "by hand" in d.reason


# -- the namespace role (the operator, 2026-12-05): a standing rule places a book only in the namespace of a project the
# requester is a member of; anything else is routed to the custodian ------------------------------------------------

def _ns_req(project="notes", namespace="/a", requester=ALICE):
    return build_request("create_book", f"{project}-data", requester, created_at=CA,
                         params={"project_id": project, "purpose": "data", "namespace": namespace})


def _no_writes(ctx):
    return not [c for c in ctx.stack.calls if c[0] != "conversation_book"]


def test_a_project_in_a_and_namespace_a_executes(monkeypatch):
    _person(monkeypatch)
    ctx = toolbox_ctx([{**_MEMBER_PROJECT[0], "namespace_channel": 7}], namespaces=[("/a", 7), ("/b", 8)])
    r = _exec(ctx, InMemoryStateBook()).execute(_ns_req(namespace="/a"), at=CA)
    assert r.status is ExecStatus.IN_PROGRESS and ("create_under", 11, 7) in ctx.stack.calls


def test_with_no_directory_even_the_projects_own_namespace_is_routed():
    """O17 R1: the D13 bridge opens for a PERSON only; with no directory nobody is shown to be one (Q2)."""
    ctx = toolbox_ctx([{**_MEMBER_PROJECT[0], "namespace_channel": 7}], namespaces=[("/a", 7)])
    r = _exec(ctx, InMemoryStateBook()).execute(_ns_req(namespace="/a"), at=CA)
    assert r.status is ExecStatus.ROUTE and "plan Q2" in r.reason and _no_writes(ctx)


def test_a_project_in_a_and_namespace_b_is_routed():
    ctx = toolbox_ctx([{**_MEMBER_PROJECT[0], "namespace_channel": 7}], namespaces=[("/a", 7), ("/b", 8)])
    r = _exec(ctx, InMemoryStateBook()).execute(_ns_req(namespace="/b"), at=CA)
    assert r.status is ExecStatus.ROUTE and "actant seat" in r.reason and "by hand" in r.reason
    assert _no_writes(ctx)


def test_a_project_with_no_namespace_yet_and_any_namespace_is_routed():
    ctx = toolbox_ctx(_MEMBER_PROJECT, namespaces=[("/a", 7)])               # pre-NS5: no namespace_channel
    r = _exec(ctx, InMemoryStateBook()).execute(_ns_req(namespace="/a"), at=CA)
    assert r.status is ExecStatus.ROUTE and "actant seat" in r.reason
    assert _no_writes(ctx)


def test_a_non_member_naming_the_projects_own_namespace_is_routed_as_today():
    ctx = toolbox_ctx([{**_MEMBER_PROJECT[0], "namespace_channel": 7}], namespaces=[("/a", 7)])
    r = _exec(ctx, InMemoryStateBook()).execute(_ns_req(namespace="/a", requester="5Mallory"), at=CA)
    assert r.status is ExecStatus.ROUTE and "not a member" in r.reason
    assert _no_writes(ctx)


# -- A3 by CHAIN SEAT (organization build plan §4 A3, O17 R1): a person who is an actant of the namespace channel is
# placed; D13 is the project bridge until projects go ---------------------------------------------------------------

def _seat(ctx, ch, holder):
    """Seat `holder` as an actant of namespace channel `ch` on the chain double."""
    ctx.stack.mnembook.actants.setdefault(ch, []).append(holder)


def _person(monkeypatch, standing="active"):
    """The directory lists ALICE as an active person (the actant rule places only a person)."""
    from custodian_toolbox import placement
    monkeypatch.setattr(placement, "read_requester_directory",
                        lambda stack, requester, deployment, *, hand=frozenset():
                        (standing, [{"ytype": "/ytypes/actant/", "address": ALICE}]))


def _exec_env(ctx, env):
    return Executor(bind_requester=BOUND_TO_REQUESTER, submitter=_Submitter(), granter=object(),
                    state=InMemoryStateBook(), configurator_addr=CUSTODIAN, toolbox_ctx=ctx, placement_env=env)


def test_a3_an_actant_of_the_namespace_channel_is_placed_in_a_namespace_that_is_not_the_projects_own(monkeypatch):
    _person(monkeypatch)
    ctx = toolbox_ctx([{**_MEMBER_PROJECT[0], "namespace_channel": 7}], namespaces=[("/a", 7), ("/b", 8)])
    _seat(ctx, 8, ALICE)
    r = _exec(ctx, InMemoryStateBook()).execute(_ns_req(namespace="/b"), at=CA)
    assert r.status is ExecStatus.IN_PROGRESS and ("create_under", 11, 8) in ctx.stack.calls


def test_a3_a_person_who_is_not_an_actant_there_is_routed(monkeypatch):
    _person(monkeypatch)
    ctx = toolbox_ctx([{**_MEMBER_PROJECT[0], "namespace_channel": 7}], namespaces=[("/a", 7), ("/b", 8)])
    _seat(ctx, 7, ALICE)                                    # an actant of /a, not of /b
    r = _exec(ctx, InMemoryStateBook()).execute(_ns_req(namespace="/b"), at=CA)
    assert r.status is ExecStatus.ROUTE and "not an actant of ch8" in r.reason and _no_writes(ctx)


_DEP = {"directory_databook": {"uuid": "bk-dir", "channel": 9}, "deployment_name": "d"}


def _seen_directory(monkeypatch, standing="revoked"):
    from custodian_toolbox import placement
    seen = []

    def reader(stack, requester, deployment, *, hand=frozenset()):
        seen.append(deployment)
        person = [{"ytype": "/ytypes/actant/", "address": ALICE}]      # the kind is read either way
        return (standing, person) if deployment is not None else (None, person)
    monkeypatch.setattr(placement, "read_requester_directory", reader)
    ctx = toolbox_ctx([{**_MEMBER_PROJECT[0], "namespace_channel": 7}], namespaces=[("/a", 7)])
    _seat(ctx, 7, ALICE)
    return ctx, seen


def test_a3_placement_env_set_consults_the_directory(monkeypatch):
    """AUTOAPPROVER_PLACEMENT_DEPLOYMENT set: the tool gets that directory, and a requester it lists as revoked is
    routed, even as an actant of the namespace channel, before anything is written."""
    import json
    ctx, seen = _seen_directory(monkeypatch)
    r = _exec_env(ctx, {"AUTOAPPROVER_PLACEMENT_DEPLOYMENT": json.dumps(_DEP)}).execute(_ns_req(namespace="/a"),
                                                                                        at=CA)
    assert seen == [_DEP]
    assert r.status is ExecStatus.ROUTE and "revoked" in r.reason and _no_writes(ctx)


@pytest.mark.parametrize("env", [None, {}, {"AUTOAPPROVER_PLACEMENT_DEPLOYMENT": "  "}], ids=["none", "unset", "blank"])
def test_a3_placement_env_unset_does_not_consult_the_directory(monkeypatch, env):
    ctx, seen = _seen_directory(monkeypatch)
    r = _exec_env(ctx, env).execute(_ns_req(namespace="/a"), at=CA)
    assert seen == [None] and r.status is ExecStatus.IN_PROGRESS


def test_a3_the_restore_env_alone_never_turns_placement_on(monkeypatch):
    import json
    ctx, seen = _seen_directory(monkeypatch)
    r = _exec_env(ctx, {"AUTOAPPROVER_RESTORE_DEPLOYMENT": json.dumps(_DEP)}).execute(_ns_req(namespace="/a"), at=CA)
    assert seen == [None] and r.status is ExecStatus.IN_PROGRESS


@pytest.mark.parametrize("raw", ["{not json", "[]", "{}", '{"directory_databook": {"uuid": "bk"}}',
                                 '{"directory_databook": "bk-dir"}'])
def test_a3_a_malformed_placement_env_routes_the_placement_and_never_fails_startup(monkeypatch, raw):
    ctx, seen = _seen_directory(monkeypatch)
    executor = _exec_env(ctx, {"AUTOAPPROVER_PLACEMENT_DEPLOYMENT": raw})         # construction: fine
    r = executor.execute(_ns_req(namespace="/a"), at=CA)
    assert r.status is ExecStatus.ROUTE and "AUTOAPPROVER_PLACEMENT_DEPLOYMENT" in r.reason
    assert seen == [] and _no_writes(ctx)


def test_a3_live_app_hands_the_executor_the_process_environment_not_the_restore_json():
    """api.py's wiring (live-only, so read from source): the Executor gets `placement_env=os.environ`, and the
    placement never reads AUTOAPPROVER_RESTORE_DEPLOYMENT."""
    import ast
    import inspect

    from autoapprover import api
    tree = ast.parse(inspect.getsource(api.live_app))
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "Executor"]
    assert len(calls) == 1
    kw = {k.arg: ast.unparse(k.value) for k in calls[0].keywords}
    assert kw.get("placement_env") == "os.environ"
    assert "directory_deployment" not in kw and "RESTORE" not in kw.get("placement_env", "")


GOVERNANCE_KINDS = ("create_namespace", "archive_project", "activate_project")


def test_a3_governance_is_never_auto_approved_whatever_seat_the_requester_holds():
    """A3 widens nothing: the governing acts stay non-delegable. No rule can be authored for them, a forged rule
    that reached the policy book is not honoured by `decide`, and the Executor has no executor for them — however
    the requester sits (an actant of the namespace channel included)."""
    import pytest as _pytest

    from autoapprover.decision import Outcome, decide
    from autoapprover.execute import SUPPORTED_KINDS
    from physical.policy import build_policy
    good = build_policy("create_book", ALICE, effect="allow", created_at=CA)
    ctx = toolbox_ctx([{**_MEMBER_PROJECT[0], "namespace_channel": 7}], namespaces=[("/a", 7)])
    _seat(ctx, 7, ALICE)
    for kind in GOVERNANCE_KINDS:
        with _pytest.raises(ValueError):
            build_policy(kind, ALICE, effect="allow", created_at=CA)
        forged = {**good, "kind": kind, "uuid": f"forged-{kind}"}
        req = {"kind": kind, "target": "/a/x", "requester": ALICE, "status": "pending", "created_at": CA,
               "uuid": f"r-{kind}", "params": {"namespace": "/a"}}
        d = decide(req, [forged], today="2026-07-08", supported_kinds=SUPPORTED_KINDS | {kind})
        assert d.outcome is Outcome.ROUTE and d.rule_uuid is None
        assert kind not in SUPPORTED_KINDS
        r = _exec(ctx, InMemoryStateBook()).execute(req, at=CA)
        assert r.status is ExecStatus.ROUTE
    assert _no_writes(ctx)
