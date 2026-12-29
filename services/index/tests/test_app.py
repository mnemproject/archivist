"""Slice I-HTTP: the index HTTP API. Drives the FastAPI app end to end with a TestClient — the gated
POST /authorize (200 with a verifiable capability for a listener, 403 otherwise) + the read endpoints."""
import pytest
from fastapi.testclient import TestClient

from index.app import create_app
from index.authz import AuthorizingResolver
from index.capability import CapabilityMinter
from index.repository import InMemoryRepository
from index.resolver import Resolver

BOOK, CHANNEL = "BK", 7
ROOT = "blake3://" + "ab" * 32
KURI = "blake3://" + "11" * 32
KEY = b"0" * 32


class FakeMnembook:
    def __init__(self, listeners):
        self._listeners = listeners

    def is_listener(self, channel_id, address):
        return address in self._listeners.get(channel_id, set())


def _client(url_minter=None):
    repo = InMemoryRepository()
    repo.put_book(BOOK, root_kuri=ROOT, paths={"/": ROOT, "/photos": "blake3://" + "a1" * 32,
                                               "/photos/a.jpg": KURI})
    resolver = Resolver(repo)
    authorizer = AuthorizingResolver(resolver, CapabilityMinter(KEY, clock=lambda: 1000.0),
                                     FakeMnembook({CHANNEL: {"5Alice"}}), channel_of={BOOK: CHANNEL}.get,
                                     url_minter=url_minter)
    # the trusted lane is OPT-IN now; these cases exercise it, so they say so
    return TestClient(create_app(authorizer, resolver, trusted_principal_lane=True))


@pytest.fixture
def client():
    return _client()


def test_health(client):
    h = client.get("/health").json()
    assert h["ok"] is True and h["service"] == "index" and {"version", "commit", "mnem_core"} <= set(h)  # S1


def test_authorize_listener_gets_capability(client):
    r = client.post("/authorize", json={"book_uuid": BOOK, "path": "/photos/a.jpg", "principal": "5Alice"})
    assert r.status_code == 200
    body = r.json()
    assert body["kuri"] == KURI
    cap = CapabilityMinter(KEY, clock=lambda: 1000.0).verify(body["capability"], now=1030.0)
    assert cap is not None and cap.book_uuid == BOOK and cap.kuri == KURI


def test_authorize_omits_redirect_url_when_gateway_serves(client):
    # no url-minter wired (local / LAN / public): the response carries no signed URL — the gateway serves.
    body = client.post("/authorize", json={"book_uuid": BOOK, "path": "/photos/a.jpg", "principal": "5Alice"}).json()
    assert body["redirect_url"] is None


def test_authorize_relays_the_signed_redirect_url_for_a_private_backend():
    # private cloud backend: the index mints a per-object signed URL and the response relays it so the
    # client can hand it to the media server (x-mnem-redirect) for the private-bucket 302.
    client = _client(url_minter=lambda book, kuri: f"https://signed/{kuri}?sig=x")  # (book, kuri) — book-aware (#9)
    body = client.post("/authorize", json={"book_uuid": BOOK, "path": "/photos/a.jpg", "principal": "5Alice"}).json()
    assert body["redirect_url"] == f"https://signed/{KURI}?sig=x"


def test_authorize_non_listener_403(client):
    r = client.post("/authorize", json={"book_uuid": BOOK, "path": "/photos/a.jpg", "principal": "5Carol"})
    assert r.status_code == 403


def test_authorize_missing_path_403(client):
    r = client.post("/authorize", json={"book_uuid": BOOK, "path": "/nope", "principal": "5Alice"})
    assert r.status_code == 403


def test_root_kuri(client):
    assert client.get(f"/books/{BOOK}/root_kuri").json()["root_kuri"] == ROOT
    assert client.get("/books/UNKNOWN/root_kuri").status_code == 404


def test_list(client):
    body = client.get(f"/books/{BOOK}/list", params={"folder": "/"}).json()
    got = sorted((e["path"], e["is_folder"]) for e in body["entries"])
    assert got == [("/photos", True)]
    assert body["next_cursor"] is None                 # small folder → one page


def test_list_paginates_with_next_cursor():
    repo = InMemoryRepository()
    repo.put_book(BOOK, root_kuri=ROOT, paths={f"/d/f{i}.txt": "blake3://" + f"{i:064x}" for i in range(3)})
    resolver = Resolver(repo)
    authorizer = AuthorizingResolver(resolver, CapabilityMinter(KEY, clock=lambda: 1000.0),
                                     FakeMnembook({}), channel_of={BOOK: CHANNEL}.get)
    client = TestClient(create_app(authorizer, resolver, trusted_principal_lane=True))
    r1 = client.get(f"/books/{BOOK}/list", params={"folder": "/d", "limit": 2}).json()
    assert [e["path"] for e in r1["entries"]] == ["/d/f0.txt", "/d/f1.txt"]
    assert r1["next_cursor"] == "/d/f1.txt"            # more remain → keyset cursor
    r2 = client.get(f"/books/{BOOK}/list",
                    params={"folder": "/d", "limit": 2, "cursor": r1["next_cursor"]}).json()
    assert [e["path"] for e in r2["entries"]] == ["/d/f2.txt"]
    assert r2["next_cursor"] is None                    # exhausted


# ==== B1: the /list read gate (accept-both -> require) — docs/plans/b1-list-gating.md ================


def _ed_chain_verify(addr, msg, sig):
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(addr)).verify(bytes.fromhex(sig), msg)
        return True
    except (InvalidSignature, ValueError):
        return False


def _list_client(listeners, *, require_list_auth=False, open_list_books=frozenset(), metrics=None):
    repo = InMemoryRepository()
    repo.put_book(BOOK, root_kuri=ROOT, paths={"/": ROOT, "/photos": "blake3://" + "a1" * 32})
    resolver = Resolver(repo)
    authorizer = AuthorizingResolver(resolver, CapabilityMinter(KEY, clock=lambda: 1000.0),
                                     FakeMnembook(listeners), channel_of={BOOK: CHANNEL}.get,
                                     chain_verify=_ed_chain_verify, clock=lambda: 1000.0)
    return TestClient(create_app(authorizer, resolver, require_list_auth=require_list_auth,
                                 open_list_books=open_list_books, metrics=metrics))


def _list_headers(priv):
    import dataclasses
    import json

    from content import reqauth
    device = reqauth.new_device_key()
    deleg = reqauth.make_delegation(priv.public_key().public_bytes_raw().hex(),
                                    reqauth.device_pub_hex(device), 1000 + 3600,
                                    chain_sign=lambda m: priv.sign(m).hex())
    tok = reqauth.sign_request(device, BOOK, ROOT, 1000, "nonce-list")
    return {"X-Mnem-Token": json.dumps(dataclasses.asdict(tok)),
            "X-Mnem-Delegation": json.dumps(dataclasses.asdict(deleg))}


def test_list_signed_listener_ok():
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    priv = Ed25519PrivateKey.generate()
    client = _list_client({CHANNEL: {priv.public_key().public_bytes_raw().hex()}})
    r = client.get(f"/books/{BOOK}/list", params={"folder": "/"}, headers=_list_headers(priv))
    assert r.status_code == 200
    assert [e["path"] for e in r.json()["entries"]] == ["/photos"]


def test_list_signed_non_listener_403():
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    outsider = Ed25519PrivateKey.generate()          # a valid signature, but not a listener
    client = _list_client({CHANNEL: {"5SomeoneElse"}})
    r = client.get(f"/books/{BOOK}/list", params={"folder": "/"}, headers=_list_headers(outsider))
    assert r.status_code == 403                       # no leak of why


def test_list_malformed_auth_header_403():
    client = _list_client({CHANNEL: set()})
    r = client.get(f"/books/{BOOK}/list", params={"folder": "/"},
                   headers={"X-Mnem-Token": "not json", "X-Mnem-Delegation": "{}"})
    assert r.status_code == 403


def test_list_unsigned_accepted_in_accept_both():
    client = _list_client({CHANNEL: set()})           # accept-both is the default
    r = client.get(f"/books/{BOOK}/list", params={"folder": "/"})
    assert r.status_code == 200                        # legacy still served during the transition


def test_list_unsigned_refused_when_require_list_auth():
    client = _list_client({CHANNEL: set()}, require_list_auth=True)
    r = client.get(f"/books/{BOOK}/list", params={"folder": "/"})
    assert r.status_code == 403                        # the flip: no signature -> no data


def test_integrity_status_absent_when_unwired(client):
    assert client.get("/integrity/status").status_code == 404


def test_integrity_status_flags_and_clears():
    from index.repository import integrity_status
    repo = InMemoryRepository()
    repo.put_book(BOOK, root_kuri=ROOT, paths={"/": ROOT})
    resolver = Resolver(repo)
    authorizer = AuthorizingResolver(resolver, CapabilityMinter(KEY, clock=lambda: 1000.0),
                                     FakeMnembook({CHANNEL: {"5Alice"}}), channel_of={BOOK: CHANNEL}.get)
    client = TestClient(create_app(authorizer, resolver,
                                   integrity_status=lambda: integrity_status(repo)))
    assert client.get("/integrity/status").json()["ok"] is True     # always 200; ok IS the signal
    repo.raise_integrity_alarm(book_uuid=BOOK, channel_id=CHANNEL, root_kuri=ROOT,
                               missing_kuri=KURI, kind="missing_leaf", at=1.0)
    body = client.get("/integrity/status").json()
    assert body["ok"] is False and body["alarm_count"] == 1
    assert body["alarms"][0]["book_uuid"] == BOOK and body["alarms"][0]["missing_kuri"] == KURI
    repo.clear_integrity_alarms(BOOK)                               # the watcher's healthy-refresh clear
    assert client.get("/integrity/status").json()["ok"] is True


# ==== the routing guard (routing.py): the wrong-index 421, raised BEFORE the ACL gate ================
#
# Every book-scoped route calls `_routed(book)` first: with a guard wired, a book on a channel this index
# provably does NOT serve gets 421 + chain-public routing facts; a SERVED book keeps its previous behavior
# EXACTLY (incl. the uniform 403 for an ACL denial — the whole point is the denial surface is unchanged).

from index.routing import MisdirectedBook

MISDIRECTED_BOOK = "MISBK"
MIS_CHANNEL = 9
MIS_INDEX = "https://index-b.example"
MIS_MEDIA = "https://media-b.example"


class GuardStub:
    """Raises `MisdirectedBook` (→ 421) for ONE designated book; every other book is served (None).
    Mirrors `RoutingGuard.check` at the interface the app calls — the guard's own classification/TTL is
    unit-tested in test_routing.py; here we only prove the app WIRES it into each route."""

    def check(self, book_uuid: str) -> None:
        if book_uuid == MISDIRECTED_BOOK:
            raise MisdirectedBook(MISDIRECTED_BOOK, MIS_CHANNEL, MIS_INDEX, MIS_MEDIA)


EXPECTED_421_BODY = {"error": "misdirected", "book_uuid": MISDIRECTED_BOOK, "channel_id": MIS_CHANNEL,
                     "index_endpoint": MIS_INDEX, "media_endpoint": MIS_MEDIA}


def _guarded_client():
    """The standard fixture app PLUS the routing guard, and the misdirected book seeded into the repo so
    a SERVED-book request has real data to fall through to (isolates the 421 to routing, not a 404)."""
    repo = InMemoryRepository()
    repo.put_book(BOOK, root_kuri=ROOT, paths={"/": ROOT, "/photos": "blake3://" + "a1" * 32,
                                               "/photos/a.jpg": KURI})
    repo.put_book(MISDIRECTED_BOOK, root_kuri=ROOT, paths={"/": ROOT, "/photos/a.jpg": KURI})
    resolver = Resolver(repo)
    authorizer = AuthorizingResolver(resolver, CapabilityMinter(KEY, clock=lambda: 1000.0),
                                     FakeMnembook({CHANNEL: {"5Alice"}, MIS_CHANNEL: {"5Alice"}}),
                                     channel_of={BOOK: CHANNEL, MISDIRECTED_BOOK: MIS_CHANNEL}.get)
    return TestClient(create_app(authorizer, resolver, routing_guard=GuardStub(),
                                 trusted_principal_lane=True))


# --- each of the 5 DIRECT routes: 421 for the misdirected book, prior behavior for a served book ----

def test_authorize_misdirected_book_421():
    client = _guarded_client()
    r = client.post("/authorize", json={"book_uuid": MISDIRECTED_BOOK, "path": "/photos/a.jpg",
                                        "principal": "5Alice"})
    assert r.status_code == 421 and r.json() == EXPECTED_421_BODY
    # a SERVED book on the same guarded app keeps the prior 200 (routing runs first, then the ACL gate)
    served = client.post("/authorize", json={"book_uuid": BOOK, "path": "/photos/a.jpg",
                                             "principal": "5Alice"})
    assert served.status_code == 200 and served.json()["kuri"] == KURI


def test_authorize_request_misdirected_book_421():
    client = _guarded_client()
    # _routed(req.token.book) runs BEFORE any signature work, so a stub token suffices to trip the 421
    body = {"token": {"book": MISDIRECTED_BOOK, "kuri": "blake3://x", "ts": 1, "nonce": "n",
                      "signature": "00"},
            "delegation": {"address": "a", "device_pub": "d", "expiry": 1, "signature": "00"}}
    r = client.post("/authorize-request", json=body)
    assert r.status_code == 421 and r.json() == EXPECTED_421_BODY
    # a served book falls through to the ACL/verify path → 403 (chain_verify unwired), NOT 421
    body["token"]["book"] = BOOK
    assert client.post("/authorize-request", json=body).status_code == 403


def test_authorize_write_misdirected_book_421():
    client = _guarded_client()
    body = {"token": {"book": MISDIRECTED_BOOK, "kuri": "blake3://x", "ts": 1, "nonce": "n",
                      "signature": "00"},
            "delegation": {"address": "a", "device_pub": "d", "expiry": 1, "signature": "00"}}
    r = client.post("/authorize-write", json=body)
    assert r.status_code == 421 and r.json() == EXPECTED_421_BODY
    body["token"]["book"] = BOOK
    assert client.post("/authorize-write", json=body).status_code == 403


def test_root_kuri_misdirected_book_421():
    client = _guarded_client()
    r = client.get(f"/books/{MISDIRECTED_BOOK}/root_kuri")
    assert r.status_code == 421 and r.json() == EXPECTED_421_BODY
    assert client.get(f"/books/{BOOK}/root_kuri").json()["root_kuri"] == ROOT   # served: prior behavior


def test_list_misdirected_book_421():
    client = _guarded_client()
    r = client.get(f"/books/{MISDIRECTED_BOOK}/list", params={"folder": "/"})
    assert r.status_code == 421 and r.json() == EXPECTED_421_BODY
    entries = client.get(f"/books/{BOOK}/list", params={"folder": "/"}).json()["entries"]  # served
    assert sorted((e["path"], e["is_folder"]) for e in entries) == [("/photos", True)]


# --- THE INVARIANT: the routing guard does not change the ACL denial surface ------------------------

def test_acl_denial_for_a_served_book_is_still_a_uniform_403():
    # The guard only ADDS a 421 for provably-foreign channels. For a SERVED book, an ACL-denied read
    # returns exactly the pre-guard uniform 403 "not authorized" — byte-identical to a nonexistent path,
    # so nothing about WHY a served-channel request was denied leaks through the routing change.
    client = _guarded_client()
    denied = client.post("/authorize", json={"book_uuid": BOOK, "path": "/photos/a.jpg",
                                             "principal": "5Carol"})     # not a listener
    assert denied.status_code == 403 and denied.json()["detail"] == "not authorized"
    missing = client.post("/authorize", json={"book_uuid": BOOK, "path": "/nope",
                                              "principal": "5Alice"})    # nonexistent path
    assert missing.status_code == 403 and missing.json()["detail"] == "not authorized"


# --- ingest + timeline + projection: NEW submissions are gated; the GET ticket poll is NOT ----------

def _guarded_upload_client():
    """An ingest app whose routing_check trips 421 for the misdirected book. The upload authorizer denies
    everything (isolates the routing gate — a served book falls through to the auth 403, not a spool)."""
    from index.uploads import add_upload_routes
    app = create_app(authorizer=None, resolver=None)
    add_upload_routes(app, spool=_SpoolStub(), authorize_upload=lambda *a: False,
                      routing_check=GuardStub().check)
    return TestClient(app)


class _SpoolStub:
    def status(self, ticket):
        return {"ticket": ticket, "status": "pending"}   # what the ungated GET poll returns


def test_ingest_submit_misdirected_book_421_but_ticket_poll_is_not_gated():
    client = _guarded_upload_client()
    body = {"token": {"book": MISDIRECTED_BOOK, "kuri": "blake3://x", "ts": 1, "nonce": "n",
                      "signature": "00"},
            "delegation": {"address": "a", "device_pub": "d", "expiry": 1, "signature": "00"},
            "filer": "default", "items": [{"b64": "eA==", "mime_type": "text/plain", "path": "/a"}]}
    assert client.post(f"/books/{MISDIRECTED_BOOK}/ingest", json=body).status_code == 421
    # the GET ticket poll is DELIBERATELY ungated (a ticket lives with the node that accepted it) — a
    # "misdirected" book still gets its normal poll response, no 421
    poll = client.get(f"/books/{MISDIRECTED_BOOK}/ingest/tkt-1")
    assert poll.status_code == 200 and poll.json()["status"] == "pending"


def test_timeline_submit_misdirected_book_421_but_ticket_poll_is_not_gated():
    client = _guarded_upload_client()
    body = {"token": {"book": MISDIRECTED_BOOK, "kuri": "blake3://x", "ts": 1, "nonce": "n",
                      "signature": "00"},
            "delegation": {"address": "a", "device_pub": "d", "expiry": 1, "signature": "00"},
            "post": {"caption": "hi"}, "photos": [{"b64": "eA==", "mime_type": "image/png"}]}
    assert client.post(f"/timeline/{MISDIRECTED_BOOK}/posts", json=body).status_code == 421
    poll = client.get(f"/timeline/{MISDIRECTED_BOOK}/posts/tkt-1")
    assert poll.status_code == 200 and poll.json()["status"] == "pending"


def test_projection_put_misdirected_book_421():
    from index.projection import add_projection_route
    app = create_app(authorizer=None, resolver=None)
    add_projection_route(app, repository=None, authorize_projection=lambda *a: False,
                         routing_check=GuardStub().check)
    client = TestClient(app)
    body = {"token": {"book": MISDIRECTED_BOOK, "kuri": "blake3://x", "ts": 1, "nonce": "n",
                      "signature": "00"},
            "delegation": {"address": "a", "device_pub": "d", "expiry": 1, "signature": "00"},
            "root_kuri": "blake3://root", "paths": {"/": "blake3://root"}}
    assert client.post(f"/books/{MISDIRECTED_BOOK}/projection", json=body).status_code == 421


# ==== B2: the self-discovery reads — /principal-book + /books/{uuid}/head ============================


def _b2_client(**create_app_kwargs):
    """A bare app over the shared fixture repo, with the B2 kwargs (principal_resolver/head_provider)
    threaded into create_app so the routes mount only when their dependency is wired."""
    repo = InMemoryRepository()
    repo.put_book(BOOK, root_kuri=ROOT, paths={"/": ROOT})
    resolver = Resolver(repo)
    authorizer = AuthorizingResolver(resolver, CapabilityMinter(KEY, clock=lambda: 1000.0),
                                     FakeMnembook({CHANNEL: {"5Alice"}}), channel_of={BOOK: CHANNEL}.get)
    return create_app(authorizer, resolver, **create_app_kwargs)


def test_principal_book_route_resolves_or_404s():
    app = _b2_client(principal_resolver=lambda a: (
        {"principal_channel": 9, "principal_book": "PB-UUID"} if a == "5Alice" else None))
    client = TestClient(app)
    r = client.get("/principal-book", params={"address": "5Alice"})
    assert r.status_code == 200
    assert r.json() == {"address": "5Alice", "principal_channel": 9, "principal_book": "PB-UUID"}
    assert client.get("/principal-book", params={"address": "5Bob"}).status_code == 404


def test_principal_book_route_is_unmounted_when_not_wired():
    app = _b2_client()                                     # principal_resolver defaults None
    assert "/principal-book" not in {r.path for r in app.routes}   # not merely a 404 — no route at all


def test_head_route_returns_the_summary_or_404s():
    CK = "blake3://" + "cc" * 32
    summary = {"commit_kuri": CK, "seq": 5, "size_bytes": 100, "size_delta_bytes": 10, "root_kuri": ROOT}
    app = _b2_client(head_provider=lambda b: summary if b == BOOK else None)
    client = TestClient(app)
    r = client.get(f"/books/{BOOK}/head")
    assert r.status_code == 200
    assert r.json() == {"book_uuid": BOOK, "commit_kuri": CK, "seq": 5,
                        "size_bytes": 100, "size_delta_bytes": 10, "root_kuri": ROOT}
    assert client.get("/books/UNKNOWN/head").status_code == 404


def test_head_route_is_unmounted_when_not_wired():
    app = _b2_client()                                     # head_provider defaults None
    assert "/books/{book_uuid}/head" not in {r.path for r in app.routes}


# ---- the principal-trusting lane is OPT-IN ---------------------------------------------------------
#
# `POST /authorize` takes `{book_uuid, path, principal}` with NO signature and hands back a capability plus
# a pre-signed GET URL into the private content bucket. `authorize_read` has always documented it as "only
# safe behind the host's own boundary" — and it was mounted unconditionally, including on the App Engine
# index, which has no ingress restriction. Both inputs are public chain facts: a book uuid derives from
# genesis + channel, and every actant/listener address is on-chain.

def test_the_principal_trusting_route_is_NOT_mounted_by_default():
    """Default OFF. A caller who claims to be a listener gets 404 — the route is not there to answer."""
    repo = InMemoryRepository()
    repo.put_book(BOOK, root_kuri=ROOT, paths={"/": ROOT, "/photos/a.jpg": KURI})
    authorizer = AuthorizingResolver(Resolver(repo), CapabilityMinter(KEY, clock=lambda: 1000.0),
                                     FakeMnembook({CHANNEL: {"5Alice"}}), channel_of={BOOK: CHANNEL}.get)
    client = TestClient(create_app(authorizer, Resolver(repo)))   # no trusted_principal_lane
    r = client.post("/authorize", json={"book_uuid": BOOK, "path": "/photos/a.jpg", "principal": "5Alice"})
    assert r.status_code == 404, "the self-claimed-principal route is mounted by default"


def test_the_public_appengine_factory_does_not_open_the_trusted_lane():
    """The default is only half the guard — what matters is the factory that actually serves the public
    internet. Read as SOURCE rather than by building the app, because `appengine_app()` needs Datastore
    and a secret; the thing being pinned is that the flag is passed, and passed False."""
    import inspect

    import index.runtime as rt
    src = inspect.getsource(rt.appengine_app)
    assert "trusted_principal_lane=False" in src, \
        "appengine_app() must explicitly close the principal-trusting lane"


def test_the_lane_still_works_when_a_closed_host_asks_for_it():
    """Opt-in must actually opt in — a node serving its own boundary keeps the route it has always had."""
    assert _client().post("/authorize",
                          json={"book_uuid": BOOK, "path": "/photos/a.jpg",
                                "principal": "5Alice"}).status_code == 200


# ==== /list?ytype= — the book's entries of one yType, newest first ==================================

POST_YTYPE = "/ytypes/timeline_post/"
NOTE_YTYPE = "/ytypes/note/"


def _timeline_client():
    """A book holding posts sharded across week folders, plus a note — so a query that dropped its
    filter, or its ordering, gives a different answer than the one asserted."""
    repo = InMemoryRepository()
    paths, ytypes, sizes = {"/": ROOT}, {"/": "/ytypes/list/"}, {}
    for week, name, ytype, size in ((30, "a", POST_YTYPE, 11), (31, "b", POST_YTYPE, 22),
                                    (32, "c", POST_YTYPE, 33), (32, "n", NOTE_YTYPE, 44)):
        p = f"/2026/W{week}/{name}.yobj"
        paths[p], ytypes[p], sizes[p] = "blake3://" + f"{week:064x}", ytype, size
    repo.put_book(BOOK, root_kuri=ROOT, paths=paths, ytypes=ytypes, sizes=sizes)
    resolver = Resolver(repo)
    authorizer = AuthorizingResolver(resolver, CapabilityMinter(KEY, clock=lambda: 1000.0),
                                     FakeMnembook({}), channel_of={BOOK: CHANNEL}.get)
    return TestClient(create_app(authorizer, resolver, trusted_principal_lane=True))


def test_list_entries_carry_ytype_and_size():
    body = _timeline_client().get(f"/books/{BOOK}/list", params={"folder": "/2026/W32"}).json()
    got = {e["path"]: (e["ytype"], e["size"]) for e in body["entries"]}
    assert got == {"/2026/W32/c.yobj": (POST_YTYPE, 33), "/2026/W32/n.yobj": (NOTE_YTYPE, 44)}


def test_list_filters_by_ytype_across_every_folder():
    body = _timeline_client().get(f"/books/{BOOK}/list", params={"ytype": POST_YTYPE}).json()
    # three posts, from three DIFFERENT week folders — and not the note that shares one of them
    assert [e["path"] for e in body["entries"]] == \
        ["/2026/W32/c.yobj", "/2026/W31/b.yobj", "/2026/W30/a.yobj"]
    assert body["ytype"] == POST_YTYPE


def test_list_by_ytype_is_newest_first_and_can_be_reversed():
    client = _timeline_client()
    desc = client.get(f"/books/{BOOK}/list", params={"ytype": POST_YTYPE, "order": "desc"}).json()
    assert [e["path"] for e in desc["entries"]][0] == "/2026/W32/c.yobj"
    asc = client.get(f"/books/{BOOK}/list", params={"ytype": POST_YTYPE, "order": "asc"}).json()
    assert [e["path"] for e in asc["entries"]] == list(reversed([e["path"] for e in desc["entries"]]))


def test_list_by_ytype_paginates():
    client = _timeline_client()
    r1 = client.get(f"/books/{BOOK}/list", params={"ytype": POST_YTYPE, "limit": 2}).json()
    assert [e["path"] for e in r1["entries"]] == ["/2026/W32/c.yobj", "/2026/W31/b.yobj"]
    r2 = client.get(f"/books/{BOOK}/list",
                    params={"ytype": POST_YTYPE, "limit": 2, "cursor": r1["next_cursor"]}).json()
    assert [e["path"] for e in r2["entries"]] == ["/2026/W30/a.yobj"]
    assert r2["next_cursor"] is None


def test_list_rejects_an_order_it_does_not_serve():
    client = _timeline_client()
    assert client.get(f"/books/{BOOK}/list", params={"order": "desc"}).status_code == 400
    assert client.get(f"/books/{BOOK}/list",
                      params={"ytype": POST_YTYPE, "order": "sideways"}).status_code == 400


def test_list_by_ytype_is_refused_to_an_unauthorized_reader():
    """The ytype filter rides the SAME gate as the folder listing — no second door."""
    client = _list_client({}, require_list_auth=True)
    assert client.get(f"/books/{BOOK}/list", params={"ytype": POST_YTYPE}).status_code == 403


# ---- POST /authorize-prefix : the route is REACHABLE, and it is gated ----------------------------------

def _r3_client(readers):
    """The R3 read lane over the HTTP app: a real chain verifier + a listener set, no trusted lane."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    def chain_verify(addr, msg, sig):
        try:
            Ed25519PublicKey.from_public_bytes(bytes.fromhex(addr)).verify(bytes.fromhex(sig), msg)
            return True
        except (InvalidSignature, ValueError):
            return False

    class MB:
        def is_listener(self, ch, a):
            return a in readers

    repo = InMemoryRepository()
    repo.put_book(BOOK, root_kuri=ROOT, paths={"/": ROOT, "/photos/a.jpg": KURI})
    authorizer = AuthorizingResolver(Resolver(repo), CapabilityMinter(KEY, clock=lambda: 1000.0), MB(),
                                     channel_of={BOOK: CHANNEL}.get, chain_verify=chain_verify,
                                     clock=lambda: 1000.0)
    return TestClient(create_app(authorizer, Resolver(repo)))


def _book_grant_body(priv, book, *, scope_over=None):
    from content import reqauth
    pub = priv.public_key().public_bytes_raw().hex()
    device = reqauth.new_device_key()
    deleg = reqauth.make_delegation(pub, reqauth.device_pub_hex(device), 1000 + 3600,
                                    chain_sign=lambda m: priv.sign(m).hex())
    tok = reqauth.sign_request(device, book, scope_over or reqauth.book_scope(book), 1000, "nonce-http")
    return {"token": vars(tok), "delegation": vars(deleg)}, pub


def test_authorize_prefix_route_mints_a_book_capability_for_a_reader():
    """REACHABILITY: the route is not merely declared — an HTTP POST reaches it and it mints.

    A declared-but-unreachable surface is a recurring failure here, so the gate for this feature is a
    live call, not a unit test of the authorizer alone."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    reader = Ed25519PrivateKey.generate()
    body, pub = _book_grant_body(reader, BOOK)
    r = _r3_client({pub}).post("/authorize-prefix", json=body)

    assert r.status_code == 200, r.text
    out = r.json()
    assert out["kuri"] == "*", out
    cap = CapabilityMinter(KEY, clock=lambda: 1000.0).verify(out["capability"], now=1030.0)
    assert cap is not None and cap.book_uuid == BOOK and cap.book_scoped
    assert cap.covers(KURI) and cap.covers("blake3://" + "ee" * 32)
    assert out.get("redirect_url") is None
    assert out["expires_at"] > 1000


def test_authorize_prefix_route_refuses_a_non_reader_with_403():
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    stranger = Ed25519PrivateKey.generate()
    body, _pub = _book_grant_body(stranger, BOOK)
    assert _r3_client({"5SomeoneElse"}).post("/authorize-prefix", json=body).status_code == 403


def test_authorize_prefix_route_refuses_a_token_signed_for_ANOTHER_SCOPE():
    """The substitution attack, over HTTP: a token whose scope is not this book's book_scope is refused."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    reader = Ed25519PrivateKey.generate()
    body, pub = _book_grant_body(reader, BOOK, scope_over=KURI)      # signed to read ONE object
    assert _r3_client({pub}).post("/authorize-prefix", json=body).status_code == 403

    # positive control: the same reader, correctly scoped, is admitted
    ok, pub2 = _book_grant_body(reader, BOOK)
    assert _r3_client({pub2}).post("/authorize-prefix", json=ok).status_code == 200


def test_authorize_prefix_route_takes_NO_kuris_field():
    """The request carries no object list by construction — an extra `kuris` must not become a channel for
    one. Pydantic ignores unknown fields, so this asserts the RESULT is unaffected rather than that the
    body is rejected."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    reader = Ed25519PrivateKey.generate()
    body, pub = _book_grant_body(reader, BOOK)
    client = _r3_client({pub})
    plain = client.post("/authorize-prefix", json=body).json()
    with_extra = client.post("/authorize-prefix", json={**body, "kuris": [KURI, "blake3://" + "ff" * 32]})
    assert with_extra.status_code == 200
    assert with_extra.json()["capability"] == plain["capability"], "a kuris field changed the grant"


# ==== /resolve: the path → kuri projection, gated EXACTLY as /list is ==============================

def _pk():
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    return Ed25519PrivateKey.generate()


def _addr(priv):
    return priv.public_key().public_bytes_raw().hex()


def test_resolve_answers_each_path_and_the_root_the_projection_holds():
    """A reader resolved a record's path by LOADING THE TREE and re-walked the whole book after every
    commit (26.1s, 113 calls on the residency book). The projection holds every path's kuri; this answers
    them in one call, None for a path it does not hold, with the root it answered at."""
    priv = _pk()
    client = _list_client({CHANNEL: {_addr(priv)}})
    r = client.post(f"/books/{BOOK}/resolve", json={"paths": ["/photos", "/nope", "/photos"]},
                    headers=_list_headers(priv))
    assert r.status_code == 200
    body = r.json()
    assert body["root_kuri"] == ROOT
    assert body["kuris"] == {"/photos": "blake3://" + "a1" * 32, "/nope": None}


def test_resolve_takes_EXACTLY_the_bound_and_refuses_one_more():
    """Both sides of the bound, so neither an off-by-one nor a bound that stopped firing passes."""
    from index.app import MAX_RESOLVE_PATHS
    client = _list_client({CHANNEL: set()})
    at = client.post(f"/books/{BOOK}/resolve", json={"paths": [f"/p{i}" for i in range(MAX_RESOLVE_PATHS)]})
    assert at.status_code == 200 and len(at.json()["kuris"]) == MAX_RESOLVE_PATHS
    over = client.post(f"/books/{BOOK}/resolve",
                       json={"paths": [f"/p{i}" for i in range(MAX_RESOLVE_PATHS + 1)]})
    assert over.status_code == 422


def test_resolve_bounds_the_RAW_body_not_what_survives_dedupe():
    """**THE #727 GATE.** The bound counted paths AFTER dedupe, so 200,000 copies of one path parsed and
    answered 200 — a body any caller with no credentials could send, since it is parsed before the gate."""
    from index.app import MAX_RESOLVE_PATHS
    client = _list_client({CHANNEL: set()})
    r = client.post(f"/books/{BOOK}/resolve", json={"paths": ["/photos"] * (MAX_RESOLVE_PATHS + 1)})
    assert r.status_code == 422


def test_resolve_refuses_a_path_longer_than_a_key_name_can_be():
    """A path is a Datastore key name; one over 1500 bytes is a 500 from Datastore. Refused at the model."""
    from index.app import MAX_RESOLVE_PATH_CHARS
    client = _list_client({CHANNEL: set()})
    assert client.post(f"/books/{BOOK}/resolve",
                       json={"paths": ["/" + "a" * MAX_RESOLVE_PATH_CHARS]}).status_code == 422
    assert client.post(f"/books/{BOOK}/resolve",
                       json={"paths": ["/" + "a" * (MAX_RESOLVE_PATH_CHARS - 1)]}).status_code == 200


def test_resolve_answers_each_distinct_path_ONCE_and_skips_empty_ones(monkeypatch):
    """One keyed read per DISTINCT path — a body of repeats must not cost a read per repeat — and an
    empty path is not a lookup at all."""
    looked: list = []
    real = Resolver.resolve
    monkeypatch.setattr(Resolver, "resolve", lambda self, b, p: looked.append(p) or real(self, b, p))
    client = _list_client({CHANNEL: set()})
    r = client.post(f"/books/{BOOK}/resolve", json={"paths": ["/photos", "", "/photos", "/nope"]})
    assert r.status_code == 200
    assert r.json()["kuris"] == {"/photos": "blake3://" + "a1" * 32, "/nope": None}
    assert looked == ["/photos", "/nope"], f"looked up {looked}"


@pytest.mark.parametrize("signed, metric", [(True, "resolve"), (False, "resolve_unsigned")])
def test_resolve_is_COUNTED_under_its_own_names(signed, metric):
    """The operator decides whether `INDEX_REQUIRE_LIST_AUTH` is safe to flip by reading the unsigned
    counters; a `/resolve` caller counted under another name would be cut off unseen."""
    from index.metrics import ENDPOINT_CLASSES
    assert metric in ENDPOINT_CLASSES
    seen: list = []
    import index.app as A
    priv = _pk()
    rec = type("R", (), {"record": lambda self, book, ep, ok: seen.append(ep)})()
    repo = InMemoryRepository()
    repo.put_book(BOOK, root_kuri=ROOT, paths={"/": ROOT, "/photos": "blake3://" + "a1" * 32})
    resolver = Resolver(repo)
    authorizer = AuthorizingResolver(resolver, CapabilityMinter(KEY, clock=lambda: 1000.0),
                                     FakeMnembook({CHANNEL: {_addr(priv)}}), channel_of={BOOK: CHANNEL}.get,
                                     chain_verify=_ed_chain_verify, clock=lambda: 1000.0)
    client = TestClient(A.create_app(authorizer, resolver, metrics=rec))
    client.post(f"/books/{BOOK}/resolve", json={"paths": ["/photos"]},
                headers=_list_headers(priv) if signed else {})
    assert seen == [metric], seen


@pytest.mark.parametrize("case", ["signed_listener", "signed_outsider", "malformed", "unsigned",
                                  "unsigned_required"])
def test_resolve_is_gated_EXACTLY_as_list_is(case):
    """**ONE GATE, NOT TWO.** `/resolve` answers the same question class as `/list` — what is at these
    paths — so it must refuse exactly whom `/list` refuses. Both call `_read_gate`; this pins that they
    agree on every auth case, so a gate edited for one and not the other fails here."""
    priv, outsider = _pk(), _pk()
    listeners = {CHANNEL: {_addr(priv)}}
    client = _list_client(listeners, require_list_auth=(case == "unsigned_required"))
    headers = {"signed_listener": _list_headers(priv), "signed_outsider": _list_headers(outsider),
               "malformed": {"X-Mnem-Token": "not json", "X-Mnem-Delegation": "{}"},
               "unsigned": {}, "unsigned_required": {}}[case]
    listed = client.get(f"/books/{BOOK}/list", params={"folder": "/"}, headers=headers).status_code
    resolved = client.post(f"/books/{BOOK}/resolve", json={"paths": ["/photos"]},
                           headers=headers).status_code
    assert resolved == listed, f"{case}: /list answered {listed} and /resolve {resolved}"
    expected = {"signed_listener": 200, "signed_outsider": 403, "malformed": 403, "unsigned": 200,
                "unsigned_required": 403}[case]
    assert resolved == expected


def test_resolve_on_a_MISDIRECTED_book_answers_421_like_list():
    """The routing pre-gate is part of the one read gate: a book this index does not serve is a 421 with
    the endpoints that do, on `/resolve` exactly as on `/list` — never a 200 with every path None, which
    a caller would read as "none of these records exist"."""
    client = _guarded_client()
    listed = client.get(f"/books/{MISDIRECTED_BOOK}/list", params={"folder": "/"})
    resolved = client.post(f"/books/{MISDIRECTED_BOOK}/resolve", json={"paths": ["/photos/a.jpg"]})
    assert listed.status_code == resolved.status_code == 421
    assert resolved.json() == EXPECTED_421_BODY
    served = client.post(f"/books/{BOOK}/resolve", json={"paths": ["/photos/a.jpg"]})
    assert served.status_code == 200 and served.json()["kuris"] == {"/photos/a.jpg": KURI}


@pytest.mark.parametrize("route", ["list", "resolve"])
def test_a_token_signed_for_ANOTHER_book_is_refused(route):
    """**A GAP IN THE SHARED GATE, found by mutating it** (removing `token.book != book_uuid` survived
    every test, for `/list` as much as `/resolve`). The attack is a replay: a principal who genuinely
    listens on book OTHER signs a token for OTHER and presents it to read BOOK, where they do not.
    `authorize_list` alone checks the token against the book IT names — so without the comparison, the
    signature verifies, the listener check passes on OTHER, and BOOK's paths are served."""
    import dataclasses
    import json

    from content import reqauth

    other, other_ch = "OTHER", 9
    priv = _pk()
    repo = InMemoryRepository()
    repo.put_book(BOOK, root_kuri=ROOT, paths={"/": ROOT, "/photos": "blake3://" + "a1" * 32})
    resolver = Resolver(repo)
    authorizer = AuthorizingResolver(resolver, CapabilityMinter(KEY, clock=lambda: 1000.0),
                                     FakeMnembook({other_ch: {_addr(priv)}}),     # listens on OTHER only
                                     channel_of={BOOK: CHANNEL, other: other_ch}.get,
                                     chain_verify=_ed_chain_verify, clock=lambda: 1000.0)
    client = TestClient(create_app(authorizer, resolver))
    device = reqauth.new_device_key()
    deleg = reqauth.make_delegation(_addr(priv), reqauth.device_pub_hex(device), 1000 + 3600,
                                    chain_sign=lambda m: priv.sign(m).hex())
    tok = reqauth.sign_request(device, other, ROOT, 1000, "nonce-replay")          # signed for OTHER
    headers = {"X-Mnem-Token": json.dumps(dataclasses.asdict(tok)),
               "X-Mnem-Delegation": json.dumps(dataclasses.asdict(deleg))}
    if route == "list":
        r = client.get(f"/books/{BOOK}/list", params={"folder": "/"}, headers=headers)
    else:
        r = client.post(f"/books/{BOOK}/resolve", json={"paths": ["/photos"]}, headers=headers)
    assert r.status_code == 403, f"a token for {other} read {BOOK} via /{route} ({r.status_code})"



def _r3_write_client(actants, listeners=(), metrics=None):
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    from fastapi.testclient import TestClient

    from index.app import create_app
    from index.authz import AuthorizingResolver
    from index.capability import CapabilityMinter
    from index.repository import InMemoryRepository
    from index.resolver import Resolver

    def chain_verify(addr, msg, sig):
        try:
            Ed25519PublicKey.from_public_bytes(bytes.fromhex(addr)).verify(bytes.fromhex(sig), msg)
            return True
        except (InvalidSignature, ValueError):
            return False

    class MB:
        def is_listener(self, ch, a):
            return a in listeners

        def channel_actants(self, ch):
            return list(actants)

    repo = InMemoryRepository()
    repo.put_book(BOOK, root_kuri=ROOT, paths={"/": ROOT, "/photos/a.jpg": KURI})
    authorizer = AuthorizingResolver(Resolver(repo), CapabilityMinter(KEY, clock=lambda: 1000.0), MB(),
                                     channel_of={BOOK: CHANNEL}.get, chain_verify=chain_verify,
                                     clock=lambda: 1000.0)
    return TestClient(create_app(authorizer, Resolver(repo), metrics=metrics))


def test_authorize_write_prefix_route_is_REACHABLE_and_mints_only_for_an_actant():
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from content import reqauth

    actant = Ed25519PrivateKey.generate()
    body, pub = _book_grant_body(actant, BOOK, scope_over=reqauth.book_write_scope(BOOK))
    r = _r3_write_client([pub]).post("/authorize-write-prefix", json=body)
    assert r.status_code == 200, r.text
    cap = CapabilityMinter(KEY, clock=lambda: 1000.0).verify(r.json()["capability"], now=1030.0)
    assert cap is not None and cap.allows_write and cap.book_scoped and r.json()["kuri"] == "*"

    listener_only = _r3_write_client([], listeners=(pub,))
    assert listener_only.post("/authorize-write-prefix", json=body).status_code == 403
    read_scoped, pub2 = _book_grant_body(actant, BOOK)
    assert _r3_write_client([pub2]).post("/authorize-write-prefix", json=read_scoped).status_code == 403



def test_authorize_write_prefix_is_COUNTED_as_a_write():
    """The custodian watches the write counters for who pushes into a book; a write grant counted as a
    read would hide exactly that (#735 gate)."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from content import reqauth

    actant = Ed25519PrivateKey.generate()
    body, pub = _book_grant_body(actant, BOOK, scope_over=reqauth.book_write_scope(BOOK))
    seen: list = []
    rec = type("R", (), {"record": lambda self, book, ep, ok: seen.append((ep, ok))})()
    assert _r3_write_client([pub], metrics=rec).post("/authorize-write-prefix", json=body).status_code == 200
    assert seen == [("write", True)], seen


@pytest.mark.parametrize("route", ["list", "resolve"])
def test_A_NAMED_EXCEPTION_STAYS_LISTED_UNSIGNED_AND_NO_OTHER_BOOK_DOES(route):
    """One caller that cannot sign yet must not keep every other book open. The exception is the whole uuid, and a
    signed request for the book is judged as always: a proven outsider is refused there too."""
    other, outsider = "00000000-0000-4000-8000-00000000000f", _pk()

    def ask(client, book=BOOK, headers=None):
        if route == "list":
            return client.get(f"/books/{book}/list", params={"folder": "/"}, headers=headers or {}).status_code
        return client.post(f"/books/{book}/resolve", json={"paths": ["/photos"]}, headers=headers or {}).status_code
    named = _list_client({CHANNEL: set()}, require_list_auth=True, open_list_books=frozenset({BOOK}))
    assert ask(named) == 200 and ask(named, other) == 403
    assert ask(named, headers=_list_headers(outsider)) == 403
    assert ask(_list_client({CHANNEL: set()}, require_list_auth=True, open_list_books=frozenset({other}))) == 403


def test_THE_EXCEPTIONS_ARE_WHOLE_UUIDS_OR_THE_INDEX_DOES_NOT_START():
    from index.runtime import open_list_books
    a, b = "19d75b83-9f48-483d-8f30-103f67465279", "eb9e117e-1e58-4d80-95a5-cc2e49f9ae7a"
    assert open_list_books("") == open_list_books(" , ") == frozenset()
    assert open_list_books(f" {a}, {b},") == {a, b}
    for bad in ("*", "all", a[:-1], a.upper(), a.replace("-", ""), f"{a};{b}", f"{a} {b}"):
        with pytest.raises(ValueError, match="INDEX_OPEN_LIST_BOOKS"):
            open_list_books(bad)


def test_A_REFUSED_UNSIGNED_CALL_IS_COUNTED_AS_ONE():
    """So an operator who closed an index can see who it still cuts off, apart from refused signed readers."""
    from index.metrics import MetricsRecorder
    rec = MetricsRecorder(channel_of={BOOK: CHANNEL}.get)
    client = _list_client({CHANNEL: set()}, require_list_auth=True, metrics=rec)
    client.get(f"/books/{BOOK}/list", params={"folder": "/"})
    client.get(f"/books/{BOOK}/list", params={"folder": "/"}, headers=_list_headers(_pk()))
    row = rec.snapshot()["channels"][str(CHANNEL)]
    assert row["list_unsigned"]["deny"] == 1 and row["list"]["deny"] == 1


def test_A_SIGNED_HEADER_WITH_A_WRONG_TYPE_IS_A_REFUSAL_FOR_ANY_BOOK():
    """Not a 500 for a book that exists and a 403 for one that does not."""
    import json
    good = _list_headers(_pk())
    for change in ({"ts": "abc"}, {"ts": None}, {"nonce": 5}, {"signature": []}, {"ts": True}):
        bad = {**good, "X-Mnem-Token": json.dumps({**json.loads(good["X-Mnem-Token"]), **change})}
        client = _list_client({CHANNEL: set()})
        assert client.get(f"/books/{BOOK}/list", params={"folder": "/"}, headers=bad).status_code == 403, change
    for field in ("address", "device_pub"):
        bad = {**good, "X-Mnem-Delegation": json.dumps({**json.loads(good["X-Mnem-Delegation"]), field: "\ud800"})}
        assert client.get(f"/books/{BOOK}/list", params={"folder": "/"}, headers=bad).status_code == 403, field
