"""B1 (docs/organization-build-plan.md): the `register_machine` request kind — POINTER-ONLY, the `update_whoami`
pattern. The request book is public, so the leaf carries only the machine name, the bundle's path in the
person's own principal book and its sha256; the spec and fingerprint never ride it. Non-delegable for now:
every new machine prompts until the toolbox checks O6 itself. M1 (O16): `add_machine_address`, the same pointer
shape for one new address on an existing machine."""
import pytest

from content.directory_machine import build_machine_bundle, bundle_path, bundle_sha256
from physical.policy import NON_DELEGABLE_KINDS, DECISION_POLICY_LOCAL_TYPE, is_non_delegable
from physical.requests import REQUEST_KINDS, REQUEST_LOCAL_TYPE, build_request

PERSON = "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY"
LAPTOP = "5FLSigC9HGRKVhB9FiEo4Y3koPsNmBmLJbpXg2mp1hXcS59Y"
AT = "2026-12-06T10:00:00Z"
DIGEST = "a" * 64


def _params(**over):
    p = {"machine": "laptop", "bundle_path": "/machines/pending/laptop.json", "bundle_sha256": DIGEST}
    p.update(over)
    return p


def _req(params, target=PERSON, requester=PERSON, **kw):
    return build_request("register_machine", target, requester, created_at=AT, params=params, **kw)


def test_the_kind_is_listed_and_non_delegable():
    assert "register_machine" in REQUEST_KINDS
    assert "register_machine" in REQUEST_LOCAL_TYPE["schema"]["properties"]["kind"]["x:enum"]
    assert "register_machine" in NON_DELEGABLE_KINDS
    assert "register_machine" not in DECISION_POLICY_LOCAL_TYPE["schema"]["properties"]["kind"]["x:enum"]
    assert is_non_delegable(_req(_params()))


def test_builds_from_a_real_bundle():
    bundle = build_machine_bundle(PERSON, machine="laptop", addresses=[{"address": LAPTOP, "signature": "ab" * 64}],
                                 spec={"os": "macOS", "os_version": "15.2", "cores": 10}, fingerprint="9f" * 32,
                                 nonce="0123456789abcdef" * 2, main=True)
    r = _req({"machine": "laptop", "bundle_path": bundle_path("laptop"), "bundle_sha256": bundle_sha256(bundle)})
    assert r["kind"] == "register_machine" and r["target"] == PERSON
    assert set(r["params"]) == {"machine", "bundle_path", "bundle_sha256"}
    leaf = repr(r)
    assert "macOS" not in leaf and "9f" * 32 not in leaf and LAPTOP not in leaf   # nothing of the bundle
    assert _req(_params(), requester=LAPTOP)["requester"] == LAPTOP   # who may file is the fulfilment's check


@pytest.mark.parametrize("extra", [{"spec": {"os": "macOS"}}, {"fingerprint": "salted:ab12"},
                                   {"machine_address": LAPTOP}, {"agents": []}, {"main": True}])
def test_the_bundle_never_rides_the_public_leaf(extra):
    with pytest.raises(ValueError, match="unknown field"):
        _req(dict(_params(), **extra))


@pytest.mark.parametrize("params, match", [
    (None, "params is an object"),
    ({"machine": "laptop"}, "missing"),
    (_params(machine="Laptop"), "name"),
    (_params(bundle_path="/machines/pending/studio.json"), "bundle_path"),          # another machine's bundle
    (_params(bundle_path="/machines/pending/laptop.yobj"), "bundle_path"),
    (_params(bundle_path="/identity.proposed.json"), "bundle_path"),
    (_params(bundle_path="machines/pending/laptop.json"), "bundle_path"),
    (_params(bundle_path="/machines/pending/../laptop.json"), "bundle_path"),
    (_params(bundle_path=7), "bundle_path"),
    (_params(bundle_sha256="A" * 64), "sha256"),
    (_params(bundle_sha256="a" * 63), "sha256"),
    (_params(bundle_sha256=5), "sha256"),
])
def test_params_are_closed_and_pointer_shaped(params, match):
    with pytest.raises(ValueError, match=match):
        _req(params)


def test_target_is_the_persons_address():
    with pytest.raises(ValueError, match="target"):
        _req(_params(), target="alice")


# ---- add_machine_address (M1) ------------------------------------------------------------------------------------

def _add(params, target=PERSON, requester=PERSON):
    return build_request("add_machine_address", target, requester, created_at=AT, params=params)


def _aparams(**over):
    p = {"machine": "laptop", "bundle_path": "/machines/pending/add-address/laptop.json", "bundle_sha256": DIGEST}
    p.update(over)
    return p


def test_add_machine_address_is_listed_non_delegable_and_pointer_only():
    assert "add_machine_address" in REQUEST_KINDS and "add_machine_address" in NON_DELEGABLE_KINDS
    assert "add_machine_address" not in DECISION_POLICY_LOCAL_TYPE["schema"]["properties"]["kind"]["x:enum"]
    r = _add(_aparams())
    assert is_non_delegable(r) and r["target"] == PERSON
    for bad, match in [({"address": LAPTOP}, "unknown field"), ({"signature": "ab"}, "unknown field")]:
        with pytest.raises(ValueError, match=match):
            _add(dict(_aparams(), **bad))
    for params, match in [(_aparams(bundle_path="/machines/pending/laptop.json"), "bundle_path"),   # a machine's
                          (_aparams(bundle_path="/machines/pending/add-address/studio.json"), "bundle_path"),
                          (_aparams(bundle_sha256="A" * 64), "sha256"), ({"machine": "laptop"}, "missing"),
                          (None, "params is an object")]:
        with pytest.raises(ValueError, match=match):
            _add(params)
    with pytest.raises(ValueError, match="target"):
        _add(_aparams(), target="alice")


# ---- 1.22.0 (O18): owner, kind and a department's machine -------------------------------------------------------

def test_the_request_type_is_1_22_0_and_adds_no_property_or_vocabulary():
    assert REQUEST_LOCAL_TYPE["$version"] == "1.24.0"          # 1.24.0: + decline_machine_deposit (VA8)
    assert "owner" not in REQUEST_LOCAL_TYPE["schema"]["properties"]            # params ride the existing object


def test_a_person_machine_may_name_a_kind_and_itself_as_owner():
    r = _req(_params(kind="cloud_vm", owner={"person": PERSON}))
    assert r["params"]["kind"] == "cloud_vm" and r["params"]["owner"] == {"person": PERSON}
    assert _req(_params(kind="workstation"))["target"] == PERSON


def test_a_department_machine_names_the_department_path_as_target_and_owner():
    r = _req(_params(owner={"department": "/finance/accounts"}, kind="cloud_run"), target="/finance/accounts")
    assert r["target"] == "/finance/accounts" and r["params"]["owner"] == {"department": "/finance/accounts"}
    assert is_non_delegable(r)


@pytest.mark.parametrize("params, target, match", [
    (_params(owner={"department": "/finance"}), PERSON, "department's path as its target"),   # person target + dept owner
    (_params(owner={"department": "/finance"}), "/hr", "department's path as its target"),
    (_params(owner={"person": LAPTOP}), PERSON, "target person"),
    (_params(owner={"person": PERSON, "department": "/finance"}), PERSON, "never both"),
    (_params(owner={}), PERSON, "never both"),
    (_params(owner="finance"), PERSON, "never both"),
    (_params(owner={"department": PERSON}), PERSON, "owner"),                     # an address is not a department
    (_params(owner={"department": "finance"}), "finance", "owner"),
    (_params(kind="mainframe"), PERSON, "kind"),
    (_params(owner={"department": "/finance"}, extra=1), "/finance", "unknown field"),
    (_params(), "/finance", "ss58"),                                              # a path target with no owner
])
def test_owner_and_kind_are_closed(params, target, match):
    with pytest.raises(ValueError, match=match):
        _req(params, target=target)
