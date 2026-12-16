"""store_secret — seal an app secret to the custodian's enc_key so it can ride the PUBLIC request book as
ciphertext, and only the custodian can open it (bound to the app + config slot)."""
import base64

import pytest

from content.keywrap import KeyUnwrapError, generate_recipient_keypair
from content.store_secret import seal_secret, secret_context, unseal_secret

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
