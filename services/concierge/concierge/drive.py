"""Drive links minted by the hands, so the keyless routine needs no second secret.

The drive (`services/mnembyte`) mints a link only for the bearer of its API token. Handing that token to the
cloud routine meant pasting it into the routine's environment by hand — a second secret to get wrong, and a
second copy of a key outside Google Cloud. Instead the hands hold it (Secret Manager → `CONCIERGE_DRIVE_TOKEN`)
and forward a mint request after their own checks; the drive still enforces everything it always did
(url-friendly upload folders, `non_distributable` on read, the TTL set, the ceilings).

`HttpDrive` is the live client; `MemoryDrive` is the test double — it records what would have been minted.
"""
from __future__ import annotations

import http.client
import json
import urllib.error
import urllib.request
from urllib.parse import quote, urlencode
from typing import Optional, Protocol


class DriveError(Exception):
    """The drive could not be reached or answered something unreadable — the caller answers 502."""


class Drive(Protocol):
    def mint(self, body: dict) -> tuple:
        """POST /links on the drive; returns (status, json body) exactly as the drive answered."""

    def get_link(self, jti: str, *, book: str, channel: int) -> tuple:
        """GET /links/<jti>?book=&channel= — the link's public view (no token)."""

    def extend(self, jti: str, *, book: str, channel: int, ttl_days: int) -> tuple:
        """POST /links/<jti>/extend — a new expiry; an upload/read link gets a new url."""

    def revoke(self, jti: str, *, book: str, channel: int, reason: Optional[str] = None) -> tuple:
        """DELETE /links/<jti>?book=&channel=&reason= — the link opens nothing from now on."""


class MemoryDrive:
    """Records what would have been minted, and keeps the links so get/extend/revoke act on them."""

    def __init__(self, status: int = 201, answer: Optional[dict] = None, fail: bool = False):
        self.minted: list = []
        self.calls: list = []
        self.links: dict = {}
        self.status, self.answer, self.fail = status, answer, fail

    def mint(self, body: dict) -> tuple:
        if self.fail:
            raise DriveError("the drive is down")
        self.minted.append(body)
        if self.answer is not None:
            return self.status, self.answer
        jti = f"j{len(self.minted)}" + "x" * 15
        self.links[jti] = {"jti": jti, "mode": body["mode"], "book_uuid": body["book"], "channel": body["channel"],
                           "path": body["path"], "issued_for": body["for"], "expires_at": "2026-12-01T00:00:00Z"}
        return self.status, {"url": f"https://drive.example/l/tok{len(self.minted)}", "jti": jti,
                             "mode": body["mode"], "path": body["path"], "expires_at": "2026-12-01T00:00:00Z"}

    def _find(self, jti: str, book: str, channel: int) -> Optional[dict]:
        rec = self.links.get(jti)
        return rec if rec and rec["book_uuid"] == book and int(rec["channel"]) == int(channel) else None

    def get_link(self, jti: str, *, book: str, channel: int) -> tuple:
        if self.fail:
            raise DriveError("the drive is down")
        rec = self._find(jti, book, channel)
        return (200, dict(rec)) if rec else (404, {"detail": "no such link"})

    def extend(self, jti: str, *, book: str, channel: int, ttl_days: int) -> tuple:
        self.calls.append(("extend", jti, ttl_days))
        rec = self._find(jti, book, channel)
        if not rec:
            return 404, {"detail": "no such link"}
        if rec.get("revoked_at"):
            return 400, {"detail": "a revoked link is not extended — mint a new one"}
        rec["expires_at"] = "2027-01-30T00:00:00Z"
        return 200, {"url": f"https://drive.example/l/new-{jti}", "jti": jti, "mode": rec["mode"],
                     "path": rec["path"], "expires_at": rec["expires_at"]}

    def revoke(self, jti: str, *, book: str, channel: int, reason: Optional[str] = None) -> tuple:
        self.calls.append(("revoke", jti, reason))
        rec = self._find(jti, book, channel)
        if not rec:
            return 404, {"detail": "no such link"}
        rec.setdefault("revoked_at", "2026-11-01T10:00:00Z")
        if reason:
            rec.setdefault("revoked_reason", reason)
        return 200, dict(rec)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib re-sends a redirected request WITH its Authorization header, even to another host over plain
    http — a mis-mapped front end would hand the drive token to a stranger (the #802 gate). Never follow."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class HttpDrive:  # pragma: no cover — live transport
    def __init__(self, base: str, token: str):
        if not base.startswith("https://") or len(token) < 16:
            raise ValueError("the drive needs an https base and its API token")
        self.base, self.token = base.rstrip("/"), token
        self._open = urllib.request.build_opener(_NoRedirect).open

    def mint(self, body: dict) -> tuple:
        return self._call("POST", "/links", body)

    def get_link(self, jti: str, *, book: str, channel: int) -> tuple:
        return self._call("GET", f"/links/{quote(jti, safe='')}?" + urlencode({"book": book, "channel": channel}))

    def extend(self, jti: str, *, book: str, channel: int, ttl_days: int) -> tuple:
        return self._call("POST", f"/links/{quote(jti, safe='')}/extend",
                          {"book": book, "channel": channel, "ttl_days": ttl_days})

    def revoke(self, jti: str, *, book: str, channel: int, reason: Optional[str] = None) -> tuple:
        q = {"book": book, "channel": channel}
        if reason:
            q["reason"] = reason
        return self._call("DELETE", f"/links/{quote(jti, safe='')}?" + urlencode(q))

    def _call(self, method: str, path: str, body: Optional[dict] = None) -> tuple:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(f"{self.base}{path}", data=data, method=method,
                                     headers={"Authorization": f"Bearer {self.token}",
                                              "Content-Type": "application/json"})
        try:
            with self._open(req, timeout=120) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:     # also every 30x: a redirect is a refusal, never a follow
            try:
                return e.code, json.loads(e.read() or b"{}")
            except (ValueError, OSError, http.client.HTTPException):
                return e.code, {"detail": f"the drive answered {e.code}"}
        except (OSError, ValueError, http.client.HTTPException) as e:   # URLError, timeouts, resets, short reads
            raise DriveError(f"the drive could not be reached: {type(e).__name__}") from e
