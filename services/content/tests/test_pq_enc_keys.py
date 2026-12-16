"""PQ plan Q1.2 (P3a): publishing an identity's hybrid public key as a principal `enc_keys[]` entry (YIP-0038)."""
from __future__ import annotations

import hashlib
import json
import pathlib

import pytest

from content.keywrap import (ENC_DERIVATION, ENC_DERIVATION_MLKEM, ENC_KEY_SCHEME_HYBRID, derive_recipient_keypair,
                             derive_recipient_keypair_v2, hybrid_enc_key_entry, seal_key_to_v2, unwrap_key_scheme,
                             WRAP_SCHEME_V2)
from content.principal import build_principal

VEC = json.loads((pathlib.Path(__file__).parent / "pq_enc_derivation_vector.json").read_text())
SEED = bytes.fromhex(VEC["seed_hex"])


def test_frozen_vector_is_what_every_implementation_must_derive():
    priv, pub = derive_recipient_keypair_v2(SEED)
    assert pub[:32].hex() == VEC["x25519_public_hex"]
    assert derive_recipient_keypair(SEED)[1].hex() == VEC["x25519_public_hex"]      # v1 key is the X25519 half
    assert hashlib.sha256(pub[32:]).hexdigest() == VEC["mlkem_public_sha256"]
    assert pub[32:48].hex() == VEC["mlkem_public_prefix_hex"]
    assert (len(pub), len(priv)) == (VEC["hybrid_public_len"], VEC["private_len"])
    assert hashlib.sha256(priv[32:]).hexdigest() == VEC["mlkem_seed_sha256"]
    assert ENC_DERIVATION_MLKEM == VEC["derivation_mlkem"] and ENC_DERIVATION == VEC["derivation_x25519"]


def test_entry_shape_and_that_the_published_key_receives_a_v2_grant():
    entry = hybrid_enc_key_entry(SEED, enc_key_hex=VEC["x25519_public_hex"], added_at="2026-12-06T00:00:00Z")
    assert entry == {"scheme": ENC_KEY_SCHEME_HYBRID, "key": derive_recipient_keypair_v2(SEED)[1].hex(),
                     "derivation": ENC_DERIVATION_MLKEM, "added_at": "2026-12-06T00:00:00Z"}
    assert len(bytes.fromhex(entry["key"])) == 1600
    priv, _ = derive_recipient_keypair_v2(SEED)
    blob = seal_key_to_v2(b"k" * 32, bytes.fromhex(entry["key"]), context=b"c")
    assert unwrap_key_scheme(blob, priv, scheme=WRAP_SCHEME_V2, context=b"c") == b"k" * 32


def test_an_enc_key_not_derived_from_the_seed_is_refused():
    with pytest.raises(ValueError, match="not derived"):
        hybrid_enc_key_entry(SEED, enc_key_hex="00" * 32)


def test_build_principal_carries_enc_keys_and_the_principal_still_validates_strictly():
    from content.schema import validate_yobj
    entry = hybrid_enc_key_entry(SEED, enc_key_hex=VEC["x25519_public_hex"])
    p = build_principal("addr", "person", {"addr": "ab"}, algo="sr25519", enc_key=VEC["x25519_public_hex"],
                        enc_keys=[entry])
    assert p["enc_keys"] == [entry] and p["enc_key"] == VEC["x25519_public_hex"]
    validate_yobj(p, strict=True)
    old = build_principal("addr", "person", {"addr": "ab"}, algo="sr25519", enc_key=VEC["x25519_public_hex"])
    assert "enc_keys" not in old                      # a principal built without it is unchanged
    validate_yobj(old, strict=True)
    with pytest.raises(ValueError):
        build_principal("addr", "person", {"addr": "ab"}, enc_keys=[{"scheme": "x25519"}])
