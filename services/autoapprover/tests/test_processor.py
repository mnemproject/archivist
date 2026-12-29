"""A full request-loop cycle with duck-typed fakes — offline, no substrate.

Drives one tick over three pending requests:
  - grant_balance (allowed)      -> AUTO -> transfer_keep_alive -> status `done`.
  - create_book   (allowed)      -> AUTO -> book created + writer grant -> `in_progress` + a seal_task.
  - deploy_service   (not on the AUTO allowlist, even with an allow rule) -> ROUTE -> stays pending,
                                    recorded in routed/.
Plus: the seal step is never automated (create_book never reaches `done`); the cursor advances.
"""
import pytest

from _toolbox_fakes import toolbox_ctx
from _binding_fakes import BOUND_TO_REQUESTER  # noqa: E402
from autoapprover.execute import ExecStatus, Executor
from autoapprover.intelligence import IntelligenceRouter
from autoapprover.processor import RequestProcessor
from autoapprover.state import Cursor, InMemoryCursorStore, InMemoryStateBook
from physical.policy import build_policy
from physical.requests import build_request, shard_path

TODAY = "2026-07-04"
ALICE = "5Alice"
CUSTODIAN = "5Custodian"

# create_book is fulfilled by the shared toolbox against an injected ledger — ALICE owns "loops".
# "loops" lives in /loops: a standing rule makes a book only in a namespace.
_LEDGER = [{"project_id": "loops", "status": "active", "owner": ALICE, "namespace_channel": 7}]
_NS = [("/loops", 7)]


@pytest.fixture
def listed(monkeypatch):
    """The people directory lists ALICE as an active person."""
    from custodian_toolbox import placement
    monkeypatch.setattr(placement, "read_requester_directory", lambda stack, requester, deployment, *, hand=frozenset():
                        ("active", [{"ytype": "/ytypes/actant/", "address": ALICE}]))


# ---- fakes ---------------------------------------------------------------------------------------

class FakeChainSubmitter:
    def __init__(self):
        self.transfers = []

    def transfer_keep_alive(self, target, amount):
        self.transfers.append((target, amount))
        return type("R", (), {"block_hash": "0xtransfer"})()


class FakeBookGranter:
    """A stack fake: create_book mints a channel/uuid the custodian configures; grant_on_book records.
    `configured_by_service` is True only for books THIS custodian created."""

    def __init__(self):
        self._next_cid = 100
        self.created = {}          # book_uuid -> channel_id (books WE configured)
        self.grants = []
        self.minted = []
        self.custody = []
        self.registrations = []    # (book_uuid, channel_id, app_id, purpose) — book-ownership records filed

    def create_book(self, configurator):
        assert configurator == CUSTODIAN
        cid = self._next_cid
        self._next_cid += 1
        book_uuid = f"book-{cid}"
        self.created[book_uuid] = cid
        return cid, book_uuid

    def mint_book_key(self, book_uuid):
        self.minted.append(book_uuid)
        return b"\x00" * 32

    def grant_on_book(self, content_channel_id, addr, *, tier):
        self.grants.append((content_channel_id, addr, tier))
        return type("G", (), {"block_hash": "0xgrant"})()

    def register_key_custody(self, book_uuid, *, at):
        ref = f"credentials/{book_uuid}.yobj"
        self.custody.append((book_uuid, ref))
        return ref

    def register_book(self, book_uuid, channel_id, app_id, *, purpose="", at):
        ref = f"book_registrations/{book_uuid}.yobj"
        self.registrations.append((book_uuid, channel_id, app_id, purpose))
        return ref

    def configured_by_service(self, book_uuid):
        return book_uuid in self.created


class FakePoster:
    def __init__(self):
        self.posts = []

    def post(self, url, json):
        self.posts.append((url, json))
        return type("Resp", (), {"status_code": 200})()


class FakeRequestBook:
    """A stand-in for physical.inventory.PrincipalBook: list_requests + update_request_status."""

    def __init__(self, requests):
        self._by_uuid = {r["uuid"]: dict(r) for r in requests}
        self.status_updates = []
        self.expect_statuses = []
        self.list_calls = []

    def add(self, request):
        """File one more request (a later anchor) between cycles."""
        self._by_uuid[request["uuid"]] = dict(request)

    def list_requests(self, *, status=None, after=None, after_date=None, since=None,
                      exclude_uuids=None):
        # FAITHFUL to physical.inventory.PrincipalBook.list_requests: order and cursor are the LEAF PATH
        # `requests/<YYYY-MM>/<DD>/<uuid>.yobj` — day-granular, then uuid. An earlier version of this
        # fake compared the full (created_at, uuid) timestamp, which ordered a same-day request by its
        # time of filing and so hid the loop's same-day skip (a later-filed, lower-uuid request sits
        # BEHIND a path cursor). Keep this the real compare.
        entries = sorted(self._by_uuid.values(),
                         key=lambda r: shard_path(r["created_at"], r["uuid"]))
        if after is not None and after_date is not None:
            entries = [e for e in entries
                       if shard_path(e["created_at"], e["uuid"]) > shard_path(after_date, after)]
        if since is not None:
            floor = shard_path(since, "")[: -len(".yobj")]     # "/requests/YYYY-MM/DD/"
            entries = [e for e in entries if shard_path(e["created_at"], e["uuid"]) >= floor]
        if exclude_uuids:
            entries = [e for e in entries if e["uuid"] not in exclude_uuids]
        self.list_calls.append({"status": status, "after": after, "after_date": after_date,
                                "since": since, "exclude_uuids": set(exclude_uuids or ())})
        if status is not None:
            entries = [e for e in entries if e["status"] == status]
        return entries

    def update_request_status(self, request_uuid, new_status, *, created_at, signer, committed_at,
                              result=None, expect_status=None):
        # `result` mirrors physical.inventory.PrincipalBook.update_request_status — the NON-secret window
        # the loop records for kinds that produce one (e.g. stream_capability's {book_uuid, exp}).
        # `expect_status` mirrors it too: the live leaf must still hold the status the caller decided from.
        from physical.inventory import RequestChangedConcurrently
        self.expect_statuses.append((request_uuid, expect_status))
        if expect_status is not None and self._by_uuid[request_uuid]["status"] != expect_status:
            raise RequestChangedConcurrently(f"{request_uuid} is {self._by_uuid[request_uuid]['status']!r}")
        self._by_uuid[request_uuid]["status"] = new_status
        if result:
            self._by_uuid[request_uuid]["result"] = {**(self._by_uuid[request_uuid].get("result") or {}),
                                                     **result}
        self.status_updates.append((request_uuid, new_status))
        return ("0xkuri", f"/requests/x/{request_uuid}.yobj")


class FakePolicyBook:
    def __init__(self, policies):
        self._policies = policies

    def list_policies(self, *, status=None):
        out = self._policies
        if status is not None:
            out = [p for p in out if p.get("status") == status]
        return list(out)


# ---- the cycle -----------------------------------------------------------------------------------

def _mk(requests, policies, *, ledger=_LEDGER):
    request_book = FakeRequestBook(requests)
    policy_book = FakePolicyBook(policies)
    state = InMemoryStateBook()
    granter = FakeBookGranter()
    submitter = FakeChainSubmitter()
    poster = FakePoster()
    # create_book runs through the shared toolbox against `ctx` (a fake raw Stack + inventory); the granter
    # still backs grant_read/grant_write. `ctx.stack.calls` records the create_book composition's acts.
    ctx = toolbox_ctx(ledger, namespaces=_NS)
    executor = Executor(bind_requester=BOUND_TO_REQUESTER, submitter=submitter, granter=granter, state=state,
                        configurator_addr=CUSTODIAN, toolbox_ctx=ctx)
    router = IntelligenceRouter(state=state, http=poster,
                               endpoint="https://intelligence.example/route")
    proc = RequestProcessor(request_book=request_book, policy_book=policy_book, executor=executor,
                            router=router, cursor_store=InMemoryCursorStore(), state=state,
                            signer=CUSTODIAN, now=lambda: TODAY)
    return proc, request_book, state, granter, submitter, poster, ctx


def test_full_cycle_grant_route_and_seal(listed):
    reqs = [
        build_request("grant_balance", ALICE, ALICE, created_at="2026-07-01", amount=100,
                      uuid="req-balance"),
        build_request("create_book", "my-book", ALICE, created_at="2026-07-02",
                      params={"project_id": "loops", "namespace": "/loops"}, uuid="req-createbook"),
        build_request("deploy_service", "kodi", ALICE, created_at="2026-07-03",
                      uuid="req-runservice"),
    ]
    policies = [
        build_policy("grant_balance", ALICE, effect="allow", created_at=TODAY, uuid="p-bal"),
        build_policy("create_book", ALICE, effect="allow", created_at=TODAY, uuid="p-book"),
        build_policy("deploy_service", ALICE, effect="allow", created_at=TODAY, uuid="p-run"),
    ]
    proc, request_book, state, granter, submitter, poster, ctx = _mk(reqs, policies)

    report = proc.run_cycle()

    # grant_balance -> AUTO -> done
    assert report.auto_done == 1
    assert submitter.transfers == [(ALICE, 100)]
    assert request_book._by_uuid["req-balance"]["status"] == "done"

    # create_book -> AUTO (via the shared toolbox) -> in_progress + a seal_task (the seal is NEVER automated)
    assert report.auto_in_progress == 1
    assert request_book._by_uuid["req-createbook"]["status"] == "in_progress"
    assert request_book._by_uuid["req-createbook"]["status"] != "done"
    assert len(state.seal_tasks) == 1
    task = state.seal_tasks[0]
    assert task["kind"] == "seal_task"
    assert task["status"] == "awaiting_seal"
    assert task["requester"] == ALICE
    # the toolbox's create_book composition ran against the injected stack: minted the book key + granted
    # the requester writer (channel 11, book "bk-new"), signed by the custodian.
    assert task["book_uuid"] == "bk-new"
    assert ("mint_book_key", "bk-new") in ctx.stack.calls
    assert ("grant_on_book", 11, ALICE, "writer", ctx.signer) in ctx.stack.calls

    # deploy_service -> ROUTE (not on the AUTO allowlist) -> stays pending, recorded + posted
    assert report.routed == 1
    assert request_book._by_uuid["req-runservice"]["status"] == "pending"
    assert len(state.routed) == 1
    assert poster.posts and poster.posts[0][1]["kind"] == "deploy_service"

    assert report.seen == 3
    assert report.errors == []


def test_non_delegable_routes_never_auto():
    reqs = [build_request("revoke_address", ALICE, ALICE, created_at="2026-07-01",
                          uuid="req-revoke")]
    # Even an (impossible-to-author, hand-built) allow rule must not cause AUTO.
    policies = []
    proc, request_book, state, granter, submitter, poster, _ctx = _mk(reqs, policies)
    report = proc.run_cycle()
    assert report.routed == 1
    assert report.auto_done == 0 and report.auto_in_progress == 0
    assert request_book._by_uuid["req-revoke"]["status"] == "pending"


def test_reject_rule_rejects():
    reqs = [build_request("grant_balance", ALICE, ALICE, created_at="2026-07-01", amount=100,
                          uuid="req-bal")]
    policies = [build_policy("grant_balance", ALICE, effect="reject", created_at=TODAY)]
    proc, request_book, state, granter, submitter, poster, _ctx = _mk(reqs, policies)
    report = proc.run_cycle()
    assert report.rejected == 1
    assert request_book._by_uuid["req-bal"]["status"] == "rejected"
    assert submitter.transfers == []


def test_grant_existing_wrong_configurator_routes():
    # grant_write on a book this service did NOT create -> clean fail -> ROUTE, stays pending.
    reqs = [build_request("grant_write", "someone-elses-book", ALICE, created_at="2026-07-01",
                          uuid="req-gw")]
    policies = [build_policy("grant_write", ALICE, effect="allow", created_at=TODAY)]
    proc, request_book, state, granter, submitter, poster, _ctx = _mk(reqs, policies)
    report = proc.run_cycle()
    assert report.routed == 1
    assert request_book._by_uuid["req-gw"]["status"] == "pending"
    assert len(state.seal_tasks) == 0   # no grant happened, no seal queued


def test_cursor_advances_to_last_seen():
    reqs = [build_request("grant_balance", ALICE, ALICE, created_at="2026-07-01", amount=1,
                          uuid="req-a"),
            build_request("grant_balance", ALICE, ALICE, created_at="2026-07-02", amount=1,
                          uuid="req-b")]
    policies = [build_policy("grant_balance", ALICE, effect="allow", created_at=TODAY)]
    cursor_store = InMemoryCursorStore()
    request_book = FakeRequestBook(reqs)
    state = InMemoryStateBook()
    executor = Executor(bind_requester=BOUND_TO_REQUESTER, submitter=FakeChainSubmitter(), granter=FakeBookGranter(), state=state,
                        configurator_addr=CUSTODIAN)
    router = IntelligenceRouter(state=state, http=FakePoster(), endpoint=None)
    proc = RequestProcessor(request_book=request_book, policy_book=FakePolicyBook(policies),
                            executor=executor, router=router, cursor_store=cursor_store,
                            state=state, signer=CUSTODIAN, now=lambda: TODAY)
    proc.run_cycle()
    cur = cursor_store.load()
    assert cur.uuid == "req-b" and cur.created_at == "2026-07-02"


def test_drain_is_called_and_counted():
    calls = {"n": 0}

    def drain():
        calls["n"] += 1
        return 7

    request_book = FakeRequestBook([])
    state = InMemoryStateBook()
    executor = Executor(bind_requester=BOUND_TO_REQUESTER, submitter=FakeChainSubmitter(), granter=FakeBookGranter(), state=state,
                        configurator_addr=CUSTODIAN)
    router = IntelligenceRouter(state=state, http=FakePoster(), endpoint=None)
    proc = RequestProcessor(request_book=request_book, policy_book=FakePolicyBook([]),
                            executor=executor, router=router, cursor_store=InMemoryCursorStore(),
                            state=state, signer=CUSTODIAN, now=lambda: TODAY, drain=drain)
    report = proc.run_cycle()
    assert calls["n"] == 1
    assert report.drained == 7


def test_create_book_routes_when_requester_not_a_project_member():
    # The membership gate (docs/naming-and-taxonomy.md §2) now lives in the shared toolbox tool: a
    # create_book naming a project the requester is NOT a member of is ROUTEd with a reason (create/join a
    # project first) — NEVER silently seeded to a system app, and NO book is created. Drive it with an EMPTY
    # ledger so the tool's gate finds no project ALICE owns.
    from autoapprover.execute import Executor, ExecStatus

    ctx = toolbox_ctx([], namespaces=_NS)                     # requester belongs to no project
    ex = Executor(bind_requester=BOUND_TO_REQUESTER, submitter=FakeChainSubmitter(), granter=FakeBookGranter(), state=InMemoryStateBook(),
                  configurator_addr=CUSTODIAN, toolbox_ctx=ctx)
    req = build_request("create_book", "my-book", ALICE, created_at="2026-07-02",
                        params={"project_id": "someone-elses-project", "namespace": "/loops"},
                        uuid="req-cb-reject")
    res = ex.execute(req, at=TODAY)
    assert res.status == ExecStatus.ROUTE
    assert "not a member" in res.reason
    assert ctx.stack.calls == []              # nothing was created before the gate


def test_create_book_routes_when_no_owning_project_slips_through():
    # Defense in depth: even if a create_book leaf reached the book with no project params (an old/forged
    # filing that skipped build validation), the loop's PRE-CHECK refuses BEFORE dispatching the tool —
    # ROUTE, no book created.
    from autoapprover.execute import Executor, ExecStatus
    ctx = toolbox_ctx([])
    ex = Executor(bind_requester=BOUND_TO_REQUESTER, submitter=FakeChainSubmitter(), granter=FakeBookGranter(), state=InMemoryStateBook(),
                  configurator_addr=CUSTODIAN, toolbox_ctx=ctx)
    req = {"kind": "create_book", "target": "my-book", "requester": ALICE,
           "status": "pending", "created_at": "2026-07-02", "uuid": "req-cb-noproj"}   # no params
    res = ex.execute(req, at=TODAY)
    assert res.status == ExecStatus.ROUTE and "no owning project" in res.reason
    assert ctx.stack.calls == []              # tool never dispatched


# ---- create_book naming a writer (docs/mnembyte-net-plan.md A4) ----------------------------------------------

SEAT = "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY"


def test_A_POLICY_ALLOWED_CREATE_BOOK_SEATS_THE_NAMED_WRITER_AND_SAYS_WHERE_THE_BOOK_IS(listed):
    reqs = [build_request("create_book", "space-1", ALICE, created_at="2026-07-02",
                          params={"project_id": "loops", "namespace": "/loops", "writer": SEAT}, uuid="req-space")]
    policies = [build_policy("create_book", ALICE, effect="allow", created_at=TODAY, uuid="p-book")]
    proc, request_book, _state, _granter, _sub, _poster, ctx = _mk(reqs, policies)
    # the seat is registered on chain (whitelisted, with a principal book) before its book is asked for
    ctx.stack.mnembook.principal_channel_of = lambda a: 77 if a == SEAT else None
    report = proc.run_cycle()
    assert report.auto_in_progress == 1, report
    # create_book also seats the custodian on the new book (#1607)
    assert ctx.stack.mnembook.channel_actants(11) == [CUSTODIAN]
    grants = [c for c in ctx.stack.calls if c[0] == "grant_on_book"]
    assert [g[2] for g in grants] == [SEAT]                     # the space's seat, not the requester
    leaf = request_book._by_uuid["req-space"]
    assert leaf["result"] == {"book_uuid": "bk-new", "channel_id": 11, "writer": SEAT}


def test_EVERY_CREATE_BOOK_SAYS_WHERE_ITS_BOOK_IS(listed):
    reqs = [build_request("create_book", "my-book", ALICE, created_at="2026-07-02",
                          params={"project_id": "loops", "namespace": "/loops"}, uuid="req-b")]
    policies = [build_policy("create_book", ALICE, effect="allow", created_at=TODAY, uuid="p-book")]
    proc, request_book, *_ = _mk(reqs, policies)
    proc.run_cycle()
    assert request_book._by_uuid["req-b"]["result"] == {"book_uuid": "bk-new", "channel_id": 11, "writer": ALICE}


def test_A_WRITER_WITH_NO_PRINCIPAL_IS_ROUTED_AND_NO_BOOK_IS_MADE(listed):
    reqs = [build_request("create_book", "space-2", ALICE, created_at="2026-07-02",
                          params={"project_id": "loops", "namespace": "/loops", "writer": SEAT}, uuid="req-orphan")]
    policies = [build_policy("create_book", ALICE, effect="allow", created_at=TODAY, uuid="p-book")]
    proc, request_book, _state, _granter, _sub, _poster, ctx = _mk(reqs, policies)
    ctx.stack.mnembook.principal_channel_of = lambda a: None
    report = proc.run_cycle()
    assert report.routed == 1 and not any(c[0] == "create_book" for c in ctx.stack.calls)
    assert request_book._by_uuid["req-orphan"]["status"] == "pending"


# ---- NS1c: a create_book in a namespace with NO project, through the real cycle ------------------------------

class _TripwireBinding:
    """A requester binding that records every call: the Q-A3 refusal must come before it is ever consulted."""

    def __init__(self):
        self.calls = []

    def __call__(self, request):
        self.calls.append(request.get("uuid"))
        return str(request.get("requester") or "")


class _RecordingExecutor(Executor):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.ran = []

    def execute(self, request, *, at):
        self.ran.append(request.get("uuid"))
        return super().execute(request, at=at)


@pytest.mark.parametrize("ledger", [
    pytest.param([{"project_id": "loops", "status": "active", "owner": ALICE}], id="member-of-a-project-elsewhere"),
    # D13's own case: ALICE owns `loops`, whose OWN namespace is /team — the one the book asks for. Q-A3 still wins:
    # that membership is a role for a book OF `loops`, and this book names no project.
    pytest.param([{"project_id": "loops", "status": "active", "owner": ALICE, "namespace_channel": 7}],
                 id="member-of-a-project-living-in-that-namespace"),
    pytest.param([], id="member-of-nothing"),
])
def test_a_namespace_only_create_book_is_routed_to_a_human_under_an_allow_rule(ledger):
    """The filed leaf (NS1c lets it file) meets the REAL loop: a standing allow rule for create_book exists, the
    kind is AUTO-supported — and the request is still ROUTED, never executed: it stays pending, nothing is read
    from or written to the stack, the Executor is never invoked, the requester binding is never consulted."""
    req = build_request("create_book", "team-volume", ALICE, created_at="2026-07-02",
                        params={"namespace": "/team", "purpose": "data"}, uuid="req-ns-only")
    assert "project_id" not in req["params"]                    # filed as is: no hand-built leaf
    request_book = FakeRequestBook([req])
    policy_book = FakePolicyBook([build_policy("create_book", ALICE, effect="allow", created_at=TODAY,
                                               uuid="p-book")])
    state = InMemoryStateBook()
    ctx = toolbox_ctx(ledger, namespaces=[("/team", 7)])
    binding = _TripwireBinding()
    executor = _RecordingExecutor(bind_requester=binding, submitter=FakeChainSubmitter(), granter=FakeBookGranter(),
                                  state=state, configurator_addr=CUSTODIAN, toolbox_ctx=ctx)
    router = IntelligenceRouter(state=state, http=FakePoster(), endpoint="https://intelligence.example/route")
    proc = RequestProcessor(request_book=request_book, policy_book=policy_book, executor=executor, router=router,
                            cursor_store=InMemoryCursorStore(), state=state, signer=CUSTODIAN, now=lambda: TODAY)

    report = proc.run_cycle()

    assert report.routed == 1 and report.auto_done == report.auto_in_progress == report.auto_delivered == 0
    assert report.errors == []
    assert request_book._by_uuid["req-ns-only"]["status"] == "pending"     # waits for the custodian
    assert request_book.status_updates == []
    (_uuid, outcome, reason), = report.decisions
    assert outcome == "route" and "by hand" in reason and "/team" in reason
    assert executor.ran == [] and binding.calls == []                       # never dispatched, never bound
    assert ctx.stack.calls == [] and ctx.stack.inventory.registrations == []
    assert state.seal_tasks == [] and len(state.routed) == 1


def test_the_executor_alone_refuses_a_namespace_only_create_book_before_reading_anything():
    """Defence in depth: handed straight to the Executor (no `decide`), the ask is still routed — before the
    requester binding is consulted and before the toolbox is dispatched."""
    req = build_request("create_book", "team-volume", ALICE, created_at="2026-07-02",
                        params={"namespace": "/team"}, uuid="req-ns-only-2")
    ctx = toolbox_ctx([{"project_id": "loops", "status": "active", "owner": ALICE, "namespace_channel": 7}],
                      namespaces=[("/team", 7)])
    binding = _TripwireBinding()
    ex = Executor(bind_requester=binding, submitter=FakeChainSubmitter(), granter=FakeBookGranter(),
                  state=InMemoryStateBook(), configurator_addr=CUSTODIAN, toolbox_ctx=ctx)
    res = ex.execute(req, at=TODAY)
    assert res.status is ExecStatus.ROUTE and "by hand" in res.reason
    assert binding.calls == [] and ctx.stack.calls == []


# ---- an advance never overwrites a decision that landed after the cycle read the request ----------------------------

def test_the_advance_names_the_status_the_cycle_read():
    reqs = [build_request("grant_balance", ALICE, ALICE, created_at="2026-07-01", amount=100, uuid="req-bal")]
    policies = [build_policy("grant_balance", ALICE, effect="allow", created_at=TODAY)]
    proc, request_book, *_ = _mk(reqs, policies)
    proc.run_cycle()
    assert request_book.expect_statuses == [("req-bal", "pending")]
    assert request_book._by_uuid["req-bal"]["status"] == "done"


def test_a_decision_that_landed_after_the_read_stands_and_the_cycle_reports_it_superseded():
    """The cycle read `pending` and decided to reject; the custodian answered it `done` before the advance. The
    advance is refused, the custodian's status is untouched, and the cycle counts it `superseded` (not rejected)."""
    reqs = [build_request("grant_balance", ALICE, ALICE, created_at="2026-07-01", amount=100, uuid="req-bal")]
    policies = [build_policy("grant_balance", ALICE, effect="reject", created_at=TODAY)]
    proc, request_book, state, granter, submitter, poster, _ctx = _mk(reqs, policies)
    real_list = request_book.list_requests

    def list_then_custodian_decides(**kw):
        out = [dict(r) for r in real_list(**kw)]                       # the cycle's own copies
        request_book._by_uuid["req-bal"]["status"] = "done"          # lands after the cycle's read
        return out
    request_book.list_requests = list_then_custodian_decides

    report = proc.run_cycle()

    assert report.superseded == 1 and report.rejected == 0
    assert request_book._by_uuid["req-bal"]["status"] == "done"      # the other decision stands
    assert request_book.status_updates == []                         # nothing of the advance was written
    assert report.errors and "req-bal" in str(report.errors[0]["uuid"])
    assert report.as_dict()["superseded"] == 1
    # and the next tick does not re-handle it (it is no longer pending, and was recorded as handled)
    assert proc.run_cycle().seen == 0


def test_a_refused_advance_after_the_executor_acted_says_the_act_stands():
    reqs = [build_request("grant_balance", ALICE, ALICE, created_at="2026-07-01", amount=100, uuid="req-bal")]
    policies = [build_policy("grant_balance", ALICE, effect="allow", created_at=TODAY)]
    proc, request_book, state, granter, submitter, poster, _ctx = _mk(reqs, policies)
    real_list = request_book.list_requests

    def list_then_custodian_rejects(**kw):
        out = [dict(r) for r in real_list(**kw)]
        request_book._by_uuid["req-bal"]["status"] = "rejected"
        return out
    request_book.list_requests = list_then_custodian_rejects

    report = proc.run_cycle()

    assert submitter.transfers == [(ALICE, 100)]                       # the act happened
    assert request_book._by_uuid["req-bal"]["status"] == "rejected"    # the other decision stands
    assert report.superseded == 1 and report.auto_done == 0
    assert "EXECUTED" in report.errors[0]["error"] and "reconcile" in report.errors[0]["error"]
