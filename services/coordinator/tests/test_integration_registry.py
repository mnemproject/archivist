"""Cross-service integration (App↔Governance): the real PrincipalRegistry composes as the
coordinator's ConsentAuthorizer, enforcing the §6 principal-consent binding end-to-end (no VM)."""
import os
import sys

# The principal-registry service is a sibling package in this monorepo (pure stdlib).
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "principal-registry"))

from principal_registry.registry import KeyRole, PrincipalRegistry  # noqa: E402

from coordinator.decision import AccessRequest, GrantDecision, GrantTarget  # noqa: E402
from coordinator.chain import ChainGrantSubmitter, GrantResult  # noqa: E402
from coordinator.orchestrator import Coordinator, GrantProofs  # noqa: E402
from coordinator.proof import ChallengeStore, grant_message  # noqa: E402


class FakeVerifier:
    def verify(self, address, message, signature):
        return signature == f"sig:{address}:{message}"


class FakeOracle:
    def is_in_set(self, target_set, address):
        return False


class FakeReferral:
    def is_authorized_referrer(self, referrer):
        return referrer == "5Ref"


class FakeSubmitter(ChainGrantSubmitter):
    def __init__(self):
        self.grants = []

    def grant(self, target_address, target_set):
        self.grants.append((target_address, target_set))
        return GrantResult(success=True, block_hash="0xblk", error=None)


def _coord(registry):
    nonces = iter([f"n{i}" for i in range(1, 50)])
    return Coordinator(
        challenges=ChallengeStore(FakeVerifier(), nonce_factory=lambda: next(nonces)),
        set_oracle=FakeOracle(),
        referral_policy=FakeReferral(),
        consent_verifier=FakeVerifier(),
        submitter=FakeSubmitter(),
        consent_authorizer=registry,   # the REAL PrincipalRegistry
    )


def _proofs(coord, target, control_key):
    ch = coord.issue_challenge(target)
    gm = grant_message(target, GrantTarget.SCRIBE)
    return GrantProofs(challenge=ch, target_signature=f"sig:{target}:{ch}",
                       control_key_address=control_key, control_signature=f"sig:{control_key}:{gm}")


def _req(target):
    return AccessRequest(target_address=target, target_set=GrantTarget.SCRIBE,
                         requester="5Ref", referral="5Ref")


def registry():
    r = PrincipalRegistry()
    # Dave's principal owns the target key (5Dave) + a control key (5DaveCtl).
    r.register("Pdave", [("5Dave", KeyRole.OPERATIONAL), ("5DaveCtl", KeyRole.CONTROL)])
    r.register("Pother", [("5OtherCtl", KeyRole.CONTROL)])
    return r


def test_real_registry_authorizes_control_key_of_targets_principal():
    coord = _coord(registry())
    res = coord.handle(_req("5Dave"), _proofs(coord, "5Dave", "5DaveCtl"))
    assert res.outcome.decision is GrantDecision.AUTO_APPROVE  # valid sig + registry authorizes


def test_real_registry_rejects_control_key_of_a_different_principal():
    coord = _coord(registry())
    # 5OtherCtl is a valid control key (of Pother) and signs validly, but it does NOT belong to
    # Dave's principal -> the registry denies consent -> REJECT (the §6 footgun this prevents).
    res = coord.handle(_req("5Dave"), _proofs(coord, "5Dave", "5OtherCtl"))
    assert res.outcome.decision is GrantDecision.REJECT
    assert "principal consent" in res.outcome.reason


def test_real_registry_rejects_operational_key():
    coord = _coord(registry())
    # 5Dave is operational, not a control key -> cannot authorize its own principal's grant.
    res = coord.handle(_req("5Dave"), _proofs(coord, "5Dave", "5Dave"))
    assert res.outcome.decision is GrantDecision.REJECT
