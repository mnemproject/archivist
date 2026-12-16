"""R3: gated cross-node read auth — per-request device-key signature + a one-time chain-rooted delegation.
The chain key never signs a request. Crypto is generic (ed25519 here for both the device and the stand-in
'chain' key); production injects sr25519 chain_verify + the on-chain is_listener."""
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from content.reqauth import (AuthError, Delegation, authorize_read, device_pub_hex, make_delegation,
                             new_device_key, sign_request, verify_request)

NOW = 1_700_000_000


def _chain_keypair():
    """Stand in for the substrate chain key with a generic ed25519 key; the 'address' is its pubkey hex."""
    sk = Ed25519PrivateKey.generate()
    address = sk.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()

    def chain_sign(msg: bytes) -> str:
        return sk.sign(msg).hex()

    def chain_verify(addr: str, msg: bytes, sig: str) -> bool:
        try:
            Ed25519PublicKey.from_public_bytes(bytes.fromhex(addr)).verify(bytes.fromhex(sig), msg)
            return True
        except Exception:
            return False

    return address, chain_sign, chain_verify


def _grant(address, chain_sign, *, expiry=NOW + 3600):
    """A device key + a delegation the chain identity signed for it (the one cold-key use)."""
    dev = new_device_key()
    deleg = make_delegation(address, device_pub_hex(dev), expiry, chain_sign)
    return dev, deleg


def test_happy_path_verifies_and_authorizes_a_listener():
    address, chain_sign, chain_verify = _chain_keypair()
    dev, deleg = _grant(address, chain_sign)
    tok = sign_request(dev, "BK", "blake3://abc", NOW, "n1")
    # verify returns the proven address; the chain key never touched the request
    assert verify_request(tok, deleg, chain_verify=chain_verify, now=NOW) == address
    assert authorize_read(tok, deleg, chain_verify=chain_verify,
                          is_listener=lambda b, a: a == address and b == "BK", now=NOW) == address


def test_tampered_request_is_rejected():
    address, chain_sign, chain_verify = _chain_keypair()
    dev, deleg = _grant(address, chain_sign)
    tok = sign_request(dev, "BK", "blake3://abc", NOW, "n1")
    forged = tok.__class__(book="BK", kuri="blake3://EVIL", ts=tok.ts, nonce=tok.nonce, signature=tok.signature)
    with pytest.raises(AuthError):
        verify_request(forged, deleg, chain_verify=chain_verify, now=NOW)


def test_a_non_listener_is_denied_even_with_a_valid_signature():
    address, chain_sign, chain_verify = _chain_keypair()
    dev, deleg = _grant(address, chain_sign)
    tok = sign_request(dev, "BK", "blake3://abc", NOW, "n1")
    with pytest.raises(AuthError):
        authorize_read(tok, deleg, chain_verify=chain_verify, is_listener=lambda b, a: False, now=NOW)


def test_stale_and_future_requests_are_rejected():
    address, chain_sign, chain_verify = _chain_keypair()
    dev, deleg = _grant(address, chain_sign)
    old = sign_request(dev, "BK", "k", NOW - 10_000, "n")
    fut = sign_request(dev, "BK", "k", NOW + 10_000, "n")
    for bad in (old, fut):
        with pytest.raises(AuthError):
            verify_request(bad, deleg, chain_verify=chain_verify, now=NOW)


def test_expired_delegation_is_rejected():
    address, chain_sign, chain_verify = _chain_keypair()
    dev, deleg = _grant(address, chain_sign, expiry=NOW - 1)
    tok = sign_request(dev, "BK", "k", NOW, "n")
    with pytest.raises(AuthError):
        verify_request(tok, deleg, chain_verify=chain_verify, now=NOW)


def test_forged_delegation_is_rejected():
    address, chain_sign, chain_verify = _chain_keypair()
    dev, deleg = _grant(address, chain_sign)
    # an attacker rewrites the delegation to claim a different (listener) address but can't re-sign it
    forged = Delegation(address="5VICTIMlistener", device_pub=deleg.device_pub,
                        expiry=deleg.expiry, signature=deleg.signature)
    tok = sign_request(dev, "BK", "k", NOW, "n")
    with pytest.raises(AuthError):
        verify_request(tok, forged, chain_verify=chain_verify, now=NOW)


def test_replayed_nonce_is_rejected_when_tracked():
    address, chain_sign, chain_verify = _chain_keypair()
    dev, deleg = _grant(address, chain_sign)
    tok = sign_request(dev, "BK", "k", NOW, "used-nonce")
    with pytest.raises(AuthError):
        verify_request(tok, deleg, chain_verify=chain_verify, now=NOW,
                       seen_nonce=lambda n: n == "used-nonce")


def test_gated_fetch_end_to_end_through_the_read_through_cache(tmp_path):
    """R3 over R2: the requester signs each fetch with its device key; the host authorizes (listener check)
    before serving sealed bytes. A denied requester is indistinguishable from a miss — the host reveals
    nothing to a non-listener (the cache just sees NotFound)."""
    from content.remote import ReadThroughCache
    from content.serving import NotFound
    from content.store import ContentStore, LocalDirBackend, blake3_kuri

    address, chain_sign, chain_verify = _chain_keypair()
    dev, deleg = _grant(address, chain_sign)
    listeners = {("BK", address)}
    data = b"sealed bytes on a remote host"
    kuri = blake3_kuri(data)

    def host_serve(book, k, token, delegation):                 # the keyless host, its own brain
        authorize_read(token, delegation, chain_verify=chain_verify,
                       is_listener=lambda b, a: (b, a) in listeners, now=NOW)
        return data if k == kuri else None

    def http_get(url):                                          # the requester transport: sign then call
        left, k = url.split("/objects/", 1)
        book = left.rstrip("/").split("/")[-1]
        tok = sign_request(dev, book, k, NOW, "nonce-" + k)
        out = host_serve(book, k, tok, deleg)                   # raises AuthError if not a listener
        if out is None:
            raise LookupError("404")
        return out

    cache = ReadThroughCache(ContentStore(LocalDirBackend(tmp_path / "ok")),
                             hosts_for=lambda b: ["http://hostB"], http_get=http_get)
    assert cache.fetch("BK", kuri) == data                      # listener: gated fetch succeeds

    listeners.clear()                                           # now nobody is a listener
    denied = ReadThroughCache(ContentStore(LocalDirBackend(tmp_path / "no")),
                              hosts_for=lambda b: ["http://hostB"], http_get=http_get)
    with pytest.raises(NotFound):                               # denial looks exactly like a miss
        denied.fetch("BK", kuri)


# ---- one delegation per session (SessionDelegate) ----------------------------------------------------

def test_a_session_delegate_signs_one_delegation_for_many_requests():
    from content.reqauth import (SessionDelegate, authorize_batch_body, authorize_prefix_body,
                                 authorize_request_body)
    address, chain_sign, chain_verify = _chain_keypair()
    calls = []

    def counted(msg):
        calls.append(msg)
        return chain_sign(msg)
    d = SessionDelegate(counted, ttl_seconds=12 * 3600)
    bodies = [authorize_request_body(address, d, "book", "blake3://x", now=NOW, nonce="n1"),
              authorize_batch_body(address, d, "book", ["blake3://a"], now=NOW + 10, nonce="n2"),
              authorize_prefix_body(address, d, "book", now=NOW + 20, nonce="n3")]
    assert len(calls) == 1                                       # one chain-key signature
    dels = {tuple(sorted(b["delegation"].items())) for b in bodies}
    assert len(dels) == 1                                        # the same delegation, reused
    # each body's delegation still verifies, and each request is signed by the device it names
    deleg = Delegation(**bodies[0]["delegation"])
    assert chain_verify(address, deleg.message(), deleg.signature)


def test_a_session_delegation_is_renewed_before_it_runs_out():
    from content.reqauth import SessionDelegate, authorize_request_body
    address, chain_sign, _ = _chain_keypair()
    calls = []
    d = SessionDelegate(lambda m: calls.append(m) or chain_sign(m), ttl_seconds=600)
    a = authorize_request_body(address, d, "b", "k", now=NOW, nonce="1")
    b = authorize_request_body(address, d, "b", "k", now=NOW + 600 - SessionDelegate.RENEW_BEFORE + 1, nonce="2")
    assert len(calls) == 2 and a["delegation"]["device_pub"] != b["delegation"]["device_pub"]


def test_a_plain_chain_sign_still_signs_a_fresh_delegation_each_time():
    from content.reqauth import authorize_request_body
    address, chain_sign, _ = _chain_keypair()
    calls = []
    authorize_request_body(address, lambda m: calls.append(m) or chain_sign(m), "b", "k", now=NOW, nonce="1")
    authorize_request_body(address, lambda m: calls.append(m) or chain_sign(m), "b", "k", now=NOW, nonce="2")
    assert len(calls) == 2



def test_one_session_delegate_per_address_however_often_stacks_are_built():
    from content.reqauth import session_delegate
    address, chain_sign, _ = _chain_keypair()
    a = session_delegate(address, chain_sign, ttl_seconds=4 * 3600)
    b = session_delegate(address, lambda m: chain_sign(m), ttl_seconds=4 * 3600)
    assert a is b


def test_a_refused_delegation_is_not_asked_for_again_at_once():
    import pytest
    from content.reqauth import SessionDelegate, authorize_request_body
    address, _, _ = _chain_keypair()
    calls = []

    def refuse(m):
        calls.append(m)
        raise RuntimeError("refused in the extension")
    d = SessionDelegate(refuse, ttl_seconds=3600)
    for _ in range(5):                                    # a fallback that retries per object
        with pytest.raises(RuntimeError):
            authorize_request_body(address, d, "b", "k", now=NOW, nonce="n")
    assert len(calls) == 1
