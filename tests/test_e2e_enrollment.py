"""End-to-end: a newcomer is enrolled as a scribe via the coordinator (Governance + registry
consent), then auto-admitted as a light-client peer (Access) — over one shared chain stub.

Ties three layers together in a single narrative:
  Access     — peer_manager.PeerManager (admission decision against the scribe set)
  Governance — coordinator.Coordinator (verify -> decide -> grant via the delegated admin)
  App        — principal_registry.PrincipalRegistry (the §6 control-key consent binding)

The chain is a tiny in-memory stub shared by all three: the coordinator's grant adds to the
scribe set; the peer-manager's oracle reads it. Signatures use a fake verifier (deterministic).
"""
from peer_manager.admission import AdmissionRequest, Decision
from peer_manager.manager import PeerManager

from coordinator.chain import ChainGrantSubmitter, GrantResult
from coordinator.decision import AccessRequest, GrantDecision, GrantTarget
from coordinator.orchestrator import Coordinator, GrantProofs
from coordinator.proof import ChallengeStore, grant_message

from principal_registry.registry import KeyRole, PrincipalRegistry


class SharedChain:
    """In-memory stand-in for Metarium.ScribeSetMap, shared across services."""

    def __init__(self):
        self.scribes: set[str] = set()

    # peer_manager.ScribeOracle
    def is_scribe(self, address: str) -> bool:
        return address in self.scribes

    # coordinator.SetMembershipOracle
    def is_in_set(self, target_set, address: str) -> bool:
        return address in self.scribes


class SharedSubmitter(ChainGrantSubmitter):
    """coordinator submitter that 'lands' the grant in the shared chain stub."""

    def __init__(self, chain: SharedChain):
        self._chain = chain

    def grant(self, target_address, target_set):
        self._chain.scribes.add(target_address)
        return GrantResult(success=True, block_hash="0xe2e", error=None)


class FakeVerifier:
    def verify(self, address, message, signature):
        return signature == f"sig:{address}:{message}"


class PeerRPC:
    def __init__(self):
        self.added = []

    def add_reserved_peer(self, multiaddr):
        self.added.append(multiaddr)

    def remove_reserved_peer(self, peer_id):
        pass

    def reserved_peers(self):
        return []


def test_newcomer_enrolled_then_peer_admitted_end_to_end():
    chain = SharedChain()

    # --- App: register the referrer (Charlie) and the newcomer (Dave) principals ---
    registry = PrincipalRegistry()
    registry.register("Pcharlie", [("5Charlie", KeyRole.OPERATIONAL), ("5CharlieCtl", KeyRole.CONTROL)])
    registry.register("Pdave", [("5Dave", KeyRole.OPERATIONAL), ("5DaveCtl", KeyRole.CONTROL)])

    # seed Charlie as an existing scribe (so he's an authorized referrer)
    chain.scribes.add("5Charlie")

    # --- Access: Dave (not yet a scribe) asks for peer admission -> queued for human ---
    peer_rpc = PeerRPC()
    pm = PeerManager(chain, peer_rpc)
    dave_ma = "/ip4/10.0.0.9/tcp/30333/p2p/12D3Dave"
    first = pm.request(AdmissionRequest(peer_id="12D3Dave", address="5Dave", multiaddr=dave_ma))
    assert first.decision is Decision.QUEUE_FOR_HUMAN  # not a scribe yet
    assert peer_rpc.added == []

    # --- Governance: the coordinator enrolls Dave as a scribe (referral by Charlie, registry consent) ---
    class ScribeReferral:
        def is_authorized_referrer(self, referrer):
            return chain.is_in_set(GrantTarget.SCRIBE, referrer)  # Charlie is a scribe

    coord = Coordinator(
        challenges=ChallengeStore(FakeVerifier(), nonce_factory=lambda: "nonce-1"),
        set_oracle=chain,
        referral_policy=ScribeReferral(),
        consent_verifier=FakeVerifier(),
        submitter=SharedSubmitter(chain),
        consent_authorizer=registry,  # control-key must belong to Dave's principal
    )
    challenge = coord.issue_challenge("5Dave")
    proofs = GrantProofs(
        challenge=challenge,
        target_signature=f"sig:5Dave:{challenge}",                                   # Dave's key-control
        control_key_address="5DaveCtl",                                              # Dave's control key
        control_signature=f"sig:5DaveCtl:{grant_message('5Dave', GrantTarget.SCRIBE)}",  # consent
    )
    result = coord.handle(
        AccessRequest(target_address="5Dave", target_set=GrantTarget.SCRIBE,
                      requester="5Charlie", referral="5Charlie"),
        proofs)
    assert result.outcome.decision is GrantDecision.AUTO_APPROVE
    assert result.grant.success is True
    assert "5Dave" in chain.scribes  # the grant landed on (the stub) chain

    # --- Access again: now Dave IS a scribe -> auto-admitted as a peer ---
    second = pm.request(AdmissionRequest(peer_id="12D3Dave", address="5Dave", multiaddr=dave_ma))
    assert second.decision is Decision.AUTO_APPROVE
    assert peer_rpc.added == [dave_ma]  # the node's reserved set now includes Dave


def test_consent_from_wrong_principal_blocks_enrollment_end_to_end():
    # The §6 footgun: a valid control key of a DIFFERENT principal must not enroll Dave.
    chain = SharedChain()
    chain.scribes.add("5Charlie")
    registry = PrincipalRegistry()
    registry.register("Pdave", [("5Dave", KeyRole.OPERATIONAL)])
    registry.register("Pmallory", [("5MalloryCtl", KeyRole.CONTROL)])

    class ScribeReferral:
        def is_authorized_referrer(self, referrer):
            return referrer in chain.scribes

    coord = Coordinator(
        challenges=ChallengeStore(FakeVerifier(), nonce_factory=lambda: "nonce-1"),
        set_oracle=chain,
        referral_policy=ScribeReferral(),
        consent_verifier=FakeVerifier(),
        submitter=SharedSubmitter(chain),
        consent_authorizer=registry,
    )
    ch = coord.issue_challenge("5Dave")
    proofs = GrantProofs(
        challenge=ch, target_signature=f"sig:5Dave:{ch}",
        control_key_address="5MalloryCtl",  # valid signature, but Mallory's key — not Dave's principal
        control_signature=f"sig:5MalloryCtl:{grant_message('5Dave', GrantTarget.SCRIBE)}")
    result = coord.handle(
        AccessRequest(target_address="5Dave", target_set=GrantTarget.SCRIBE,
                      requester="5Charlie", referral="5Charlie"),
        proofs)
    assert result.outcome.decision is GrantDecision.REJECT
    assert "5Dave" not in chain.scribes  # not enrolled
