"""W2 — the master index's projection-write endpoint: an authenticated ACTANT pushes a book's path→kuri
projection so the master resolves it for remote readers. R3 write auth (actant-gated) + content-binding
(the signature is bound to the exact projection). Mirrors test_uploads' key/verify harness."""
import time

import pytest

from fastapi.testclient import TestClient

from content import reqauth
from content.index_sync import projection_kuri
from index.app import create_app

BOOK = "PJBK"
ROOT = "blake3://root"
PATHS = {"/": ROOT, "/a.txt": "blake3://a", "/sub/b.txt": "blake3://b"}


class RecordingRepo:
    def __init__(self):
        self.calls = []

    def put_book(self, book_uuid, *, root_kuri, paths, ytypes=None, sizes=None):
        self.calls.append((book_uuid, root_kuri, dict(paths)))
        self.facts = (dict(ytypes or {}), dict(sizes or {}))


def _chain_verify(address, message, signature):     # ed25519 stands in for the chain scheme (as in test_uploads)
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(address)).verify(bytes.fromhex(signature), message)
        return True
    except Exception:
        return False


def _client_and_keys(*, actant_addr=None):
    chain_key = reqauth.new_device_key()
    chain_addr = reqauth.device_pub_hex(chain_key)
    actant_addr = chain_addr if actant_addr is None else actant_addr
    device = reqauth.new_device_key()
    delegation = reqauth.make_delegation(chain_addr, reqauth.device_pub_hex(device),
                                         int(time.time()) + 3600, chain_sign=lambda m: chain_key.sign(m).hex())

    def authorize_projection(token, delegation):
        try:
            reqauth.authorize_write(token, delegation, chain_verify=_chain_verify,
                                    is_actant=lambda book, addr: addr == actant_addr, now=int(time.time()))
            return True
        except reqauth.AuthError:
            return False

    repo = RecordingRepo()
    app = create_app(authorizer=None, resolver=None, projection_writer=repo,
                     projection_authorizer=authorize_projection)
    return TestClient(app), device, delegation, repo


def _body(device, delegation, *, book=BOOK, root=ROOT, paths=None, kuri=None):
    paths = PATHS if paths is None else paths
    kuri = projection_kuri(root, paths) if kuri is None else kuri
    tok = reqauth.sign_request(device, book, kuri, int(time.time()), "n-1")
    return {"token": {"book": tok.book, "kuri": tok.kuri, "ts": tok.ts, "nonce": tok.nonce,
                      "signature": tok.signature},
            "delegation": {"address": delegation.address, "device_pub": delegation.device_pub,
                           "expiry": delegation.expiry, "signature": delegation.signature},
            "root_kuri": root, "paths": paths}


def test_actant_push_writes_the_projection():
    client, device, delegation, repo = _client_and_keys()
    r = client.post(f"/books/{BOOK}/projection", json=_body(device, delegation))
    assert r.status_code == 200
    assert r.json() == {"status": "written", "book_uuid": BOOK, "paths": len(PATHS)}
    assert repo.calls == [(BOOK, ROOT, PATHS)]


def test_non_actant_is_denied_and_writes_nothing():
    client, device, delegation, repo = _client_and_keys(actant_addr="someone-else")
    r = client.post(f"/books/{BOOK}/projection", json=_body(device, delegation))
    assert r.status_code == 403
    assert repo.calls == []                          # authorize runs before put_book


def test_content_binding_mismatch_is_denied():
    """A token whose kuri doesn't match the projection payload can't be replayed onto other paths."""
    client, device, delegation, repo = _client_and_keys()
    body = _body(device, delegation)
    body["paths"] = {**PATHS, "/injected.txt": "blake3://evil"}   # payload changed after signing
    r = client.post(f"/books/{BOOK}/projection", json=body)
    assert r.status_code == 403
    assert repo.calls == []


def test_wrong_book_in_path_is_denied():
    client, device, delegation, repo = _client_and_keys()
    body = _body(device, delegation, book=BOOK)      # token.book == BOOK, but posted to a different path
    r = client.post("/books/OTHER/projection", json=body)
    assert r.status_code == 403
    assert repo.calls == []


def test_remote_pusher_round_trips_into_the_endpoint():
    """End-to-end wiring: content.index_sync.RemoteIndexRepository (the custodian side) POSTs a projection
    that the index endpoint (the master side) accepts and writes — the two halves of W2 actually fit."""
    from content.index_sync import RemoteIndexRepository

    chain_key = reqauth.new_device_key()
    addr = reqauth.device_pub_hex(chain_key)

    def authorize_projection(token, delegation):
        try:
            reqauth.authorize_write(token, delegation, chain_verify=_chain_verify,
                                    is_actant=lambda book, a: a == addr, now=int(time.time()))
            return True
        except reqauth.AuthError:
            return False

    repo = RecordingRepo()
    client = TestClient(create_app(authorizer=None, resolver=None, projection_writer=repo,
                                   projection_authorizer=authorize_projection))

    def post(url, body):                              # bridge the pusher's HTTP to the TestClient
        r = client.post(url[len("http://idx"):], json=body)
        return r.status_code, (r.json() if r.content else {})

    pusher = RemoteIndexRepository(base_url="http://idx", address=addr,
                                   chain_sign=lambda m: chain_key.sign(m).hex(), post=post)
    pusher.put_book(BOOK, root_kuri=ROOT, paths=PATHS)   # raises IndexPushError on a non-2xx
    assert repo.calls == [(BOOK, ROOT, PATHS)]
    assert repo.facts == ({}, {})                        # a push that carries none writes none


def test_the_pusher_carries_the_facts_and_the_signature_covers_them():
    """The carried ytype/size ride INSIDE the content-binding digest: the master writes what was pushed,
    and a body whose ytypes were rewritten in flight no longer verifies."""
    from content.index_sync import RemoteIndexRepository

    chain_key = reqauth.new_device_key()
    addr = reqauth.device_pub_hex(chain_key)

    def authorize_projection(token, delegation):
        try:
            reqauth.authorize_write(token, delegation, chain_verify=_chain_verify,
                                    is_actant=lambda book, a: a == addr, now=int(time.time()))
            return True
        except reqauth.AuthError:
            return False

    repo = RecordingRepo()
    client = TestClient(create_app(authorizer=None, resolver=None, projection_writer=repo,
                                   projection_authorizer=authorize_projection))
    tampered = {}

    def post(url, body):
        tampered["body"] = body
        r = client.post(url[len("http://idx"):], json=body)
        return r.status_code, (r.json() if r.content else {})

    ytypes = {"/": "/ytypes/list/", "/a.txt": "/ytypes/post/", "/sub/b.txt": "/ytypes/note/"}
    sizes = {"/a.txt": 3, "/sub/b.txt": 4}
    pusher = RemoteIndexRepository(base_url="http://idx", address=addr,
                                   chain_sign=lambda m: chain_key.sign(m).hex(), post=post)
    pusher.put_book(BOOK, root_kuri=ROOT, paths=PATHS, ytypes=ytypes, sizes=sizes)
    assert repo.facts == (ytypes, sizes)

    body = dict(tampered["body"])                        # replay the SAME signed token, relabelled
    body["ytypes"] = {**ytypes, "/a.txt": "/ytypes/note/"}
    assert client.post(f"/books/{BOOK}/projection", json=body).status_code == 403


def test_a_push_with_row_facts_lands_them_on_the_master_and_they_are_signed():
    """IX1b gate round 1, finding 4: the W2 push usually reaches the master BEFORE the adopt task, which
    then answers `current` — so the push itself must carry the ancestry and the landed commit's stamp.
    They are inside the signed digest, and a malformed commit time is unknown, never a failed write."""
    import time as _t

    from index.repository import InMemoryRepository

    chain_key = reqauth.new_device_key()
    addr = reqauth.device_pub_hex(chain_key)
    device = reqauth.new_device_key()
    delegation = reqauth.make_delegation(addr, reqauth.device_pub_hex(device), int(_t.time()) + 3600,
                                         chain_sign=lambda m: chain_key.sign(m).hex())

    def authorize(token, deleg):
        try:
            reqauth.authorize_write(token, deleg, chain_verify=_chain_verify,
                                    is_actant=lambda b, a: a == addr, now=int(_t.time()))
            return True
        except reqauth.AuthError:
            return False

    repo = InMemoryRepository()
    client = TestClient(create_app(authorizer=None, resolver=None, projection_writer=repo,
                                   projection_authorizer=authorize))
    ancestry = {"/a.txt": ["/.ytypes/note/", "/ytypes/base/"]}
    commit = {"kuri": "blake3://c1", "committed_at": "2026-09-28T01:00:00Z"}
    ytypes = {"/a.txt": "/.ytypes/note/"}
    body = _body(device, delegation, kuri=projection_kuri(ROOT, PATHS, ytypes, None, ancestry, commit))
    body.update(ytypes=ytypes, ancestry=ancestry, commit=commit)
    assert client.post(f"/books/{BOOK}/projection", json=body).status_code == 200
    a = repo.path_facts(BOOK, "/a.txt")
    assert a["ytypes"] == ancestry["/a.txt"]
    assert (a["created_commit"], a["created_at"]) == ("blake3://c1", "2026-09-28T01:00:00Z")
    # the facts are signed: the same token over a body whose commit was rewritten is refused
    tampered = dict(body, commit={"kuri": "blake3://evil", "committed_at": "2026-09-28T01:00:00Z"})
    assert client.post(f"/books/{BOOK}/projection", json=tampered).status_code == 403
    # a signed-but-malformed time lands as unknown
    bad = {"kuri": "blake3://c2", "committed_at": "z" * 3000}
    body2 = _body(device, delegation, root="blake3://root2", paths={"/": "blake3://root2", "/n.txt": "blake3://n"},
                  kuri=projection_kuri("blake3://root2", {"/": "blake3://root2", "/n.txt": "blake3://n"},
                                       None, None, None, bad))
    body2["commit"] = bad
    assert client.post(f"/books/{BOOK}/projection", json=body2).status_code == 200
    assert repo.path_facts(BOOK, "/n.txt")["created_commit"] == "blake3://c2"
    assert repo.path_facts(BOOK, "/n.txt")["created_at"] is None


# ---- rolling deploys: pusher and index versions overlap ------------------------------------------------------

def _old_index_app(repo, authorize):
    """The projection route AS IT SHIPPED BEFORE IX1b, reproduced verbatim in behaviour: its request model
    has no `ancestry`/`commit` (pydantic drops unknown keys), and its digest covers root, paths, ytypes and
    sizes only. Any failed check is `403 {"detail": "not authorized"}`."""
    from typing import Dict, Optional

    from fastapi import FastAPI, HTTPException
    from pydantic import BaseModel

    from index.app import DelegationModel, TokenModel

    class OldRequest(BaseModel):
        token: TokenModel
        delegation: DelegationModel
        root_kuri: str
        paths: Dict[str, str]
        ytypes: Optional[Dict[str, str]] = None
        sizes: Optional[Dict[str, int]] = None

    app = FastAPI()

    @app.post("/books/{book_uuid}/projection")
    def put_projection(book_uuid: str, req: OldRequest) -> dict:
        token = reqauth.RequestToken(**req.token.model_dump())
        delegation = reqauth.Delegation(**req.delegation.model_dump())
        ok = (token.book == book_uuid
              and token.kuri == projection_kuri(req.root_kuri, req.paths, req.ytypes, req.sizes)
              and authorize(token, delegation))
        if not ok:
            raise HTTPException(status_code=403, detail="not authorized")
        repo.put_book(book_uuid, root_kuri=req.root_kuri, paths=req.paths, ytypes=req.ytypes, sizes=req.sizes)
        return {"status": "written", "book_uuid": book_uuid, "paths": len(req.paths)}
    return app


def _pusher_against(app, *, actant=True):
    from content.index_sync import RemoteIndexRepository

    chain_key = reqauth.new_device_key()
    addr = reqauth.device_pub_hex(chain_key)
    client = TestClient(app(lambda token, deleg: _authorize(token, deleg, addr if actant else "someone-else")))
    posts = []

    def post(url, body):
        posts.append(body)
        r = client.post(url[len("http://idx"):], json=body)
        return r.status_code, (r.json() if r.content else {})
    return RemoteIndexRepository(base_url="http://idx", address=addr,
                                 chain_sign=lambda m: chain_key.sign(m).hex(), post=post), posts


def _authorize(token, delegation, actant):
    try:
        reqauth.authorize_write(token, delegation, chain_verify=_chain_verify,
                                is_actant=lambda book, a: a == actant, now=int(time.time()))
        return True
    except reqauth.AuthError:
        return False


FACTS = {"ancestry": {"/a.txt": ["/.ytypes/note/", "/ytypes/base/"]},
         "commit": {"kuri": "blake3://c1", "committed_at": "2026-09-28T01:00:00Z"}}
YT = {"/a.txt": "/.ytypes/note/"}


def test_a_NEW_pusher_against_an_OLD_index_degrades_to_an_unstamped_push(caplog):
    repo = RecordingRepo()
    pusher, posts = _pusher_against(lambda auth: _old_index_app(repo, auth))
    with caplog.at_level("WARNING", logger="mnem.index_sync"):
        pusher.put_book(BOOK, root_kuri=ROOT, paths=PATHS, ytypes=YT, **FACTS)
    assert repo.calls == [(BOOK, ROOT, PATHS)] and repo.facts == (YT, {})     # landed, with ytype/size
    assert len(posts) == 2
    assert "ancestry" in posts[0] and "commit" in posts[0]
    assert "ancestry" not in posts[1] and "commit" not in posts[1]
    assert posts[0]["token"]["nonce"] != posts[1]["token"]["nonce"]          # its own signed request
    assert any("retrying without" in r.getMessage() for r in caplog.records)


def test_a_real_denial_still_fails_after_the_one_retry():
    from content.index_sync import IndexPushError

    repo = RecordingRepo()
    pusher, posts = _pusher_against(lambda auth: _old_index_app(repo, auth), actant=False)
    with pytest.raises(IndexPushError):
        pusher.put_book(BOOK, root_kuri=ROOT, paths=PATHS, ytypes=YT, **FACTS)
    assert len(posts) == 2 and repo.calls == []
    pusher2, posts2 = _pusher_against(lambda auth: _old_index_app(repo, auth), actant=False)
    with pytest.raises(IndexPushError):
        pusher2.put_book(BOOK, root_kuri=ROOT, paths=PATHS, ytypes=YT)            # no facts: no retry
    assert len(posts2) == 1


def test_a_NEW_pusher_against_a_NEW_index_lands_the_stamps_in_one_request():
    from index.repository import InMemoryRepository

    repo = InMemoryRepository()
    pusher, posts = _pusher_against(lambda auth: create_app(authorizer=None, resolver=None,
                                                            projection_writer=repo, projection_authorizer=auth))
    pusher.put_book(BOOK, root_kuri=ROOT, paths=PATHS, ytypes=YT, **FACTS)
    assert len(posts) == 1
    a = repo.path_facts(BOOK, "/a.txt")
    assert a["ytypes"] == FACTS["ancestry"]["/a.txt"] and a["created_commit"] == "blake3://c1"


def test_an_OLD_pusher_against_a_NEW_index_still_verifies():
    """A pusher that predates IX1b sends no facts; its digest is the pre-IX1b one, computed here
    independently of `projection_kuri`, and the new index accepts it (rows unstamped)."""
    from content.store import blake3_kuri
    from content.tree import canonical_json
    from index.repository import InMemoryRepository

    old_digest = blake3_kuri(canonical_json({"root_kuri": ROOT, "paths": PATHS, "ytypes": YT}).encode("utf-8"))
    assert projection_kuri(ROOT, PATHS, YT, None) == old_digest
    repo = InMemoryRepository()
    client, device, delegation, _ = _client_and_keys()
    client = TestClient(create_app(authorizer=None, resolver=None, projection_writer=repo,
                                   projection_authorizer=lambda t, d: True))
    body = _body(device, delegation, kuri=old_digest)
    body["ytypes"] = YT
    assert client.post(f"/books/{BOOK}/projection", json=body).status_code == 200
    a = repo.path_facts(BOOK, "/a.txt")
    assert a["kuri"] == PATHS["/a.txt"] and a["ytype"] == YT["/a.txt"] and a["created_commit"] is None


def test_a_NEW_index_s_transient_403_never_triggers_a_facts_less_push():
    """Gate round 2, finding 2: the degrade fired on ANY 403, so a new index briefly refusing (the actant
    check false right after an anchor) got a facts-less retry that it accepted — rows unstamped, ancestry
    downgraded, root set, and the adopt then answering `current`. The new route marks its refusals; a
    marked refusal raises with the facts intact, and the caller's own retry lands them."""
    from content.index_sync import IndexPushError
    from index.repository import InMemoryRepository

    repo = InMemoryRepository()
    calls = {"n": 0}

    def app(auth):
        def flaky(t, d):
            calls["n"] += 1
            return calls["n"] > 1 and auth(t, d)            # refused once, then accepted
        return create_app(authorizer=None, resolver=None, projection_writer=repo, projection_authorizer=flaky)
    pusher, posts = _pusher_against(app)
    with pytest.raises(IndexPushError):
        pusher.put_book(BOOK, root_kuri=ROOT, paths=PATHS, ytypes=YT, **FACTS)
    assert len(posts) == 1 and repo.root_kuri(BOOK) is None          # no facts-less push was made
    pusher.put_book(BOOK, root_kuri=ROOT, paths=PATHS, ytypes=YT, **FACTS)   # the caller retries
    assert len(posts) == 2 and all("commit" in p for p in posts)
    a = repo.path_facts(BOOK, "/a.txt")
    assert a["created_commit"] == "blake3://c1" and a["ytypes"] == FACTS["ancestry"]["/a.txt"]


def test_the_new_route_marks_its_refusal_and_the_old_one_does_not():
    from index.repository import InMemoryRepository

    client, device, delegation, _ = _client_and_keys(actant_addr="not-this-one")
    r = client.post(f"/books/{BOOK}/projection", json=_body(device, delegation))
    assert r.status_code == 403 and r.json() == {"detail": "not authorized", "row_facts": "supported"}
    old = TestClient(_old_index_app(InMemoryRepository(), lambda t, d: False))
    r = old.post(f"/books/{BOOK}/projection", json=_body(device, delegation))
    assert r.status_code == 403 and r.json() == {"detail": "not authorized"}
