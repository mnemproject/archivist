"""`share_discovery` — the custodian's CURATED coords, sealed to the operator, then the ask closed.

Verified OFFLINE: the share record is built through the real `content.correspondence.discovery_share`
(a dependency-light sibling on the path), while the deliverer and the request book are injected seams. What
is asserted is the ADAPTER contract — every gate refuses ROUTED (never raises), the delivered payload is
exactly the list handed in (never a re-read), and the loop-close happens only AFTER a successful delivery,
carrying a count rather than the coordinates.
"""
import pathlib as _pl
import sys as _sys

import pytest

for _sib in ("physical", "content", "bootstrap"):
    _sys.path.insert(0, str(_pl.Path(__file__).resolve().parents[2] / _sib))

import custodian_toolbox.registry  # noqa: F401,E402 — import registers the @tool side effects
from custodian_toolbox import ToolContext  # noqa: E402
from custodian_toolbox.registry import TOOLS, dispatch  # noqa: E402
from custodian_toolbox.tools import governance  # noqa: E402

SIGNER = object()
OPERATOR = "5Joiner"
PUUID = "9f2b1c30-0000-5000-8000-000000000001"
PROJECTS = [{"project_id": "proj-alpha", "project_uuid": PUUID, "display": "Alpha"}]
BOOKS = [{"book_uuid": "bk-1", "channel_id": 12, "purpose": "data"}]


class _RawStack:
    pass


class _FakeLiveStack:
    def __init__(self, raw):
        self.raw = raw


class _FakeRequestBook:
    def __init__(self):
        self.filed = []

    def file_request(self, request_yobj, *, signer, committed_at):
        self.filed.append({"yobj": request_yobj, "signer": signer, "committed_at": committed_at})
        return "kuri:req", "/requests/2026-08/05/req-d.yobj"

    def file_answer(self, request, answer, *, signer, committed_at, expect_status=None):
        self.expect_statuses = [*getattr(self, "expect_statuses", []), expect_status]
        return self.file_request(answer(request), signer=signer, committed_at=committed_at)


def _ctx():
    return ToolContext(stack=_FakeLiveStack(_RawStack()), signer=SIGNER)


def _request(scope="projects", **over):
    params = {"scope": scope}
    if scope == "books":
        params["project_uuid"] = PUUID
    req = {"ytype": "/ytypes/request/", "uuid": "req-d", "created_at": "2026-08-05T09:30:00Z",
           "kind": "discover", "target": PUUID if scope == "books" else "projects",
           "requester": OPERATOR, "status": "pending", "params": params}
    req.update(over)
    return req


def _fake_respond():
    calls = []

    def _r(request_yobj, response, *, at, status="closed"):
        calls.append({"request": request_yobj, "response": response, "at": at, "status": status})
        return {**request_yobj, "response": response, "responded_at": at, "status": status}

    return _r, calls


def _run(monkeypatch, *, book=None, deliverer=None, **over):
    """Drive share_discovery with the request book faked out and (by default) a recording deliverer."""
    respond, rcalls = _fake_respond()
    monkeypatch.setattr(governance, "_live_respond_to_request", lambda: respond)
    book = book if book is not None else _FakeRequestBook()
    monkeypatch.setattr(governance, "_live_request_book", lambda *a: book)
    seen = []
    if deliverer is None:
        def deliverer(share):
            seen.append(share)
            return True
    kw = {"request": _request(), "shared": PROJECTS, "request_book": "bk-req", "request_channel": 2,
          "committed_at": "2026-08-06T12:00:00Z", "deliver_discovery": deliverer}
    kw.update(over)
    return governance.share_discovery(_ctx(), **kw), seen, book, rcalls


# ---- registration + the happy paths -------------------------------------------------------


def test_registered_in_the_registry_and_dispatchable(monkeypatch):
    assert "share_discovery" in TOOLS
    respond, _ = _fake_respond()
    monkeypatch.setattr(governance, "_live_respond_to_request", lambda: respond)
    monkeypatch.setattr(governance, "_live_request_book", lambda *a: _FakeRequestBook())
    out = dispatch("share_discovery", _ctx(),
                   {"request": _request(), "shared": PROJECTS, "request_book": "b", "request_channel": 2,
                    "deliver_discovery": lambda s: True})
    assert out["status"] == "delivered"


def test_delivers_the_projects_share_then_closes_the_ask(monkeypatch):
    out, seen, book, rcalls = _run(monkeypatch)

    # the deliverer got EXACTLY the curated list — never a re-read of a fuller one.
    assert len(seen) == 1 and seen[0]["shared"] == PROJECTS
    assert seen[0]["requester"] == OPERATOR and seen[0]["request_uuid"] == "req-d"
    assert seen[0]["created_at"] == "2026-08-05T09:30:00Z"   # the leaf's stable shard key
    assert seen[0]["shared_at"] == "2026-08-06T12:00:00Z"
    assert "project_uuid" not in seen[0]                      # projects scope carries none

    assert out["status"] == "delivered" and out["delivered"] is True and out["closed"] is True
    assert out["shared_count"] == 1 and out["scope"] == "projects"
    assert out["kuri"] == "kuri:req" and out["path"] == "/requests/2026-08/05/req-d.yobj"

    # the ask is closed on the request book, signed by the custodian, at the same committed_at.
    filed = book.filed[0]
    assert filed["yobj"]["status"] == "closed" and filed["yobj"]["uuid"] == "req-d"
    assert filed["signer"] is SIGNER and rcalls[0]["at"] == "2026-08-06T12:00:00Z"


def test_the_closing_note_carries_a_count_never_the_coordinates(monkeypatch):
    # the request leaf lives in the custodian's request book, which other seated operators can read —
    # putting the curated list there would undo the curation the seal exists to enforce.
    _, _, book, _ = _run(monkeypatch, request=_request("books"), shared=BOOKS)
    note = book.filed[0]["yobj"]["response"]
    assert "1 books coordinate" in note
    for leaked in ("bk-1", PUUID, "data"):
        assert leaked not in note


def test_books_scope_carries_the_requests_own_project_uuid(monkeypatch):
    out, seen, _b, _r = _run(monkeypatch, request=_request("books"), shared=BOOKS)
    assert seen[0]["project_uuid"] == PUUID and seen[0]["shared"] == BOOKS
    assert out["status"] == "delivered"


def test_an_empty_curation_is_delivered_and_closes_the_ask(monkeypatch):
    out, seen, _b, _r = _run(monkeypatch, shared=[])
    assert seen[0]["shared"] == [] and out["shared_count"] == 0 and out["closed"] is True


# ---- GATES: every refusal is routed, never a raise ----------------------------------------


def _routed(monkeypatch, **over):
    out, seen, book, _r = _run(monkeypatch, **over)
    assert out["status"] == "routed" and "reason" in out and out["tool"] == "share_discovery"
    assert seen == [] and book.filed == []                    # nothing sealed, nothing closed
    return out["reason"]


def test_refuses_a_request_that_is_not_a_discover_ask(monkeypatch):
    reason = _routed(monkeypatch, request=_request(**{"kind": "message"}))
    assert "is a 'message' ask, not `discover`" in reason


def test_refuses_a_request_that_is_not_a_yobj(monkeypatch):
    assert "discover request yObj" in _routed(monkeypatch, request="req-d")


def test_refuses_an_unknown_scope(monkeypatch):
    assert "no checklist answers it" in _routed(
        monkeypatch, request=_request(**{"params": {"scope": "everything"}}))


def test_refuses_when_the_callers_scope_disagrees_with_the_request(monkeypatch):
    assert "the two must agree" in _routed(monkeypatch, scope="books", shared=BOOKS)


def test_refuses_a_books_share_whose_project_uuid_is_not_the_requests(monkeypatch):
    reason = _routed(monkeypatch, request=_request("books"), shared=BOOKS, project_uuid="other-project")
    assert "another's heading" in reason


def test_refuses_a_project_uuid_under_a_projects_scope_ask(monkeypatch):
    assert "not about one project" in _routed(monkeypatch, project_uuid=PUUID)


def test_refuses_a_books_ask_that_names_no_project(monkeypatch):
    bad = _request("books")
    bad["params"] = {"scope": "books"}
    assert "under no project" in _routed(monkeypatch, request=bad, shared=BOOKS)


def test_refuses_to_redirect_the_share_to_another_operator(monkeypatch):
    # a curated share belongs to the operator who asked — redirecting it is a disclosure to a third party.
    assert "belongs to the operator who asked for it" in _routed(monkeypatch, operator="5Stranger")


def test_an_operator_matching_the_requester_is_accepted(monkeypatch):
    out, seen, _b, _r = _run(monkeypatch, operator=OPERATOR)
    assert out["status"] == "delivered" and len(seen) == 1


def test_refuses_a_request_with_no_requester(monkeypatch):
    assert "nobody" in _routed(monkeypatch, request=_request(**{"requester": ""}))


@pytest.mark.parametrize("scope,shared,needle", [
    ("projects", [{"project_uuid": PUUID}], "project_id"),
    ("projects", "everything", "must be a list"),
    ("books", [{"book_uuid": "bk-1"}], "channel_id"),
    ("books", [{"book_uuid": "bk-1", "channel_id": 0}], "not a real channel"),
    ("books", [{"book_uuid": "bk-1", "channel_id": 3, "owner": "x"}], "unknown field"),
])
def test_refuses_a_malformed_curated_entry(monkeypatch, scope, shared, needle):
    reason = _routed(monkeypatch, request=_request(scope), shared=shared)
    assert "not deliverable as filed" in reason and needle in reason


@pytest.mark.parametrize("channel,needle", [
    (0, "not a real channel"),                     # THE unset sentinel — `0 in (None, "")` is False
    (-3, "not a real channel"),
    (False, "a bool coerces"),                     # int(False) == 0
    (2.9, "a float truncates"),                    # int(2.9) == 2 — closes the ask on someone else's book
    ("abc", "must be an integer channel id"),
])
def test_refuses_a_channel_that_is_not_a_real_one_BEFORE_anything_is_sealed(monkeypatch, channel, needle):
    # this is the ordering that matters: the coords are consumed AFTER the disclosure, so a bad channel
    # that reaches `int()` late is an irreversible share plus a 5xx, not a failed close. `_routed` asserts
    # the deliverer was never called.
    assert needle in _routed(monkeypatch, request_channel=channel)


def test_refuses_half_given_close_coords(monkeypatch):
    assert "without a request_channel" in _routed(monkeypatch, request_channel=None)
    assert "without a request_book" in _routed(monkeypatch, request_book=None, request_channel=2)


def test_a_string_channel_id_is_accepted_and_coerced(monkeypatch):
    out, _seen, book, _r = _run(monkeypatch, request_channel="2")
    assert out["closed"] is True and book.filed


def test_an_unhashable_kind_is_routed_not_a_TypeError(monkeypatch):
    # `canonical_kind` indexes an alias dict; registry.dispatch wraps nothing, so a list/dict kind off a
    # console-posted body would escape as a traceback.
    assert "names no string kind" in _routed(monkeypatch, request=_request(**{"kind": ["discover"]}))


def test_an_exotic_entry_key_is_routed_not_a_TypeError(monkeypatch):
    reason = _routed(monkeypatch, shared=[{"project_id": "p", "project_uuid": PUUID, 7: "x", "z": 1}])
    assert "not deliverable as filed" in reason and "unknown field" in reason


DOMAINS = [{"apex": "mnembyte.net"}]


def _domains_request():
    return _request(**{"target": "domains", "params": {"scope": "domains"}})


def test_the_domains_scope_is_REACHABLE_through_the_dispatched_tool(monkeypatch):
    """D3c's reachability check, and it is the point of writing this test in the TOOLBOX suite rather than
    only in `physical`/`content`. The recurring lesson on this surface (the build plan's §6d) is that a rule
    or a shape proved only where the tests drive it is not proved on the path the estate runs — the dispatched
    caller is what an approved request reaches. `share_discovery` turns out to be scope-GENERIC: it reads the
    live `DISCOVER_SCOPES` for its gate and hands the entries to `content.correspondence.discovery_share` for
    shape validation, so adding a scope in those two places reaches production with no tool change. That is
    worth pinning, because the same genericity means a future scope-specific branch here would silently
    strand it."""
    out, seen, book, _r = _run(monkeypatch, request=_domains_request(), shared=DOMAINS)

    assert out["status"] == "delivered" and out["scope"] == "domains" and out["shared_count"] == 1
    assert seen[0]["shared"] == DOMAINS and "project_uuid" not in seen[0]
    assert book.filed[0]["yobj"]["status"] == "closed"
    # the closing note on the shared request book carries a COUNT, never the apex itself
    assert "mnembyte.net" not in book.filed[0]["yobj"]["response"]


def test_the_tool_refuses_a_HOST_LISTING_curated_under_the_domains_scope(monkeypatch):
    """The enumeration-oracle refusal reaches the dispatched tool as a routed reason rather than a
    traceback, and nothing is sealed on the way to it."""
    listing = [{"apex": "mnembyte.net"}, {"apex": "app.mnembyte.net"}]
    reason = _routed(monkeypatch, request=_domains_request(), shared=listing)
    assert "not deliverable as filed" in reason and "host listing" in reason


def test_the_tool_refuses_an_availability_FIELD_on_a_domains_entry(monkeypatch):
    reason = _routed(monkeypatch, request=_domains_request(),
                     shared=[{"apex": "mnembyte.net", "free_hosts": ["app", "beta"]}])
    assert "not deliverable as filed" in reason and "unknown field" in reason


def test_the_content_and_physical_scope_vocabularies_agree():
    # `content.correspondence` mirrors `physical.requests.DISCOVER_SCOPES` rather than importing upward
    # (content sits below physical) — this is the cross-check that keeps the two copies honest.
    from content.correspondence import DISCOVERY_SCOPES
    from physical.requests import DISCOVER_SCOPES

    assert tuple(DISCOVERY_SCOPES) == tuple(DISCOVER_SCOPES)


# ---- delivery failure must NOT close the ask ----------------------------------------------


def test_a_failed_delivery_leaves_the_ask_pending(monkeypatch):
    out, _seen, book, _r = _run(monkeypatch, deliverer=lambda share: False)
    assert out["status"] == "in_progress" and out["delivered"] is False and out["closed"] is False
    assert book.filed == []                                   # NOT closed on an answer nobody can read
    assert "left PENDING rather than closed" in out["reason"]


def test_a_raising_deliverer_is_caught_and_leaves_the_ask_pending(monkeypatch):
    def _boom(share):
        raise RuntimeError("chain down")

    out, _seen, book, _r = _run(monkeypatch, deliverer=_boom)
    assert out["status"] == "in_progress" and out["closed"] is False and book.filed == []


def test_no_deliverer_wired_delivers_nothing_and_closes_nothing(monkeypatch):
    out, _seen, book, _r = _run(monkeypatch, deliver_discovery=None)
    assert out["status"] == "in_progress" and out["delivered"] is False and out["closed"] is False
    assert book.filed == [] and "NO deliverer" in out["reason"]


def test_delivery_runs_BEFORE_the_loop_close(monkeypatch):
    order = []

    class _OrderedBook(_FakeRequestBook):
        def file_request(self, request_yobj, *, signer, committed_at):
            order.append("close")
            return super().file_request(request_yobj, signer=signer, committed_at=committed_at)

    def _deliver(share):
        order.append("deliver")
        return True

    out, _seen, _b, _r = _run(monkeypatch, book=_OrderedBook(), deliverer=_deliver)
    assert order == ["deliver", "close"] and out["closed"] is True


def test_without_request_book_coords_the_share_lands_but_the_ask_stays_open(monkeypatch):
    out, seen, book, _r = _run(monkeypatch, request_book=None, request_channel=None)
    assert len(seen) == 1 and out["delivered"] is True and out["closed"] is False
    assert out["status"] == "delivered" and book.filed == []


# ---- the seam is declared BY NAME (mnem-cloud injects it that way) ------------------------


def test_the_deliver_seam_is_named_deliver_discovery_and_no_key_seam_is_declared():
    import inspect

    params = inspect.signature(TOOLS["share_discovery"]).parameters
    assert "deliver_discovery" in params
    # NOT `deliver` (the incompatible `deliver(book_uuid, requester)` key seam mnem-cloud injects by name)
    # and NOT `deliver_response` — either would be handed the wrong callable and swallowed.
    assert "deliver" not in params and "deliver_response" not in params
    # and no ledger coords at all: this tool cannot read an inventory, which is how the curation principle
    # is enforced in code rather than merely intended.
    assert "inventory_book_uuid" not in params and "inventory_channel" not in params


# ---- the post-disclosure window (B2 converge check, residual 1) ---------------------------------------

def test_a_nonstring_request_book_is_refused_BEFORE_anything_is_sealed(monkeypatch):
    """`_close_coords` gated the channel's shape but never looked at the book, so a non-string book
    reached `_live_request_book` AFTER the curated share was already in the operator's hands."""
    for bad in (123, ["bk"], {"a": 1}, b"bk"):
        out, seen, book, rcalls = _run(monkeypatch, request_book=bad)
        assert out["status"] == "routed", f"{bad!r} must route, got {out}"
        assert "request_book" in out["reason"]
        assert seen == [], "nothing may be sealed before the coords are known good"
        assert book.filed == []


def test_a_close_failure_reports_the_share_that_already_landed(monkeypatch):
    """The share cannot be un-sent. A book that passes the SHAPE gate but does not exist raises out of
    `key_for`/`file_request` — unwrapped that was a 5xx claiming the whole act failed, while the operator
    already holds the coordinates. The truthful report is delivered=True, closed=False."""
    class _RaisingBook:
        filed = []

        def file_request(self, *a, **k):
            raise KeyError("no key recorded for book 'bk-typo'")

        def file_answer(self, *a, **k):
            return self.file_request()

    out, seen, _book, _rcalls = _run(monkeypatch, book=_RaisingBook(), request_book="bk-typo")
    assert out["status"] == "delivered"
    assert out["delivered"] is True and out["closed"] is False
    assert "could NOT close" in out["reason"] and "KeyError" in out["reason"]
    assert "supersedes in place" in out["reason"]   # tells the custodian a retry is safe
    assert len(seen) == 1, "the share DID land — the report must not deny it"
