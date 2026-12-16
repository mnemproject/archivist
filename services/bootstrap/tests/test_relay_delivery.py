"""bootstrap.correspondence_delivery.RelayDeliverer — the custodian ROUTES a pending request into the TARGET
operator's principal book so the role-holder can read + answer it (the outbound mirror of ResponseDeliverer).

Over a REAL `content.Databook` (temp store + a chain fake): a verified target → the request is filed PUBLIC
at the date-sharded `/relay/<YYYY-MM>/<DD>/<uuid>.yobj`, `open_relay_leaf` recovers the SAME
subject/body/requester/origin_book, and — the F2 guarantee — the book-local type-def leaf rides the SAME
anchor's commit `documents` as the relay leaf. Defers (files nothing, no new anchor) when the target has no
principal channel, key_for raises, the principal isn't verified/absent, the request has no created_at, or
the target address is empty.
"""
import json

from bootstrap.correspondence_delivery import RelayDeliverer
from content.archiver import Archiver
from content.book_local_types import local_type_path
from content.correspondence import open_relay_leaf, relay_path
from content.databook import Databook
from content.keywrap import generate_recipient_keypair
from content.store import ContentStore, LocalDirBackend
from physical.requests import build_request

TARGET = "5Target"
PC = 11
ORIGIN_BOOK = "req-book-uuid"
REQUESTER = "5Requester"
NOW = "2026-07-08T00:00:00Z"
KEY = b"k" * 32


def _principal(enc_pub_hex, *, address=TARGET):
    return {"ytype": "/ytypes/principal/", "principal_id": "pid-tg", "enc_key": enc_pub_hex,
            "proof": [{"signed_by": address, "signature": f"sig-{address}"}]}


def _verify(addr, msg, sig):
    return sig == f"sig-{addr}"


class _ChainedMnembook:
    def __init__(self, principal_channels):
        self._pc = principal_channels
        self.arikuris = {}
        self.root = None
        self.head = None
        self.size = 0
        self.locked = None

    def add_arikuri(self, kuri, channel_id, *, signer, idempotent=False):
        if idempotent and kuri in self.arikuris.get(channel_id, []):
            return
        self.arikuris.setdefault(channel_id, []).append(kuri)

    def list_arikuris(self, channel_id):
        return list(self.arikuris.get(channel_id, []))

    def has_arikuri(self, kuri, channel_id):
        return kuri in self.arikuris.get(channel_id, [])

    def channel_custodian_metadata(self, channel_id):
        return self.root

    def channel_commit_head(self, channel_id):
        return self.head

    def channel_commit_size(self, channel_id):
        return self.size

    def request_commit_lock(self, channel_id, *, signer):
        assert self.locked is None
        self.locked = signer

    def release_commit_lock(self, channel_id, *, signer):
        self.locked = None

    def update_custodian_metadata(self, channel_id, *, from_kuri, to_kuri, commit_kuri,
                                  commit_receipt=None, commit_size=0, release_lock=False, signer=None):
        assert from_kuri == (self.root or ""), "stale CAS base"
        self.root, self.head, self.size = to_kuri, commit_kuri, commit_size
        if release_lock:
            self.locked = None

    def principal_channel_of(self, addr):
        return self._pc.get(addr)

    def genesis_hash(self):
        return "0xgenesis"


class _Stack:
    def __init__(self, store_dir, principal_channels, *, key_raises=False):
        self.mnembook = _ChainedMnembook(principal_channels)
        self._archiver = Archiver(ContentStore(LocalDirBackend(str(store_dir))), self.mnembook)
        self.book = Databook(self._archiver, channel_id=PC, book_uuid="tg-book", key=KEY)
        self._key_raises = key_raises

    def seed_principal(self, principal_leaf):
        self.book._tree.file("/principals/self.yobj",
                             json.dumps(principal_leaf, sort_keys=True).encode(),
                             key=KEY, signer="s", ytype="/ytypes/principal/")
        self.book.anchor(signer="s", committed_at=NOW)

    def key_for(self, book_uuid):
        if self._key_raises:
            raise KeyError(book_uuid)
        return KEY

    def conversation_book(self, book_uuid, channel_id, *, key=None):
        return self.book


def _pending_request(kind="message", *, created_at="2026-07-08", params=None):
    return build_request(kind, ORIGIN_BOOK, REQUESTER, created_at=created_at,
                         params=params if params is not None
                         else {"subject": "deploy the loops worker", "body": "please ship revision 42"})


def _deliverer(tmp_path, principal_leaf, *, principal_channels=None, key_raises=False):
    stack = _Stack(tmp_path, principal_channels if principal_channels is not None else {TARGET: PC},
                   key_raises=key_raises)
    if principal_leaf is not None:
        stack.seed_principal(principal_leaf)
    d = RelayDeliverer(stack, signer="custodian-signer", verify=_verify, origin_book=ORIGIN_BOOK)
    return d, stack


def _latest_commit(stack):
    return json.loads(stack._archiver.store.get(stack.mnembook.head))


def test_relays_to_a_verified_target_and_they_can_read_it(tmp_path):
    enc_priv, enc_pub = generate_recipient_keypair()
    request = _pending_request()
    deliverer, stack = _deliverer(tmp_path, _principal(enc_pub.hex()))
    seed_head = stack.mnembook.head

    assert deliverer.try_deliver(request, TARGET) is True
    assert stack.mnembook.head != seed_head               # anchored a NEW commit

    path = relay_path(request["uuid"], request["created_at"])
    assert path == f"/relay/2026-07/08/{request['uuid']}.yobj"   # date-sharded on created_at
    got = open_relay_leaf(json.loads(stack.book.read_public(path)), enc_priv)  # PUBLIC leaf, raw read
    assert got["subject"] == "deploy the loops worker"
    assert got["body"] == "please ship revision 42"
    assert got["requester"] == REQUESTER and got["uuid"] == request["uuid"]
    assert got["origin_book"] == ORIGIN_BOOK              # they know WHERE to answer

    # F2: the book-local type-def leaf rides the SAME anchor's commit documents as the relay leaf.
    docs = {d["path"] for d in _latest_commit(stack)["documents"]}
    assert local_type_path("correspondence_relay") in docs and path in docs


def test_relays_a_typed_kind_without_subject_or_body(tmp_path):
    # a relayed pull_request has no message subject/body — relay_payload handles them as None, still delivers
    enc_priv, enc_pub = generate_recipient_keypair()
    request = _pending_request(kind="pull_request", params={"branch": "feat/x", "head": "abc123"})
    deliverer, stack = _deliverer(tmp_path, _principal(enc_pub.hex()))

    assert deliverer.try_deliver(request, TARGET) is True
    path = relay_path(request["uuid"], request["created_at"])
    got = open_relay_leaf(json.loads(stack.book.read_public(path)), enc_priv)
    assert got["subject"] is None and got["body"] is None
    assert got["kind"] == "pull_request"
    assert got["params"]["branch"] == "feat/x"


def test_defers_when_target_has_no_principal_channel(tmp_path):
    _, enc_pub = generate_recipient_keypair()
    deliverer, stack = _deliverer(tmp_path, _principal(enc_pub.hex()), principal_channels={})
    head = stack.mnembook.head
    assert deliverer.try_deliver(_pending_request(), TARGET) is False
    assert stack.mnembook.head == head


def test_defers_when_key_for_raises(tmp_path):
    _, enc_pub = generate_recipient_keypair()
    # seed with a working key, then flip key_raises so the delivery's key_for fails
    stack = _Stack(tmp_path, {TARGET: PC})
    stack.seed_principal(_principal(enc_pub.hex()))
    head = stack.mnembook.head
    stack._key_raises = True
    deliverer = RelayDeliverer(stack, signer="custodian-signer", verify=_verify, origin_book=ORIGIN_BOOK)
    assert deliverer.try_deliver(_pending_request(), TARGET) is False
    assert stack.mnembook.head == head


def test_defers_when_principal_does_not_verify(tmp_path):
    _, enc_pub = generate_recipient_keypair()
    bad = _principal(enc_pub.hex())
    bad["proof"] = []                                     # no proof entries → verify_principal is False
    deliverer, stack = _deliverer(tmp_path, bad)
    head = stack.mnembook.head
    assert deliverer.try_deliver(_pending_request(), TARGET) is False
    assert stack.mnembook.head == head


def test_defers_when_no_principal_leaf_in_book(tmp_path):
    deliverer, stack = _deliverer(tmp_path, None)         # empty principal book (never anchored)
    assert deliverer.try_deliver(_pending_request(), TARGET) is False
    assert stack.mnembook.head is None


def test_defers_when_request_has_no_created_at(tmp_path):
    _, enc_pub = generate_recipient_keypair()
    deliverer, stack = _deliverer(tmp_path, _principal(enc_pub.hex()))
    head = stack.mnembook.head
    request = _pending_request()
    request.pop("created_at", None)
    assert deliverer.try_deliver(request, TARGET) is False
    assert stack.mnembook.head == head


def test_defers_when_target_address_is_empty(tmp_path):
    _, enc_pub = generate_recipient_keypair()
    deliverer, stack = _deliverer(tmp_path, _principal(enc_pub.hex()))
    head = stack.mnembook.head
    assert deliverer.try_deliver(_pending_request(), "") is False
    assert stack.mnembook.head == head
