"""Slice 1: build_device — a machine/peripheral the deployment runs on (the devices/ folder). A schema-valid
/ytypes/device/ (1.0.0), which inherits hardware → base (a TWO-level chain), so a valid device must satisfy
base ⊕ hardware ⊕ device. Required device_kind, base fields incl. uuid, a spatial:within edge to a location.
Validates against the REAL fully-resolved schema (multi-level) when a checkout is present."""
import pytest

import _yschema
from content.device import DEVICE_YTYPE, WITHIN, build_device, device_kuri

LOC = "mnem://INV/objects/locations/1c/77/studio.yobj"


def test_shape_and_required_base_and_hardware_fields():
    d = build_device("compute_host", within=LOC, hostname="studio-mac", os="macOS 15",
                     make="Apple", model="Mac15,6", serial_number="C02ABC", connection_interface="Thunderbolt")
    assert d["ytype"] == DEVICE_YTYPE and d["device_kind"] == "compute_host" and d["status"] == "active"
    assert d["hostname"] == "studio-mac" and d["serial_number"] == "C02ABC"
    for f in ("ytype", "ytype_label", "name", "label", "description", "uuid", "graph"):
        assert f in d                                            # base-required carried (incl. uuid)


def test_within_is_a_graph_edge():
    d = build_device("compute_host", within=LOC)
    preds = {(e["predicate"], e["yobj"]) for e in d["graph"]}
    assert (WITHIN, LOC) in preds                               # spatial:within -> the location


def test_key_custody_device():
    d = build_device("key_custody", make="Yubico", model="YubiKey 5", secure_element="present")
    assert d["device_kind"] == "key_custody" and d["secure_element"] == "present"


def test_rejects_out_of_vocabulary_enums():
    for bad in (lambda: build_device("notakind"),
                lambda: build_device("compute_host", status="bogus"),
                lambda: build_device("compute_host", provider="nope"),
                lambda: build_device("compute_host", connection_interface="USB-C")):
        with pytest.raises(ValueError):
            bad()


def test_uuid_is_deterministic():
    a = build_device("compute_host", serial_number="C02ABC")
    b = build_device("compute_host", serial_number="C02ABC")
    assert a["uuid"] == b["uuid"] and a == b


def test_kuri_is_blake3():
    assert device_kuri(build_device("peripheral")).startswith("blake3://")


@pytest.mark.skipif(not _yschema.available("device"), reason="no yettagam checkout / jsonschema")
def test_validates_against_real_device_schema_full_chain():
    # device -> hardware -> base: the resolver must walk the FULL chain (base requires uuid)
    d = build_device("compute_host", within=LOC, hostname="studio-mac",
                     make="Apple", model="Mac15,6", serial_number="C02ABC",
                     connection_interface="Thunderbolt", manufactured_year=2024)
    _yschema.stamp("device", d)   # ytype_version — content.schema.validate_yobj stamps this in production
    _yschema.validate("device", d)
