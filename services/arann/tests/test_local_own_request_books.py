"""The local inbox over EVERY request book (docs/design/request-books-post-quantum.md, RB2d): an ask in an operator's own
book is listed, answered and recorded in that book, and nothing said about it touches the shared one."""
from types import SimpleNamespace

import pytest

from arann import toolbox as tb
from test_local_requests import REQ, STATE, Book, Executor, _state, requests  # noqa: F401 — the state folder fixture

OWN, OTHER = "0a0a0a0a-0000-5000-8000-000000000001", "0b0b0b0b-0000-5000-8000-000000000002"
CTX = SimpleNamespace(signer="w")
U = REQ["uuid"]


class World:
    def __init__(self, own_status="delivered", state="active", routed=True, shared=(REQ,)):
        self.shared, self.own = Book(shared), Book([REQ])                       # the SAME uuid in both books
        self.ex_shared, self.ex_own = Executor("delivered"), Executor(own_status)
        self.r = requests(self.shared, self.ex_shared, routed={**({(OWN, U): "no rule"} if routed else {}), U: "shared why"})
        self.books = [{"uuid": OWN, "channel": 40, "operator_address": "5Alice", "state": state,
                       "build": lambda _ctx: (self.own, self.ex_own)}]
        self.r._own_books = lambda _ctx: self.books

    def row(self, book=OWN):
        return next(r for r in self.r.requests(None, {})["requests"] if r.get("request_book") == book)


def test_the_inbox_lists_every_book_and_says_which(tmp_path):
    w = World()
    shared, own = w.r.requests(None, {})["requests"]
    assert "request_book" not in shared and shared["why"] == "shared why"
    assert (own["request_book"], own["operator"], own["why"], own["waits_for_you"]) == (OWN, "5Alice", "no rule", True)
    assert "rotated" not in own and shared["digest"] != own["digest"]


def test_an_approval_runs_and_is_recorded_in_the_asks_own_book():
    w = World()
    out = w.r.approve_request(CTX, {"uuid": U, "request_book": OWN, "digest": w.row()["digest"]})
    assert out["status"] == "done" and w.ex_own.ran and w.own.updates[0][:2] == (U, "done")
    assert w.ex_shared.ran == [] and w.shared.updates == []
    assert w.r._state(U) == {} and w.row(None)["approval"] is None            # the shared twin is not "executed"
    w.r.approve_request(CTX, {"uuid": U})
    assert w.ex_shared.ran and w.shared.updates


def test_an_act_that_does_not_name_the_book_it_saw_is_refused():
    """An older console sends no `request_book`: the digest of the own book's ask is not the shared twin's."""
    w = World()
    with pytest.raises(ValueError, match="changed since you looked"):
        w.r.approve_request(CTX, {"uuid": U, "digest": w.row()["digest"]})
    with pytest.raises(ValueError, match="not a request book of this archive"):
        w.r.approve_request(CTX, {"uuid": U, "request_book": OTHER})
    assert w.ex_shared.ran == w.ex_own.ran == []


def test_what_the_processor_routed_from_one_book_says_nothing_of_the_other():
    w = World(routed=False)
    w.r._routed = lambda: {U: "shared why", (OTHER, U): "another operator's"}
    assert w.row()["waits_for_you"] is False
    with pytest.raises(ValueError, match="has not routed"):
        w.r.approve_request(CTX, {"uuid": U, "request_book": OWN})


@pytest.mark.parametrize("kind", ["grant_read", "discover"])
def test_nothing_is_carried_out_for_a_rotated_address_but_it_can_be_declined(kind):
    w = World(state="rotated", shared=())                    # only the own book holds it
    w.own.reqs = [{**REQ, "kind": kind}]
    assert w.row()["rotated"] is True
    act = w.r.approve_request if kind == "grant_read" else w.r.share
    with pytest.raises(ValueError, match="rotated"):
        act(CTX, {"uuid": U, "request_book": OWN})
    assert w.ex_own.ran == []
    assert w.r.reject_request(CTX, {"uuid": U, "request_book": OWN, "response": "ask again"})["status"] == "rejected"


def test_a_book_or_a_list_that_cannot_be_read_is_said_and_the_rest_is_shown():
    w = World()

    def down(_ctx):
        raise KeyError("no key")
    w.books.append({"uuid": OTHER, "channel": 41, "operator_address": "5Bob", "state": "active", "build": down})
    out = w.r.requests(None, {})
    assert len(out["requests"]) == 2 and [(x["request_book"], "KeyError" in x["why"]) for x in out["unread"]] == [(OTHER, True)]
    w.r._own_books = down
    out = w.r.requests(None, {})
    assert len(out["requests"]) == 1 and out["unread"][0]["request_book"] is None


def test_the_tools_that_settle_a_leaf_are_given_its_book_and_the_shared_one():
    w, calls = World(), []
    w.own.reqs = [{**REQ, "kind": "connect_book"}]
    w.r._seams = lambda _ctx, book: {"bind": lambda _r: None, "key": None}
    w.r._dispatch = lambda name, _ctx, params: (calls.append((name, params)), {"status": "done"})[1]
    w.r.approve_request(CTX, {"uuid": U, "request_book": OWN})
    (name, p), = calls
    assert (name, p["request_book"], p["request_channel"]) == ("connect_book", OWN, 40)
    assert p["deployment"] == {"custodian_request_channel": 4, "custodian_principal_channel": 3}


def test_the_live_executor_of_an_own_book_still_knows_the_shared_one(monkeypatch):
    """Built over the own book alone, it would take that for the shared one and could hand the shared one out."""
    import autoapprover.api as api
    import autoapprover.live as live
    from autoapprover.execute import Executor as Real
    monkeypatch.setattr(api, "keyring_label_resolvers", lambda *_a: (None, None))
    for name in ("KeyDeliverer", "SubstrateChainSubmitter", "StackBookGranter"):
        monkeypatch.setattr(live, name, lambda *_a, **_k: None)
    monkeypatch.setattr(tb.Requests, "_verify", lambda self: None)
    shared, own = SimpleNamespace(book_uuid="req-book", channel_id=4), SimpleNamespace(book_uuid=OWN, channel_id=40)
    monkeypatch.setattr(tb.Requests, "_open", lambda self, _ctx, uuid, _ch: {"req-book": shared, OWN: own}[uuid])
    w = World()
    ctx = SimpleNamespace(signer=None, stack=SimpleNamespace(raw=SimpleNamespace(
        conversation_book=lambda *_a: None, repository=None, mnembook=None)))
    ex = w.r._at(w.books[0])._executor(ctx, own)
    assert isinstance(ex, Real) and (ex._request_book, ex._shared_book, ex._own_book) == (own, shared, OWN)
    assert w.r._executor(ctx, shared)._shared_book is shared


def test_an_approval_begun_before_the_rotation_can_still_be_ended():
    """Neither approve nor decline would answer it otherwise, and it would wait in the inbox for ever."""
    w = World(state="rotated", shared=())
    w.r._at(w.books[0])._save(U, {"begun": "t"})
    ask = {"uuid": U, "request_book": OWN, "response": "it was not carried out"}
    with pytest.raises(ValueError, match="rotated"):
        w.r.approve_request(CTX, {**ask, "again": True})
    with pytest.raises(ValueError, match="close it with a note"):
        w.r.reject_request(CTX, ask)
    assert w.r.reject_request(CTX, {**ask, "status": "closed"})["status"] == "closed" and w.ex_own.ran == []


def test_an_ask_carried_out_before_the_rotation_only_gets_its_status_recorded():
    w = World(state="rotated", shared=())
    w.r._at(w.books[0])._save(U, {"begun": "t", "executed": {"status": "done", "result": {"book": "x"}}})
    assert w.r.approve_request(CTX, {"uuid": U, "request_book": OWN})["status"] == "done"
    assert w.own.updates[0][:2] == (U, "done") and w.ex_own.ran == []


def test_an_active_operators_begun_approval_is_still_finished_not_closed():
    w = World()
    w.r._at(w.books[0])._save(U, {"begun": "t"})
    with pytest.raises(ValueError, match="finish it"):
        w.r.reject_request(CTX, {"uuid": U, "request_book": OWN, "response": "x", "status": "closed"})


@pytest.mark.parametrize("down", [False, True])
def test_one_inbox_read_asks_the_processor_once(down):
    w, asked = World(), []

    def routed():
        asked.append(1)
        if down:
            raise OSError("down")
        return {U: "shared why", (OWN, U): "no rule"}
    w.r._routed = routed
    try:
        w.r.requests(None, {})
    except Exception:  # noqa: BLE001 — what a processor that is down means is another test's
        assert down
    assert len(asked) == 1


@pytest.mark.parametrize("kind", ["connect_book", "grant_read", "create_namespace", "join_project", "deliver_message"])
@pytest.mark.parametrize("recorded", [True, False])
def test_the_old_key_cannot_reuse_the_uuid_of_an_ask_carried_out_before_the_rotation(kind, recorded):
    w, ran = World(state="rotated", shared=()), []
    w.own.reqs = [{**REQ, "kind": kind, "target": "/x"}]
    w.r._at(w.books[0])._save(U, {"executed": {"status": "done", "result": {}}, **({"recorded": "t"} if recorded else {})})
    w.r._seams = lambda _ctx, book: {"bind": lambda _r: None, "key": None}
    w.r._dispatch = lambda name, _ctx, params: (ran.append(name), {"status": "done"})[1]
    if recorded or kind in ("connect_book", "deliver_message"):
        with pytest.raises(ValueError, match="rotated"):
            w.r.approve_request(CTX, {"uuid": U, "request_book": OWN})
        assert w.own.updates == []
    else:
        w.r.approve_request(CTX, {"uuid": U, "request_book": OWN})
    assert w.ex_own.ran == [] and [n for n in ran if n != "respond_to_request"] == []
