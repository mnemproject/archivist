"""mnembyte.net's front door (plan row A3, docs/mnembyte-net-plan.md).

The landing page in the mnem.com brand, the waiting list (this site's own: `waitlist.py`, plan row A3w), and,
when sign-in is on, "sign in with mnem.com" (C2: mnem.com is the OpenID issuer). With sign-in OFF
(`MNEMBYTE_FRONT_SIGNIN=off`, plan row A3w) the door is the landing text and the waiting list alone: no sign-in
button, and /signin, /oauth/callback, /signout and /spaces refuse. When sign-in is on, mnembyte.net is a
CONFIDENTIAL client: it proves itself at the token endpoint with its own key (`private_key_jwt`, ES256), and the
code is bound to this browser by PKCE (S256), `state` and `nonce`, all three kept in a short signed cookie for the
round trip.

A session exists only after the ID token passes every check in `verify_id_token`: an ES256 signature by a key the
issuer's JWKS names by `kid`, `iss`, `aud`, `exp`, `iat`, `nonce`, and `email_verified`. The session is a signed,
HttpOnly, `__Host-` cookie that lasts `session_seconds` (8 hours) — short, because roles and membership are
re-read from mnem.com (A6) rather than trusted for as long as a cookie lives.

Every page is plain HTML with the drive's own stylesheets: no inline script or style. The landing page alone
loads Cloudflare Turnstile, and only when a site key is configured.

The rules, each pinned by a test in tests/test_front.py:

1. **No session without a verified ID token.** A forged, altered, expired, or other-secret cookie is no session.
2. **The round trip is this browser's.** The callback needs the sign-in cookie it set; `state` must match it;
   the token request carries its PKCE verifier; the ID token must carry its nonce. The sign-in cookie is cleared
   whatever the outcome.
3. **A write needs a same-origin signal.** Sign-out and the waiting-list forms refuse a POST whose `Origin` (or,
   without one, `Sec-Fetch-Site`) is not this site.
4. **A waiting-list confirm link is confirmed by a button, never by opening it**: mail scanners open links.
5. **Everything shown is escaped**; every page is `no-store`, never framed, never referred.
6. **Sign-in off is no session at all**: no sign-in route answers, and no cookie is read as a session.
8. **A password session is the account's, now** (sign-in `password`, plan row N3): its cookie names the
   account and the account's session epoch, and is no session once the epoch has moved (sign out everywhere, a
   new password) — read from the account at most `EPOCH_CACHE_SECONDS` late. A cookie made in one sign-in mode
   is no session in another.
7. **www is not a second origin**: every request to `www.<this host>` is sent to this host (301; 308 for a
   method other than GET/HEAD), so a page is only ever served from one origin and its same-origin checks hold.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import logging
import secrets
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Optional
from urllib.parse import urlencode, quote, urlsplit

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature, encode_dss_signature
from fastapi import FastAPI, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool

log = logging.getLogger("mnembyte.front")

SESSION_COOKIE = "__Host-mb_session"
SIGNIN_COOKIE = "__Host-mb_signin"
SIGNIN_SECONDS = 600
ASSERTION_TYPE = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"
LEEWAY = 60                    # seconds of clock skew allowed on exp / iat
MAX_ORGS = 20                  # orgs carried in the session cookie (it must stay under the 4 KB cookie limit)
MAX_FIELD = 80                 # characters kept of each org's id, name and role
MAX_COOKIE = 3800              # a sealed session longer than this carries no orgs (browsers drop cookies over 4 KB)
JWKS_MAX_AGE = 6 * 3600        # a key the issuer has dropped stops being trusted within this long
MAX_FORM = 8192                # bytes of a waiting-list form read at most
EPOCH_CACHE_SECONDS = 60       # how late an instance may learn that an account's sessions were ended
SIGNIN_TRIES = 30              # sign-in attempts per client address per 10 minutes, in one instance
IP_FAILS_BEFORE_TURNSTILE = 5  # failed sign-ins from one client address in 15 minutes before Turnstile is asked
RESET_TRIES = 10               # reset asks per client address per 10 minutes, in one instance
HASHING_THREADS = 4            # password hashes at once per instance (argon2id at 19 MiB each)
HASH_QUEUE_MAX = 64            # hashes waiting before a sign-in is answered "busy"
INVITE_COOKIE = "__Host-mb_invite"
INVITE_SECONDS = 1800          # how long a sign-up page holds the invite it was opened with


class _Busy(Exception):
    """Too many password hashes are waiting in this instance."""

# Fetch(method, url, body, headers) -> (status, body). Injected in tests; `urllib_fetch` live.
Fetch = Callable[[str, str, Optional[bytes], dict], tuple]


def urllib_fetch(method: str, url: str, body: Optional[bytes], headers: dict) -> tuple:  # pragma: no cover — live
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


# ---- ES256 (JWS compact) --------------------------------------------------------------------------------------

class TokenError(Exception):
    """An ID token, a JWKS or a token answer that does not pass. The message is for the log, not the page."""


def b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def unb64u(text: str) -> bytes:
    if not isinstance(text, str) or any(c not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
                                         for c in text):
        raise TokenError("not base64url")
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def sign_es256(claims: dict, key: ec.EllipticCurvePrivateKey, *, kid: str) -> str:
    head = b64u(json.dumps({"alg": "ES256", "typ": "JWT", "kid": kid}, separators=(",", ":")).encode())
    body = b64u(json.dumps(claims, separators=(",", ":")).encode())
    r, s = decode_dss_signature(key.sign(f"{head}.{body}".encode("ascii"), ec.ECDSA(hashes.SHA256())))
    return f"{head}.{body}.{b64u(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}"


def public_jwk(key: ec.EllipticCurvePrivateKey, *, kid: str) -> dict:
    """The public half as a JWK — what mnem.com's OIDC_CLIENTS registers for this client."""
    nums = key.public_key().public_numbers()
    return {"kty": "EC", "crv": "P-256", "kid": kid, "use": "sig", "alg": "ES256",
            "x": b64u(nums.x.to_bytes(32, "big")), "y": b64u(nums.y.to_bytes(32, "big"))}


def key_from_jwk(jwk: Any) -> ec.EllipticCurvePublicKey:
    if not isinstance(jwk, dict) or jwk.get("kty") != "EC" or jwk.get("crv") != "P-256" or "d" in jwk:
        raise TokenError("not a public P-256 key")
    if jwk.get("alg") not in (None, "ES256") or jwk.get("use") not in (None, "sig"):
        raise TokenError("not a signing key for ES256")
    x, y = unb64u(jwk.get("x", "")), unb64u(jwk.get("y", ""))
    if len(x) != 32 or len(y) != 32:
        raise TokenError("bad coordinates")
    try:
        return ec.EllipticCurvePublicNumbers(int.from_bytes(x, "big"), int.from_bytes(y, "big"),
                                             ec.SECP256R1()).public_key()
    except ValueError as e:
        raise TokenError("not a point on P-256") from e


def verify_es256(token: str, key_for: Callable[[str], ec.EllipticCurvePublicKey]) -> dict:
    """The claims of an ES256 compact JWS whose signature verifies under `key_for(kid)`."""
    if not isinstance(token, str) or token.count(".") != 2:
        raise TokenError("not a compact JWS")
    h, b, s = token.split(".")
    try:
        header = json.loads(unb64u(h))
    except ValueError as e:
        raise TokenError("bad header") from e
    if not isinstance(header, dict) or header.get("alg") != "ES256":
        raise TokenError("alg must be ES256")
    if "crit" in header:
        raise TokenError("crit is not supported")
    kid = header.get("kid")
    if not isinstance(kid, str) or not kid:
        raise TokenError("no kid")
    sig = unb64u(s)
    if len(sig) != 64:
        raise TokenError("bad signature length")
    der = encode_dss_signature(int.from_bytes(sig[:32], "big"), int.from_bytes(sig[32:], "big"))
    try:
        key_for(kid).verify(der, f"{h}.{b}".encode("ascii"), ec.ECDSA(hashes.SHA256()))
    except InvalidSignature as e:
        raise TokenError("signature does not verify") from e
    try:
        claims = json.loads(unb64u(b))
    except ValueError as e:
        raise TokenError("bad claims") from e
    if not isinstance(claims, dict):
        raise TokenError("claims are not an object")
    return claims


class Jwks:
    """The issuer's signing keys by `kid`, fetched when a token names a kid not yet known — at most once every
    `refetch_seconds`, so a token naming a made-up kid cannot make this drive hammer the issuer."""

    def __init__(self, fetch: Fetch, url: str, *, clock: Callable[[], float] = time.time,
                 refetch_seconds: float = 60.0, max_age: float = JWKS_MAX_AGE):
        self._fetch, self._url, self._clock, self._every, self._max_age = fetch, url, clock, refetch_seconds, max_age
        self._keys: dict = {}
        self._at: Optional[float] = None
        self._lock = threading.Lock()

    def _load(self) -> None:
        try:
            status, body = self._fetch("GET", self._url, None, {"accept": "application/json"})
        except Exception as e:  # noqa: BLE001 — an unreachable issuer is a refused sign-in, never a crash
            raise TokenError(f"jwks could not be fetched: {e}") from e
        if status != 200:
            raise TokenError(f"jwks answered {status}")
        try:
            doc = json.loads(body)
        except ValueError as e:
            raise TokenError("jwks is not JSON") from e
        keys = {}
        listed = doc.get("keys") if isinstance(doc, dict) else None
        for jwk in listed if isinstance(listed, list) else []:
            try:
                if isinstance(jwk.get("kid"), str):
                    keys[jwk["kid"]] = key_from_jwk(jwk)
            except (TokenError, AttributeError, ValueError, TypeError):
                continue                                      # one odd key never hides the others
        self._keys = keys

    def key(self, kid: str) -> ec.EllipticCurvePublicKey:
        with self._lock:
            now = self._clock()
            stale = self._at is not None and now - self._at >= self._max_age
            if stale or (kid not in self._keys and (self._at is None or now - self._at >= self._every)):
                self._at = now
                self._load()
            if kid not in self._keys:
                raise TokenError(f"no key {kid!r} in the issuer's jwks")
            return self._keys[kid]


def verify_id_token(token: str, *, jwks: Jwks, issuer: str, client_id: str, nonce: str, now: float) -> dict:
    """The claims of an ID token that passes EVERY check, or `TokenError`."""
    claims = verify_es256(token, jwks.key)
    if claims.get("iss") != issuer:
        raise TokenError("wrong iss")
    aud = claims.get("aud")
    if isinstance(aud, list):
        if client_id not in aud or (len(aud) > 1 and claims.get("azp") != client_id):
            raise TokenError("wrong aud")
    elif aud != client_id:
        raise TokenError("wrong aud")
    exp, iat = claims.get("exp"), claims.get("iat")
    if not isinstance(exp, int) or isinstance(exp, bool) or now >= exp + LEEWAY:
        raise TokenError("expired")
    if not isinstance(iat, int) or isinstance(iat, bool) or iat > now + LEEWAY:
        raise TokenError("issued in the future")
    if not isinstance(claims.get("nonce"), str) or not hmac.compare_digest(claims["nonce"].encode(), nonce.encode()):
        raise TokenError("wrong nonce")
    if claims.get("email_verified") is not True:
        raise TokenError("email not verified")
    if not isinstance(claims.get("sub"), str) or not claims["sub"] or not isinstance(claims.get("email"), str):
        raise TokenError("no subject or email")
    return claims


# ---- signed cookies -------------------------------------------------------------------------------------------

class Sealer:
    """`payload.mac` cookies: HMAC-SHA256 under a key derived for ONE purpose, so a sign-in cookie is never a
    session cookie. Opening checks the mac, then `exp` (and `iat` not in the future)."""

    def __init__(self, secret: bytes, purpose: str):
        if len(secret) < 32:
            raise ValueError("the session secret must be at least 32 bytes")
        self._key = hmac.new(secret, f"mnembyte.front.{purpose}.v1".encode(), hashlib.sha256).digest()

    def seal(self, payload: dict) -> str:
        body = b64u(json.dumps(payload, separators=(",", ":")).encode())
        return f"{body}.{b64u(hmac.new(self._key, body.encode(), hashlib.sha256).digest())}"

    def open(self, value: Optional[str], *, now: float) -> Optional[dict]:
        if not value or value.count(".") != 1:
            return None
        body, mac = value.split(".")
        want = b64u(hmac.new(self._key, body.encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(mac.encode("utf-8", "replace"), want.encode()):
            return None
        try:
            payload = json.loads(unb64u(body))
        except (ValueError, TokenError):
            return None
        if not isinstance(payload, dict):
            return None
        exp, iat = payload.get("exp"), payload.get("iat")
        if not isinstance(exp, (int, float)) or now >= exp or not isinstance(iat, (int, float)) or iat > now + LEEWAY:
            return None
        return payload


# ---- configuration --------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class FrontDoor:
    waitlist: Any                                 # waitlist.Waitlist: the list this site keeps itself
    signin: bool = True                           # False: the waiting list only (MNEMBYTE_FRONT_SIGNIN=off)
    issuer: Optional[str] = None                  # https://mnem.com (sign-in on only)
    client_id: Optional[str] = None               # mnembyte
    client_key: Optional[ec.EllipticCurvePrivateKey] = None   # this site's assertion key (its public JWK is registered)
    client_kid: Optional[str] = None
    session_secret: Optional[bytes] = None
    product: str = "mnembyte"
    session_seconds: int = 8 * 3600
    turnstile: Any = None                         # waitlist.Turnstile: the site key shown, the secret checked
    reels_base: Optional[str] = None              # https://reels.mnembyte.net: where the old reels addresses went
    accounts: Any = None                          # accounts.Accounts: sign-in with a password (plan rows N1-N5)

    def __post_init__(self):
        if self.waitlist is None:
            raise ValueError("the front door needs its waiting list")
        if self.accounts is not None:
            if not self.signin or not self.session_secret:
                raise ValueError("password sign-in needs sign-in on and a session secret")
        elif self.signin and not (self.issuer and self.client_id and self.client_key is not None and self.client_kid
                                  and self.session_secret):
            raise ValueError("sign-in needs the issuer, the client id, key and kid, and a session secret")

    @property
    def mode(self) -> str:
        """`off`, `password` (this site's own accounts) or `mnem.com` (the OIDC client)."""
        return "off" if not self.signin else ("password" if self.accounts is not None else "mnem.com")

    @property
    def turnstile_site_key(self) -> Optional[str]:
        return self.turnstile.site_key if self.turnstile is not None else None

    @property
    def authorize_endpoint(self) -> str:
        return self.issuer.rstrip("/") + "/oauth2/authorize"

    @property
    def token_endpoint(self) -> str:
        return self.issuer.rstrip("/") + "/oauth2/token"

    @property
    def jwks_uri(self) -> str:
        return self.issuer.rstrip("/") + "/.well-known/jwks.json"


def parse_client_key(pem: str) -> ec.EllipticCurvePrivateKey:
    try:
        key = serialization.load_pem_private_key(pem.encode(), password=None)
    except TypeError as e:                                 # an encrypted PEM: the key must be stored unencrypted
        raise ValueError("the client key must be an unencrypted PEM") from e
    if not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(key.curve, ec.SECP256R1):
        raise ValueError("the client key must be a P-256 private key")
    return key


# The reels service answered at mnembyte.net before the drive did (plan G1/G2); these are its top-level paths.
# None of them is a drive path, so each is sent on, path and query exactly as asked, to where reels lives now.
# A 308 keeps the method and body for a browser, httpx or curl -L — but NOT for Python's urllib, which follows
# a 307/308 only on GET/HEAD: the reels client must call reels.mnembyte.net directly before the cut-over.
REEL_PREFIXES = ("members", "t", "skills", "signup", "login", "admin", "libs", "like", "unlike", "turnstile",
                 "push", "profile", "me", "limits", "flag", "feed", "api-keys")
_ALL_METHODS = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]
_PATH_SAFE = "/%:@!$&'()*+,;=-._~"


def _asked_path(request: Request) -> str:
    """The path as the client sent it (still percent-encoded: `%2F` stays `%2F`), made header-safe: any raw byte
    outside ASCII or a space is escaped. Starlette's `url.path` is DECODED, which would turn `a%2Fb` into `a/b`."""
    raw = request.scope.get("raw_path")
    text = raw.decode("latin-1") if raw else request.url.path
    return quote(text.split("?", 1)[0], safe=_PATH_SAFE, encoding="latin-1" if raw else "utf-8")


def register_reel_redirects(app: FastAPI, reels_base: str) -> None:
    to = reels_base.rstrip("/")

    def moved(request: Request) -> Response:
        q = request.url.query
        return Response(status_code=308, headers={"Location": to + _asked_path(request) + ("?" + q if q else ""),
                                                  "Cache-Control": "no-store"})

    for p in REEL_PREFIXES:
        app.add_api_route(f"/{p}", moved, methods=_ALL_METHODS, include_in_schema=False)
        app.add_api_route(f"/{p}/{{rest:path}}", moved, methods=_ALL_METHODS, include_in_schema=False)


# ---- pages ----------------------------------------------------------------------------------------------------

OPERATOR = "Portkey Technologies Pte Ltd"


def _e(s: Any) -> str:
    return html.escape(str(s if s is not None else ""), quote=True)


TURNSTILE = "https://challenges.cloudflare.com"


def csp(turnstile: bool) -> str:
    script = f"'self' {TURNSTILE}" if turnstile else "'self'"
    frame = TURNSTILE if turnstile else "'none'"
    return (f"default-src 'none'; script-src {script}; frame-src {frame}; style-src 'self'; img-src 'self' data:; "
            "form-action 'self'; frame-ancestors 'none'; base-uri 'none'")


def page_headers(turnstile: bool = False) -> dict:
    return {"Content-Security-Policy": csp(turnstile), "Cache-Control": "no-store", "Pragma": "no-cache",
            "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY"}


def _shell(title: str, body: str, *, turnstile: bool = False) -> str:
    from . import pages
    cf = ('<script src="https://challenges.cloudflare.com/turnstile/v0/api.js" async defer></script>'
          if turnstile else "")
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<meta name="referrer" content="no-referrer"><title>{_e(title)}</title>'
            f'<link rel="stylesheet" href="{pages._v("tokens.css")}">'
            f'<link rel="stylesheet" href="{pages._v("front.css")}">{cf}</head><body class="front">'
            f'<header class="front-bar"><a class="front-mark" href="/">mnembyte</a></header>'
            f'<main class="front-main">{body}</main>'
            f'<footer class="front-foot">mnembyte is run by {_e(OPERATOR)} · files are kept in a mnem archive, '
            f'encrypted, and you can take them with you</footer></body></html>')


def _waitlist_form(site_key: Optional[str]) -> str:
    widget = f'<div class="cf-turnstile" data-sitekey="{_e(site_key)}"></div>' if site_key else ""
    return ('<form class="front-form" method="post" action="/waitlist">'
            '<label for="email">Your email address</label>'
            '<input id="email" name="email" type="email" required autocomplete="email" maxlength="254">'
            f'{widget}<button type="submit">Join the waiting list</button></form>')


SPACE_MAKERS = ("owner", "admin")


def _space_line(state: Any, *, kind: str, org_id: str = "", can_make: bool = True) -> str:
    """What a space's state reads as, and the button to make one (a POST to /spaces) when there is none."""
    if state == "unavailable":
        return '<span class="front-note">cannot be read right now</span>'
    if not isinstance(state, dict):
        if not can_make:
            return '<span class="front-note">no space yet — its owner or an admin can make it</span>'
        hidden = f'<input type="hidden" name="org_id" value="{_e(org_id)}">' if kind == "org" else ""
        return ('<form method="post" action="/spaces" class="front-inline">'
                f'<input type="hidden" name="kind" value="{_e(kind)}">{hidden}'
                '<button type="submit" class="front-ghost">Make the space</button></form>')
    st = state.get("state")
    if st == "ready":
        return '<span class="front-ready">ready</span>'
    if st == "sealing":
        return '<span class="front-note">almost ready — its key is being sealed</span>'
    if st == "refused":
        again = ('<form method="post" action="/spaces" class="front-inline">'
                 f'<input type="hidden" name="kind" value="{_e(kind)}">'
                 + (f'<input type="hidden" name="org_id" value="{_e(org_id)}">' if kind == "org" else "")
                 + '<button type="submit" class="front-ghost">Ask again</button></form>') if can_make else ""
        return f'<span class="front-note">could not be made: {_e(state.get("refused_reason"))}</span> {again}'
    return '<span class="front-note">being prepared — this takes a few minutes</span>'


def landing_page(session: Optional[dict], site_key: Optional[str], spaces: Optional[dict] = None, *,
                 signin: bool = True, password: bool = False) -> str:
    if session:
        spaces = spaces if spaces is not None else {}
        rows = []
        for o in session.get("orgs") or []:
            if not isinstance(o, dict):
                continue
            line = (_space_line(spaces.get(("org", o.get("org_id"))), kind="org", org_id=str(o.get("org_id") or ""),
                                can_make=o.get("role") in SPACE_MAKERS) if spaces.get("enabled") else "")
            rows.append(f"<li>{_e(o.get('name'))} <span class=\"front-role\">{_e(o.get('role'))}</span> {line}</li>")
        mine = (f'<h2>Your space</h2><p>{_space_line(spaces.get(("personal", session.get("sub"))), kind="personal")}</p>'
                if spaces.get("enabled") else '<p class="front-note">Your files will appear here.</p>')
        body = (f'<h1>Your drive</h1><p>Signed in as <strong class="front-who">{_e(session.get("email"))}</strong>.</p>'
                + mine
                + (f'<h2>Organisations</h2><ul class="front-orgs">{"".join(rows)}</ul>' if rows else "")
                + '<form method="post" action="/signout"><button type="submit" class="front-ghost">Sign out</button>'
                '</form>'
                + ('<form method="post" action="/signout/everywhere"><button type="submit" class="front-ghost">'
                   'Sign out everywhere</button></form>' if password else ""))
        return _shell("mnembyte", body)
    body = ('<h1>A drive you can take with you.</h1>'
            '<p class="front-lede">Files in folders, shared with people or by link — kept in a mnem archive, '
            'encrypted, on a chain. Leave whenever you like, with everything.</p>'
            + ('<p><a class="front-button" href="/signin">Sign in</a></p>'
               '<p class="front-note">Invited? Make your account from the link in your invitation.</p>'
               if signin and password else "")
            + ('<p><a class="front-button" href="/signin">Sign in with mnem.com</a></p>'
               '<p class="front-note">Invited? Sign in with the address the invitation went to.</p>'
               if signin and not password else "")
            + '<h2>By invitation, for now</h2><p>Join the waiting list and we will write when there is a place.</p>'
            + _waitlist_form(site_key))
    return _shell("mnembyte", body, turnstile=bool(site_key))


def message_page(title: str, message: str, *, action: str = "", turnstile: bool = False) -> str:
    return _shell(f"{title} · mnembyte", f"<h1>{_e(title)}</h1><p>{_e(message)}</p>{action}", turnstile=turnstile)


FRONT_CSS = """
body.front{margin:0;background:var(--paper);color:var(--ink);font-family:var(--font-body)}
.front-bar{border-bottom:1px solid var(--line-strong);padding:14px 16px}
.front-mark{font-family:var(--font-display);font-weight:700;text-decoration:none;color:inherit}
.front-main{max-width:40rem;margin:0 auto;padding:48px 16px}
.front-main h1{font-family:var(--font-display);font-size:2rem;line-height:1.15;margin:0 0 16px}
.front-main h2{font-size:1.1rem;margin:40px 0 8px}
.front-lede{font-size:1.1rem;line-height:1.5}
.front-button,.front-form button{display:inline-block;background:var(--accent);color:var(--ink-inverse);
  border:0;padding:10px 16px;font:inherit;text-decoration:none;cursor:pointer}
.front-ghost{background:none;border:1px solid var(--line-strong);padding:8px 14px;font:inherit;color:inherit;cursor:pointer}
.front-form{display:flex;flex-direction:column;gap:10px;max-width:24rem}
.front-button:hover,.front-form button:hover{background:var(--accent-deep)}
.front-form input{font:inherit;padding:8px;border:1px solid var(--line-strong);background:transparent;color:inherit}
.front-who,.front-role{font-family:var(--font-mono)}
.front-orgs{padding-left:18px}
.front-inline{display:inline}
.front-ready{font-family:var(--font-mono);color:var(--ok)}
.front-note{color:var(--ink-muted)}
.front-foot{border-top:1px solid var(--line-strong);padding:16px;font-size:.85rem;color:var(--ink-muted)}
"""


# ---- routes ---------------------------------------------------------------------------------------------------

def _thread(job: Callable[[], None]) -> None:  # pragma: no cover — live
    threading.Thread(target=job, daemon=True).start()


def register_front_door(app: FastAPI, door: FrontDoor, *, public_base: str, fetch: Fetch = urllib_fetch,
                        clock: Callable[[], float] = time.time, spaces: Any = None,
                        defer: Callable[[Callable[[], None]], None] = _thread) -> None:
    """`spaces` (`spaces.Spaces`, plan row A4b) shows each signed-in person their space and their organisations'
    spaces, and makes one on a POST to /spaces; without it the signed-in page says files will appear."""
    base = public_base.rstrip("/")
    if spaces is not None and not door.signin:
        raise ValueError("spaces need sign-in: a space is asked for by a signed-in person")
    if door.reels_base:
        if door.reels_base.rstrip("/") == base:
            raise ValueError("the reels base is this drive's own origin: every reels path would redirect to itself")
        register_reel_redirects(app, door.reels_base)
    register_www_redirect(app, base)
    from .waitlist import IpWindow, clean_email
    joins = IpWindow(clock=clock)

    def _html(body: str, status: int = 200, *, turnstile: bool = False) -> HTMLResponse:
        return HTMLResponse(body, status_code=status, headers=page_headers(turnstile))

    def _cookie(resp: Response, name: str, value: str, max_age: int) -> None:
        resp.set_cookie(name, value, max_age=max_age, path="/", secure=True, httponly=True, samesite="lax")

    def _drop(resp: Response, name: str) -> None:
        resp.delete_cookie(name, path="/", secure=True, httponly=True, samesite="lax")

    if door.signin:
        redirect_uri = base + "/oauth/callback"
        sessions, signins = Sealer(door.session_secret, "session"), Sealer(door.session_secret, "signin")
        jwks = Jwks(fetch, door.jwks_uri, clock=clock) if door.mode == "mnem.com" else None

    epochs: dict = {}
    epochs_lock = threading.Lock()

    def account_epoch(aid: str) -> Optional[int]:
        """The account's session epoch, read at most EPOCH_CACHE_SECONDS late; None if there is no account."""
        now = clock()
        with epochs_lock:
            got = epochs.get(aid)
        if got is not None and now - got[1] < EPOCH_CACHE_SECONDS:
            return got[0]
        account = door.accounts.get(aid)
        epoch = account.epoch if account is not None else None
        with epochs_lock:
            if len(epochs) > 10_000:
                epochs.clear()
            held = epochs.get(aid)
            # A read saying there is no account (closed or deleted) is final: the session ends. Otherwise never
            # put back an OLDER epoch than one already known (a read that began before an end_sessions).
            if epoch is None or held is None or held[0] is None or epoch >= held[0]:
                epochs[aid] = (epoch, now)
            else:
                epoch = held[0]
        return epoch

    def forget_epoch(aid: str, epoch: int) -> None:
        """This instance ended `aid`'s sessions: it knows the new epoch at once."""
        with epochs_lock:
            epochs[aid] = (epoch, clock())

    def session_of(request: Request) -> Optional[dict]:
        if not door.signin:
            return None                                    # rule 6: sign-in off is no session at all
        got = sessions.open(request.cookies.get(SESSION_COOKIE), now=clock())
        if got is None or got.get("via", "mnem.com") != door.mode:
            return None                                    # rule 8: a cookie of another mode is no session
        if door.mode == "password":
            aid, epoch = got.get("aid"), got.get("epoch")
            if not isinstance(aid, str) or not isinstance(epoch, int) or isinstance(epoch, bool):
                return None
            try:
                if account_epoch(aid) != epoch:
                    return None                            # rule 8: the account's sessions were ended
            except Exception:  # noqa: BLE001 — an account that cannot be read is no session, never a 500
                log.warning("mnembyte front: an account could not be read for a session", exc_info=True)
                return None
        return got

    app.state.front_session_of = session_of

    _same_origin = _same_origin_of(base)

    def _refused() -> HTMLResponse:
        return _html(message_page("That did not come from mnembyte", "Go back to mnembyte.net and try again."), 403)

    _register_waitlist(app, door, base=base, html=_html, same_origin=_same_origin, clock=clock, joins=joins,
                       clean_email=clean_email)

    @app.get("/")
    def landing(request: Request):
        site_key = door.turnstile_site_key
        session = session_of(request)
        return _html(landing_page(session, site_key, _spaces_for(session), signin=door.signin,
                                  password=door.mode == "password"),
                     turnstile=bool(site_key) and not session)

    if not door.signin:                                    # rule 6: no sign-in route answers
        def closed(request: Request):
            return _html(message_page("Sign-in is not open yet",
                                      "mnembyte is by invitation for now. Join the waiting list on mnembyte.net "
                                      "and we will write when there is a place."), 404)
        for path in ("/signin", "/oauth/callback", "/signout", "/spaces"):
            app.add_api_route(path, closed, methods=_ALL_METHODS, include_in_schema=False)

    def _spaces_for(session: Optional[dict]) -> Optional[dict]:
        """The signed-in person's spaces, each advanced if the custodian has answered. A space that cannot be
        read says so; the page never fails for it."""
        if spaces is None or not session:
            return None
        from .spaces import ORG, PERSONAL
        out: dict = {"enabled": True}
        wanted = [(PERSONAL, session.get("sub"))] + [(ORG, o.get("org_id")) for o in session.get("orgs") or []
                                                     if isinstance(o, dict) and o.get("org_id")]
        for kind, owner in wanted:
            try:
                out[(kind, owner)] = spaces.refresh(kind, owner)
            except Exception:  # noqa: BLE001 — a registry or request book that cannot be read right now
                log.warning("mnembyte front: a space could not be read", exc_info=True)
                out[(kind, owner)] = "unavailable"
        return out

    if not door.signin:
        return

    @app.post("/spaces")
    async def make_space(request: Request):
        if not _same_origin(request):
            return _refused()
        session = await run_in_threadpool(session_of, request)      # it may read the account store
        if not session:
            return RedirectResponse("/signin", status_code=303, headers=page_headers())
        if spaces is None:
            return _html(message_page("Spaces are not open yet", "Please try again later."), 404)
        from urllib.parse import parse_qs
        from .spaces import ORG, PERSONAL, SpaceError
        raw = await request.body()
        if len(raw) > MAX_FORM:
            return _html(message_page("That form was too large", "Go back and try again."), 413)
        form = parse_qs(raw.decode("utf-8", "replace"))
        kind = (form.get("kind") or [""])[0]
        try:
            if kind == PERSONAL:
                spaces.ensure(PERSONAL, session["sub"], by=session["sub"])
            elif kind == ORG:
                org_id = (form.get("org_id") or [""])[0]
                # the role is the one mnem.com put in this session at sign-in — never one the form says
                role = next((o.get("role") for o in session.get("orgs") or []
                             if isinstance(o, dict) and o.get("org_id") == org_id), None)
                if not org_id or role is None:
                    return _html(message_page("That is not one of your organisations", "Go back and try again."), 403)
                spaces.ensure(ORG, org_id, by=session["sub"], role=role)
            else:
                return _html(message_page("That is not a kind of space", "Go back and try again."), 400)
        except SpaceError as e:
            return _html(message_page("That space cannot be made by you", str(e)), 403)
        except Exception:  # noqa: BLE001 — the registry or the request book could not be written right now
            log.warning("mnembyte front: a space could not be requested", exc_info=True)
            return _html(message_page("Your space could not be requested right now", "Please try again in a minute."),
                         503)
        return RedirectResponse("/", status_code=303, headers=page_headers())

    if door.mode == "password":
        _register_password(app, door, html=_html, cookie=_cookie, drop=_drop, sessions=sessions,
                           same_origin=_same_origin, refused=_refused, session_of=session_of, clock=clock,
                           forget_epoch=forget_epoch, defer=defer)
        return

    @app.get("/signin")
    def signin(request: Request):
        now = clock()
        state, nonce, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(24), secrets.token_urlsafe(48)
        challenge = b64u(hashlib.sha256(verifier.encode("ascii")).digest())
        query = urlencode({"client_id": door.client_id, "redirect_uri": redirect_uri, "response_type": "code",
                           "scope": "openid email orgs", "state": state, "nonce": nonce,
                           "code_challenge": challenge, "code_challenge_method": "S256"})
        resp = RedirectResponse(f"{door.authorize_endpoint}?{query}", status_code=303, headers=page_headers())
        _cookie(resp, SIGNIN_COOKIE, signins.seal({"state": state, "nonce": nonce, "verifier": verifier,
                                                   "iat": int(now), "exp": int(now) + SIGNIN_SECONDS}),
                SIGNIN_SECONDS)
        return resp

    @app.get("/oauth/callback")
    def callback(request: Request):
        now = clock()
        trip = signins.open(request.cookies.get(SIGNIN_COOKIE), now=now)

        def done(resp: Response) -> Response:
            _drop(resp, SIGNIN_COOKIE)                     # one use, whatever the outcome
            return resp

        again = '<p><a class="front-button" href="/signin">Sign in again</a></p>'
        if trip is None:
            return done(_html(message_page("That sign-in has expired",
                                           "Start again from mnembyte.net.", action=again), 400))
        q = request.query_params
        if any(len(q.getlist(k)) != 1 for k in q.keys()):
            return done(_html(message_page("That sign-in was not valid", "Start again.", action=again), 400))
        state = q.get("state")
        if not isinstance(state, str) or not hmac.compare_digest(state.encode(), str(trip.get("state")).encode()):
            return done(_html(message_page("That sign-in was not started here", "Start again from mnembyte.net.",
                                           action=again), 400))
        if q.get("error"):
            described = q.get("error_description") or ""
            if q.get("error") == "access_denied" and "confirm your email" in described.lower():
                return done(_html(message_page(
                    "Confirm your mnem.com email first",
                    "mnem.com sent a link to your address when you signed up. Open it, then sign in here again.",
                    action=again), 403))
            if q.get("error") == "access_denied":
                site_key = door.turnstile_site_key
                return done(_html(message_page(
                    "mnembyte is by invitation for now",
                    q.get("error_description") or "Join the waiting list and we will write when there is a place.",
                    action=_waitlist_form(site_key), turnstile=bool(site_key)), 403, turnstile=bool(site_key)))
            return done(_html(message_page("mnem.com did not sign you in", q.get("error_description") or q["error"],
                                           action=again), 400))
        code = q.get("code")
        if not code:
            return done(_html(message_page("That sign-in was not valid", "Start again.", action=again), 400))

        assertion = sign_es256({"iss": door.client_id, "sub": door.client_id, "aud": door.token_endpoint,
                                "iat": int(now), "exp": int(now) + 60, "jti": secrets.token_urlsafe(24)},
                               door.client_key, kid=door.client_kid)
        form = urlencode({"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri,
                          "code_verifier": trip.get("verifier", ""), "client_assertion_type": ASSERTION_TYPE,
                          "client_assertion": assertion}).encode()
        try:
            status, body = fetch("POST", door.token_endpoint, form,
                                 {"content-type": "application/x-www-form-urlencoded", "accept": "application/json"})
        except Exception:  # noqa: BLE001 — any transport failure is "try again", never a session
            log.warning("mnembyte front: the token endpoint could not be reached", exc_info=True)
            return done(_html(message_page("mnem.com could not be reached", "Please try again in a minute.",
                                           action=again), 503))
        try:
            answer = json.loads(body)
        except ValueError:
            answer = None
        if status != 200 or not isinstance(answer, dict) or not isinstance(answer.get("id_token"), str):
            log.warning("mnembyte front: the token endpoint answered %s", status)
            return done(_html(message_page("mnem.com did not finish the sign-in", "Please start again.",
                                           action=again), 502))
        try:
            claims = verify_id_token(answer["id_token"], jwks=jwks, issuer=door.issuer, client_id=door.client_id,
                                     nonce=str(trip.get("nonce")), now=now)
        except TokenError as e:
            log.warning("mnembyte front: an ID token was refused: %s", e)
            return done(_html(message_page("That sign-in could not be verified", "Please start again.",
                                           action=again), 400))
        listed = claims.get("orgs") if isinstance(claims.get("orgs"), list) else []
        orgs = [{k: str(o.get(k) or "")[:MAX_FIELD] for k in ("org_id", "name", "role")}
                for o in listed if isinstance(o, dict)][:MAX_ORGS]
        session = {"via": "mnem.com", "sub": claims["sub"], "email": claims["email"], "orgs": orgs,
                   "iat": int(now), "exp": int(now) + door.session_seconds}
        sealed = sessions.seal(session)
        if len(sealed) > MAX_COOKIE:                       # never a cookie the browser would silently drop
            sealed = sessions.seal(dict(session, orgs=[]))
        if len(sealed) > MAX_COOKIE:
            log.warning("mnembyte front: a session too large to keep (sub %s)", claims["sub"][:64])
            return done(_html(message_page("That sign-in could not be kept", "Please contact us.",
                                           action=again), 400))
        resp = RedirectResponse("/", status_code=303, headers=page_headers())
        _cookie(resp, SESSION_COOKIE, sealed, door.session_seconds)
        return done(resp)

    @app.post("/signout")
    def signout(request: Request):
        if not _same_origin(request):
            return _refused()
        resp = RedirectResponse("/", status_code=303, headers=page_headers())
        _drop(resp, SESSION_COOKIE)
        return resp


def _password_form(action: str, *, email: str = "", email_fixed: bool = False, hidden: Optional[dict] = None,
                   new: bool = False, site_key: Optional[str] = None, button: str = "Sign in") -> str:
    """A form for an address and a password (or a new one twice), posting to `action` on this site."""
    keep = "".join(f'<input type="hidden" name="{_e(k)}" value="{_e(v)}">' for k, v in (hidden or {}).items())
    who = (f'<p>For <strong class="front-who">{_e(email)}</strong></p>' if email_fixed else
           '<label for="email">Email address</label>'
           f'<input id="email" name="email" type="email" required autocomplete="username" maxlength="254" '
           f'value="{_e(email)}">')
    if new:
        pw = ('<label for="password">Choose a password (10 characters or more)</label>'
              '<input id="password" name="password" type="password" required minlength="10" maxlength="128" '
              'autocomplete="new-password">'
              '<label for="again">The same password again</label>'
              '<input id="again" name="again" type="password" required minlength="10" maxlength="128" '
              'autocomplete="new-password">')
    else:
        pw = ('<label for="password">Password</label>'
              '<input id="password" name="password" type="password" required maxlength="128" '
              'autocomplete="current-password">')
    widget = f'<div class="cf-turnstile" data-sitekey="{_e(site_key)}"></div>' if site_key else ""
    return (f'<form class="front-form" method="post" action="{_e(action)}">{keep}{who}{pw}{widget}'
            f'<button type="submit">{_e(button)}</button></form>')


async def _form(request: Request) -> Optional[dict]:
    """The posted form as {name: first value}, or None when it is larger than MAX_FORM."""
    from urllib.parse import parse_qs
    raw = await request.body()
    if len(raw) > MAX_FORM:
        return None
    return {k: v[0] for k, v in parse_qs(raw.decode("utf-8", "replace"), keep_blank_values=True).items()}


def _register_password(app: FastAPI, door: FrontDoor, *, html: Callable, cookie: Callable, drop: Callable,
                       sessions: Sealer, same_origin: Callable, refused: Callable, session_of: Callable,
                       clock: Callable[[], float], forget_epoch: Callable[[str, int], None],
                       defer: Callable[[Callable[[], None]], None]) -> None:
    """Sign-up from an invite, sign-in and sign-out with this site's own accounts (plan row N3), with the limits of
    plan row N4: per address (`Accounts.gate`: Turnstile after repeated failures, then a lock) and per client
    address in this instance (`SIGNIN_TRIES` tries, and Turnstile after `IP_FAILS_BEFORE_TURNSTILE` failures)."""
    from .accounts import AccountError, AddressTaken
    from .waitlist import IpWindow, clean_email
    _html, accounts, waitlist = html, door.accounts, door.waitlist
    tries = IpWindow(limit=SIGNIN_TRIES, seconds=600.0, clock=clock)
    ip_fails = IpWindow(limit=IP_FAILS_BEFORE_TURNSTILE, seconds=900.0, clock=clock)
    hashing: dict = {"limiter": None, "waiting": 0}

    async def hashed(fn: Callable, *args: Any) -> Any:
        """Run a call that hashes a password on its OWN few threads (an anyio CapacityLimiter), so a flood of
        sign-ins waits without holding the threads every other route needs; `Busy` past HASH_QUEUE_MAX."""
        import anyio
        if hashing["limiter"] is None:
            hashing["limiter"] = anyio.CapacityLimiter(HASHING_THREADS)
        if hashing["waiting"] >= HASH_QUEUE_MAX:
            raise _Busy()
        hashing["waiting"] += 1
        try:
            return await anyio.to_thread.run_sync(lambda: fn(*args), limiter=hashing["limiter"])
        finally:
            hashing["waiting"] -= 1

    def busy() -> HTMLResponse:
        return _html(message_page("mnembyte is busy", "Please try again in a minute."), 503)

    def mail_locked(email: str) -> None:
        def job() -> None:
            try:
                account = accounts.by_email(email)
                if account is None:
                    return                                  # an address with no account is mailed nothing
                waitlist.mailer.send(to=account.email, subject=f"Your {door.product} sign-in is paused",
                                     text=(f"Someone tried to sign in to {door.product} as this address many "
                                           "times with the wrong password, so sign-in is paused for a while. If "
                                           "it was you, wait, or reset your password from the sign-in page. If "
                                           "it was not, your password was not given away; consider changing it.\n"))
            except Exception:  # noqa: BLE001 — a notice that cannot be sent never fails the sign-in page
                log.warning("mnembyte front: a lock notice was not sent", exc_info=True)
        defer(job)

    def start_session(account: Any) -> Response:
        now = int(clock())
        sealed = sessions.seal({"via": "password", "aid": account.id, "sub": account.subject, "email": account.email,
                                "epoch": account.epoch, "orgs": [], "iat": now, "exp": now + door.session_seconds})
        resp = RedirectResponse("/", status_code=303, headers=page_headers())
        cookie(resp, SESSION_COOKIE, sealed, door.session_seconds)
        return resp

    def signin_page(status: int = 200, *, message: str = "", email: str = "",
                    turnstile: bool = False) -> HTMLResponse:
        site_key = door.turnstile_site_key if turnstile else None
        note = f'<p class="front-note">{_e(message)}</p>' if message else ""
        body = ('<h1>Sign in</h1>' + note + _password_form("/signin", email=email, site_key=site_key)
                + '<p class="front-note"><a href="/reset">Forgot your password?</a></p>'
                + '<p class="front-note">mnembyte is by invitation for now: make your account from the link in '
                  'your invitation.</p>')
        return _html(_shell("Sign in · mnembyte", body, turnstile=bool(site_key)), status, turnstile=bool(site_key))

    def signup_page(token: str, email: str, status: int = 200, *, message: str = "") -> HTMLResponse:
        site_key = door.turnstile_site_key
        note = f'<p class="front-note">{_e(message)}</p>' if message else ""
        body = ('<h1>Make your account</h1>' + note
                + _password_form("/signup", email=email, email_fixed=True, new=True, site_key=site_key,
                                 button="Make my account"))
        return _html(_shell("Make your account · mnembyte", body, turnstile=bool(site_key)), status,
                     turnstile=bool(site_key))

    def not_invited() -> HTMLResponse:
        return _html(message_page("That invitation is not valid",
                                  "It may have been used already, or it has expired. If you already made your "
                                  "account, sign in.", action='<p><a class="front-button" href="/signin">Sign in'
                                  '</a></p>'), 400)

    @app.get("/signin")
    def signin_form(request: Request):
        if session_of(request):
            return RedirectResponse("/", status_code=303, headers=page_headers())
        return signin_page()

    @app.post("/signin")
    async def signin(request: Request):
        if not same_origin(request):
            return refused()
        form = await _form(request)
        if form is None:
            return _html(message_page("That form was too large", "Go back and try again."), 413)
        email = clean_email(form.get("email", "")) or ""
        password = form.get("password", "")
        if not email or not password:
            return signin_page(400, message="That email address and password do not match.", email=email)
        ip = client_ip(request)
        bucket = ip_bucket(ip)
        if not tries.allow(bucket):
            return _html(message_page("Too many tries", "Please wait a little and try again."), 429)
        # the attempt is counted BEFORE the password is checked: a burst cannot all read "open"
        gate, stamp = await run_in_threadpool(accounts.begin, email)
        if gate == "busy":                                 # too many at once for this address: nothing is locked
            return _html(message_page("Too many tries for this address",
                                      "Too many sign-ins for it are under way. Please wait a little and try again."),
                         429)
        if gate == "locked":                               # refused before the password is even looked at
            return _html(message_page("Too many tries for this address",
                                      "Sign-in for it is paused for a while. Try again later, or reset your password.",
                                      action='<p><a class="front-button" href="/reset">Reset my password</a></p>'),
                         429)
        need = door.turnstile is not None and (gate == "turnstile" or ip_fails.full(bucket))
        if need and not await run_in_threadpool(door.turnstile.passes, form.get("cf-turnstile-response", ""),
                                                ip=ip):
            await run_in_threadpool(accounts.withdraw, email, stamp)       # never checked: it does not count
            return signin_page(400, message="Please show that you are a person, then sign in.", email=email,
                               turnstile=True)
        try:
            account = await hashed(accounts.check, email, password)
        except _Busy:
            await run_in_threadpool(accounts.withdraw, email, stamp)
            return busy()
        if account is None:
            ip_fails.allow(bucket)
            if await run_in_threadpool(accounts.failed, email, stamp):
                mail_locked(email)
            gate = await run_in_threadpool(accounts.gate, email)
            return signin_page(400, message="That email address and password do not match.", email=email,
                               turnstile=door.turnstile is not None and (gate != "open" or ip_fails.full(bucket)))
        await run_in_threadpool(accounts.note_success, email, stamp)
        return start_session(account)

    # ---- reset by email (plan row N5) ---------------------------------------------------------------------

    resets = IpWindow(limit=RESET_TRIES, seconds=600.0, clock=clock)

    def reset_page(status: int = 200, *, message: str = "", email: str = "") -> HTMLResponse:
        site_key = door.turnstile_site_key
        note = f'<p class="front-note">{_e(message)}</p>' if message else ""
        widget = f'<div class="cf-turnstile" data-sitekey="{_e(site_key)}"></div>' if site_key else ""
        body = ('<h1>Reset your password</h1>' + note
                + '<form class="front-form" method="post" action="/reset"><label for="email">Your email address</label>'
                  f'<input id="email" name="email" type="email" required autocomplete="username" maxlength="254" '
                  f'value="{_e(email)}">{widget}<button type="submit">Send me a link</button></form>')
        return _html(_shell("Reset your password · mnembyte", body, turnstile=bool(site_key)), status,
                     turnstile=bool(site_key))

    def new_password_page(token: str, email: str, status: int = 200, *, message: str = "") -> HTMLResponse:
        note = f'<p class="front-note">{_e(message)}</p>' if message else ""
        body = ('<h1>Choose a new password</h1>' + note
                + _password_form("/reset/confirm", email=email, email_fixed=True, hidden={"token": token}, new=True,
                                 button="Set my new password"))
        return _html(_shell("New password · mnembyte", body), status)

    def bad_reset() -> HTMLResponse:
        return _html(message_page("That link is not valid", "It may have been used already, or it has expired. "
                                  "Ask for a new one.", action='<p><a class="front-button" href="/reset">Reset my '
                                  'password</a></p>'), 400)

    def mail_reset(email: str) -> None:
        """Mint and mail a reset link, in the background: the page answers the same, as fast, for any address."""
        def job() -> None:
            try:
                got = accounts.start_reset(email)
                if got is None:
                    return
                account, token = got
                link = f"{door.waitlist.base}/reset/confirm?{urlencode({'token': token})}"
                waitlist.mailer.send(to=account.email, subject=f"Reset your {door.product} password",
                                     text=(f"Someone, we hope you, asked to reset the {door.product} password for "
                                           f"this address.\n\nChoose a new password:\n\n{link}\n\nThe link "
                                           "works once and lasts an hour. If it was not you, do nothing: your "
                                           "password stays as it is.\n"))
            except Exception:  # noqa: BLE001 — the page has answered; a mail that fails is logged
                log.warning("mnembyte front: a reset mail was not sent", exc_info=True)
        defer(job)

    def mail_changed(email: str) -> None:
        def job() -> None:
            try:
                waitlist.mailer.send(to=email, subject=f"Your {door.product} password was changed",
                                     text=(f"The password for your {door.product} account was just changed, and "
                                           "every other session signed out. If this was not you, reset it now "
                                           "from the sign-in page.\n"))
            except Exception:  # noqa: BLE001
                log.warning("mnembyte front: a password-changed notice was not sent", exc_info=True)
        defer(job)

    @app.get("/reset")
    def reset_form():
        return reset_page()

    @app.post("/reset")
    async def reset(request: Request):
        if not same_origin(request):
            return refused()
        form = await _form(request)
        if form is None:
            return _html(message_page("That form was too large", "Go back and try again."), 413)
        email = clean_email(form.get("email", ""))
        if email is None:
            return reset_page(400, message="That email address does not look right.")
        ip = client_ip(request)
        if not resets.allow(ip_bucket(ip)):
            return _html(message_page("Too many tries", "Please wait a little and try again."), 429)
        if door.turnstile is not None and not await run_in_threadpool(
                door.turnstile.passes, form.get("cf-turnstile-response", ""), ip=ip):
            return reset_page(400, message="We could not check that you are a person. Please try again.",
                              email=email)
        mail_reset(email)
        return _html(message_page("Check your email",
                                  f"If there is a mnembyte account for {email}, we are sending it a link to choose "
                                  "a new password. The link lasts an hour."))

    @app.get("/reset/confirm")
    def reset_confirm_form(token: str = ""):
        account = accounts.reset_for(token)
        if account is None:
            return bad_reset()
        return new_password_page(token, account.email)

    @app.post("/reset/confirm")
    async def reset_confirm(request: Request):
        if not same_origin(request):
            return refused()
        form = await _form(request)
        if form is None:
            return _html(message_page("That form was too large", "Go back and try again."), 413)
        token = form.get("token", "")
        account = await run_in_threadpool(accounts.reset_for, token)
        if account is None:
            return bad_reset()
        if form.get("password", "") != form.get("again", ""):
            return new_password_page(token, account.email, 400, message="The two passwords are not the same.")
        try:
            done = await hashed(accounts.finish_reset, token, form.get("password", ""))
        except _Busy:
            return busy()
        except AccountError as e:
            return new_password_page(token, account.email, 400, message=str(e))
        if done is None:
            return bad_reset()
        forget_epoch(done.id, done.epoch)
        mail_changed(done.email)
        return start_session(done)

    invites = Sealer(door.session_secret, "invite")

    def held_invite(request: Request) -> str:
        got = invites.open(request.cookies.get(INVITE_COOKIE), now=clock())
        return got.get("invite", "") if got else ""

    @app.get("/signup")
    def signup_form(request: Request, invite: str = ""):
        # The mailed link's token moves into an HttpOnly cookie and out of the address bar at once: the page
        # loads Turnstile's script, which can read the URL and the page, never an HttpOnly cookie.
        if invite:
            if waitlist.invited(invite) is None:
                return not_invited()
            now = int(clock())
            resp = RedirectResponse("/signup", status_code=303, headers=page_headers())
            cookie(resp, INVITE_COOKIE, invites.seal({"invite": invite, "iat": now, "exp": now + INVITE_SECONDS}),
                   INVITE_SECONDS)
            return resp
        token = held_invite(request)
        email = waitlist.invited(token) if token else None
        if email is None:
            return not_invited()
        return signup_page(token, email)

    @app.post("/signup")
    async def signup(request: Request):
        if not same_origin(request):
            return refused()
        form = await _form(request)
        if form is None:
            return _html(message_page("That form was too large", "Go back and try again."), 413)
        token = held_invite(request)
        email = await run_in_threadpool(waitlist.invited, token) if token else None
        if email is None:
            return not_invited()
        if door.turnstile is not None:
            ok = await run_in_threadpool(door.turnstile.passes, form.get("cf-turnstile-response", ""),
                                         ip=client_ip(request))
            if not ok:
                return signup_page(token, email, 400, message="We could not check that you are a person. "
                                                              "Please try again.")
        if form.get("password", "") != form.get("again", ""):
            return signup_page(token, email, 400, message="The two passwords are not the same.")
        try:
            account = await hashed(accounts.create, email, form.get("password", ""))
        except _Busy:
            return busy()
        except AddressTaken:
            await run_in_threadpool(waitlist.spend_invite, token)
            return _html(message_page("That address already has an account", "Sign in with it.",
                                      action='<p><a class="front-button" href="/signin">Sign in</a></p>'), 409)
        except AccountError as e:
            return signup_page(token, email, 400, message=str(e))
        await run_in_threadpool(waitlist.spend_invite, token)
        resp = start_session(account)
        drop(resp, INVITE_COOKIE)
        return resp

    @app.post("/signout")
    def signout(request: Request):
        if not same_origin(request):
            return refused()
        resp = RedirectResponse("/", status_code=303, headers=page_headers())
        drop(resp, SESSION_COOKIE)
        return resp

    @app.post("/signout/everywhere")
    def signout_everywhere(request: Request):
        if not same_origin(request):
            return refused()
        session = session_of(request)
        resp = RedirectResponse("/", status_code=303, headers=page_headers())
        if session:
            ended = accounts.end_sessions(session["aid"])
            forget_epoch(session["aid"], ended.epoch)
        drop(resp, SESSION_COOKIE)
        return resp



def _same_origin_of(base: str) -> Callable[[Request], bool]:
    """A form post from this site's own page. `Origin` decides when it names an origin. Our pages send
    `Referrer-Policy: no-referrer`, and under that policy a browser sends `Origin: null` on a form POST even to its
    own origin (Fetch: "append a request Origin header") — so `null`, like a missing Origin, falls back to
    `Sec-Fetch-Site`, which the browser alone sets: `same-origin` passes; `same-site`, `cross-site`, `none` or
    absent do not (a sandboxed frame or data: page elsewhere also sends `null`, but never with same-origin)."""
    def same(request: Request) -> bool:
        origin = request.headers.get("origin")
        if origin is not None and origin.strip() != "null":
            return origin.rstrip("/") == base
        return request.headers.get("sec-fetch-site") == "same-origin"
    return same


def ip_bucket(ip: Optional[str]) -> Optional[str]:
    """What a per-client limit counts: an IPv4 address, or an IPv6 address's /64 (one subscriber holds a whole
    /64, so counting single IPv6 addresses would give them endless tries)."""
    import ipaddress
    if not ip:
        return ip
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    mapped = getattr(addr, "ipv4_mapped", None)
    if addr.version == 6 and mapped is None:
        return str(ipaddress.ip_network(f"{addr}/64", strict=False))
    return str(mapped or addr)


def client_ip(request: Request) -> Optional[str]:
    # Google's front end APPENDS the address it saw; anything before it is what the client claimed.
    fwd = [p.strip() for p in (request.headers.get("x-forwarded-for") or "").split(",") if p.strip()]
    return fwd[-1] if fwd else (request.client.host if request.client else None)


def register_www_redirect(app: FastAPI, base: str) -> None:
    """Rule 7: `www.<host>` is sent to `<host>`, path and query as asked."""
    host = (urlsplit(base).hostname or "").lower()
    if not host or host.startswith("www."):
        return
    www = "www." + host
    app.add_middleware(_WwwToApex, www=www, base=base)


class _WwwToApex:
    """Plain ASGI (not BaseHTTPMiddleware): every other request passes straight through, streams untouched."""

    def __init__(self, app, *, www: str, base: str):
        self.app, self.www, self.base = app, www, base

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        host = next((v.decode("latin-1") for k, v in scope.get("headers") or () if k == b"host"), "")
        if host.rsplit(":", 1)[0].rstrip(".").lower() != self.www:
            return await self.app(scope, receive, send)
        request = Request(scope)
        q = request.url.query
        resp = Response(status_code=301 if scope["method"] in ("GET", "HEAD") else 308,
                        headers={"Location": self.base + _asked_path(request) + ("?" + q if q else ""),
                                 "Cache-Control": "no-store"})
        await resp(scope, receive, send)


def _register_waitlist(app: FastAPI, door: FrontDoor, *, base: str, html: Callable, same_origin: Any,
                       clock: Callable[[], float], joins: Any, clean_email: Callable) -> None:
    """The waiting list's routes — the same whether sign-in is on or off."""
    _html = html
    _same_origin = same_origin or _same_origin_of(base)

    def _refused() -> HTMLResponse:
        return _html(message_page("That did not come from mnembyte", "Go back to mnembyte.net and try again."), 403)

    def _form_again(title: str, message: str, status: int) -> HTMLResponse:
        site_key = door.turnstile_site_key
        return _html(message_page(title, message, action=_waitlist_form(site_key), turnstile=bool(site_key)),
                     status, turnstile=bool(site_key))

    @app.post("/waitlist")
    async def waitlist(request: Request):
        if not _same_origin(request):
            return _refused()
        from urllib.parse import parse_qs
        raw = await request.body()
        if len(raw) > MAX_FORM:
            return _html(message_page("That form was too large", "Go back and try again."), 413)
        form = parse_qs(raw.decode("utf-8", "replace"))
        email = clean_email((form.get("email") or [""])[0])
        if email is None:
            return _form_again("That email address does not look right", "Check it and try again.", 400)
        ip = client_ip(request)
        if not joins.allow(ip_bucket(ip)):
            return _html(message_page("Too many tries", "Please wait a little and try again."), 429)
        if door.turnstile is not None:
            token = (form.get("cf-turnstile-response") or [""])[0]
            if not await run_in_threadpool(door.turnstile.passes, token, ip=ip):
                return _form_again("We could not check that you are a person", "Please try again.", 400)
        try:
            joined = await run_in_threadpool(door.waitlist.join, email)
        except Exception:  # noqa: BLE001 — the list's store could not be written right now
            log.warning("mnembyte front: the waiting list could not be written", exc_info=True)
            return _html(message_page("The waiting list is not available right now", "Please try again later."), 503)
        if joined.owed:                                    # kept; logged; the page reads the same (rule 3)
            log.warning("mnembyte front: a waiting-list mail is owed (the entry is kept)")
        return _html(message_page("Check your email",
                                  f"If {email} is not on the list yet, we are sending it a link to confirm. "
                                  "The link lasts seven days. Nothing after an hour? Join again and we will send "
                                  "it again."))

    @app.get("/waitlist/confirm")
    def waitlist_confirm_page(token: str = ""):
        # A button, never a confirm on open: mail scanners and link previews open every link in a mail.
        action = ('<form method="post" action="/waitlist/confirm">'
                  f'<input type="hidden" name="token" value="{_e(token)}">'
                  '<button type="submit" class="front-button">Confirm my place</button></form>')
        return _html(message_page("Confirm your place on the waiting list",
                                  "One click and you are on the list for mnembyte.", action=action))

    @app.post("/waitlist/confirm")
    async def waitlist_confirm(request: Request):
        if not _same_origin(request):
            return _refused()
        from urllib.parse import parse_qs
        raw = await request.body()
        if len(raw) > MAX_FORM:
            return _html(message_page("That form was too large", "Go back and try again."), 413)
        token = (parse_qs(raw.decode("utf-8", "replace")).get("token") or [""])[0]
        try:
            ok = await run_in_threadpool(door.waitlist.confirm, token)
        except Exception:  # noqa: BLE001
            log.warning("mnembyte front: the waiting list could not be written", exc_info=True)
            return _html(message_page("The waiting list is not available right now", "Please try again later."), 503)
        if ok:
            return _html(message_page("You are on the list", "We will write to you when there is a place."))
        return _html(message_page("That link is not valid",
                                  "It may have been used already, or it has expired. Join the list again."), 400)
