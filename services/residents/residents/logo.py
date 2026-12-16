"""The place's logo, as the portal shows it (docs/residents-build-plan.md R5c).

The custodian gives the logo to the HANDS (`PUT /residents/settings/logo`, the settings bearer); the hands decode and
re-encode it and name it by CID. The portal only reads it back — `GET /residents/logo` with its own bearer — and keeps
it IN PROCESS by CID for `TTL` seconds, so a page render asks the hands at most once every few minutes. A refresh sends
`If-None-Match: "<cid>"`, so an unchanged logo is a 304 and no bytes.

Fails SOFT: the logo is decoration, never a reason to refuse a page. When the hands cannot answer, the last logo the
portal had is kept (or there is none, and the header shows the wordmark), and the hands are asked again after `TTL`.
The bytes pass only when they are what the hands said — one of the three image types, by their own magic numbers, at
most `MAX_BYTES` — so `/logo` can never serve anything but an image.

`request(method, url, headers, body) -> (status, headers, body bytes)` is the transport seam (tests pass a fake)."""
from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional

TTL = 300.0
#: a page naming a CID the cache does not hold (`/logo?v=<cid>`) may force a refresh — at most once this often, so a
#: public URL cannot turn every request into a hands call
FORCE_EVERY = 10.0
#: how long a reader waits for a refresh another request is already making, before it is served what is cached
WAIT = 0.25
#: what the portal takes back (the hands keep at most 1 MiB once re-encoded; they take at most 512 KB in)
MAX_BYTES = 1024 * 1024
TYPES = ("image/png", "image/jpeg", "image/webp")
_CID = re.compile(r"b[a-z2-7]{20,120}")


@dataclass(frozen=True)
class Logo:
    cid: str
    data: bytes
    content_type: str


def sniff(data: bytes) -> str:
    """The image type the bytes announce (PNG, JPEG or WebP), or "" — `content.residents_logo.content_type_of`."""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return ""


class StaticLogo:
    """A fixed logo (or none) — tests and local mode."""

    def __init__(self, data: Optional[bytes] = None, cid: str = "") -> None:
        self._logo = None
        if data:
            ctype = sniff(data)
            if not ctype or not _CID.fullmatch(cid or ""):
                raise ValueError("a static logo is PNG, JPEG or WebP bytes and their CID")
            self._logo = Logo(cid, bytes(data), ctype)

    def current(self, *, want: str = "") -> Optional[Logo]:
        return self._logo


class HandsLogo:
    def __init__(self, hands_url: str, token: str, *, request: Optional[Callable] = None, ttl: float = TTL,
                 clock: Callable[[], float] = time.monotonic, timeout: float = 5.0) -> None:
        if not hands_url.startswith(("https://", "http://127.0.0.1:", "http://localhost:", "http://[::1]:")):
            raise ValueError("the hands are reached over https (or on this machine)")
        if not token or len(token) < 32:
            raise ValueError("the residents bearer must be at least 32 characters")
        self.hands_url, self._token, self._ttl, self._clock = hands_url.rstrip("/"), token, ttl, clock
        self._timeout = timeout
        self._request = request or self._urllib
        self._lock = threading.Lock()                # guards the fields below; NEVER held across the network
        self._logo: Optional[Logo] = None
        self._checked: Optional[float] = None
        self._forced: Optional[float] = None
        self._inflight: Optional[threading.Event] = None

    def _urllib(self, method: str, url: str, headers: dict, body: Optional[bytes]) -> tuple:
        import urllib.error
        import urllib.request
        from ._http import opener
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:                                         # redirects refused: the bearer goes to the hands only
            with opener().open(req, timeout=self._timeout) as resp:     # noqa: S310 — url checked above
                return resp.status, dict(resp.headers.items()), resp.read(MAX_BYTES + 1)
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers.items()) if e.headers else {}, b""

    def current(self, *, want: str = "") -> Optional[Logo]:
        """The logo now: from the cache while it is fresh, else refreshed from the hands — SINGLE-FLIGHT: one request
        asks, the others wait at most `WAIT` for it and are otherwise served what is cached (the stale logo, or none:
        the wordmark) at once. `want`: a CID a page linked (`/logo?v=`); if the cache holds another, the TTL is
        skipped once (at most every `FORCE_EVERY` seconds)."""
        with self._lock:
            now = self._clock()
            fresh = self._checked is not None and now - self._checked < self._ttl
            if fresh and want and _CID.fullmatch(want) and (self._logo is None or self._logo.cid != want) \
                    and (self._forced is None or now - self._forced >= FORCE_EVERY):
                self._forced, fresh = now, False
            if fresh:
                return self._logo
            if self._inflight is not None:
                waiting, mine = self._inflight, False
            else:
                waiting = self._inflight = threading.Event()
                mine, have = True, self._logo
        if not mine:
            waiting.wait(WAIT)
            with self._lock:
                return self._logo
        got, ok = have, False
        try:
            try:
                got, ok = self._fetch(have), True
            except Exception:  # noqa: BLE001 — an outage keeps what we had; asked again after the TTL
                pass
            with self._lock:
                if ok:
                    self._logo = got
                self._checked = self._clock()
                return self._logo
        finally:
            # whatever happened above (even a BaseException out of the fetch, or the clock), the flight is over:
            # the next reader asks again, and nobody waiting on this one is left to its full timeout
            with self._lock:
                self._inflight = None
            waiting.set()

    def _fetch(self, have: Optional[Logo]) -> Optional[Logo]:
        h = {"Authorization": f"Bearer {self._token}", "Accept": ", ".join(TYPES)}
        if have is not None:
            h["If-None-Match"] = f'"{have.cid}"'
        status, headers, body = self._request("GET", f"{self.hands_url}/residents/logo", h, None)
        headers = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
        if status == 304 and have is not None:
            return have
        if status == 404:
            return None                              # no logo set: the wordmark
        if status != 200:
            raise RuntimeError(f"the hands answered {status}")
        cid = headers.get("x-logo-cid", "")
        data = bytes(body or b"")
        ctype = sniff(data)
        if not _CID.fullmatch(cid) or not data or len(data) > MAX_BYTES or not ctype \
                or headers.get("content-type", "").split(";")[0].strip() != ctype:
            raise RuntimeError("the hands' logo answer is malformed")
        return Logo(cid, data, ctype)
