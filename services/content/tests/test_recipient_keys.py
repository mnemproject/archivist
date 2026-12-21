"""PQ plan Q1.3 (P4b): every reader tool gets the private key that opens v2 grants, from the words in its keyfile."""
from __future__ import annotations

import pytest

pytest.importorskip("substrateinterface")
from substrateinterface import Keypair  # noqa: E402

from content import keygrants  # noqa: E402
from content.keywrap import (KeyUnwrapError, derive_recipient_keypair, derive_recipient_keypair_v2,  # noqa: E402
                             generate_recipient_keypair)
from content.recipient_keys import bundle_from_mnemonic, recipient_private  # noqa: E402

BOOK, KEY = "a" * 32, b"k" * 32


def _identity(words=24):
    mn = Keypair.generate_mnemonic(words=words)
    seed = bytes(Keypair.create_from_mnemonic(mn, ss58_format=42).seed_hex)
    xpriv, xpub = derive_recipient_keypair(seed)
    return mn, seed, xpriv, xpub


@pytest.mark.parametrize("words", [12, 24])
def test_a_derived_identity_gets_the_bundle_and_opens_both_v1_and_v2_grants(words):
    mn, seed, xpriv, xpub = _identity(words)
    keys = {"enc_private_hex": xpriv.hex(), "enc_public_hex": xpub.hex(), "sr25519_mnemonic": mn}
    priv = recipient_private(keys)
    assert len(priv) == 96 and priv[:32] == xpriv and priv == derive_recipient_keypair_v2(seed)[0]
    _bp, bpub = derive_recipient_keypair_v2(seed)
    g2 = keygrants.add_grant(keygrants.empty_grants(BOOK), KEY, xpub, hybrid_public=bpub)
    g1 = keygrants.add_grant(keygrants.empty_grants(BOOK), KEY, xpub)
    assert keygrants.unwrap_content_key(g2, priv, xpub) == KEY
    assert keygrants.unwrap_content_key(g1, priv, xpub) == KEY


def test_without_words_or_with_an_underived_enc_key_the_v1_key_is_returned_and_v2_is_refused():
    mn, seed, xpriv, xpub = _identity()
    assert recipient_private({"enc_private_hex": xpriv.hex()}) == xpriv            # no words in the keyfile
    gen_priv, gen_pub = generate_recipient_keypair()                               # enc key generated beside the words
    keys = {"enc_private_hex": gen_priv.hex(), "sr25519_mnemonic": mn}
    assert recipient_private(keys) == gen_priv
    _bp, bpub = derive_recipient_keypair_v2(seed)
    g2 = keygrants.add_grant(keygrants.empty_grants(BOOK), KEY, xpub, hybrid_public=bpub)
    with pytest.raises(KeyUnwrapError):
        keygrants.unwrap_content_key(g2, xpriv, xpub)


def test_a_bad_phrase_falls_back_and_never_echoes_it():
    secret_words = "not a real phrase at all just words " * 3
    assert bundle_from_mnemonic(secret_words, b"\x00" * 32) is None
    out = recipient_private({"enc_private_hex": "00" * 32, "sr25519_mnemonic": secret_words})
    assert out == b"\x00" * 32


def test_bundle_from_seed_matches_only_the_identitys_own_enc_key():
    from content.recipient_keys import bundle_from_seed
    mn, seed, xpriv, xpub = _identity()
    b = bundle_from_seed(seed, xpriv)
    assert b is not None and len(b) == 96 and b == derive_recipient_keypair_v2(seed)[0]
    assert bundle_from_seed(seed, b"\x01" * 32) is None            # an enc key not derived from this seed
    assert bundle_from_seed(b"short", xpriv) is None               # never raises


def test_service_seat_keyring_check_opens_a_v2_entry_with_the_seats_own_seed():
    from types import SimpleNamespace

    import pytest as _pytest
    _pytest.importorskip("custodian_toolbox")
    from custodian_toolbox.service_seat import ServiceSeatError, _check_keyring_opens
    from custodian_toolbox.tools.onboarding import seal_book_key_entry
    mn, seed, xpriv, xpub = _identity()
    _bp, bpub = derive_recipient_keypair_v2(seed)
    e2 = seal_book_key_entry(BOOK, 1, xpub.hex(), KEY, hybrid_public_hex=bpub.hex())
    _check_keyring_opens([e2], xpriv.hex(), SimpleNamespace(seed_hex=seed))     # the seat's seed: opens
    with _pytest.raises(ServiceSeatError):
        _check_keyring_opens([e2], xpriv.hex())                                  # v1 key alone: refused
    _check_keyring_opens([seal_book_key_entry(BOOK, 1, xpub.hex(), KEY, classical=True)], xpriv.hex())   # v1 entries still open
