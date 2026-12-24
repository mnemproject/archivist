"""No standing rule hands out ANY request book: the shared one, or an operator's own, whichever book the ask was filed in
(docs/design/request-books-post-quantum.md, RB2c)."""
import pytest
from autoapprover.execute import ExecStatus
from autoapprover.live import StackBookGranter
from physical import request_books
from physical.requests import build_request
from test_delivery import ALICE, CA, CUSTODIAN
from test_request_book_grant_lane import _RequestBook, _tree

OWN = [{"uuid": "bk-alice", "channel": 40, "operator_address": ALICE, "state": "active"},
       {"uuid": "bk-bob", "channel": 41, "operator_address": "5Bob", "state": "rotated"}]


@pytest.fixture
def own(monkeypatch):
    asked = []
    monkeypatch.setattr(request_books, "own_request_books", lambda _stack, named, who: asked.append((named, who)) or OWN)
    return asked


def _grant(ex, target, kind="grant_read"):
    return ex.execute(build_request(kind, target, ALICE, created_at=CA), at=CA)


@pytest.mark.parametrize("filed_in", ["shared", "her-own"])
@pytest.mark.parametrize("target, says", [
    ("bk-alice", "own request book"), ("bk-bob", "own request book"), ("other-spelling", "own request book"),
    ("bk-req", "request book"), ("req-spelling", "request book"), ("above-bob", "channel 41"), ("above-shared", "channel 4")])
def test_no_request_book_is_granted_wherever_the_ask_was_filed(own, filed_in, target, says):
    ex, stack = _tree({"bk-alice": 40, "bk-bob": 41, "other-spelling": 41, "bk-req": 4, "req-spelling": 4,
                       "above-bob": 5, "above-shared": 6, "plain": 12})
    stack.mnembook.UP = {41: [5], 4: [6]}
    if filed_in == "her-own":
        ex = ex.for_book(_RequestBook("bk-alice", 40), bind_requester=lambda _r: ALICE)
    r = _grant(ex, target)
    assert r.status is ExecStatus.ROUTE and says in r.reason and stack.granted == [], r
    assert _grant(ex, "plain").status is ExecStatus.DELIVERED
    assert own and own[0] == (None, CUSTODIAN)


def test_the_granter_reads_the_ch1_its_deployment_names(own):
    granter = StackBookGranter(object(), None, CUSTODIAN, ch1_channel=9)
    assert granter.own_request_books() == OWN and own == [(9, CUSTODIAN)]
    no_pointer = type("S", (), {"mnembook": type("M", (), {"principal_channel_of": lambda _s, _a: None})()})()
    assert StackBookGranter(no_pointer, None, CUSTODIAN, ch1_channel=9).home_channels() == {9}


def test_a_custodian_without_a_name_or_a_pointer_grants_nothing_by_rule(monkeypatch):
    """The real reader, no stand-in."""
    from conftest import REAL_OWN_REQUEST_BOOKS
    monkeypatch.setattr(request_books, "own_request_books", REAL_OWN_REQUEST_BOOKS)
    ex, stack = _tree({"bk-alice": 40})
    stack.mnembook.home, stack.escrow = None, None
    r = _grant(ex, "bk-alice")
    assert r.status is ExecStatus.ROUTE and "could not check" in r.reason and stack.granted == []


def test_a_list_that_cannot_be_read_goes_to_a_person(monkeypatch):
    def down(*_a):
        raise LookupError("no anchored root")
    monkeypatch.setattr(request_books, "own_request_books", down)
    ex, stack = _tree({"plain": 12})
    r = _grant(ex, "plain")
    assert r.status is ExecStatus.ROUTE and "could not check" in r.reason and stack.granted == []
