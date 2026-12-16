import pytest

from coordinator.decision import GrantTarget
from coordinator.proof import ChallengeStore, grant_message, verify_consent


class FakeVerifier:
    """Accepts a signature iff it equals f'sig:{address}:{message}'."""

    def verify(self, address, message, signature):
        return signature == f"sig:{address}:{message}"


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def store(ttl=300.0):
    clk = Clock()
    nonces = iter([f"n{i}" for i in range(1, 50)])
    return ChallengeStore(FakeVerifier(), ttl_seconds=ttl, nonce_factory=lambda: next(nonces), clock=clk), clk


# --- target key-control (challenge-response) ---

def test_challenge_verify_success_then_consumed():
    s, _ = store()
    ch = s.issue("target", "5Addr")
    assert s.verify("target", "5Addr", ch, f"sig:5Addr:{ch}") is True
    assert s.verify("target", "5Addr", ch, f"sig:5Addr:{ch}") is False  # single-use
    assert s.pending_count() == 0


def test_challenge_fails_without_issue_or_on_mismatch():
    s, _ = store()
    assert s.verify("ghost", "5Addr", "n1", "x") is False
    s.issue("target", "5Addr")
    assert s.verify("target", "5Other", "n1", "sig:5Other:n1") is False  # address mismatch
    assert s.verify("target", "5Addr", "nWRONG", "x") is False           # challenge mismatch


def test_challenge_expiry():
    s, clk = store(ttl=60.0)
    ch = s.issue("target", "5Addr")
    clk.t += 61.0
    assert s.verify("target", "5Addr", ch, f"sig:5Addr:{ch}") is False
    assert s.pending_count() == 0


def test_challenge_bad_signature_not_consumed():
    s, _ = store()
    ch = s.issue("target", "5Addr")
    assert s.verify("target", "5Addr", ch, "garbage") is False
    assert s.pending_count() == 1  # retryable until expiry


def test_issue_requires_subject():
    s, _ = store()
    with pytest.raises(ValueError):
        s.issue("  ", "5Addr")


# --- control-key consent ---

def test_grant_message_is_deterministic_and_target_specific():
    assert grant_message("5T", GrantTarget.SCRIBE) == "mnem.grant:scribe:5T"
    assert grant_message("5T", GrantTarget.CUSTODIAN) == "mnem.grant:custodian:5T"


def test_verify_consent_true_for_control_key_signature():
    v = FakeVerifier()
    msg = grant_message("5T", GrantTarget.SCRIBE)
    assert verify_consent("5T", GrantTarget.SCRIBE, "5ControlKey", f"sig:5ControlKey:{msg}", v) is True


def test_verify_consent_false_for_wrong_signature():
    v = FakeVerifier()
    assert verify_consent("5T", GrantTarget.SCRIBE, "5ControlKey", "nope", v) is False


def test_verify_consent_bound_to_target_and_set():
    # A signature over the scribe message does not authorize a custodian grant for the same target.
    v = FakeVerifier()
    scribe_sig = f"sig:5ControlKey:{grant_message('5T', GrantTarget.SCRIBE)}"
    assert verify_consent("5T", GrantTarget.CUSTODIAN, "5ControlKey", scribe_sig, v) is False
