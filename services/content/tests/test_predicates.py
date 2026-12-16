"""Phase 3c — the closed edge-predicate vocabulary.

`base.graph[].predicate` is a CLOSED, validator-enforced enum (yettagam 4.1.0). Edges in an immutable,
content-addressed yObj must use a known predicate — a typo'd `custody:storedOnn` would otherwise pass
validation and corrupt the yObj forever. `validate_graph_predicates` is the write-path gate: it rejects
an unknown predicate BEFORE sealing. The enum is embedded (production nodes have no yettagam checkout);
a drift-guard test asserts the embedded set equals the real base schema's enum when the checkout exists.
"""
import json
import os

import pytest

from content.predicates import (CLOSED_PREDICATES, INFRA_PREDICATES, UnknownPredicate,
                                 validate_graph_predicates)

# Honour YETTAGAM_CHECKOUT (as ops/mirror-schema.py does), so the drift guard reads the checkout the bundle
# was mirrored from rather than whatever branch the default checkout happens to be parked on.
_CHECKOUT = os.environ.get("YETTAGAM_CHECKOUT", os.path.expanduser("~/Projects/yettagam-net-website"))
BASE_YTYPE = os.path.join(_CHECKOUT, "ytypes", "base", "latest.ytype")


def _edge(predicate):
    return {"predicate": predicate, "ytype": "/ytypes/device/", "ytype_label": "Device",
            "yobj": "/devices/x.yobj", "yobj_label": "x"}


def test_known_predicates_pass():
    yobj = {"graph": [_edge("custody:storedOn"), _edge("identity:controls"), _edge("spatial:within")]}
    validate_graph_predicates(yobj)   # must not raise


def test_unknown_predicate_rejected():
    with pytest.raises(UnknownPredicate, match="custody:storedOnn"):
        validate_graph_predicates({"graph": [_edge("custody:storedOnn")]})   # the classic typo


def test_freetext_predicate_rejected():
    with pytest.raises(UnknownPredicate):
        validate_graph_predicates({"graph": [_edge("stored_on")]})   # the old free-text form is gone


def test_no_graph_is_fine():
    validate_graph_predicates({"ytype": "/ytypes/device/"})   # no edges → nothing to check
    validate_graph_predicates({"graph": []})


def test_infra_predicates_are_a_subset():
    assert INFRA_PREDICATES <= CLOSED_PREDICATES
    assert "custody:sealedOn" in INFRA_PREDICATES and "identity:controls" in INFRA_PREDICATES
    assert "spatial:within" in CLOSED_PREDICATES   # `within` reuses the spatial namespace


def test_the_builders_use_only_closed_predicates():
    """address.py / credential.py author edges with these predicates — all must be in the closed enum."""
    from content import address, credential
    for p in (address.SEALED_ON, address.SUPERSEDES, credential.SEALED_ON, credential.STORED_ON):
        assert p in CLOSED_PREDICATES


@pytest.mark.skipif("YETTAGAM_CHECKOUT" not in os.environ and not os.path.exists(BASE_YTYPE),
                    reason="yettagam schema checkout not present")
def test_embedded_enum_matches_base_schema():
    """Drift guard: the embedded closed set MUST equal base's real `graph[].predicate` enum (4.1.0).

    Skips only when no checkout was named and the default is absent; a YETTAGAM_CHECKOUT that names a
    missing path fails, so a typo cannot turn the guard into a quiet skip."""
    assert os.path.exists(BASE_YTYPE), f"YETTAGAM_CHECKOUT names no base schema: {BASE_YTYPE}"
    base = json.load(open(BASE_YTYPE))
    real = set(base["schema"]["properties"]["graph"]["items"]["properties"]["predicate"]["enum"])
    assert CLOSED_PREDICATES == real
