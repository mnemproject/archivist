"""account_session — stateless HMAC streamer session tokens (issue / verify), the bearer a signed-in
streamer presents on the loops write endpoints."""
from __future__ import annotations

import pytest

from content.account_session import SessionError, issue_session, verify_session

SECRET = b"server-hmac-secret-32-bytes-xxxxx"


def _secret():
    return SECRET


def test_issue_then_verify_roundtrips_the_account_id():
    tok = issue_session("acct-abc", secret=SECRET, ttl_seconds=100, now=1000)
    assert verify_session(tok, secret_for=_secret, now=1050) == "acct-abc"


def test_expired_token_is_rejected():
    tok = issue_session("acct-abc", secret=SECRET, ttl_seconds=100, now=1000)
    with pytest.raises(SessionError, match="expired"):
        verify_session(tok, secret_for=_secret, now=1101)     # exp=1100, now past it


def test_tampered_account_id_fails_the_mac():
    tok = issue_session("acct-abc", secret=SECRET, ttl_seconds=100, now=1000)
    forged = tok.replace("acct-abc", "acct-evil", 1)
    with pytest.raises(SessionError, match="signature"):
        verify_session(forged, secret_for=_secret, now=1050)


def test_extended_expiry_fails_the_mac():
    # bumping the exp field to dodge expiry breaks the signature (exp is signed)
    tok = issue_session("acct-abc", secret=SECRET, ttl_seconds=100, now=1000)
    prefix, acct, exp, sig = tok.split(".")
    forged = f"{prefix}.{acct}.{int(exp) + 10_000}.{sig}"
    with pytest.raises(SessionError, match="signature"):
        verify_session(forged, secret_for=_secret, now=1050)


def test_wrong_secret_fails():
    tok = issue_session("acct-abc", secret=SECRET, ttl_seconds=100, now=1000)
    with pytest.raises(SessionError, match="signature"):
        verify_session(tok, secret_for=lambda: b"a-different-secret-key-000000000", now=1050)


def test_malformed_tokens_rejected():
    for bad in ["", "nope", "v1.acct.notanumber.sig", "v2.acct.2000.sig", "v1..2000.sig"]:
        with pytest.raises(SessionError):
            verify_session(bad, secret_for=_secret, now=1050)


def test_account_id_with_dot_is_refused_at_issue():
    with pytest.raises(SessionError, match="no '.'"):
        issue_session("acct.with.dots", secret=SECRET)
