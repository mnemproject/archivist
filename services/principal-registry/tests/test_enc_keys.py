"""Per-principal X25519 encryption key — the key a listener's read grant (keywrap) is sealed to."""
import os

import pytest

from principal_registry.registry import KeyRole, PrincipalRegistry, RegistryError


def reg_with(pid="alice", addr="5Alice"):
    r = PrincipalRegistry()
    r.register(pid, [(addr, KeyRole.CONTROL)])
    return r


def test_set_and_get_encryption_key():
    r = reg_with()
    pub = os.urandom(32)
    r.set_encryption_key("alice", pub)
    assert r.encryption_key("alice") == pub


def test_encryption_key_absent_is_none():
    assert reg_with().encryption_key("alice") is None   # registered but no enc key
    assert reg_with().encryption_key("nobody") is None   # unknown principal


def test_set_on_unknown_principal_raises():
    with pytest.raises(RegistryError):
        reg_with().set_encryption_key("bob", os.urandom(32))


def test_bad_length_rejected():
    with pytest.raises(RegistryError):
        reg_with().set_encryption_key("alice", os.urandom(16))


def test_replaceable():
    r = reg_with()
    r.set_encryption_key("alice", os.urandom(32))
    pub2 = os.urandom(32)
    r.set_encryption_key("alice", pub2)
    assert r.encryption_key("alice") == pub2


def test_revoke_clears_encryption_key():
    r = reg_with()
    r.set_encryption_key("alice", os.urandom(32))
    assert r.revoke("alice") is True
    assert r.encryption_key("alice") is None


def test_json_round_trip_includes_enc_key():
    r = reg_with()
    pub = os.urandom(32)
    r.set_encryption_key("alice", pub)
    r2 = PrincipalRegistry.from_json(r.to_json())
    assert r2.encryption_key("alice") == pub
