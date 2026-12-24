"""get.mnem.com — the download service for mnem's private code (docs/code-distribution-build-plan.md D3).

It serves what `ops/release-code.py publish` uploaded and holds no book key. Every download is by link:

| route | who | does |
|---|---|---|
| `POST /links` | admin bearer | `{product, deployment, for, ttl_days ≤ 30, codebook?}` → `201 {url, prompt, expires_at, jti}` |
| `GET /links/{jti}` | admin bearer | the link's record and state (`open`/`expired`/`revoked`), never its token |
| `DELETE /links/{jti}` | admin bearer | revoke; the next request through the link is refused |
| `GET /d/{token}` | link holder | `302` to a 5-minute V4 signed URL for the latest zip, `X-Sha256`; counts a download |
| `GET /d/{token}/latest.json` | link holder | the signed `latest.json`, unchanged, `X-Mnem-Root` = the link's deployment's root |
| `GET /v1/download`, `GET /v1/latest.json` | `Authorization: Bearer <token>` | the same, for the updater |
| `GET /reading-room/latest.json` | anyone | the Reading Room desktop app's signed update feed, unchanged, `no-cache` |
| `GET /reading-room/latest.json.sig` | anyone | its detached signature, unchanged, `no-cache` |
| `GET /reading-room/reading-room-payload-<version>.zip` | anyone | `302` to a 5-minute V4 signed URL for that payload |
| `GET /<product>/<channel>/download` | anyone | `302` to the newest build's file route (`/reading-room/download` = nightly) |
| `GET /<product>/<channel>/latest.json` | anyone | the newest build's release record, `no-cache` |
| `GET /<product>/<channel>/<YYYY-MM>/<DD>/<name>` | anyone | `302` to a 5-minute V4 signed URL for that build's file |
| `GET /<product>/<channel>/<YYYY-MM>/<DD>/<name>.sha256` | anyone | `<sha256>  <name>`, from the record, `no-cache` |
| `GET /<product>/<channel>/`, `GET /<product>/<channel>/<YYYY-MM>/` | anyone | the line's browse pages (HTML) |
| `GET /<product>/` | anyone | `302` to the product's line page (nightly first) |
| `GET /healthz` | anyone | liveness |

The `/reading-room/` routes are PUBLIC by the operator's decision (2026-11-29): they serve only the bucket prefix
`public/reading-room/` that the room's `ops/release.py publish` writes, need no link, count nothing and never
read a link record. Until he publishes they answer `404 {"detail": "not published"}`.

The release lines (`/<product>/<channel>/…`, docs/release-databook-plan.md R4) read the RELEASE DATABOOK through
a listener seat (`releases.ReleaseBook`): one sealed record per build at `/<product>/<channel>/<YYYY-MM>/<DD>/
<version>.yobj`, listed through the deployment index. The nightly copies each build's file and sealed record into
this service's own release bucket, named by kuri (`files/<hex>`, `records/<hex>`); the file is signed out from
there by a URL pinned to ONE object generation, and only a generation whose bytes getmnem has itself hashed to the
kuri (and whose size is the record's). Uploader metadata is never trusted. getmnem never reads the deployment's content
bucket. Only the lines named in
`release_lines` answer; any other first segment is the same 404. They are public and count nothing. Everything else stays
link-only.

The public release-record reads carry CORS for mnem.com's download page only (`cors.py`); no link or admin
route ever does.

There is no listing of links, products or the public prefix. A CONFIGURED release line has browse pages
(`/<product>/<channel>/`, `/<product>/<channel>/<YYYY-MM>/`, `/<product>/` → its line): the builds anyone may already
download, rendered from the records the file route reads. A link that does not open — forged,
malformed, expired, revoked, or disagreeing with its record — is `401 {"detail": "unauthorized"}`, the same
bytes every time. Each request reads the record fresh, so a revoke takes effect on the next request.

The admin bearer (Secret Manager) is compared in constant time and never logged; the link HMAC key
(`getmnem-link-secret`) is a separate secret. Cloud Run's request log records `/d/<token>` paths — the
accepted exception (D3 walls); the service itself logs no token.
"""
from __future__ import annotations

import hmac
import html
import json
import os
import re
import threading
import time
from collections import OrderedDict
from typing import Callable, Optional

from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse, Response

from . import cors as C
from . import links as L
from .prompt import build_prompt
from .releases import DAY_RE, MONTH_RE, NAME_RE, SEGMENT_RE, BookUnreadable

SIGNED_URL_TTL = 300
_VERSION_RE = re.compile(r"\d{4}\.\d{2}\.\d{2}-[1-9]\d{0,5}")
_SHA_RE = re.compile(r"[0-9a-f]{64}")
_SS58_RE = re.compile(r"[1-9A-HJ-NP-Za-km-z]{46,48}")
_COUNT_RETRIES = 8
_UNAUTHORIZED = {"detail": "unauthorized"}
_PUBLIC_ROOM = "public/reading-room/"
_PAYLOAD_RE = re.compile(r"reading-room-payload-\d{4}\.\d{2}\.\d{2}-[1-9]\d{0,5}\.zip")
_NOT_PUBLISHED = {"detail": "not published"}
_NO_BUILD = {"detail": "not published: this release line has no build yet"}
_BOOK_UNREADABLE = {"detail": "the release book cannot be read right now"}
_VERDICTS_MAX = 1024        # (object, generation) hash verdicts kept in memory


def create_app(store, *, admin_token: str, link_secret, public_base: str,
               now: Callable[[], int] = lambda: int(time.time()), releases=None, release_store=None,
               release_lines=(), cors_origins=None):
    if not isinstance(admin_token, str) or len(admin_token) < 32 or admin_token != admin_token.strip() \
            or any(c.isspace() or ord(c) < 32 for c in admin_token):
        # a Secret Manager value with a trailing newline would 401 every admin call: refuse it at boot
        raise ValueError("the admin bearer is at least 32 characters, with no whitespace")
    secret = L.check_secret(link_secret)
    if hmac.compare_digest(secret, admin_token.encode("utf-8")):
        raise ValueError("the link secret and the admin bearer must be different secrets")
    base = public_base.rstrip("/") if isinstance(public_base, str) else ""
    if not re.fullmatch(r"https://[A-Za-z0-9.-]+(?::[0-9]{1,5})?", base):
        # the prompt only carries an https link with no path prefix: refuse anything else at boot, never
        # at the first mint (which would have written a record first)
        raise ValueError("public_base is the service's https://<host> address, with no path")

    lines = frozenset(release_lines or ())
    for line in lines:
        prod, _, chan = line.partition("/")
        if not (SEGMENT_RE.fullmatch(prod) and SEGMENT_RE.fullmatch(chan)) or prod in ("d", "v1", "links"):
            raise ValueError(f"release line {line!r} is <product>/<channel>, lower-case, and not a link route")
    if lines and (releases is None or release_store is None):
        raise ValueError("release lines need the release book reader and the store that signs its files")

    # mnem.com's download page reads the public release record from the browser (getmnem/cors.py)
    allowed = C.origins_from(os.environ) if cors_origins is None else C.check_origins(cors_origins)

    app = FastAPI(title="getmnem", docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)
    C.install(app, allowed)

    def unauthorized():
        return JSONResponse(_UNAUTHORIZED, status_code=401)

    def is_admin(authorization: Optional[str]) -> bool:
        supplied = (authorization or "")
        if not supplied.startswith("Bearer "):
            return False
        return hmac.compare_digest(supplied[len("Bearer "):].strip().encode("utf-8"), admin_token.encode("utf-8"))

    def read_json(key: str):
        got = store.get(key)
        if got is None:
            return None, None, None
        raw, gen = got
        try:
            return json.loads(raw), raw, gen
        except ValueError:
            return None, raw, gen

    def open_link(token: str):
        """`(claim, record)` the token opens, or None. Read fresh every time: no cache, so a revoke is
        immediate."""
        try:
            claim = L.verify_token(secret, token, now=now())
            record, _, _ = read_json(L.record_key(claim.jti))
            return claim, L.check_record(record, claim, now=now())
        except (L.LinkInvalid, ValueError):
            return None

    def latest_of(product: str):
        """The product's `latest.json`, only if every field this service USES is well formed: the version
        names the zip key, and the version, sha256 and publisher go into the prompt's shell. (The signature
        is the updater's check; this one keeps a malformed document from becoming a key or a command.)"""
        latest, raw, _ = read_json(f"{product}/latest.json")
        ok = (isinstance(latest, dict) and latest.get("product") == product
              and isinstance(latest.get("version"), str) and _VERSION_RE.fullmatch(latest["version"])
              and isinstance(latest.get("sha256"), str) and _SHA_RE.fullmatch(latest["sha256"])
              and isinstance(latest.get("publisher"), str) and _SS58_RE.fullmatch(latest["publisher"]))
        return (latest, raw) if ok else (None, None)

    def count_download(claim) -> str:
        """Count one download on the record: `"counted"`, `"invalid"` or `"busy"`. The record is re-checked
        each round, so a revoke that lands between the first check and the count refuses instead of
        counting onto a revoked record."""
        key = L.record_key(claim.jti)
        for _ in range(_COUNT_RETRIES):
            record, _, gen = read_json(key)
            try:
                L.check_record(record, claim, now=now())
            except L.LinkInvalid:
                return "invalid"
            if store.replace(key, json.dumps(L.record_download(record, now=now()), sort_keys=True).encode(), gen):
                return "counted"
        return "busy"

    def bearer_token(authorization: Optional[str]) -> str:
        a = authorization or ""
        return a[len("Bearer "):].strip() if a.startswith("Bearer ") else ""

    # ---- the holder's routes ------------------------------------------------------------------------------

    def download(token: str):
        opened = open_link(token)
        if opened is None:
            return unauthorized()
        claim, record = opened
        latest, _ = latest_of(record["product"])
        if latest is None:
            return JSONResponse({"detail": "no release is published yet"}, status_code=503)
        key = f"{record['product']}/{latest['version']}.zip"
        if store.size(key) is None:
            return JSONResponse({"detail": "the release is not available"}, status_code=503)
        counted = count_download(claim)
        if counted == "invalid":
            return unauthorized()
        if counted != "counted":
            return JSONResponse({"detail": "try again"}, status_code=503)
        url = store.signed_url(key, ttl_seconds=SIGNED_URL_TTL, filename=f"{record['product']}-{latest['version']}.zip")
        return Response(status_code=302, headers={"Location": url, "X-Sha256": latest["sha256"],
                                                  "X-Mnem-Version": latest["version"], "Cache-Control": "no-store"})

    def latest_json(token: str):
        opened = open_link(token)
        if opened is None:
            return unauthorized()
        _, record = opened
        latest, raw = latest_of(record["product"])
        if latest is None:
            return JSONResponse({"detail": "no release is published yet"}, status_code=503)
        headers = {"Cache-Control": "no-store"}
        root = (latest.get("roots") or {}).get(record["deployment"])
        if isinstance(root, str):
            headers["X-Mnem-Root"] = root
        return Response(content=raw, media_type="application/json", headers=headers)

    @app.get("/health")           # Cloud Run reserves /healthz; both answer locally
    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    @app.get("/d/{token}")
    def d(token: str):
        return download(token)

    @app.get("/d/{token}/latest.json")
    def d_latest(token: str):
        return latest_json(token)

    @app.get("/v1/download")
    def v1_download(authorization: Optional[str] = Header(None)):
        return download(bearer_token(authorization))

    @app.get("/v1/latest.json")
    def v1_latest(authorization: Optional[str] = Header(None)):
        return latest_json(bearer_token(authorization))

    def not_published():
        return JSONResponse(_NOT_PUBLISHED, status_code=404)

    # ---- release lines: the release databook (docs/release-databook-plan.md R4) ----------------------------
    # Registered BEFORE the Reading Room feed's `/reading-room/{name:path}`, so `/reading-room/nightly/…` is a
    # release line. A path reaches the book only when its line is configured and every segment fullmatched.

    def line_of(product: str, channel: str) -> bool:
        return f"{product}/{channel}" in lines

    def unreadable():
        return JSONResponse(_BOOK_UNREADABLE, status_code=503)

    def build_route(product: str, channel: str, found: dict) -> Optional[str]:
        arts = (found.get("record") or {}).get("artifacts") or []
        art = arts[0] if arts and isinstance(arts[0], dict) else {}
        name = art.get("name")
        if not (isinstance(name, str) and NAME_RE.fullmatch(name)) or releases.key_of(art.get("kuri")) is None:
            return None                     # never a redirect to a file the file route would refuse
        return f"/{product}/{channel}/{found['month']}/{found['day']}/{name}"

    verdicts: "OrderedDict[tuple, bool]" = OrderedDict()      # (key, generation) -> bytes hash to the key's kuri
    verdicts_lock = threading.Lock()

    def verified_generation(key: str, art: dict) -> Optional[int]:
        """The generation of `key` to sign out, or None. The object must be there with the record's size, and
        getmnem hashes that generation ITSELF (blake3 against the hex the key is named by) once per (key,
        generation), caching the verdict. Metadata the uploader wrote (`sha256`) is informational only. A
        replaced object is a new generation, hashed afresh; a URL already handed out names the old one and 404s."""
        st = release_store.stat(key)
        size = art.get("size")
        if not (isinstance(st, dict) and type(size) is int and st.get("size") == size):
            return None
        gen = st.get("generation")
        if gen is None:
            return None
        with verdicts_lock:
            verdict = verdicts.get((key, gen))
            if verdict is not None:
                verdicts.move_to_end((key, gen))
        if verdict is None:
            verdict = release_store.blake3_of(key, gen) == key[len(releases.files_prefix):]
            with verdicts_lock:
                verdicts[(key, gen)] = verdict
                while len(verdicts) > _VERDICTS_MAX:
                    verdicts.popitem(last=False)
        return gen if verdict else None

    @app.get("/{product}/{channel}/download")
    def line_download(product: str, channel: str):
        if not line_of(product, channel):
            return not_published()
        try:
            found = releases.latest(product, channel)
        except BookUnreadable:
            return unreadable()
        if found is None:
            return JSONResponse(_NO_BUILD, status_code=404)
        route = build_route(product, channel, found)
        if route is None:
            return unreadable()
        return Response(status_code=302, headers={"Location": route, "Cache-Control": "no-store"})

    @app.api_route("/{product}/{channel}/latest.json", methods=["GET", "HEAD"])
    def line_latest(product: str, channel: str):
        if not line_of(product, channel):
            return not_published()
        try:
            found = releases.latest(product, channel)
        except BookUnreadable:
            return unreadable()
        if found is None:
            return JSONResponse(_NO_BUILD, status_code=404)
        return Response(content=json.dumps(found["record"], sort_keys=True, indent=1).encode() + b"\n",
                        media_type="application/json", headers={"Cache-Control": "no-cache"})

    @app.get("/{product}/{channel}/{month}/{day}/{name}")
    def line_file(product: str, channel: str, month: str, day: str, name: str):
        sha = name.endswith(".sha256")
        base = name[:-len(".sha256")] if sha else name
        if not (line_of(product, channel) and MONTH_RE.fullmatch(month) and DAY_RE.fullmatch(day)
                and NAME_RE.fullmatch(base)):
            return not_published()
        try:
            hit = releases.artifact(product, channel, month, day, base)
        except BookUnreadable:
            return unreadable()
        if hit is None:
            return not_published()
        art = hit["artifact"]
        if sha:
            digest = art.get("sha256")
            if not (isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest)):
                return not_published()
            return Response(content=f"{digest}  {base}\n".encode(), media_type="text/plain; charset=us-ascii",
                            headers={"Cache-Control": "no-cache"})
        key = releases.key_of(art.get("kuri"))
        gen = None
        if key is not None and key.startswith(releases.files_prefix):
            gen = verified_generation(key, art)
        if gen is None:
            return unreadable()
        url = release_store.signed_url(key, ttl_seconds=SIGNED_URL_TTL, filename=base, generation=gen)
        headers = {"Location": url, "Cache-Control": "no-store"}
        if isinstance(art.get("sha256"), str) and re.fullmatch(r"[0-9a-f]{64}", art["sha256"]):
            headers["X-Sha256"] = art["sha256"]
        return Response(status_code=302, headers=headers)

    # ---- the public Reading Room feed (the operator, 2026-11-29) ---------------------------------------------------
    # No auth, no counting, never a link record. Only three shapes of name reach the store, each as a fixed
    # prefix + a name the regex fullmatched, so no `..` or encoded slash can name another key.

    def public_file(name: str, media_type: str):
        got = store.get(_PUBLIC_ROOM + name)
        if got is None:
            return not_published()
        return Response(content=got[0], media_type=media_type, headers={"Cache-Control": "no-cache"})

    @app.api_route("/reading-room/latest.json", methods=["GET", "HEAD"])
    def room_latest():
        return public_file("latest.json", "application/json")

    @app.api_route("/reading-room/latest.json.sig", methods=["GET", "HEAD"])
    def room_latest_sig():
        return public_file("latest.json.sig", "text/plain; charset=us-ascii")

    @app.get("/reading-room/download")       # the stable link mnem.com's Reading Room button uses
    def room_download():
        if not line_of("reading-room", "nightly"):
            return JSONResponse(_NO_BUILD, status_code=404)
        return Response(status_code=302, headers={"Location": "/reading-room/nightly/download",
                                                  "Cache-Control": "no-store"})

    # ---- the release lines' browse pages (docs: nightly-publish.md "The release book", R4) -----------------------
    # Rendered here from the records `latest` and the file route already read: the newest build and the months on
    # the line's page, every build of a month on the month's page, each linking to the file route and its .sha256.
    # Only configured lines answer; a build is listed when its record reads and its file passes the file route's
    # own name and kuri checks (the file object itself is not fetched), and never an unordered version `latest`
    # would not serve.

    def page(title: str, body: str) -> Response:
        doc = ('<!doctype html>\n<html lang="en"><head><meta charset="utf-8">'
               '<meta name="viewport" content="width=device-width, initial-scale=1">'
               f"<title>{html.escape(title)}</title><style>body{{font:15px/1.5 system-ui,sans-serif;max-width:46rem;"
               "margin:2rem auto;padding:0 1rem;color:#222}a{color:#0b57d0}code{font-size:13px;color:#555}"
               "li{margin:.25rem 0}</style></head><body>" + body + "</body></html>\n")
        return Response(content=doc.encode("utf-8"), media_type="text/html; charset=utf-8",
                        headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff",
                                 "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'"})

    def build_items(product: str, channel: str, month: str, day: str, rec: dict) -> str:
        items = []
        arts = rec.get("artifacts")
        for a in arts if isinstance(arts, list) else []:
            name = a.get("name") if isinstance(a, dict) else None
            if not (isinstance(name, str) and NAME_RE.fullmatch(name)) or releases.key_of(a.get("kuri")) is None:
                continue
            route = html.escape(f"/{product}/{channel}/{month}/{day}/{name}")
            size = a.get("size") if type(a.get("size")) is int and 0 < a["size"] < 2 ** 53 else None
            items.append(f'<a href="{route}">{html.escape(name)}</a>'
                         + (f" ({size / 1e6:.1f} MB)" if size else "")
                         + f' · <a href="{route}.sha256">sha256</a>')
        return "; ".join(items)

    @app.get("/{product}/")
    def product_page(product: str):
        chans = sorted(c for p, _, c in (x.partition("/") for x in lines) if p == product)
        if not chans:
            return not_published()
        chan = "nightly" if "nightly" in chans else chans[0]
        return Response(status_code=302, headers={"Location": f"/{product}/{chan}/", "Cache-Control": "no-store"})

    @app.get("/{product}/{channel}/")
    def line_page(product: str, channel: str):
        if not line_of(product, channel):
            return not_published()
        try:
            found = releases.latest(product, channel)
            months = releases.months(product, channel)
        except BookUnreadable:
            return unreadable()
        title = f"{product} · {channel}"
        body = f"<h1>{html.escape(title)}</h1>"
        if found is None:
            body += "<p>No build yet.</p>"
        else:
            rec = found["record"]
            v = str(rec.get("version") or "")
            items = build_items(product, channel, found["month"], found["day"], rec)
            body += (f"<h2>Newest: {html.escape(v)}</h2><p>{html.escape(found['month'])}-{html.escape(found['day'])}"
                     f"{': ' + items if items else ''}</p>")
        if months:
            body += "<h2>By month</h2><ul>" + "".join(
                f'<li><a href="/{html.escape(product)}/{html.escape(channel)}/{m}/">{m}</a></li>' for m in months
            ) + "</ul>"
        return page(title, body)

    @app.get("/{product}/{channel}/{month}/")
    def month_page(product: str, channel: str, month: str):
        if not (line_of(product, channel) and MONTH_RE.fullmatch(month)):
            return not_published()
        try:
            # only a month the line has reaches the month read: a made-up one costs one cached listing, never a
            # cache entry or a walk of its own (the cache is keyed by real months only)
            if month not in releases.months(product, channel):
                return not_published()
            builds = releases.month_builds(product, channel, month)
        except BookUnreadable:
            return unreadable()
        if not builds:
            return not_published()
        title = f"{product} · {channel} · {month}"
        rows = "".join(f"<li><b>{html.escape(b['version'])}</b> <code>{month}-{b['day']}</code> "
                       f"{build_items(product, channel, month, b['day'], b['record'])}</li>" for b in builds)
        body = (f'<p><a href="/{html.escape(product)}/{html.escape(channel)}/">{html.escape(product)} · '
                f"{html.escape(channel)}</a></p><h1>{html.escape(month)}</h1><ul>{rows}</ul>")
        return page(title, body)

    @app.get("/reading-room/{name:path}")       # :path, so a name with a slash gets the same 404 body
    def room_payload(name: str):
        if not _PAYLOAD_RE.fullmatch(name):
            return not_published()
        key = _PUBLIC_ROOM + name
        if store.size(key) is None:
            return not_published()
        url = store.signed_url(key, ttl_seconds=SIGNED_URL_TTL, filename=name)
        return Response(status_code=302, headers={"Location": url, "Cache-Control": "no-store"})

    # ---- the custodian's routes ---------------------------------------------------------------------------

    @app.post("/links")
    async def mint(request: Request, authorization: Optional[str] = Header(None)):
        if not is_admin(authorization):                 # before the body is even parsed
            return unauthorized()
        try:
            body = json.loads(await request.body())
        except ValueError:
            body = None
        if not isinstance(body, dict):
            return JSONResponse({"detail": "the body is a JSON object"}, status_code=400)
        try:
            product = L.check_product(body.get("product"))
            deployment = L.check_deployment(body.get("deployment"))
            ttl = L.check_ttl_days(body.get("ttl_days", L.MAX_TTL_DAYS))
            codebook = L.check_codebook(body.get("codebook"))
        except ValueError as e:
            return JSONResponse({"detail": str(e)}, status_code=400)
        latest, _ = latest_of(product)
        if latest is None:
            return JSONResponse({"detail": f"no {product} release is published yet"}, status_code=409)
        t = now()
        jti = L.new_jti()
        try:
            record = L.build_record(jti=jti, product=product, deployment=deployment, issued_for=body.get("for"),
                                    now=t, ttl_days=ttl, codebook=codebook)
        except ValueError as e:
            return JSONResponse({"detail": str(e)}, status_code=400)
        token = L.mint_token(secret, product=product, deployment=deployment, exp=L.unix(record["expires_at"]),
                             jti=jti)
        url = f"{base}/d/{token}"
        # the prompt is built BEFORE the record is written: a prompt that cannot be built leaves no orphan link
        prompt = build_prompt(url=url, product=product, deployment=deployment, version=latest["version"],
                              publisher=latest["publisher"], expires_at=record["expires_at"], codebook=codebook)
        if not store.create(L.record_key(jti), json.dumps(record, sort_keys=True).encode()):
            return JSONResponse({"detail": "try again"}, status_code=503)
        return JSONResponse({"url": url, "prompt": prompt, "expires_at": record["expires_at"], "jti": jti},
                            status_code=201)

    @app.get("/links/{jti}")
    def status(jti: str, authorization: Optional[str] = Header(None)):
        if not is_admin(authorization):
            return unauthorized()
        try:
            record, _, _ = read_json(L.record_key(jti))
        except ValueError:
            record = None
        if not isinstance(record, dict):
            return JSONResponse({"detail": "no such link"}, status_code=404)
        return L.status_view(record, now=now())

    @app.delete("/links/{jti}")
    def revoke(jti: str, authorization: Optional[str] = Header(None)):
        if not is_admin(authorization):
            return unauthorized()
        try:
            key = L.record_key(jti)
        except ValueError:
            return JSONResponse({"detail": "no such link"}, status_code=404)
        for _ in range(_COUNT_RETRIES):
            record, _, gen = read_json(key)
            if not isinstance(record, dict):
                return JSONResponse({"detail": "no such link"}, status_code=404)
            if store.replace(key, json.dumps(L.revoke(record, now=now()), sort_keys=True).encode(), gen):
                record, _, _ = read_json(key)
                return L.status_view(record, now=now())
        return JSONResponse({"detail": "try again"}, status_code=503)

    return app



def release_book_from_env(env=None):
    """`(releases, release_store, release_lines)` from the environment, or `(None, None, ())` when no release book
    is configured (the release-line routes then answer 404). All or nothing: a partial configuration raises at
    boot, never at the first download.
      GETMNEM_RELEASE_LINES     comma-separated `<product>/<channel>` (`reading-room/nightly`)
      GETMNEM_RELEASE_BOOK      the release book's uuid
      GETMNEM_RELEASE_CHANNEL   its channel id
      GETMNEM_RELEASE_KEY       its content key, 64 hex (Secret Manager: the listener seat's book key)
      GETMNEM_RELEASE_INDEX     the deployment index's https base (`https://example-tenant-project.as.r.appspot.com`)
      GETMNEM_RELEASE_BUCKET    the RELEASE bucket the nightly copies builds into (`mnem-releases`); never a
                                deployment's content bucket
      GETMNEM_RELEASE_PREFIX    its files prefix (`files/`); records are read from `records/`"""
    env = os.environ if env is None else env
    names = ("GETMNEM_RELEASE_BOOK", "GETMNEM_RELEASE_CHANNEL", "GETMNEM_RELEASE_KEY", "GETMNEM_RELEASE_INDEX",
             "GETMNEM_RELEASE_BUCKET", "GETMNEM_RELEASE_PREFIX")
    lines = tuple(x.strip() for x in (env.get("GETMNEM_RELEASE_LINES") or "").split(",") if x.strip())
    if not lines:
        if any(env.get(n) for n in names):
            raise ValueError("GETMNEM_RELEASE_* is set but GETMNEM_RELEASE_LINES is empty")
        return None, None, ()
    missing = [n for n in names if not env.get(n)]
    if missing:
        raise ValueError(f"release lines are configured but {', '.join(missing)} is not set")
    try:
        key = bytes.fromhex(env["GETMNEM_RELEASE_KEY"].strip())
    except ValueError:
        raise ValueError("GETMNEM_RELEASE_KEY is 64 hex characters") from None
    bucket, prefix = env["GETMNEM_RELEASE_BUCKET"].strip(), env["GETMNEM_RELEASE_PREFIX"].strip()
    if bucket.endswith("-content"):
        # the deployments' content buckets are `<name>-content`: getmnem reads its own copies, never those
        raise ValueError(f"GETMNEM_RELEASE_BUCKET {bucket!r} is a deployment's content bucket; it names the "
                         "release bucket the nightly copies builds into (mnem-releases)")
    from .releases import FILES_PREFIX, ReleaseBook, http_get_json, index_list_folder
    if prefix != FILES_PREFIX:
        # exactly `files/`: every other folder of the bucket is something else's (links/, public/, stats/,
        # records/, and the link downloads' `<product>/` folders), so no other value is safe to sign under
        raise ValueError(f"GETMNEM_RELEASE_PREFIX is {FILES_PREFIX!r} (where the nightly copies files), not {prefix!r}")
    from .store import GcsStore
    store = GcsStore(bucket)
    book = env["GETMNEM_RELEASE_BOOK"]
    releases = ReleaseBook(channel_id=int(env["GETMNEM_RELEASE_CHANNEL"]), key=key,
                           list_folder=index_list_folder(http_get_json(env["GETMNEM_RELEASE_INDEX"]), book),
                           read_object=lambda k: (store.get(k) or (None,))[0], files_prefix=prefix,
                           store_ok=store.exists)
    return releases, store, lines


def live_app():  # pragma: no cover — wires GCS + secrets from env
    """Production wiring. Every value comes from the environment (secrets from Secret Manager, mounted as
    env by Cloud Run); nothing is baked into the image:
      GETMNEM_BUCKET        the release bucket (`mnem-releases`)
      GETMNEM_ADMIN_TOKEN   the admin bearer (`getmnem-admin-token`)
      GETMNEM_LINK_SECRET   the link HMAC key (`getmnem-link-secret`, ≥ 32 bytes)
      GETMNEM_PUBLIC_BASE   the service's public address (`https://get.mnem.com`)
    and, for the release lines, the GETMNEM_RELEASE_* of `release_book_from_env`; GETMNEM_CORS_ORIGINS
    (optional, read by `create_app`) names the origins the public reads allow (cors.py)."""
    from .store import GcsStore
    releases, release_store, lines = release_book_from_env()
    return create_app(GcsStore(os.environ["GETMNEM_BUCKET"]), admin_token=os.environ["GETMNEM_ADMIN_TOKEN"],
                      link_secret=os.environ["GETMNEM_LINK_SECRET"], public_base=os.environ["GETMNEM_PUBLIC_BASE"],
                      releases=releases, release_store=release_store, release_lines=lines)
