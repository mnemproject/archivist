"""store_secret — seal an app secret to the custodian's enc_key so it can ride the PUBLIC request book as
ciphertext, and only the custodian can open it (bound to the app + config slot)."""
import base64

import pytest

from content.keywrap import KeyUnwrapError, generate_recipient_keypair
from content.store_secret import seal_secret, seal_secret_for, secret_context, unseal_secret

APP = "app-book-uuid-1111"
KEY = "oauth-client-secret"


def test_seal_then_custodian_unseals():
    cust_priv, cust_pub = generate_recipient_keypair()
    sealed = seal_secret("s3cr3t-value", cust_pub, app_book_uuid=APP, config_key=KEY)
    # the sealed form is base64 ciphertext — NOT the plaintext (safe on a public surface)
    assert "s3cr3t" not in sealed and "s3cr3t" not in base64.b64decode(sealed).decode("latin-1")
    got = unseal_secret(sealed, cust_priv, app_book_uuid=APP, config_key=KEY)
    assert got == b"s3cr3t-value"
    # bytes input round-trips too
    assert unseal_secret(seal_secret(b"\x00\x01raw", cust_pub, app_book_uuid=APP, config_key=KEY),
                         cust_priv, app_book_uuid=APP, config_key=KEY) == b"\x00\x01raw"


def test_only_the_custodian_key_can_open():
    cust_priv, cust_pub = generate_recipient_keypair()
    other_priv, _ = generate_recipient_keypair()
    sealed = seal_secret("v", cust_pub, app_book_uuid=APP, config_key=KEY)
    with pytest.raises(KeyUnwrapError):
        unseal_secret(sealed, other_priv, app_book_uuid=APP, config_key=KEY)


def test_binding_prevents_lifting_to_another_app_or_config():
    cust_priv, cust_pub = generate_recipient_keypair()
    sealed = seal_secret("v", cust_pub, app_book_uuid=APP, config_key=KEY)
    with pytest.raises(KeyUnwrapError):     # right key, WRONG app → context mismatch → cannot open
        unseal_secret(sealed, cust_priv, app_book_uuid="other-app", config_key=KEY)
    with pytest.raises(KeyUnwrapError):     # right key, WRONG config slot → cannot open
        unseal_secret(sealed, cust_priv, app_book_uuid=APP, config_key="different-key")


def test_context_requires_both_parts_and_seal_rejects_empty():
    with pytest.raises(ValueError):
        secret_context("", KEY)
    with pytest.raises(ValueError):
        secret_context(APP, "")
    _, cust_pub = generate_recipient_keypair()
    with pytest.raises(ValueError):
        seal_secret("", cust_pub, app_book_uuid=APP, config_key=KEY)


# ---- N3b: sealed to the custodian's RECORD (v2 to a PQ-native custodian, never v1) -------------------------------

def test_seal_secret_for_a_pq_native_custodian_is_v2_and_opens_from_its_pq_seed():
    from _pq_recipients import pq_recipient
    from content.keywrap import WRAP_SCHEME_V2
    record, bundle = pq_recipient()
    out = seal_secret_for("s3cr3t", record, app_book_uuid=APP, config_key=KEY)
    assert out["scheme"] == WRAP_SCHEME_V2
    assert unseal_secret(out["sealed"], bundle, app_book_uuid=APP, config_key=KEY, scheme=out["scheme"]) == b"s3cr3t"


def test_seal_secret_for_a_v1_custodian_has_no_scheme():
    from _pq_recipients import v1_recipient
    record, priv = v1_recipient()
    out = seal_secret_for("v", record, app_book_uuid=APP, config_key=KEY)
    assert set(out) == {"sealed"} and unseal_secret(out["sealed"], priv, app_book_uuid=APP, config_key=KEY) == b"v"


def test_seal_secret_for_never_seals_a_pq_native_custodian_v1(monkeypatch):
    from _pq_recipients import no_mlkem, pq_recipient
    from content.keydelivery import KeyDeliveryError
    record, _ = pq_recipient()
    no_mlkem(monkeypatch)
    with pytest.raises(KeyDeliveryError):
        seal_secret_for("v", record, app_book_uuid=APP, config_key=KEY)
