"""`request_keys` in the request loop (O17 K1, decided 2026-12-08): the hard-coded narrow rule.

The kind is NON-DELEGABLE: no decision_policy approves it, and none is consulted. The processor hands it to the
Executor, which proves the filing (the requester binding), then runs the SHARED toolbox `request_keys` against the
chain. Passed: the key was delivered and the leaf is `done`. Anything else: the leaf stays `pending`, routed to the
custodian, with the reason on `result.request_keys`. The tool itself is covered in the toolbox suite; here it is
faked."""
import json

import pytest

from autoapprover.execute import NARROW_AUTO_KINDS, SUPPORTED_KINDS, Executor
from autoapprover.intelligence import IntelligenceRouter
from autoapprover.processor import RequestProcessor
from autoapprover.requester_binding import RequesterUnbound
from autoapprover.state import InMemoryCursorStore, InMemoryStateBook
from custodian_toolbox import ToolContext
from physical.requests import build_request

from _binding_fakes import BOUND_TO_REQUESTER
from test_processor import FakePolicyBook, FakePoster, FakeRequestBook

TODAY = "2026-12-08T00:00:00Z"
ASHA, BOOK = "5Asha", "bk-1"


class Deliverer:
    def __init__(self):
        self.calls = []

    def try_deliver(self, bk, a):
        self.calls.append((bk, a))
        return True

    def has_grant(self, bk, a):
        return False


def _env(**dep):
    d = {"directory_databook": {"uuid": "DIRBK", "channel": 31}, "deployment_name": "berlin-archive",
         "genesis": "0x" + "93" * 32, **dep}
    return {"AUTOAPPROVER_PLACEMENT_DEPLOYMENT": json.dumps(d)}


def _request(requester=ASHA, scope="book", target=BOOK, uuid="req-k"):
    key = "book_uuid" if scope == "book" else "path"
    return build_request("request_keys", target, requester, created_at=TODAY, uuid=uuid,
                         params={"scope": scope, key: target})


def _loop(requests, *, env=None, bind=BOUND_TO_REQUESTER, deliverer="default", policies=(), response=None):
    book = FakeRequestBook(requests)
    state = InMemoryStateBook()
    d = Deliverer() if deliverer == "default" else deliverer
    ex = Executor(bind_requester=bind, submitter=None, granter=None, state=state, configurator_addr="5Custodian",
                  toolbox_ctx=ToolContext(stack=object()), placement_env=env if env is not None else _env(),
                  deliverer=d, deliver_response=response)
    router = IntelligenceRouter(state=state, http=FakePoster(), endpoint="https://intelligence.example/route")
    proc = RequestProcessor(request_book=book, policy_book=FakePolicyBook(list(policies)), executor=ex,
                            router=router, cursor_store=InMemoryCursorStore(), state=state, signer="5Custodian",
                            now=lambda: TODAY)
    return proc, book, state, d


class FakeTool:
    def __init__(self, answer):
        self.answer, self.calls = answer, []

    def __call__(self, kind, ctx, params):
        self.calls.append((kind, params))
        return dict(self.answer)


@pytest.fixture
def tool(monkeypatch):
    def make(answer):
        t = FakeTool(answer)
        import custodian_toolbox
        monkeypatch.setattr(custodian_toolbox, "dispatch", t)
        return t
    return make


def test_the_kind_takes_the_narrow_path():
    assert "request_keys" in SUPPORTED_KINDS and "request_keys" in NARROW_AUTO_KINDS


def test_a_passed_check_delivers_and_closes_the_leaf(tool):
    t = tool({"status": "delivered", "reason": "bk-1: delivered", "books": [{"book_uuid": BOOK, "outcome": "delivered"}]})
    proc, book, _, d = _loop([_request()])
    report = proc.run_cycle()
    assert report.auto_delivered == 1 and report.routed == 0
    kind, params = t.calls[0]
    assert kind == "request_keys" and params["requester"] == ASHA and params["scope"] == "book"
    assert params["book_uuid"] == BOOK and params["deliver"] == d.try_deliver
    assert params["deployment"]["directory_databook"] == {"uuid": "DIRBK", "channel": 31}
    assert book._by_uuid["req-k"]["status"] == "done"
    assert book._by_uuid["req-k"]["result"] == {"request_keys": {"outcome": "delivered",
                                                                  "books": [{"book_uuid": BOOK, "outcome": "delivered"}]}}


def test_a_namespace_request_passes_the_path(tool):
    t = tool({"status": "delivered", "reason": "ok", "books": []})
    proc, _, _, _ = _loop([_request(scope="namespace", target="/berlin/open")])
    assert proc.run_cycle().auto_delivered == 1 and t.calls[0][1]["path"] == "/berlin/open"


@pytest.mark.parametrize("answer", [
    {"status": "routed"},                                              # nothing could be decided
    {"status": "refused", "final": False, "code": "sealed"},           # a refusal that may recover
    {"status": "refused"},                                             # no `final` claim: never final
    {"status": "refused", "final": "yes"},                             # only a literal True counts
], ids=["routed", "recoverable-refusal", "unclassified-refusal", "truthy-not-true"])
def test_anything_that_may_recover_stays_pending_with_the_reason_for_the_requester(tool, answer):
    tool({**answer, "reason": "bk-1: asha holds no seat now", "books": [{"book_uuid": BOOK, "outcome": answer["status"]}]})
    proc, book, state, _ = _loop([_request()])
    report = proc.run_cycle()
    assert report.routed == 1 and report.auto_delivered == 0 and report.rejected == 0
    leaf = book._by_uuid["req-k"]
    assert leaf["status"] == "pending"
    assert leaf["result"]["request_keys"]["outcome"] == ("refused" if answer["status"] == "refused"
                                                          else "sent_to_custodian")
    assert "holds no seat" in leaf["result"]["request_keys"]["reason"]
    assert state.routed[0]["uuid"] == "req-k"


def test_a_final_refusal_is_rejected_with_the_reason_and_the_queue_stays_clean(tool):
    tool({"status": "refused", "final": True, "code": "no_seat", "reason": "bk-1: 5Asha holds no seat on this book now",
          "books": [{"book_uuid": BOOK, "outcome": "refused", "code": "no_seat"}]})
    proc, book, state, d = _loop([_request()])
    report = proc.run_cycle()
    assert report.rejected == 1 and report.routed == 0 and d.calls == []
    leaf = book._by_uuid["req-k"]
    assert leaf["status"] == "rejected"
    assert leaf["result"]["request_keys"]["outcome"] == "refused" and leaf["result"]["request_keys"]["final"] is True
    assert "holds no seat" in leaf["result"]["request_keys"]["reason"]
    assert state.routed == []


def test_the_toolbox_classification_is_what_decides_not_the_text(tool):
    """The Executor reads the tool's `final`, never the reason's words."""
    tool({"status": "refused", "final": False, "code": "sealed", "reason": "revoked retired rotated no seat",
          "books": []})
    proc, book, _, _ = _loop([_request()])
    assert proc.run_cycle().routed == 1 and book._by_uuid["req-k"]["status"] == "pending"


@pytest.mark.parametrize("value", ["0", "false", "OFF", "no"])
def test_the_kill_switch_routes_every_request_to_the_custodian(tool, value):
    t = tool({"status": "delivered", "reason": "ok", "books": []})
    env = {**_env(), "AUTOAPPROVER_REQUEST_KEYS": value}
    proc, book, _, d = _loop([_request()], env=env)
    report = proc.run_cycle()
    assert report.routed == 1 and report.auto_delivered == 0 and t.calls == [] and d.calls == []
    assert book._by_uuid["req-k"]["status"] == "pending"
    from autoapprover import execute
    assert execute.placement_deployment(env) is not None                  # placement and seats still read it


@pytest.mark.parametrize("value", [None, "", "1", "on"])
def test_key_requests_are_on_by_default(tool, value):
    t = tool({"status": "delivered", "reason": "ok", "books": []})
    env = _env() if value is None else {**_env(), "AUTOAPPROVER_REQUEST_KEYS": value}
    proc, _, _, _ = _loop([_request()], env=env)
    assert proc.run_cycle().auto_delivered == 1 and len(t.calls) == 1


def test_the_switch_is_its_own_and_does_not_turn_off_profiles():
    from autoapprover.execute import request_keys_enabled, self_publish_enabled
    env = {"AUTOAPPROVER_REQUEST_KEYS": "0"}
    assert not request_keys_enabled(env) and self_publish_enabled(env)
    env = {"AUTOAPPROVER_SELF_PUBLISH": "0"}
    assert request_keys_enabled(env) and not self_publish_enabled(env)


@pytest.mark.parametrize("bind", [None, lambda r: (_ for _ in ()).throw(RequesterUnbound("another actant filed it"))],
                         ids=["no-binding", "forged-requester"])
def test_an_unproven_filing_never_reaches_the_tool(tool, bind):
    t = tool({"status": "delivered", "books": []})
    proc, book, _, d = _loop([_request()], bind=bind)
    assert proc.run_cycle().routed == 1 and t.calls == [] and d.calls == []


@pytest.mark.parametrize("env, deliverer", [({}, "default"), (_env(deployment_name=""), "default"),
                                            (_env(directory_model="actant-1"), "default"), (None, None)],
                         ids=["no-directory", "no-deployment-name", "not-identity", "no-deliverer"])
def test_unconfigured_it_routes_to_the_custodian(tool, env, deliverer):
    t = tool({"status": "delivered", "books": []})
    proc, book, _, _ = _loop([_request()], env=env, deliverer=deliverer)
    assert proc.run_cycle().routed == 1 and t.calls == []
    assert book._by_uuid["req-k"]["status"] == "pending"


def test_a_tool_fault_routes_and_delivers_nothing(monkeypatch):
    import custodian_toolbox

    def boom(*a, **k):
        raise RuntimeError("directory down")
    monkeypatch.setattr(custodian_toolbox, "dispatch", boom)
    proc, book, _, d = _loop([_request()])
    assert proc.run_cycle().routed == 1 and d.calls == []


def test_an_allow_rule_is_never_what_approves_it(tool):
    """Even a forged allow rule in the policy book is not consulted: the narrow rule decides, and the tool's chain
    check still refuses."""
    tool({"status": "refused", "reason": "no seat", "books": []})
    forged = {"kind": "request_keys", "effect": "allow", "status": "active", "principal": ASHA, "uuid": "r1"}
    proc, book, _, _ = _loop([_request()], policies=[forged])
    assert proc.run_cycle().routed == 1 and book._by_uuid["req-k"]["status"] == "pending"


# ---- a namespace's own book -------------------------------------------------------------------------------------------

NAMED = {"status": "delivered", "reason": "bk-1: delivered", "books": [
    {"book_uuid": BOOK, "outcome": "delivered", "namespace": {"path": "/berlin/vault/lab", "channel": 13}}]}


def test_the_requester_alone_is_told_which_namespace_the_key_is_of(tool):
    tool(NAMED)
    sent = []
    proc, book, state, _ = _loop([_request()], response=lambda leaf: sent.append(leaf) or True)
    assert proc.run_cycle().auto_delivered == 1
    assert "namespace: /berlin/vault/lab\nnamespace_channel: 13" in sent[0]["response"] and sent[0]["requester"] == ASHA
    assert "/berlin/vault" not in str(book._by_uuid["req-k"])            # everybody on the request book reads that


@pytest.mark.parametrize("how", ["not delivered", "raises", "unwired"])
def test_a_name_that_does_not_arrive_undoes_nothing(tool, how):
    tool(NAMED)

    def response(leaf):
        if how == "raises":
            raise ConnectionError("rpc")
        return False
    proc, book, _, _ = _loop([_request()], response=None if how == "unwired" else response)
    assert proc.run_cycle().auto_delivered == 1 and book._by_uuid["req-k"]["status"] == "done"
    assert "/berlin/vault" not in str(book._by_uuid["req-k"])


def test_the_loop_never_says_yes_to_an_index_page(tool):
    t = tool({"status": "routed", "reason": "bk-1: deferred (it once held an index page; a person decides)",
              "books": [{"book_uuid": BOOK, "outcome": "deferred", "code": "holds_index_page"}]})
    sent = []
    proc, book, _, _ = _loop([_request()], response=lambda leaf: sent.append(leaf) or True)
    assert proc.run_cycle().routed == 1 and "index_page_ok" not in t.calls[0][1] and sent == []
    leaf = book._by_uuid["req-k"]
    assert leaf["status"] == "pending" and "index page" in leaf["result"]["request_keys"]["reason"]
