"""CORS for the PUBLIC release record, so mnem.com's static download page can read it from the browser
(`fetch("https://get.mnem.com/reading-room/nightly/latest.json", {credentials: "omit"})`).

The rule, and nothing wider:
- only the public, no-credential read routes: `/<product>/<channel>/latest.json`, `/reading-room/latest.json`,
  `/reading-room/latest.json.sig` and the dated `….sha256` routes. Nothing under `/d/`, `/v1/` or `/links` ever
  gets a CORS header (those are link-holder and admin routes);
- only when `Origin` is exactly one of the allowed origins (default `https://mnem.com`, `https://www.mnem.com`;
  `GETMNEM_CORS_ORIGINS` overrides): `Access-Control-Allow-Origin: <that origin>` and
  `Access-Control-Allow-Methods: GET, HEAD, OPTIONS`. Never `*`, never `Access-Control-Allow-Credentials`;
- `Vary: Origin` on every response of those routes, whatever the Origin, so a cache never hands one origin's
  answer to another;
- an `OPTIONS` preflight on those routes is `204`, with the CORS headers only for an allowed origin.

Status codes, bodies and Cache-Control are the routes' own and are not touched."""
from __future__ import annotations

import re
from typing import Iterable, Optional

from fastapi import Request
from fastapi.responses import Response

from .releases import DAY_RE, MONTH_RE, NAME_RE, SEGMENT_RE

DEFAULT_ORIGINS = ("https://mnem.com", "https://www.mnem.com")
ENV = "GETMNEM_CORS_ORIGINS"
ALLOW_METHODS = "GET, HEAD, OPTIONS"
_ORIGIN_RE = re.compile(r"https://[a-z0-9.-]+(?::[0-9]{1,5})?")
_NEVER = ("d", "v1", "links")       # link-holder and admin first segments


def origins_from(env) -> frozenset:
    """The allowed origins: `GETMNEM_CORS_ORIGINS` (comma separated) when set, else the defaults. Each is an
    exact `https://<host>` origin; a wildcard or anything else refuses to boot."""
    raw = (env.get(ENV) or "").strip()
    found = tuple(o.strip() for o in raw.split(",") if o.strip()) if raw else DEFAULT_ORIGINS
    return check_origins(found)


def check_origins(origins: Iterable[str]) -> frozenset:
    out = frozenset(origins)
    for o in out:
        if not (isinstance(o, str) and _ORIGIN_RE.fullmatch(o)):
            raise ValueError(f"CORS origin {o!r} is an exact https://<host> origin (never '*', no path)")
    return out


def is_public_read(path: str) -> bool:
    """Whether `path` is one of the public release-record reads that may carry CORS headers."""
    parts = path.split("/")
    if len(parts) < 2 or parts[0] != "" or parts[1] in _NEVER:
        return False
    segs = parts[1:]
    if segs in (["reading-room", "latest.json"], ["reading-room", "latest.json.sig"]):
        return True
    if not (SEGMENT_RE.fullmatch(segs[0]) and len(segs) >= 2 and SEGMENT_RE.fullmatch(segs[1])):
        return False
    if len(segs) == 3:
        return segs[2] == "latest.json"
    if len(segs) == 5:
        name = segs[4]
        return (name.endswith(".sha256") and bool(MONTH_RE.fullmatch(segs[2])) and bool(DAY_RE.fullmatch(segs[3]))
                and bool(NAME_RE.fullmatch(name[:-len(".sha256")])))
    return False


def install(app, allowed: frozenset) -> None:
    """Add the CORS rule to `app` as an HTTP middleware."""

    def decorate(response: Response, origin: Optional[str]) -> Response:
        response.headers.add_vary_header("Origin")
        if origin is not None and origin in allowed:
            response.headers["Access-Control-Allow-Origin"] = origin
            response.headers["Access-Control-Allow-Methods"] = ALLOW_METHODS
        return response

    @app.middleware("http")
    async def cors(request: Request, call_next):
        if not is_public_read(request.url.path):
            return await call_next(request)
        origin = request.headers.get("origin")
        if request.method == "OPTIONS":
            return decorate(Response(status_code=204), origin)
        return decorate(await call_next(request), origin)
