import pytest

from peer_manager.challenge import ChallengeStore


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
    nonces = iter(["nonce-1", "nonce-2", "nonce-3"])
    s = ChallengeStore(FakeVerifier(), ttl_seconds=ttl, nonce_factory=lambda: next(nonces), clock=clk)
    return s, clk


def test_issue_returns_bound_nonce():
    s, _ = store()
    assert s.issue("12D3A", "5Addr") == "nonce-1"
    assert s.pending_count() == 1


def test_verify_succeeds_for_valid_signature():
    s, _ = store()
    ch = s.issue("12D3A", "5Addr")
    assert s.verify("12D3A", "5Addr", ch, f"sig:5Addr:{ch}") is True


def test_verify_consumes_challenge_single_use():
    s, _ = store()
    ch = s.issue("12D3A", "5Addr")
    sig = f"sig:5Addr:{ch}"
    assert s.verify("12D3A", "5Addr", ch, sig) is True
    assert s.verify("12D3A", "5Addr", ch, sig) is False  # already consumed
    assert s.pending_count() == 0


def test_verify_fails_without_issued_challenge():
    s, _ = store()
    assert s.verify("ghost", "5Addr", "nonce-1", "sig:5Addr:nonce-1") is False


def test_verify_fails_on_wrong_challenge():
    s, _ = store()
    s.issue("12D3A", "5Addr")
    assert s.verify("12D3A", "5Addr", "nonce-WRONG", "sig:5Addr:nonce-WRONG") is False


def test_verify_fails_on_address_mismatch():
    s, _ = store()
    ch = s.issue("12D3A", "5Addr")
    assert s.verify("12D3A", "5Other", ch, f"sig:5Other:{ch}") is False


def test_verify_fails_on_bad_signature():
    s, _ = store()
    ch = s.issue("12D3A", "5Addr")
    assert s.verify("12D3A", "5Addr", ch, "garbage") is False
    assert s.pending_count() == 1  # not consumed on failure (can retry until expiry)


def test_verify_fails_when_expired():
    s, clk = store(ttl=60.0)
    ch = s.issue("12D3A", "5Addr")
    clk.t += 61.0  # past ttl
    assert s.verify("12D3A", "5Addr", ch, f"sig:5Addr:{ch}") is False
    assert s.pending_count() == 0  # expired entry pruned


def test_issue_requires_peer_id():
    s, _ = store()
    with pytest.raises(ValueError):
        s.issue("  ", "5Addr")
