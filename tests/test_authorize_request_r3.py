"""R3 (cross-operator, self-service): a granted listener on ANOTHER operator's machine gets a per-kuri
capability by presenting a SIGNED request (device-signed token + chain-key delegation) — no host secret, no
trusted `principal`. The index verifies the request + delegation + the on-chain listener set, then mints a
capability for the REQUESTED kuri (kuri-based → covers the two-hop media blob the path-based /authorize
can't). The chain-key (sr25519) verify is injected; here it's an ed25519 stub (the scheme-agnostic seam,
like content.reqauth's golden) so the wiring is tested without substrate-interface."""
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from content import reqauth
from index.authz import AuthorizingResolver
from index.capability import CapabilityMinter

ADDR = "5EZH9vRXB5PQncjk52C59DryHWMcPebRsjSaqzAZHHisQKkS"
KURI = "blake3://" + "a" * 64
NOW = 1000


def _chain_keypair():
    """A stub 'chain key' (ed25519 here): sign delegations + a matching verifier."""
    k = Ed25519PrivateKey.generate()
    pub = k.public_key()

    def sign(msg: bytes) -> str:
        return k.sign(msg).hex()

    def verify(address: str, msg: bytes, sig: str) -> bool:
        try:
            pub.verify(bytes.fromhex(sig), msg)
            return True
        except (InvalidSignature, ValueError):
            return False
    return sign, verify


def _resolver(chain_verify, listeners, *, channel=2):
    clock = lambda: NOW  # noqa: E731
    return AuthorizingResolver(object(), CapabilityMinter(b"k" * 32, clock=clock),
                               _FakeMnembook(listeners),
                               channel_of=lambda b: channel if b == "BK" else None,
                               chain_verify=chain_verify, clock=clock)


class _FakeMnembook:
    def __init__(self, listeners):
        self._listeners = set(listeners)   # {(channel_id, address)}

    def is_listener(self, channel_id, address):
        return (channel_id, address) in self._listeners


def _signed(chain_sign, *, book="BK", kuri=KURI, ts=NOW, nonce="n1", expiry=NOW + 3600):
    dev = reqauth.new_device_key()
    deleg = reqauth.make_delegation(ADDR, reqauth.device_pub_hex(dev), expiry, chain_sign=chain_sign)
    token = reqauth.sign_request(dev, book, kuri, ts, nonce)
    return token, deleg


def test_listener_signed_request_mints_a_capability_for_the_kuri():
    chain_sign, chain_verify = _chain_keypair()
    token, deleg = _signed(chain_sign)
    grant = _resolver(chain_verify, {(2, ADDR)}).authorize_request(token, deleg)
    assert grant is not None and grant.kuri == KURI and grant.capability   # kuri-based, capability minted


def test_non_listener_is_denied():
    chain_sign, chain_verify = _chain_keypair()
    token, deleg = _signed(chain_sign)
    assert _resolver(chain_verify, set()).authorize_request(token, deleg) is None   # not in the listener set


def test_forged_delegation_is_denied():
    chain_sign, _ = _chain_keypair()          # signed by one key…
    _, other_verify = _chain_keypair()        # …verified against a DIFFERENT key
    token, deleg = _signed(chain_sign)
    assert _resolver(other_verify, {(2, ADDR)}).authorize_request(token, deleg) is None


def test_stale_request_is_denied():
    chain_sign, chain_verify = _chain_keypair()
    token, deleg = _signed(chain_sign, ts=NOW - 10_000)   # outside max_age
    assert _resolver(chain_verify, {(2, ADDR)}).authorize_request(token, deleg) is None


def test_r3_disabled_when_no_chain_verify():
    chain_sign, _ = _chain_keypair()
    token, deleg = _signed(chain_sign)
    r = AuthorizingResolver(object(), CapabilityMinter(b"k" * 32), _FakeMnembook({(2, ADDR)}),
                            channel_of=lambda b: 2)   # chain_verify=None → R3 off
    assert r.authorize_request(token, deleg) is None
