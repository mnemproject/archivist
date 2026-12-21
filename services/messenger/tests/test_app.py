"""messenger.app — the HTTP surface end-to-end, with an in-memory book + fake verify/roster/anchor.

Proves the whole pipe: a signed send files a sealed message + receipts and anchors; the recipient sees it
in their inbox, reads + decrypts the thread, marks it read; replies thread; and the authz walls hold
(non-member, non-participant, new-recipient, unlanded-anchor)."""
import json

import pytest
from starlette.testclient import TestClient

from content import message as m
from content.archiver import Archiver
from content.crypto import generate_key
from content.keywrap import generate_recipient_keypair
from content.store import ContentStore, LocalDirBackend
from content.treebook import TreeBook

from messenger import auth
from messenger.app import create_app
from messenger.roster import OpenRoster

ALICE, BOB, CAROL, DAVE = "5Alice", "5Bob", "5Carol", "5Dave"
TS = "2026-07-06T10:00:00Z"
NOW = 1000.0


class FakeMnembook:
    def add_arikuri(self, kuri, channel_id, *, signer):
        pass

    def list_arikuris(self, channel_id):
        return []


def _sign(address, message):
    return f"sig::{address}::{message}"


def _verify(address, message, sig):
    return sig == _sign(address, message)


class Member:
    """A signing test client for one address."""

    def __init__(self, client, address):
        self.c, self.a = client, address

    def _headers(self, method, path, body):
        canonical = auth.canonical_request(method, path, str(int(NOW)), body)
        return {"X-Mnem-Address": self.a, "X-Mnem-Timestamp": str(int(NOW)),
                "X-Mnem-Signature": _sign(self.a, canonical)}

    def post(self, path, obj):
        body = json.dumps(obj).encode()
        return self.c.post(path, content=body, headers=self._headers("POST", path, body))

    def get(self, path):
        return self.c.get(path, headers=self._headers("GET", path, b""))


@pytest.fixture
def env(tmp_path):
    book = TreeBook(Archiver(ContentStore(LocalDirBackend(tmp_path)), FakeMnembook()), channel_id=7)
    key = generate_key()
    m.define_message_types(book, key=key, signer="operator")
    keys = {a: generate_recipient_keypair() for a in (ALICE, BOB, CAROL)}   # (priv, pub) per address

    def resolve_enc_key(addr):
        kp = keys.get(addr)
        return kp[1] if kp else None

    anchored = {"n": 0}

    def anchor(_committed_at):
        anchored["n"] += 1
        return True

    app = create_app(book, key=key, signer="operator", roster=OpenRoster(),
                     verify=_verify, resolve_enc_key=resolve_enc_key, anchor=anchor,
                     now=lambda: NOW)
    # OpenRoster allows anyone; the non-member test swaps in a bounded roster.
    return {"app": app, "book": book, "key": key, "keys": keys, "anchored": anchored,
            "client": TestClient(app), "resolve": resolve_enc_key}


def _seal(sender, to, keys, *, subject, nonce):
    """Client-side: derive the message uuid + seal the body to each recipient (what ops/messenger.py does)."""
    uid = m.message_uuid(sender, to, TS, subject, nonce)
    env = m.seal_message(b"hello there", {a: keys[a][1] for a in to}, context=m.message_context(uid))
    return uid, env


def _send_body(to, tid, env, *, subject, nonce, in_reply_to=None):
    b = {"to": to, "thread_id": tid, "created_at": TS, "subject": subject, "nonce": nonce,
         "sealed_body": env["sealed_body"], "wrapped_keys": env["wrapped_keys"]}
    if in_reply_to:
        b["in_reply_to"] = in_reply_to
    return b


def test_full_conversation_flow(env):
    keys = env["keys"]
    alice, bob = Member(env["client"], ALICE), Member(env["client"], BOB)

    tid = m.new_thread_id(ALICE, [BOB], "hi", nonce="n1")
    _uid, sealed = _seal(ALICE, [BOB], keys, subject="hi", nonce="n1")
    r = alice.post("/send", _send_body([BOB], tid, sealed, subject="hi", nonce="n1"))
    assert r.status_code == 201, r.text
    assert r.json()["seq"] == 1 and r.json()["thread_id"] == tid
    assert env["anchored"]["n"] == 1                                  # a send anchors once

    # Bob's inbox shows one unread thread
    inbox = bob.get("/inbox").json()
    assert len(inbox["threads"]) == 1
    assert inbox["threads"][0] == {"thread_id": tid, "subject": "hi", "head_seq": 1,
                                   "unread": 1, "updated_at": inbox["threads"][0]["updated_at"]}

    # Bob reads the thread and decrypts the body with his private key
    msgs = bob.get(f"/thread/{tid}").json()["messages"]
    assert len(msgs) == 1
    body = m.open_message(msgs[0]["sealed_body"], msgs[0]["wrapped_keys"][BOB], keys[BOB][0],
                          context=m.message_context(msgs[0]["uuid"]))
    assert body == b"hello there"

    # Bob marks it read → unread clears
    assert bob.post("/mark-read", {"thread_id": tid}).json()["unread"] == 0
    assert bob.get("/inbox").json()["threads"][0]["unread"] == 0

    # Bob replies in the thread → seq 2; Alice now has an unread
    _u2, sealed2 = _seal(BOB, [ALICE], keys, subject="hi", nonce="n2")
    r2 = bob.post("/send", _send_body([ALICE], tid, sealed2, subject="hi", nonce="n2"))
    assert r2.status_code == 201 and r2.json()["seq"] == 2
    ai = alice.get("/inbox").json()["threads"][0]
    assert ai["head_seq"] == 2 and ai["unread"] == 1


def test_send_is_idempotent_on_retry(env):
    keys = env["keys"]
    alice, bob = Member(env["client"], ALICE), Member(env["client"], BOB)
    tid = m.new_thread_id(ALICE, [BOB], "hi", nonce="n1")
    _uid, sealed = _seal(ALICE, [BOB], keys, subject="hi", nonce="n1")
    body = _send_body([BOB], tid, sealed, subject="hi", nonce="n1")
    first = alice.post("/send", body).json()
    again = alice.post("/send", body).json()
    assert first["uuid"] == again["uuid"] and first["seq"] == again["seq"] == 1   # same leaf, no duplicate
    assert len(bob.get(f"/thread/{tid}").json()["messages"]) == 1
    assert bob.get("/inbox").json()["threads"][0]["unread"] == 1                  # not double-counted


def test_non_member_cannot_send(env):
    # swap in a bounded roster that excludes DAVE
    from messenger.roster import ChannelMembersRoster
    ro = ChannelMembersRoster(7, lambda c: [ALICE, BOB], lambda c: [], ttl=0.0)
    app = create_app(env["book"], key=env["key"], signer="operator", roster=ro, verify=_verify,
                     resolve_enc_key=env["resolve"], anchor=lambda _t: True, now=lambda: NOW)
    dave = Member(TestClient(app), DAVE)
    keys = env["keys"]
    tid = m.new_thread_id(DAVE, [ALICE], "x", nonce="z")
    # Dave seals to Alice (he can read enc-keys), but he is not a member → 403
    uid = m.message_uuid(DAVE, [ALICE], TS, "x", nonce="z")
    sealed = m.seal_message(b"hi", {ALICE: keys[ALICE][1]}, context=m.message_context(uid))
    r = dave.post("/send", _send_body([ALICE], tid, sealed, subject="x", nonce="z"))
    assert r.status_code == 403


def test_non_participant_member_cannot_read_thread(env):
    keys = env["keys"]
    alice, carol = Member(env["client"], ALICE), Member(env["client"], CAROL)
    tid = m.new_thread_id(ALICE, [BOB], "hi", nonce="n1")
    _uid, sealed = _seal(ALICE, [BOB], keys, subject="hi", nonce="n1")
    alice.post("/send", _send_body([BOB], tid, sealed, subject="hi", nonce="n1"))
    assert carol.get(f"/thread/{tid}").status_code == 403        # Carol is a member but not in the thread


def test_reply_cannot_add_new_recipient(env):
    keys = env["keys"]
    alice, bob = Member(env["client"], ALICE), Member(env["client"], BOB)
    tid = m.new_thread_id(ALICE, [BOB], "hi", nonce="n1")
    _uid, sealed = _seal(ALICE, [BOB], keys, subject="hi", nonce="n1")
    alice.post("/send", _send_body([BOB], tid, sealed, subject="hi", nonce="n1"))
    # Bob tries to pull Carol into the thread — Carol is a member but not a pinned participant
    _u, sealed2 = _seal(BOB, [CAROL], keys, subject="hi", nonce="n2")
    r = bob.post("/send", _send_body([CAROL], tid, sealed2, subject="hi", nonce="n2"))
    assert r.status_code == 400


def test_unlanded_anchor_returns_503(env):
    app = create_app(env["book"], key=env["key"], signer="operator", roster=OpenRoster(), verify=_verify,
                     resolve_enc_key=env["resolve"], anchor=lambda _t: False, now=lambda: NOW)
    alice = Member(TestClient(app), ALICE)
    keys = env["keys"]
    tid = m.new_thread_id(ALICE, [BOB], "hi", nonce="n1")
    _uid, sealed = _seal(ALICE, [BOB], keys, subject="hi", nonce="n1")
    r = alice.post("/send", _send_body([BOB], tid, sealed, subject="hi", nonce="n1"))
    assert r.status_code == 503


def test_enc_key_lookup(env):
    alice = Member(env["client"], ALICE)
    got = alice.get(f"/enc-key/{BOB}").json()
    assert got["member"] is True and got["enc_key"] == env["keys"][BOB][1].hex()
    assert alice.get("/enc-key/5Unknown").json()["enc_key"] is None


# --- the webhook surface ----------------------------------------------------------------------------
# `/hooks` was mounted unconditionally and no assembly ever wired a deliverer, so nothing in this suite
# or any deployment had ever run a hook end to end. These two are that path, both ways.

def test_registered_hook_fires_for_the_recipient_when_a_deliverer_is_wired(env):
    delivered = []
    app = create_app(env["book"], key=env["key"], signer="operator", roster=OpenRoster(), verify=_verify,
                     resolve_enc_key=env["resolve"], anchor=lambda _t: True,
                     notify=lambda url, secret, payload: delivered.append((url, secret, payload)),
                     now=lambda: NOW)
    client = TestClient(app)
    alice, bob = Member(client, ALICE), Member(client, BOB)
    assert bob.post("/hooks", {"url": "https://bob.example/notice",
                               "secret": "s3cret"}).status_code == 201

    tid = m.new_thread_id(ALICE, [BOB], "hi", nonce="n1")
    _uid, sealed = _seal(ALICE, [BOB], env["keys"], subject="hi", nonce="n1")
    assert alice.post("/send", _send_body([BOB], tid, sealed,
                                          subject="hi", nonce="n1")).status_code == 201

    assert delivered == [("https://bob.example/notice", "s3cret", {"thread_id": tid, "seq": 1})]


def test_without_a_deliverer_there_is_no_registration_surface_to_mislead_anyone(env):
    """The complement, and the actual fix: an unmounted route says "not offered here" — which is true —
    where the old 201 promised notices the process had no way to send."""
    bob = Member(env["client"], BOB)                       # the fixture app wires no `notify`
    assert bob.post("/hooks", {"url": "https://bob.example/notice"}).status_code == 404


# ---- N3b: a post-quantum member is sealed v2 by its record, never v1 ----------------------------------------------

def _pq():
    import os

    from mnem_core.keywrap import ENC_KEY_SCHEME_HYBRID
    from mnem_core.pq_seed import ENC_DERIVATION_PQ_SEED, derive_pq_identity
    from mnem_core.recipient_keys import bundle_from_pq_seed
    seed = os.urandom(32)
    ident = derive_pq_identity(seed)
    return ({"enc_key": ident.x25519_public.hex(),
             "enc_keys": [{"scheme": ENC_KEY_SCHEME_HYBRID, "key": ident.public_bundle.hex(),
                           "derivation": ENC_DERIVATION_PQ_SEED}]}, bundle_from_pq_seed(seed))


def test_enc_key_answers_the_record_and_a_v2_send_files_its_schemes(tmp_path):
    import copy

    from content.keywrap import WRAP_SCHEME_V2
    from content.book_local_types import define_local_type
    book = TreeBook(Archiver(ContentStore(LocalDirBackend(tmp_path)), FakeMnembook()), channel_id=7)
    key = generate_key()
    old = copy.deepcopy(m.MESSAGE_LOCAL_TYPE)                    # a messages book registered at 1.0.0
    old["$version"] = "1.0.0"
    old["schema"]["properties"].pop("schemes")
    define_local_type(book, old, key=key, signer="operator")
    define_local_type(book, m.RECEIPT_LOCAL_TYPE, key=key, signer="operator")
    from content.book_local_types import TYPE_CURRENT, TYPE_STALE, local_type_state
    assert local_type_state(book, m.MESSAGE_LOCAL_TYPE, key=key) == TYPE_STALE
    m.define_message_types(book, key=key, signer="operator")    # upgraded in place on a cold start
    assert local_type_state(book, m.MESSAGE_LOCAL_TYPE, key=key) == TYPE_CURRENT          # M11: the 1.1.0 copy
    bob_rec, bob_bundle = _pq()
    app = create_app(book, key=key, signer="operator", roster=OpenRoster(), verify=_verify,
                     resolve_enc_key=lambda a: bytes.fromhex(bob_rec["enc_key"]) if a == BOB else None,
                     resolve_recipient=lambda a: bob_rec if a == BOB else None,
                     anchor=lambda _t: True, now=lambda: NOW)
    alice, bob = Member(TestClient(app), ALICE), Member(TestClient(app), BOB)
    answer = alice.get(f"/enc-key/{BOB}").json()
    assert answer["enc_keys"] == bob_rec["enc_keys"] and answer["enc_key"] == bob_rec["enc_key"]

    tid = m.new_thread_id(ALICE, [BOB], "hi", nonce="n1")
    uid = m.message_uuid(ALICE, [BOB], TS, "hi", "n1")
    sealed = m.seal_message(b"post-quantum hello", {BOB: {"enc_key": answer["enc_key"], "enc_keys": answer["enc_keys"]}},
                            context=m.message_context(uid))
    assert sealed["schemes"] == {BOB: WRAP_SCHEME_V2}
    body = _send_body([BOB], tid, sealed, subject="hi", nonce="n1")
    body["schemes"] = sealed["schemes"]
    assert alice.post("/send", body).status_code == 201
    (rec,) = bob.get(f"/thread/{tid}").json()["messages"]
    assert rec["schemes"] == {BOB: WRAP_SCHEME_V2}
    assert m.open_message(rec["sealed_body"], rec["wrapped_keys"][BOB], bob_bundle,
                          context=m.message_context(rec["uuid"]), scheme=rec["schemes"][BOB]) == b"post-quantum hello"


def test_seal_message_never_seals_a_pq_member_v1(monkeypatch):
    from content.keydelivery import KeyDeliveryError
    from mnem_core import keywrap

    def boom(*a, **k):
        raise ImportError("no ML-KEM in this build")
    monkeypatch.setattr(keywrap, "seal_key_to_v2", boom)
    rec, _ = _pq()
    with pytest.raises(KeyDeliveryError):
        m.seal_message(b"x", {BOB: rec}, context=m.message_context("u"))


def _pq_app(tmp_path, recs):
    book = TreeBook(Archiver(ContentStore(LocalDirBackend(tmp_path)), FakeMnembook()), channel_id=7)
    key = generate_key()
    m.define_message_types(book, key=key, signer="operator")
    app = create_app(book, key=key, signer="operator", roster=OpenRoster(), verify=_verify,
                     resolve_enc_key=lambda a: bytes.fromhex(recs[a]["enc_key"]) if a in recs else None,
                     resolve_recipient=lambda a: recs.get(a),
                     anchor=lambda _t: True, now=lambda: NOW)
    return Member(TestClient(app), ALICE), Member(TestClient(app), BOB)


def test_send_refuses_a_v1_wrap_to_a_pq_member_and_files_nothing(tmp_path):
    from content import keywrap
    bob_rec, _ = _pq()
    alice, bob = _pq_app(tmp_path, {BOB: bob_rec})
    tid = m.new_thread_id(ALICE, [BOB], "hi", nonce="n1")
    uid = m.message_uuid(ALICE, [BOB], TS, "hi", "n1")
    v1 = m.seal_message(b"weak", {BOB: bytes.fromhex(bob_rec["enc_key"])}, context=m.message_context(uid))
    r = alice.post("/send", _send_body([BOB], tid, v1, subject="hi", nonce="n1"))
    assert r.status_code == 400 and "never sealed v1" in r.json()["detail"]
    body = _send_body([BOB], tid, v1, subject="hi", nonce="n1")
    body["schemes"] = {BOB: keywrap.WRAP_SCHEME_V2}                    # a label alone is never trusted
    assert alice.post("/send", body).status_code == 400
    assert bob.get(f"/thread/{tid}").status_code == 404                     # nothing was filed


def test_send_refuses_a_v1_self_wrap_of_a_pq_sender(tmp_path):
    alice_rec, _ = _pq()
    bob_priv, bob_pub = generate_recipient_keypair()
    alice, _bob = _pq_app(tmp_path, {ALICE: alice_rec, BOB: {"enc_key": bob_pub.hex(), "enc_keys": []}})
    tid = m.new_thread_id(ALICE, [BOB], "hi", nonce="n2")
    uid = m.message_uuid(ALICE, [BOB], TS, "hi", "n2")
    env = m.seal_message(b"x", {BOB: {"enc_key": bob_pub.hex(), "enc_keys": []},
                                ALICE: bytes.fromhex(alice_rec["enc_key"])}, context=m.message_context(uid))
    r = alice.post("/send", _send_body([BOB], tid, env, subject="hi", nonce="n2"))
    assert r.status_code == 400 and ALICE in r.json()["detail"]


def test_enc_key_always_answers_enc_keys_and_a_classical_member_gets_an_empty_list(tmp_path):
    _priv, pub = generate_recipient_keypair()
    alice, _bob = _pq_app(tmp_path, {BOB: {"enc_key": pub.hex()}})
    answer = alice.get(f"/enc-key/{BOB}").json()
    assert answer["enc_key"] == pub.hex() and answer["enc_keys"] == []
    assert alice.get("/enc-key/5Nobody").json()["enc_keys"] == []


def test_make_resolve_recipient_answers_the_principals_enc_keys(monkeypatch):
    from messenger import deploy
    bob_rec, _ = _pq()
    _priv, pub = generate_recipient_keypair()
    principals = {BOB: dict(bob_rec), CAROL: {"enc_key": pub.hex()}}
    monkeypatch.setattr(deploy._principal, "find_principal", lambda address, **kw: principals.get(address))
    resolve = deploy.make_resolve_recipient(principal_channel_of=lambda a: 1, read_principal=lambda c: None,
                                            verify=lambda a, msg, s: True)
    assert resolve(BOB) == {"enc_key": bob_rec["enc_key"], "enc_keys": bob_rec["enc_keys"]}
    assert resolve(CAROL) == {"enc_key": pub.hex(), "enc_keys": []}
    assert resolve(DAVE) is None


def test_send_refuses_a_wrap_for_an_address_the_message_is_not_for_and_never_looks_it_up(tmp_path):
    """Every wrap opens the one message key, so a stray (v1) wrap for anyone weakens the message; and the PQ check
    resolves only the sender and `to`, so a caller cannot make the server look up (or, by refusing, reveal the keys of)
    an arbitrary address."""
    bob_rec, _ = _pq()
    carol_rec, _ = _pq()
    asked = []
    book = TreeBook(Archiver(ContentStore(LocalDirBackend(tmp_path)), FakeMnembook()), channel_id=7)
    key = generate_key()
    m.define_message_types(book, key=key, signer="operator")
    recs = {BOB: bob_rec, "5Carol": carol_rec}
    app = create_app(book, key=key, signer="operator", roster=OpenRoster(), verify=_verify,
                     resolve_enc_key=lambda a: bytes.fromhex(recs[a]["enc_key"]) if a in recs else None,
                     resolve_recipient=lambda a: asked.append(a) or recs.get(a),
                     anchor=lambda _t: True, now=lambda: NOW)
    alice, bob = Member(TestClient(app), ALICE), Member(TestClient(app), BOB)
    tid = m.new_thread_id(ALICE, [BOB], "hi", nonce="n9")
    uid = m.message_uuid(ALICE, [BOB], TS, "hi", "n9")
    env = m.seal_message(b"hello", {BOB: {"enc_key": bob_rec["enc_key"], "enc_keys": bob_rec["enc_keys"]},
                                    "5Carol": bytes.fromhex(carol_rec["enc_key"])}, context=m.message_context(uid))
    r = alice.post("/send", _send_body([BOB], tid, env, subject="hi", nonce="n9"))
    assert r.status_code == 400 and "5Carol" in r.json()["detail"] and "not for" in r.json()["detail"]
    assert asked == []                                       # refused before anything was looked up
    assert bob.get(f"/thread/{tid}").status_code == 404      # nothing was filed

    ok = m.seal_message(b"hello", {BOB: {"enc_key": bob_rec["enc_key"], "enc_keys": bob_rec["enc_keys"]}},
                        context=m.message_context(uid))
    good = _send_body([BOB], tid, ok, subject="hi", nonce="n9")
    good["schemes"] = ok["schemes"]
    r2 = alice.post("/send", good)
    assert r2.status_code == 201, r2.json()
    assert set(asked) <= {ALICE, BOB} and "5Carol" not in asked


# ---- N3b review gate: the v2 LENGTH check and the `schemes` shape checks ------------------------------------------

def test_wrap_is_v2_needs_the_exact_v2_length_not_only_the_label_and_magic():
    """A wrap labelled v2 with the hybrid magic but one byte short or long is not a v2 wrap (`V2_MESSAGE_WRAP_LEN`)."""
    import base64
    import os

    from content.keywrap import WRAP_SCHEME_V2, seal_key_to_v2, wrap_scheme_of
    from mnem_core.pq_seed import derive_pq_identity
    v2 = seal_key_to_v2(os.urandom(32), derive_pq_identity(os.urandom(32)).public_bundle, context=b"ctx")
    assert len(v2) == m.V2_MESSAGE_WRAP_LEN

    def ok(blob):
        return m.wrap_is_v2({BOB: base64.b64encode(blob).decode()}, {BOB: WRAP_SCHEME_V2}, BOB)
    assert ok(v2) is True
    for bad in (v2[:-1], v2 + b"\0", v2[:-64], v2 + v2[:16]):
        assert wrap_scheme_of(bad) == WRAP_SCHEME_V2              # the magic is still there …
        assert ok(bad) is False                                   # … but the length is wrong


@pytest.mark.parametrize("change", ["truncated", "padded"])
def test_send_refuses_a_v2_labelled_wrap_of_the_wrong_length_and_files_nothing(tmp_path, change):
    import base64

    from content.keywrap import WRAP_SCHEME_V2, wrap_scheme_of
    bob_rec, _ = _pq()
    alice, bob = _pq_app(tmp_path, {BOB: bob_rec})
    tid = m.new_thread_id(ALICE, [BOB], "hi", nonce="nL")
    uid = m.message_uuid(ALICE, [BOB], TS, "hi", "nL")
    sealed = m.seal_message(b"pq", {BOB: bob_rec}, context=m.message_context(uid))
    assert sealed["schemes"] == {BOB: WRAP_SCHEME_V2}
    blob = base64.b64decode(sealed["wrapped_keys"][BOB])
    blob = blob[:-1] if change == "truncated" else blob + b"\0"
    assert wrap_scheme_of(blob) == WRAP_SCHEME_V2 and len(blob) != m.V2_MESSAGE_WRAP_LEN
    sealed["wrapped_keys"][BOB] = base64.b64encode(blob).decode()
    body = _send_body([BOB], tid, sealed, subject="hi", nonce="nL")
    body["schemes"] = sealed["schemes"]
    r = alice.post("/send", body)
    assert r.status_code == 400 and "never sealed v1" in r.json()["detail"]
    assert bob.get(f"/thread/{tid}").status_code == 404                     # nothing was filed


@pytest.mark.parametrize("schemes, why", [
    ({BOB: "x25519/v1", CAROL: "x25519/v1"}, "no wrapped key"),             # names an address with no wrap
    ([BOB], "must be an object"),                                          # not an object
    ("x25519/v1", "must be an object"),
    ({BOB: "rot13/v0"}, "unknown wrap scheme"),                            # an unknown scheme
])
def test_build_message_refuses_a_bad_schemes_map(schemes, why):
    with pytest.raises(ValueError, match=why):
        m.build_message(ALICE, [BOB], created_at=TS, sealed_body="c2VhbGVk", wrapped_keys={BOB: "d3JhcA=="},
                        thread_id="t", seq=1, schemes=schemes)
    # the same message with a well-formed map (or none) builds
    assert m.build_message(ALICE, [BOB], created_at=TS, sealed_body="c2VhbGVk", wrapped_keys={BOB: "d3JhcA=="},
                           thread_id="t", seq=1, schemes={BOB: "x25519/v1"})["schemes"] == {BOB: "x25519/v1"}


_BAD_SCHEMES = [{BOB: "x25519/v1", CAROL: "x25519/v1"}, [BOB], {BOB: "rot13/v0"}]


def _send_with_schemes(env, schemes):
    alice, bob = Member(TestClient(env["app"], raise_server_exceptions=False), ALICE), Member(env["client"], BOB)
    tid = m.new_thread_id(ALICE, [BOB], "hi", nonce="nS")
    _uid, sealed = _seal(ALICE, [BOB], env["keys"], subject="hi", nonce="nS")
    body = _send_body([BOB], tid, sealed, subject="hi", nonce="nS")
    body["schemes"] = schemes
    return alice.post("/send", body), bob, tid


@pytest.mark.parametrize("schemes", _BAD_SCHEMES)
def test_send_refuses_a_bad_schemes_map_and_files_nothing(env, schemes):
    """Through /send: a classical recipient (so the PQ check does not decide) and a `schemes` map that
    `build_message` refuses — the send is refused, nothing is filed and nothing is anchored."""
    r, bob, tid = _send_with_schemes(env, schemes)
    assert r.status_code >= 400, (r.status_code, r.text)
    assert bob.get(f"/thread/{tid}").status_code == 404                     # nothing was filed
    assert env["anchored"]["n"] == 0


@pytest.mark.parametrize("schemes", _BAD_SCHEMES)
def test_send_answers_a_bad_schemes_map_with_400(env, schemes):
    r, _bob, _tid = _send_with_schemes(env, schemes)
    assert r.status_code == 400, (r.status_code, r.text)


@pytest.mark.parametrize("field, value", [
    ("schemes", ["x25519+ml-kem-1024/v2"]), ("schemes", "x25519+ml-kem-1024/v2"), ("schemes", 7),
    ("wrapped_keys", ["a"]), ("wrapped_keys", "a"), ("wrapped_keys", ["5Bob"]), ("to", "5Bob"), ("to", [["5Bob"]]),
    ("to", [7]), ("to", {"5Bob": "x"}),
])
def test_send_answers_a_malformed_body_with_400_for_a_pq_member_too(tmp_path, field, value):
    """The shape is checked before the PQ check resolves anyone: a non-object `schemes` used to crash wrap_is_v2."""
    bob_rec, _ = _pq()
    book = TreeBook(Archiver(ContentStore(LocalDirBackend(tmp_path)), FakeMnembook()), channel_id=7)
    key = generate_key()
    m.define_message_types(book, key=key, signer="operator")
    app = create_app(book, key=key, signer="operator", roster=OpenRoster(), verify=_verify,
                     resolve_enc_key=lambda a: bytes.fromhex(bob_rec["enc_key"]) if a == BOB else None,
                     resolve_recipient=lambda a: bob_rec if a == BOB else None,
                     anchor=lambda _t: True, now=lambda: NOW)
    alice, bob = Member(TestClient(app, raise_server_exceptions=False), ALICE), Member(TestClient(app), BOB)
    tid = m.new_thread_id(ALICE, [BOB], "hi", nonce="nM")
    uid = m.message_uuid(ALICE, [BOB], TS, "hi", "nM")
    sealed = m.seal_message(b"x", {BOB: {"enc_key": bob_rec["enc_key"], "enc_keys": bob_rec["enc_keys"]}},
                            context=m.message_context(uid))
    body = _send_body([BOB], tid, sealed, subject="hi", nonce="nM")
    body["schemes"] = sealed["schemes"]
    body[field] = value
    r = alice.post("/send", body)
    assert r.status_code == 400, (r.status_code, r.text)
    assert bob.get(f"/thread/{tid}").status_code == 404                     # nothing was filed


def test_send_refuses_a_wrap_that_is_not_a_string_and_files_nothing(env):
    """A non-string wrap would be filed and anchored for a classical recipient and then crash every read of the thread
    (open_message base64-decodes it): it is refused up front."""
    alice, bob = Member(TestClient(env["app"], raise_server_exceptions=False), ALICE), Member(env["client"], BOB)
    tid = m.new_thread_id(ALICE, [BOB], "hi", nonce="nW")
    _uid, sealed = _seal(ALICE, [BOB], env["keys"], subject="hi", nonce="nW")
    for bad in (123, {"x": 1}, ["a"], None):
        body = _send_body([BOB], tid, sealed, subject="hi", nonce="nW")
        body["wrapped_keys"] = {**sealed["wrapped_keys"], BOB: bad}
        r = alice.post("/send", body)
        assert r.status_code == 400, (bad, r.status_code, r.text)
    assert bob.get(f"/thread/{tid}").status_code == 404 and env["anchored"]["n"] == 0


def test_a_thread_id_with_a_slash_cannot_put_a_message_into_someone_elses_thread(env):
    """A thread is every file under its path prefix, so `<T>/x` filed Carol's message INTO Alice and Bob's thread T
    (she is refused a reply to T itself). A thread id must be a canonical UUID."""
    keys = env["keys"]
    alice, bob, carol = Member(env["client"], ALICE), Member(env["client"], BOB), Member(env["client"], CAROL)
    tid = m.new_thread_id(ALICE, [BOB], "hi", nonce="nT")
    _u, sealed = _seal(ALICE, [BOB], keys, subject="hi", nonce="nT")
    assert alice.post("/send", _send_body([BOB], tid, sealed, subject="hi", nonce="nT")).status_code == 201
    _u, c_sealed = _seal(CAROL, [ALICE], keys, subject="x", nonce="nC")
    assert carol.post("/send", _send_body([ALICE], tid, c_sealed, subject="x", nonce="nC")).status_code == 403
    for evil in (tid + "/x", tid + "/../" + tid, "../../receipts/5Bob/xx", "a/b", tid.upper(), "not-a-uuid"):
        r = carol.post("/send", _send_body([ALICE], evil, c_sealed, subject="x", nonce="nC"))
        assert r.status_code == 400, (evil, r.status_code, r.text)
    assert len(bob.get(f"/thread/{tid}").json()["messages"]) == 1                 # nothing leaked into T
    assert bob.get("/thread/not-a-uuid").status_code == 400
    assert bob.post("/mark-read", {"thread_id": tid + "/x"}).status_code == 400


@pytest.mark.parametrize("body", [None, [], 5, "s", True])
def test_send_and_mark_read_answer_a_body_that_is_not_an_object_with_400(env, body):
    alice = Member(TestClient(env["app"], raise_server_exceptions=False), ALICE)
    assert alice.post("/send", body).status_code == 400
    assert alice.post("/mark-read", body).status_code == 400


@pytest.mark.parametrize("field, value", [
    ("created_at", 5), ("created_at", ["2026-07-06T10:00:00Z"]), ("sealed_body", 5), ("sealed_body", {"a": 1}),
    ("subject", 5), ("subject", ["x"]), ("nonce", 5), ("in_reply_to", 5), ("in_reply_to", "x/y"),
])
def test_send_answers_a_field_of_the_wrong_type_with_400_and_files_nothing(env, field, value):
    alice, bob = Member(TestClient(env["app"], raise_server_exceptions=False), ALICE), Member(env["client"], BOB)
    tid = m.new_thread_id(ALICE, [BOB], "hi", nonce="nF")
    _u, sealed = _seal(ALICE, [BOB], env["keys"], subject="hi", nonce="nF")
    body = _send_body([BOB], tid, sealed, subject="hi", nonce="nF")
    body[field] = value
    r = alice.post("/send", body)
    assert r.status_code == 400, (field, value, r.status_code, r.text)
    assert bob.get(f"/thread/{tid}").status_code == 404 and env["anchored"]["n"] == 0


@pytest.mark.parametrize("seq", ["3", 1.5, True, [1]])
def test_mark_read_answers_a_seq_that_is_not_an_integer_with_400(env, seq):
    alice = Member(TestClient(env["app"], raise_server_exceptions=False), ALICE)
    tid = m.new_thread_id(ALICE, [BOB], "hi", nonce="nQ")
    assert alice.post("/mark-read", {"thread_id": tid, "seq": seq}).status_code == 400


@pytest.mark.parametrize("bad", ["5Bob/", "/5Bob", "x//y", "5Bob/x", "..", ".", "5Bob\\x", "5Bob\x00", "", "a" * 129,
                                 "../threads/ab/cd"])
def test_a_path_character_in_an_address_is_refused_and_one_bad_send_cannot_stop_the_next(env, bad):
    """`to`/`wrapped_keys`/`schemes` addresses become path segments (/receipts/<address>/…): '5Bob/' used to file the
    message and then crash the receipt write, leaving a bad leaf that made EVERY later send 500; '5Bob/x' filed a thread
    into Bob's inbox that he could not clear."""
    keys = env["keys"]
    carol = Member(TestClient(env["app"], raise_server_exceptions=False), CAROL)
    bob = Member(env["client"], BOB)
    tid = m.new_thread_id(CAROL, [BOB], "hi", nonce="nX")
    _u, sealed = _seal(CAROL, [BOB], keys, subject="hi", nonce="nX")
    for where in ("to", "wrapped_keys", "schemes"):
        body = _send_body([BOB], tid, sealed, subject="hi", nonce="nX")
        if where == "to":
            body["to"] = [bad]
            body["wrapped_keys"] = {bad: "x"}
        elif where == "wrapped_keys":
            body["wrapped_keys"] = {**sealed["wrapped_keys"], bad: "x"}
        else:
            body["schemes"] = {bad: "x25519/v1"}
        r = carol.post("/send", body)
        assert r.status_code == 400, (where, bad, r.status_code, r.text)
    assert bob.get("/inbox").json()["threads"] == [] and env["anchored"]["n"] == 0
    ok = _send_body([BOB], tid, sealed, subject="hi", nonce="nX")
    assert carol.post("/send", ok).status_code == 201                       # the next, normal send still works


@pytest.mark.parametrize("seq", [None, 0, 99])
def test_mark_read_accepts_a_null_or_out_of_range_seq_and_refuses_a_negative_one(env, seq):
    keys = env["keys"]
    alice, bob = Member(env["client"], ALICE), Member(TestClient(env["app"], raise_server_exceptions=False), BOB)
    tid = m.new_thread_id(ALICE, [BOB], "hi", nonce="nR")
    _u, sealed = _seal(ALICE, [BOB], keys, subject="hi", nonce="nR")
    assert alice.post("/send", _send_body([BOB], tid, sealed, subject="hi", nonce="nR")).status_code == 201
    assert bob.post("/mark-read", {"thread_id": tid, "seq": seq}).status_code == 200
    assert bob.post("/mark-read", {"thread_id": tid, "seq": -1}).status_code == 400
