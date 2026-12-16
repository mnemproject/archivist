"""Guard for the keywrap v2 combiner (PQ plan Q1.1). The combiner's own tests moved to mnem-core (#1334), so
this archivist-side test keeps the FROZEN v2 ciphertext opening here: any change to the KDF inputs (a dropped
shared secret, a dropped ciphertext/public-key binding), the AAD layout or the wire format fails it, because
every v2 grant already published would become unopenable. Invented seed only."""
import pathlib

import pytest

from content.keywrap import (WRAP_SCHEME_V1, WRAP_SCHEME_V2, KeyUnwrapError, derive_recipient_keypair,
                             derive_recipient_keypair_v2, seal_key_to, seal_key_to_v2, unwrap_key_scheme,
                             unwrap_key_v2, wrap_scheme_of)

SEED = bytes(range(32))                      # invented
CTX = b"mnem-content-key:frozen-vector"
BLOB = bytes.fromhex((pathlib.Path(__file__).with_name("keywrap_v2_vector.hex")).read_text().strip())


def test_frozen_v2_ciphertext_still_opens():
    priv, _ = derive_recipient_keypair_v2(SEED)
    assert unwrap_key_v2(BLOB, priv, context=CTX) == b"\x11" * 32
    assert wrap_scheme_of(BLOB) == WRAP_SCHEME_V2 == "x25519+ml-kem-1024/v2"


def test_frozen_v2_is_bound_to_context_and_to_the_recipient():
    priv, _ = derive_recipient_keypair_v2(SEED)
    with pytest.raises(KeyUnwrapError):
        unwrap_key_v2(BLOB, priv, context=b"other")
    other, _ = derive_recipient_keypair_v2(bytes(range(1, 33)))
    with pytest.raises(KeyUnwrapError):
        unwrap_key_v2(BLOB, other, context=CTX)


def test_v1_and_v2_are_not_interchangeable_under_a_recorded_scheme():
    priv2, pub2 = derive_recipient_keypair_v2(SEED)
    priv1, pub1 = derive_recipient_keypair(SEED)
    v1 = seal_key_to(b"k" * 32, pub1, context=b"c")
    v2 = seal_key_to_v2(b"k" * 32, pub2, context=b"c")
    assert unwrap_key_scheme(v1, priv1, scheme=WRAP_SCHEME_V1, context=b"c") == b"k" * 32
    with pytest.raises(KeyUnwrapError):
        unwrap_key_scheme(v1, priv2, scheme=WRAP_SCHEME_V2, context=b"c")     # v1 blob in a v2 leaf
    with pytest.raises(Exception):
        unwrap_key_scheme(v2, priv2, scheme=WRAP_SCHEME_V1, context=b"c")     # v2 blob in a v1 leaf
