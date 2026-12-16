#!/usr/bin/env python3
"""Capture every web page a blog cites, into the blog's own folder, so the archive keeps what the
post pointed at — not only the link.

    python capture_refs.py <blog-folder>/draft.md              # every http(s) URL in the draft
    python capture_refs.py <blog-folder>/draft.md --only 3     # just the 3rd URL (re-try one)
    python capture_refs.py <blog-folder>/draft.md --refresh    # re-capture URLs already captured
    python capture_refs.py <blog-folder>/draft.md --dry-run    # list what would be captured

For each URL it writes `<blog-folder>/references/<nn>-<host>-<slug>/`:

    page.html     the HTML as served (a page)            ┐
    page.png      a full-page screenshot after it settles │ a web page
    page.pdf      the print rendering                    ┘
    content.<ext> the bytes as served (audio, an image, a PDF — anything that is not a page)
    source.json   {url, final_url, title, content_type, captured_at, artefacts, failed}

RE-RUNS ARE SAFE ACROSS DRAFT VERSIONS. A URL already captured cleanly keeps its folder and is
skipped (`--refresh` re-captures it in the same folder); a new URL gets the next free `<nn>`. So the
folder of a citation never moves, and the draft's `rel:references` edges to it stay valid.

Nothing is filed here. The folder is then saved into the book with the Reading Room's
`save-folder` flow, together with the draft, in one reviewed commit (see SKILL.md).

A failure is recorded in `source.json`, never fatal: one page whose PDF will not render still keeps
its HTML and screenshot, and one dead link does not stop the rest. EVERY request — the first fetch,
each redirect, and every request the browser makes while rendering — must go to a public address
(`ipaddress.is_global`); anything else is refused. A browser REDIRECT hop is not routable, so a hop to a
non-public address is detected and the whole render discarded (the hop's GET has gone out; nothing it
returned is kept). That keeps a hostile page from steering the
capture at the Reading Room on localhost, a LAN, or a tailnet, and filing what it returns into the
shared book.

DNS IS RESOLVED ONCE PER CONNECTION AND THE CONNECTION GOES TO THAT CHECKED ADDRESS (no cache, no second
lookup), so a name that answers public and then 127.0.0.1 (DNS rebinding) cannot slip past the check. The
browser never resolves anything itself: it is launched with every name mapped to NOTFOUND, and every request
it makes is fetched by the same pinned client and handed back to it (`route.fulfill`); a redirect is handed
back as a redirect, so each hop comes back through the check. No proxy from the environment is used (a proxy
would resolve the name itself). Each fetch has an overall deadline as well as a per-read timeout, and a body
streams to disk and is cut off at 50 MB. `capture(url, out, allow=…)` takes an optional `allow(url) -> reason`
that is asked before every redirect hop and every page navigation is fetched (the security archive's
robots.txt check uses it).

Needs `playwright` with a Chromium installed (`python -m playwright install chromium`). The Reading
Room's venv has it. Without it, pages keep their HTML only, and `source.json` says so.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import http.client
import glob
import ipaddress
import json
import mimetypes
import os
import re
import shutil
import socket
import ssl
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

URL_RE = re.compile(r"https?://[^\s<>\]\"'`]+")
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) " \
     "Chrome/126.0 Safari/537.36 mnem-blog-capture"
TIMEOUT = 30                      # one read or connect
DEADLINE = 120                    # one whole fetch, start to last byte
MAX_BYTES = 50 * 1024 * 1024      # a body, streamed to disk
SUB_MAX_BYTES = 20 * 1024 * 1024  # one resource the browser asks for
SUB_DEADLINE = 60                 # one such resource, start to last byte
RENDER_DEADLINE = 180             # the whole render
PINNED_DNS = True                 # callers that need this guarantee check for it


def urls_in(text: str) -> list[str]:
    """Every distinct http(s) URL, in order. Markdown wrappers and sentence punctuation are trimmed;
    a `)` is kept only while the URL still has an unmatched `(` (`…/Mercury_(planet)` survives,
    `[x](https://a.b/c)` loses its closing paren)."""
    seen, out = set(), []
    for u in URL_RE.findall(text):
        while True:
            before = u
            u = u.rstrip(".,;:*_>!?")
            if u.endswith(")") and u.count(")") > u.count("("):
                u = u[:-1]
            if u == before:
                break
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out


_V4_IN_V6 = (ipaddress.ip_network("64:ff9b::/96"), ipaddress.ip_network("64:ff9b:1::/48"))


def embedded_v4(ip) -> list:
    """Every IPv4 address an IPv6 address carries inside it (mapped, compatible, NAT64, 6to4, Teredo), since
    a gateway turns it into a connection to that IPv4 host."""
    if ip.version != 6:
        return []
    out = []
    if ip.ipv4_mapped:
        out.append(ip.ipv4_mapped)
    n = int(ip)
    if n >> 32 == 0 and n > 1:                                   # ::a.b.c.d (IPv4-compatible)
        out.append(ipaddress.IPv4Address(n & 0xFFFFFFFF))
    if ip in _V4_IN_V6[0]:                                       # NAT64 well-known prefix: the low 32 bits
        out.append(ipaddress.IPv4Address(n & 0xFFFFFFFF))
    if ip.sixtofour:                                             # 2002:AABB:CCDD::/48
        out.append(ip.sixtofour)
    if ip in ipaddress.ip_network("2001::/32"):                  # Teredo: server and (obfuscated) client
        t = ip.teredo
        if t:
            out.extend(t)
        out.append(ipaddress.IPv4Address((n & 0xFFFFFFFF) ^ 0xFFFFFFFF))
    return out


def is_public(ip) -> bool:
    """True only for an address that is global itself and carries no non-global IPv4 inside it. NAT64, 6to4 and
    Teredo ranges that are not just a wrapper for a public IPv4 are refused outright."""
    if not ip.is_global:
        return False
    if ip.version == 6:
        if ip in ipaddress.ip_network("2001::/32") or ip in ipaddress.ip_network("64:ff9b:1::/48"):
            return False                                         # Teredo and local-use NAT64: never a public host
        return all(v.is_global for v in embedded_v4(ip))
    return True


def resolve_public(host: str) -> tuple[str, str]:
    """(address, '') for the ONE address a connection to `host` will use, or ('', why not). Resolved now, never
    cached: every address the name answers must be public, and the caller connects to the address returned."""
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError as e:
        return "", f"{host} does not resolve: {e}"
    if not infos:
        return "", f"{host} does not resolve"
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if not is_public(ip):     # private, loopback, link-local, CGNAT/tailnet, reserved, multicast
            return "", f"{host} resolves to a non-public address ({ip})"
    return infos[0][4][0].split("%")[0], ""


def _host_refusal(host: str) -> str:
    return resolve_public(host)[1]


def refuse_private(url: str) -> str:
    """'' when `url` is http(s) and its host resolves only to public addresses, else why not. A pre-check only:
    the connection itself resolves again and connects to what IT checked (`_Pinned*Connection`)."""
    p = urllib.parse.urlsplit(url)
    if p.scheme not in ("http", "https"):
        return f"scheme {p.scheme!r} refused"
    if not p.hostname:
        return "no host"
    return _host_refusal(p.hostname.lower())


class Refused(urllib.error.URLError):
    """A request or redirect to a non-public address — never rendered, never kept."""


def _pinned_socket(host: str, port: int, timeout):
    ip, why = resolve_public(host)
    if why:
        raise Refused(why)
    return socket.create_connection((ip, port), timeout)


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def connect(self):
        self.sock = _pinned_socket(self.host, self.port, self.timeout)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def connect(self):
        sock = _pinned_socket(self.host, self.port, self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)   # the cert is checked for the NAME


class _PinnedHTTP(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_PinnedHTTPConnection, req)


class _PinnedHTTPS(urllib.request.HTTPSHandler):
    def __init__(self):
        super().__init__(context=ssl.create_default_context())

    def https_open(self, req):
        return self.do_open(_PinnedHTTPSConnection, req, context=self._context)


class _PublicOnlyRedirects(urllib.request.HTTPRedirectHandler):
    """Each hop: http(s) only, and `allow` (when the request carries one) is asked BEFORE the hop is fetched. The
    address check itself happens when the hop connects (pinned)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        why = refuse_private(newurl) if urllib.parse.urlsplit(newurl).scheme not in ("http", "https") else ""
        allow = getattr(req, "mnem_allow", None)
        why = why or (allow(newurl) if allow else "")
        if why:
            raise Refused(f"redirect to {newurl} refused: {why}")
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None:
            new.mnem_allow = allow
        return new


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None                               # the browser follows it, and the hop comes back through route


def _opener(follow: bool):
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _PinnedHTTP(), _PinnedHTTPS(),
                                       _PublicOnlyRedirects() if follow else _NoRedirects())


_OPENER = _opener(True)
_BROWSER_OPENER = _opener(False)


def slug(url: str) -> str:
    """ASCII, no leading/trailing punctuation — the same name the room will store, so an edge's
    `target_path` copied from the local folder resolves in the book."""
    p = urllib.parse.urlsplit(url)
    raw = f"{(p.hostname or 'x').removeprefix('www.')}-{urllib.parse.unquote(p.path)}"
    ascii_ = unicodedata.normalize("NFKD", raw).encode("ascii", "ignore").decode().lower()
    s = re.sub(r"[^a-z0-9.]+", "-", ascii_)
    return re.sub(r"-+", "-", s[:60]).strip(".-_") or "link"


class TooSlow(Exception):
    pass


def fetch_to(url: str, dest: str, *, allow=None, max_bytes: int = MAX_BYTES, deadline: float = DEADLINE):
    """Stream `url` to the file `dest`: (content type, final url, truncated). Every hop is pinned and checked, and
    `allow` is asked before each redirect is followed. Over `max_bytes` → truncated (the file is removed). Past
    `deadline` seconds in all → TooSlow (the file is removed)."""
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    req.mnem_allow = allow
    end = time.monotonic() + deadline
    n = 0
    try:
        with _OPENER.open(req, timeout=TIMEOUT) as r, open(dest, "wb") as f:
            ctype, final = r.headers.get("Content-Type", ""), r.geturl()
            while True:
                if time.monotonic() > end:
                    raise TooSlow(f"slower than {deadline:.0f} s in all")
                c = r.read(1 << 16)
                if not c:
                    return ctype, final, False
                n += len(c)
                if n > max_bytes:
                    break
                f.write(c)
    except BaseException:
        _unlink(dest)
        raise
    _unlink(dest)
    return ctype, final, True


def _unlink(path: str) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def browser_fetch(url: str, method: str = "GET", headers: dict | None = None, body: bytes | None = None,
                  max_bytes: int = SUB_MAX_BYTES, deadline: float = SUB_DEADLINE) -> tuple[int, dict, bytes]:
    """One request the browser made, fetched by the pinned client WITHOUT following redirects: (status, headers,
    body). A redirect comes back as itself, so the browser asks for the next hop and it is checked again."""
    h = {k: v for k, v in (headers or {}).items() if k.lower() not in ("host", "content-length", "connection")}
    h["User-Agent"] = UA
    req = urllib.request.Request(url, data=body if method not in ("GET", "HEAD") else None, headers=h, method=method)
    try:
        r = _BROWSER_OPENER.open(req, timeout=TIMEOUT)
    except urllib.error.HTTPError as e:            # 3xx (not followed), 4xx, 5xx: handed back as they are
        r = e
    with r:
        end = time.monotonic() + deadline            # the whole body, not just each read
        chunks, got = [], 0
        while True:
            chunk = r.read(65536)
            if not chunk:
                break
            got += len(chunk)
            if got > max_bytes:
                raise Refused(f"{url}: larger than {max_bytes // (1024 * 1024)} MB")
            if time.monotonic() > end:
                raise TooSlow(f"{url}: slower than {deadline:.0f} s in all")
            chunks.append(chunk)
        data = b"".join(chunks)
        hdrs = {k: v for k, v in r.headers.items() if k.lower() not in ("content-encoding", "transfer-encoding",
                                                                        "content-length", "connection")}
        return r.status if hasattr(r, "status") else r.code, hdrs, data


def route_handler(refused: list, allow=None, fetch=browser_fetch):
    """The browser's ONE way out: every http(s) request is fetched here (pinned, checked) and fulfilled; anything
    else is aborted. A navigation (the page itself, a frame, a redirect hop) is first put to `allow`."""
    def handle(route):
        rq = route.request
        u = rq.url
        if not u.startswith(("http://", "https://")):
            if u.startswith(("data:", "blob:", "about:")):
                return route.continue_()            # no network: inline or in-memory
            refused.append(u)
            return route.abort()
        why = refuse_private(u)
        if not why and allow is not None and rq.is_navigation_request():
            why = allow(u)
        if why:
            refused.append(u)
            return route.abort()
        try:
            status, hdrs, data = fetch(u, rq.method, dict(rq.headers), rq.post_data_buffer)
        except Exception:                          # refused, too large, unreachable: the page does without it
            refused.append(u)
            return route.abort()
        return route.fulfill(status=status, headers=hdrs, body=data)
    return handle


# no WebRTC objects in the page at all (the flags above are the second wall)
_NO_RTC = """for (const n of ['RTCPeerConnection','webkitRTCPeerConnection','RTCDataChannel'])
  { try { Object.defineProperty(window, n, {value: undefined, configurable: false}); } catch (e) {} }"""


def _close_websockets(ctx, refused: list) -> None:
    """Every WebSocket the page opens is closed before it connects (routing does not see them)."""
    def ws(route):
        refused.append(route.url)
        route.close()
    try:
        ctx.route_web_socket("**/*", ws)
    except AttributeError:                         # an older Playwright: the host-resolver rule still stops it
        pass


def render(url: str, out: str, rec: dict, allow=None) -> None:
    """Screenshot + PDF + the settled title, through headless Chromium. Every request the page makes
    goes through the same public-only check as the first fetch, fetched by the pinned client; a redirect is
    handed back to the browser as a redirect, so every hop is routed and checked again (the `leaked` watch is a
    second net). Service workers are blocked, WebSockets are closed, and WebRTC is held to proxied UDP, since
    none of those go through routing."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        rec["failed"]["png"] = rec["failed"]["pdf"] = "playwright is not installed"
        return
    refused: list[str] = []
    guard = route_handler(refused, allow)

    with sync_playwright() as pw:
        # every name resolves to nothing inside the browser: a request it would make itself (a socket, a
        # prefetch, its own DNS) fails; only what route_handler fetched and fulfilled reaches the page
        b = pw.chromium.launch(args=[
            "--host-resolver-rules=MAP * ~NOTFOUND",
            "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
            "--webrtc-ip-handling-policy=disable_non_proxied_udp",
            "--disable-features=WebRtcHideLocalIpsWithMdns",
        ])
        try:
            ctx = b.new_context(user_agent=UA, viewport={"width": 1280, "height": 900},
                                service_workers="block")
            page = ctx.new_page()
            leaked: list[str] = []
            page.on("request", lambda r: leaked.append(r.url)
                    if r.redirected_from and r.url.startswith(("http://", "https://"))
                    and refuse_private(r.url) else None)
            page.route("**/*", guard)
            _close_websockets(ctx, refused)
            ctx.add_init_script(_NO_RTC)
            page.set_default_timeout(RENDER_DEADLINE * 1000)
            page.goto(url, wait_until="load", timeout=TIMEOUT * 2 * 1000)
            try:                                 # news sites never go idle (ads, beacons): best effort
                page.wait_for_load_state("networkidle", timeout=15000)
            except Exception:
                pass
            page.wait_for_timeout(2500)          # single-page apps (kuriscan) fill in after idle
            if leaked:                           # a redirect hop reached a non-public host
                rec["failed"]["render"] = f"redirected to a non-public address: {leaked[0]}"
                rec["refused_requests"] = sorted(set(refused + leaked))[:50]
                return
            rec["title"] = page.title() or rec.get("title", "")
            for kind, fn in (("png", lambda p: page.screenshot(path=p, full_page=True)),
                             ("pdf", lambda p: page.pdf(path=p, print_background=True))):
                try:
                    fn(os.path.join(out, f"page.{kind}"))
                    rec["artefacts"].append(f"page.{kind}")
                except Exception as e:  # one artefact failing keeps the others
                    rec["failed"][kind] = str(e).splitlines()[0][:200]
        finally:
            b.close()
    if refused:
        rec["refused_requests"] = sorted(set(refused))[:50]


def capture(url: str, out: str, allow=None) -> dict:
    rec = {"url": url, "final_url": url, "title": "", "content_type": "",
           "captured_at": _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
           "artefacts": [], "failed": {}}
    final_out, out = out, out + ".tmp"           # build aside; swap in only if it beats what is there
    shutil.rmtree(out, ignore_errors=True)
    os.makedirs(out)
    why = refuse_private(url)
    if why:
        rec["failed"]["all"] = why
    else:
        refused, truncated = False, False
        part = os.path.join(out, ".raw.part")
        ctype = ""
        why = allow(url) if allow else ""
        if why:
            refused = True
            rec["failed"]["all"] = why
        else:
            try:
                ctype, final, truncated = fetch_to(url, part, allow=allow)
                rec["content_type"], rec["final_url"] = ctype, final
                if truncated:
                    rec["failed"]["raw"] = f"larger than {MAX_BYTES // (1024 * 1024)} MB, not kept"
            except Refused as e:
                refused = True
                rec["failed"]["raw"] = str(e.reason)[:200]
            except Exception as e:                   # a 403/404/timeout to urllib: the browser may still get it
                rec["failed"]["raw"] = str(e)[:200]
        base = ctype.split(";")[0].strip()
        is_page = (not ctype) or base in ("text/html", "application/xhtml+xml")
        if os.path.exists(part) and os.path.getsize(part) and is_page:
            os.rename(part, os.path.join(out, "page.html"))
            rec["artefacts"].append("page.html")
            with open(os.path.join(out, "page.html"), "rb") as f:
                head = f.read(1 << 20)
            m = re.search(rb"<title[^>]*>(.*?)</title>", head, re.S | re.I)
            if m:
                rec["title"] = re.sub(r"\s+", " ", m.group(1).decode("utf-8", "replace")).strip()
        elif os.path.exists(part) and os.path.getsize(part):
            ext = {"audio/webm": ".webm", "video/webm": ".webm"}.get(base) \
                or mimetypes.guess_extension(base) or ".bin"
            os.rename(part, os.path.join(out, f"content{ext}"))
            rec["artefacts"].append(f"content{ext}")
        _unlink(part)
        if is_page and not refused and not truncated:
            try:
                render(rec["final_url"], out, rec, allow)
            except Exception as e:
                rec["failed"]["render"] = str(e).splitlines()[0][:200]
    with open(os.path.join(out, "source.json"), "w") as f:
        json.dump(rec, f, indent=1)
    if rec["artefacts"] or not glob.glob(os.path.join(final_out, "source.json")):
        shutil.rmtree(final_out, ignore_errors=True)
        os.rename(out, final_out)
    else:                                        # nothing captured this time: keep the earlier capture
        shutil.rmtree(out, ignore_errors=True)
        rec["kept_previous"] = True
    return rec


def existing(refs: str) -> dict:
    """url → (folder, its last source.json) for every capture already on disk."""
    out = {}
    for sj in glob.glob(os.path.join(refs, "*", "source.json")):
        try:
            with open(sj) as f:
                rec = json.load(f)
            out[rec["url"]] = (os.path.dirname(sj), rec)
        except (OSError, ValueError, KeyError):
            continue
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("draft", help="the blog's markdown file; references/ is written beside it")
    ap.add_argument("--only", type=int, help="capture just the Nth URL of the draft (1-based)")
    ap.add_argument("--refresh", action="store_true", help="re-capture URLs already captured cleanly")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    folder = os.path.dirname(os.path.abspath(a.draft))
    refs = os.path.join(folder, "references")
    with open(a.draft, encoding="utf-8") as f:
        urls = urls_in(f.read())
    if a.only is not None and not 1 <= a.only <= len(urls):
        ap.error(f"--only must be between 1 and {len(urls)}")
    have = existing(refs)
    nums = [int(m.group(1)) for d in glob.glob(os.path.join(refs, "*"))
            if (m := re.match(r"(\d+)-", os.path.basename(d)))]
    next_n = max(nums, default=0) + 1
    bad = 0
    for i, u in enumerate(urls, 1):
        if a.only is not None and i != a.only:
            continue
        if u in have:
            out, prev = have[u]
            clean = prev.get("artefacts") and not prev.get("failed")
            if clean and not a.refresh and a.only is None:
                print(f"{i:>3}  kept     {u}\n          {os.path.relpath(out, folder)}/")
                continue
        else:
            out = os.path.join(refs, f"{next_n:02d}-{slug(u)}")
            next_n += 1
        if a.dry_run:
            print(f"{i:>3}  {u}\n     → {os.path.relpath(out, folder)}/")
            continue
        rec = capture(u, out)
        state = "ok" if rec["artefacts"] and not rec["failed"] else ("partial" if rec["artefacts"] else "FAILED")
        bad += state == "FAILED"
        print(f"{i:>3}  {state:7}  {u}\n          {', '.join(rec['artefacts']) or '-'}"
              + (f"   failed: {rec['failed']}" if rec["failed"] else ""))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
