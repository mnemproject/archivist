from coordinator.chain import ChainGrantSubmitter, GrantResult
from coordinator.decision import AccessRequest, GrantDecision, GrantTarget
from coordinator.orchestrator import Coordinator, GrantProofs
from coordinator.proof import ChallengeStore, grant_message


class FakeVerifier:
    def verify(self, address, message, signature):
        return signature == f"sig:{address}:{message}"


class FakeOracle:
    def is_in_set(self, target_set, address):
        return False


class FakeReferral:
    def is_authorized_referrer(self, referrer):
        return False  # force everything to queue (needs_human)


class FakeSubmitter(ChainGrantSubmitter):
    def __init__(self):
        self.grants = []

    def grant(self, target_address, target_set):
        self.grants.append((target_address, target_set))
        return GrantResult(success=True, block_hash="0xblk", error=None)


def _coord():
    nonces = iter([f"n{i}" for i in range(1, 99)])
    return Coordinator(
        challenges=ChallengeStore(FakeVerifier(), nonce_factory=lambda: next(nonces)),
        set_oracle=FakeOracle(),
        referral_policy=FakeReferral(),
        consent_verifier=FakeVerifier(),
        submitter=FakeSubmitter(),
    )


def _queue(coord, target, target_set=GrantTarget.SCRIBE):
    ch = coord.issue_challenge(target)
    gm = grant_message(target, target_set)
    proofs = GrantProofs(challenge=ch, target_signature=f"sig:{target}:{ch}",
                         control_key_address="5Ctl", control_signature=f"sig:5Ctl:{gm}")
    out = coord.handle(AccessRequest(target_address=target, target_set=target_set,
                                     requester="5Req", referral=None), proofs)
    assert out.outcome.decision is GrantDecision.NEEDS_HUMAN
    return out


def test_pending_queue_survives_restart():
    coord = _coord()
    _queue(coord, "5Dave", GrantTarget.SCRIBE)
    _queue(coord, "5Cust", GrantTarget.CUSTODIAN)
    snapshot = coord.pending_to_json()

    # "restart": a fresh coordinator restores the queue
    fresh = _coord()
    assert fresh.restore_pending(snapshot) == 2
    pend = fresh.pending()
    assert [p.target_address for p in pend] == ["5Cust", "5Dave"]  # sorted
    # roles preserved
    by_addr = {p.target_address: p.target_set for p in pend}
    assert by_addr["5Cust"] is GrantTarget.CUSTODIAN
    assert by_addr["5Dave"] is GrantTarget.SCRIBE


def test_restored_pending_can_be_approved():
    coord = _coord()
    _queue(coord, "5Dave")
    fresh = _coord()
    fresh.restore_pending(coord.pending_to_json())
    g = fresh.approve_pending("5Dave")  # human approves the restored grant
    assert g.success is True
    assert fresh.pending() == []


def test_empty_queue_roundtrip():
    assert _coord().restore_pending(_coord().pending_to_json()) == 0


def test_snapshot_is_stable():
    coord = _coord()
    _queue(coord, "5Dave")
    once = coord.pending_to_json()
    fresh = _coord()
    fresh.restore_pending(once)
    assert fresh.pending_to_json() == once
