"""Slice 1: build_service — a running node/process (the services/ folder), the sole owner of node-role.
A schema-valid /ytypes/service/ (1.1.0): required service_kind, base fields incl. uuid, a custody:runsOn
edge to its device. Validates against the REAL resolved (base ⊕ service) schema when a checkout is present."""
import pytest

import _yschema
from content.record_vocab import check_record_vocabulary, vocabulary_checker, vocabulary_refusal
from content.service import (RUNS_ON, SERVICE_KINDS, SERVICE_YTYPE, STATUSES, build_service,
                             check_service_record, service_kuri, service_record_refusal)

DEVICE = "mnem://INV/objects/devices/aa/bb/host-1.yobj"


def test_shape_and_required_base_fields():
    s = build_service("validator", runs_on=DEVICE, peer_id="12D3KooWabc", endpoint="1.2.3.4:30333")
    assert s["ytype"] == SERVICE_YTYPE and s["service_kind"] == "validator" and s["status"] == "active"
    assert s["peer_id"] == "12D3KooWabc" and s["endpoint"] == "1.2.3.4:30333"
    for f in ("ytype", "ytype_label", "name", "label", "description", "uuid", "graph"):
        assert f in s                                            # base-required carried (incl. uuid)


def test_runs_on_is_a_graph_edge():
    s = build_service("index", runs_on=DEVICE)
    preds = {(e["predicate"], e["yobj"]) for e in s["graph"]}
    assert (RUNS_ON, DEVICE) in preds                           # custody:runsOn -> the device


def test_serves_channels_is_a_scalar_list_not_edges():
    s = build_service("media", serves_channels=[1, 7])
    assert s["serves_channels"] == [1, 7] and s["graph"] == []  # membership is a field, not an edge


def test_rejects_out_of_vocabulary_kind_and_status():
    with pytest.raises(ValueError):
        build_service("notakind")
    with pytest.raises(ValueError):
        build_service("validator", status="bogus")


def test_the_three_audited_roles_build():
    """The roles a live audit of the estate found running with no honest label in the vocabulary. A
    record is the sole authoritative home of node-role, so these have to be sayable — forcing them into
    `coordinator`/`worker`/`other` would write a claim that is simply false."""
    for kind in ("toolbox", "chain-relay", "custodian-signer"):
        s = build_service(kind, endpoint="10.0.0.1:8080")
        assert s["service_kind"] == kind and s["ytype"] == SERVICE_YTYPE


def test_the_DRIVE_role_builds():
    """mnembyte, the mnem drive (2026-10-31): a service that takes files into a book's folder and serves
    them to link holders, as its own seat. Not a gateway (key holders) and not storage (holds nothing)."""
    s = build_service("drive", endpoint="https://mnembyte.example.net")
    assert s["service_kind"] == "drive" and "drive" in SERVICE_KINDS


def test_the_vocabulary_only_ever_GREW():
    """ADD, never replace. Every one of these is written across live records (chain deployments file
    validators and archive nodes); dropping one would not tidy the vocabulary, it would make records
    already in books unwritable."""
    assert set(SERVICE_KINDS) >= {"validator", "light", "bootnode", "archive", "rpc", "gateway",
                                  "coordinator", "index", "media", "intelligence", "backup", "build",
                                  "worker", "storage", "other"}
    assert set(STATUSES) >= {"active", "inactive", "degraded"}


def test_a_service_can_say_it_was_RETIRED():
    """The same fix one field over. `physical.commission.decommission` tears a resource down and then
    files the record with its type's terminal status; the repo's word for that is `retired` everywhere
    else, and this tuple had no retirement word at all — so a walled vocabulary made retiring a service
    raise AFTER the delete had run. `inactive` is NOT the same claim: it invites a restart."""
    assert "retired" in STATUSES
    assert build_service("chain-relay", status="retired")["status"] == "retired"
    assert service_record_refusal({"service_kind": "toolbox", "status": "retired"}) is None


def test_builder_and_wall_are_ONE_checker():
    """`build_service` does not enforce the vocabularies itself — it calls the same `service_record_refusal`
    the file-time hook calls. That is the #506 shape: one implementation consulted at both moments, so the
    wall cannot end up in a different place from the rule."""
    assert vocabulary_checker(SERVICE_YTYPE) is service_record_refusal
    bogus = {**build_service("validator"), "service_kind": "notakind"}
    assert service_record_refusal(bogus) == vocabulary_refusal(bogus)      # the same answer, both ways in
    for raise_it in (check_service_record, check_record_vocabulary):
        with pytest.raises(ValueError):
            raise_it(bogus)


def test_the_checker_reads_a_RECORD_not_the_builder_arguments():
    """It is a record-level predicate, so it applies to a dict that never went through the builder — which
    is the only reason it can serve as the file-time wall at all."""
    assert service_record_refusal({"ytype": SERVICE_YTYPE, "service_kind": "index"}) is None   # no status: optional
    assert service_record_refusal({"service_kind": "index", "status": "Active"}) is not None   # a capital letter
    assert service_record_refusal({"service_kind": "validator", "chain_lifecycle": "sometimes"}) is not None
    # `controls` is documented BY THE TYPE as an open UI hint ("not enforced; a site may surface its own
    # control names"), so it is deliberately not a closed vocabulary here.
    assert service_record_refusal({"service_kind": "rpc", "controls": ["fly"]}) is None


def test_an_unregistered_ytype_is_UNAFFECTED():
    """The hook is opt-in per type: a record whose ytype declares no checker passes through untouched.
    Registration is deliberate, because a file-time content rule wedges records that already carry the
    refused value."""
    assert vocabulary_checker("/ytypes/device/") is None
    assert vocabulary_refusal({"ytype": "/ytypes/device/", "device_kind": "notakind"}) is None
    assert vocabulary_refusal({"device_kind": "notakind"}) is None          # no ytype at all: no checker


def test_uuid_is_deterministic():
    a = build_service("validator", peer_id="12D3KooWabc")
    b = build_service("validator", peer_id="12D3KooWabc")
    assert a["uuid"] == b["uuid"] and a == b                    # reproducible bytes


def test_kuri_is_blake3():
    assert service_kuri(build_service("rpc")).startswith("blake3://")


@pytest.mark.skipif(not _yschema.available("service"), reason="no yettagam checkout / jsonschema")
def test_validates_against_real_service_schema():
    s = build_service("validator", runs_on=DEVICE, peer_id="12D3KooWabc",
                      endpoint="1.2.3.4:30333", serves_channels=[1])
    _yschema.stamp("service", s)   # ytype_version — content.schema.validate_yobj stamps this in production
    _yschema.validate("service", s)
