"""The runtime's sr25519 verifier — the signature-encoding normalization the first live joiner probe
forced: the wire carries BARE-hex signatures (`keypair.sign(m).hex()`, the reqauth convention) but
substrate's `Keypair.verify` accepts only `0x`-hex or bytes and raises TypeError on bare hex — which
the denial guard swallowed into a uniform 403. The verifier must accept all three encodings and deny
(never 500) on garbage."""
import pytest

substrateinterface = pytest.importorskip("substrateinterface")

from index.runtime import _sr25519_verifier  # noqa: E402

MSG = b"delegation message"


@pytest.fixture(scope="module")
def signed():
    kp = substrateinterface.Keypair.create_from_uri("//VerifierProbe")
    return kp.ss58_address, kp.sign(MSG).hex()


def test_bare_hex_signature_verifies(signed):
    """The regression: bare hex is what reqauth puts on the wire — pre-fix this raised TypeError
    inside substrate's verify and became a uniform 403."""
    address, sig_hex = signed
    assert _sr25519_verifier()(address, MSG, sig_hex) is True


def test_0x_hex_and_bytes_also_verify(signed):
    address, sig_hex = signed
    verify = _sr25519_verifier()
    assert verify(address, MSG, "0x" + sig_hex) is True
    assert verify(address, MSG, bytes.fromhex(sig_hex)) is True


def test_wrong_message_and_garbage_deny_never_raise(signed):
    address, sig_hex = signed
    verify = _sr25519_verifier()
    assert verify(address, b"a different message", sig_hex) is False
    assert verify(address, MSG, "not-hex-at-all") is False
    assert verify("5NotAnAddress", MSG, sig_hex) is False
