"""`design_namespaces` is the custodian's own approval, whatever rule exists: walled by name, so the mnem-core release
that adds it to REQUEST_KINDS can never open it."""
import pytest

from physical.policy import DECISION_POLICY_LOCAL_TYPE, NON_DELEGABLE_KINDS, build_policy, is_non_delegable
from physical.requests import REQUEST_KINDS
from physical.standing_rules import STANDING_MAY

ASK = {"kind": "design_namespaces", "target": "/acme", "params": {}}


def test_a_design_is_a_request_kind_and_no_rule_may_name_it():
    """`decision_policy`'s kinds are REQUEST_KINDS less the wall, so the kind being a real one is what makes this a test."""
    assert "design_namespaces" in REQUEST_KINDS
    assert "design_namespaces" not in DECISION_POLICY_LOCAL_TYPE["schema"]["properties"]["kind"]["x:enum"]


def test_no_standing_rule_reaches_a_design():
    assert "design_namespaces" in NON_DELEGABLE_KINDS and is_non_delegable(ASK)
    assert "design_namespaces" not in STANDING_MAY


def test_no_policy_can_be_written_for_it():
    with pytest.raises(ValueError, match="non-delegable"):
        build_policy("design_namespaces", "5Alice", effect="allow", created_at="2026-12-22T00:00:00Z")
