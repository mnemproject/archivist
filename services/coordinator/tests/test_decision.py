from coordinator.decision import (
    AccessRequest,
    GrantDecision,
    GrantTarget,
    Verification,
    decide,
)


def req(target="5Target", referral=None, target_set=GrantTarget.SCRIBE):
    return AccessRequest(target_address=target, target_set=target_set,
                         requester="5Requester", referral=referral)


def ver(key=True, consent=True, in_set=False, referral_valid=False):
    return Verification(key_control_proven=key, principal_consent=consent,
                        already_in_set=in_set, referral_valid=referral_valid)


def test_referred_and_verified_auto_approves():
    out = decide(req(referral="5Referrer"), ver(referral_valid=True))
    assert out.decision is GrantDecision.AUTO_APPROVE


def test_no_referral_needs_human():
    out = decide(req(referral=None), ver())
    assert out.decision is GrantDecision.NEEDS_HUMAN


def test_referral_from_unauthorized_referrer_rejected():
    out = decide(req(referral="5Stranger"), ver(referral_valid=False))
    assert out.decision is GrantDecision.REJECT
    assert "authorized referrer" in out.reason


def test_no_key_control_rejected():
    out = decide(req(referral="5Referrer"), ver(key=False, referral_valid=True))
    assert out.decision is GrantDecision.REJECT
    assert "key control" in out.reason


def test_no_principal_consent_rejected():
    # key-control alone must NOT grant — §6 requires a control-key countersignature.
    out = decide(req(referral="5Referrer"), ver(consent=False, referral_valid=True))
    assert out.decision is GrantDecision.REJECT
    assert "principal consent" in out.reason


def test_already_in_set_rejected():
    out = decide(req(referral="5Referrer"), ver(in_set=True, referral_valid=True))
    assert out.decision is GrantDecision.REJECT
    assert "already in the set" in out.reason


def test_empty_target_rejected():
    out = decide(req(target="  "), ver())
    assert out.decision is GrantDecision.REJECT


def test_security_order_key_control_before_membership():
    # An unproven key with an already-in-set target rejects on key-control first (security order).
    out = decide(req(referral="5Referrer"), ver(key=False, in_set=True, referral_valid=True))
    assert out.decision is GrantDecision.REJECT
    assert "key control" in out.reason


def test_custodian_target_set_supported():
    out = decide(req(referral="5Referrer", target_set=GrantTarget.CUSTODIAN), ver(referral_valid=True))
    assert out.decision is GrantDecision.AUTO_APPROVE
