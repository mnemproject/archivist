"""Throwaway recipients for the post-quantum sealer tests (build plan N3b). Every seed is generated at run time.

- `pq_recipient()`: a PQ-native recipient record (`enc_key` + one PQ-seed hybrid entry) and the 96-byte bundle from
  its PQ seed, which opens v1 and v2 alike;
- `v1_recipient()`: a record with only an X25519 `enc_key`, and its 32-byte private key;
- `no_mlkem(monkeypatch)`: make every v2 seal fail, as a build without ML-KEM would.
"""
from __future__ import annotations

import os


def pq_recipient():
    from mnem_core.keywrap import ENC_KEY_SCHEME_HYBRID
    from mnem_core.pq_seed import ENC_DERIVATION_PQ_SEED, derive_pq_identity
    from mnem_core.recipient_keys import bundle_from_pq_seed
    seed = os.urandom(32)
    ident = derive_pq_identity(seed)
    record = {"enc_key": ident.x25519_public.hex(),
              "enc_keys": [{"scheme": ENC_KEY_SCHEME_HYBRID, "key": ident.public_bundle.hex(),
                            "derivation": ENC_DERIVATION_PQ_SEED}]}
    return record, bundle_from_pq_seed(seed)


def v1_recipient():
    from mnem_core.keywrap import generate_recipient_keypair
    priv, pub = generate_recipient_keypair()
    return {"enc_key": pub.hex()}, priv


def no_mlkem(monkeypatch):
    from mnem_core import keywrap

    def boom(*a, **k):
        raise ImportError("no ML-KEM in this build")
    monkeypatch.setattr(keywrap, "seal_key_to_v2", boom)
