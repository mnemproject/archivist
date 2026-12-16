"""Signed listings on the index's path routes (`/list`, `/recent`, `/row`, `/folders`, `/resolve`): the headers
`reqauth.list_request_headers` makes, and how `IndexReadClient` sends them — one delegation per session, a
per-request device token, and the unsigned call unchanged for a client that does not sign."""
from __future__ import annotations

import json

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from content import reqauth
from content.index_sync import IndexReadClient, IndexUnreachable

INDEX = "https://index.example"
BOOK = "11111111-2222-3333-4444-555555555555"


def _chain():
    """An ed25519 stand-in for the chain key (the address is its public key in hex), counting signatures."""
    priv = Ed25519PrivateKey.generate()
    calls = []

    def sign(m: bytes) -> str:
        calls.append(m)
        return priv.sign(m).hex()
    return priv.public_key().public_bytes_raw().hex(), sign, calls


def _verify(addr, msg, sig):
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(addr)).verify(bytes.fromhex(sig), msg)
        return True
    except (InvalidSignature, ValueError):
        return False


def test_the_headers_are_a_token_and_delegation_the_index_verifies():
    addr, sign, _ = _chain()
    h = reqauth.list_request_headers(addr, sign, BOOK, route="recent", now=1000, nonce="n1")
    tok = reqauth.RequestToken(**json.loads(h["X-Mnem-Token"]))
    deleg = reqauth.Delegation(**json.loads(h["X-Mnem-Delegation"]))
    assert tok.book == BOOK and tok.kuri == "list:recent" and tok.ts == 1000
    assert reqauth.authorize_read(tok, deleg, chain_verify=_verify, is_listener=lambda b, a: a == addr,
                                  now=1000) == addr


def test_a_listing_scope_is_never_any_other_kind():
    with pytest.raises(ValueError):
        reqauth.list_scope("authorize-request")
    for route in reqauth.LIST_ROUTES:
        s = reqauth.list_scope(route)
        assert not s.startswith((reqauth.BOOK_SCOPE, reqauth.BATCH_SCOPE, reqauth.BOOK_WRITE_SCOPE, "blake3:"))


def _client(addr, sign, *, status=200, body=None, signed_status=None, now=lambda: 1000):
    seen = []

    def get(url, headers=None):
        seen.append(("GET", url, headers))
        if headers is not None and signed_status is not None:
            return signed_status, {"detail": "not authorized"}
        return status, body if body is not None else {"entries": [], "next_cursor": None}

    def post(url, payload, headers=None):
        seen.append(("POST", url, headers, payload))
        if headers is not None and signed_status is not None:
            return signed_status, {"detail": "not authorized"}
        return status, body if body is not None else {"root_kuri": None, "kuris": {}}
    c = IndexReadClient(INDEX, get=get, post=post, requester=addr, chain_sign=sign, now=now)
    return c, seen


def test_every_listing_route_is_signed_and_the_chain_key_signs_once():
    addr, sign, calls = _chain()
    c, seen = _client(addr, sign, body={"entries": [], "next_cursor": None, "rows": [], "cursor": None,
                                        "folders": [], "row": None, "root_kuri": None, "kuris": {}})
    c.list_folder(BOOK, folder="/a/")
    c.recent(BOOK, prefix="/archive/")
    c.row(BOOK, "/archive/a.yobj")
    c.folders(BOOK, "/archive/")
    c.resolve(BOOK, ["/a"])
    kinds = [json.loads(s[2]["X-Mnem-Token"])["kuri"] for s in seen]
    assert kinds == ["list:list", "list:recent", "list:row", "list:folders", "list:resolve"]
    assert len({json.loads(s[2]["X-Mnem-Token"])["nonce"] for s in seen}) == 5     # a fresh token each
    assert len({s[2]["X-Mnem-Delegation"] for s in seen}) == 1                     # one delegation
    assert len(calls) == 1                                                         # one chain-key signature
    assert seen[-1][0] == "POST" and seen[-1][3] == {"paths": ["/a"]}


def test_an_unsigned_client_makes_the_call_it_always_made():
    seen = []
    c = IndexReadClient(INDEX, get=lambda url: (seen.append(url), (200, {"folders": ["x"]}))[1])
    assert c.folders(BOOK, "/archive/") == ["x"] and len(seen) == 1 and not c.signs


def test_a_refused_signature_or_a_403_is_asked_again_unsigned():
    addr, sign, _ = _chain()
    c, seen = _client(addr, sign, signed_status=403, body={"entries": [{"path": "/a"}], "next_cursor": None})
    assert c.list_folder(BOOK)["entries"] == [{"path": "/a"}]
    assert [s[2] is not None for s in seen] == [True, False]

    def refuse(_m):
        raise RuntimeError("not signed: refused in the extension")
    other, _sign, _ = _chain()                   # an address with no session delegation yet
    c, seen = _client(other, refuse, body={"entries": [], "next_cursor": None})
    c.list_folder(BOOK)
    assert [s[2] for s in seen] == [None]


def test_an_index_that_requires_signing_still_says_no_answer_when_both_are_refused():
    addr, sign, _ = _chain()
    c, _seen = _client(addr, sign, status=403, signed_status=403)
    with pytest.raises(IndexUnreachable):
        c.list_folder(BOOK)


def test_for_signer_shares_the_gateways_session_delegation():
    priv = Ed25519PrivateKey.generate()

    class Kp:                                      # a Keypair's two members; `sign` returns bytes
        ss58_address = priv.public_key().public_bytes_raw().hex()

        def sign(self, m):
            return priv.sign(m)
    c = IndexReadClient.for_signer(INDEX, Kp(), get=lambda url, headers=None: (200, {"folders": []}))
    assert c.signs and c._chain_sign is reqauth.signer_delegate(Kp())             # noqa: SLF001
    assert reqauth.delegate_ttl(Kp()) == 3600
