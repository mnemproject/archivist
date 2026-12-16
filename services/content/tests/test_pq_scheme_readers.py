"""PQ plan Q1.3 (P2): every reader opens a wrapped key by the scheme its leaf RECORDS.

Readers ship before any writer emits v2, so these pin: absent scheme = v1 (every pre-existing leaf still
opens), a v2 leaf opens only as v2 (a v1 blob swapped into it is refused, no fallback), an unknown scheme is
refused, and the keygrants merge keeps a grant paired with the scheme of the leaf that won.
"""
from __future__ import annotations

import base64

import pytest

from content import capdelivery, correspondence, keygrants, mail, store_secret
from content.keywrap import (KeyUnwrapError, WRAP_SCHEME_V1, WRAP_SCHEME_V2, generate_recipient_keypair,
                             generate_recipient_keypair_v2, seal_key_to, seal_key_to_v2, unwrap_key_scheme)

CTX = b"ctx"
KEY = b"k" * 32


def test_absent_scheme_is_v1_and_a_bundle_private_opens_it():
    priv1, pub1 = generate_recipient_keypair()
    blob = seal_key_to(KEY, pub1, context=CTX)
    assert unwrap_key_scheme(blob, priv1, context=CTX) == KEY
    assert unwrap_key_scheme(blob, priv1, scheme=WRAP_SCHEME_V1, context=CTX) == KEY
    # the bundle's first 32 bytes ARE the identity's v1 key: a hybrid holder still reads its old grants
    bpriv, bpub = generate_recipient_keypair_v2()
    old = seal_key_to(KEY, bpub[:32], context=CTX)
    assert unwrap_key_scheme(old, bpriv, context=CTX) == KEY


def test_v2_opens_as_v2_and_needs_the_bundle():
    bpriv, bpub = generate_recipient_keypair_v2()
    blob = seal_key_to_v2(KEY, bpub, context=CTX)
    assert unwrap_key_scheme(blob, bpriv, scheme=WRAP_SCHEME_V2, context=CTX) == KEY
    with pytest.raises(KeyUnwrapError):
        unwrap_key_scheme(blob, bpriv[:32], scheme=WRAP_SCHEME_V2, context=CTX)   # no ML-KEM key held
    with pytest.raises(KeyUnwrapError):
        unwrap_key_scheme(blob, bpriv, scheme=WRAP_SCHEME_V2, context=b"other")


def test_v1_blob_in_a_leaf_recorded_as_v2_is_refused_and_a_v2_blob_recorded_v1_too():
    bpriv, bpub = generate_recipient_keypair_v2()
    v1 = seal_key_to(KEY, bpub[:32], context=CTX)
    v2 = seal_key_to_v2(KEY, bpub, context=CTX)
    with pytest.raises(KeyUnwrapError):
        unwrap_key_scheme(v1, bpriv, scheme=WRAP_SCHEME_V2, context=CTX)
    with pytest.raises(KeyUnwrapError):
        unwrap_key_scheme(v2, bpriv, scheme=WRAP_SCHEME_V1, context=CTX)   # absent/v1 never falls through to v2


def test_unknown_scheme_is_refused():
    priv1, pub1 = generate_recipient_keypair()
    with pytest.raises(KeyUnwrapError, match="unknown wrap scheme"):
        unwrap_key_scheme(seal_key_to(KEY, pub1, context=CTX), priv1, scheme="x25519+ml-kem-1024/v3", context=CTX)


def test_keygrants_reader_follows_the_recorded_scheme():
    bpriv, bpub = generate_recipient_keypair_v2()
    book = "b" * 32
    v2 = {"book_uuid": book, "purpose": "content-key",
          "grants": {bpub.hex(): seal_key_to_v2(KEY, bpub, context=keygrants._context(book)).hex()},
          "schemes": {bpub.hex(): WRAP_SCHEME_V2}}
    assert keygrants.scheme_for(v2, bpub) == WRAP_SCHEME_V2
    assert keygrants.unwrap_content_key(v2, bpriv, bpub) == KEY
    # strip the scheme (an attacker's downgrade, or a stale copy): v1 interpretation fails closed
    stripped = {k: v for k, v in v2.items() if k != "schemes"}
    with pytest.raises(KeyUnwrapError):
        keygrants.unwrap_content_key(stripped, bpriv, bpub)


def test_v1_only_envelope_is_byte_identical_to_before():
    _, pub = generate_recipient_keypair()
    g = keygrants.add_grant(keygrants.empty_grants("c" * 32), KEY, pub)
    assert "schemes" not in g
    assert keygrants.add_grant(g, KEY, pub).keys() == g.keys()


def test_merge_keeps_each_grant_with_the_scheme_of_the_leaf_that_won():
    book = "d" * 32
    old = {"book_uuid": book, "grants": {"aa": "01", "bb": "02"}, "schemes": {"aa": WRAP_SCHEME_V2}}
    new = {"book_uuid": book, "grants": {"aa": "03"}}          # newer leaf re-grants aa with NO scheme (v1)
    merged = keygrants.merge_grants([old, new], book)
    assert merged["grants"] == {"aa": "03", "bb": "02"}
    assert "aa" not in merged.get("schemes", {})                # the old v2 label must not stick to the v1 grant
    merged2 = keygrants.merge_grants([new, old], book)
    assert merged2["grants"]["aa"] == "01" and merged2["schemes"] == {"aa": WRAP_SCHEME_V2}


def test_keyring_entry_and_other_readers_pass_the_leaf_scheme():
    bpriv, bpub = generate_recipient_keypair_v2()
    book = "e" * 32
    sealed = seal_key_to_v2(KEY, bpub, context=keygrants._context(book))
    entry = {"bookUUID": book, "sealed_key_b64": base64.b64encode(sealed).decode(), "scheme": WRAP_SCHEME_V2}
    assert keygrants.unwrap_keyring_entry(entry, bpriv) == KEY
    with pytest.raises(KeyUnwrapError):
        keygrants.unwrap_keyring_entry({k: v for k, v in entry.items() if k != "scheme"}, bpriv)

    # capability grant
    cap = seal_key_to_v2(b"tok", bpub, context=capdelivery.capability_context(book))
    assert capdelivery.unwrap_capability({"book_uuid": book, "sealed_token_hex": cap.hex(),
                                          "scheme": WRAP_SCHEME_V2}, bpriv) == "tok"
    # mail
    mctx = b"mailctx"
    from content import crypto
    mk = crypto.generate_key()
    body = base64.b64encode(crypto.seal(b"hi", mk, context=mctx)).decode()
    wk = base64.b64encode(seal_key_to_v2(mk, bpub, context=mctx)).decode()
    assert mail.open_mail(body, wk, bpriv, context=mctx, scheme=WRAP_SCHEME_V2) == b"hi"
    with pytest.raises(KeyUnwrapError):
        mail.open_mail(body, wk, bpriv, context=mctx)           # recorded nowhere = v1 = refused
    # store_secret
    sec = base64.b64encode(seal_key_to_v2(b"s3", bpub, context=store_secret.secret_context(book, "K"))).decode()
    assert store_secret.unseal_secret(sec, bpriv, app_book_uuid=book, config_key="K", scheme=WRAP_SCHEME_V2) == b"s3"
    # correspondence: all four leaf readers route through the scheme-aware opener
    rid = "f" * 32
    leaf = {"request_uuid": rid, "scheme": WRAP_SCHEME_V2,
            "sealed": seal_key_to_v2(b'{"response":"ok","status":"done"}', bpub,
                                     context=correspondence._ctx(rid)).hex()}
    assert correspondence.open_response_leaf(leaf, bpriv)["response"] == "ok"
    leaf1 = dict(leaf); leaf1.pop("scheme")
    with pytest.raises(KeyUnwrapError):
        correspondence.open_response_leaf(leaf1, bpriv)


def test_email_and_message_readers_pass_the_recorded_scheme():
    from content import envelope, message
    bpriv, bpub = generate_recipient_keypair_v2()
    from content import crypto
    for ctx, opener in ((envelope.email_context("u1"), None), (message.message_context("u2"), None)):
        mk = crypto.generate_key()
        body = base64.b64encode(crypto.seal(b'{"x":1}', mk, context=ctx)).decode()
        wk = base64.b64encode(seal_key_to_v2(mk, bpub, context=ctx)).decode()
        if ctx.startswith(b"mnem-message"):
            assert message.open_message(body, wk, bpriv, context=ctx, scheme=WRAP_SCHEME_V2) == b'{"x":1}'
            with pytest.raises(KeyUnwrapError):
                message.open_message(body, wk, bpriv, context=ctx)
        else:
            rec = {"uuid": "u1", "sealed_body": body, "wrapped_key": wk, "scheme": WRAP_SCHEME_V2}
            assert envelope.open_email_body(rec, bpriv) == {"x": 1}
            with pytest.raises(KeyUnwrapError):
                envelope.open_email_body({k: v for k, v in rec.items() if k != "scheme"}, bpriv)
