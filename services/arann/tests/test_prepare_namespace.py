"""N1: the hand FILES a `create_namespace` request for the person's console click (`Requests.prepare_namespace`, through
arann's `file_namespace_request`) and never makes a namespace. The request book is the NS1c double (test_local_namespace_requests)."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from arann import orgsetup
from arann import toolbox as tb
from test_local_namespace_requests import CUSTODIAN
from test_org_setup import Runs

CTX = SimpleNamespace(signer="the-wallet-signer")
RID = "11111111-2222-4333-8444-555566667777"


class FilingBook:
    """The request book: `file_request` records what the hand writes (and the leaf is then listed, as the real one does)."""

    book_uuid = "req-book"

    def __init__(self, reqs=()):
        self.reqs, self.filed = list(reqs), []

    def list_requests(self, status=None):
        return [r for r in self.reqs if status is None or r.get("status") == status]

    def file_request(self, req, *, signer, committed_at):
        self.filed.append((req, signer, committed_at))
        self.reqs.append(req)
        return "kuri", "path"


def hand(tmp_path, reqs=()):
    book = FilingBook(reqs)
    r = tb.Requests(request_book="req-book", request_channel=4, custodian=CUSTODIAN, inventory_book="inv", inventory_channel=3,
                    keyring_path="/k.json", state_dir=str(tmp_path / "t"), now=lambda: "2026-12-14T05:00:00Z",
                    build=lambda ctx: (book, None), routed=lambda: {})
    return r, book


def test_it_files_a_pending_create_namespace_for_the_click_and_makes_nothing(tmp_path):
    r, book = hand(tmp_path)
    out = r.prepare_namespace(CTX, {"path": "/parann/mnembyte", "display": "mnembyte", "sealed": False, "request_uuid": RID})
    assert out == {"status": "filed", "request_uuid": RID, "request_status": "pending"}
    (req, signer, at), = book.filed
    assert (req["kind"], req["target"], req["requester"], req["status"], req["uuid"]) == (
        "create_namespace", "/parann/mnembyte", CUSTODIAN, "pending", RID)
    assert req["params"] == {"display": "mnembyte", "sealed": False, "admin": False}      # admin False: nobody is seated
    assert signer == "the-wallet-signer" and at == "2026-12-14T05:00:00Z"


def test_the_request_it_files_is_by_hand_and_never_a_standing_rules(tmp_path):
    from physical import policy
    r, book = hand(tmp_path)
    r.prepare_namespace(CTX, {"path": "/kilai/mnembyte", "display": "kilai", "sealed": False, "request_uuid": RID})
    req = book.filed[0][0]
    assert tb.by_hand(req) and policy.is_non_delegable(req)                                # only a human click carries it out


def test_a_second_call_files_nothing_new(tmp_path):
    r, book = hand(tmp_path)
    p = {"path": "/apps", "display": "Apps", "sealed": False, "request_uuid": RID}
    r.prepare_namespace(CTX, p)
    again = r.prepare_namespace(CTX, p)
    assert again == {"status": "already_filed", "request_uuid": RID, "request_status": "pending"}
    assert len(book.filed) == 1


def test_a_request_the_person_rejected_is_not_filed_again_behind_their_back(tmp_path):
    r, book = hand(tmp_path, [{"uuid": RID, "status": "rejected", "kind": "create_namespace"}])
    out = r.prepare_namespace(CTX, {"path": "/apps", "display": "Apps", "sealed": False, "request_uuid": RID})
    assert out["status"] == "declined" and "rejected" in out["reason"] and book.filed == []
    assert out["request_status"] == "rejected"


def test_a_request_approved_and_carried_out_but_whose_namespace_is_gone_is_its_own_status(tmp_path):
    r, book = hand(tmp_path, [{"uuid": RID, "status": "done", "kind": "create_namespace"}])
    out = r.prepare_namespace(CTX, {"path": "/apps", "display": "Apps", "sealed": False, "request_uuid": RID})
    assert out["status"] == "gone" and "not on the chain" in out["reason"] and book.filed == []


@pytest.mark.parametrize("status", tb.OPEN_REQUEST_STATUSES)
def test_every_open_status_counts_as_filed(tmp_path, status):
    r, book = hand(tmp_path, [{"uuid": RID, "status": status, "kind": "create_namespace"}])
    out = r.prepare_namespace(CTX, {"path": "/apps", "display": "Apps", "sealed": False, "request_uuid": RID})
    assert out["status"] == "already_filed" and out["request_status"] == status and book.filed == []


def test_the_open_statuses_are_exactly_these():
    assert set(tb.OPEN_REQUEST_STATUSES) == {"pending", "in_progress", "routed"}


@pytest.mark.parametrize("params", [{"path": "", "request_uuid": RID}, {"path": "/apps"}, {"path": "no-slash", "request_uuid": RID},
                                    {"path": "/apps", "request_uuid": RID, "sealed": "yes"}])
def test_a_malformed_ask_is_refused_before_anything_is_filed(tmp_path, params):
    r, book = hand(tmp_path)
    with pytest.raises(ValueError):
        r.prepare_namespace(CTX, params)
    assert book.filed == []


def test_the_tool_is_one_the_local_toolbox_serves():
    assert "prepare_namespace" in tb.LOCAL_TOOLS and "prepare_namespace" in tb.Requests.tools(object.__new__(tb.Requests))


# ---- arann's call: `file_namespace_request` ----------------------------------------------------------------------------

def test_the_call_files_with_the_setups_own_request_uuid_and_never_runs_create_namespace():
    runs = Runs({"list_namespaces": {"state": "done", "result": {"namespaces": []}},
                 "prepare_namespace": lambda p: {"state": "done", "result": {"status": "filed", "request_uuid": p["request_uuid"]}}})
    call = orgsetup.make_call(runs, "home", sleep=lambda s: None)
    out = call("file_namespace_request", {"path": "/kilai", "display": "Kilai", "sealed": False})
    assert out["status"] == "filed" and out["request_uuid"] == orgsetup.request_uuid("home", "/kilai")
    assert [t for t, _ in runs.posted] == ["list_namespaces", "prepare_namespace"]


def test_the_call_says_exists_when_the_click_already_made_it_and_files_nothing():
    runs = Runs({"list_namespaces": lambda p: {"state": "done", "result": {"namespaces": (
        [{"path": "/kilai", "channel_id": 7}] if p.get("parent_channel") is None else [])}}})
    call = orgsetup.make_call(runs, "home", sleep=lambda s: None)
    assert call("file_namespace_request", {"path": "/kilai", "display": "Kilai", "sealed": False}) == {"status": "exists"}
    assert all(t != "prepare_namespace" for t, _ in runs.posted)


def test_a_toolbox_refusal_is_a_failed_filing_not_a_made_namespace():
    runs = Runs({"list_namespaces": {"state": "done", "result": {"namespaces": []}},
                 "prepare_namespace": {"state": "done", "result": {"status": "failed", "reason": "rejected earlier"}}})
    call = orgsetup.make_call(runs, "home", sleep=lambda s: None)
    assert call("file_namespace_request", {"path": "/kilai", "display": "Kilai", "sealed": False}) == {
        "status": "failed", "reason": "rejected earlier"}


# ---- N3: where the folder's request stands (a read) ---------------------------------------------------------------------

@pytest.mark.parametrize("held,want", [([], "none"), ([{"uuid": RID, "kind": "create_namespace", "status": "pending"}], "pending"),
                                       ([{"uuid": RID, "kind": "create_namespace", "status": "done"}], "done"),
                                       ([{"uuid": RID, "kind": "create_book", "status": "done"}], "none"),
                                       ([{"uuid": "other", "kind": "create_namespace", "status": "done"}], "none")])
def test_the_request_status_is_read_by_the_setups_own_uuid_and_kind(tmp_path, held, want):
    r, book = hand(tmp_path, held)
    assert r.namespace_request(CTX, {"request_uuid": RID})["status"] == want
    assert book.filed == []                                                          # a read writes nothing


def test_the_request_status_needs_a_uuid_and_is_a_read_tool():
    r, _ = hand(__import__("pathlib").Path("/nonexistent"))
    with pytest.raises(ValueError):
        r.namespace_request(CTX, {})
    assert "namespace_request" in tb.LOCAL_TOOLS and "namespace_request" in tb.READ_TOOLS


def test_the_call_asks_by_the_setups_own_uuid():
    runs = Runs({"list_namespaces": {"state": "done", "result": {"namespaces": []}},
                 "namespace_request": lambda p: {"state": "done", "result": {"status": "done", "request_uuid": p["request_uuid"]}}})
    call = orgsetup.make_call(runs, "home", sleep=lambda s: None)
    assert call("namespace_request", {"path": "/parann/home/ana"})["status"] == "done"
    assert runs.posted[-1] == ("namespace_request", {"request_uuid": orgsetup.request_uuid("home", "/parann/home/ana")})


# ---- review fix A/B: the request is the PERSON's, and the namespace's own stamp counts -----------------------------------

def test_the_request_uuid_is_the_persons_as_well_as_the_paths():
    a, b = (orgsetup.request_uuid("home", "/parann/home/ana", o) for o in ("lee", "park"))
    assert len({a, b, orgsetup.request_uuid("home", "/parann/home/ana")}) == 3
    assert orgsetup.request_uuid("home", "/parann/home/ana", "lee") == a                 # stable for the same person


def test_the_owner_reaches_the_filing_and_the_direct_make_as_the_uuid_and_never_as_a_param():
    runs = Runs({"list_namespaces": {"state": "done", "result": {"namespaces": []}},
                 "prepare_namespace": lambda p: {"state": "done", "result": {"status": "filed", "request_uuid": p["request_uuid"]}},
                 "create_namespace": lambda p: {"state": "done", "result": {"status": "planned" if p.get("dry_run") else "done"}}})
    call = orgsetup.make_call(runs, "home", sleep=lambda s: None)
    call("file_namespace_request", {"path": "/parann/home/ana", "display": "Ana", "owner": "lee"})
    call("create_namespace", {"path": "/parann/home/ana", "display": "Ana", "owner": "lee", "dry_run": True})
    for tool, params in runs.posted:
        if tool in ("prepare_namespace", "create_namespace"):
            assert "owner" not in params and params["request_uuid"] == orgsetup.request_uuid("home", "/parann/home/ana", "lee")


@pytest.mark.parametrize("stamp,owner,want", [("lee", "lee", "done"), ("lee", "park", "none"), (None, "lee", "none")])
def test_a_folder_the_hand_made_directly_is_done_only_for_the_person_it_was_made_for(stamp, owner, want):
    rid = orgsetup.request_uuid("home", "/parann/home/ana", stamp) if stamp else None
    runs = Runs({"list_namespaces": lambda p: {"state": "done", "result": {"namespaces": (
        [{"path": "/parann/home/ana", "channel_id": 9, **({"origin_request": rid} if rid else {})}]
        if p.get("parent_channel") is None else [])}},
        "namespace_request": lambda p: {"state": "done", "result": {"status": "none", "request_uuid": p["request_uuid"]}}})
    call = orgsetup.make_call(runs, "home", sleep=lambda s: None)
    assert call("namespace_request", {"path": "/parann/home/ana", "owner": owner})["status"] == want
def test_the_summary_says_plainly_what_was_declined_or_gone():
    res = {"results": [{"id": "ns:/kilai", "tool": "create_namespace", "state": "declined"},
                       {"id": "ns:/apps", "tool": "create_namespace", "state": "gone"},
                       {"id": "ns:/parann", "tool": "create_namespace", "state": "filed"}]}
    out = orgsetup.summary(res)
    assert "decided against earlier: /kilai" in out and "not on the chain now: /apps" in out and "filed for your click" in out


def test_when_the_stamp_cannot_be_read_the_request_book_is_asked_and_only_both_failing_refuses():
    book = lambda p: {"state": "done", "result": {"status": "done", "request_uuid": p["request_uuid"]}}
    runs = Runs({"list_namespaces": {"state": "failed", "error": "boom"}, "namespace_request": book})
    call = orgsetup.make_call(runs, "home", sleep=lambda s: None)
    assert call("namespace_request", {"path": "/parann/home/ana", "owner": "lee"})["status"] == "done"   # the book answers
    both = Runs({"list_namespaces": {"state": "failed", "error": "boom"}, "namespace_request": {"state": "failed", "error": "no"}})
    out = orgsetup.make_call(both, "home", sleep=lambda s: None)("namespace_request", {"path": "/p/x", "owner": "lee"})
    assert out["status"] in ("failed", "refused", "routed")           # person_add refuses on these: nothing is guessed
