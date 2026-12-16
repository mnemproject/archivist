"""Slice 1: make_yobj — the single creation entry point over all seven builders. Short or canonical ytype,
fields forwarded to the right builder, unknown ytype rejected. (Validation is the slice-2 gate.)"""
import pytest

from content.factory import BUILDERS, builders, make_yobj


def test_builds_each_registered_type_canonically_and_short():
    assert make_yobj("service", service_kind="validator")["ytype"] == "/ytypes/service/"
    assert make_yobj("/ytypes/device/", device_kind="compute_host")["ytype"] == "/ytypes/device/"
    assert make_yobj("storage", storage_kind="harddisk")["storage_kind"] == "harddisk"
    p = make_yobj("principal", principal_id="p1", principal_kind="person", signatures={"5Addr": "ab"})
    assert p["principal_id"] == "p1"


def test_all_seven_inventory_folders_have_a_builder():
    # every inventory folder has a builder (subset — make_yobj also builds non-inventory types now)
    want = {"principal", "address", "storage", "location", "credential", "service", "device"}
    assert want <= {b.strip("/").split("/")[-1] for b in builders()}


def test_project_mode_types_have_builders():
    have = {b.strip("/").split("/")[-1] for b in builders()}
    assert {"north_star", "milestone", "skill"} <= have
    assert make_yobj("north_star", outcome="ship it")["ytype"] == "/ytypes/north_star/"
    assert make_yobj("milestone", target="script lock")["ytype"] == "/ytypes/milestone/"
    assert make_yobj("skill", name="frontend-slides", entrypoint="SKILL.md")["ytype"] == "/ytypes/skill/"


def test_whoami_type_has_a_builder():
    # YIP-0021 operator operational identity — dispatched through the same registry
    assert "/ytypes/whoami/" in builders()
    w = make_yobj("whoami", operator_address="5Op", enc_public_hex="ab" * 32,
                  principal_book={"uuid": "b1", "channel": 4},
                  custodian={"address": "5C", "principal_book": "cpb", "request_book": "rb",
                             "request_channel": 4, "index_url": "https://idx"},
                  deployment={"name": "dep", "genesis": "0x0", "rpc": "wss://r",
                              "media": "https://m", "content_index": "https://ci"},
                  projects=[], updated_at="2026-07-14T05:00:00Z")
    assert w["ytype"] == "/ytypes/whoami/"


def test_unknown_ytype_raises():
    with pytest.raises(ValueError, match="no builder"):
        make_yobj("painting", foo=1)               # a subject type is NOT inventory infrastructure


def test_builder_validation_errors_propagate():
    with pytest.raises(ValueError):
        make_yobj("service", service_kind="notakind")   # the builder's x:enum guard still fires
