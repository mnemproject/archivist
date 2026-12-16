"""Phase 2d — the `address` yObj: an ss58 on-chain keypair the operator controls (the addresses/ folder).

Public identity only (key-class + lifecycle); the SECRET that signs for it lives in a credential yObj,
never here. Pure builder, like principal.py/commit.py. The structural tests always run; the schema test
validates the demo yObj against the REAL resolved (base ⊕ address 2.0.0) schema when a yettagam checkout
is present, and skips cleanly otherwise.
"""
import pytest

import _yschema
from content.address import (ADDRESS_FORMATS, ADDRESS_YTYPE, KEY_CLASSES, KEY_SCHEMES, SEALED_ON,
                             STATUSES, SUPERSEDES, address_kuri, build_address)

ADDR = "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY"   # a canonical ss58 (Alice)
PRIOR = "5FHneW46xGXgs5mUiveU4sbTyGBzmstUspZC92UhjJM694ty"  # a prior key (Bob), for rotation


def test_a_minimal_address_has_the_base_and_type_required_fields():
    a = build_address(ADDR)
    assert a["ytype"] == ADDRESS_YTYPE
    assert a["address"] == ADDR
    # base-required (so it validates against the resolved schema)
    for field in ("ytype", "ytype_label", "name", "label", "description", "uuid"):
        assert a[field], field
    # type defaults: substrate-flavoured
    assert a["key_scheme"] == "sr25519"
    assert a["key_class"] == "operational"
    assert a["status"] == "active"
    assert a["address_format"] == "ss58"
    assert a["graph"] == []


def test_name_is_schema_safe_even_for_a_raw_address():
    a = build_address(ADDR)
    import re
    assert re.fullmatch(r"[a-zA-Z0-9_-]+", a["name"])  # base's name pattern


def test_uuid_is_a_deterministic_function_of_the_address():
    assert build_address(ADDR)["uuid"] == build_address(ADDR)["uuid"]
    assert build_address(ADDR)["uuid"] != build_address(PRIOR)["uuid"]


def test_lifecycle_window_is_carried_when_given_and_omitted_otherwise():
    a = build_address(ADDR, valid_from="2026-01-01T00:00:00+00:00", status="active")
    assert a["valid_from"] == "2026-01-01T00:00:00+00:00"
    assert "valid_until" not in a          # not given → omitted, never a null
    b = build_address(ADDR, status="superseded", valid_until="2026-06-01T00:00:00+00:00")
    assert b["status"] == "superseded"
    assert b["valid_until"] == "2026-06-01T00:00:00+00:00"


def test_supersedes_is_an_authoritative_graph_edge_not_a_scalar():
    a = build_address(ADDR, supersedes="addresses/aa/bb/prior.yobj", status="active")
    assert "supersedes" not in a   # the rotation chain is an edge, not a field (schema has no such field)
    edge = next(e for e in a["graph"] if e["predicate"] == SUPERSEDES)
    assert edge["ytype"] == ADDRESS_YTYPE and edge["ytype_label"] == "Address"
    assert edge["yobj"] == "addresses/aa/bb/prior.yobj"
    for k in ("predicate", "ytype", "ytype_label", "yobj", "yobj_label"):  # base edge required set
        assert edge[k]


def test_sealed_on_points_at_a_device():
    a = build_address(ADDR, sealed_on="devices/aa/bb/hwwallet.yobj")
    edge = next(e for e in a["graph"] if e["predicate"] == SEALED_ON)
    assert edge["ytype"] == "/ytypes/device/" and edge["ytype_label"] == "Device"
    assert edge["yobj"] == "devices/aa/bb/hwwallet.yobj"


def test_out_of_vocabulary_enums_are_rejected():
    # jsonschema can't catch these (the schema uses x:enum, a hint) — the builder must
    with pytest.raises(ValueError):
        build_address(ADDR, key_scheme="rsa2048")
    with pytest.raises(ValueError):
        build_address(ADDR, key_class="admin")
    with pytest.raises(ValueError):
        build_address(ADDR, status="expired")
    with pytest.raises(ValueError):
        build_address(ADDR, address_format="base58")
    assert all(s in KEY_SCHEMES for s in ("sr25519", "ed25519"))
    assert set(KEY_CLASSES) == {"control", "operational"}
    assert set(STATUSES) == {"active", "revoked", "superseded"}
    assert "ss58" in ADDRESS_FORMATS


def test_empty_address_is_rejected():
    with pytest.raises(ValueError):
        build_address("")


def test_kuri_is_stable_and_content_addressed():
    a = build_address(ADDR)
    assert address_kuri(a) == address_kuri(build_address(ADDR))
    assert address_kuri(a).startswith("blake3://")


@pytest.mark.skipif(not _yschema.available("address"), reason="yettagam checkout / jsonschema absent")
def test_demo_address_validates_against_the_resolved_schema():
    a = build_address(ADDR, key_class="control", sealed_on="devices/aa/bb/hwwallet.yobj",
                      supersedes="addresses/aa/bb/prior.yobj", valid_from="2026-01-01T00:00:00+00:00")
    _yschema.stamp("address", a)   # ytype_version — content.schema.validate_yobj stamps this in production
    _yschema.validate("address", a)                       # must NOT raise

    # prove the base-required fields are actually enforced by the resolved schema
    import jsonschema
    without_uuid = {k: v for k, v in a.items() if k != "uuid"}
    with pytest.raises(jsonschema.ValidationError):
        _yschema.validate("address", without_uuid)
    without_address = {k: v for k, v in a.items() if k != "address"}
    with pytest.raises(jsonschema.ValidationError):
        _yschema.validate("address", without_address)
