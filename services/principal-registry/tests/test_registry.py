import pytest

from principal_registry.registry import KeyRole, PrincipalRegistry, RegistryError


def reg_with_p():
    r = PrincipalRegistry()
    r.register("P1", [("5ctl", KeyRole.CONTROL), ("5op", KeyRole.OPERATIONAL)])
    return r


def test_register_and_lookup():
    r = reg_with_p()
    assert r.principal_of("5ctl") == "P1"
    assert r.principal_of("5op") == "P1"
    assert r.principal_of("5unknown") is None
    assert r.is_control_key("5ctl") is True
    assert r.is_control_key("5op") is False
    assert r.control_keys("P1") == ["5ctl"]


def test_uniqueness_index_rejects_shared_address():
    r = reg_with_p()
    with pytest.raises(RegistryError):
        r.register("P2", [("5ctl", KeyRole.CONTROL)])  # 5ctl already owned by P1
    with pytest.raises(RegistryError):
        r.add_key("P1", "5op", KeyRole.CONTROL)  # 5op already owned


def test_register_duplicate_principal_rejected():
    r = reg_with_p()
    with pytest.raises(RegistryError):
        r.register("P1", [("5new", KeyRole.CONTROL)])


def test_register_requires_a_key():
    r = PrincipalRegistry()
    with pytest.raises(RegistryError):
        r.register("P1", [])


def test_authorizes_grant_only_for_same_principal_control_key():
    r = PrincipalRegistry()
    # P1 owns the target's key (5target) + a control key (5ctl); P2 is a different principal.
    r.register("P1", [("5target", KeyRole.OPERATIONAL), ("5ctl", KeyRole.CONTROL)])
    r.register("P2", [("5other_ctl", KeyRole.CONTROL)])
    assert r.authorizes_grant("5ctl", "5target") is True          # control key of the same principal
    assert r.authorizes_grant("5other_ctl", "5target") is False   # control key of a DIFFERENT principal
    assert r.authorizes_grant("5target", "5target") is False       # operational key can't authorize
    assert r.authorizes_grant("5ctl", "5unregistered") is False    # target principal unknown


def test_add_key_then_visible():
    r = reg_with_p()
    r.add_key("P1", "5ctl2", KeyRole.CONTROL)
    assert r.control_keys("P1") == ["5ctl", "5ctl2"]
    assert r.principal_of("5ctl2") == "P1"


def test_revoke_frees_addresses_and_blocks_consent():
    r = reg_with_p()
    assert r.revoke("P1") is True
    assert r.principal_of("5ctl") is None  # freed
    assert r.is_revoked("P1") is True
    assert r.authorizes_grant("5ctl", "5op") is False  # no longer active
    assert r.revoke("P1") is False  # second revoke is a no-op


def test_add_key_to_unknown_principal_rejected():
    r = PrincipalRegistry()
    with pytest.raises(RegistryError):
        r.add_key("ghost", "5x", KeyRole.CONTROL)


def test_json_roundtrip_preserves_owner_and_roles():
    r = reg_with_p()
    r.add_key("P1", "5ctl2", KeyRole.CONTROL)
    restored = PrincipalRegistry.from_json(r.to_json())
    assert restored.principal_of("5ctl") == "P1"
    assert restored.is_control_key("5ctl2") is True
    assert restored.authorizes_grant("5ctl", "5op") is True
    # uniqueness still enforced after restore
    with pytest.raises(RegistryError):
        restored.register("P2", [("5op", KeyRole.OPERATIONAL)])
