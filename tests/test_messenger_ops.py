"""ops/messenger.py — the pure client-side wire helpers: the signed-request envelope binds EXACTLY the
canonical string the service verifies, and `seal_send` seals a body that round-trips (to each recipient
AND back to the sender) with the deterministic ids the service re-derives. The live HTTP + keyfile paths
are integration-only (`# pragma: no cover`, exercised against a real service).

The load-bearing, non-vacuous checks: `test_signed_headers_sign_the_canonical_request` (the client MUST
sign `messenger.auth.canonical_request(...)` verbatim — sign anything else and the service rejects it) and
`test_seal_send_round_trips_to_each_recipient_and_sender` (a member can decrypt what was sealed to them and
NOT what wasn't — the E2E guarantee).
"""
import importlib.util
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                "services", "content"))

from content import keywrap, message as msg  # noqa: E402

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load_ops_messenger():
    spec = importlib.util.spec_from_file_location("ops_messenger", os.path.join(_REPO, "ops", "messenger.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _auth():
    spec = importlib.util.spec_from_file_location(
        "m_auth", os.path.join(_REPO, "services", "messenger", "messenger", "auth.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# --- the signed-request envelope -------------------------------------------------------------------

def test_signed_headers_sign_the_canonical_request():
    ops, auth = _load_ops_messenger(), _auth()
    signed = {}

    def fake_sign(message):        # record what was handed to the signer
        signed["msg"] = message
        return "deadbeef"

    body = b'{"to":["5B"]}'
    headers = ops.signed_headers(fake_sign, "5Alice", "POST", "/send", body, ts=1700000000)
    # the client signs EXACTLY the service's canonical string — same route, ts, body-hash binding
    assert signed["msg"] == auth.canonical_request("POST", "/send", "1700000000", body)
    assert headers == {"X-Mnem-Address": "5Alice", "X-Mnem-Timestamp": "1700000000",
                       "X-Mnem-Signature": "deadbeef"}


def test_signed_headers_bind_method_path_and_body():
    ops = _load_ops_messenger()
    seen = []
    sign = lambda m: (seen.append(m) or "sig")
    ops.signed_headers(sign, "5A", "GET", "/inbox", b"", ts=1)
    ops.signed_headers(sign, "5A", "POST", "/inbox", b"", ts=1)          # method differs
    ops.signed_headers(sign, "5A", "GET", "/inbox", b'{"x":1}', ts=1)    # body differs
    ops.signed_headers(sign, "5A", "GET", "/inbox", b"", ts=2)           # ts differs
    assert len(set(seen)) == 4, "method / path / body / ts must each change the signed string"


# --- client-side sealing (the E2E guarantee) -------------------------------------------------------

def test_seal_send_round_trips_to_each_recipient_and_sender():
    ops = _load_ops_messenger()
    sender = "5Alice"
    a_priv, a_pub = keywrap.generate_recipient_keypair()   # sender's own X25519 keys
    b_priv, b_pub = keywrap.generate_recipient_keypair()
    c_priv, c_pub = keywrap.generate_recipient_keypair()
    recipients = ["5Bob", "5Carol"]
    enc_keys = {sender: a_pub, "5Bob": b_pub, "5Carol": c_pub}   # sealed to self too
    created_at, nonce, subject = "2026-07-06T10:00:00Z", "n0nc3", "hello"

    wire = ops.seal_send(sender, recipients, b"secret body", created_at=created_at, nonce=nonce,
                         recipient_enc_keys=enc_keys, subject=subject)

    # the wire carries only the true recipients + the sealed fields — never a client-chosen uuid
    assert wire["to"] == ["5Bob", "5Carol"]
    assert "uuid" not in wire and set(wire) >= {"sealed_body", "wrapped_keys", "thread_id", "created_at"}
    # the service re-derives the SAME uuid from these wire fields — that IS the seal context
    uid = msg.message_uuid(sender, recipients, created_at, subject, nonce)
    assert wire["thread_id"] == msg.new_thread_id(sender, recipients, subject, nonce)

    record = {"uuid": uid, "sealed_body": wire["sealed_body"], "wrapped_keys": wire["wrapped_keys"]}
    assert ops.open_for_me(record, "5Bob", b_priv) == b"secret body"
    assert ops.open_for_me(record, "5Carol", c_priv) == b"secret body"
    assert ops.open_for_me(record, sender, a_priv) == b"secret body"   # sender reads their own message


def test_seal_send_carries_a_reply_thread_id_forward():
    ops = _load_ops_messenger()
    _priv, pub = keywrap.generate_recipient_keypair()
    wire = ops.seal_send("5A", ["5B"], b"re: hi", created_at="2026-07-06T10:00:00Z", nonce="n",
                         recipient_enc_keys={"5B": pub}, subject="hi", thread_id="THREAD-42")
    assert wire["thread_id"] == "THREAD-42"      # a reply does NOT mint a new thread id


def test_open_for_me_returns_none_when_not_addressed():
    ops = _load_ops_messenger()
    _priv, pub = keywrap.generate_recipient_keypair()
    outsider_priv, _outsider_pub = keywrap.generate_recipient_keypair()
    wire = ops.seal_send("5A", ["5B"], b"private", created_at="2026-07-06T10:00:00Z", nonce="n",
                         recipient_enc_keys={"5B": pub})
    uid = msg.message_uuid("5A", ["5B"], "2026-07-06T10:00:00Z", None, "n")
    record = {"uuid": uid, "sealed_body": wire["sealed_body"], "wrapped_keys": wire["wrapped_keys"]}
    assert ops.open_for_me(record, "5Eve", outsider_priv) is None   # no wrapped key for Eve → skipped


def test_seal_send_by_records_is_v2_to_a_pq_member_and_open_for_me_reads_the_schemes():
    """Build plan N3b: the client seals by each party's RECORD (the service's `/enc-key` answer), so a post-quantum
    member gets a v2 wrap named in `schemes`, and `open_for_me` opens it by that recorded scheme."""
    from mnem_core.keywrap import ENC_KEY_SCHEME_HYBRID, WRAP_SCHEME_V2
    from mnem_core.pq_seed import ENC_DERIVATION_PQ_SEED, derive_pq_identity
    from mnem_core.recipient_keys import bundle_from_pq_seed
    ops = _load_ops_messenger()
    seed = os.urandom(32)
    ident = derive_pq_identity(seed)
    answer = {"address": "5Bob", "member": True, "enc_key": ident.x25519_public.hex(),
              "enc_keys": [{"scheme": ENC_KEY_SCHEME_HYBRID, "key": ident.public_bundle.hex(),
                            "derivation": ENC_DERIVATION_PQ_SEED}]}
    rec = ops.recipient_record(answer)
    assert rec == {"enc_key": answer["enc_key"], "enc_keys": answer["enc_keys"]}
    import pytest
    with pytest.raises(SystemExit, match="--classical"):                         # an older service does not say
        ops.recipient_record({"enc_key": "ab" * 32})
    assert ops.recipient_record({"enc_key": "ab" * 32}, classical=True) == {"enc_key": "ab" * 32}
    assert ops.recipient_record({"enc_key": "ab" * 32, "enc_keys": []}) == {"enc_key": "ab" * 32, "enc_keys": []}
    a_priv, a_pub = keywrap.generate_recipient_keypair()
    wire = ops.seal_send("5Alice", ["5Bob"], b"hi", created_at="2026-12-18T00:00:00Z", nonce="n",
                         recipient_enc_keys={"5Alice": a_pub, "5Bob": rec})
    assert wire["schemes"] == {"5Bob": WRAP_SCHEME_V2}
    record = {"uuid": msg.message_uuid("5Alice", ["5Bob"], "2026-12-18T00:00:00Z", None, "n"),
              "sealed_body": wire["sealed_body"], "wrapped_keys": wire["wrapped_keys"], "schemes": wire["schemes"]}
    assert ops.open_for_me(record, "5Bob", bundle_from_pq_seed(seed)) == b"hi"
    assert ops.open_for_me(record, "5Alice", a_priv) == b"hi"


def test_the_self_wrap_is_sealed_by_the_senders_own_record_never_a_bare_key():
    """Every wrap shares the one message key: a PQ sender's self-wrap must come from its own filed record."""
    import pytest
    from mnem_core.keywrap import ENC_KEY_SCHEME_HYBRID
    from mnem_core.pq_seed import ENC_DERIVATION_PQ_SEED, derive_pq_identity
    ops = _load_ops_messenger()
    ident = derive_pq_identity(os.urandom(32))
    mine = {"address": "5Alice", "member": True, "enc_key": ident.x25519_public.hex(),
            "enc_keys": [{"scheme": ENC_KEY_SCHEME_HYBRID, "key": ident.public_bundle.hex(),
                          "derivation": ENC_DERIVATION_PQ_SEED}]}
    rec = ops.self_record(200, mine, ident.x25519_public)
    assert rec["enc_keys"] == mine["enc_keys"]
    with pytest.raises(SystemExit, match="--no-self-copy"):                     # not resolvable: never my_pub
        ops.self_record(404, {"detail": "no"}, ident.x25519_public)
    with pytest.raises(SystemExit, match="--no-self-copy"):                     # a record for another key
        ops.self_record(200, {**mine, "enc_key": "ab" * 32}, ident.x25519_public)
