"""The `mail` yType — envelope encryption (E2E to recipients, the relay can't read), the build_mail
deliverability wall, and the `mail` ingest filer's drain-time walls (rebuilt server-side, status
forced `sent`, sender must be the authenticated depositor). Mirrors test_request_filer + test_keywrap."""
import base64
import json

import pytest

from content import inbox, mail
from content.archiver import Archiver
from content.book_local_types import define_local_type
from content.crypto import DecryptionError
from content.inspect import read_record
from content.keywrap import KeyUnwrapError, generate_recipient_keypair
from content.store import ContentStore, LocalDirBackend
from content.treebook import TreeBook

ALICE = "5AliceSenderAddr"
BOB = "5BobRecipientAddr"
CAR = "5CarolRecipientAddr"
NOW = "2026-07-05T09:00:00Z"


class FakeMnembook:
    def __init__(self):
        self.filed = []

    def add_arikuri(self, kuri, channel_id, *, signer):
        self.filed.append((kuri, channel_id, signer))

    def list_arikuris(self, channel_id):
        return sorted(k for k, c, _ in self.filed if c == channel_id)


def _mailbox(tmp_path):
    b = TreeBook(Archiver(ContentStore(LocalDirBackend(tmp_path / "store")), FakeMnembook()),
                 channel_id=7, book_uuid="MAILBK")
    key = b"k" * 32
    define_local_type(b, mail.MAIL_LOCAL_TYPE, key=key, signer="owner")
    return b, key


# --- envelope encryption (the E2E layer) ---------------------------------------------------------

def test_seal_open_round_trip_per_recipient():
    b_priv, b_pub = generate_recipient_keypair()
    c_priv, c_pub = generate_recipient_keypair()
    uuid = mail.mail_uuid(ALICE, [BOB, CAR], NOW, "hi")
    ctx = mail.mail_context(uuid)
    env = mail.seal_mail(b"the secret body", {BOB: b_pub, CAR: c_pub}, context=ctx)
    # each recipient opens with THEIR wrapped key + private key
    assert mail.open_mail(env["sealed_body"], env["wrapped_keys"][BOB], b_priv, context=ctx) == b"the secret body"
    assert mail.open_mail(env["sealed_body"], env["wrapped_keys"][CAR], c_priv, context=ctx) == b"the secret body"


def test_a_non_recipient_key_cannot_open():
    b_priv, b_pub = generate_recipient_keypair()
    outsider_priv, _ = generate_recipient_keypair()
    ctx = mail.mail_context("m1")
    env = mail.seal_mail(b"body", {BOB: b_pub}, context=ctx)
    with pytest.raises(KeyUnwrapError):
        mail.open_mail(env["sealed_body"], env["wrapped_keys"][BOB], outsider_priv, context=ctx)


def test_tampered_body_and_wrong_context_fail():
    b_priv, b_pub = generate_recipient_keypair()
    ctx = mail.mail_context("m2")
    env = mail.seal_mail(b"body", {BOB: b_pub}, context=ctx)
    # tampered sealed_body → the AEAD tag fails
    raw = bytearray(base64.b64decode(env["sealed_body"]))
    raw[-1] ^= 0x01
    with pytest.raises(DecryptionError):
        mail.open_mail(base64.b64encode(bytes(raw)).decode(), env["wrapped_keys"][BOB], b_priv, context=ctx)
    # right key, WRONG context (a different message id) → the wrap won't unbind
    with pytest.raises(KeyUnwrapError):
        mail.open_mail(env["sealed_body"], env["wrapped_keys"][BOB], b_priv, context=mail.mail_context("other"))


def test_relay_holds_only_ciphertext():
    """seal_mail never returns the per-message key — the relay stores sealed_body + wrapped_keys and
    cannot recover the body without a recipient's private key."""
    _, b_pub = generate_recipient_keypair()
    env = mail.seal_mail(b"body", {BOB: b_pub}, context=mail.mail_context("m3"))
    assert set(env) == {"sealed_body", "wrapped_keys"}
    assert base64.b64decode(env["sealed_body"]) != b"body"      # it's ciphertext, not the plaintext


# --- build_mail walls ----------------------------------------------------------------------------

def test_build_mail_requires_a_wrapped_key_for_every_recipient():
    with pytest.raises(ValueError, match="undeliverable"):
        mail.build_mail(ALICE, [BOB, CAR], created_at=NOW, sealed_body="x",
                        wrapped_keys={BOB: "wk"})            # CAR has no wrapped key


def test_build_mail_uuid_is_deterministic_and_matches_seal_context():
    u1 = mail.mail_uuid(ALICE, [BOB, CAR], NOW, "s")
    u2 = mail.mail_uuid(ALICE, [CAR, BOB], NOW, "s")         # recipient order doesn't matter
    assert u1 == u2
    obj = mail.build_mail(ALICE, [BOB, CAR], created_at=NOW, sealed_body="x",
                          wrapped_keys={BOB: "b", CAR: "c"}, subject="s")
    assert obj["uuid"] == u1                                 # the id the sender sealed with


def test_nonce_makes_same_fields_distinct_no_silent_overwrite():
    """Two messages sharing (sender, recipients, created_at, subject) but different nonces get DISTINCT
    uuids → distinct shard paths, so the second never overwrites the first. The filer re-derives the
    same uuid from the wire nonce (so the AAD context still matches)."""
    u_a = mail.mail_uuid(ALICE, [BOB], NOW, None, "nonce-a")
    u_b = mail.mail_uuid(ALICE, [BOB], NOW, None, "nonce-b")
    assert u_a != u_b
    assert mail.shard_path(NOW, u_a) != mail.shard_path(NOW, u_b)
    # build_mail derives the SAME uuid the sender sealed with, given the same nonce
    obj = mail.build_mail(ALICE, [BOB], created_at=NOW, sealed_body="x",
                          wrapped_keys={BOB: "b"}, nonce="nonce-a")
    assert obj["uuid"] == u_a


# --- the mail FILER (drain-time walls) -----------------------------------------------------------

def _item(fields):
    return {"data": json.dumps(fields).encode(), "mime_type": "application/json"}


def _fields(**over):
    _, b_pub = generate_recipient_keypair()
    uuid = mail.mail_uuid(ALICE, [BOB], NOW, None)
    env = mail.seal_mail(b"hello bob", {BOB: b_pub}, context=mail.mail_context(uuid))
    f = {"sender": ALICE, "recipients": [BOB], "created_at": NOW, **env}
    f.update(over)
    return f


def test_filer_files_at_the_shard_path_the_reader_walks(tmp_path):
    book, key = _mailbox(tmp_path)
    out = mail.mail_filer(book, [_item(_fields())], {}, key=key, signer="owner", by=ALICE)
    assert out["path"] == mail.shard_path(NOW, out["uuid"])
    assert out["path"].startswith("/mail/2026-07/05/") and out["path"].endswith(".yobj")
    rec = read_record(book, out["path"], key=key)
    assert rec["sender"] == ALICE and rec["recipients"] == [BOB] and rec["status"] == "sent"


def test_filer_forces_status_sent(tmp_path):
    book, key = _mailbox(tmp_path)
    out = mail.mail_filer(book, [_item(_fields(status="read"))], {}, key=key, signer="owner", by=ALICE)
    assert read_record(book, out["path"], key=key)["status"] == "sent"


def test_filer_sender_must_be_the_authenticated_depositor(tmp_path):
    book, key = _mailbox(tmp_path)
    with pytest.raises(ValueError, match="one's own name"):
        mail.mail_filer(book, [_item(_fields())], {}, key=key, signer="owner", by="api:someone-else")


def test_filer_shape_walls(tmp_path):
    book, key = _mailbox(tmp_path)
    with pytest.raises(ValueError, match="exactly one item"):
        mail.mail_filer(book, [_item(_fields()), _item(_fields())], {}, key=key, signer="owner", by=ALICE)
    with pytest.raises(ValueError, match="application/json"):
        mail.mail_filer(book, [{"data": b"{}", "mime_type": "text/plain"}], {}, key=key,
                        signer="owner", by=ALICE)


def test_register_mail_filer_takes_the_registry_it_is_given():
    """Cut 3 (docs/repo-boundaries-plan.md, Appendix C): the record does not import the spool; a registry may be
    injected, and with none given the spool's own is used, as before."""
    mine: dict = {}
    mail.register_mail_filer(mine)
    assert mine == {"mail": mail.mail_filer}
    mail.register_mail_filer()
    assert inbox.FILERS["mail"] is mail.mail_filer


def test_end_to_end_deposit_then_recipient_decrypts(tmp_path):
    """The whole path: seal client-side → deposit via the spool (filer=mail, `by` stamped) → drain
    into the inbox book → the recipient reads the leaf and decrypts; an imposter deposit fails."""
    mail.register_mail_filer()
    assert "mail" in inbox.FILERS
    book, key = _mailbox(tmp_path)
    b_priv, b_pub = generate_recipient_keypair()
    uuid = mail.mail_uuid(ALICE, [BOB], NOW, "subject")
    env = mail.seal_mail(b"top secret", {BOB: b_pub}, context=mail.mail_context(uuid))
    fields = {"sender": ALICE, "recipients": [BOB], "subject": "subject", "created_at": NOW, **env}

    spool = inbox.Spool(str(tmp_path / "spool"))
    good = spool.submit([_item(fields)], filer="mail", authenticated=ALICE, now=1_780_300_000)
    imposter = spool.submit([_item(fields)], filer="mail", authenticated="5NotAlice", now=1_780_300_100)
    by = {r["ticket"]: r for r in inbox.process_pending(spool, book, key=key, signer="owner")}
    assert by[good]["status"] == "done" and by[good]["path"].startswith("/mail/")
    assert by[imposter]["status"] == "failed" and "one's own name" in by[imposter]["error"]

    rec = read_record(book, by[good]["path"], key=key)
    ctx = mail.mail_context(rec["uuid"])
    plaintext = mail.open_mail(rec["sealed_body"], rec["wrapped_keys"][BOB], b_priv, context=ctx)
    assert plaintext == b"top secret"
