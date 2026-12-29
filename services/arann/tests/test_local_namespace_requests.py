"""NS1c (docs/entities-and-namespace-projects-plan.md §A.2, §A.3; Q-A3, D13): the local custodian's inbox approves a
FILED `create_namespace` and a filed `create_book` that names a namespace and NO project, by the custodian's own hand.

Both are carried out with the custodian toolbox's own tool (`create_namespace`, `create_book`), never through the
processor's Executor: the Executor routes a projectless book (Q-A3) and its `own_namespace_only` limit (D13) is a
standing rule's, not a human's. Each is first proven filed by its requester, recorded as BEGUN before the tool runs
and EXECUTED after it, and its status filed on the request (the leaf moves). The standing path stays walled: the
processor never auto-approves either (`physical.policy.is_non_delegable`), so only a request it ROUTED is answered."""
import inspect
from types import SimpleNamespace

import pytest

from arann import toolbox as tb
from test_local_requests import REQ, Book

CUSTODIAN = "5C"
NS_REQ = {**REQ, "uuid": "eeee1111-2222-4333-8444-555566667777", "kind": "create_namespace", "target": "/entities",
          "params": {"display": "Entities", "sealed": False, "admin": True}}
BOOK_REQ = {**REQ, "uuid": "ffff1111-2222-4333-8444-555566667777", "kind": "create_book", "target": "team-volume",
            "params": {"namespace": "/team", "purpose": "data"}}
PROJECT_IN_NS = {**BOOK_REQ, "uuid": "abab1111-2222-4333-8444-555566667777",
                 "params": {"namespace": "/team", "project_id": "films", "purpose": "data"}}
PLAIN_BOOK = {**REQ, "uuid": "cdcd1111-2222-4333-8444-555566667777", "kind": "create_book",
              "params": {"project_id": "films"}}

NS_DONE = {"tool": "create_namespace", "status": "done", "path": "/entities", "channel_id": 21, "book_uuid": "bk-ns",
           "parent_channel": None, "admin_seated": True, "request_uuid": NS_REQ["uuid"]}
BOOK_DELIVERED = {"tool": "create_book", "status": "delivered", "book": {"book_uuid": "bk-41", "channel_id": 41},
                  "namespace": "/team", "namespace_channel": 7, "project": None}


class MovingBook(Book):
    """The request book: a filed status MOVES the leaf (a done request leaves the open list), as the real one does."""

    def update_request_status(self, uuid, status, *, created_at, signer, committed_at, result=None, expect_status=None):
        super().update_request_status(uuid, status, created_at=created_at, signer=signer, committed_at=committed_at,
                                      result=result)
        for r in self.reqs:
            if r["uuid"] == uuid:
                r["status"] = status
                r["result"] = {**(r.get("result") or {}), **(result or {})}


class NeverExecutor:
    """The processor's Executor: these requests must never reach it."""

    def execute(self, req, *, at):
        raise AssertionError(f"the Executor ran a by-hand request: {req.get('kind')}")


def inbox(tmp_path, reqs, results=None, bound=True, routed=None, response=lambda answered: True):
    calls = []
    book = MovingBook([dict(r, params=dict(r.get("params") or {})) for r in reqs])

    def dispatch(name, ctx, params):
        calls.append((name, params))
        res = (results or {}).get(name)
        if isinstance(res, BaseException):
            raise res
        return dict(res if res is not None else {"status": "done"})

    def bind(req):
        if not bound:
            raise RuntimeError("no signed commit by the requester at that leaf")
        return req["requester"]
    r = tb.Requests(request_book="req-book", request_channel=4, custodian=CUSTODIAN, inventory_book="inv",
                    inventory_channel=3, keyring_path="/k.json", state_dir=str(tmp_path / "t"),
                    now=lambda: "2026-12-06T05:00:00Z", build=lambda ctx: (book, NeverExecutor()),
                    routed=(lambda: routed) if routed is not None else (lambda: {q["uuid"]: "by hand" for q in reqs}),
                    dispatch=dispatch, seams=lambda ctx, b: {"bind": bind, "key": "K", "response": response})
    return r, calls, book


CTX = SimpleNamespace(signer="the-wallet-signer")


class ProcessDied(BaseException):
    """The process dying mid-tool. A BaseException (as KeyboardInterrupt is, so `except Exception` never swallows it)
    but not KeyboardInterrupt itself: a broken guard then shows as an ordinary failure, not an aborted pytest run."""


# ---- the inbox shows where each asks to live ------------------------------------------------------------------

def test_the_inbox_shows_the_namespace_and_says_plainly_when_a_book_has_no_project(tmp_path):
    r, _, _ = inbox(tmp_path, [NS_REQ, BOOK_REQ, PROJECT_IN_NS, PLAIN_BOOK])
    rows = {x["uuid"]: x for x in r.requests(None, {})["requests"]}
    ns, book, both, plain = (rows[q["uuid"]] for q in (NS_REQ, BOOK_REQ, PROJECT_IN_NS, PLAIN_BOOK))
    assert (ns["approvable"], ns["by_hand"], ns["namespace"]) == (True, True, "/entities")
    assert (book["approvable"], book["by_hand"], book["namespace"], book["project"], book["no_project"]) == (
        True, True, "/team", None, True)
    assert (both["by_hand"], both["namespace"], both["project"], both["no_project"]) == (True, "/team", "films", False)
    assert (plain["by_hand"], plain["project"], plain["no_project"]) == (False, "films", False)
    assert "namespace" not in plain


# ---- create_namespace -------------------------------------------------------------------------------------------

def test_a_filed_create_namespace_is_made_by_the_toolbox_tool_and_its_status_filed(tmp_path):
    r, calls, book = inbox(tmp_path, [NS_REQ], results={"create_namespace": NS_DONE})
    out = r.approve_request(CTX, {"uuid": NS_REQ["uuid"]})
    (name, p), = calls
    assert name == "create_namespace"
    # exactly the request's own fields, keyed on the request (a re-run adopts), signed by this custodian
    assert (p["path"], p["display"], p["sealed"], p["admin"]) == ("/entities", "Entities", False, True)
    assert (p["request_uuid"], p["requester"], p["configurator"]) == (NS_REQ["uuid"], "5Member", CUSTODIAN)
    assert (p["inventory_book_uuid"], p["inventory_channel"], p["custody_book_uuid"], p["keyring_path"]) == (
        "inv", 3, "inv", "/k.json")
    assert out["status"] == "done" and out["result"]["channel_id"] == 21 and out["result"]["admin_seated"] is True
    (uuid, status, signer, _at, result), = book.updates
    assert (uuid, status, signer, result["path"]) == (NS_REQ["uuid"], "done", "the-wallet-signer", "/entities")
    assert book.list_requests(status="pending") == []                   # the leaf moved: it is answered
    assert r._state(NS_REQ["uuid"])["recorded"]


def test_a_refused_create_namespace_stays_open_and_nothing_is_recorded(tmp_path):
    refused = {"tool": "create_namespace", "status": "routed", "reason": "/entities is already a namespace"}
    r, calls, book = inbox(tmp_path, [NS_REQ], results={"create_namespace": refused})
    with pytest.raises(RuntimeError, match="already a namespace"):
        r.approve_request(CTX, {"uuid": NS_REQ["uuid"]})
    assert book.updates == [] and r._state(NS_REQ["uuid"]) == {}
    assert book.list_requests(status="pending")[0]["uuid"] == NS_REQ["uuid"]


# ---- create_book in a namespace, no project ---------------------------------------------------------------------

def test_what_the_tool_says_about_a_seat_in_a_sealed_namespace_reaches_the_person(tmp_path):
    said = "the custodian HOLDS A SEAT on sealed namespace ch7"
    r, _calls, _book = inbox(tmp_path, [BOOK_REQ], results={"create_book": {**BOOK_DELIVERED, "sealed_seat": said}})
    assert said in r.approve_request(CTX, {"uuid": BOOK_REQ["uuid"]})["note"]


def test_a_filed_namespace_only_create_book_is_made_by_hand_and_never_by_the_executor(tmp_path):
    r, calls, book = inbox(tmp_path, [BOOK_REQ], results={"create_book": BOOK_DELIVERED})
    out = r.approve_request(CTX, {"uuid": BOOK_REQ["uuid"]})      # NeverExecutor would fail the test
    (name, p), = calls
    assert name == "create_book"
    assert (p["requester"], p["namespace"], p["purpose"], p["request_uuid"]) == (
        "5Member", "/team", "data", BOOK_REQ["uuid"])
    assert "owning_project" not in p                                 # no project: none invented
    assert p["own_namespace_only"] is False                         # a human approval: D13's limit is a rule's
    assert p["sealed_namespace_ok"] is True                         # and a person's: it may list a book inside a seal
    assert p["deliver"] == "K" and p["configurator"] == CUSTODIAN
    assert out["status"] == "done" and out["result"]["book_uuid"] == "bk-41" and out["result"]["project"] is None
    (_u, status, _s, _a, result), = book.updates
    assert status == "done" and result["namespace_channel"] == 7 and result["channel_id"] == 41


def test_a_book_with_a_project_in_a_namespace_is_also_the_custodians_without_the_own_namespace_limit(tmp_path):
    r, calls, _ = inbox(tmp_path, [PROJECT_IN_NS], results={"create_book": {**BOOK_DELIVERED, "project": "films"}})
    r.approve_request(CTX, {"uuid": PROJECT_IN_NS["uuid"]})
    (_n, p), = calls
    assert p["owning_project"] == "films" and p["own_namespace_only"] is False


def test_a_key_not_yet_delivered_leaves_it_in_progress_and_says_what_to_do(tmp_path):
    r, _, book = inbox(tmp_path, [BOOK_REQ], results={"create_book": {**BOOK_DELIVERED, "status": "in_progress"}})
    out = r.approve_request(CTX, {"uuid": BOOK_REQ["uuid"]})
    assert out["status"] == "in_progress" and "give them access" in out["note"]
    assert book.updates[0][1] == "in_progress"


def test_a_book_asking_for_the_drive_is_refused_here_before_anything_is_begun(tmp_path):
    drive = {**BOOK_REQ, "params": {**BOOK_REQ["params"], "drive": True}}
    r, calls, book = inbox(tmp_path, [drive])
    with pytest.raises(ValueError, match="drive"):
        r.approve_request(CTX, {"uuid": drive["uuid"]})
    assert calls == [] and book.updates == [] and r._state(drive["uuid"]) == {}


@pytest.mark.parametrize("ref", ["project_uuid", "app_uuid"])
def test_a_namespace_book_naming_its_project_only_by_uuid_is_refused_before_anything_is_begun(tmp_path, ref):
    from physical.app_registry import project_uuid
    by_uuid = {**BOOK_REQ, "params": {"namespace": "/team", ref: project_uuid("films"), "purpose": "data"}}
    r, calls, book = inbox(tmp_path, [by_uuid], results={"create_book": BOOK_DELIVERED})
    with pytest.raises(ValueError, match="only by uuid"):
        r.approve_request(CTX, {"uuid": by_uuid["uuid"]})
    assert calls == [] and book.updates == [] and r._state(by_uuid["uuid"]) == {}
    assert book.list_requests(status="pending")[0]["uuid"] == by_uuid["uuid"]      # still open


@pytest.mark.parametrize("req", [NS_REQ, BOOK_REQ])
def test_a_request_not_filed_by_its_requester_is_not_carried_out(tmp_path, req):
    r, calls, book = inbox(tmp_path, [req], bound=False)
    with pytest.raises(ValueError, match="cannot be shown"):
        r.approve_request(CTX, {"uuid": req["uuid"]})
    assert calls == [] and book.updates == []


@pytest.mark.parametrize("req", [NS_REQ, BOOK_REQ])
def test_only_a_request_the_processor_routed_is_answered_here(tmp_path, req):
    """The standing path stays walled: the processor never carries these out itself, and this inbox never acts on
    one the processor has not routed to the custodian."""
    r, calls, _ = inbox(tmp_path, [req], routed={})
    with pytest.raises(ValueError, match="has not routed"):
        r.approve_request(CTX, {"uuid": req["uuid"]})
    assert calls == []


def test_a_status_that_failed_to_record_is_recorded_and_the_tool_not_run_again(tmp_path):
    class FailingOnce(MovingBook):
        fail = True

        def update_request_status(self, *a, **k):
            if self.fail:
                self.fail = False
                raise RuntimeError("not signed: refused in the wallet")
            return super().update_request_status(*a, **k)
    r, calls, _ = inbox(tmp_path, [NS_REQ], results={"create_namespace": NS_DONE})
    book = FailingOnce([dict(NS_REQ)])
    r._build = lambda ctx: (book, NeverExecutor())
    with pytest.raises(RuntimeError, match="refused in the wallet"):
        r.approve_request(CTX, {"uuid": NS_REQ["uuid"]})
    assert r.requests(None, {})["requests"][0]["approval"] == "executed"
    r.approve_request(CTX, {"uuid": NS_REQ["uuid"]})
    assert len(calls) == 1 and book.updates[0][1] == "done"


def test_an_approval_that_never_reported_back_needs_approve_again(tmp_path):
    r, calls, _ = inbox(tmp_path, [BOOK_REQ], results={"create_book": ProcessDied()})
    with pytest.raises(ProcessDied):
        r.approve_request(CTX, {"uuid": BOOK_REQ["uuid"]})
    with pytest.raises(ValueError, match="approve again"):
        r.approve_request(CTX, {"uuid": BOOK_REQ["uuid"]})
    r2, calls2, _ = inbox(tmp_path, [BOOK_REQ], results={"create_book": BOOK_DELIVERED})
    assert r2.approve_request(CTX, {"uuid": BOOK_REQ["uuid"], "again": True})["status"] == "done"
    assert calls2[0][1]["request_uuid"] == BOOK_REQ["uuid"]         # the same key: the tool adopts what it made


# ---- the params are ones the real tools take ---------------------------------------------------------------------

@pytest.mark.parametrize("req, results", [(NS_REQ, {"create_namespace": NS_DONE}),
                                          (BOOK_REQ, {"create_book": BOOK_DELIVERED}),
                                          (PROJECT_IN_NS, {"create_book": BOOK_DELIVERED})])
def test_every_param_handed_to_the_tool_is_one_the_registered_tool_accepts(tmp_path, req, results):
    from custodian_toolbox.registry import TOOLS
    r, calls, _ = inbox(tmp_path, [req], results=results)
    r.approve_request(CTX, {"uuid": req["uuid"]})
    (name, p), = calls
    inspect.signature(TOOLS[name]).bind(object(), **p)              # TypeError on any name the tool does not take


# ---- the walls this rests on -------------------------------------------------------------------------------------

@pytest.mark.parametrize("req", [NS_REQ, BOOK_REQ])
def test_no_standing_rule_reaches_either(req):
    from physical.policy import build_policy, is_non_delegable, match_policy
    rule = build_policy(req["kind"] if req["kind"] != "create_namespace" else "create_book", "5Member",
                        effect="allow", created_at="2026-12-06T00:00:00Z")
    assert is_non_delegable(req) and match_policy([rule], req, today="2026-12-06") is None


def test_the_processors_own_executor_routes_a_namespace_only_book():
    from autoapprover.execute import ExecStatus, Executor
    ex = Executor(bind_requester=lambda q: q["requester"], submitter=None, granter=None, state=None,
                  configurator_addr=CUSTODIAN, toolbox_ctx=None)
    res = ex.execute(BOOK_REQ, at="2026-12-06")
    assert res.status is ExecStatus.ROUTE and "by hand" in res.reason


def test_the_local_approver_is_given_the_request_book_and_the_directory(tmp_path, monkeypatch):
    """Without them, an approved ask could hand out everyone's correspondence, or a seat on /directory."""
    import autoapprover.api as api
    import autoapprover.execute as execute
    import autoapprover.live as live
    import autoapprover.requester_binding as binding
    got = {}
    monkeypatch.setattr(execute, "Executor", lambda **kw: got.update(kw))
    monkeypatch.setattr(api, "keyring_label_resolvers", lambda *_a: (None, None))
    for name in ("KeyDeliverer", "SubstrateChainSubmitter"):
        monkeypatch.setattr(live, name, lambda *_a, **_k: None)
    monkeypatch.setattr(live, "StackBookGranter", lambda *_a, **kw: got.update(granter_ch1=kw["ch1_channel"]))
    monkeypatch.setattr(binding, "BookRequesterBinding", lambda *_a, **_k: None)
    r, _, _ = inbox(tmp_path, [])
    monkeypatch.setattr(type(r), "_verify", lambda self: None)
    raw = SimpleNamespace(conversation_book=lambda *_a: None, repository=None, mnembook=None)
    book = SimpleNamespace(book_uuid="req-book", channel_id=4)
    r._executor(SimpleNamespace(stack=SimpleNamespace(raw=raw), signer=None), book)
    assert got["request_book"] is book
    assert got["by_hand"] is True      # a person approves each one: a book with no namespace is still theirs to allow
    assert got["granter_ch1"] == got["seat_channel"] == r.inv_ch         # where each operator's own book is listed
    # the file `Admissions` writes, as `Admissions` names it
    adm = tb.Admissions(intake=None, deployment="d", dep={}, custodian=CUSTODIAN, state_dir=r.state_dir)
    assert execute.seat_deployment(got["directory_env"]) is None                       # no directory made yet
    with open(adm._dir_path(), "w") as f:
        f.write('{"uuid": "bk-dir", "channel": 30}')
    assert execute.seat_deployment(got["directory_env"])["directory_databook"]["channel"] == 30
