"""messenger.auth — the signed-request envelope (freshness + method/path/body binding)."""
import pytest

from messenger import auth


def _sign(address, message):        # a fake sr25519 scheme for tests — real verify is Keypair.verify
    return f"sig::{address}::{message}"


def _verify(address, message, sig):
    return sig == _sign(address, message)


def _headers(address, method, path, body=b"", ts="1000"):
    canonical = auth.canonical_request(method, path, ts, body)
    return {"x-mnem-address": address, "x-mnem-timestamp": ts, "x-mnem-signature": _sign(address, canonical)}


NOW = lambda: 1000.0


def test_happy_path_returns_proven_address():
    h = _headers("5Alice", "POST", "/send", b'{"x":1}')
    assert auth.verify_request(h, "POST", "/send", b'{"x":1}', verify=_verify, now=NOW) == "5Alice"


def test_missing_headers_rejected():
    with pytest.raises(auth.AuthError) as e:
        auth.verify_request({}, "GET", "/inbox", b"", verify=_verify, now=NOW)
    assert e.value.status == 401


def test_stale_timestamp_rejected():
    h = _headers("5Alice", "GET", "/inbox", b"", ts="1000")
    with pytest.raises(auth.AuthError):
        auth.verify_request(h, "GET", "/inbox", b"", verify=_verify, now=lambda: 5000.0)  # far past window


def test_body_tamper_breaks_signature():
    h = _headers("5Alice", "POST", "/send", b'{"x":1}')
    with pytest.raises(auth.AuthError):                                  # body differs from what was signed
        auth.verify_request(h, "POST", "/send", b'{"x":2}', verify=_verify, now=NOW)


def test_path_or_method_swap_breaks_signature():
    h = _headers("5Alice", "POST", "/send", b"{}")
    with pytest.raises(auth.AuthError):                                  # signed /send, replayed on /mark-read
        auth.verify_request(h, "POST", "/mark-read", b"{}", verify=_verify, now=NOW)


def test_verify_exception_is_auth_failure_not_500():
    def boom(_a, _m, _s):
        raise ValueError("malformed address")
    h = _headers("bad", "GET", "/inbox", b"")
    with pytest.raises(auth.AuthError):
        auth.verify_request(h, "GET", "/inbox", b"", verify=boom, now=NOW)
