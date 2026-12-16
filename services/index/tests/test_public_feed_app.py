"""`GET /public/feed` — the public-timeline read surface, driven end to end with a TestClient."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from index.app import create_app
from index.repository import InMemoryRepository
from index.resolver import Resolver

A, B = "bk-alice", "bk-bob"


@pytest.fixture
def repo():
    return InMemoryRepository()


@pytest.fixture
def client(repo):
    return TestClient(create_app(authorizer=None, resolver=Resolver(repo)))


def _put(repo, book, path, posted_at):
    # the feed is a facet of the path projection, so project the path first — what a refresh does
    repo.refresh_paths(book, root_kuri="blake3://root", upserts={path: f"blake3://{path}"}, removals=[])
    repo.put_public_post(book_uuid=book, path=path, kuri=f"blake3://{path}", posted_at=posted_at)


def _seed(repo):
    _put(repo, A, "/p/a1.yobj", "2026-01-01T00:00:00Z")
    _put(repo, B, "/p/b1.yobj", "2026-02-01T00:00:00Z")
    _put(repo, A, "/p/a2.yobj", "2026-03-01T00:00:00Z")


def test_the_feed_serves_every_book_newest_first(client, repo):
    _seed(repo)
    body = client.get("/public/feed").json()
    assert [e["path"] for e in body["entries"]] == ["/p/a2.yobj", "/p/b1.yobj", "/p/a1.yobj"]
    assert {e["book_uuid"] for e in body["entries"]} == {A, B}
    assert body["next_cursor"] is None


def test_an_empty_projection_is_an_empty_page_not_an_error(client):
    body = client.get("/public/feed").json()
    assert body["entries"] == [] and body["next_cursor"] is None


def test_the_cursor_pages_through_without_dropping_or_repeating(client, repo):
    _seed(repo)
    seen, url = [], "/public/feed?limit=2"
    for _ in range(5):
        body = client.get(url).json()
        seen += [e["path"] for e in body["entries"]]
        if body["next_cursor"] is None:
            break
        url = f"/public/feed?limit=2&cursor={body['next_cursor']}"
    assert seen == ["/p/a2.yobj", "/p/b1.yobj", "/p/a1.yobj"]


def test_a_page_is_bounded_however_large_a_limit_is_asked_for(client, repo):
    for i in range(12):
        _put(repo, A, f"/p/{i:02d}.yobj", f"2026-01-{i + 1:02d}T00:00:00Z")
    body = client.get("/public/feed?limit=5").json()
    assert len(body["entries"]) == 5 and body["next_cursor"] is not None
    huge = client.get("/public/feed?limit=100000").json()
    assert len(huge["entries"]) == 12                    # capped, never an unbounded scan


def test_a_nonsense_limit_still_yields_a_usable_page(client, repo):
    """A zero or negative `limit` must clamp to a real page, not slice one off the end of the list."""
    _seed(repo)
    for bad in (0, -3):
        body = client.get(f"/public/feed?limit={bad}").json()
        assert [e["path"] for e in body["entries"]] == ["/p/a2.yobj"]
        assert body["next_cursor"] is not None           # …and it still says there is more


def test_the_book_parameter_narrows_the_same_page(client, repo):
    _seed(repo)
    body = client.get(f"/public/feed?book={A}").json()
    assert [e["path"] for e in body["entries"]] == ["/p/a2.yobj", "/p/a1.yobj"]
    assert body["book_uuid"] == A


def test_the_feed_needs_no_token_and_no_book_route(client, repo):
    """It is not book-scoped, so neither the 421 routing pre-gate nor the read ACL applies — and that is
    safe only because a row got here by proving itself public from the anchored record."""
    _seed(repo)
    assert client.get("/public/feed").status_code == 200


def test_a_request_cannot_add_a_post_to_the_feed(client, repo):
    """There is no write surface on this route: the feed answers from the projection, and a caller
    inventing book/path/posted_at query parameters changes nothing about what is listed."""
    _put(repo, A, "/p/real.yobj", "2026-01-01T00:00:00Z")
    body = client.get("/public/feed?path=/p/fake.yobj&posted_at=2099-01-01T00:00:00Z"
                      "&visibility=public&book_uuid=bk-mallory").json()
    assert [e["path"] for e in body["entries"]] == ["/p/real.yobj"]


def test_a_resolver_without_the_feed_surface_mounts_no_route():
    """The route is opt-in on the resolver's capability, so an older wiring keeps its exact surface."""
    class OldResolver:
        def resolve(self, book_uuid, path):
            return None

    client = TestClient(create_app(authorizer=None, resolver=OldResolver()))
    assert client.get("/public/feed").status_code == 404
