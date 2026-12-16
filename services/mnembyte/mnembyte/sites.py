"""mnembyte-sites — a folder of a book, served as a website from one folder kuri (W2a,
docs/websites-build-plan.md S0–S1).

A site is `content.applied` of a folder: records become the files they describe, refs the files they point
at. The server's only content configuration for a site is (book, channel, folder kuri); the HOST says which
site. Published hosts are `<slug>.sites.<apex>` and any custom domain whose status is `live`, both read from
the `website` records (`/.sites/<ss>/<slug>/site.yobj`) of the books this service serves. A DRAFT host `d-<label>.sites.<apex>` is a
site-mode drive link (`/.links/`): it serves the live kuri of its folder while the link is live — expiry is
checked on every request, a revocation within the refresh window.

    GET /                 the folder's `index.html` if it has one, else the folder's listing (the drive view)
    GET /<path>           the applied file; a folder → its `index.html`, else its listing
    GET /_mnem/list?path= the applied listing of one folder as JSON (what a gallery's JS fetches, same origin)
    GET /_mnem/manifest   every applied file of the site as JSON

THE WALLS (each is a test in tests/test_sites.py):
- a host that names no live site is a 404; a paused, archived or never-published site serves nothing;
- only what `applied.plan(withhold=True)` admits is served: never a dot-path, never a non_distributable item
  (failing closed per folder), never an archive report, never another book's content;
- every response carries the site CSP (`default-src 'self'`, no third-party script — an HTML page's own inline
  scripts admitted by their sha256, never 'unsafe-inline' —, `frame-ancestors
  'none'`), `nosniff`, `no-referrer`; nothing outside the MIME allow-list is served inline; no cookie, ever;
- the ETag is the content's kuri, so a published path is cacheable and a new release is a new tag;
- a slug claimed by two books is served by neither (fail closed, logged) — the publish API refuses it first.
"""
from __future__ import annotations

import base64
import hashlib
import html as _html
import logging
import re
import threading
import time
from html.parser import HTMLParser
from typing import Any, Callable, Optional
from urllib.parse import quote

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse

from content import applied, navigate
from content import drive_link as dl
from content import site as st

log = logging.getLogger("mnembyte.sites")

SITE_CSP = ("default-src 'self'; img-src 'self' data:; media-src 'self'; font-src 'self'; connect-src 'self'; "
            "script-src 'self'; style-src 'self' 'unsafe-inline'; object-src 'none'; base-uri 'self'; "
            "form-action 'self'; frame-ancestors 'none'")
#: an HTML page's OWN inline scripts are allowed by their sha256, computed from the page as served — never
#: 'unsafe-inline'. A static export puts inline scripts in every page (Next.js App Router: `self.__next_f.push`,
#: Astro islands): under `script-src 'self'` alone such a site loads as a blank shell. A hash admits exactly the
#: script text the author published in THAT page, and nothing a page later injects into its DOM.
MAX_HASHED_HTML = 4 * 1024 * 1024
MAX_SCRIPT_HASHES = 200
_HASH_CACHE = 512


class _InlineScripts(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.scripts: list = []
        self._open: Optional[list] = None

    def handle_starttag(self, tag, attrs):
        if tag == "script" and not any(k == "src" for k, _ in attrs):
            self._open = []

    def handle_endtag(self, tag):
        if tag == "script" and self._open is not None:
            self.scripts.append("".join(self._open))
            self._open = None

    def handle_data(self, data):
        if self._open is not None:
            self._open.append(data)


def inline_script_hashes(html: bytes) -> Optional[list]:
    """`'sha256-…'` for each inline `<script>` of `html`, in order of first appearance, or None when the page is
    too large or holds too many to admit (the caller then sends the plain `script-src 'self'`: it fails closed).
    The text is hashed as the browser hashes it: UTF-8, after the HTML tokenizer's newline normalization."""
    if len(html) > MAX_HASHED_HTML:
        return None
    text = html.decode("utf-8", errors="replace").lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    parser = _InlineScripts()
    try:
        parser.feed(text)
        parser.close()
    except Exception:  # noqa: BLE001 — a page the parser chokes on gets no inline script, not a 500
        return None
    out: list = []
    for body in parser.scripts:
        h = "'sha256-" + base64.b64encode(hashlib.sha256(body.encode("utf-8")).digest()).decode() + "'"
        if h not in out:
            out.append(h)
    return out if len(out) <= MAX_SCRIPT_HASHES else None


def site_csp(hashes: Optional[list] = None) -> str:
    return SITE_CSP if not hashes else SITE_CSP.replace("script-src 'self'", "script-src 'self' " + " ".join(hashes))


LISTING_CSP = "default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; frame-ancestors 'none'"
# CORP same-origin: a site's files are not embeddable from other origins (no hot-linking of archive media).
_BASE_HEADERS = {"X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
                 "Cross-Origin-Resource-Policy": "same-origin", "Strict-Transport-Security": "max-age=31536000"}
_RANGE_RE = re.compile(r"^bytes=(\d{0,18})-(\d{0,18})$")
_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
PLAN_CACHE = 64
FAILED_PLAN_SECONDS = 30.0


class Target:
    """What a host names: a PUBLISHED site (`record` is its `website`, served at its pinned release) or a DRAFT
    (`record` is a site-mode `drive_link`, served at the live kuri of its folder until it expires or is revoked)."""
    __slots__ = ("book_uuid", "channel", "record", "kind")

    def __init__(self, book_uuid: str, channel: int, record: dict, kind: str = "published"):
        self.book_uuid, self.channel, self.record, self.kind = book_uuid, int(channel), record, kind


class HostMap:
    """label / custom domain → the `website` record that answers it, rebuilt from the served books at most
    every `refresh_seconds` (a new publish shows within the window); a book is re-read only when its root moved.

    FAIL CLOSED, PER RECORD AND PER BOOK (the #805 gate): a record whose slug is not a site name, whose path is
    not `website_path(slug)`, or that is malformed in any way is skipped (logged), never fatal to the others; a
    live domain that is the platform's own name (the apex, or anything under it) is not a claim; a name claimed
    by two records — in two books or in one — is served by neither; a book that fails to read keeps the claims
    it had, so a transient error never re-opens a disputed name."""

    def __init__(self, opener: Callable[[str, int], Any], books, *, apex: str, clock: Callable[[], float] = time.time,
                 refresh_seconds: float = 30.0):
        self.opener, self.books, self.apex = opener, list(books), apex
        self.clock, self.refresh = clock, refresh_seconds
        self._per_book: dict = {}            # (uuid, channel) → (root, [website records])
        self._map: dict = {}
        self._built = None
        self._lock = threading.Lock()

    def _drafts(self, book) -> list:
        """The book's site-mode drive links, each VALIDATED like a website record (the #807 gate): a label of the
        `d-` + 20 base32 form, a path already in normal form, the record at `link_path(jti)`. Anything else is
        skipped and logged — a hand-staged record cannot claim `www` or a published slug, or serve the root. A
        revoked or expired link is still a claim on its label (it serves nothing), so a label is never re-used
        while its record exists."""
        out = []
        for path, r in book.link_entries():
            if r.get("mode") != dl.SITE:
                continue
            try:
                ok = dl.is_site_label(r.get("site_label")) and dl.normalize_scope(r.get("path")) == r.get("path") \
                    and dl.link_path(r.get("jti")) == path
            except (ValueError, TypeError):
                ok = False
            if not ok:
                log.error("mnembyte-sites: skipping a malformed site link at %s", path)
                continue
            out.append(r)
        return out

    def _records(self, book) -> list:
        root = book.root()
        if not root:
            return []
        store = book.kl._proxy_store()
        out = []
        for path, _kuri in navigate.walk_subtree_leaves(store, root, "/" + st.SITES_FOLDER):
            if not path.endswith("/site.yobj"):
                continue
            rec = book.record(path, root=root)
            if not (isinstance(rec, dict) and rec.get("ytype") == st.WEBSITE_YTYPE):
                continue
            try:
                if st.website_path(rec.get("slug")) != path:
                    raise ValueError(f"a record for {rec.get('slug')!r} at {path}")
            except (ValueError, TypeError) as e:
                log.error("mnembyte-sites: skipping %s: %s", path, e)
                continue
            out.append(rec)
        return out

    def _names(self, rec: dict) -> list:
        names = [st.check_slug(rec.get("slug"))]          # validated here too: a record is data, whoever wrote it
        for d in rec.get("domains") or []:
            if not isinstance(d, dict) or d.get("status") != "live":
                continue
            try:
                names.append(st.check_domain(d.get("name"), platform=(self.apex,)))
            except (ValueError, TypeError) as e:
                log.error("mnembyte-sites: %s: domain refused: %s", rec.get("slug"), e)
        return names

    def rebuild(self) -> None:
        claims: dict = {}
        for key in self.books:
            try:
                book = self.opener(*key)
                root = book.root()
                have = self._per_book.get(key)
                if have is None or have[0] != root:
                    self._per_book[key] = (root, self._records(book), self._drafts(book))
            except Exception:  # noqa: BLE001 — keep this book's last claims; never re-open a disputed name
                log.exception("mnembyte-sites: could not read the sites of %s", key)
            entry = self._per_book.get(key) or (None, [], [])
            for rec in entry[1]:
                try:
                    names = self._names(rec)
                except Exception:  # noqa: BLE001 — one malformed record never takes the others down
                    log.exception("mnembyte-sites: skipping a malformed record in %s", key)
                    continue
                for n in dict.fromkeys(names):
                    claims.setdefault(n, []).append(Target(key[0], key[1], rec))
            for link in entry[2] if len(entry) > 2 else []:
                claims.setdefault(link["site_label"], []).append(Target(key[0], key[1], link, kind="draft"))
        new = {}
        for name, targets in claims.items():
            if len(targets) > 1:
                log.error("mnembyte-sites: %r is claimed by %d records — served by none", name, len(targets))
                continue
            new[name] = targets[0]
        self._map, self._built = new, self.clock()

    def lookup(self, name: str) -> Optional[Target]:
        with self._lock:
            if self._built is None or self.clock() - self._built >= self.refresh:
                self.rebuild()
            return self._map.get(name)


def _host_name(host: str, apex: str) -> Optional[str]:
    """`<label>.sites.<apex>` → label; any other well-formed host → itself (a custom domain); else None."""
    h = (host or "").strip().lower().rsplit(":", 1)[0].rstrip(".") if not (host or "").startswith("[") else ""
    if not h:
        return None
    suffix = f".sites.{apex}"
    if h.endswith(suffix):
        label = h[: -len(suffix)]
        return label if _LABEL_RE.match(label) else None
    try:
        return st.check_domain(h)
    except ValueError:
        return None


def _headers(extra: Optional[dict] = None, *, csp: str = SITE_CSP) -> dict:
    return {**_BASE_HEADERS, "Content-Security-Policy": csp, **(extra or {})}


def _not_found(text: str = "nothing here") -> Response:
    return Response(text, status_code=404, media_type="text/plain; charset=utf-8",
                    headers=_headers({"Cache-Control": "no-store"}, csp="default-src 'none'"))


def _clean(path: str) -> Optional[str]:
    """A request path as an applied path (`/a/b`), or None: no empty-inside, `.`, `..` or dot segment."""
    raw = "/" + path.strip("/")
    if raw == "/":
        return "/"
    segs = raw.strip("/").split("/")
    if any(s in ("", ".", "..") or s.startswith(".") or "\\" in s or any(ord(c) < 32 for c in s) for s in segs):
        return None
    return raw


def _children(entries: dict, folder: str) -> tuple:
    """(files [Entry], subfolders [name]) directly under `folder` of the applied view."""
    prefix = "/" if folder == "/" else folder.rstrip("/") + "/"
    files, subs = [], set()
    for p, e in entries.items():
        if not p.startswith(prefix):
            continue
        rest = p[len(prefix):]
        if "/" in rest:
            subs.add(rest.split("/", 1)[0])
        else:
            files.append(e)
    return sorted(files, key=lambda e: e.path), sorted(subs)


def _listing_html(title: str, folder: str, files: list, subs: list) -> str:
    rows = []
    base = "" if folder == "/" else folder.rstrip("/")
    for s in subs:
        rows.append(f'<li class="d"><a href="{_html.escape(quote(base + "/" + s + "/"))}">{_html.escape(s)}/</a></li>')
    for e in files:
        name = e.path.rsplit("/", 1)[-1]
        size = f" <span>{e.size:,} bytes</span>" if e.size else ""
        rows.append(f'<li><a href="{_html.escape(quote(e.path))}">{_html.escape(name)}</a>{size}</li>')
    return ("<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
            f"<title>{_html.escape(title)}</title><style>body{{font:16px/1.5 system-ui,sans-serif;margin:2rem auto;"
            "max-width:40rem;padding:0 1rem}li{list-style:none;padding:.2rem 0}li.d a{font-weight:600}"
            "span{color:#888;font-size:.85em}</style>"
            f"<h1>{_html.escape(title)}</h1><p>{_html.escape(folder)}</p><ul>{''.join(rows) or '<li>empty</li>'}</ul>")


def create_sites_app(*, opener: Callable[[str, int], Any], books, apex: str,
                     clock: Callable[[], float] = time.time, refresh_seconds: float = 30.0) -> FastAPI:
    apex = apex.strip().lower().strip(".")
    if not apex or "." not in apex:
        raise ValueError("the sites apex is a domain, e.g. example.org")
    hosts = HostMap(opener, books, apex=apex, clock=clock, refresh_seconds=refresh_seconds)
    plans: dict = {}
    plan_lock = threading.Lock()
    app = FastAPI(title="mnembyte-sites", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.hosts = hosts

    def view(book, kuri: str) -> dict:
        key = (book.book_uuid, kuri)
        with plan_lock:
            got = plans.get(key)
        if got is not None and (got[1] is None or got[1] > clock()):
            return got[0]
        arch, cid, k = book.kl._archiver(), book.channel, book.kl.key
        entries, skipped = applied.plan(book.kl._proxy_store(), kuri, lambda u, raw: arch.unseal(u, raw, cid, key=k),
                                        book_uuid=book.book_uuid, withhold=True)
        # a read that failed closed may succeed next time: kept only briefly (a permanently unreadable leaf
        # must not cost a whole re-plan per request either — the #805 gate, round 2)
        failed = any(why in (applied.SKIP_UNREADABLE, applied.SKIP_FOLDER_UNJUDGED) for why in skipped.values())
        with plan_lock:
            if len(plans) >= PLAN_CACHE:
                plans.pop(next(iter(plans)))
            plans[key] = (entries, clock() + FAILED_PLAN_SECONDS if failed else None)
        return entries

    def site_of(request: Request):
        name = _host_name(request.headers.get("host", ""), apex)
        target = hosts.lookup(name) if name else None
        if target is None:
            return None
        try:
            book = opener(target.book_uuid, target.channel)
        except (KeyError, ValueError, TypeError):
            return None
        if target.kind == "draft":
            try:
                dl.check_site(target.record, now=int(clock()))
                root = book.root()
                kuri = navigate.resolve(book.kl._proxy_store(), root, target.record["path"]) if root else None
            except Exception:  # noqa: BLE001 — expired, revoked, the folder gone: no draft here
                return None
        else:
            kuri = st.live_kuri(target.record)
        if not kuri:
            return None
        return target, book, kuri

    def content_kuri(book, e: applied.Entry) -> str:
        return applied.content_kuri(book.kl._proxy_store(), e, book_uuid=book.book_uuid)

    def private_if_draft(target, resp: Response) -> Response:
        """A draft is private: never kept in a shared cache past a revocation, never indexed."""
        if target.kind == "draft":
            resp.headers["Cache-Control"] = "private, no-store"
            resp.headers["X-Robots-Tag"] = "noindex, nofollow"
        return resp

    hash_cache: dict = {}                        # content kuri → the inline-script hashes of that HTML

    def serve_file(request: Request, book, e: applied.Entry, head: bool) -> Response:
        mime, inline = st.site_mime(e.path)
        ck = content_kuri(book, e)
        etag = f'"{ck.rsplit("/", 1)[-1][:32]}"'
        common = {"ETag": etag, "Cache-Control": "public, max-age=60, must-revalidate", "Accept-Ranges": "bytes"}
        if not inline:
            common["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(e.path.rsplit('/', 1)[-1], safe='')}"
        src = None
        csp = SITE_CSP
        if inline and mime.split(";")[0].strip() == "text/html":
            # computed on a 304 too: a 304's CSP REPLACES the cached one, and a bare `script-src 'self'` there
            # would break the page on its next revalidation
            hashes = hash_cache.get(ck)
            if hashes is None:
                src = book._blob_source(ck, mime, e.path.rsplit("/", 1)[-1])
                hashes = ((inline_script_hashes(b"".join(src.ranges(0, src.size))) or [])
                          if src.size <= MAX_HASHED_HTML else [])
                if len(hash_cache) >= _HASH_CACHE:
                    hash_cache.clear()
                hash_cache[ck] = hashes          # by content kuri: the bytes, and so the hashes, never change
            csp = site_csp(hashes)
        if request.headers.get("if-none-match") == etag:
            return Response(status_code=304, headers=_headers(common, csp=csp))
        src = src or book._blob_source(ck, mime, e.path.rsplit("/", 1)[-1])
        start, end, partial = 0, src.size, False
        rng = request.headers.get("range")
        if rng:
            m = _RANGE_RE.match(rng.strip())
            if m and m.group(1) and m.group(2) and int(m.group(1)) > int(m.group(2)):
                m = None                         # RFC 9110: an invalid range is ignored, the whole file is sent
            if m and (m.group(1) or m.group(2)):
                if m.group(1):
                    start = int(m.group(1))
                    end = min(src.size, int(m.group(2)) + 1) if m.group(2) else src.size
                else:
                    start = max(0, src.size - int(m.group(2)))
                if start >= src.size or start >= end:
                    return Response(status_code=416, headers=_headers({"Content-Range": f"bytes */{src.size}"},
                                                                      csp=csp))
                partial = True
        hdrs = _headers({**common, "Content-Length": str(end - start)}, csp=csp)
        if partial:
            hdrs["Content-Range"] = f"bytes {start}-{end - 1}/{src.size}"
        media = mime if inline else "application/octet-stream"
        if head:
            return Response(status_code=206 if partial else 200, headers=hdrs, media_type=media)
        return StreamingResponse(src.ranges(start, end), status_code=206 if partial else 200, media_type=media,
                                 headers=hdrs)

    def items(entries: dict, folder: str) -> dict:
        files, subs = _children(entries, folder)
        return {"path": folder,
                "folders": [{"name": s, "path": ("" if folder == "/" else folder) + "/" + s} for s in subs],
                "files": [{"name": e.path.rsplit("/", 1)[-1], "path": e.path, "size": e.size,
                           "type": st.site_mime(e.path)[0]} for e in files]}

    @app.get("/_mnem/health")                   # never /health: that path belongs to the sites
    def health():
        return {"ok": True, "service": "mnembyte-sites", "apex": apex}

    @app.get("/_mnem/list")
    def mnem_list(request: Request):
        got = site_of(request)
        if got is None:
            return _not_found()
        target, book, kuri = got
        folder = _clean(request.query_params.get("path") or "/")
        entries = view(book, kuri)
        if folder is None or (folder != "/" and not any(p.startswith(folder + "/") for p in entries)):
            return _not_found()
        return private_if_draft(target, JSONResponse(items(entries, folder),
                                                     headers=_headers({"Cache-Control": "public, max-age=60"})))

    @app.get("/_mnem/manifest")
    def mnem_manifest(request: Request):
        got = site_of(request)
        if got is None:
            return _not_found()
        target, book, kuri = got
        entries = view(book, kuri)
        return private_if_draft(target, JSONResponse({"files": [{"path": p, "size": e.size, "type": st.site_mime(p)[0]}
                                       for p, e in sorted(entries.items())]},
                            headers=_headers({"Cache-Control": "public, max-age=60"})))

    @app.api_route("/{path:path}", methods=["GET", "HEAD"])
    def serve(path: str, request: Request):
        got = site_of(request)
        if got is None:
            return _not_found("no site here")
        target, book, kuri = got
        p = _clean(path)
        if p is None or p == "/_mnem" or p.startswith("/_mnem/"):
            return _not_found()
        entries = view(book, kuri)
        head = request.method == "HEAD"
        if p in entries:
            return private_if_draft(target, serve_file(request, book, entries[p], head))
        is_folder = p == "/" or any(q.startswith(p + "/") for q in entries)
        if not is_folder:
            return _not_found()
        if p != "/" and not request.url.path.endswith("/"):
            return RedirectResponse(quote(p) + "/", status_code=308, headers=_headers())
        index = ("" if p == "/" else p) + "/index.html"
        if index in entries:
            return private_if_draft(target, serve_file(request, book, entries[index], head))
        files, subs = _children(entries, p)
        title = str(target.record.get("title") or target.record.get("slug") or "a draft")
        return private_if_draft(target, HTMLResponse(_listing_html(title, p, files, subs),
                            headers=_headers({"Cache-Control": "public, max-age=60"}, csp=LISTING_CSP)))

    return app
