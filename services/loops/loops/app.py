"""The loops sign-in service — email/password auth for loops.mnem.com, mapping a passworded streamer to
on-chain writes done by the ONE operator key (streamers get no chain seat).

Three endpoints over the accounts book (a PRIVATE book whose content key this service holds — it reads the
password verifiers; it is NEVER public-read):
  POST /signup  {email, username, password}         -> {account_id}                 (files the account yObjs)
  POST /login   {email, password}                    -> {token, expires_at}          (mints a session)
  POST /streams {title, niche?, tagline?}  (Bearer)  -> {book_uuid, stream_id, …}    (provisions a stream)

Design choices (from the judge-paneled auth model + the critic pass):
  - Password verifier is scrypt + a rotatable server PEPPER (content.account); this service holds the
    pepper(s) and the accounts-book key IN-PROCESS (from Secret Manager in prod), never in the book.
  - Uniqueness is a SERVICE-TIER invariant — `book.file` has no compare-and-set, so signup is serialized
    behind a lock here (the single writer), making the by-username/by-email pointers actually enforcing.
  - Sessions are opaque bearer tokens held IN-PROCESS with a short TTL (a restart just re-logs-in — no
    session yType, no book write on the hot path). `/login` is rate-limited per (email, client-ip).
  - Provisioning a stream (create_book + mint the streamer's api key + a media capability) is the operator
    key's job; it is INJECTED as `provision_stream` so this service is testable with a fake and the chain
    wiring lives at the edge (`live_app`).
Public WATCHING never touches this service — it is zero-auth (the media server's public stream GET, EP-3).
"""
from __future__ import annotations

import secrets as _secrets
import threading
import time as _time
from typing import Any, Callable, Optional

from fastapi import Body, FastAPI, Header, HTTPException, Request

from content import account as acc


def create_app(book: Any, *, key: bytes, signer: Any, peppers: dict, active_pepper_id: str,
               provision_stream: Callable[..., dict],
               now: Callable[[], float] = _time.time,
               new_token: Callable[[], str] = lambda: _secrets.token_urlsafe(32),
               session_ttl: float = 12 * 60 * 60,
               login_max: int = 8, login_window: float = 5 * 60,
               email_max: int = 30, email_window: float = 30 * 60) -> FastAPI:
    """The sign-in app over an injected accounts `book` (this service holds its `key` — it reads verifiers)
    and `signer` (the operator, which files the account yObjs). `peppers` maps pepper_id→bytes (rotatable;
    `active_pepper_id` derives new verifiers); `provision_stream(account_id, title, …)->dict` does the
    chain+media provisioning (injected — a fake in tests). `now`/`new_token` are injected for deterministic
    tests. Sessions live in-process. `/login` is rate-limited TWO ways: per (email, ip) AND — crucially —
    per email ALONE (IP-independent), so an attacker rotating a spoofed `X-Forwarded-For` cannot reset the
    budget for a single account (the per-(email,ip) bucket resets, the per-email ceiling does not)."""
    app = FastAPI(title="mnem loops sign-in")
    if active_pepper_id not in peppers:
        raise ValueError("active_pepper_id must be present in peppers")

    def _pepper_for(pid: str) -> "Optional[bytes]":
        return peppers.get(pid)

    _signup_lock = threading.Lock()                     # the single-writer serialization (uniqueness)
    _state_lock = threading.Lock()                      # guards the in-process dicts below
    _sessions: dict = {}                                # token -> (account_id, expires_at)
    _login_hits: dict = {}                              # (email, ip) -> [timestamps]  (per-source limit)
    _email_hits: dict = {}                              # email      -> [timestamps]  (IP-independent ceiling)

    def _client_ip(request: Request) -> str:
        # A fronting proxy sets X-Forwarded-For; fall back to the socket peer. NOTE this is spoofable when
        # not behind a header-sanitizing proxy — which is exactly why the per-email ceiling below is
        # IP-INDEPENDENT (an attacker can rotate this, but not the per-email budget).
        xff = request.headers.get("x-forwarded-for")
        return (xff.split(",")[0].strip() if xff else None) or (request.client.host if request.client else "?")

    def _gc(t: float) -> None:
        """Bounded sweep (called under _state_lock): drop expired sessions + emptied rate buckets so the
        in-process maps don't grow without bound (a flood of distinct emails/IPs can't bloat memory)."""
        for tok in [tok for tok, (_a, exp) in _sessions.items() if exp < t]:
            _sessions.pop(tok, None)
        for k in [k for k, v in _login_hits.items() if all(t - h >= login_window for h in v)]:
            _login_hits.pop(k, None)
        for e in [e for e, v in _email_hits.items() if all(t - h >= email_window for h in v)]:
            _email_hits.pop(e, None)

    def _rate_limit(email: str, ip: str) -> None:
        with _state_lock:
            t = now()
            _gc(t)
            k = (email, ip)
            hits = [h for h in _login_hits.get(k, []) if t - h < login_window]
            eh = [h for h in _email_hits.get(email, []) if t - h < email_window]
            over = len(hits) >= login_max or len(eh) >= email_max
            hits.append(t); _login_hits[k] = hits            # record even a blocked attempt so a sustained
            eh.append(t); _email_hits[email] = eh            # flood keeps the counter pinned (no window slip)
            if over:
                raise HTTPException(status_code=429, detail="too many attempts; try again later")

    def _iso(t: float) -> str:
        return _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime(t))

    @app.get("/healthz")
    def healthz():
        return {"ok": True, "service": "live-signin"}

    @app.post("/signup", status_code=201)
    def signup(payload: dict = Body(...)):
        email = (payload.get("email") or "").strip()
        username = (payload.get("username") or "").strip()
        password = payload.get("password") or ""
        if not email or not username or not password:
            raise HTTPException(status_code=400, detail="email, username and password are required")
        with _signup_lock:                              # serialize: makes the pointer uniqueness real
            try:
                account = acc.signup(book, email, username, password,
                                     pepper=peppers[active_pepper_id], pepper_id=active_pepper_id,
                                     key=key, signer=signer, created_at=_iso(now()))
            except acc.UsernameTaken:
                raise HTTPException(status_code=409, detail="username is taken")
            except acc.EmailRegistered:
                raise HTTPException(status_code=409, detail="an account already exists for this email")
            except ValueError as e:
                raise HTTPException(status_code=400, detail=str(e))
        return {"account_id": account["account_id"], "username": account["username"]}

    @app.post("/login")
    def login(request: Request, payload: dict = Body(...)):
        email = acc.normalize_email(payload["email"]) if payload.get("email") else ""
        password = payload.get("password") or ""
        _rate_limit(email, _client_ip(request))
        rec = acc.login(book, email, password, pepper_for=_pepper_for, key=key) if email else None
        if not rec:
            raise HTTPException(status_code=401, detail="invalid email or password")  # uniform, no oracle
        # LAZY PEPPER ROTATION: if this verifier predates the active pepper, migrate it now — we hold the
        # just-verified password. Best-effort under the signup lock; a rotation failure must not fail login.
        if acc.verifier_pepper_id(rec.get("verifier", "")) != active_pepper_id:
            try:
                with _signup_lock:
                    acc.reset_password(book, rec["account_id"], password, pepper=peppers[active_pepper_id],
                                       pepper_id=active_pepper_id, key=key, signer=signer)
            except Exception:  # noqa: BLE001
                pass
        token = new_token()
        expires = now() + session_ttl
        with _state_lock:
            _sessions[token] = (rec["account_id"], expires)
        return {"token": token, "expires_at": _iso(expires), "username": rec["username"]}

    def _account_from_bearer(authorization: Optional[str]) -> str:
        token = (authorization or "").removeprefix("Bearer ").strip()
        with _state_lock:
            entry = _sessions.get(token)
            if not entry or entry[1] < now():
                _sessions.pop(token, None)              # prune an expired/invalid token
                raise HTTPException(status_code=401, detail="a valid session is required")
            return entry[0]

    @app.post("/streams", status_code=201)
    def create_stream(payload: dict = Body(...), authorization: Optional[str] = Header(default=None)):
        account_id = _account_from_bearer(authorization)
        title = (payload.get("title") or "").strip()
        if not title:
            raise HTTPException(status_code=400, detail="title is required")
        result = provision_stream(account_id=account_id, title=title,
                                  niche=payload.get("niche"), tagline=payload.get("tagline"))
        return result

    return app
