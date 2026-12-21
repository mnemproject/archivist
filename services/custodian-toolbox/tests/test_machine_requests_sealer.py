"""`asker_sealer` against a REAL principal book (the `bootstrap` correspondence-delivery stack: a real Databook over a
real Archiver, a chained-mnembook double, the principal read from chain at its current root, opened fresh), never a
stub of the seal step. What it must hold: sealed to the asker's VERIFIED `enc_key` only, bound to the ask's uuid."""
from __future__ import annotations

import importlib.util
import pathlib
from types import SimpleNamespace

import pytest

from content import machinerequestpackets as mrp
from content.keywrap import generate_recipient_keypair, unwrap_key
from custodian_toolbox import machine_requests_ask as mra

_P = pathlib.Path(__file__).resolve().parents[2] / "bootstrap" / "tests" / "test_correspondence_delivery.py"
_spec = importlib.util.spec_from_file_location("_cd_helpers", _P)
cd = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cd)


def _sealer(tmp_path, principal_leaf, *, channels=None, verify=cd._verify):
    stack = cd._Stack(tmp_path, channels if channels is not None else {cd.OPERATOR: cd.PC})
    if principal_leaf is not None:
        stack.seed_principal(principal_leaf)
    return mra.asker_sealer(SimpleNamespace(stack=stack), verify=verify)


def test_it_seals_to_the_verified_enc_key_and_only_the_ask_can_open_it(tmp_path):
    priv, pub = generate_recipient_keypair()
    seal = _sealer(tmp_path, cd._principal(pub.hex()))
    sealed = seal(cd.OPERATOR, "uuid-1", b'{"requests":[]}')
    assert sealed
    assert unwrap_key(bytes.fromhex(sealed), priv, context=mrp.seal_context("uuid-1")) == b'{"requests":[]}'
    with pytest.raises(Exception):                                  # bound to THIS ask's uuid
        unwrap_key(bytes.fromhex(sealed), priv, context=mrp.seal_context("uuid-2"))


def test_an_unverified_principal_is_never_sealed_to(tmp_path):
    _, pub = generate_recipient_keypair()
    seal = _sealer(tmp_path, cd._principal(pub.hex()), verify=lambda *_: False)
    assert seal(cd.OPERATOR, "uuid-1", b"x") is None


def test_an_asker_with_no_principal_channel_gets_nothing(tmp_path):
    _, pub = generate_recipient_keypair()
    seal = _sealer(tmp_path, cd._principal(pub.hex()), channels={})
    assert seal(cd.OPERATOR, "uuid-1", b"x") is None


def test_an_asker_who_is_not_a_cosigned_address_of_the_principal_gets_nothing(tmp_path):
    _, pub = generate_recipient_keypair()
    seal = _sealer(tmp_path, cd._principal(pub.hex(), address="5Other"), channels={cd.OPERATOR: cd.PC})
    assert seal(cd.OPERATOR, "uuid-1", b"x") is None


def test_a_principal_without_a_book_gets_nothing(tmp_path):
    seal = _sealer(tmp_path, None)                                  # channel known, nothing seeded
    assert seal(cd.OPERATOR, "uuid-1", b"x") is None


# ---- N3b: sealed to the asker's RECORD (v2 to a PQ-native asker, never v1) ---------------------------------------

def _pq_principal():
    """A PQ-native asker (throwaway seed): its principal (enc_key + one PQ-seed hybrid entry), and its PQ-seed bundle."""
    import os

    from mnem_core.keywrap import ENC_KEY_SCHEME_HYBRID
    from mnem_core.pq_seed import ENC_DERIVATION_PQ_SEED, derive_pq_identity
    from mnem_core.recipient_keys import bundle_from_pq_seed
    seed = os.urandom(32)
    ident = derive_pq_identity(seed)
    p = cd._principal(ident.x25519_public.hex())
    p["enc_keys"] = [{"scheme": ENC_KEY_SCHEME_HYBRID, "key": ident.public_bundle.hex(),
                      "derivation": ENC_DERIVATION_PQ_SEED}]
    return p, bundle_from_pq_seed(seed)


def test_a_pq_native_asker_gets_a_v2_envelope_the_room_opens_with_unwrap_key_any(tmp_path):
    from content.keywrap import WRAP_SCHEME_V2, unwrap_key_any, wrap_scheme_of
    principal, bundle = _pq_principal()
    sealed = _sealer(tmp_path, principal)(cd.OPERATOR, "uuid-1", b'{"requests":[]}')
    assert sealed and wrap_scheme_of(bytes.fromhex(sealed)) == WRAP_SCHEME_V2
    assert unwrap_key_any(bytes.fromhex(sealed), bundle, context=mrp.seal_context("uuid-1")) == b'{"requests":[]}'


def test_a_pq_native_asker_is_never_sealed_v1(tmp_path, monkeypatch):
    from mnem_core import keywrap

    def boom(*a, **k):
        raise ImportError("no ML-KEM in this build")
    monkeypatch.setattr(keywrap, "seal_key_to_v2", boom)
    principal, _ = _pq_principal()
    assert _sealer(tmp_path, principal)(cd.OPERATOR, "uuid-1", b"x") is None
