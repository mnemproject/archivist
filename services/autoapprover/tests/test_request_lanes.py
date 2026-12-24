"""An operator's own request book beside the shared one (docs/design/request-books-post-quantum.md, RB2b): an ask is proven,
settled and named in the book it was filed in, and what limits the custodian's hand is shared by them all."""
import json

import pytest
from fastapi.testclient import TestClient

from _binding_fakes import BOUND_TO_REQUESTER
from autoapprover.api import create_app
from autoapprover.execute import ExecStatus, Executor
from autoapprover.intelligence import IntelligenceRouter
from autoapprover.processor import RequestProcessor
from autoapprover.request_lanes import own_lane
from autoapprover.requester_binding import RequesterUnbound
from autoapprover.state import InMemoryCursorStore, InMemoryStateBook, build_seal_task
from content.commit import commit_uuid
from physical.policy import build_policy
from physical.requests import build_request, shard_path
from test_processor import (CUSTODIAN, FakeBookGranter, FakeChainSubmitter, FakePolicyBook, FakePoster,
                            FakeRequestBook)

ALICE, MALLORY = "5Alice", "5Mallory"
DAY = "2026-07-10T09:00:00Z"
U1, U2 = "0000aaaa-0000-4000-8000-000000000001", "0000aaaa-0000-4000-8000-000000000002"


def _verify(address, message, sig):
    return sig == f"sig-by-{address}"


class Book(FakeRequestBook):
    """A request book with the parts the requester check reads: a tree, a store, a commit per filing."""
    key = b"k"

    def __init__(self, uuid, channel, requests=(), signer=ALICE):
        super().__init__(list(requests))
        self.book_uuid, self.channel_id, self._tree, self.archiver, self.store = uuid, channel, self, self, self
        self.objects = {}
        for r in requests:
            path = shard_path(r["created_at"], r["uuid"])
            self.objects[f"leaf-{r['uuid']}"] = json.dumps(r).encode()
            self.objects[f"commit-{uuid}-{r['uuid']}"] = json.dumps({
                "uuid": commit_uuid(uuid, 1), "seq": 1, "signer": signer, "signature": f"sig-by-{signer}",
                "documents": [{"path": path, "kuri": f"leaf-{r['uuid']}", "change": "added"}]}).encode()

    def leaf_map(self):
        return {shard_path(r["created_at"], r["uuid"]): f"leaf-{u}" for u, r in self._by_uuid.items()}

    def retrieve_leaf(self, kuri, *, key):
        return self.objects[kuri]

    def get(self, kuri):
        return self.objects[kuri]


def _ask(uuid=U1, kind="grant_balance", who=ALICE, **kw):
    kw = kw or ({"amount": 10} if kind == "grant_balance" else {})
    return build_request(kind, who, who, created_at=DAY, uuid=uuid, **kw)


def _loop(shared, *own, tmp_path, listed=None, policies=None, **executor):
    state, poster = InMemoryStateBook(), FakePoster()
    books = {b.book_uuid: b for b in (shared, *own)}
    ex = Executor(bind_requester=BOUND_TO_REQUESTER, submitter=FakeChainSubmitter(), granter=FakeBookGranter(),
                  state=state, configurator_addr=CUSTODIAN, request_book=shared, **executor)

    def row_of(book, path):
        kuri = books[book].leaf_map()[path]
        return {"kuri": kuri, "created_commit": f"commit-{book}-{kuri.removeprefix('leaf-')}"}
    lanes = [own_lane(b, shared=ex, row_of=row_of, verify=_verify, custodian=CUSTODIAN,
                      cursor_db_path=str(tmp_path / "c.sqlite")) for b in own]
    proc = RequestProcessor(
        request_book=shared, executor=ex, cursor_store=InMemoryCursorStore(), state=state, signer=CUSTODIAN,
        policy_book=FakePolicyBook(policies if policies is not None else [
            build_policy("grant_balance", ALICE, effect="allow", created_at="2026-07-01", uuid="p")]),
        router=IntelligenceRouter(state=state, http=poster, endpoint="https://i.example/route"),
        now=lambda: "2026-07-20", more_lanes=lambda: lanes)
    proc.poster, proc.lanes = poster, lanes
    return proc, state, ex


def test_an_ask_is_proven_from_its_own_books_commits(tmp_path):
    """Mallory files an ask in Alice's name in Mallory's own book. The shared book's check would not see it."""
    good, forged = Book("OWN-A", 5, [_ask(U1)]), Book("OWN-M", 6, [_ask(U2)], signer=MALLORY)
    proc, state, ex = _loop(Book("SHARED", 4), good, forged, tmp_path=tmp_path)
    report = proc.run_cycle()
    assert report.auto_done == 1 and ex._submitter.transfers == [(ALICE, 10)]
    assert good._by_uuid[U1]["status"] == "done" and forged._by_uuid[U2]["status"] == "pending"
    assert [(e["uuid"], e["request_book"]) for e in state.routed] == [(U2, "OWN-M")]
    assert MALLORY in state.routed[0]["route_reason"]


def test_a_filing_in_one_book_proves_nothing_in_another(tmp_path):
    own = Book("OWN-A", 5, [_ask(U1)])
    proc, _state, _ex = _loop(Book("SHARED", 4), own, tmp_path=tmp_path)
    own.objects[f"commit-OWN-A-{U1}"] = Book("SHARED", 4, [_ask(U1)]).objects[f"commit-SHARED-{U1}"]
    with pytest.raises(RequesterUnbound, match="not written to this request book"):
        proc.lanes[0].executor._bind_requester(_ask(U1))


@pytest.mark.parametrize("kind", ["update_whoami", "confirm_machine"])
def test_a_tool_that_settles_its_own_leaf_is_given_the_asks_book(tmp_path, monkeypatch, kind):
    import custodian_toolbox
    calls = []
    monkeypatch.setattr(custodian_toolbox, "dispatch", lambda k, ctx, params: (calls.append(params), {"status": "done"})[1])
    monkeypatch.setattr("autoapprover.execute.self_publish_enabled", lambda env: True)
    monkeypatch.setattr("autoapprover.execute.machine_invites_enabled", lambda env: True)
    monkeypatch.setattr(Executor, "_profile_deployment", lambda self: ("DIR", {}, None))
    monkeypatch.setattr(Executor, "_stack", lambda self: object())
    monkeypatch.setattr(Executor, "_learn_directory_key", lambda self, stack, dep: None)
    shared, own = Book("SHARED", 4), Book("OWN-A", 5, [_ask(U1)])
    proc, _state, ex = _loop(shared, own, tmp_path=tmp_path, toolbox_ctx=object())
    call = {"update_whoami": "_update_whoami", "confirm_machine": "_machine_invite"}[kind]
    for executor in (proc.lanes[0].executor, ex):
        assert getattr(executor, call)({"kind": kind, "uuid": U1}, at=DAY).status is ExecStatus.SETTLED
    assert [(c["request_book"], c["request_channel"], c["live_book"]) for c in calls] == [
        ("OWN-A", 5, own), ("SHARED", 4, shared)]


def test_limits_are_shared_and_a_restore_stays_in_the_shared_book(tmp_path):
    restorer = type("R", (), {"execute": lambda self, request, at: pytest.fail("the shared book's lane was asked")})()
    ledger = object()
    proc, _state, ex = _loop(Book("SHARED", 4), Book("OWN-A", 5, [_ask(U1)]), tmp_path=tmp_path, restorer=restorer,
                             top_up_ledger=ledger, top_up_floor=7)
    own = proc.lanes[0].executor
    assert own._top_up_ledger is ledger and own._top_up_floor == 7 and own._submitter is ex._submitter
    own._bind_requester = lambda request: ALICE
    out = own.execute({"kind": "restore", "uuid": U1, "requester": ALICE}, at=DAY)
    assert out.status is ExecStatus.ROUTE and "shared request book" in out.reason
    assert ex._restorer is restorer and ex._own_book is None          # and the shared executor is as it was
    with pytest.raises(ValueError):
        ex.for_book(Book(None, 5), bind_requester=lambda r: ALICE)
    with pytest.raises(ValueError):
        ex.for_book(Book("OWN-B", 5), bind_requester=None)


def test_every_record_names_an_own_book_and_the_shared_ones_read_as_before(tmp_path):
    shared = Book("SHARED", 4, [_ask(U1, "revoke_address")])
    own = Book("OWN-A", 5, [_ask(U1, "revoke_address"), _ask(U2)])
    proc, state, _ex = _loop(shared, own, tmp_path=tmp_path)
    own.update_request_status = lambda *a, **kw: (_ for _ in ()).throw(OSError("disk"))
    report = proc.run_cycle()
    assert [e.get("request_book") for e in state.routed] == [None, "OWN-A"]
    assert ["request_book" in p[1] for p in proc.poster.posts] == [False, True]
    assert [len(d) for d in report.decisions] == [3, 4, 4] and {d[3] for d in report.decisions[1:]} == {"OWN-A"}
    assert report.errors == [{"uuid": U2, "request_book": "OWN-A", "error": "disk"}]
    task = dict(book_uuid="B", tier="reader", grant_block=None, key_custody_ref=None, at=DAY)
    assert "request_book" not in build_seal_task(_ask(), **task)
    assert build_seal_task(_ask(), **task, request_book="OWN-A")["request_book"] == "OWN-A"


@pytest.mark.parametrize("claimed,done", [([U1], ["OWN-A"]), ([("OWN-A", U1)], ["SHARED"]), ([U1, ("OWN-A", U1)], [])])
def test_a_claimed_ask_is_claimed_in_one_book(tmp_path, claimed, done):
    shared, own = Book("SHARED", 4, [_ask(U1)]), Book("OWN-A", 5, [_ask(U1)])
    proc, _state, _ex = _loop(shared, own, tmp_path=tmp_path)
    proc._delegated_asks_drain = lambda: {"mode": "live", "claimed": claimed}
    proc.run_cycle()
    assert [b.book_uuid for b in (shared, own) if b._by_uuid[U1]["status"] == "done"] == done


@pytest.mark.parametrize("claim", [["OWN-A", U1], ("OWN-A",), ("OWN-A", None), 7, "", None])
def test_a_claim_that_cannot_be_read_holds_every_ask(tmp_path, claim):
    """The lane may have answered it already. Ignoring the claim would carry the ask out twice."""
    shared, own = Book("SHARED", 4, [_ask(U2)]), Book("OWN-A", 5, [_ask(U1)])
    proc, _state, ex = _loop(shared, own, tmp_path=tmp_path)
    proc._delegated_asks_drain = lambda: {"mode": "live", "claimed": [claim]}
    report = proc.run_cycle()
    assert ex._submitter.transfers == [] and report.deferred == 2 and "could not be read" in report.errors[0]["error"]
    proc._delegated_asks_drain = lambda: {"mode": "live", "claimed": [U2, U2]}      # said twice is still readable
    assert proc.run_cycle().auto_done == 1 and own._by_uuid[U1]["status"] == "done"


def test_health_shows_each_books_place(tmp_path):
    proc, state, _ex = _loop(Book("SHARED", 4), Book("OWN-A", 5, [_ask(U1)]), tmp_path=tmp_path)
    health = lambda: TestClient(create_app(proc, state, InMemoryCursorStore())).get("/healthz").json()  # noqa: E731
    assert "request_books" not in health()
    proc.run_cycle()
    proc.run_cycle()                                    # an idle cycle keeps it
    assert health()["request_books"] == {"OWN-A": {"uuid": U1, "created_at": DAY}}
    proc.lanes.clear()                                  # taken off the list
    proc.run_cycle()
    assert "request_books" not in health()
