import pytest

from coordinator.chain import ChainGrantSubmitter, GrantResult
from coordinator.decision import AccessRequest, GrantDecision, GrantTarget
from coordinator.orchestrator import Coordinator, GrantProofs
from coordinator.proof import ChallengeStore, grant_message


class FakeVerifier:
    def verify(self, address, message, signature):
        return signature == f"sig:{address}:{message}"


class FakeOracle:
    def __init__(self, scribes=(), custodians=()):
        self._sets = {GrantTarget.SCRIBE: set(scribes), GrantTarget.CUSTODIAN: set(custodians)}

    def is_in_set(self, target_set, address):
        return address in self._sets[target_set]


class FakeReferral:
    def __init__(self, authorized=()):
        self._ok = set(authorized)

    def is_authorized_referrer(self, referrer):
        return referrer in self._ok


class FakeSubmitter(ChainGrantSubmitter):
    def __init__(self):
        self.grants = []

    def grant(self, target_address, target_set):
        self.grants.append((target_address, target_set))
        return GrantResult(success=True, block_hash="0xblk", error=None)


def build(scribes=(), authorized_referrers=()):
    nonces = iter([f"n{i}" for i in range(1, 50)])
    challenges = ChallengeStore(FakeVerifier(), nonce_factory=lambda: next(nonces))
    sub = FakeSubmitter()
    coord = Coordinator(
        challenges=challenges,
        set_oracle=FakeOracle(scribes=scribes),
        referral_policy=FakeReferral(authorized=authorized_referrers),
        consent_verifier=FakeVerifier(),
        submitter=sub,
    )
    return coord, sub


def proofs_for(coord, target, target_set=GrantTarget.SCRIBE, control_key="5Control",
               good_target_sig=True, good_consent=True):
    ch = coord.issue_challenge(target)
    return GrantProofs(
        challenge=ch,
        target_signature=f"sig:{target}:{ch}" if good_target_sig else "bad",
        control_key_address=control_key,
        control_signature=(f"sig:{control_key}:{grant_message(target, target_set)}"
                           if good_consent else "bad"),
    )


def req(target="5T", referral="5Ref", target_set=GrantTarget.SCRIBE):
    return AccessRequest(target_address=target, target_set=target_set, requester="5Req", referral=referral)


def test_referred_verified_request_auto_grants():
    coord, sub = build(authorized_referrers={"5Ref"})
    r = req()
    res = coord.handle(r, proofs_for(coord, "5T"))
    assert res.outcome.decision is GrantDecision.AUTO_APPROVE
    assert res.grant.success is True
    assert sub.grants == [("5T", GrantTarget.SCRIBE)]


def test_no_referral_queues_for_human_then_approve_submits():
    coord, sub = build()
    r = req(referral=None)
    res = coord.handle(r, proofs_for(coord, "5T"))
    assert res.outcome.decision is GrantDecision.NEEDS_HUMAN
    assert res.grant is None
    assert sub.grants == []  # not submitted yet
    assert [x.target_address for x in coord.pending()] == ["5T"]
    out = coord.approve_pending("5T")
    assert out.success is True
    assert sub.grants == [("5T", GrantTarget.SCRIBE)]
    assert coord.pending() == []


def test_bad_target_signature_rejected_no_grant():
    coord, sub = build(authorized_referrers={"5Ref"})
    res = coord.handle(req(), proofs_for(coord, "5T", good_target_sig=False))
    assert res.outcome.decision is GrantDecision.REJECT
    assert "key control" in res.outcome.reason
    assert sub.grants == []


def test_bad_consent_signature_rejected():
    coord, sub = build(authorized_referrers={"5Ref"})
    res = coord.handle(req(), proofs_for(coord, "5T", good_consent=False))
    assert res.outcome.decision is GrantDecision.REJECT
    assert "principal consent" in res.outcome.reason
    assert sub.grants == []


def test_already_in_set_rejected():
    coord, sub = build(scribes={"5T"}, authorized_referrers={"5Ref"})
    res = coord.handle(req(), proofs_for(coord, "5T"))
    assert res.outcome.decision is GrantDecision.REJECT
    assert "already in the set" in res.outcome.reason
    assert sub.grants == []


def test_unauthorized_referrer_rejected():
    coord, sub = build(authorized_referrers=set())  # 5Ref not authorized
    res = coord.handle(req(), proofs_for(coord, "5T"))
    assert res.outcome.decision is GrantDecision.REJECT
    assert "authorized referrer" in res.outcome.reason


def test_approve_unknown_raises():
    coord, _ = build()
    with pytest.raises(KeyError):
        coord.approve_pending("ghost")


class FakeAuthorizer:
    def __init__(self, ok=True):
        self._ok = ok

    def authorizes_grant(self, control_key_address, target_address):
        return self._ok


def _coord_with_authorizer(ok):
    nonces = iter([f"n{i}" for i in range(1, 50)])
    return Coordinator(
        challenges=ChallengeStore(FakeVerifier(), nonce_factory=lambda: next(nonces)),
        set_oracle=FakeOracle(),
        referral_policy=FakeReferral(authorized={"5Ref"}),
        consent_verifier=FakeVerifier(),
        submitter=FakeSubmitter(),
        consent_authorizer=FakeAuthorizer(ok=ok),
    )


def test_consent_rejected_when_registry_denies_even_with_valid_signature():
    coord = _coord_with_authorizer(ok=False)
    res = coord.handle(req(), proofs_for(coord, "5T"))
    assert res.outcome.decision is GrantDecision.REJECT
    assert "principal consent" in res.outcome.reason  # signature ok, but not a control key of the principal


def test_consent_passes_when_registry_authorizes():
    coord = _coord_with_authorizer(ok=True)
    res = coord.handle(req(), proofs_for(coord, "5T"))
    assert res.outcome.decision is GrantDecision.AUTO_APPROVE


def test_handle_records_to_audit_log():
    from coordinator.audit import GrantLog

    log = GrantLog()
    nonces = iter([f"n{i}" for i in range(1, 50)])
    coord = Coordinator(
        challenges=ChallengeStore(FakeVerifier(), nonce_factory=lambda: next(nonces)),
        set_oracle=FakeOracle(),
        referral_policy=FakeReferral(authorized={"5Ref"}),
        consent_verifier=FakeVerifier(),
        submitter=FakeSubmitter(),
        log=log,
    )
    coord.handle(req(), proofs_for(coord, "5T"), at="t1")                       # auto_approve
    coord.handle(req(target="5U", referral=None), proofs_for(coord, "5U"), at="t2")  # needs_human
    assert len(log) == 2
    assert log.verify_chain() is True
    assert [e.decision for e in log.entries()] == ["auto_approve", "needs_human"]
    assert log.entries()[0].success is True   # auto-approve grant succeeded
    assert log.entries()[1].success is None   # queued, not granted


def test_challenge_is_single_use_across_handle():
    # Re-submitting with the same (now-consumed) challenge fails key-control on the second handle.
    coord, sub = build(authorized_referrers={"5Ref"})
    proofs = proofs_for(coord, "5T")
    coord.handle(req(), proofs)            # consumes the challenge on success
    res2 = coord.handle(req(), proofs)     # same challenge -> key-control fails
    assert res2.outcome.decision is GrantDecision.REJECT
