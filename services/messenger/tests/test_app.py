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
