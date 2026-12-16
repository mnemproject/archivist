"""bootstrap.correspondence_delivery.ResponseDeliverer — the custodian files a correspondence answer into
the OPERATOR's principal book so the operator can actually read it.

Over a REAL `content.Databook` (temp store + a chain fake): a verified principal → the answer is filed
PUBLIC at the date-sharded `/correspondence/<YYYY-MM>/<DD>/<uuid>.yobj`, `open_response_leaf` recovers the
SAME text, and — the F2 guarantee — the book-local type-def leaf rides the SAME anchor's commit
`documents` as the response leaf. Defers (files nothing, no new anchor) when the requester has no principal
channel, the principal isn't verified, the yObj isn't an answered message, or it carries no `created_at`.
"""
import json

from bootstrap.correspondence_delivery import ResponseDeliverer
from content.archiver import Archiver
from content.book_local_types import local_type_path
from content.correspondence import open_response_leaf, response_path
from content.databook import Databook
from content.keywrap import generate_recipient_keypair
from content.store import ContentStore, LocalDirBackend
from physical.requests import build_request, respond_to_request

OPERATOR = "5Operator"
PC = 10
AT = "2026-07-08T12:00:00Z"
NOW = "2026-07-08T00:00:00Z"
KEY = b"k" * 32


def _principal(enc_pub_hex, *, address=OPERATOR):
    return {"ytype": "/ytypes/principal/", "principal_id": "pid-op", "enc_key": enc_pub_hex,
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
    def __init__(self, store_dir, principal_channels):
        self.mnembook = _ChainedMnembook(principal_channels)
        self._archiver = Archiver(ContentStore(LocalDirBackend(str(store_dir))), self.mnembook)
        self.book = Databook(self._archiver, channel_id=PC, book_uuid="op-book", key=KEY)

    def seed_principal(self, principal_leaf):
        self.book._tree.file("/principals/self.yobj",
                             json.dumps(principal_leaf, sort_keys=True).encode(),
                             key=KEY, signer="s", ytype="/ytypes/principal/")
        self.book.anchor(signer="s", committed_at=NOW)

    def key_for(self, book_uuid):
        return KEY

    def conversation_book(self, book_uuid, channel_id, *, key=None):
        return self.book


def _answered_message(response="Filed your principal — you're clear to create_book.", status="closed"):
    m = build_request("message", "req-book", OPERATOR, created_at="2026-07-08",
                      params={"body": "when can I create a book?"})
    return respond_to_request(m, response, at=AT, status=status)


def _deliverer(tmp_path, principal_leaf, *, principal_channels=None):
    stack = _Stack(tmp_path, principal_channels if principal_channels is not None else {OPERATOR: PC})
    if principal_leaf is not None:
        stack.seed_principal(principal_leaf)
    return ResponseDeliverer(stack, signer="custodian-signer", verify=_verify), stack


def _latest_commit(stack):
    return json.loads(stack._archiver.store.get(stack.mnembook.head))


def test_delivers_to_a_verified_principal_and_operator_can_read_it(tmp_path):
    enc_priv, enc_pub = generate_recipient_keypair()
    answered = _answered_message()
    deliverer, stack = _deliverer(tmp_path, _principal(enc_pub.hex()))
    seed_head = stack.mnembook.head

    assert deliverer.try_deliver(answered) is True
    assert stack.mnembook.head != seed_head               # anchored a NEW commit

    path = response_path(answered["uuid"], answered["created_at"])
    assert path == f"/correspondence/2026-07/08/{answered['uuid']}.yobj"   # date-sharded on created_at
    got = open_response_leaf(json.loads(stack.book.read_public(path)), enc_priv)  # PUBLIC leaf, raw read
    assert got["response"] == answered["response"]
    assert got["status"] == "closed" and got["request_uuid"] == answered["uuid"]

    # F2: the book-local type-def leaf rides the SAME anchor's commit documents as the response leaf.
    docs = {d["path"] for d in _latest_commit(stack)["documents"]}
    assert local_type_path("correspondence_response") in docs and path in docs


def test_defers_when_requester_has_no_principal_channel(tmp_path):
    _, enc_pub = generate_recipient_keypair()
    deliverer, stack = _deliverer(tmp_path, _principal(enc_pub.hex()), principal_channels={})
    head = stack.mnembook.head
    assert deliverer.try_deliver(_answered_message()) is False
    assert stack.mnembook.head == head                    # nothing filed/anchored


def test_defers_when_principal_does_not_verify(tmp_path):
    _, enc_pub = generate_recipient_keypair()
    bad = _principal(enc_pub.hex())
    bad["proof"] = []                                     # no proof entries → verify_principal is False
    deliverer, stack = _deliverer(tmp_path, bad)
    head = stack.mnembook.head
    assert deliverer.try_deliver(_answered_message()) is False
    assert stack.mnembook.head == head


def test_defers_when_no_principal_leaf_in_book(tmp_path):
    deliverer, stack = _deliverer(tmp_path, None)         # empty principal book (never anchored)
    assert deliverer.try_deliver(_answered_message()) is False
    assert stack.mnembook.head is None


def test_ignores_a_yobj_that_is_not_an_answered_message(tmp_path):
    _, enc_pub = generate_recipient_keypair()
    deliverer, stack = _deliverer(tmp_path, _principal(enc_pub.hex()))
    head = stack.mnembook.head
    unanswered = build_request("message", "req-book", OPERATOR, created_at="2026-07-08",
                               params={"body": "hello"})   # no `response` yet
    assert deliverer.try_deliver(unanswered) is False
    assert stack.mnembook.head == head


def test_defers_when_answered_message_has_no_created_at(tmp_path):
    # created_at is the shard key — without it there's no leaf path, so defer rather than file at a bad path
    _, enc_pub = generate_recipient_keypair()
    deliverer, stack = _deliverer(tmp_path, _principal(enc_pub.hex()))
    head = stack.mnembook.head
    answered = _answered_message()
    answered.pop("created_at", None)
    assert deliverer.try_deliver(answered) is False
    assert stack.mnembook.head == head


def test_defers_when_created_at_is_too_short_to_shard(tmp_path):
    # a truthy but < YYYY-MM-DD created_at would slice to an empty day segment (/2026-07//uuid.yobj) — defer
    _, enc_pub = generate_recipient_keypair()
    deliverer, stack = _deliverer(tmp_path, _principal(enc_pub.hex()))
    head = stack.mnembook.head
    answered = _answered_message()
    answered["created_at"] = "2026-07"                     # 7 chars, truthy, but no day
    assert deliverer.try_deliver(answered) is False
    assert stack.mnembook.head == head
