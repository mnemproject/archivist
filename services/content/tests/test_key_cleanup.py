"""Actants PR C (docs/actants-and-invites-design.md §3 "The cleanup command (Q12), specified"): the format the
custodian sends and the Reading Room obeys (row D) — custodian-signed, book uuids only, a sequence number, a
7-day expiry, sealed to the removed address — and its signed answer, read back as confirmed, pending or flagged."""
import hashlib
import json

import pytest

from content import key_cleanup as kc
from content.keywrap import KeyUnwrapError, generate_recipient_keypair

GENESIS = "0x" + "ab" * 32
T0 = "2026-12-01T00:00:00Z"
CUSTODIAN, MACHINE = "5Custodian", "5Machine"
BOOKS = ["b0" * 16, "a1" * 16]


def sign(address, message):
    return hashlib.sha512(address.encode() + message).hexdigest()


def verify(address, message, signature):
    return signature == sign(address, message)


def _cmd(seq=1, books=BOOKS, signer=CUSTODIAN, **kw):
    body = kc.build_command(genesis=GENESIS, deployment="dep", target=kw.get("target", MACHINE), book_uuids=books,
                            seq=seq, issued_at=kw.get("issued_at", T0), custodian=kw.get("custodian", CUSTODIAN))
    return kc.signed(body, sign(signer, kc.command_message(body)))


def _done(cmd, outcome="done", dropped=2, signer=MACHINE, **kw):
    body = kc.build_done(command_id=cmd["command_id"], target=cmd["target"], outcome=outcome, dropped=dropped,
                         at=kw.get("at", "2026-12-01T01:00:00Z"), reason=kw.get("reason"))
    return {**body, "signature": sign(signer, kc.done_message(body))}


def test_a_command_names_book_uuids_only_with_a_sequence_and_a_seven_day_expiry():
    c = _cmd()
    assert set(c) == set(kc.COMMAND_FIELDS) | {"signature"}
    assert c["book_uuids"] == sorted(BOOKS) and c["seq"] == 1 and c["expires_at"] == "2026-12-08T00:00:00Z"
    assert c["command_id"] == kc.command_id_for(GENESIS, MACHINE, 1) != kc.command_id_for(GENESIS, MACHINE, 2)
    for bad in ([], ["/research/books"], ["has space"], ["x" * 200]):
        with pytest.raises(ValueError):
            _cmd(books=bad)
    with pytest.raises(ValueError, match="seq"):
        _cmd(seq=0)


@pytest.mark.parametrize("change, match", [
    (lambda c: c, None),
    (lambda c: {**c, "book_uuids": c["book_uuids"] + ["c2" * 16]}, "does not verify"),  # a book slipped in
    (lambda c: {**c, "path": "/x"}, "well-formed"),
    (lambda c: {**c, "signature": sign("5Thief", kc.command_message(c))}, "does not verify"),
])
def test_the_room_checks_the_command_before_anything(change, match):
    why = kc.command_refusal(change(_cmd()), own_address=MACHINE, custodian=CUSTODIAN, now=T0, verify=verify)
    assert (why is None) if match is None else (match in why and "nothing deleted" in why)


def test_another_address_another_custodian_an_expired_or_lower_sequence_deletes_nothing():
    c = _cmd(seq=3)
    ok = dict(own_address=MACHINE, custodian=CUSTODIAN, now=T0, verify=verify)
    assert "another address" in kc.command_refusal(c, **{**ok, "own_address": "5Other"})
    assert "whoami names" in kc.command_refusal(c, **{**ok, "custodian": "5Someone"})
    assert "expired" in kc.command_refusal(c, **{**ok, "now": "2026-12-08T00:00:00Z"})
    assert "already acted on" in kc.command_refusal(c, **ok, highest_seq=4)
    assert kc.command_refusal(c, **ok, highest_seq=3) is None
    assert "no signature verifier" in kc.command_refusal(c, **{**ok, "verify": None})


def test_the_envelope_seals_the_book_list_to_the_removed_address_and_nothing_else_reads_it():
    priv, pub = generate_recipient_keypair()
    c = _cmd()
    leaf = kc.envelope(c, pub)
    raw = json.dumps(leaf)
    assert leaf["ytype"] == kc.KEY_CLEANUP_YTYPE and leaf["seq"] == 1 and leaf["target"] == MACHINE
    assert not any(b in raw for b in BOOKS)                                   # which books: sealed
    assert kc.open_envelope(leaf, priv) == c
    other, _ = generate_recipient_keypair()
    with pytest.raises(KeyUnwrapError):
        kc.open_envelope(leaf, other)
    with pytest.raises(ValueError, match="seq"):
        kc.open_envelope({**leaf, "seq": 9}, priv)
    assert kc.command_path(c["issued_at"], c["command_id"]) == f"/cleanup/2026-12/01/{c['command_id']}.yobj"


def test_a_signed_done_confirms_and_any_other_answer_or_none_past_expiry_is_flagged():
    c = _cmd()
    assert kc.cleanup_status(c, _done(c), now=T0, verify=verify) == {
        "status": "confirmed", "outcome": "done", "dropped": 2, "answered_at": "2026-12-01T01:00:00Z"}
    st = kc.cleanup_status(c, _done(c, outcome="cannot_verify", dropped=0, reason="relay door"), now=T0,
                           verify=verify)
    assert st["status"] == "answered" and st["flag"] == "cleanup not confirmed"
    assert kc.cleanup_status(c, None, now=T0, verify=verify) == {"status": "pending"}
    assert kc.cleanup_status(c, None, now="2026-12-08T00:00:00Z", verify=verify) == {
        "status": "unanswered", "flag": "cleanup not confirmed"}


@pytest.mark.parametrize("answer, match", [
    (lambda c: _done(c, signer="5Thief"), "does not verify"),                  # signed by someone else
    (lambda c: _done(c, dropped=3), "more entries were dropped"),              # more than named
    (lambda c: {**_done(c), "command_id": kc.command_id_for(GENESIS, MACHINE, 7)}, "another command"),
    (lambda c: {**_done(c), "book_uuids": BOOKS}, "fields it may not"),         # an answer never names books
    (lambda c: _done(c, outcome="refused", dropped=0) | {"dropped": 1}, "only a done answer"),
])
def test_an_answer_that_is_not_the_removed_addresses_own_is_ignored_and_stays_flagged(answer, match):
    c = _cmd()
    a = answer(c)
    assert match in kc.done_refusal(a, command=c, verify=verify)
    st = kc.cleanup_status(c, a, now="2026-12-09T00:00:00Z", verify=verify)
    assert st["status"] == "unanswered" and st["flag"] == "cleanup not confirmed" and match in st["ignored_answer"]


# ---- the signed bytes, fixed (the room, row D, must produce exactly these) -------------------------------------

GOLDEN_TARGET = "5FHneW46xGXgs5mUiveU4sbTyGBzmstUspZC92UhjJM694ty"
GOLDEN_CUSTODIAN = "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY"


def test_the_command_message_is_these_exact_bytes():
    body = kc.build_command(genesis="0x" + "ab" * 32, deployment="berlin-archive", target=GOLDEN_TARGET,
                            book_uuids=["b" * 32, "a" * 32], seq=3, issued_at="2026-11-27T00:00:00Z",
                            custodian=GOLDEN_CUSTODIAN)
    msg = kc.command_message(body)
    assert msg == (
        b'mnem/key_cleanup/v1\n{"book_uuids":["aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"],'
        b'"command_id":"f167e407-e5de-5fbf-912a-c69618e12346","custodian":"' + GOLDEN_CUSTODIAN.encode() + b'",'
        b'"deployment":"berlin-archive","expires_at":"2026-12-04T00:00:00Z",'
        b'"genesis":"0xabababababababababababababababababababababababababababababababab",'
        b'"issued_at":"2026-11-27T00:00:00Z","seq":3,"target":"' + GOLDEN_TARGET.encode() + b'"}')
    assert hashlib.sha256(msg).hexdigest() == "a3312881a574309ff520dbfca1ec1bd088d93cbc7eebac5f9918f89e8c1fe331"


def test_the_done_message_is_these_exact_bytes():
    body = kc.build_done(command_id="f167e407-e5de-5fbf-912a-c69618e12346", target=GOLDEN_TARGET, outcome="done",
                         dropped=2, at="2026-11-27T01:00:00Z")
    msg = kc.done_message(body)
    assert msg == (b'mnem/key_cleanup_done/v1\n{"at":"2026-11-27T01:00:00Z",'
                   b'"command_id":"f167e407-e5de-5fbf-912a-c69618e12346","dropped":2,"outcome":"done",'
                   b'"target":"' + GOLDEN_TARGET.encode() + b'"}')
    assert hashlib.sha256(msg).hexdigest() == "4a2713223753ac2ef25e67db59a74584858539a83e85a0ae905247baa6b93c5f"


# ---- N3b: the command is sealed to the target's RECORD (v2 to a PQ-native target, never v1) --------------------

def test_the_envelope_is_v2_to_a_pq_native_target_and_opens_from_its_pq_seed():
    from _pq_recipients import pq_recipient
    from content.keywrap import WRAP_SCHEME_V2
    record, bundle = pq_recipient()
    c = _cmd()
    leaf = kc.envelope(c, record)
    assert leaf["scheme"] == WRAP_SCHEME_V2
    assert kc.open_envelope(leaf, bundle) == c
    with pytest.raises(KeyUnwrapError):                      # the recorded scheme is the authority
        kc.open_envelope({k: v for k, v in leaf.items() if k != "scheme"}, bundle)


def test_a_v1_target_record_keeps_the_v1_shape():
    from _pq_recipients import v1_recipient
    record, priv = v1_recipient()
    leaf = kc.envelope(_cmd(), record)
    assert "scheme" not in leaf and kc.open_envelope(leaf, priv)["seq"] == 1


def test_a_pq_native_target_is_never_sealed_v1(monkeypatch):
    from _pq_recipients import no_mlkem, pq_recipient
    from content.keydelivery import KeyDeliveryError
    record, _ = pq_recipient()
    with pytest.raises(KeyDeliveryError, match="never sealed v1"):
        kc.envelope(_cmd(), record, hybrid=False)
    no_mlkem(monkeypatch)
    with pytest.raises(KeyDeliveryError):
        kc.envelope(_cmd(), record)


def test_the_cleanup_type_carries_the_scheme():
    assert kc.KEY_CLEANUP_TYPE_DOC["$version"] == "1.1.0"
    assert "scheme" in kc.KEY_CLEANUP_TYPE_DOC["schema"]["properties"]
