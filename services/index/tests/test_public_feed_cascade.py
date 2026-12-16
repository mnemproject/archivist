"""The Cloud-Tasks adopt lane feeds the SAME public-feed projection as the resident-watcher lane.

Two lanes refresh a book's paths — `content.index_refresh.refresh_tree` (the resident watcher / checkpoint
reconcile) and the cascade's `/_tasks/adopt` (App Engine). A feed wired into only one of them silently
serves a different timeline depending on where the index runs, so this drives the cascade over REAL trees
and the REAL derivation rather than a fake delta.
"""
from __future__ import annotations

import json
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from content import reqauth
from content.cascade import Leaf, cascade
from content.crypto import seal
from content.index_refresh import full_projection, project_delta
from content.public_feed import derive_public_posts, write_public_posts
from content.store import ContentError, ContentStore, LocalDirBackend
from index.projection_cascade import ADOPT_ROUTE, EVENT_ROUTE, REPROJECT_ROUTE, InProcessEnqueuer, \
    add_cascade_routes
from index.repository import InMemoryRepository

BOOK = "bk-alice"
KEY = b"k" * 32


def _post(posted_at, visibility="public"):
    return json.dumps({"posted_at": posted_at, "visibility": visibility}).encode()


def _chain_verify(address, message, signature):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(address)).verify(bytes.fromhex(signature), message)
        return True
    except Exception:  # noqa: BLE001
        return False


@pytest.fixture
def harness(tmp_path):
    store = ContentStore(LocalDirBackend(tmp_path))
    repo = InMemoryRepository()
    chain_key = reqauth.new_device_key()
    chain_addr = reqauth.device_pub_hex(chain_key)
    device = reqauth.new_device_key()
    delegation = reqauth.make_delegation(chain_addr, reqauth.device_pub_hex(device),
                                         int(time.time()) + 3600,
                                         chain_sign=lambda m: chain_key.sign(m).hex())

    def authorize_event(token, deleg, book, kuri):
        try:
            reqauth.authorize_write(token, deleg, chain_verify=_chain_verify,
                                    is_actant=lambda b, a: a == chain_addr, now=int(time.time()))
            return True
        except reqauth.AuthError:
            return False

    app = FastAPI()
    enq = InProcessEnqueuer()
    add_cascade_routes(app, repository=repo, store_factory=lambda b: store, enqueuer=enq,
                       authorize_event=authorize_event, project_delta=project_delta,
                       full_projection=full_projection,
                       derive_public_posts=derive_public_posts,
                       write_public_posts=write_public_posts)
    client = TestClient(app)
    enq._client = client

    def anchor(files: dict) -> str:
        leaves = [Leaf(path=p, kuri=store.put(d), size=len(d)) for p, d in sorted(files.items())]
        root = cascade(leaves, store).root_kuri
        t = reqauth.sign_request(device, BOOK, root, int(time.time()), f"n{time.time_ns()}")
        body = {"token": {"book": t.book, "kuri": t.kuri, "ts": t.ts, "nonce": t.nonce,
                          "signature": t.signature},
                "delegation": {"address": delegation.address, "device_pub": delegation.device_pub,
                               "expiry": delegation.expiry, "signature": delegation.signature},
                "changes": [{"channel_id": 2, "book_uuid": BOOK, "to_root": root}]}
        assert client.post(EVENT_ROUTE, json=body).status_code == 200
        return root

    return anchor, repo, client, store


def _paths(repo):
    return [r["path"] for r in repo.public_feed()[0]]


def test_the_adopt_lane_projects_public_posts(harness):
    anchor, repo, _client, _store = harness
    anchor({"/p/a.yobj": _post("2026-01-01T00:00:00Z"),
            "/p/b.yobj": _post("2026-02-01T00:00:00Z")})
    assert _paths(repo) == ["/p/b.yobj", "/p/a.yobj"]       # newest posted_at first


def test_the_adopt_lane_honours_the_anchored_record(harness):
    anchor, repo, _client, _store = harness
    anchor({"/p/sealed.yobj": seal(_post("2026-01-01T00:00:00Z"), KEY),
            "/p/granted.yobj": _post("2026-01-01T00:00:00Z", visibility="granted"),
            "/p/open.yobj": _post("2026-01-01T00:00:00Z")})
    assert _paths(repo) == ["/p/open.yobj"]


def test_a_second_anchor_updates_the_feed_through_the_delta(harness):
    anchor, repo, _client, _store = harness
    anchor({"/p/a.yobj": _post("2026-01-01T00:00:00Z")})
    anchor({"/p/a.yobj": _post("2026-01-01T00:00:00Z"), "/p/c.yobj": _post("2026-05-01T00:00:00Z")})
    assert _paths(repo) == ["/p/c.yobj", "/p/a.yobj"]


def test_reproject_rebuilds_the_feed_from_the_root(harness):
    anchor, repo, client, _store = harness
    root = anchor({"/p/a.yobj": _post("2026-01-01T00:00:00Z")})
    repo.put_public_post(book_uuid=BOOK, path="/p/stale.yobj", kuri="k",
                         posted_at="2099-01-01T00:00:00Z")
    r = client.post(REPROJECT_ROUTE, json={"book_uuid": BOOK, "root_kuri": root},
                    headers={"X-AppEngine-QueueName": "inproc"})
    assert r.status_code == 200, r.text
    assert _paths(repo) == ["/p/a.yobj"]                     # the invented row did not survive


def test_the_cascade_without_the_feed_wiring_is_unchanged(tmp_path):
    """The derivation is injected, so a deployment that has not wired it keeps its exact behaviour:
    paths projected, no feed rows, no error."""
    store = ContentStore(LocalDirBackend(tmp_path))
    repo = InMemoryRepository()
    app = FastAPI()
    add_cascade_routes(app, repository=repo, store_factory=lambda b: store,
                       enqueuer=InProcessEnqueuer(), authorize_event=lambda *a: True,
                       project_delta=project_delta, full_projection=full_projection)
    client = TestClient(app)
    data = _post("2026-01-01T00:00:00Z")
    root = cascade([Leaf(path="/p/a.yobj", kuri=store.put(data), size=len(data))], store).root_kuri
    r = client.post(ADOPT_ROUTE, json={"book_uuid": BOOK, "to_root": root},
                    headers={"X-AppEngine-QueueName": "inproc"})
    assert r.status_code == 200, r.text
    assert repo.kuri_for(BOOK, "/p/a.yobj") is not None
    assert repo.public_feed() == ([], None)


def test_an_unreadable_feed_leaf_leaves_the_root_standing(harness):
    """The adopt lane derives the feed BEFORE writing paths, so a store blip fails the task with the OLD
    root still stamped — Cloud Tasks then retries the whole adopt. Writing first would advance the root
    and make the retry a no-op, which is how a transient error becomes permanent de-listing."""
    anchor, repo, client, store = harness
    root1 = anchor({"/p/a.yobj": _post("2026-01-01T00:00:00Z")})
    assert _paths(repo) == ["/p/a.yobj"]

    new_bytes = _post("2026-02-01T00:00:00Z")
    leaves = [Leaf(path=p, kuri=store.put(d), size=len(d)) for p, d in sorted(
        {"/p/a.yobj": _post("2026-01-01T00:00:00Z"), "/p/b.yobj": new_bytes}.items())]
    root2 = cascade(leaves, store).root_kuri
    bad = store.put(new_bytes)

    real_get = store.get
    store.get = lambda k: (_ for _ in ()).throw(ContentError("blip")) if k == bad else real_get(k)
    r = client.post(ADOPT_ROUTE, json={"book_uuid": BOOK, "to_root": root2},
                    headers={"X-AppEngine-QueueName": "inproc"})
    assert r.status_code == 500                       # fail-closed → Cloud Tasks retries
    assert repo.root_kuri(BOOK) == root1              # root-last held: the OLD root still stands
    assert _paths(repo) == ["/p/a.yobj"]              # …and nothing was de-listed

    store.get = real_get                              # the retry, once the blip passes
    r = client.post(ADOPT_ROUTE, json={"book_uuid": BOOK, "to_root": root2},
                    headers={"X-AppEngine-QueueName": "inproc"})
    assert r.status_code == 200
    assert _paths(repo) == ["/p/b.yobj", "/p/a.yobj"]


def test_an_unlistable_post_does_not_wedge_the_adopt_lane(harness):
    """F1's shape: a member-written record whose `posted_at` is unbounded. If that reached an indexed
    write it would fail deterministically, and a deterministic failure inside a Cloud Task is an infinite
    retry — one member's post stopping their book from projecting at all. It must simply not list."""
    anchor, repo, _client, _store = harness
    anchor({"/p/huge.yobj": _post("2026-01-01T00:00:00Z" + "9" * 60_000),
            "/p/ok.yobj": _post("2026-01-01T00:00:00Z")})
    assert _paths(repo) == ["/p/ok.yobj"]
    assert repo.kuri_for(BOOK, "/p/huge.yobj") is not None   # projected as a path, just not listed


def test_a_feed_read_blip_does_not_demolish_the_books_projection(harness):
    """A transient feed-read failure must not be mistaken for "the base tree is unreadable". If it is,
    the fallback runs `remove_book` — destroying the whole book's projection — re-projects it O(book),
    re-reads the same leaf and fails anyway, leaving the book holding the NEW root's paths under the OLD
    root. Nothing about one leaf being briefly unreadable justifies that.

    TWO guards close this and either suffices, so breaking it takes both mutations: the fallback must stop
    catching feed errors AND the cold path must derive after `remove_book`. Verified in that combination —
    a single-guard mutation leaves this green, which is the honest reason neither is claimed alone."""
    anchor, repo, client, store = harness
    root1 = anchor({"/p/a.yobj": _post("2026-01-01T00:00:00Z")})

    new_bytes = _post("2026-02-01T00:00:00Z")
    leaves = [Leaf(path=p, kuri=store.put(d), size=len(d)) for p, d in sorted(
        {"/p/a.yobj": _post("2026-01-01T00:00:00Z"), "/p/b.yobj": new_bytes}.items())]
    root2 = cascade(leaves, store).root_kuri

    bad, real_get = store.put(new_bytes), store.get
    store.get = lambda k: (_ for _ in ()).throw(ContentError("blip")) if k == bad else real_get(k)
    assert client.post(ADOPT_ROUTE, json={"book_uuid": BOOK, "to_root": root2},
                       headers={"X-AppEngine-QueueName": "inproc"}).status_code == 500

    assert repo.root_kuri(BOOK) == root1                  # the root did not move…
    assert repo.paths(BOOK) == ["/", "/p", "/p/a.yobj"]   # …and neither did the paths under it
    assert repo.kuri_for(BOOK, "/p/b.yobj") is None       # no half-applied projection under an old root
