"""content.message — the messenger service's book-type layer (message + receipt yTypes).

Covers the ids/shard derivations, the reused E2E envelope under a message-scoped AAD (round-trip, opacity,
domain separation from mail), the build walls (deliverability, seq, participant), and a book-backed
roundtrip: define types → file message + receipts → read back + validate → re-file a receipt (mark-read)
supersedes in place."""
import base64

import pytest

from content import mail, message as m
from content.archiver import Archiver
from content.book_local_types import define_local_type
from content.crypto import generate_key
from content.inspect import read_record
from content.keywrap import generate_recipient_keypair
from content.store import ContentStore, LocalDirBackend
from content.treebook import TreeBook

ALICE = "5Alice"
BOB = "5Bob"
CAROL = "5Carol"
TS = "2026-07-06T10:00:00Z"


class FakeMnembook:
    def __init__(self):
        self.filed = []

    def add_arikuri(self, kuri, channel_id, *, signer):
        self.filed.append((kuri, channel_id, signer))

    def list_arikuris(self, channel_id):
        return sorted(k for k, c, _ in self.filed if c == channel_id)


def _book(tmp_path, channel_id=7):
    return TreeBook(Archiver(ContentStore(LocalDirBackend(tmp_path)), FakeMnembook()), channel_id=channel_id)


# ---- ids + shard paths ----

def test_ids_are_deterministic_in_wire_fields():
    a = m.message_uuid(ALICE, [BOB], TS, "hi", nonce="n1")
    assert a == m.message_uuid(ALICE, [BOB], TS, "hi", nonce="n1")           # stable
    assert a != m.message_uuid(ALICE, [BOB], TS, "hi", nonce="n2")           # nonce distinguishes
    assert m.new_thread_id(ALICE, [BOB], "hi", nonce="n") == m.new_thread_id(ALICE, [BOB], "hi", nonce="n")
    # recipient order does not change the id
    assert m.message_uuid(ALICE, [BOB, CAROL], TS, nonce="n") == m.message_uuid(ALICE, [CAROL, BOB], TS, nonce="n")


def test_shard_paths():
    tid = m.new_thread_id(ALICE, [BOB], "hi", nonce="n")
    uid = m.message_uuid(ALICE, [BOB], TS, "hi", nonce="n")
    assert m.message_shard_path(tid, 1, uid) == f"/threads/{tid[:2]}/{tid}/0001-{uid}.yobj"
    assert m.message_shard_path(tid, 42, uid).endswith("/0042-" + uid + ".yobj")
    assert m.thread_prefix(tid) == f"/threads/{tid[:2]}/{tid}/"
    assert m.receipt_shard_path(BOB, tid) == f"/receipts/{BOB}/{tid[:2]}/{tid}.yobj"
    assert m.inbox_prefix(BOB) == f"/receipts/{BOB}/"


# ---- E2E envelope (reused from mail, under a message-scoped AAD) ----

def test_e2e_roundtrip_and_opacity():
    b_priv, b_pub = generate_recipient_keypair()
    uid = m.message_uuid(ALICE, [BOB], TS, "hi", nonce="n")
    ctx = m.message_context(uid)
    env = m.seal_message(b"the body", {BOB: b_pub}, context=ctx)
    assert base64.b64decode(env["sealed_body"]) != b"the body"               # ciphertext, not plaintext
    assert m.open_message(env["sealed_body"], env["wrapped_keys"][BOB], b_priv, context=ctx) == b"the body"


def test_wrong_recipient_cannot_open():
    b_priv, b_pub = generate_recipient_keypair()
    c_priv, _c_pub = generate_recipient_keypair()
    uid = m.message_uuid(ALICE, [BOB], TS, nonce="n")
    ctx = m.message_context(uid)
    env = m.seal_message(b"secret", {BOB: b_pub}, context=ctx)
    with pytest.raises(Exception):                                            # not Bob's key
        m.open_message(env["sealed_body"], env["wrapped_keys"][BOB], c_priv, context=ctx)


def test_message_aad_is_domain_separated_from_mail():
    # a key wrapped under the mail AAD must not open under the message AAD (same uuid) — no cross-type reuse
    b_priv, b_pub = generate_recipient_keypair()
    uid = "same-uuid"
    mail_env = mail.seal_mail(b"x", {BOB: b_pub}, context=mail.mail_context(uid))
    with pytest.raises(Exception):
        m.open_message(mail_env["sealed_body"], mail_env["wrapped_keys"][BOB], b_priv,
                       context=m.message_context(uid))


# ---- build walls ----

def test_build_message_deliverability_and_seq_walls():
    with pytest.raises(ValueError):                                          # missing wrapped key for CAROL
        m.build_message(ALICE, [BOB, CAROL], created_at=TS, sealed_body="x",
                        wrapped_keys={BOB: "k"}, thread_id="t", seq=1)
    with pytest.raises(ValueError):                                          # seq < 1
        m.build_message(ALICE, [BOB], created_at=TS, sealed_body="x",
                        wrapped_keys={BOB: "k"}, thread_id="t", seq=0)
    y = m.build_message(ALICE, [BOB], created_at=TS, sealed_body="x", wrapped_keys={BOB: "k"},
                        thread_id="t", seq=1, subject="hi", in_reply_to="parent")
    assert "status" not in y                                                 # messages are immutable — no read-state
    assert y["seq"] == 1 and y["thread_id"] == "t" and y["in_reply_to"] == "parent"


def test_build_receipt_participant_and_clamp():
    with pytest.raises(ValueError):                                          # recipient not a participant
        m.build_receipt(CAROL, "t", participants=[ALICE, BOB], head_seq=1, last_seq_seen=0, updated_at=TS)
    r = m.build_receipt(BOB, "t", participants=[ALICE, BOB], head_seq=3, last_seq_seen=9, updated_at=TS)
    assert r["last_seq_seen"] == 3                                           # clamped to head_seq
    assert m.unread(r) == 0
    assert m.unread(m.build_receipt(BOB, "t", participants=[ALICE, BOB], head_seq=5, last_seq_seen=2,
                                    updated_at=TS)) == 3


# ---- book-backed roundtrip ----

def test_file_message_and_receipt_roundtrip_then_mark_read(tmp_path):
    b = _book(tmp_path)
    key = generate_key()
    m.define_message_types(b, key=key, signer="operator")

    b_priv, b_pub = generate_recipient_keypair()
    tid = m.new_thread_id(ALICE, [BOB], "hi", nonce="n")
    uid = m.message_uuid(ALICE, [BOB], TS, "hi", nonce="n")
    env = m.seal_message(b"hello Bob", {BOB: b_pub}, context=m.message_context(uid))
    msg = m.build_message(ALICE, [BOB], created_at=TS, sealed_body=env["sealed_body"],
                          wrapped_keys=env["wrapped_keys"], thread_id=tid, seq=1, subject="hi", nonce="n")
    out = m.file_message(b, msg, key=key, signer="operator")
    assert out["path"] == m.message_shard_path(tid, 1, uid)

    # read the message back, decrypt as Bob
    got = read_record(b, out["path"], key=key)
    assert got["uuid"] == uid and got["thread_id"] == tid
    assert m.open_message(got["sealed_body"], got["wrapped_keys"][BOB], b_priv,
                          context=m.message_context(got["uuid"])) == b"hello Bob"

    # file Bob's receipt (unread), then mark-read supersedes the same leaf
    r0 = m.build_receipt(BOB, tid, participants=[ALICE, BOB], head_seq=1, last_seq_seen=0, updated_at=TS,
                         subject="hi")
    rp = m.file_receipt(b, r0, key=key, signer="operator")["path"]
    assert m.unread(read_record(b, rp, key=key)) == 1

    r1 = m.build_receipt(BOB, tid, participants=[ALICE, BOB], head_seq=1, last_seq_seen=1,
                         updated_at="2026-07-06T10:05:00Z", subject="hi")
    assert m.file_receipt(b, r1, key=key, signer="operator")["path"] == rp     # same leaf (re-filed in place)
    assert m.unread(read_record(b, rp, key=key)) == 0                          # now read


@pytest.mark.parametrize("bad", ["5Bob/", "/5Bob", "..", ".", "", "a" * 129, "5Bob\x00", "5Bob\\x", "x\ny"])
def test_every_path_builder_refuses_an_unsafe_segment(bad):
    """The second line of defence behind the messenger's own checks: a client string built into a path unchecked could
    file under (or read from) another recipient's or thread's prefix."""
    good_tid, good_uid = "9f1c7a52-0000-5000-8000-000000000001", "9f1c7a52-0000-5000-8000-000000000002"
    for call in (lambda: m.message_shard_path(bad, 1, good_uid), lambda: m.message_shard_path(good_tid, 1, bad),
                 lambda: m.thread_prefix(bad), lambda: m.receipt_shard_path(bad, good_tid),
                 lambda: m.receipt_shard_path("5Bob", bad), lambda: m.inbox_prefix(bad)):
        with pytest.raises(ValueError):
            call()
    assert m.receipt_shard_path("5Bob", good_tid).startswith("/receipts/5Bob/") and m.inbox_prefix("5Bob") == "/receipts/5Bob/"
