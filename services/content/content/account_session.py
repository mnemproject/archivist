"""Stateless streamer SESSION tokens for the loops runtime — the bearer a signed-in streamer presents on
the write endpoints (go-live / append / end), so the runtime knows WHICH account is writing WITHOUT the
streamer holding any chain key (they authenticate with email+password via `content.account`; this is what
they carry afterward).

A session is a self-describing, HMAC-signed token — no server-side session store, so a stateless Cloud Run
runtime verifies it offline (the same shape the media server's capability uses):

    v1.<account_id>.<exp_unix>.<hmac_b64url>      hmac = HMAC-SHA256(secret, "v1.<account_id>.<exp>")

The secret is a server pepper-class value (custodied in Secret Manager, rotatable via `secret_for(kid)` if
we ever key it; here one active secret). The token carries NO password material and is only a capability to
ACT AS `account_id` until `exp` — the account→stream-book binding (`account.owned_stream_path`) is checked
separately by the runtime. Short TTLs + re-login on expiry; there is no revocation list (that's what the
short TTL is for)."""
from __future__ import annotations

import base64
import hashlib
import hmac
import time
from typing import Callable, Optional

_PREFIX = "v1"
_DEFAULT_TTL = 3600  # 1h; the streamer re-logs-in after expiry


def _b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _mac(secret: bytes, signed: str) -> str:
    return _b64u(hmac.new(secret, signed.encode("utf-8"), hashlib.sha256).digest())


class SessionError(Exception):
    """A session token is malformed, expired, or its signature does not verify."""


def issue_session(account_id: str, *, secret: bytes, ttl_seconds: int = _DEFAULT_TTL,
                  now: Optional[int] = None) -> str:
    """Mint a session token for `account_id`, valid `ttl_seconds` from `now`. `secret` is the server's HMAC
    key. Never encodes the password/verifier — only the account id + expiry, signed."""
    if not account_id or "." in account_id:
        raise SessionError("account_id must be non-empty and contain no '.' (it is a token field)")
    now = int(time.time()) if now is None else int(now)
    exp = now + int(ttl_seconds)
    signed = f"{_PREFIX}.{account_id}.{exp}"
    return f"{signed}.{_mac(secret, signed)}"


def verify_session(token: str, *, secret_for: Callable[[], bytes], now: Optional[int] = None) -> str:
    """Verify a session token → the proven `account_id`, or raise `SessionError`. Checks the HMAC in
    constant time, THEN the expiry (a forged/tampered token fails the MAC first — no oracle). `secret_for()`
    supplies the active HMAC secret (a thunk so rotation stays possible)."""
    if not isinstance(token, str) or token.count(".") != 3:
        raise SessionError("malformed session token")
    prefix, account_id, exp_s, sig = token.split(".")
    if prefix != _PREFIX or not account_id or not exp_s.isdigit():
        raise SessionError("malformed session token")
    signed = f"{prefix}.{account_id}.{exp_s}"
    if not hmac.compare_digest(sig, _mac(secret_for(), signed)):
        raise SessionError("bad session signature")
    now = int(time.time()) if now is None else int(now)
    if int(exp_s) <= now:
        raise SessionError("session expired")
    return account_id
