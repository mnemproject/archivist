"""The `restore` request kind and the `seated` rule principal (docs/intake-restore-lane-plan.md, PR 2).

Each test names the mutant it kills: an open params shape (a request naming an enc key), a restore filed for
someone else, and the `seated` wildcard leaking to another kind at authoring or at match time.
"""
import pytest

from physical.policy import (NON_DELEGABLE_KINDS, SEATED_PRINCIPAL, build_policy, match_policy)
from physical.requests import REQUEST_KINDS, build_request

ADDR = "5SeatedOperator"
PARAMS = {"intake_uuid": "u-1", "nonce": "nonce-0000000000001", "signed_at": "2026-11-20T10:00:00Z",
          "signature": "ab" * 64}


def _restore(**over):
    kw = dict(kind="restore", target=ADDR, requester=ADDR, created_at="2026-11-20T10:00:05Z", params=PARAMS)
    kw.update(over)
    return build_request(kw.pop("kind"), kw.pop("target"), kw.pop("requester"), **kw)


def _rule(kind="restore", principal=SEATED_PRINCIPAL, **kw):
    return build_policy(kind, principal, effect="allow", created_at="2026-11-20", **kw)


def test_restore_is_a_delegable_kind():
    assert "restore" in REQUEST_KINDS and "restore" not in NON_DELEGABLE_KINDS


def test_a_restore_request_builds_with_public_params_only():
    r = _restore()
    assert r["kind"] == "restore" and r["params"] == PARAMS and r["target"] == r["requester"] == ADDR


@pytest.mark.parametrize("params", [
    {**PARAMS, "enc_key": "aa" * 32},          # an enc key would be a request to seal elsewhere
    {**PARAMS, "books": ["bk-1"]},
    {k: v for k, v in PARAMS.items() if k != "signature"},
    {**PARAMS, "nonce": ""},
    {**PARAMS, "nonce": 7},
    None,
])
def test_restore_params_are_closed(params):
    with pytest.raises(ValueError, match="restore params"):
        _restore(params=params)


def test_a_restore_is_only_for_oneself():
    with pytest.raises(ValueError, match="oneself"):
        _restore(target="5SomebodyElse")


def test_status_advance_refiles_cleanly():
    # the processor advances the SAME leaf through build_request; the closed shape must not block it
    r = _restore(status="done")
    assert r["status"] == "done"


def test_seated_rule_matches_a_restore_when_the_processor_resolved_seated():
    rule = _rule()
    req = _restore()
    assert match_policy([rule], req, today="2026-11-20", requester_ids={ADDR, SEATED_PRINCIPAL}) == rule
    # without the processor's chain check adding the token, it does not match
    assert match_policy([rule], req, today="2026-11-20", requester_ids={ADDR}) is None
    assert match_policy([rule], req, today="2026-11-20") is None


def test_a_named_principal_restore_rule_still_works():
    rule = _rule(principal=ADDR)
    assert match_policy([rule], _restore(), today="2026-11-20", requester_ids={ADDR}) == rule


@pytest.mark.parametrize("kind", ["grant_read", "grant_balance", "create_book", "message"])
def test_seated_is_refused_for_every_other_kind_at_authoring(kind):
    with pytest.raises(ValueError, match="seated"):
        _rule(kind=kind)


def test_a_hand_built_seated_rule_for_another_kind_never_matches():
    # defense in depth: the policy area is just yObjs, so a rule that slipped past build_policy must still fail
    rule = {**_rule(principal=ADDR, kind="grant_read"), "principal": SEATED_PRINCIPAL}
    req = build_request("grant_read", "bk-1", ADDR, created_at="2026-11-20T10:00:00Z")
    assert match_policy([rule], req, today="2026-11-20", requester_ids={ADDR, SEATED_PRINCIPAL}) is None


def test_reject_still_beats_allow_for_restores():
    allow = _rule()
    reject = build_policy("restore", ADDR, effect="reject", created_at="2026-11-20")
    assert match_policy([allow, reject], _restore(), today="2026-11-20",
                        requester_ids={ADDR, SEATED_PRINCIPAL}) == reject
