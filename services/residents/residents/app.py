"""The residents portal's HTTP surface (docs/residents-build-plan.md, R1: the core).

Two modes, one app:
- **online** (`residents.<tenant domain>`): email one-time code → a server-side session (`sessions.py`) carried by a
  `__Host-` cookie holding only a random id.
- **local**: a person runs the portal on their own machine; there is no email sign-in, the configured local resident
  is the only one, and only loopback clients are served.

**EVERY ROUTE IS DENIED UNLESS IT SAYS OTHERWISE.** A route is public only if it is in `PUBLIC`; every other route
takes `ctx: Ctx = Depends(app.state.current)`, which resolves the session AND reads the resident's rights from the
directory on that request (never from the session), so a retired resident or a removed right stops at once. A test
enumerates the app's routes and fails if any non-public route answers without a session.

Writes need a same-origin signal (`Sec-Fetch-Site: same-origin|none`, or `Origin` equal to this portal's origin):
the session cookie is `SameSite=Lax`, and the origin check is what makes a cross-site form post useless.
"""
from __future__ import annotations

import ipaddress
import json
import re
from urllib.parse import quote, urlparse
from dataclasses import dataclass
from typing import Any, Optional

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import pages
from .directory import Directory, DirectoryUnavailable
from .jobs import (FILE_MAX, MAX_PICTURES, PICTURE_MAX, REPLY_PICTURES_MAX, TEXT_CHARS, HandsJobs, JobRefused,
                   JobsUnavailable, handin_name_ok, job_id_ok, reply_id_ok, roles, subtitle_names, video_names,
                   waiting_on)
from .login import Login, LoginError
from .logo import TYPES as LOGO_TYPES, StaticLogo
from .pow import REFUSAL as POW_REFUSAL, SCRIPT as POW_SCRIPT, Pow, PowRefused
from .sessions import ABSOLUTE_SECONDS, Sessions

#: (method, path) pairs that answer without a session — a later `POST /` is NOT public just because `GET /` is
PUBLIC = frozenset({("GET", "/health"), ("GET", "/"), ("GET", "/static/residents.css"), ("GET", "/static/pow.js"),
                    ("GET", "/static/tokens.css"),
                    ("GET", "/static/subtitle_review.js"), ("GET", "/static/subtitle_review.css"),
                    ("GET", "/static/job.js"), ("GET", "/static/thread.js"), ("GET", "/logo"),
                    ("POST", "/signin/code"), ("POST", "/signin/verify"), ("POST", "/signout")})
UNSAFE = frozenset({"POST", "PUT", "PATCH", "DELETE"})
#: local mode's resident is "whoever the reading room acts as" (a `RoomDirectory`)
ROOM = "@room"
#: where sign-in may send a person afterwards: a job page of THIS portal (the mail's job link, R6), by path only —
#: never a host, a scheme, `//`, a query or anything else (no open redirect). Anything else lands on `/`.
_NEXT = re.compile(r"/jobs/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
#: the edits a job page's JSON writes carry, at most (a hand-in's .vtt as JSON text, with room for escaping)
JSON_MAX = 2 * FILE_MAX + 64 * 1024
EDIT_STATES = ("assigned", "in_progress", "changes_requested")
#: a reply on a job's thread as the browser sends it (multipart: the text, the reply id, up to ten pictures)
THREAD_POST_MAX = REPLY_PICTURES_MAX + 256 * 1024
#: a job's thread is open once its subject is in its book, and closed when the job is
THREAD_WAITING = ("awaiting_book", "awaiting_copy")
THREAD_CLOSED = ("withdrawn", "accepted")


def safe_next(v) -> str:
    """The path sign-in redirects to: `v` when it is exactly a job page's path, else `/`."""
    return v if isinstance(v, str) and _NEXT.fullmatch(v) else "/"


@dataclass(frozen=True)
class Config:
    tenant: str                       # shown to people: "Acme"
    origin: str                       # "https://residents.example.org" (online) or "http://127.0.0.1:8390" (local)
    mode: str = "online"              # online | local
    local_resident: str = ""          # local mode: the one resident this machine is
    proxy_hops: int = 1               # appending proxies in front (Cloud Run = 1); 0 = trust only the peer

    def __post_init__(self) -> None:
        if self.mode not in ("online", "local"):
            raise ValueError("mode is online or local")
        if self.mode == "local" and not self.local_resident:
            raise ValueError("local mode needs the local resident")
        if self.mode == "online" and not self.origin.startswith("https://"):
            raise ValueError("an online portal is served over https")

    @property
    def local_hosts(self) -> frozenset:
        """Local mode answers only to these Host headers (a DNS-rebound page sends its own name and is refused,
        as the reading room refuses it)."""
        port = self.origin.rsplit(":", 1)[-1].strip("/")
        return frozenset({f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"})

    @property
    def cookie(self) -> str:
        # `__Host-` is enforced by browsers: Secure, Path=/, no Domain — no sibling subdomain can plant it
        return "__Host-residents" if self.mode == "online" else "residents-local"


@dataclass(frozen=True)
class Ctx:
    resident_id: str
    email: str
    rights: frozenset
    #: sha256 hex of the session id — what the portal sends the hands as `session` (plan §1.4); never the id itself
    session: str = ""


def session_tag(sid: str) -> str:
    """sha256 hex of a session id: names the session in a record without ever carrying the id itself."""
    import hashlib
    return hashlib.sha256((sid or "").encode("utf-8")).hexdigest()


def client_source(request: Request, *, hops: int) -> str:
    """The rate limiter's bucket key, an address the caller cannot choose (from OAR's `serve.client_source`): the
    entry the LAST trusted proxy appended to X-Forwarded-For, counted from the right; the peer when fewer entries
    than proxies are present or when no proxy is trusted."""
    peer = getattr(getattr(request, "client", None), "host", "") or ""
    if hops <= 0:
        return peer
    parts = [p.strip() for p in (request.headers.get("x-forwarded-for") or "").split(",") if p.strip()]
    return parts[-hops] if len(parts) >= hops else peer


def _loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


def create_app(cfg: Config, *, login: Optional[Login], sessions: Optional[Sessions],
               directory: Directory, pow: Optional[Pow] = None, jobs: Optional[HandsJobs] = None,
               logo=None) -> FastAPI:
    """`pow`: the proof-of-work check in front of `POST /signin/code` (R1c). `online_app` always passes one; a test
    may leave it out to exercise the rest of sign-in alone. `jobs`: the resident's jobs through the hands (R5b);
    without it the job pages answer 404. `logo`: the place's logo (R5c) — a `HandsLogo` (cached by CID) or a
    `StaticLogo`; without one, every header shows the wordmark and `/logo` answers 404."""
    if cfg.mode == "online" and (login is None or sessions is None):
        raise ValueError("an online portal needs login and sessions")
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    logo = logo if logo is not None else StaticLogo()
    domain = urlparse(cfg.origin).netloc

    def place() -> pages.Place:
        """The place every page's header names (R5c): read per render, the logo from its cache — never a reason to
        refuse a page (a logo that cannot be read is the wordmark)."""
        try:
            got = logo.current()
        except Exception:  # noqa: BLE001
            got = None
        return pages.Place(cfg.tenant, domain, got.cid if got is not None else "")

    def signed_in_email(request: Request) -> str:
        """Who the error page's header names (so "Sign out" shows): the session's own email, read from the session
        alone — no directory call, nothing that can fail the page; omitted on any doubt."""
        if cfg.mode != "online" or sessions is None:
            return ""
        try:
            s = sessions.get(request.cookies.get(cfg.cookie))
            return (s.email or "") if s is not None else ""
        except Exception:  # noqa: BLE001
            return ""

    def html_page(body: str, status: int = 200) -> HTMLResponse:
        return HTMLResponse(body, status_code=status, headers=pages.headers())

    allowed_origins = frozenset({cfg.origin} | ({f"http://{h}" for h in cfg.local_hosts}
                                                if cfg.mode == "local" else set()))

    def refuse(msg: str, status: int) -> JSONResponse:
        return JSONResponse({"error": msg}, status_code=status, headers=pages.headers())

    UNAVAILABLE = "the directory cannot answer just now — please try again in a minute"

    @app.exception_handler(DirectoryUnavailable)
    async def _unavailable(request: Request, exc: DirectoryUnavailable):
        # an outage is not "nobody": this request answers 503 and nothing is revoked
        return refuse(UNAVAILABLE, 503)

    JOBS_UNAVAILABLE = "your jobs cannot be read just now — please try again in a minute"

    @app.exception_handler(JobsUnavailable)
    async def _jobs_unavailable(request: Request, exc: JobsUnavailable):
        # the hands are down: this request answers 503; the session is kept
        return refuse(JOBS_UNAVAILABLE, 503)

    @app.exception_handler(JobRefused)
    async def _job_refused(request: Request, exc: JobRefused):
        return refuse(exc.detail, exc.status)

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, exc: StarletteHTTPException):
        """A browser that lands on an error (a page it may not open, an address that is not here) gets a PAGE —
        the same header and voice as every other — with the same status; anything else gets the JSON it always had."""
        if request.method == "GET" and "text/html" in (request.headers.get("accept") or ""):
            from starlette.concurrency import run_in_threadpool
            here = await run_in_threadpool(place)
            email = await run_in_threadpool(signed_in_email, request)
            return html_page(pages.error_page(here, exc.status_code, str(exc.detail or ""), email), exc.status_code)
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=getattr(exc, "headers", None))

    @app.middleware("http")
    async def guard(request: Request, call_next):
        if cfg.mode == "local":
            if not _loopback(getattr(request.client, "host", "") or ""):
                return refuse("this portal serves only this machine", 403)
            if (request.headers.get("host") or "").lower() not in cfg.local_hosts:
                return refuse("this portal answers only to its own local address", 421)
        if request.method in UNSAFE:
            sfs = request.headers.get("sec-fetch-site")
            origin = request.headers.get("origin")
            # `Origin: null` is what a browser sends on a same-origin form post under `Referrer-Policy:
            # no-referrer` (these pages): it says nothing, so Sec-Fetch-Site decides. A NAMED origin that is not
            # one of ours is refused outright, whatever Sec-Fetch-Site claims.
            if origin == "null":
                origin = None
            if origin is not None and origin not in allowed_origins:
                return refuse("cross-site request refused", 403)
            if not (sfs in ("same-origin", "none") or origin in allowed_origins):
                return refuse("cross-site request refused", 403)
        resp = await call_next(request)
        for k, v in pages.headers().items():
            resp.headers.setdefault(k, v)
        return resp

    def _session_ctx(request: Request) -> Optional[Ctx]:
        if cfg.mode == "local":
            rid = cfg.local_resident
            if rid == ROOM:                               # the reading room's active identity: one read, now
                rid, rights = directory.current()
                rid = rid or ""
            else:
                rights = directory.rights(rid) if rid else None
            return None if rights is None else Ctx(rid, "", rights)
        sid = request.cookies.get(cfg.cookie)
        s = sessions.get(sid)
        if s is None:
            return None
        rights = directory.rights(s.resident_id)          # EVERY request: never cached from sign-in (it may
        if rights is None:                               # raise DirectoryUnavailable: a 503, the session kept)
            sessions.revoke(sid)                         # retired or no longer active: this session is over
            return None
        return Ctx(s.resident_id, s.email, rights, session_tag(sid))

    def current(request: Request) -> Ctx:
        ctx = _session_ctx(request)
        if ctx is None:
            raise HTTPException(status_code=401, detail="sign in first")
        return ctx

    def requires(right: str):
        def dep(ctx: Ctx = Depends(current)) -> Ctx:
            if right not in ctx.rights:
                raise HTTPException(status_code=403, detail=f"you do not have the right to {right.replace('_', ' ')}")
            return ctx
        return dep

    app.state.current = current
    app.state.requires = requires
    app.state.public = PUBLIC

    @app.get("/health")
    def health() -> dict:
        return {"ok": True, "mode": cfg.mode}

    @app.get("/static/residents.css")
    def css() -> Response:
        return Response(pages.STYLE, media_type="text/css",
                        headers={"Cache-Control": "public, max-age=31536000, immutable"})

    @app.get("/static/tokens.css")
    def tokens_css() -> Response:
        return Response(pages.TOKENS, media_type="text/css",
                        headers={"Cache-Control": "public, max-age=31536000, immutable"})

    @app.get("/static/pow.js")
    def pow_js() -> Response:
        return Response(POW_SCRIPT, media_type="text/javascript",
                        headers={"Cache-Control": "public, max-age=31536000, immutable"})

    @app.get("/logo")
    def place_logo(request: Request) -> Response:
        """The place's logo (R5c), PUBLIC so the sign-in page shows it too: the image the hands keep (one of three
        image types, never anything else), its CID as the ETag, 304 on a match, cached briefly. 404 when none is set
        — and it says nothing else either way."""
        want = request.query_params.get("v") or ""
        got = logo.current(want=want)                     # a CID the cache does not hold: refetched once
        # a page linked a CID we still do not serve (a stale page, or a hands outage): answer, but let nothing keep it
        cache = "no-store" if want and (got is None or got.cid != want) else None
        if got is None or got.content_type not in LOGO_TYPES:
            return Response(status_code=404, headers={"Cache-Control": cache or "public, max-age=60"})
        head = {"ETag": f'"{got.cid}"', "Cache-Control": cache or "public, max-age=300",
                "X-Content-Type-Options": "nosniff"}
        tags = [t.strip() for t in (request.headers.get("if-none-match") or "").split(",")]
        if f'"{got.cid}"' in tags or "*" in tags:
            return Response(status_code=304, headers=head)
        return Response(got.data, media_type=got.content_type, headers=head)

    def signin_page(note: str = "", status: int = 200, next_path: str = "") -> HTMLResponse:
        # a fresh challenge on EVERY render: one that failed, or was spent, is never offered again
        nxt = safe_next(next_path)
        return html_page(pages.signin(place(), note=note, pow=pow.challenge() if pow else None,
                                      next_path="" if nxt == "/" else nxt), status)

    @app.get("/")
    def index(request: Request) -> HTMLResponse:
        ctx = _session_ctx(request)
        if ctx is None:
            if cfg.mode == "local":
                return html_page(pages.refusal(place(), "this machine's resident is not active"), 403)
            return signin_page()
        return html_page(pages.home(place(), ctx.email or ctx.resident_id, ctx.rights, jobs=jobs is not None))

    @app.post("/signin/code")
    def signin_code(request: Request, email: str = Form(""), pow_salt: str = Form(""),
                    pow_challenge: str = Form(""), pow_signature: str = Form(""),
                    pow_number: str = Form(""), next: str = Form("")) -> HTMLResponse:  # noqa: A002
        if cfg.mode == "local":
            raise HTTPException(status_code=404)
        nxt = safe_next(next)
        nxt = "" if nxt == "/" else nxt
        if pow is not None:
            # BEFORE the rate limits and the lookup: an unsolved request costs this portal no store write, no hands
            # call and no mail, and spends nobody's sign-in allowance
            try:
                pow.verify(salt=pow_salt, challenge=pow_challenge, signature=pow_signature, number=pow_number)
            except PowRefused:
                return signin_page(POW_REFUSAL, 400, nxt)
            except Exception:  # noqa: BLE001 — the used-mark store failed: refuse, never wave it through
                return signin_page(UNAVAILABLE, 503, nxt)
        try:
            login.issue(email, source=client_source(request, hops=cfg.proxy_hops))
        except DirectoryUnavailable:
            # never "a code is on its way" when the lookup did not happen: a real person would wait for nothing
            return signin_page(UNAVAILABLE, 503, nxt)
        except LoginError as e:
            return signin_page(str(e), 429 if "too many" in str(e) else 400, nxt)
        return html_page(pages.enter_code(place(), (email or "").strip().lower(), next_path=nxt))

    @app.post("/signin/verify")
    def signin_verify(request: Request, email: str = Form(""), code: str = Form(""),
                      next: str = Form("")) -> Response:  # noqa: A002
        if cfg.mode == "local":
            raise HTTPException(status_code=404)
        email = (email or "").strip().lower()
        target = safe_next(next)                             # a job page of this portal, or home — nothing else
        kept = "" if target == "/" else target
        try:
            directory.resolve(email)      # an outage answers BEFORE the code is spent (the answer itself is unused)
        except DirectoryUnavailable:
            return html_page(pages.enter_code(place(), email, note=UNAVAILABLE, next_path=kept), 503)
        try:
            resident_id = login.verify(email, code)
        except LoginError as e:
            return html_page(pages.enter_code(place(), email, note=str(e), next_path=kept), 400)
        try:
            gone = directory.rights(resident_id) is None
        except DirectoryUnavailable:
            return html_page(pages.enter_code(place(), email, note=UNAVAILABLE, next_path=kept), 503)
        if gone:                                            # resolved at issue, retired since: the same refusal
            from .login import REFUSAL
            return html_page(pages.enter_code(place(), email, note=REFUSAL, next_path=kept), 400)
        sessions.revoke(request.cookies.get(cfg.cookie))     # a session this browser already held ends here
        sid = sessions.create(resident_id, email)
        resp = RedirectResponse(target, status_code=303)
        resp.set_cookie(cfg.cookie, sid, max_age=ABSOLUTE_SECONDS, path="/", secure=True, httponly=True,
                        samesite="lax")
        return resp

    @app.post("/signout")
    def signout(request: Request) -> Response:
        # public on purpose: an expired or revoked session must still be able to clear its cookie
        if cfg.mode == "online":
            sessions.revoke(request.cookies.get(cfg.cookie))
        resp = RedirectResponse("/", status_code=303)
        resp.delete_cookie(cfg.cookie, path="/", secure=True, httponly=True, samesite="lax")
        return resp

    @app.get("/me")
    def me(ctx: Ctx = Depends(current)) -> dict:
        return {"resident": ctx.resident_id, "email": ctx.email, "rights": sorted(ctx.rights)}

    _job_routes(app, cfg, jobs, current, _session_ctx, signin_page, html_page, place)
    return app


def _tracks(job: dict, subs: list, *, from_round: bool) -> tuple:
    """(tracks, round they come from or 0) — the two subtitle files the screen shows: the latest submission's
    `.vtt` files when `from_round` and there is one, else the subject's subtitle files. Each track names the file,
    its language, the screen's role (English, or the spoken language) and the portal URL that reads it."""
    jid = job["job_id"]
    out, n = [], 0
    latest = subs[-1].get("submission") if subs else None
    if from_round and isinstance(latest, dict):
        n = int(latest.get("n") or len(subs))
        for f in latest.get("files") or []:
            if str(f.get("name", "")).endswith(".vtt"):
                out.append({"name": f["name"], "lang": f.get("lang") or "spoken",
                            "url": f"/jobs/{jid}/rounds/{n}/files/{quote(f['name'], safe='')}"})
    else:
        for f in (job.get("subject") or {}).get("files") or []:
            if f.get("role") == "subtitle" and str(f.get("name", "")).endswith(".vtt"):
                m = re.search(r"\.([A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*)\.vtt$", f["name"])
                out.append({"name": f["name"], "lang": m.group(1) if m else "spoken",
                            "url": f"/jobs/{jid}/subject/{quote(f['name'], safe='')}"})
    english = [t for t in out if t["lang"].split("-")[0].lower() == "en"]
    spoken = [t for t in out if t not in english]
    if len(english) != 1 or len(spoken) != 1:
        return [], n
    english[0].update(role="english", label="English")
    spoken[0].update(role="spoken", label=f"Spoken ({spoken[0]['lang']})")
    return [spoken[0], english[0]], n


_BCP47 = re.compile(r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*")


def _video_tracks(job: dict, tracks: list) -> list:
    """The `<track>`s a job's video carries: the review screen's pair when there is one, else every subtitle file of
    the subject — each a same-origin `.vtt` this portal serves, with a real `srclang` (`und` when the file names no
    language), the English track first and on by default."""
    out = [dict(t) for t in tracks]
    if not out:
        for f in (job.get("subject") or {}).get("files") or []:
            if f.get("role") == "subtitle" and str(f.get("name", "")).endswith(".vtt"):
                m = re.search(r"\.([A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*)\.vtt$", f["name"])
                lang = m.group(1) if m else "spoken"
                out.append({"name": f["name"], "lang": lang, "label": lang if m else "Spoken",
                            "url": f"/jobs/{job['job_id']}/subject/{quote(f['name'], safe='')}"})
    for t in out:
        t["srclang"] = t["lang"] if _BCP47.fullmatch(t.get("lang") or "") else "und"
        t.setdefault("label", t["srclang"])
    out.sort(key=lambda t: t["srclang"].split("-")[0].lower() != "en")
    return out


def _job_routes(app: FastAPI, cfg: Config, jobs: Optional[HandsJobs], current, session_ctx, signin_page,
                html_page, place) -> None:
    """The resident's jobs (R5b): the inbox, a job page, its subtitle files, and the writes — every one behind the
    session (`current`), naming the signed-in resident to the hands, never a value from the browser."""

    def need_jobs() -> HandsJobs:
        if jobs is None:
            raise HTTPException(status_code=404, detail="jobs are served by the hosted portal")
        return jobs

    async def json_body(request: Request) -> dict:
        """The JSON body, refused (413) past JSON_MAX BEFORE it is all read — a streamed body with no Content-Length
        is read in pieces and cut off at JSON_MAX + 1 bytes (the hands' `_bounded_body`)."""
        n = request.headers.get("content-length")
        if n is not None and (not n.isdigit() or int(n) > JSON_MAX):
            raise JobRefused(413, "that is larger than a job's files can be")
        buf = bytearray()
        async for piece in request.stream():
            buf += piece
            if len(buf) > JSON_MAX:
                raise JobRefused(413, "that is larger than a job's files can be")
        raw = bytes(buf)
        try:
            body = json.loads(raw)
        except (ValueError, RecursionError):
            raise JobRefused(400, "the body is JSON") from None
        if not isinstance(body, dict):
            raise JobRefused(400, "the body is a JSON object")
        return body

    def who(ctx: Ctx) -> tuple:
        return ctx.resident_id, ctx.email, ctx.session

    @app.get("/jobs")
    def jobs_inbox(ctx: Ctx = Depends(current)) -> HTMLResponse:
        hands = need_jobs()
        try:
            listed = hands.list(ctx.resident_id)
        except JobsUnavailable:
            return html_page(pages.unavailable(place(), "your jobs cannot be read just now — please try again "
                                                            "in a minute", ctx.email), 503)
        rows = [{"job_id": j["job_id"], "title": (j.get("subject") or {}).get("title") or "A job",
                 "status": j.get("status"), "roles": roles(j, ctx.resident_id),
                 "waiting": waiting_on(j, ctx.resident_id, ctx.rights), "created_at": j.get("created_at") or ""}
                for j in listed if job_id_ok(j.get("job_id"))]
        rows.sort(key=lambda r: r["created_at"], reverse=True)
        rows.sort(key=lambda r: not r["waiting"])            # stable: what waits on you first, newest first within
        return html_page(pages.jobs_inbox(place(), ctx.email or ctx.resident_id, rows))

    @app.get("/jobs/{job_id}")
    def job_page(job_id: str, request: Request) -> HTMLResponse:
        # the mail's job link (R6) lands here: signed out, it routes through sign-in and comes back (`next`)
        ctx = session_ctx(request)
        if ctx is None:
            if cfg.mode == "local":
                return html_page(pages.refusal(place(), "this machine's resident is not active"), 403)
            return signin_page(status=401, next_path=f"/jobs/{job_id}" if job_id_ok(job_id) else "")
        hands = need_jobs()
        try:
            view = hands.read(job_id, ctx.resident_id)
        except JobsUnavailable:
            return html_page(pages.unavailable(place(), "this job cannot be read just now — please try again in "
                                                            "a minute", ctx.email), 503)
        except JobRefused as e:
            return html_page(pages.refusal(place(), e.detail if e.status != 404 else "no such job"),
                             e.status if e.status != 404 else 404)
        job, subs = view["job"], view["submissions"]
        r, status = roles(job, ctx.resident_id), job.get("status")
        if "assignee" in r and status in EDIT_STATES:
            mode = "edit"
        elif "reviewer" in r and status == "submitted" and "may_review" in ctx.rights:
            mode = "review"
        else:
            mode = "view"
        # editing goes on from the last hand-in once one was sent back; a review reads the submission under review
        tracks, n = _tracks(job, subs, from_round=mode != "edit" or status == "changes_requested")
        latest_reviews = (subs[-1].get("reviews") or []) if subs and status == "changes_requested" else []
        round_n = len(subs) + 1 if mode == "edit" else n
        ready = bool(job.get("needs_copy")) and status not in THREAD_WAITING
        videos = [{"name": v, "url": f"/jobs/{job['job_id']}/video/{quote(v, safe='')}"}
                  for v in video_names(job)] if ready else []
        thread = None
        if status not in THREAD_WAITING:
            thread = {"can_post": bool(r & {"assignee", "reviewer"}) and status not in THREAD_CLOSED}
        return html_page(pages.job_page(place(), ctx.email or ctx.resident_id, job=job, mode=mode, tracks=tracks,
                                        round_n=round_n, start=mode == "edit" and status == "assigned",
                                        latest_reviews=latest_reviews, videos=videos,
                                        video_tracks=_video_tracks(job, tracks) if videos else [], thread=thread))

    def vtt(data: bytes) -> Response:
        return Response(data, media_type="text/vtt; charset=utf-8")

    @app.get("/jobs/{job_id}/subject/{name}")
    def job_subject(job_id: str, name: str, ctx: Ctx = Depends(current)) -> Response:
        return vtt(need_jobs().subject_file(job_id, ctx.resident_id, name))

    @app.get("/jobs/{job_id}/rounds/{n}/files/{name}")
    def job_round_file(job_id: str, n: int, name: str, ctx: Ctx = Depends(current)) -> Response:
        return vtt(need_jobs().round_file(job_id, ctx.resident_id, n, name))

    # ---- a job's thread and its video (R5d) ------------------------------------------------------------------
    @app.get("/jobs/{job_id}/thread")
    def job_thread(job_id: str, request: Request, ctx: Ctx = Depends(current)) -> JSONResponse:
        q = request.query_params
        try:
            before = int(q["before"]) if q.get("before") not in (None, "") else None
            limit = int(q["limit"]) if q.get("limit") not in (None, "") else None
        except ValueError:
            raise JobRefused(422, "before and limit are whole numbers") from None
        return JSONResponse(need_jobs().thread(job_id, ctx.resident_id, before=before, limit=limit))

    async def bounded(request: Request, limit: int, what: str) -> bytes:
        n = request.headers.get("content-length")
        if n is not None and (not n.isdigit() or int(n) > limit):
            raise JobRefused(413, what)
        buf = bytearray()
        async for piece in request.stream():
            buf += piece
            if len(buf) > limit:
                raise JobRefused(413, what)
        return bytes(buf)

    @app.post("/jobs/{job_id}/thread")
    async def job_thread_post(job_id: str, request: Request, ctx: Ctx = Depends(current)) -> JSONResponse:
        """A reply from the job page: a form (`reply_id`, `text`, `pictures` — up to ten files; multipart), read
        whole under a cap BEFORE it is parsed, then sent on to the hands, who decide again and keep it."""
        hands = need_jobs()
        if not job_id_ok(job_id):
            raise JobRefused(404, "no such job")
        if not (request.headers.get("content-type") or "").lower().startswith(
                ("multipart/form-data", "application/x-www-form-urlencoded")):
            raise JobRefused(415, "a reply is sent as a form")
        too_big = (f"one reply's pictures are at most {REPLY_PICTURES_MAX // (1024 * 1024)} MB together; send the "
                   "rest in another reply")
        request._body = await bounded(request, THREAD_POST_MAX, too_big)     # form() parses these bytes, no more
        try:
            # each picture part is spooled (in memory up to 1 MiB, then to a temporary file)
            form = await request.form(max_files=64, max_fields=16, max_part_size=64 * 1024)
        except Exception:  # noqa: BLE001 — a form that will not parse, or too many parts
            raise JobRefused(400, "the reply's form cannot be read") from None
        finally:
            del request._body                                                 # the raw body is not kept past here
        text, reply_id = form.get("text") or "", form.get("reply_id")
        if not isinstance(text, str) or not reply_id_ok(reply_id):
            raise JobRefused(422, "a reply is its text, pictures, and the reply id the page chose")
        text = text.replace("\r\n", "\n").strip()
        if len(text) > TEXT_CHARS:
            raise JobRefused(422, f"a reply is at most {TEXT_CHARS} characters")
        files = [f for f in form.getlist("pictures") if not isinstance(f, str) and (f.filename or f.size)]
        if len(files) > MAX_PICTURES:
            raise JobRefused(422, f"a reply carries at most {MAX_PICTURES} pictures")
        try:
            if any(f.size is None or f.size > PICTURE_MAX for f in files):
                raise JobRefused(413, f"a picture is at most {PICTURE_MAX // (1024 * 1024)} MB")
            if sum(f.size for f in files) > REPLY_PICTURES_MAX:
                raise JobRefused(413, too_big)
            if not text and not files:
                raise JobRefused(422, "a reply says something: text, a picture, or both")
            from starlette.concurrency import run_in_threadpool
            job = (await run_in_threadpool(hands.read, job_id, ctx.resident_id))["job"]
            if not roles(job, ctx.resident_id) & {"assignee", "reviewer"}:
                raise JobRefused(403, "only the job's assignees and reviewers write in its thread")
            for f in files:
                f.file.seek(0)
            # the spooled parts are read straight into the hands' JSON (`HandsJobs.post_reply`): one buffer
            view, replay = await run_in_threadpool(lambda: hands.post_reply(
                job_id, *who(ctx), reply_id=reply_id, text=text, pictures=[f.file for f in files]))
        finally:
            await form.close()
        return JSONResponse({"reply": view, "replay": replay}, status_code=200 if replay else 201)

    @app.get("/jobs/{job_id}/thread/files/{cid}")
    def job_thread_file(job_id: str, cid: str, request: Request, ctx: Ctx = Depends(current)) -> Response:
        data, ctype = need_jobs().thread_file(job_id, ctx.resident_id, cid,
                                              thumb=request.query_params.get("thumb") == "1")
        # named by its CID, so it never changes; private: it is one job's
        return Response(data, media_type=ctype, headers={"Cache-Control": "private, max-age=86400",
                                                         "X-Content-Type-Options": "nosniff"})

    @app.get("/jobs/{job_id}/video/{name}")
    def job_video(job_id: str, name: str, request: Request, ctx: Ctx = Depends(current)) -> Response:
        """One of the job's own videos, streamed from the hands with the browser's `Range` passed through (206 /
        416), a piece at a time — never held whole."""
        from fastapi.responses import StreamingResponse
        status, head, pieces = need_jobs().video(job_id, ctx.resident_id, name, request.headers.get("range"))
        if status == 416:
            return Response(status_code=416, headers=head)
        ctype = head.pop("Content-Type")                  # one of jobs.VIDEO_TYPES, or application/octet-stream
        return StreamingResponse(pieces, status_code=status, media_type=ctype,
                                 headers={**head, "Cache-Control": "private, no-store",
                                          "X-Content-Type-Options": "nosniff"})

    def assignee_job(hands: HandsJobs, job_id: str, ctx: Ctx, states: tuple) -> dict:
        """The job, when the signed-in resident is one of its assignees and it is in `states` — the portal's own
        first look; the hands decide again."""
        if not job_id_ok(job_id):
            raise JobRefused(404, "no such job")
        job = hands.read(job_id, ctx.resident_id)["job"]
        if "assignee" not in roles(job, ctx.resident_id):
            raise JobRefused(403, "only an assignee edits this job")
        if job.get("status") not in states:
            raise JobRefused(409, f"a {job.get('status')} job takes no edits")
        return job

    @app.post("/jobs/{job_id}/start")
    def job_start(job_id: str, ctx: Ctx = Depends(current)) -> JSONResponse:
        hands = need_jobs()
        assignee_job(hands, job_id, ctx, ("assigned",))
        got = hands.start(job_id, *who(ctx))
        return JSONResponse({"status": (got.get("job") or {}).get("status")})

    @app.post("/jobs/{job_id}/files")
    async def job_files(job_id: str, request: Request, ctx: Ctx = Depends(current)) -> JSONResponse:
        hands = need_jobs()
        body = await json_body(request)
        name, text = body.get("name"), body.get("vtt")
        if not handin_name_ok(name):
            raise JobRefused(422, "a hand-in is a .vtt file, named plainly")
        if not isinstance(text, str) or not text:
            raise JobRefused(422, "vtt is the file's text")
        try:
            data = text.encode("utf-8")
        except UnicodeEncodeError:                           # a lone surrogate: not text a file can hold
            raise JobRefused(400, "vtt is the file's text, as UTF-8") from None
        if len(data) > FILE_MAX:
            raise JobRefused(413, f"a hand-in file is at most {FILE_MAX} bytes")
        from starlette.concurrency import run_in_threadpool
        job = await run_in_threadpool(assignee_job, hands, job_id, ctx, ("in_progress", "changes_requested"))
        if name not in subtitle_names(job):
            raise JobRefused(422, "a hand-in is one of the job's subtitle files, by its exact name")
        got = await run_in_threadpool(hands.upload, job_id, *who(ctx), name, data)
        return JSONResponse({k: got.get(k) for k in ("name", "cid", "size", "round")}, status_code=201)

    @app.post("/jobs/{job_id}/submit")
    async def job_submit(job_id: str, request: Request, ctx: Ctx = Depends(current)) -> JSONResponse:
        hands = need_jobs()
        if not job_id_ok(job_id):
            raise JobRefused(404, "no such job")
        body = await json_body(request)
        from starlette.concurrency import run_in_threadpool
        got = await run_in_threadpool(lambda: hands.submit(job_id, *who(ctx), files=body.get("files"),
                                                           counts=body.get("counts"), notes=body.get("notes") or ""))
        return JSONResponse({"status": (got.get("job") or {}).get("status"),
                             "submission": (got.get("submission") or {}).get("n")}, status_code=201)

    @app.post("/jobs/{job_id}/review")
    async def job_review(job_id: str, request: Request, ctx: Ctx = Depends(current)) -> JSONResponse:
        hands = need_jobs()
        if not job_id_ok(job_id):
            raise JobRefused(404, "no such job")
        body = await json_body(request)
        from starlette.concurrency import run_in_threadpool
        got = await run_in_threadpool(lambda: hands.review(job_id, *who(ctx), submission=body.get("submission"),
                                                           verdict=body.get("verdict"), notes=body.get("notes") or "",
                                                           line_comments=body.get("line_comments") or []))
        return JSONResponse({"status": (got.get("job") or {}).get("status")}, status_code=201)

    def asset(name: str):
        kind = "text/css" if name.endswith(".css") else "text/javascript"

        def serve() -> Response:
            return Response(pages.ASSETS[name], media_type=kind,
                            headers={"Cache-Control": "public, max-age=31536000, immutable"})
        return serve
    for name in pages.ASSETS:                               # the job page's own files (public, like pow.js)
        app.add_api_route(f"/static/{name}", asset(name), methods=["GET"], name=f"static_{name}")


def unguarded_routes(app: FastAPI) -> list:
    """Routes the session guard cannot cover: anything that is not a plain HTTP route (a mounted sub-app, a
    websocket route). The portal must have none; `serve` refuses to start an app with any, and a test checks."""
    from fastapi.routing import APIRoute
    from starlette.routing import Route
    return [getattr(r, "path", repr(r)) for r in app.routes if type(r) not in (APIRoute, Route)]
