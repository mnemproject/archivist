"""A DOWNLOAD LINK — a door to the latest release of ONE product, for ONE deployment, until ONE time.

docs/code-distribution-build-plan.md D3. The framing is the drive link's (`content.drive_link`): two halves,
and the RECORD is the authority.

- The TOKEN proves possession and names where to look: `v1.<b64url(payload)>.<b64url(hmac-sha256)>`, the
  payload the compact sorted JSON `{"d": deployment, "exp": unix, "j": jti, "p": product}`. It is minted with
  `getmnem-link-secret` (at least 32 bytes, kept apart from the admin bearer) and verified offline.
- The RECORD — `links/<jti>.json` in the release bucket — is what the token must agree with. A valid HMAC
  over a record that is missing, revoked, expired, or names another product or deployment is refused.
  Revoking a link is setting `revoked_at` on its record; nothing about the token changes. The record also
  counts what came through (`downloads`).

The holder learns ONE thing from a refusal: that the link does not open. Forged, malformed, expired, revoked
and disagreeing are the same `LinkInvalid`.

PURE: no I/O, no clock of its own. `getmnem.app` reads and writes the records.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

PRODUCTS = ("mnem-archivist", "mnem-reading-room")
MAX_TTL_DAYS = 30
LINKS_PREFIX = "links/"

_VERSION = "v1"
_MIN_SECRET_LEN = 32
_JTI_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
_DEPLOYMENT_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


class LinkInvalid(Exception):
    """The link does not open. Deliberately one refusal: which reason it was is not the holder's to learn."""


@dataclass(frozen=True)
class LinkClaim:
    product: str
    deployment: str
    exp: int
    jti: str


def _b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _unb64u(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def check_secret(secret) -> bytes:
    key = secret.encode("utf-8") if isinstance(secret, str) else bytes(secret or b"")
    if len(key) < _MIN_SECRET_LEN:
        raise ValueError(f"the link secret is at least {_MIN_SECRET_LEN} bytes")
    return key


def check_product(product: str) -> str:
    if product not in PRODUCTS:
        raise ValueError(f"product is one of {PRODUCTS}")
    return product


def check_deployment(deployment: str) -> str:
    if not isinstance(deployment, str) or not _DEPLOYMENT_RE.match(deployment):
        raise ValueError("deployment is a lowercase name (letters, digits, hyphens)")
    return deployment


def check_jti(jti: str) -> str:
    if not isinstance(jti, str) or not _JTI_RE.match(jti):
        raise ValueError("a jti is 16–64 url-safe characters")
    return jti


def new_jti() -> str:
    return secrets.token_urlsafe(18)


def mint_token(secret, *, product: str, deployment: str, exp: int, jti: str) -> str:
    key = check_secret(secret)
    body = {"d": check_deployment(deployment), "exp": int(exp), "j": check_jti(jti), "p": check_product(product)}
    payload = _b64u(json.dumps(body, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    signing = f"{_VERSION}.{payload}"
    return f"{signing}.{_b64u(hmac.new(key, signing.encode('ascii'), hashlib.sha256).digest())}"


def verify_token(secret, token: str, *, now: int) -> LinkClaim:
    """The claim, or `LinkInvalid`. Constant-time compare; every malformed shape is the same refusal."""
    key = check_secret(secret)
    try:
        version, payload, sig = str(token).split(".")
        if version != _VERSION:
            raise ValueError("version")
        expect = _b64u(hmac.new(key, f"{version}.{payload}".encode("ascii"), hashlib.sha256).digest())
        if not hmac.compare_digest(sig.encode("ascii"), expect.encode("ascii")):
            raise ValueError("signature")
        body = json.loads(_unb64u(payload))
        if set(body) != {"d", "exp", "j", "p"}:
            raise ValueError("shape")
        claim = LinkClaim(product=check_product(body["p"]), deployment=check_deployment(body["d"]),
                          exp=int(body["exp"]), jti=check_jti(body["j"]))
    except Exception as e:  # noqa: BLE001 — one refusal for every malformed token
        raise LinkInvalid("token rejected") from e
    if claim.exp <= int(now):
        raise LinkInvalid("token expired")
    return claim


def record_key(jti: str) -> str:
    return f"{LINKS_PREFIX}{check_jti(jti)}.json"


def iso(unix_s: int) -> str:
    return datetime.fromtimestamp(int(unix_s), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def unix(stamp: str) -> int:
    return int(datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp())


def check_ttl_days(ttl_days) -> int:
    if isinstance(ttl_days, bool) or not isinstance(ttl_days, int) or not 1 <= ttl_days <= MAX_TTL_DAYS:
        raise ValueError(f"ttl_days is a whole number of days from 1 to {MAX_TTL_DAYS}")
    return ttl_days


def check_codebook(codebook) -> Optional[dict]:
    """The deployment's code channel for this product, `{uuid, channel}`, or None when the minter has none."""
    if codebook is None:
        return None
    if not isinstance(codebook, dict) or set(codebook) != {"uuid", "channel"}:
        raise ValueError("codebook is {uuid, channel}")
    uuid, channel = codebook["uuid"], codebook["channel"]
    if not isinstance(uuid, str) or not _UUID_RE.match(uuid):
        raise ValueError("codebook.uuid is a lowercase uuid")
    if isinstance(channel, bool) or not isinstance(channel, int) or channel < 0:
        raise ValueError("codebook.channel is a channel number")
    return {"uuid": uuid, "channel": channel}


def build_record(*, jti: str, product: str, deployment: str, issued_for: str, now: int, ttl_days: int,
                 codebook: Optional[dict] = None) -> dict:
    who = issued_for.strip() if isinstance(issued_for, str) else ""
    if not who or len(who) > 320 or any(ord(c) < 32 or ord(c) == 127 for c in who):
        raise ValueError("for names who the link is for (an email or a name)")
    exp = int(now) + check_ttl_days(ttl_days) * 86400
    rec = {"jti": check_jti(jti), "product": check_product(product), "deployment": check_deployment(deployment),
           "for": who, "issued_at": iso(now), "expires_at": iso(exp), "revoked_at": None, "downloads": 0,
           "last_used_at": None}
    cb = check_codebook(codebook)
    if cb:
        rec["codebook"] = cb
    return rec


def check_record(record: Optional[dict], claim: LinkClaim, *, now: int) -> dict:
    """The record, if it opens: present, agreeing with the token on every field the token carries, not
    revoked, not expired. Otherwise `LinkInvalid`."""
    if not isinstance(record, dict):
        raise LinkInvalid("no record")
    try:
        agrees = (record["jti"] == claim.jti and record["product"] == claim.product
                  and record["deployment"] == claim.deployment and unix(record["expires_at"]) == claim.exp)
    except (KeyError, TypeError, ValueError):
        agrees = False
    if not agrees:
        raise LinkInvalid("record disagrees with the token")
    if record.get("revoked_at"):
        raise LinkInvalid("revoked")
    if unix(record["expires_at"]) <= int(now):
        raise LinkInvalid("expired")
    return record


def record_download(record: dict, *, now: int) -> dict:
    return {**record, "downloads": int(record.get("downloads") or 0) + 1, "last_used_at": iso(now)}


def revoke(record: dict, *, now: int) -> dict:
    return record if record.get("revoked_at") else {**record, "revoked_at": iso(now)}


def status_view(record: dict, *, now: int) -> dict:
    """What `GET /links/<jti>` answers: the record plus its state. Never the token."""
    state = ("revoked" if record.get("revoked_at")
             else "expired" if unix(record["expires_at"]) <= int(now) else "open")
    return {**record, "state": state}
