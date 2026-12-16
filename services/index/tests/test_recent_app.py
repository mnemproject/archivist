"""IX2 over HTTP — `GET /books/{b}/recent`, `/row` and `/folders`: gated exactly as `/list`, the
contract the OAR timeline reads (`{rows, cursor}`), and the 400s for what the index cannot answer."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from index.app import create_app
from index.authz import AuthorizingResolver
from index.capability import CapabilityMinter
from index.repository import MEMORY_CURSOR_TAG, RECENT_FIELDS, InMemoryRepository, encode_recent_cursor
from index.resolver import Resolver

from test_app import BOOK, CHANNEL, KEY, FakeMnembook, _addr, _ed_chain_verify, _list_headers, _pk
from test_recent import BACKENDS, NOTE, T09, T10, build, expected


def _client(listeners=None, *, require_list_auth=False, repo=None, metrics=None):
    if repo is None:
        repo = InMemoryRepository()
        build(repo, BOOK)
    resolver = Resolver(repo)
    authorizer = AuthorizingResolver(resolver, CapabilityMinter(KEY, clock=lambda: 1000.0),
                                     FakeMnembook(listeners or {}), channel_of={BOOK: CHANNEL}.get,
                                     chain_verify=_ed_chain_verify, clock=lambda: 1000.0)
    return TestClient(create_app(authorizer, resolver, require_list_auth=require_list_auth, metrics=metrics))


def _all(client, **params):
    out, cursor = [], None
    for _ in range(100):
        body = client.get(f"/books/{BOOK}/recent", params={**params, **({"cursor": cursor} if cursor else {})})
        assert body.status_code == 200, body.text
        body = body.json()
        out += [r["path"] for r in body["rows"]]
        cursor = body["cursor"]
        if cursor is None:
            return out
    raise AssertionError("never exhausted")


@pytest.mark.parametrize("make", BACKENDS, ids=["memory", "sqlite", "datastore"])
def test_recent_pages_the_feed_over_http_on_every_backend(make, tmp_path):
    repo = make(tmp_path)
    build(repo, BOOK)
    client = _client(repo=repo)
    assert _all(client, prefix="/archive/", limit=2) == expected("/archive/")
    assert _all(client, prefix="/archive/journal/vig/", ytype=NOTE, limit=1) == \
        expected("/archive/journal/vig/", ytype=NOTE)
    assert _all(client, prefix="/archive/", before=T10, limit=3) == expected("/archive/", before=T10)
    assert _all(client, prefix="/archive/", since=T09, limit=3) == expected("/archive/", since=T09)
    assert _all(client, prefix="/archive/", since=T09, before=T10, limit=2) == \
        expected("/archive/", since=T09, before=T10)


def test_recent_answers_the_shape_the_timeline_reads():
    body = _client().get(f"/books/{BOOK}/recent", params={"prefix": "/archive/journal", "limit": 2}).json()
    assert set(body) == {"book_uuid", "prefix", "ytype", "before", "since", "rows", "cursor"}
    assert body["prefix"] == "/archive/journal/" and body["ytype"] is None and body["before"] is None
    assert body["since"] is None
    assert all(tuple(r) == RECENT_FIELDS for r in body["rows"])
    assert isinstance(body["cursor"], str)                          # more remain → an opaque token
    # OAR's Source passes "" for an unset filter: that is no filter, not a filter on ""
    same = _client().get(f"/books/{BOOK}/recent", params={"prefix": "/archive/journal", "limit": 2,
                                                          "ytype": "", "before": "", "since": "",
                                                          "cursor": ""}).json()
    assert same["rows"] == body["rows"]


def test_recent_echoes_the_span_bounds():
    body = _client().get(f"/books/{BOOK}/recent",
                         params={"prefix": "/archive/", "since": T09, "before": T10}).json()
    assert body["since"] == T09 and body["before"] == T10
    assert [r["path"] for r in body["rows"]] == expected("/archive/", since=T09, before=T10)


def test_an_empty_or_future_span_is_an_empty_200():
    """The operator's bug over HTTP: a future/inverted span is an empty page, never the cumulative set."""
    for params in ({"prefix": "/archive/", "since": "2026-10-18T00:00:00Z", "before": "2026-10-24T23:59:59Z"},
                   {"prefix": "/archive/", "since": T10, "before": "2026-09-27T09:00:00Z"}):
        r = _client().get(f"/books/{BOOK}/recent", params=params)
        assert r.status_code == 200 and r.json()["rows"] == [] and r.json()["cursor"] is None


@pytest.mark.parametrize("params", [
    {}, {"prefix": ""}, {"prefix": "/"}, {"prefix": "/a/b/c/d/"},
    {"prefix": "/archive/", "cursor": "not-a-cursor"},
    {"prefix": "/archive/", "before": "2026-09-28T18:00:00+08:00"},
    {"prefix": "/archive/", "before": "2026-09-28T10:00:00.5Z"},
    {"prefix": "/archive/", "before": "2026-09-28"},
    {"prefix": "/archive/", "before": "2026-02-30T10:00:00Z"},
    {"prefix": "/archive/", "since": "2026-09-28T18:00:00+08:00"},
    {"prefix": "/archive/", "since": "2026-09-28T10:00:00.5Z"},
    {"prefix": "/archive/", "since": "2026-09-28"},
    {"prefix": "/archive/", "since": "2026-02-30T10:00:00Z"},
    {"prefix": "/archive/", "since": "now"},
])
def test_what_the_index_cannot_answer_is_a_400(params):
    r = _client().get(f"/books/{BOOK}/recent", params=params)
    assert r.status_code == 400, (params, r.status_code, r.text)


def test_a_prefix_or_type_the_book_lacks_is_an_empty_200():
    for params in ({"prefix": "/nothing/"}, {"prefix": "/archive/", "ytype": "/.ytypes/nope/"}):
        r = _client().get(f"/books/{BOOK}/recent", params=params)
        assert r.status_code == 200 and r.json()["rows"] == [] and r.json()["cursor"] is None


def test_a_cursor_from_one_page_continues_the_next_exactly():
    # the default client is the memory backend, which mints its own tagged opaque token (IX2b): the route
    # echoes the backend's token verbatim, it never re-encodes one of its own.
    client = _client()
    first = client.get(f"/books/{BOOK}/recent", params={"prefix": "/archive/", "limit": 2}).json()
    assert first["cursor"] == encode_recent_cursor((T10, "/archive/journal/vig/2026-09/28/a.yobj"),
                                                   tag=MEMORY_CURSOR_TAG)
    nxt = client.get(f"/books/{BOOK}/recent",
                     params={"prefix": "/archive/", "limit": 2, "cursor": first["cursor"]}).json()
    assert [r["path"] for r in nxt["rows"]] == ["/archive/journal/vig/2026-09/28/b.yobj",
                                                "/archive/journal/vig/2026-09/28/c.yobj"]


# ---- /row -------------------------------------------------------------------------------------------

def test_row_is_one_leafs_recent_row_and_404_for_a_folder_or_nothing():
    client = _client()
    p = "/archive/journal/vig/2026-09/28/b.yobj"
    r = client.get(f"/books/{BOOK}/row", params={"path": p})
    assert r.status_code == 200
    listed = client.get(f"/books/{BOOK}/recent", params={"prefix": "/archive/journal/vig/"}).json()["rows"]
    assert r.json() == {"book_uuid": BOOK, "row": next(x for x in listed if x["path"] == p)}
    assert client.get(f"/books/{BOOK}/row", params={"path": "/archive/journal/vig"}).status_code == 404
    assert client.get(f"/books/{BOOK}/row", params={"path": "/archive/nope.yobj"}).status_code == 404
    assert client.get(f"/books/{BOOK}/row").status_code == 422             # path is required


# ---- /folders -----------------------------------------------------------------------------------------

def test_folders_offers_the_curated_resource_folders_and_never_a_shard_bucket():
    body = _client().get(f"/books/{BOOK}/folders", params={"parent": "/archive/resources/"}).json()
    # the book holds reading/, technical/, ab/ (YFF-4 hex) and 2026-09/ (a time bucket) there
    assert body == {"book_uuid": BOOK, "parent": "/archive/resources/", "folders": ["reading", "technical"],
                    "truncated": False}


def test_folders_under_a_kind_lists_its_actants():
    body = _client().get(f"/books/{BOOK}/folders", params={"parent": "/archive/journal"}).json()
    assert body["folders"] == ["ana", "vig"]


def test_folders_below_a_shard_offers_nothing_and_an_unknown_parent_is_empty():
    client = _client()
    assert client.get(f"/books/{BOOK}/folders",
                      params={"parent": "/archive/journal/vig/2026-09"}).json()["folders"] == []  # 28/: a day
    assert client.get(f"/books/{BOOK}/folders", params={"parent": "/nope"}).json()["folders"] == []


def test_folders_leaves_out_dot_folders():
    repo = InMemoryRepository()
    repo.put_book(BOOK, root_kuri="blake3://r", paths={
        "/.ytypes": "blake3://f1", "/.ytypes/x": "blake3://f2", "/.ytypes/x/v1.yobj": "blake3://1",
        "/archive": "blake3://f3", "/archive/j": "blake3://f4", "/archive/j/a.yobj": "blake3://2"})
    assert _client(repo=repo).get(f"/books/{BOOK}/folders", params={"parent": "/"}).json()["folders"] == \
        ["archive"]


# ---- the gate: exactly /list's ----------------------------------------------------------------------

ROUTES = {
    "recent": lambda c, h: c.get(f"/books/{BOOK}/recent", params={"prefix": "/archive/"}, headers=h),
    "row": lambda c, h: c.get(f"/books/{BOOK}/row", params={"path": "/archive/journal/vig/2026-09/28/a.yobj"},
                              headers=h),
    "folders": lambda c, h: c.get(f"/books/{BOOK}/folders", params={"parent": "/archive/"}, headers=h),
}


@pytest.mark.parametrize("route", sorted(ROUTES))
@pytest.mark.parametrize("case", ["signed_listener", "signed_outsider", "malformed", "unsigned",
                                  "unsigned_required"])
def test_each_timeline_read_is_gated_EXACTLY_as_list_is(route, case):
    priv, outsider = _pk(), _pk()
    client = _client({CHANNEL: {_addr(priv)}}, require_list_auth=(case == "unsigned_required"))
    headers = {"signed_listener": _list_headers(priv), "signed_outsider": _list_headers(outsider),
               "malformed": {"X-Mnem-Token": "not json", "X-Mnem-Delegation": "{}"},
               "unsigned": {}, "unsigned_required": {}}[case]
    listed = client.get(f"/books/{BOOK}/list", params={"folder": "/"}, headers=headers).status_code
    got = ROUTES[route](client, headers).status_code
    assert got == listed, f"{route}/{case}: /list answered {listed} and {route} {got}"
    assert got == {"signed_listener": 200, "signed_outsider": 403, "malformed": 403, "unsigned": 200,
                   "unsigned_required": 403}[case]


def test_an_unauthorized_caller_learns_nothing_about_the_parameters():
    """Validation sits AFTER the gate: a refused caller with a bad prefix gets the same 403."""
    client = _client({CHANNEL: set()}, require_list_auth=True)
    assert client.get(f"/books/{BOOK}/recent", params={"prefix": "/a/b/c/d/"}).status_code == 403
    assert client.get(f"/books/{BOOK}/recent", params={"prefix": "/archive/", "before": "x"}).status_code == 403


@pytest.mark.parametrize("signed, metric", [(True, "recent"), (False, "recent_unsigned")])
def test_recent_is_COUNTED_under_its_own_names(signed, metric):
    from index.metrics import ENDPOINT_CLASSES
    assert metric in ENDPOINT_CLASSES
    seen: list = []
    priv = _pk()
    rec = type("R", (), {"record": lambda self, book, ep, ok: seen.append(ep)})()
    client = _client({CHANNEL: {_addr(priv)}}, metrics=rec)
    client.get(f"/books/{BOOK}/recent", params={"prefix": "/archive/"},
               headers=_list_headers(priv) if signed else {})
    assert seen == [metric], seen
