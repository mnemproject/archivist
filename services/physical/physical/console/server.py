"""The chain console's local HTTP server: loopback only, same-origin only.

`gate()` runs before every route, in this order (the Reading Room / OAR / residents order):

1. **Host allowlist** (the DNS-rebinding guard). A page on any site can point a name it controls at
   127.0.0.1 and drive a local server with same-origin privileges; any Host that is not this machine's
   loopback name on the bound port gets 421.
2. For a writer (anything but GET/HEAD): **`Sec-Fetch-Site` first**, and it must be `same-origin` or
   `none`. Page script can't forge it. Asking `Origin` first locked every real browser out of OAR's
   sign-in, because a navigation POST may carry `Origin: null`.
3. Without `Sec-Fetch-Site`, an `Origin` (or `Referer`) naming an allowed host; `null` is refused.
4. No signal of any kind: refused (fail closed).

Then every form carries a per-process CSRF token. There are no CORS headers, and static files come from
an allowlist, never a directory.

F2.1 adds mnempass sign-in (`signin.py`) and confirmation sheets with an act log (`acts.py`): a POST that
would change something PREPARES an act and redirects to its sheet; only Confirm on the sheet runs it.

The minimal Archivist UI (2026-12-07): Overview (`/`), Services (`/services`: start/stop, keep healthy, the
network door, delete data, logs), the chain pages (`/chains`, `/chains/<genesis>`, `/watching`, `/nodes`,
`/backups`) with their watch/forget/node-join acts, wallet sign-in and the act sheets, and the read-only
`/api/snapshot` and `/api/pending`. The custodian's pages (Members, Requests, Books, People, Secrets) and the
toolbox signing acts (`/acts/tool/*`) moved to the custodian console (mnem cloud, installed remotely or
locally); their old routes answer 410.

The Sudo tab (decision 11, SU2; `sudo.py`): `/sudo` lists each local archive's setup steps and sudo acts, and
`/sudo/<dep>/<id>` is an act's sheet. A browser wallet signs one act through `/acts/sudo/<dep>/<id>/prepare` →
`signPayload` → `/acts/sudo/<dep>/<id>/submit` (the console claims the act and checks the signature before it submits);
`arann sudo sign` is the words' way, in the person's terminal. Refusing goes through an ordinary act sheet.
"""
from __future__ import annotations

import hmac
import json
import os
import secrets
import re
import socket
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Optional
from urllib.parse import parse_qs, unquote, urlsplit

from . import acts as actsmod
from . import checklist as clmod
from . import front, ideas, locallink, model, pages, signin
from . import services as svcmod
from . import sources as src
from . import sudo as sudomod

#: the console's own name over mDNS (L0). NEVER served as the console: mDNS has no authentication, so a device
#: on the same network can answer for it and rebind it (a page it serves would then drive the console with
#: same-origin privileges). A GET under this name is REDIRECTED to http://127.0.0.1:<port>; anything else is
#: refused. So `archivist.local:8000` is easy to type, and the console itself only ever runs on 127.0.0.1.
ARCHIVIST_HOST = "archivist.local"
#: the archives' local intakes over mDNS (L0): `http://intake.local:<port>/join/<archive>` is passed to that
#: archive's own intake. Never a console page: a request under this name is answered by `intake_proxy` only.
INTAKE_HOST = "intake.local"
LOOPBACK_NAMES = ("127.0.0.1", "localhost", "::1")
#: the intake routes a joiner (or their Reading Room) uses, and nothing else: never /invites, /pending,
#: /respond or /restores (the custodian's, bearer-gated, reached on the intake's own port by the console)
_INTAKE_PUBLIC = (
    ("GET", re.compile(r"^/info/(?P<dep>[a-z][a-z0-9-]{0,62})$")),
    ("GET", re.compile(r"^/join/(?P<dep>[a-z][a-z0-9-]{0,62})(/skill\.md|/[A-Za-z0-9-]{1,64})?$")),
    ("POST", re.compile(r"^/join/(?P<dep>[a-z][a-z0-9-]{0,62})$")),
    ("POST", re.compile(r"^/restore/(?P<dep>[a-z][a-z0-9-]{0,62})$")),
    ("GET", re.compile(r"^/restore/(?P<dep>[a-z][a-z0-9-]{0,62})/[A-Za-z0-9-]{1,64}$")),
)
MAX_INTAKE_BODY = 256 * 1024
INTAKE_TIMEOUT = 30.0
#: the intake's own response headers passed back (its page carries its own policy)
_INTAKE_HEADERS = ("Content-Type", "Cache-Control", "Content-Security-Policy", "X-Content-Type-Options")


def intake_route(method: str, path: str) -> Optional[str]:
    """The archive a request under `intake.local` is for, when it is one of the intake's public routes."""
    m = "GET" if method == "HEAD" else method
    if m == "GET" and path == "/":
        return ""                       # discovery: every archive's intake on this machine (merged)
    for verb, rx in _INTAKE_PUBLIC:
        hit = rx.match(path)
        if verb == m and hit:
            return hit.group("dep")
    return None


def is_intake_request(headers, *, port: int) -> bool:
    host, hport = _split_host(headers.get("Host", ""))
    return host == INTAKE_HOST and (hport if hport is not None else 80) == port


def is_archivist_name(headers, *, port: int) -> bool:
    host, hport = _split_host(headers.get("Host", ""))
    return host == ARCHIVIST_HOST and (hport if hport is not None else 80) == port
_STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")
STATIC = {"console.css": "text/css; charset=utf-8", "console.js": "text/javascript; charset=utf-8",
          "theme.js": "text/javascript; charset=utf-8", "front.js": "text/javascript; charset=utf-8",
          "favicon.svg": "image/svg+xml", "mnem.svg": "image/svg+xml"}
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "Cache-Control": "no-store",
    "X-Frame-Options": "DENY",
}
#: for a page that shows a secret once: nothing may keep it (the default already says no-store; this says it all)
NO_CACHE = {"Cache-Control": "no-store, no-cache, max-age=0", "Pragma": "no-cache", "Expires": "0",
            "Referrer-Policy": "no-referrer"}
MAX_BODY = 16 * 1024


def _split_host(value: str) -> tuple[str, Optional[int]]:
    """'127.0.0.1:8000' → ('127.0.0.1', 8000); '[::1]:8000' → ('::1', 8000). Malformed → ('', None)."""
    value = (value or "").strip().lower()
    if not value:
        return "", None
    try:
        parts = urlsplit("//" + value)
        return parts.hostname or "", parts.port
    except ValueError:
        return "", None


def _cross_site(headers) -> bool:
    sfs = headers.get("Sec-Fetch-Site")
    return sfs is not None and sfs.strip().lower() not in ("same-origin", "none")


def _page_load(headers) -> bool:
    return (headers.get("Sec-Fetch-Mode") or "").strip().lower() == "navigate" and \
        (headers.get("Sec-Fetch-Dest") or "").strip().lower() == "document"


def gate(method: str, headers, *, port: int, path: str = "") -> Optional[tuple[int, str]]:
    """None if the request may proceed, else (status, reason)."""
    host, hport = _split_host(headers.get("Host", ""))
    # a Host with no port means the scheme's default (80): only right for a console bound to 80
    if host not in LOOPBACK_NAMES or (hport if hport is not None else 80) != port:
        return 421, "unrecognised Host"
    if method in ("GET", "HEAD"):
        # reads cost arann and toolbox runs: a page on another site (which a browser marks with Sec-Fetch-Site) must
        # not be able to set them off, even though it could never read the answer. A link the person follows is fine.
        if _cross_site(headers) and (path.startswith("/api/") or not _page_load(headers)):
            return 403, "cross-site request refused"
        return None
    sfs = headers.get("Sec-Fetch-Site")
    if sfs is not None:
        if sfs.strip().lower() not in ("same-origin", "none"):
            return 403, "cross-site request refused"
        return None
    origin = headers.get("Origin") or headers.get("Referer") or ""
    if origin:
        try:
            parts = urlsplit(origin)
            ohost, scheme = (parts.hostname or ""), parts.scheme
            oport = parts.port if parts.port is not None else {"http": 80, "https": 443}.get(scheme)
        except ValueError:
            ohost, oport = "", None
        if ohost not in LOOPBACK_NAMES or oport != port:
            return 403, "cross-origin request refused"
        return None
    return 403, "writers require a same-origin signal (Sec-Fetch-Site, Origin or Referer)"


_UNSET = object()


#: The session cookie's Path. Cookies ignore the port, so a cookie for 127.0.0.1 reaches EVERY local server
#: the browser visits (the Reading Room, a dev server, a container's published port). Scoped to this path, it
#: is sent only on requests under /acts/ (sheets, confirm, sign-out, whoami), not on another app's pages.
SESSION_PATH = "/acts/"
#: a same-console return path: no second slash or backslash after the first, no control or odd characters
_BACK = re.compile(r"^/(?![/\\])[A-Za-z0-9/._~%-]*(\?dep=[a-z][a-z0-9-]{0,62})?$")

#: the custodian's pages (members, requests, books, people, secrets) and the toolbox signing acts moved to the
#: custodian console (mnem cloud, installed remotely or locally) on 2026-12-07; their old paths answer 410
_CUSTODIAN_PREFIXES = ("/members", "/requests", "/books", "/people", "/secrets", "/acts/tool")
GONE = b"Custodian work happens in the custodian console."


def _custodian_route(path: str) -> bool:
    return any(path == p or path.startswith(p + "/") for p in _CUSTODIAN_PREFIXES)


def _block_hash(url: str, height: int) -> str:
    """The hash of block `height` from a node, over the safe JSON-RPC method chain_getBlockHash."""
    from . import rpc
    s = rpc.open_session(url)
    try:
        h = s.call("chain_getBlockHash", [int(height)])
    finally:
        close = getattr(s, "close", None)
        if close:
            close()
    return h if isinstance(h, str) else ""


def parse_cookies(header: Optional[str]) -> dict:
    """name → value, tolerant: one malformed cookie from another app on 127.0.0.1 (a JSON value, a space)
    must not hide this console's own. SimpleCookie drops everything after the first cookie it can't parse."""
    out: dict = {}
    for part in (header or "").split(";"):
        name, eq, value = part.strip().partition("=")
        if eq and name and name not in out:
            out[name] = value.strip()
    return out


class Console:
    """The app: state shared by every request (paths, prober cache, CSRF token, sign-in, pending acts)."""

    def __init__(self, paths: src.Paths, *, port: int, prober: Optional[model.Prober] = None,
                 units: Optional[Callable[[], dict]] = None, nodes_ps: Callable[[], list] = src.local_nodes,
                 clock: Callable[[], float] = model._now, verifier=_UNSET,
                 arann: Optional[svcmod.Arann] = None, repo_root: Optional[str] = None):
        self.paths, self.port, self.clock = paths, port, clock
        self.prober = prober or model.Prober()
        self.units, self.nodes_ps = units, nodes_ps
        self.csrf = secrets.token_urlsafe(32)
        self._units_cache: tuple[float, dict] = (0.0, {})
        self.signin = signin.SignIn(machine=socket.gethostname().split(".")[0],
                                    origin=lambda: f"http://127.0.0.1:{self.port}",
                                    verifier=signin.substrate_verifier() if verifier is _UNSET else verifier,
                                    clock=clock)
        self.acts = actsmod.Acts(os.path.join(paths.archivist, "console", "acts.jsonl"), clock=clock)
        self._tls = threading.local()
        self._reveals: list[str] = []
        self._notice_lock = threading.Lock()
        self._notices: dict[str, str] = {}        # what a page says after an act, by an id the address carries
        self.code, self.by_ui = "", False         # set by claim_port()
        self.block_hash = _block_hash      # (url, height) -> hash; a test passes its own
        self.arann = arann or svcmod.Arann(svcmod.arann_bin(repo_root=repo_root),
                                           home=paths.arann)    # the same home identities are read from
        self.console_dir = os.path.join(paths.archivist, "console")
        self.alive_key: Optional[str] = None      # set by claim_port(): proves to `arann ui` whose page this is

    @property
    def cookie_name(self) -> str:
        # cookies are not scoped by port, so the name is: two consoles (or the room) never share one
        return f"mnem_console_{self.port}"

    def who(self, cookies: Optional[dict], *, touch: bool = True) -> Optional[str]:
        return self.signin.who((cookies or {}).get(self.cookie_name), touch=touch)

    def local(self, cookies: Optional[dict], *, touch: bool = True) -> bool:
        """Did a one-time local link open this browser's session? Never an identity: `who` stays None for it."""
        return self.signin.local((cookies or {}).get(self.cookie_name), touch=touch)

    @property
    def ui_command(self) -> str:
        """What opens THIS page signed in, for a person to copy."""
        return "arann ui" if self.port == 8000 else f"arann ui --port {self.port}"

    def claim_port(self, *, by_ui: bool = False) -> None:
        """After the port is bound: leave the key `arann ui` checks before it opens a link here. `by_ui`: it was started
        by `arann ui`, which may then start it again after an update."""
        self.code, self.by_ui = locallink.code_version(), by_ui
        self.alive_key = locallink.write_key(self.console_dir, self.port)

    def _cookie(self, value: str, *, clear: bool = False) -> str:
        tail = "; Max-Age=0" if clear else ""
        return f"{self.cookie_name}={value}; Path={SESSION_PATH}; HttpOnly; SameSite=Strict{tail}"

    def identities(self) -> list[dict]:
        rd = src.Reader(self.paths)
        return [i for i in src.identities_here(rd) if not i["retired"]]

    def _units(self) -> dict:
        """launchctl costs 1 + N subprocesses; read it at most every 15 s, not on every page view."""
        if not self.units:
            return {}
        at, val = self._units_cache
        if time.monotonic() - at >= 15:
            val = self.units() or {}
            self._units_cache = (time.monotonic(), val)
        return val

    def intake_port(self, dep: str) -> Optional[int]:
        """The loopback port of an archive's own intake, from arann's record of it (`arann status --json`):
        only for a deployment arann keeps on this machine, and only when it runs an `intake` service."""
        if dep not in svcmod.local_deployments(self.arann.home):
            return None
        try:
            st = self.arann.status(dep)
        except svcmod.ServicesError:
            return None
        for svc in st.get("services") or []:
            if svc.get("name") == "intake" and svc.get("ports"):
                return int(svc["ports"][0])
        return None

    def intake_proxy(self, method: str, path_qs: str, body: bytes, headers) -> tuple[int, dict, bytes]:
        """A request under `intake.local`: one of the intake's PUBLIC routes, passed to that archive's intake on
        its loopback port; anything else is 404. No console cookie, page or act is ever reached this way."""
        text = {"Content-Type": "text/plain; charset=utf-8"}
        if not path_qs.startswith("/") or path_qs.startswith("//"):
            return 400, text, b"bad request target"
        parts = urlsplit(path_qs)
        dep = intake_route(method, parts.path)
        if dep is None:
            return 404, text, b"intake.local answers an archive's join routes only: /join/<archive>, /info/<archive>"
        target = parts.path + (f"?{parts.query}" if parts.query else "")
        if dep == "":
            return self._intake_directory(headers)
        port = self.intake_port(dep)
        if port is None:
            return 404, text, (f"no intake for {dep} on this machine (arann runs one for each archive it keeps "
                               f"here)").encode()
        return self._intake_call(port, method, target, body, headers)

    def _intake_call(self, port: int, method: str, target: str, body: bytes, headers) -> tuple[int, dict, bytes]:
        import urllib.error
        import urllib.request
        req = urllib.request.Request(f"http://127.0.0.1:{port}{target}", method=method,
                                     data=body if method == "POST" else None)
        # the intake builds the links it serves from Host: they then name intake.local, not its own port
        req.add_header("Host", f"{INTAKE_HOST}:{self.port}")
        for h in ("Content-Type", "Accept", "X-Mnem-Invite"):
            if headers.get(h):
                req.add_header(h, headers.get(h))
        try:
            with urllib.request.urlopen(req, timeout=INTAKE_TIMEOUT) as r:
                status, rh, out = r.status, r.headers, r.read()
        except urllib.error.HTTPError as e:
            status, rh, out = e.code, e.headers, e.read()
        except (urllib.error.URLError, OSError):
            return 502, {"Content-Type": "text/plain; charset=utf-8"}, (
                b"this archive's intake is not answering (is it up? see Services)")
        return status, {h: rh.get(h) for h in _INTAKE_HEADERS if rh.get(h)}, out

    def _intake_directory(self, headers) -> tuple[int, dict, bytes]:
        """`GET /` (what a Reading Room asks first): the archives whose intakes run here, as ONE directory."""
        merged: Optional[dict] = None
        for dep in svcmod.local_deployments(self.arann.home):
            port = self.intake_port(dep)
            if port is None:
                continue
            status, _, out = self._intake_call(port, "GET", "/", b"", headers)
            try:
                d = json.loads(out) if status == 200 else None
            except ValueError:
                d = None
            if not isinstance(d, dict):
                continue
            if merged is None:
                merged = d
            else:
                merged.setdefault("deployments", {}).update(d.get("deployments") or {})
        if merged is None:
            return 404, {"Content-Type": "text/plain; charset=utf-8"}, b"no archive on this machine runs an intake"
        return 200, {"Content-Type": "application/json"}, json.dumps(merged).encode()

    def snapshot(self, *, refresh: bool = False, retired: bool = False) -> dict:
        return model.snapshot(self.paths, self.prober, refresh=refresh, units=self._units,
                              nodes_ps=self.nodes_ps, clock=self.clock, show_retired=retired)

    # each route returns (status, content-type, body, extra headers)
    def get(self, path: str, query: dict, cookies: Optional[dict] = None, *, page_key: str = "") -> tuple[int, str, bytes, dict]:
        refresh = query.get("refresh", [""])[0] == "1"
        retired = query.get("retired", [""])[0] == "1"
        # per request thread: the header must never show another request's identity. Only a page under
        # /acts/ gets the cookie at all; every other page's header is filled in by console.js from whoami.
        self._tls.who = self.who(cookies, touch=path != "/acts/whoami")
        self.acts.sweep()                       # expired sheets leave memory on the next request, whatever it is
        if path in ("/", ""):
            return self._front_home(refresh, query)
        if path == "/new":
            if self.installer.home().missing:
                return self._to_overview()
            return self._front(200, "New deployment", front.new_page(self.csrf))
        if path.startswith("/d/") and path.count("/") == 2:
            return self._front_deployment(path[3:], refresh, query)
        if path.startswith("/d/") and path.endswith("/next") and path.count("/") == 3:
            return self._front_next(path[3:-len("/next")])
        if path == "/api/home":
            parts, busy, say = self._home_parts(3.0)
            return self._json(200, front.feed(parts, busy=busy, say=say))
        if path.startswith("/api/d/") and path.count("/") == 3:
            dep = path[len("/api/d/"):]
            if not self._known(dep):
                return self._json(404, {"error": "no such deployment"})
            parts, busy, say = self._deployment_parts(dep, 1.5)
            return self._json(200, front.feed(parts, busy=busy, say=say))
        if path == "/api/alive":
            nonce = query.get("nonce", [""])[0]
            if not self.alive_key or not locallink.NONCE.fullmatch(nonce):
                return self._json(404, {"error": "not found"})
            return self._json(200, locallink.alive(self.alive_key, self.port, nonce, {
                "version": self.code, "by_ui": self.by_ui, "pid": os.getpid(),
                "busy": self.arann.working() or self.acts.in_hand > 0
                or bool("_sudo" in self.__dict__ and self._sudo.waiting())}))
        if path == "/signin/local":
            return self._front(200, "Opening", front.local_sign_in_page(self.ui_command))
        if path == "/overview":
            return self._page(200, "Overview", "/overview", self._home_page(refresh, query), {}, acts=True)
        if path.startswith("/static/"):
            name = path[len("/static/"):]
            if name not in STATIC:
                return 404, "text/plain; charset=utf-8", b"not found", {}
            with open(os.path.join(_STATIC_DIR, name), "rb") as f:  # ship-closure: optional (a file in the console's own static folder, named by the request path)
                return 200, STATIC[name], f.read(), {}
        if path == "/api/snapshot":
            body = json.dumps(self.snapshot(refresh=refresh, retired=retired), indent=2, default=str)
            return 200, "application/json", body.encode(), {}
        if path == "/api/pending":
            body = json.dumps(self.pending(), indent=2, default=str)
            return 200, "application/json", body.encode(), {"Cache-Control": "no-store"}
        if path.startswith("/soon/"):
            body = pages.soon_page(path[len("/soon/"):])
            if body is None:
                return self._page(404, "Not found", "", pages.error_page("No such section."), {})
            return self._page(200, "Coming", path, body, {})
        if path == "/sudo" or path.startswith("/sudo/"):
            return self._sudo_get(path, query)
        if _custodian_route(path):
            return 410, "text/plain; charset=utf-8", GONE, {}
        if path == "/services":
            return self._page(200, "Services", "/services", self._services_page(refresh, query), {}, acts=True)
        if path == "/updates":
            return self._page(200, "Updates", "/updates", self._updates_page(query), {}, acts=True)
        if path.startswith("/chain/") and path.count("/") == 3:
            return self._chain_sheet(path, query)
        if path.startswith("/services/") and path.endswith("/logs") and path.count("/") == 4:
            _, _, dep, svc, _ = path.split("/")
            try:
                text = self.arann.logs(dep, svc)
                body = pages.logs_page(dep, svc, text)
            except svcmod.ServicesError as ex:
                body = pages.error_page(str(ex))
            return self._page(200, f"{svc} logs", "/services", body, {})
        if path == "/signin":
            body = pages.signin_page(self.identities(), available=self.signin.available,
                                     csrf=self.csrf, notice=self._notice(query))
            return self._page(200, "Sign in", "", body, {})
        if path == "/acts/whoami":
            # read by console.js on every page; does NOT touch the idle clock (the 30 s refresh would
            # otherwise keep an unattended console signed in until the 24-hour cap)
            local = {"local": True} if self.local(cookies, touch=False) else {}
            return self._json(200, {"address": self.who(cookies, touch=False), **local})
        if path.startswith("/acts/log/"):
            # what a command printed: only for the browser that signed in, and never with anything like a key in it
            session, dep = (cookies or {}).get(self.cookie_name), path[len("/acts/log/"):]
            if not self.signin.holds(session, page_key):
                return self._json(403, {"error": f"To read this, open this page from your terminal: {self.ui_command}"})
            if not svcmod.DEPLOYMENT.fullmatch(dep):
                return self._json(404, {"error": "no such deployment"})
            return self._json(200, {"log": svcmod.shown_log(self._job_log(dep))})
        if path.startswith("/acts/details/"):
            # commands, and what they printed, from the installer's own record: the same check as the log above
            dep = path[len("/acts/details/"):]
            if not self.signin.holds((cookies or {}).get(self.cookie_name), page_key):
                return self._json(403, {"error": f"To read this, open this page from your terminal: {self.ui_command}"})
            if dep and not self._known(dep):
                return self._json(404, {"error": "no such deployment"})
            r = self.installer.checklist(dep, max_age=1.5) if dep else self.installer.home(max_age=60)
            rows = r.record["services"] if dep and r.record else []
            return self._json(200, {"texts": {s["id"]: svcmod.without_keys("\n".join(s["details"])) for s in rows}
                                    | {"": svcmod.without_keys(r.error or "")}})
        if path.startswith("/acts/"):
            act = self.acts.get(path[len("/acts/"):])
            if act is None:
                return self._page(404, "Not found", "", pages.error_page(
                    "That sheet is unknown, already used or expired. Nothing was done."), {})
            sheet = pages.sheet_page(act, who=self._tls.who, csrf=self.csrf, local=self.local(cookies),
                                     ui=self.ui_command)
            if act.facts:
                return self._front(200, act.title, sheet)
            return self._page(200, act.title, "", sheet, {}, acts=True)
        snap = self.snapshot(refresh=refresh, retired=retired)
        if path == "/chains":
            notice = self._notice(query)
            return self._page(200, "Chains", "/chains", pages.chains_page(snap, csrf=self.csrf, notice=notice), snap,
                              acts=True)
        if path.startswith("/chains/"):
            key = unquote(path[len("/chains/"):])
            c = next((c for c in snap["chains"] if c["key"] == key), None)
            if c is None:
                return self._page(404, "Not found", "/chains", pages.error_page("No such chain here."), snap)
            return self._page(200, c["name"], "/chains" if c.get("local") else "/watching",
                              pages.chain_page(c, csrf=self.csrf), snap, acts=True)
        if path == "/watching":
            notice = self._notice(query)
            return self._page(200, "Chains you watch", "/watching",
                              pages.watching_page(snap, csrf=self.csrf, notice=notice), snap, acts=True)
        if path == "/nodes":
            return self._page(200, "Nodes", path, pages.nodes_page(snap), snap)
        if path == "/backups":
            return self._page(200, "Backups", path, pages.backups_page(snap), snap)
        return self._page(404, "Not found", "", pages.error_page("No such page."), {})

    def _page(self, status, title, active, body, snap, *, acts: bool = False) -> tuple[int, str, bytes, dict]:
        """`acts`: the page carries acts (Services, the chain pages, a sheet), so its header shows sign-in."""
        snap = snap or {"machine": "", "read_at": ""}
        return status, "text/html; charset=utf-8", pages.layout(
            title, active, body, snap=snap, csrf=self.csrf, who=getattr(self._tls, "who", None),
            signin_available=self.signin.available, show_who=acts,
            banner="" if active == "/updates" else pages.update_banner(self._updates_waiting())).encode(), {}

    # ── the Archivist page: Home and one deployment (front.py, checklist.py) ────────────────────────────

    @property
    def installer(self) -> clmod.Installer:
        """Over this console's arann (made again if a test swaps arann)."""
        d = self.__dict__.get("_installer")
        if d is None or d.arann is not self.arann:
            d = self._installer = clmod.Installer(self.arann)
        return d

    @property
    def checks(self) -> clmod.Checks:
        """The checks this page starts by itself (made again if a test swaps arann)."""
        d = self.__dict__.get("_checks")
        if d is None or d.arann is not self.arann:
            d = self._checks = clmod.Checks(self.arann)
        return d

    def _start_check(self, kind: str, dep: str, *, by_hand: bool = False) -> bool:
        installer = self.installer
        return self.checks.start(kind, dep, lambda: installer.forget(dep), by_hand=by_hand)

    def _keep_page_checked(self, page: str) -> bool:
        """An open, signed-in page read itself again. For what it shows: check the services when their last check is older
        than ten minutes, and look for a newer release once a day. Nothing starts beside work that runs. Did one start?"""
        if page == "/api/home":
            r = self.installer.home(max_age=20.0)
            deps = [] if r.error or not r.record else r.record["deployments"]
            return any([self._keep_checked(d["name"], checked_at=d["checked_at"], look=d["where"] == "gcp"
                                           and d["state"] != "paused" and d["services_well"] > 0) for d in deps])
        dep = page.removeprefix("/api/d/")
        if page == dep or not self._known(dep):
            return False
        r = self.installer.checklist(dep, max_age=20.0)
        if r.error or not r.record or r.record["now"]:
            return False
        k = self.installer.copies(dep, max_age=20.0).record if clmod.can_look(r.record) else None
        if k and k["now"]:                                   # a copy stops the chain for a moment
            return False
        u = r.record["updates"]
        return self._keep_checked(dep, checked_at=r.record["checked_at"], look=clmod.can_look(r.record),
                                  timer=bool(u and u["automatic"] and u["timer"]))

    def _keep_checked(self, dep: str, *, look: bool, checked_at: Optional[str], timer: Optional[bool] = None) -> bool:
        """`timer`: the daily automatic update looks for releases itself. A look of ours would put its own off by a day, so
        there is none. None: not known here (Home), and then the setting decides."""
        started = False
        try:
            if self._busy(dep):
                return False
            if look and min(clmod.age(checked_at, time.time()), self.checks.since(clmod.LOOK, dep)) > clmod.LOOK_EVERY:
                started = self._start_check(clmod.LOOK, dep)
            uc = self.arann.update_check(dep)
            if timer or timer is None and self.arann.auto_mode(dep) == "nightly":
                return started
            failed = bool(uc and (uc["error"] or uc["fetch_error"]))
            if clmod.age(uc and uc["checked_at"], time.time()) > (clmod.RETRY_UPDATES if failed else clmod.UPDATES_EVERY) \
                    and self.checks.since(clmod.UPDATES, dep) > clmod.RETRY_UPDATES:
                started = self._start_check(clmod.UPDATES, dep) or started
        except svcmod.ServicesError:
            pass
        return started

    def _may_check(self, mine: bool) -> None:
        """A check starts a program, so it needs the session as Confirm does; it changes nothing, so it needs no sheet."""
        if not mine:
            raise svcmod.ServicesError(f"open this page from your terminal first: {self.ui_command}")

    def _check_now(self, dep: str, mine: bool) -> tuple[int, str, bytes, dict]:
        """"Check now"."""
        try:
            self._may_check(mine)
            c = self._idle(dep)
            if clmod.held_back(c):
                raise svcmod.ServicesError("the archive is paused. Resume it first")
            if not clmod.can_look(c):
                raise svcmod.ServicesError("there is nothing to check yet")
            self._start_check(clmod.LOOK, dep, by_hand=True)
        except svcmod.ServicesError as ex:
            return self._redirect(f"Nothing was checked: {ex}", f"/d/{dep}" if svcmod.DEPLOYMENT.fullmatch(dep) else "/")
        return 303, "text/plain", b"", {"Location": f"/d/{dep}"}

    def _check_updates_now(self, mine: bool) -> tuple[int, str, bytes, dict]:
        """"Check for updates" on Home: every deployment keeps its own record of the newest release."""
        try:
            self._may_check(mine)
            free = [d["name"] for d in (self.installer.home().record or {"deployments": []})["deployments"]
                    if not self._busy(d["name"])]
            if not free:
                raise svcmod.ServicesError("something is being installed or updated; wait for it to finish")
            for dep in free:
                self._start_check(clmod.UPDATES, dep, by_hand=True)
        except svcmod.ServicesError as ex:
            return self._redirect(f"Nothing was checked: {ex}", "/")
        return 303, "text/plain", b"", {"Location": "/"}

    def _job_log(self, dep: str) -> str:
        return os.path.join(self.console_dir, "jobs", dep + ".log")

    def _log_size(self, dep: str) -> int:
        try:
            return os.stat(self._job_log(dep)).st_size
        except OSError:
            return 0

    def _known(self, dep: str) -> bool:
        """Is there, or is there about to be, a deployment of this name? A made-up one starts no arann and is not kept."""
        if not svcmod.DEPLOYMENT.fullmatch(dep):
            return False
        if self.arann.job(dep) or dep in svcmod.local_deployments(self.arann.home) or self._log_size(dep) or self._busy(dep):
            return True
        r = self.installer.home(max_age=60.0)
        return any(d["name"] == dep for d in (r.record or {"deployments": []})["deployments"])

    @staticmethod
    def _to_overview() -> tuple[int, str, bytes, dict]:
        return 303, "text/plain", b"", {"Location": "/overview"}

    def _busy(self, dep: str) -> bool:
        return self.arann.busy(dep, self._job_log(dep))

    def _front(self, status: int, title: str, body: str, active: str = "") -> tuple[int, str, bytes, dict]:
        return status, "text/html; charset=utf-8", pages.layout(
            title, active, body, snap={"machine": "", "read_at": ""}, csrf=self.csrf, show_read=False).encode(), {}

    def _home_parts(self, max_age: float) -> tuple[list, bool, str]:
        r = self.installer.home(max_age=max_age)
        deps = (r.record or {"deployments": []})["deployments"]
        busy = {d["name"] for d in deps if self._busy(d["name"])}
        looking = frozenset(d["name"] for d in deps if self.checks.running(clmod.LOOK, d["name"]))
        updates = ("looking" if any(self.checks.running(clmod.UPDATES, d["name"]) for d in deps) else
                   "missed" if any(self.checks.missed(clmod.UPDATES, d["name"]) for d in deps) else "")
        parts, say = front.home_parts(r, now=time.time(), busy=busy, csrf=self.csrf, looking=looking, updates=updates)
        return parts, bool(busy or looking or updates == "looking"), say

    def _copies(self, dep: str, c: Optional[dict], busy: bool) -> Optional[clmod.Reading]:
        """The reading of the disks; None where there is no such section."""
        founded = clmod.service(c, clmod.FOUNDING) if c else None
        # before it is founded there is nothing to copy
        if not founded or not (founded["status"] in (*clmod.READY, "paused") or clmod.backup_due(c)):
            return None
        job = self.arann.job(dep)
        now = busy and job is not None and job.verb == "copy"
        copies = self.installer.copies(dep, max_age=1.5 if now else 10.0)
        return None if copies.missing else copies

    def _deployment_parts(self, dep: str, max_age: float) -> tuple[list, bool, str]:
        busy = self._busy(dep)                 # asked BEFORE the read: a job that ends in between is seen next time
        r = self.installer.checklist(dep, max_age=max_age)
        copies = self._copies(dep, r.record, busy)
        copying = bool(copies and copies.record and copies.record["now"])
        looking = self.checks.running(clmod.LOOK, dep)
        parts, say = front.deployment_parts(dep, r, csrf=self.csrf, busy=busy, job=self.arann.job(dep),
                                            log=self._log_size(dep), now=time.time(), copies=copies, looking=looking,
                                            missed=self.checks.missed(clmod.LOOK, dep))
        return parts, busy or copying or looking or bool(r.record and r.record["now"]), say

    def _front_home(self, refresh: bool, query: dict) -> tuple[int, str, bytes, dict]:
        if self.installer.home(max_age=0.0 if refresh else 10.0).missing:
            # an arann from before the checklist: the page people had, not one that cannot be read
            return self._page(200, "Overview", "/overview", self._home_page(refresh, query), {}, acts=True)
        parts, _, _ = self._home_parts(10.0)
        return self._front(200, "Home", front.screen(parts, src="/api/home", notice=self._notice(query), csrf=self.csrf,
                                                      ui=self.ui_command), "/")

    def _front_deployment(self, dep: str, refresh: bool, query: dict) -> tuple[int, str, bytes, dict]:
        if not self._known(dep):
            return self._page(404, "Not found", "/", pages.error_page("No such deployment."), {})
        if self.installer.checklist(dep, max_age=0.0 if refresh else 1.5).missing:
            return self._to_overview()
        if refresh:
            self.installer.forget_copies(dep)
        parts, _, _ = self._deployment_parts(dep, 1.5)
        return self._front(200, dep, front.screen(parts, src=f"/api/d/{dep}", notice=self._notice(query), csrf=self.csrf,
                                                      ui=self.ui_command))

    def _front_next(self, dep: str) -> tuple[int, str, bytes, dict]:
        """"What you can do next": text to copy. It starts nothing, and is read by whoever may read the deployment's page."""
        if not self._known(dep):
            return self._page(404, "Not found", "/", pages.error_page("No such deployment."), {})
        r = self.installer.checklist(dep)
        if r.missing:
            return self._to_overview()
        return self._front(200, ideas.TITLE, ideas.next_page(dep, r.record, self._copies(dep, r.record, self._busy(dep)),
                                                              csrf=self.csrf))

    def _start_checklist_job(self, act: actsmod.Act, dep: str, verb: str, sid: str, argv: list) -> None:
        try:
            self.arann.start_job(
                dep, verb, argv, subject=sid, log=self._job_log(dep), timeout=svcmod.NO_TIMEOUT,
                on_end=lambda j, outcome: self.acts.record(act, act.confirmed_by, outcome,
                                                           "" if outcome == "done" else f"exit {j.exit}"))
        except svcmod.ServicesError as ex:
            raise actsmod.ActRefused(str(ex)) from None

    def _checklist_act(self, dep: str, sid: str, verb: str) -> actsmod.Act:
        """Install, update, go back or try again, for one service or all. The sheet is made from a fresh checklist, and
        Confirm makes it once more: if what it would do has changed, or something is running, nothing starts."""
        if sid == clmod.FOUNDING:            # whatever a record offers: its owner signs those records in their own terminal
            raise svcmod.ServicesError("founding is done in your own terminal, never from this page")
        if not self._known(dep):
            raise svcmod.ServicesError("there is no deployment of that name here")

        def look() -> tuple[str, list, list]:
            r = self.installer.checklist(dep, max_age=0.0)
            if r.error or r.record is None:
                raise svcmod.ServicesError("the checklist could not be read just now; try again in a moment")
            if r.record["now"] or self._busy(dep):
                raise svcmod.ServicesError(f"{dep} is already being worked on; wait for it to finish")
            if clmod.held_back(r.record):
                raise svcmod.ServicesError("the archive is paused. Resume it first")
            try:
                title, facts = front.plan(dep, r.record, verb, sid)
            except ValueError as ex:
                raise svcmod.ServicesError(str(ex)) from None
            return title, facts, clmod.argv(self.arann, dep, verb, sid, r.record)
        title, facts, argv = look()
        # the local link reaches the services the contract names, and the chain upgrade (the person's decision of 27
        # December 2026: one click, when the Archivist holds the archive's key; when it does not, the record offers no
        # action and `look` has refused). Anything else keeps the wallet sign-in as one of the archive's own
        # identities, matched by the chain's genesis.
        local_ok = sid == "all" or sid in clmod.SERVICE_IDS or sid == clmod.CHAIN_UPGRADE
        genesis = None
        if not local_ok:
            try:
                genesis = self.arann.status(dep, refresh=True).get("genesis")
            except svcmod.ServicesError:
                genesis = None
            if not genesis:
                raise svcmod.ServicesError("which chain this is could not be checked, so this cannot start here")

        def run() -> str:
            try:
                again = look()
            except svcmod.ServicesError as ex:
                raise actsmod.ActRefused(str(ex)) from None
            if again != (title, facts, argv):
                raise actsmod.ActRefused("something changed since you opened that sheet. Look at it again")
            self._start_checklist_job(act, dep, verb, sid, argv)
            return ""
        act = actsmod.Act(kind=f"checklist.{verb}", target=f"{dep}/{sid}", title=title, lines=[], facts=facts, run=run,
                          command=argv, needs_sign_in=True, local_ok=local_ok, back=f"/d/{dep}", background=True,
                          allowed=frozenset(self._identities_for(dep, genesis)))
        return act

    def _idle(self, dep: str) -> dict:
        """The checklist read afresh, with nothing under way in this deployment."""
        if not self._known(dep):
            raise svcmod.ServicesError("there is no deployment of that name here")
        r = self.installer.checklist(dep, max_age=0.0)
        if r.error or r.record is None:
            raise svcmod.ServicesError("the checklist could not be read just now; try again in a moment")
        if r.record["now"] or self._busy(dep):
            raise svcmod.ServicesError(f"{dep} is already being worked on; wait for it to finish")
        return r.record

    def _power_act(self, dep: str, verb: str) -> actsmod.Act:
        """Pause or resume the whole archive. The sheet is the installer's own plan, and the job carries that plan's
        fingerprint: it reads the project again and stops if anything is not as it was shown. Confirm does not read the
        project here, which takes a while; it looks that the archive is still as it was and that nothing is under way."""
        def offered() -> None:
            p = self._idle(dep)["pause"]
            if verb not in ("pause", "resume") or not p or verb not in p["actions"]:
                raise svcmod.ServicesError("that is not on offer any more")
        offered()
        plan = self.arann.gcp_plan(dep, verb)
        if not plan["todo"]:
            raise svcmod.ServicesError(f"there is nothing to {verb}")
        title, facts = front.power_facts(dep, verb, plan)
        argv = self.arann.gcp_argv(dep, verb, plan["fingerprint"])
        return self._page_act(dep, verb, clmod.ARCHIVE, title, facts, argv, offered, lines=plan["lines"])

    def _copy_act(self, dep: str, volume: str) -> actsmod.Act:
        """Copy the archive onto one of the person's disks: the archive is only read, and the disk is never erased."""
        def look() -> tuple[str, list]:
            if clmod.held_back(self._idle(dep)):
                raise svcmod.ServicesError("the archive is paused. Resume it first")
            r = self.installer.copies(dep, max_age=0.0)
            if r.error or r.record is None:
                raise svcmod.ServicesError("your copies could not be read just now; try again in a moment")
            d = next((d for d in r.record["disks"] if d["volume"] == volume), None)
            if d is None or "copy" not in d["actions"]:
                raise svcmod.ServicesError("that disk cannot be copied to now. Is it connected?")
            return front.copy_facts(d, r.record)
        title, facts = look()

        def same() -> None:
            if look() != (title, facts):
                raise svcmod.ServicesError("something changed since you opened that sheet. Look at it again")
        return self._page_act(dep, "copy", volume, title, facts, clmod.copy_argv(self.arann, dep, volume), same)

    def _automatic_act(self, dep: str, on: bool) -> actsmod.Act:
        """Updates that install by themselves, on or off. It is a setting on this computer; nothing is updated now."""
        def offered() -> None:
            u = self._idle(dep)["updates"]
            if u is None:
                raise svcmod.ServicesError("updates cannot install by themselves here")
            if u["automatic"] == on and (not on or u["timer"]):
                raise svcmod.ServicesError(f"automatic updates are already {'on' if on else 'off'}")
        offered()
        title, facts = front.automatic_facts(dep)
        return self._page_act(dep, clmod.AUTO_ON if on else clmod.AUTO_OFF, clmod.ARCHIVE, title, facts,
                              clmod.automatic_argv(self.arann, dep, on), offered)

    def _nap_act(self, dep: str, verb: str, hours: str = "") -> actsmod.Act:
        """The chain node sleeps while nobody uses the archive: on (or after other hours), off, or awake now."""
        n = int(hours) if re.fullmatch(r"[0-9]{1,2}", hours) else 0
        if verb == clmod.NAP_ON and n not in clmod.HOURS:
            raise svcmod.ServicesError("choose 1 to 24 hours")

        def offered() -> dict:
            z = self._idle(dep)["auto_pause"]
            if z is None:
                raise svcmod.ServicesError("auto-pause is not possible here")
            need = {clmod.NAP_ON: "hours" if z["on"] else "on", clmod.NAP_OFF: "off", clmod.NAP_WAKE: "wake"}[verb]
            if need not in z["actions"] or (need == "hours" and z["hours"] == n):
                raise svcmod.ServicesError("that is how it is already" if need == "hours" else "that is not on offer any more")
            return z
        z = offered()
        title, facts = front.nap_facts(dep, z, n) if verb == clmod.NAP_ON else (
            f"Turn off auto-pause of {dep}" if verb == clmod.NAP_OFF else f"Wake {dep}", [("What changes", "The chain node is started if it sleeps.")])
        return self._page_act(dep, verb, clmod.ARCHIVE, title, facts,
                              clmod.nap_argv(self.arann, dep, verb, n if verb == clmod.NAP_ON else None), lambda: offered() and None)

    def _finish_act(self, dep: str, step: str, state: str) -> actsmod.Act:
        """A step after the services: ticked or skipped, a note on this computer; or the chain's source, filed for real."""
        def offered() -> None:
            s = next((x for x in clmod.finishing(self._idle(dep)) if x["id"] == step), None)
            if s is None or s["state"] == state or state not in clmod.FINISH_STATES or (step == clmod.SOURCE and s["state"] == "done"):
                raise svcmod.ServicesError("that step is not on offer any more")
        offered()
        title, facts = front.source_facts() if (step, state) == (clmod.SOURCE, "done") else ("Save this step", [("What changes", "A note on this computer.")])
        return self._page_act(dep, "finish", step, title, facts, clmod.finish_argv(self.arann, dep, step, state), offered)

    def _finish_step(self, rest: str, who: Optional[str], local: bool) -> tuple[int, str, bytes, dict]:
        """Ticked, skipped, or to do again: without a sheet, as `_no_sheet`. Filing the source always has its sheet."""
        dep, _, more = rest.partition("/")
        step, _, state = more.partition("/")
        back = f"/d/{dep}" if svcmod.DEPLOYMENT.fullmatch(dep) else "/"
        try:
            if (step, state) == (clmod.SOURCE, "done"):
                raise svcmod.ServicesError("filing the source is confirmed on its own sheet")
            self.acts.confirm(self.acts.prepare(self._finish_act(dep, step, state)).id, who, local=local)
        except (svcmod.ServicesError, actsmod.ActRefused) as ex:
            return self._redirect(f"Nothing was changed: {ex}", back)
        return 303, "text/plain", b"", {"Location": f"{back}#finish"}

    def _no_sheet(self, verb: str, dep: str, who: Optional[str], local: bool) -> tuple[int, str, bytes, dict]:
        """Without a sheet, but held to the same sign-in as one, and written in the same record."""
        try:
            act = self._automatic_act(dep, False) if verb == clmod.AUTO_OFF else self._nap_act(dep, verb)
            self.acts.confirm(self.acts.prepare(act).id, who, local=local)
        except (svcmod.ServicesError, actsmod.ActRefused) as ex:
            return self._redirect(f"Nothing was changed: {ex}", f"/d/{dep}" if svcmod.DEPLOYMENT.fullmatch(dep) else "/")
        return 303, "text/plain", b"", {"Location": f"/d/{dep}"}

    def _page_act(self, dep: str, verb: str, subject: str, title: str, facts: list, argv: list, still: Callable[[], None],
                  lines: Optional[list] = None) -> actsmod.Act:
        """An act of the archive as a whole that the one-time link may confirm. `still` raises when it no longer holds."""
        def run() -> str:
            try:
                still()
            except svcmod.ServicesError as ex:
                raise actsmod.ActRefused(str(ex)) from None
            self._start_checklist_job(act, dep, verb, subject, argv)
            return ""
        act = actsmod.Act(kind=f"checklist.{verb}", target=f"{dep}/{subject}", title=title, lines=lines or [], facts=facts,
                          run=run, command=argv, needs_sign_in=True, local_ok=True, back=f"/d/{dep}", background=True,
                          allowed=frozenset(self._identities_for(dep, None)))
        return act

    def _new_post(self, f: Callable[[str], str]) -> tuple[int, str, bytes, dict]:
        v = {k: f(k) for k in ("name", "project", "region")}
        try:
            argv = clmod.new_argv(self.arann, v["name"], v["project"], v["region"])
            self._name_is_free(v["name"])
        except svcmod.ServicesError as ex:
            return self._front(400, "New deployment", front.new_page(self.csrf, values=v, error=str(ex)))
        dep = v["name"]

        def run() -> str:
            try:
                self._name_is_free(dep)
            except svcmod.ServicesError as ex:
                raise actsmod.ActRefused(str(ex)) from None
            self._start_checklist_job(act, dep, "new", "new", argv)
            return ""
        act = actsmod.Act(kind="checklist.new", target=dep, title=f"Set up {dep}", lines=[], run=run, command=argv,
                          facts=front.new_facts(dep, v["project"], v["region"]), needs_sign_in=True, local_ok=True,
                          back=f"/d/{dep}", background=True,
                          allowed=frozenset(i["address"] for i in self.identities()))
        try:
            self.acts.prepare(act)
        except actsmod.ActRefused as ex:
            return self._front(400, "New deployment", front.new_page(self.csrf, values=v, error=str(ex)))
        return 303, "text/plain", b"", {"Location": "/acts/" + act.id}

    def _name_is_free(self, dep: str) -> None:
        r = self.installer.home(max_age=0.0)
        if r.error or r.record is None:
            raise svcmod.ServicesError("your deployments could not be read just now; try again in a moment")
        if any(d["name"] == dep for d in r.record["deployments"]) or dep in svcmod.local_deployments(self.arann.home):
            raise svcmod.ServicesError(f"you already have a deployment called {dep}; choose another name")
        if self._busy(dep):
            raise svcmod.ServicesError(f"{dep} is already being set up")

    def _updates_waiting(self) -> list[dict]:
        """Deployments whose last update check found something to move (file reads only; never fetches)."""
        out = []
        try:
            deps = svcmod.local_deployments(self.arann.home) if self.arann.available else []
        except Exception:  # noqa: BLE001 — a banner never breaks a page
            return []
        for dep in deps:
            try:
                uc = self.arann.update_check(dep)
            except svcmod.ServicesError:
                continue
            if uc and uc["available"]:
                out.append({"name": dep, "current": uc["current"], "latest": uc["latest"], "behind": uc["behind"]})
        return out

    @staticmethod
    def _json(status: int, body: dict, extra: Optional[dict] = None) -> tuple[int, str, bytes, dict]:
        return status, "application/json", json.dumps(body).encode(), extra or {}

    def post(self, path: str, form: dict, cookies: Optional[dict] = None) -> tuple[int, str, bytes, dict]:
        if _custodian_route(path):
            return 410, "text/plain; charset=utf-8", GONE, {}
        token = form.get("csrf", [""])[0]
        if not hmac.compare_digest(token.encode(), self.csrf.encode()):
            return 403, "text/plain; charset=utf-8", b"missing or stale form token; reload the page", {}
        f = lambda k: form.get(k, [""])[0].strip()  # noqa: E731
        session = (cookies or {}).get(self.cookie_name)
        who = self.signin.who(session)

        # ── the Sudo tab (decision 11, SU2) ──
        if path.startswith("/acts/sudo/") or path.startswith("/sudo/"):
            return self._sudo_post(path, f, who, mine=self.signin.holds(session, f("page_key")))

        # ── sign-in (F2.1) ──
        if path in ("/acts/signin/challenge", "/acts/signin/verify"):
            allowed = {i["address"] for i in self.identities()}
            try:
                if path == "/acts/signin/challenge":
                    nonce, message = self.signin.challenge(f("address"), allowed)
                    return self._json(200, {"nonce": nonce, "message": "0x" + message.hex(),
                                            "text": message.decode()})
                tok = self.signin.verify(f("nonce"), f("address"), f("signature"), allowed, old=session)
            except signin.SignInError as ex:
                return self._json(403, {"error": str(ex)})
            return self._json(200, {"ok": True, "address": f("address"), "page_key": self.signin.page_key(tok)},
                              {"Set-Cookie": self._cookie(tok)})
        if path == "/acts/local":               # the one-time link of `arann ui` (locallink.py)
            if not locallink.consume(self.console_dir, self.port, f("token"), clock=self.clock):
                return self._json(403, {"error": "This link was already used, or it is too old."})
            tok = self.signin.open_local(session)
            return self._json(200, {"ok": True, "page_key": self.signin.page_key(tok)}, {"Set-Cookie": self._cookie(tok)})
        if path == "/acts/signout":
            self.signin.sign_out(session)
            return 303, "text/plain", b"", {"Location": self._with_notice("/signin", "Signed out."),
                                            "Set-Cookie": self._cookie("", clear=True)}

        # ── the checks of the Archivist page: under /acts/, where the session's cookie is sent ──
        if path in ("/acts/keep-checked", "/acts/check-updates") or path.startswith("/acts/check/"):
            mine = self.signin.holds(session, f("page_key"))
            if path == "/acts/keep-checked":
                return self._json(200, {"started": mine and self._keep_page_checked(f("page"))})
            if path == "/acts/check-updates":
                return self._check_updates_now(mine)
            return self._check_now(path[len("/acts/check/"):], mine)
        for verb in (clmod.AUTO_OFF, clmod.NAP_OFF, clmod.NAP_WAKE):
            if path.startswith(f"/acts/{verb}/"):
                mine = self.signin.holds(session, f("page_key"))
                return self._no_sheet(verb, path[len(f"/acts/{verb}/"):], who if mine else None, mine and self.local(cookies))

        if path.startswith("/acts/finish/"):
            mine = self.signin.holds(session, f("page_key"))
            return self._finish_step(path[len("/acts/finish/"):], who if mine else None, mine and self.local(cookies))

        # ── sheets (F2.1) ──
        if path.startswith("/acts/") and path.count("/") == 3:
            act_id, verb = path[len("/acts/"):].split("/")
            if verb == "cancel":
                act = self.acts.cancel(act_id)
                return self._redirect("Cancelled. Nothing was done.", (act.back if act else "/chains"))
            if verb == "confirm":
                pending = self.acts.get(act_id)
                back = pending.back if pending else "/chains"
                # the cookie alone is not enough: any other program on 127.0.0.1 this browser visits is sent it too
                mine = self.signin.holds(session, f("page_key"))
                try:
                    act, notice = self.acts.confirm(act_id, who if mine else None, local=mine and self.local(cookies))
                except actsmod.ActRefused as ex:
                    if act_id in self._reveals and "already used" in str(ex):
                        return self._redirect("That password was already made and shown once. If you did not see it "
                                              "(a double click, a dropped connection), make another from the "
                                              "Overview.", "/overview")
                    ran = self.acts.ran(act_id) if pending is None else None
                    if ran and ran[1]:             # a second tab, or Back: the first Confirm is what counts
                        return self._redirect("That was already confirmed. This page shows where it is.", ran[0])
                    return self._redirect(f"Not done: {ex}", ran[0] if ran else back)
                if act.facts:                      # the page it goes back to says what is happening
                    return 303, "text/plain", b"", {"Location": act.back}
                if act.reveal:
                    self._reveals.append(act_id)      # remembered once it RAN (ids only): a replay can say what happened
                    del self._reveals[:-64]
                    # a secret: shown in THIS response only (never a redirect, so never a URL), not cacheable
                    self._tls.who = who
                    status, ctype, body, extra = self._page(200, act.title, "", pages.secret_page(
                        act.title, notice, back=act.back), {}, acts=True)
                    return status, ctype, body, {**extra, **NO_CACHE}
                return self._redirect(notice, back)
            return 404, "text/plain; charset=utf-8", b"not found", {}

        # ── the Archivist page: a new deployment, and the checklist's actions ──
        if path == "/new":
            return self._new_post(f)
        if path.startswith("/d/") and path.count("/") == 4:
            _, _, dep, sid, verb = path.split("/")
            back = f"/d/{dep}" if svcmod.DEPLOYMENT.fullmatch(dep) else "/"
            try:
                make = (self._automatic_act(dep, True) if (sid, verb) == (clmod.ARCHIVE, clmod.AUTO_ON)
                        else self._nap_act(dep, verb, f("hours")) if (sid, verb) == (clmod.ARCHIVE, clmod.NAP_ON)
                        else self._power_act(dep, verb) if sid == clmod.ARCHIVE else self._copy_act(dep, sid) if verb == "copy"
                        else self._finish_act(dep, sid, "done") if (sid, verb) == (clmod.SOURCE, "file")
                        else self._checklist_act(dep, sid, verb))
                act = self.acts.prepare(make)
            except (svcmod.ServicesError, actsmod.ActRefused) as ex:
                return self._redirect(f"Nothing was started: {ex}", back)
            return 303, "text/plain", b"", {"Location": "/acts/" + act.id}

        # ── the local custodian console's login (S4c) ──
        if path.startswith("/console/") and path.count("/") == 3 and path.endswith("/password"):
            dep = path.split("/")[2]
            try:
                act = self.acts.prepare(self._console_password_act(dep, f("owner"), who))
            except (svcmod.ServicesError, actsmod.ActRefused) as ex:
                return self._redirect(f"Not done: {ex}", "/overview")
            return 303, "text/plain", b"", {"Location": "/acts/" + act.id}

        # ── one service at a time (auto-update S5): /updates/<dep>/<service-update|service-rollback>/<svc> ──
        if path.startswith("/updates/") and path.count("/") == 4:
            _, _, dep, verb, svc = path.split("/")
            if verb not in ("service-update", "service-rollback"):
                return 404, "text/plain; charset=utf-8", b"not found", {}
            try:
                act = self.acts.prepare(self._service_update_act(dep, svc, verb.split("-", 1)[1]))
            except (svcmod.ServicesError, actsmod.ActRefused) as ex:
                return self._redirect(f"Not done: {ex}", "/updates")
            return 303, "text/plain", b"", {"Location": "/acts/" + act.id}

        # ── updates (S6 U6) ──
        if path.startswith("/updates/") and path.count("/") == 3:
            _, _, dep, verb = path.split("/")
            if verb not in ("check", "apply", "rollback"):
                return 404, "text/plain; charset=utf-8", b"not found", {}
            try:
                act = self.acts.prepare(self._update_act(dep, verb))
            except (svcmod.ServicesError, actsmod.ActRefused) as ex:
                return self._redirect(f"Not done: {ex}", "/updates")
            return 303, "text/plain", b"", {"Location": "/acts/" + act.id}

        # ── services (F5) ──
        if path.startswith("/services/") and path.count("/") == 3:
            _, _, dep, verb = path.split("/")
            if verb == "delete":
                try:
                    act = self.acts.prepare(self._delete_act(dep, f("confirm")))
                except (svcmod.ServicesError, actsmod.ActRefused) as ex:
                    return self._redirect(f"Not done: {ex}", "/services")
                return 303, "text/plain", b"", {"Location": "/acts/" + act.id}
            if verb in ("gcp-pause", "gcp-start"):
                try:
                    act = self.acts.prepare(self._gcp_act(dep, "pause" if verb == "gcp-pause" else "resume"))
                except (svcmod.ServicesError, actsmod.ActRefused) as ex:
                    return self._redirect(f"Not done: {ex}", "/overview")
                return 303, "text/plain", b"", {"Location": "/acts/" + act.id}
            if verb not in ("start", "stop", "keep-on", "keep-off", "door-open", "door-close"):
                return 404, "text/plain; charset=utf-8", b"not found", {}
            try:
                act = self._service_act(dep, {"start": "up", "stop": "down"}.get(verb, verb), f("mode"))
                act = self.acts.prepare(act)
            except (svcmod.ServicesError, actsmod.ActRefused) as ex:
                return self._redirect(f"Not done: {ex}", "/services")
            return 303, "text/plain", b"", {"Location": "/acts/" + act.id}

        rd = src.Reader(self.paths)
        entries = src.watch_list(rd)
        name = f("name")
        if path == "/chains/watch":
            entry = {"name": name, "rpc": [form.get("rpc", [""])[0]],
                     "genesis": form.get("genesis", [""])[0], "inventory_md": form.get("inventory_md", [""])[0]}
            try:
                entry = src.validate_watch_entry(entry)
            except ValueError as ex:
                return self._redirect(f"Not added: {ex}", "/watching")
            try:
                act = self.acts.prepare(self._watch_act(entry))
            except actsmod.ActRefused as ex:
                return self._redirect(f"Not done: {ex}", "/watching")
            return 303, "text/plain", b"", {"Location": "/acts/" + act.id}
        if path == "/chains/node":
            try:
                act = self.acts.prepare(self._node_join_act(f("name"), spec=f("spec"), rpc=f("rpc"),
                                                            bootnode=f("bootnode"), full=f("kind") == "full"))
            except (svcmod.ServicesError, actsmod.ActRefused) as ex:
                return self._redirect(f"Not done: {ex}")
            return 303, "text/plain", b"", {"Location": "/acts/" + act.id}
        if path == "/chains/forget":
            if not any(x["name"] == name for x in entries):
                return self._redirect(f"{name} is not on the watch list.", "/watching")
            try:
                act = self.acts.prepare(self._forget_act(name))
            except actsmod.ActRefused as ex:
                return self._redirect(f"Not done: {ex}")
            return 303, "text/plain", b"", {"Location": "/acts/" + act.id}
        return 404, "text/plain; charset=utf-8", b"not found", {}

    # ── the Sudo tab (decision 11, SU2) ────────────────────────────────────────────────────────────────

    @property
    def sudo(self) -> sudomod.SudoDesk:
        """The tab's desk over this console's arann (made again if a test swaps arann; a test may set `_sudo`)."""
        d = self.__dict__.get("_sudo")
        if d is None or d.arann is not self.arann:
            d = self._sudo = sudomod.SudoDesk(self.arann)
        return d

    def _sudo_get(self, path: str, query: dict) -> tuple[int, str, bytes, dict]:
        notice = self._notice(query)
        if path == "/sudo":
            body = pages.sudo_page(self.sudo.overview(), available=self.arann.available, notice=notice)
            return self._page(200, "Sudo", "/sudo", body, {})
        parts = path.split("/")
        if len(parts) != 4:
            return self._page(404, "Not found", "/sudo", pages.error_page("No such page."), {})
        try:
            s = self.sudo.sheet(parts[2], parts[3])
        except sudomod.SudoTabError as ex:
            return self._page(404, "Not found", "/sudo", pages.error_page(str(ex)), {})
        return self._page(200, s["title"], "/sudo", pages.sudo_sheet_page(s, csrf=self.csrf, notice=notice), {},
                          acts=True)

    def _sudo_allowed(self, dep: str, act_id: str) -> frozenset:
        """Who may start a signing (prepare) or refuse an act: the identities this machine records for the act's
        chain, as for starting and stopping its services."""
        rec = self.sudo.record(dep, act_id)
        return frozenset(self._identities_for(dep, rec.get("genesis") if isinstance(rec.get("genesis"), str)
                                              else None))

    def _sudo_post(self, path: str, f: Callable[[str], str], who: Optional[str], *,
                   mine: bool) -> tuple[int, str, bytes, dict]:
        """`/acts/sudo/<dep>/<id>/prepare|submit|release` (JSON, for console.js) and `/sudo/<dep>/<id>/refuse` (a
        sheet). The gate and the form token have already been checked. Prepare needs a sign-in as one of the
        archive's identities (so nobody else can hold claims and keep the person from signing); the wallet's
        signature over the act is what proves the sudo key. All three need the page's half of the sign-in (`mine`), as
        every Confirm does: the cookie alone goes to any program on 127.0.0.1. Refuse needs the same sign-in, at its
        sheet's Confirm."""
        parts = path.split("/")
        if path.startswith("/acts/sudo/") and len(parts) == 6:
            _, _, _, dep, act_id, verb = parts
            try:
                if verb not in ("prepare", "submit", "release"):
                    return 404, "text/plain; charset=utf-8", b"not found", {}
                if not mine or (verb == "prepare" and (not who or who not in self._sudo_allowed(dep, act_id))):
                    return self._json(403, {"error": "sign in with your wallet as one of this archive's identities first",
                                            "signin": f"/signin?next=/sudo/{dep}/{act_id}"})
                if verb == "prepare":
                    return self._json(200, self.sudo.prepare(dep, act_id))
                if verb == "submit":
                    return self._json(200, self.sudo.submit(dep, act_id, signature=f("signature"), nonce=f("nonce"),
                                                            claim=f("claim")))
                return self._json(200, {"released": self.sudo.release(dep, act_id, f("claim"))})
            except sudomod.SudoTabError as ex:
                return self._json(409, {"error": str(ex)})
        if len(parts) == 5 and parts[4] == "refuse":
            _, _, dep, act_id, _ = parts
            back = f"/sudo/{dep}/{act_id}"
            try:
                s = self.sudo.sheet(dep, act_id)
            except sudomod.SudoTabError as ex:
                return self._redirect(f"Not done: {ex}", "/sudo")
            if s["status"] == "signing":
                return self._redirect("Not done: " + sudomod.refuse_blocked(dep, act_id, stale=s["stale"]) + ".",
                                      back)
            if s["status"] != "parked":
                return self._redirect(f"Not done: the act is already {s['status']}.", back)
            why = f("why")[:300]
            allowed = self._sudo_allowed(dep, act_id)

            def run() -> str:
                return self.sudo.refuse(dep, act_id, why)
            act = actsmod.Act(
                kind="sudo.refuse", target=f"{dep}/{act_id}", title=f"Refuse the sudo act: {s['title']}", run=run,
                back=back, needs_sign_in=True, allowed=allowed, lines=[f"Marks act {act_id} of {dep} refused ({s['call']}). It will not be signed.",
                                  "It signs nothing and writes nothing to any chain.",
                                  "A custodian tool that needs this step parks a new act when it runs again.",
                                  *([f"Your reason, kept with the act: {why}"] if why else [])])
            try:
                act = self.acts.prepare(act)
            except actsmod.ActRefused as ex:
                return self._redirect(f"Not done: {ex}", back)
            return 303, "text/plain", b"", {"Location": "/acts/" + act.id}
        return 404, "text/plain; charset=utf-8", b"not found", {}

    # ── services (F5) ──────────────────────────────────────────────────────────────────────────────────

    def _identities_for(self, dep: str, genesis: Optional[str], *, node_only: bool = False) -> list[str]:
        """Who may start or stop this deployment: the identities this machine records for ITS chain.

        When both the deployment and an identity record know their genesis, the genesis decides: a vault
        deployment or arann folder of the same NAME on another chain grants nothing (the Reading Room
        refuses the same case). The name decides only when one side does not know its genesis yet."""
        if node_only:
            # a node of SOMEONE ELSE's chain (node.yaml: one chain service, made by `arann node join`): nobody
            # here is that chain's custodian, so the rule that let any identity here make it lets any identity
            # here start, stop and keep it. It signs nothing and listens on this machine only.
            return sorted({i["address"] for i in self.identities()})
        out = set()
        for i in self.identities():
            if genesis and i.get("genesis"):
                if i["genesis"] == genesis:
                    out.add(i["address"])
            elif i["deployment"] == dep:
                out.add(i["address"])
        return sorted(out)

    def _deployment_rows(self, refresh: bool) -> list[dict]:
        rows = []
        for dep in svcmod.local_deployments(self.arann.home):
            entry = {"name": dep, "status": None, "error": None}
            try:
                entry["status"] = self.arann.status(dep, refresh=refresh)
            except svcmod.ServicesError as ex:
                entry["error"] = str(ex)
            rows.append(entry)
        return rows

    #: custodian-console URL -> (answered, when checked); a link is shown only to a console that answered
    _CONSOLE_CHECK_TTL = 300.0

    def _console_answers(self, url: str, *, refresh: bool = False) -> bool:
        """The custodian console a self-host deploy put in the archive's project answers its public mode read
        (`/auth/console-mode`, no sign-in, no data). Checked at most every 5 minutes."""
        import urllib.request
        cache = self.__dict__.setdefault("_console_cache", {})
        hit = cache.get(url)
        # an answer is kept 5 minutes, a miss only 30 seconds (a cold console can be slow); refresh asks again
        if hit and not refresh and time.time() - hit[1] < (self._CONSOLE_CHECK_TTL if hit[0] else 30.0):
            return hit[0]
        ok = False

        class _NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):       # trust only a 200 from the host that was checked
                return None
        try:
            with urllib.request.build_opener(_NoRedirect).open(url.rstrip("/") + "/auth/console-mode", timeout=8) as r:
                ok = r.status == 200 and "selfhost" in json.loads(r.read(4096) or b"{}")
        except Exception:                                  # noqa: BLE001 — no answer is simply "not yet"
            ok = False
        cache[url] = (ok, time.time())
        return ok

    def _gcp_act(self, dep: str, verb: str) -> actsmod.Act:
        """Pause or Start the cloud side of a placed deployment (arann gcppause): the sheet shows arann's own
        plan, word for word, and the job runs exactly that plan (`--expect` its fingerprint)."""
        st = self.arann.status(dep, refresh=True)         # raises ServicesError: shown, nothing prepared
        g = st.get("gcp") or {}
        if not g.get("parts"):
            raise svcmod.ServicesError(f"{dep} has nothing placed on Google Cloud")
        plan = self.arann.gcp_plan(dep, verb)
        if not plan["todo"]:
            raise svcmod.ServicesError(f"{dep}'s cloud side is already {'paused' if verb == 'pause' else 'running'}: "
                                       "nothing to do")
        allowed = frozenset(self._identities_for(dep, st.get("genesis")))
        argv = self.arann.gcp_argv(dep, verb, plan["fingerprint"])
        pausing = verb == "pause"
        title = f"{'Pause' if pausing else 'Resume'} {dep}'s cloud side (project {plan['project'] or g.get('project')})"
        lines = list(plan["lines"])
        lines += (["While paused, nobody can read or write this archive: the Reading Room, the custodian console "
                   "and the index stop answering, and the chain makes no blocks. Start brings it all back.",
                   "The only thing deleted is the VPC connector (it cannot be stopped): its settings are recorded "
                   "and Start makes it again. Disks, buckets, Datastore, images and secrets are kept. It writes "
                   "nothing to any chain."] if pausing else
                  ["It then waits (up to 10 minutes) until the chain answers, the index answers and every service "
                   "on this machine is up, as `arann where` reads it.", "It writes nothing to any chain."])
        words = "Pausing the cloud side of" if pausing else "Starting the cloud side of"
        holder: dict = {}

        def run() -> str:
            act = holder["act"]
            self.arann.start_job(dep, words, argv, on_end=lambda j, outcome: self.acts.record(
                act, act.confirmed_by, outcome, "" if outcome == "done" else f"exit {j.exit}"))
            return f"{title}: started. The Overview shows when it is done."

        act = actsmod.Act(kind=f"gcp.{verb}", target=dep, title=title, lines=lines, run=run, command=argv,
                          needs_sign_in=True, allowed=allowed, back="/overview", background=True)
        holder["act"] = act
        return act

    def _custodians_for(self, dep: str, genesis: Optional[str]) -> list[str]:
        """The archive's CUSTODIAN identity here (decision 11: the console is custodian-only): the address its arann
        founding recorded, not the operator vault's other identities."""
        mine = set(self._identities_for(dep, genesis))
        return sorted({i["address"] for i in self.identities() if i["address"] in mine and i["from"] == "arann founding"
                       and i["deployment"] == dep})      # this archive's own folder, not a clone with the same genesis

    def _console_password_act(self, dep: str, owner: str, who: Optional[str] = None) -> actsmod.Act:
        """"Show my console password" (S4c, plan §2.5): a one-time reset. A password is kept only as a peppered hash, so
        it cannot be read back: this makes a NEW one, sets it, and shows it once on the page Confirm answers with.
        Needs the wallet sign-in as one of the archive's identities. The password is made inside run(), so a sheet
        nobody confirms holds none."""
        self.arann.check(dep)
        st = self.arann.status(dep, refresh=True)
        card = self.arann.console_card(dep, refresh=True)
        if card is None or not card["installed"]:
            raise svcmod.ServicesError(f"{dep} has no local custodian console installed")
        if not card["can_reset"]:
            raise svcmod.ServicesError(card["why_no_reset"] or "the password cannot be reset from here")
        if not owner.isdigit() or not 1 <= int(owner) <= len(card["owners"]):
            raise svcmod.ServicesError("that is not one of this console's owners")
        email = card["owners"][int(owner) - 1]
        shown = pages.mask_email(email)
        allowed = frozenset(self._custodians_for(dep, st.get("genesis")))
        if not allowed:
            raise svcmod.ServicesError("this machine records no custodian identity for that archive, so nobody can "
                                       "show its console password from here; run `arann console <dep> user "
                                       "reset-password` yourself")
        only = ("Only the archive's custodian identity (" + ", ".join(pages.short(a) for a in sorted(allowed))
                + ") may do this; another identity is refused.")
        if who and who not in allowed:
            raise svcmod.ServicesError(only[:-1] + f", and you are signed in as {pages.short(who)}.")

        def run() -> str:
            pw = svcmod.new_password()
            self.arann.console_set_password(dep, email, pw)
            return pw
        return actsmod.Act(
            kind="console.password", target=dep, key=f"{dep}/{email}",
            title=f"Show the console password for {shown}",
            fail_message="The password could not be changed and nothing was shown. Check that the archive is running "
                         "(arann up) and try again; if it keeps failing, run `arann console <dep> user "
                         "reset-password <email>` yourself.",
            not_allowed_message=only,
            lines=[only, f"Makes a new one-time password for the console login {shown} on {dep}'s custodian console and shows it once, on the "
                   "next page. Copy it into your password manager before you leave that page: it cannot be shown "
                   "again, and the page is gone when you reload it.",
                   "The old password stops working at once. Your authenticator stays the same, so you sign in with the "
                   "new password and the six digits. Sessions already open last until they expire (up to 12 hours).",
                   "It can be done for any owner of the console: the custodian's wallet sign-in is the check.",
                   "The password is never written to a log, a file or a web address, and the Archivist keeps nothing "
                   "of it after the page is sent. It writes nothing to any chain."],
            run=run, needs_sign_in=True, allowed=allowed, back="/overview", reveal=True)

    def _home_page(self, refresh: bool, query: Optional[dict] = None) -> str:
        rows = self._deployment_rows(refresh)
        consoles = {}
        want = {r["name"]: ((r.get("status") or {}).get("gcp") or {}).get("custodian_console") for r in rows}
        want = {d: u for d, u in want.items() if u}
        if want:
            # checked side by side, so several archives never add their waits up
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=min(8, len(want))) as pool:
                answers = dict(zip(want, pool.map(lambda u: self._console_answers(u, refresh=refresh), want.values())))
            consoles = {d: want[d] for d, ok in answers.items() if ok}
        for r in rows:
            r["job"] = self.arann.job(r["name"])
            if r.get("status") is not None and self.arann.available:
                try:
                    r["chain"], r["chain_error"] = self.arann.chain_nodes(r["name"], refresh=refresh), None
                except svcmod.ServicesError as ex:
                    r["chain"], r["chain_error"] = None, str(ex)
            if r.get("status") is not None and not ((r["status"].get("gcp") or {}).get("parts")):
                card = self.arann.console_card(r["name"], refresh=refresh) if self.arann.available else None
                r["console"] = {"card": card, "state": self.arann.console_state(card, r["status"]),
                                "custodians": self._custodians_for(r["name"], r["status"].get("genesis"))}
        return pages.home_page(rows, available=self.arann.available, consoles=consoles, csrf=self.csrf,
                               notice=self._notice(query))

    def _chain_sheet(self, path: str, query: dict) -> tuple[int, str, bytes, dict]:
        """A chain option's sheet (hybrid H4): read-only. It shows what would happen and the commands for the person's
        own terminal; it signs and runs nothing."""
        _, _, dep, verb = path.split("/")
        known = dict(pages.CHAIN_OPTIONS)
        if verb not in known or dep not in svcmod.local_deployments(self.arann.home):
            return self._page(404, "Not found", "", pages.error_page("No such archive or option."), {})
        raw = query.get("node", [""])[0]
        node = int(raw) if raw.isascii() and raw.isdigit() and len(raw) <= 3 and 2 <= int(raw) <= 999 else None
        try:
            c = self.arann.chain_nodes(dep) if self.arann.available else None
        except svcmod.ServicesError:
            c = None
        return self._page(200, known[verb], "/overview", pages.chain_sheet_page(dep, verb, c, node=node), {})

    def _services_page(self, refresh: bool, query: dict) -> str:
        rows = []
        for dep in svcmod.local_deployments(self.arann.home):
            entry = {"name": dep, "status": None, "error": None, "job": self.arann.job(dep), "keep": None}
            try:
                entry["status"] = self.arann.status(dep, refresh=refresh)
                entry["keep"] = self.arann.keep_status(dep, refresh=refresh)
            except svcmod.ServicesError as ex:
                entry["error"] = str(ex)
            entry["identities"] = self._identities_for(dep, (entry["status"] or {}).get("genesis"))
            rows.append(entry)
        return pages.services_page(rows, available=self.arann.available, home=self.arann.home,
                                   who=self._tls.who, csrf=self.csrf, notice=self._notice(query))

    # ── updates (S6 U6) ────────────────────────────────────────────────────────────────────────────────

    def _updates_page(self, query: dict) -> str:
        rows = []
        for dep in svcmod.local_deployments(self.arann.home) if self.arann.available else []:
            try:
                uc = self.arann.update_check(dep)
            except svcmod.ServicesError:
                uc = None
            rows.append({"name": dep, "check": uc, "job": self.arann.job(dep), "google": self._on_google(dep)})
        return pages.updates_page(rows, available=self.arann.available, csrf=self.csrf,
                                  notice=self._notice(query))

    def _on_google(self, dep: str) -> bool:
        """Is this an archive whose every service runs on Google Cloud, its toolbox too? Its checklist says so: `updates` is
        there exactly for those (arann's `upgrade.on_google`). One set up in the cloud that cannot be read now counts too."""
        home = self.installer.home(max_age=20.0).record
        if not any(d["name"] == dep and d["where"] == "gcp" for d in (home or {"deployments": []})["deployments"]):
            return False
        c = self.installer.checklist(dep, max_age=20.0).record
        return c is None or c["updates"] is not None

    def _not_beside_other_work(self, dep: str) -> None:
        """As the checklist's sheets: work an earlier page server started, or that Home started, counts too."""
        if self._busy(dep):
            raise svcmod.ServicesError(f"{dep} is already being worked on; wait for it to finish")

    def _start_update_job(self, dep: str, verb: str, argv: list, **kw) -> None:
        try:
            self._not_beside_other_work(dep)
            self.arann.start_job(dep, verb, argv, **kw)
        except svcmod.ServicesError as ex:
            raise actsmod.ActRefused(str(ex)) from None

    def _update_act(self, dep: str, verb: str) -> actsmod.Act:
        """Check (fetches release tags, moves nothing), Apply or Roll back: a background `arann upgrade` job that
        runs only from its sheet, on a sign-in as one of the deployment's identities. The one-time link may Check."""
        argv = self.arann.upgrade_argv(dep, "check") if verb == "check" else None
        self._not_beside_other_work(dep)
        if verb == "check":
            title = f"Check for updates for {dep}"
            lines = ["Fetches the Archivist's release tags and records what an update would move "
                     f"(`arann upgrade {dep} --check`). No service is touched and nothing is deployed.",
                     "It writes nothing to any chain."]
            try:
                st = self.arann.status(dep, refresh=True)
            except svcmod.ServicesError:             # a check must work then too: the link can still confirm it
                st = None
            timeout = 300.0
        else:
            st = self.arann.status(dep, refresh=True)
            timeout = svcmod.UPGRADE_TIMEOUT
            google = self._on_google(dep)
            uc = self.arann.update_check(dep)
            if verb == "apply":
                if not uc or not uc["available"]:
                    raise svcmod.ServicesError("the last check found nothing to move; check again first")
                rel = uc.get("release") or {}
                if uc["code_moves"] and not rel.get("signed"):
                    raise svcmod.ServicesError("the release pin is not verified; it is not applied from here")
                argv = self.arann.upgrade_argv(dep, "apply", expect_plan=uc.get("plan_id"))
                title = (f"Update {dep} to {uc['latest']}" if uc["code_moves"] else f"Bring {dep}'s services to "
                         f"{uc['current']}")
                moving = [s for s in uc["services"] if s["name"] in uc["behind"]]
                lines = ([f"The Archivist's code on this machine moves {uc['current']} → {uc['latest']} "
                          "(`ops/update.py`: setup when the dependencies changed, then the release's migrations, once "
                          "each); if that fails it rolls itself back and no service is touched."]
                         if uc["code_moves"] else [])
                lines += [f"{s['name']} ({s['where']}): {s['from'] or '?'} → {s['to'] or '?'}: {s['action']}."
                          for s in moving]
                if any(s["where"] in ("appengine", "cloudrun") for s in moving):
                    lines.append("On Google Cloud a new version or revision is deployed with no traffic, its own address "
                                 "is checked, and only then does it take the traffic; the one it replaces is kept. "
                                 "Deploying and building cost a little on the project's bill.")
                lines += (["The services move one after another, and it stops at the first that fails. That one keeps its "
                           "old version. Those that already moved stay on the new one, and so does the Archivist's code.",
                           f"Each service can go back by itself, on the page of {dep}."] if google else
                          ["If any service fails its check, every service that moved is put back, and the code goes "
                           "back to the version it was on."])
                if rel.get("breaking"):
                    lines.append("This release is marked BREAKING: read its notes before you confirm.")
                if rel.get("migrations"):
                    lines.append("Migrations that run (and stay applied on a roll back): "
                                 + ", ".join(rel["migrations"]) + ".")
                lines.append("This release is marked as writing to a chain (see its notes): that write is yours to "
                             "make; read them before you confirm." if rel.get("chain_write") else
                             "It writes nothing to any chain.")
                lines.append("This page keeps running its current code until the Archivist UI is restarted.")
                lines.append("If the plan has changed by the time you confirm (a newer release, a service moved), "
                             "nothing is applied: check again and read the new plan.")
            else:
                if google:
                    raise svcmod.ServicesError(f"this archive runs on Google Cloud, where each service goes back by itself. "
                                               f"Open {dep} from Home and choose Roll back beside the service")
                argv = self.arann.upgrade_argv(dep, "rollback")
                title = f"Roll back {dep}'s last update"
                lines = ["The code goes back to where the last update started (`ops/update.py --rollback`); if it "
                         "cannot, nothing else is touched.",
                         "Then every service is brought back to that code: App Engine and Cloud Run traffic moves "
                         "back to the versions that were kept (nothing new is deployed), and local services restart.",
                         "Migrations that the update ran stay applied.", "It writes nothing to any chain."]

        allowed = frozenset() if st is None else frozenset(self._identities_for(
            dep, st.get("genesis"), node_only=st.get("joined") is True and not st.get("founded")))
        holder: dict = {}

        def run() -> str:
            act = holder["act"]
            self._start_update_job(dep, f"upgrade-{verb}", argv, timeout=timeout,
                                   on_end=lambda j, outcome: self.acts.record(
                                       act, act.confirmed_by, outcome, "" if outcome == "done" else f"exit {j.exit}"))
            return f"{title}: started. This page shows when it is done."

        act = actsmod.Act(kind=f"update.{verb}", target=dep, title=title, lines=lines, run=run, command=argv,
                          needs_sign_in=True, local_ok=verb == "check", allowed=allowed, back="/updates", background=True)
        holder["act"] = act
        return act

    def _service_update_act(self, dep: str, svc: str, verb: str) -> actsmod.Act:
        """S5: ONE local service to the release the last check verified, or back to what it ran. A background
        `arann upgrade <dep> --service <svc>` job that runs only from its sheet, on a sign-in as one of the deployment's
        identities. arann re-verifies the feed itself and refuses if it names another release than the sheet showed."""
        uc = self.arann.update_check(dep)
        self._not_beside_other_work(dep)
        fd = (uc or {}).get("feed") or {}
        row = next((r for r in fd.get("services") or [] if r["name"] == svc), None)
        if row is None or not row["movable"]:
            raise svcmod.ServicesError(f"{svc} is not one of this archive's own local services; it moves with Update all")
        if verb == "update":
            if not fd.get("ok") or not row["behind"]:
                raise svcmod.ServicesError("the last check found no verified release for this service; check again")
            argv = self.arann.service_upgrade_argv(dep, svc, "update", expect_version=fd.get("version"))
            title = f"Update {svc} on {dep} to {fd.get('version')}"
            lines = [f"{svc} runs {row['running'] or '?'}; it moves to {fd.get('version')} on its own: it gets that "
                     f"release's code beside this checkout, is restarted, and must then answer that version itself "
                     f"(/version). The other services keep running as they are.",
                     "arann checks the release's signed pin again before anything moves, and refuses if the feed "
                     "names another release by then.",
                     f"If {svc} does not report {fd.get('version')}, it is put back on {row['running'] or '?'} and "
                     f"no record is written.",
                     "When it does, its install is recorded in the archive's inventory book (a record signed in "
                     "your wallet; until you sign it, it waits and is filed later). Nothing else is written to any "
                     "chain."]
        else:
            if not row.get("previous"):
                raise svcmod.ServicesError(f"no earlier build of {svc} is recorded to roll back to")
            argv = self.arann.service_upgrade_argv(dep, svc, "rollback")
            title = f"Roll {svc} on {dep} back to {row['previous']}"
            lines = [f"{svc} goes back to {row['previous']}, the build it ran before, is restarted, and must answer "
                     "that version itself (/version); if it does not, it stays on what it runs now.",
                     "Its install is recorded in the archive's inventory book (signed in your wallet).",
                     "The other services are not touched."]
        st = self.arann.status(dep, refresh=True)
        allowed = frozenset(self._identities_for(dep, st.get("genesis"),
                                                 node_only=st.get("joined") is True and not st.get("founded")))
        holder: dict = {}

        def run() -> str:
            act = holder["act"]
            self._start_update_job(dep, f"upgrade-service-{verb}", argv, timeout=svcmod.UPGRADE_TIMEOUT,
                                   on_end=lambda j, outcome: self.acts.record(
                                       act, act.confirmed_by, outcome, "" if outcome == "done" else f"exit {j.exit}"))
            return f"{title}: started. This page shows when it is done."

        act = actsmod.Act(kind=f"update.service-{verb}", target=f"{dep}/{svc}", title=title, lines=lines, run=run,
                          command=argv, needs_sign_in=True, allowed=allowed, back="/updates", background=True)
        holder["act"] = act
        return act

    def _service_act(self, dep: str, verb: str, mode: str) -> actsmod.Act:
        st = self.arann.status(dep, refresh=True)         # raises ServicesError: shown, nothing prepared
        allowed = frozenset(self._identities_for(dep, st.get("genesis"),
                                                 # arann's record, never the service list: a hybrid
                                                 # deployment of one's own chain can list only `chain`
                                                 node_only=st.get("joined") is True and not st.get("founded")))
        names = ", ".join(s["name"] for s in st["services"]) or "its services"
        data = os.path.join(self.arann.home, dep, "arann")
        ports = ", ".join(f'{s["name"]} {"/".join(map(str, s["ports"]))}' for s in st["services"] if s["ports"]) or "none"
        where = [f"Data folder: {data} (the chain under {os.path.join(data, 'chain')}, logs under "
                 f"{os.path.join(data, 'logs')}).",
                 f"Ports on this machine (loopback): {ports}.",
                 f"Runs with ARANN_HOME={self.arann.home}."]
        if verb in ("keep-on", "keep-off"):
            on = verb == "keep-on"
            if on and st.get("mode") != "resident":
                raise svcmod.ServicesError(f"{dep} is not running resident; start it resident first, then keep it healthy")
            argv = self.arann.keep_argv(dep, on)
            title = f"Keep {dep} healthy" if on else f"Stop keeping {dep} healthy"
            lines = ([f"Installs a per-user timer (launchd on macOS, systemd on Linux) that runs "
                      f"`arann keep {dep} tick` every 5 minutes, until you turn it off here.",
                      f"Each tick runs `arann up {dep} --resident` only while {dep} is meant to be up, and only "
                      "starts a service that is missing. A service that is running is never restarted or "
                      "stopped by a tick; if it stops answering, that is reported in the keep-healthy log.",
                      "After a Stop, ticks leave the deployment stopped until it is started again.",
                      *where, "It writes nothing to any chain."] if on else
                     [f"Removes the keep-healthy timer for {dep}. Its services keep running as they are.",
                      "Resident services still restart by themselves if their process exits."])
        elif verb in ("door-open", "door-close"):
            if not any(s["name"] == "door" for s in st["services"]):
                raise svcmod.ServicesError(f"{dep} has no network door yet: run `arann init {dep} --refresh`, then start it")
            opening = verb == "door-open"
            argv = self.arann.door_argv(dep, "open" if opening else "close")
            door_port = next((p for s in st["services"] if s["name"] == "door" for p in s["ports"]), None)
            title = f"Open {dep} to this network" if opening else f"Close {dep}'s door to the network"
            lines = ([f"Starts {dep}'s door: the ONE service that listens beyond this computer, on every network it "
                      f"is connected to, at http://{dep}-archive.local:{door_port} (published over mDNS while it runs).",
                      "Anyone on the same network can then reach, through it: the intake's public routes (asking to "
                      "join, which waits for your admit); the chain's safe RPC (reading the chain, and submitting "
                      "transactions someone has signed — only seated members' writes take effect); the index's reads "
                      "and its signature-checked routes; the media server's object routes; and uploads the index "
                      "signed for them. Book contents stay sealed: reading one needs its key.",
                      "Never through it: this console, the custodian toolbox, the request processor, the Datastore "
                      "and object-store emulators themselves, or your keys.",
                      "It answers only addresses on the local network, and only on THIS network: if this computer "
                      "moves to another network the door stops answering until it is opened again.",
                      "It is plain HTTP on a shared network: anyone on it can see what passes (book contents stay "
                      "sealed, but invite links and short-lived access grants can be read), and another device could "
                      "pretend to be the archive's name. On a public or shared network (a café, an office), keep it "
                      "closed. Close it when no one needs it.",
                      f"The door listens on port {door_port} on every network interface of this computer; every "
                      "other service stays on this computer only.",
                      f"Invite someone on the network with `arann invite {dep} --network`, and admit them as joining "
                      "on the network.", f"Data folder: {data}.", "It writes nothing to any chain."] if opening else
                     [f"Stops {dep}'s door. Nothing of {dep} is reachable from another device after this.",
                      "Reading Rooms admitted on the network cannot read or write it until the door is opened again; "
                      "the Reading Room on this computer is not affected.", "It writes nothing to any chain."])
        elif verb == "up":
            argv = self.arann.up_argv(dep, mode)
            title = f"Start {dep}"
            lines = [f"Starts every service of {dep} that is not already up ({names}), in order, and waits for "
                     "each one's health check. Services already up are left alone.",
                     ("Resident: the services are installed as launchd/systemd units and come back after a "
                      "crash or a restart of this computer." if mode == "resident" else
                      "Session: the services run only until this computer restarts or they are stopped; "
                      "nothing is installed."),
                     "Disk: the chain and the stores grow inside the data folder as the archive is used; "
                     "starting deletes nothing.",
                     *where,
                     "It can take a few minutes. The Services page shows the job while it runs.",
                     "It writes nothing to any chain."]
        else:
            argv = self.arann.down_argv(dep)
            title = f"Stop {dep}"
            lines = [f"Stops every service of {dep} ({names}). Data stays where it is; `Start` brings them back.",
                     "While stopped, the Reading Room cannot read or write this archive, and its chain makes no "
                     "blocks.", "Disk: nothing is deleted.",
                     "If keep-healthy is on, its timer leaves a stopped deployment stopped: it will not start "
                     "these services again behind your back.", *where,
                     *self._backup_guard(st.get("genesis")), "It writes nothing to any chain."]

        holder: dict = {}

        def run() -> str:
            act = holder["act"]
            self.arann.start_job(dep, verb, argv, on_end=lambda j, outcome: self.acts.record(
                act, act.confirmed_by, outcome, {"done": "", "partial": "some services are waiting"}.get(
                    outcome, f"exit {j.exit}")))
            return f"{title}: started. This page shows when it is done."

        act = actsmod.Act(kind=f"service.{verb}", target=dep, title=title, lines=lines, run=run, command=argv,
                          needs_sign_in=True, allowed=allowed, back="/services", background=True)
        holder["act"] = act
        return act

    #: the operator, 2026-12-03: a verified backup is a complete tap within this many blocks of finalized
    BACKUP_MAX_LAG = 1000

    def _verified_backup(self, genesis: Optional[str]) -> tuple[bool, str]:
        """(ok, why): a complete tap of this chain on this machine's shelf whose last block is within
        BACKUP_MAX_LAG of the chain's LIVE finalized height. Read fresh each time it is asked."""
        if not genesis:
            return False, "this deployment's genesis is not known, so its backups cannot be looked up"
        started = self.clock()
        snap = self.snapshot(refresh=True)
        row = next((c for c in snap.get("chains", []) if c.get("key") == genesis), None)
        # the node's own reading, not the row's health verdict (a single-validator local chain has 0 peers);
        # and ONLY a reading taken during this check: a cached one can be minutes old (review of #1133)
        eps = [e for e in (row or {}).get("endpoints", [])
               if not e.get("mismatch") and isinstance(e.get("finalized"), int)
               and e.get("age_s") is not None and e["age_s"] <= max(0, self.clock() - started) + 1]
        if not eps:
            return False, "the chain's finalized height cannot be read now; start it so the backup can be checked"
        ep = max(eps, key=lambda e: e["finalized"])
        fin = ep["finalized"]
        taps = [b for b in snap.get("backups", []) if b.get("chain_key") == genesis and b.get("blocks_to")]
        if not taps:
            return False, "no complete tap of this chain is recorded on this machine"
        tap = max(taps, key=lambda b: b["blocks_to"])
        best = tap["blocks_to"]
        if best > fin:
            # a tap past the chain's own finality is of another history (e.g. before `arann chain reset`)
            return False, f"the newest complete tap ends at block {best:,}, past this chain's finalized {fin:,}"
        lag = fin - best
        if lag > self.BACKUP_MAX_LAG:
            return False, (f"the newest complete tap ends at block {best:,}, {lag:,} behind finalized {fin:,} "
                           f"(it must be within {self.BACKUP_MAX_LAG:,})")
        want = (tap.get("blocks_to_hash") or "").lower()
        if not want:
            return False, f"the tap ending at block {best:,} records no block hash, so it cannot be matched to this chain"
        try:
            got = (self.block_hash(ep["url"], best) or "").lower()
        except Exception as e:  # noqa: BLE001 — any failure to read the hash fails closed
            return False, f"block {best:,}'s hash could not be read from the chain ({type(e).__name__})"
        if got != want:
            return False, f"the tap's block {best:,} is not this chain's block {best:,} (hash differs)"
        return True, f"a complete tap ends at block {best:,} (hash matches), {lag:,} behind finalized {fin:,}"

    def _delete_act(self, dep: str, typed: str) -> actsmod.Act:
        if typed != dep:
            raise svcmod.ServicesError("type the deployment's name exactly to delete its data")
        st = self.arann.status(dep, refresh=True)
        argv = self.arann.delete_argv(dep)
        genesis = st.get("genesis")
        allowed = frozenset(self._identities_for(dep, genesis,
                                                 node_only=st.get("joined") is True and not st.get("founded")))
        # only a node of SOMEONE ELSE's chain (joined, not founded, not archive) skips the backup; the person's
        # own chain always needs one, however its pruning is written (review of #1133)
        archive = not (st.get("joined") is True and not st.get("founded") and st.get("archive_node") is False)
        if archive:
            ok, why = self._verified_backup(genesis)
            if not ok:
                raise svcmod.ServicesError(f"refused: {dep} is an archive node with no verified backup ({why})")
            guard = f"Backup check: {why} (it is checked again when you confirm)."
        else:
            guard = "This is a full node of someone else's chain: no backup is needed to delete it."
        data = os.path.join(self.arann.home, dep, "arann")
        title = f"Delete {dep}'s data"
        lines = [f"Turns keep-healthy off, stops every service of {dep}, checks nothing still runs, then deletes "
                 f"{data}: the chain's database, the local object store and Datastore, logs and secrets. This "
                 "cannot be undone.",
                 "Keys are kept: the vault is not touched, and the custodian's keyring (the book keys minted "
                 "here) is moved to arann's kept-keys folder first. Its port block is freed.",
                 guard, "It writes nothing to any chain."]

        def run() -> str:
            if archive:
                ok2, why2 = self._verified_backup(genesis)          # again, at confirm: nothing has run yet
                if not ok2:
                    raise actsmod.ActRefused(f"refused at confirm: no verified backup ({why2})")
            self.arann.start_job(dep, "delete", argv, on_end=lambda j, outcome: self.acts.record(
                act, act.confirmed_by, outcome, "" if outcome == "done" else f"exit {j.exit}"))
            return f"{title}: started."

        act = actsmod.Act(kind="service.delete", target=dep, title=title, lines=lines, run=run, command=argv,
                          needs_sign_in=True, allowed=allowed, back="/services", background=True)
        return act

    def _backup_guard(self, genesis: Optional[str]) -> list[str]:
        """The archive-backup guard (§5, metarium-chain-operator directive 3) on a Stop sheet. An arann chain
        node is an archive node. Stopping it deletes nothing, so this informs rather than blocks; deleting
        a chain's data (F2.2) is where a missing backup refuses the act."""
        head = ("Backup guard: this deployment's chain runs as an archive node. Stopping it deletes nothing, "
                "but no other copy of its history is produced while it is down.")
        if not genesis:
            return [head, "Its genesis is not known yet, so its backups cannot be looked up."]
        snap = self.snapshot()
        found = [b["headline"] for b in snap.get("backups", []) if b.get("chain_key") == genesis]
        if not found:
            return [head, "No backup of this chain is recorded on this machine (no tap series on the shelf)."]
        return [head, *(f"Backup: {h}" for h in found)]

    # ── what waits for the custodian, read through the archive's toolbox (L2) ──────────────────────────

    #: what /api/pending keeps of a filer's own text: enough to recognise the request, never a page of it
    PENDING_TEXT = 200
    #: how long one answer of /api/pending is shared: every caller (each Claude session's poll, a page) in that
    #: window gets the same answer, and the toolbox reads run once
    PENDING_FRESH = 25.0
    #: the whole computation's budget, and each `arann tool` call's
    PENDING_BUDGET = 10.0
    #: control characters and the bidirectional overrides: a filer's text must not steer a terminal or a reader
    _UNSAFE = re.compile("[\u0000-\u001f\u007f-\u009f\u200b-\u200f\u202a-\u202e\u2066-\u2069]")

    def pending(self) -> dict:
        """What waits for the custodian on this machine, for a watcher such as the Claude "Archivist cards" mod
        (A12): per archive, the requests the processor routed to the custodian, and the people asking to join.
        Read-only, behind the Host gate (and refused to cross-site browser reads); no keys, no tokens, no
        signing state. A filer's own text is trimmed and stripped of control characters, and is still the
        filer's words: a reader must treat it as data. Shared for PENDING_FRESH seconds, bounded by
        PENDING_BUDGET; any failure is reported in that archive's `errors`, never as an empty list."""
        lock = self.__dict__.setdefault("_pending_lock", threading.Lock())
        with lock:
            hit = getattr(self, "_pending_cache", None)
            if hit and time.monotonic() - hit[0] < self.PENDING_FRESH:
                return hit[1]
            doc = self._pending_now()
            self._pending_cache = (time.monotonic(), doc)
            return doc

    def _pending_now(self) -> dict:
        from concurrent.futures import ThreadPoolExecutor, wait as _wait

        def short(v) -> str:
            t = self._UNSAFE.sub(" ", str(v))
            return t if len(t) <= self.PENDING_TEXT else t[: self.PENDING_TEXT - 1] + "…"

        deps = svcmod.local_deployments(self.arann.home)
        jobs = [(dep, tool) for dep in deps for tool in ("requests", "joining", "seat_terms")]
        results: dict = {}
        if jobs:
            pool = ThreadPoolExecutor(max_workers=min(8, len(jobs)), thread_name_prefix="pending")
            futs = {pool.submit(self.run_tool, dep, tool, {}, wait=self.PENDING_BUDGET - 2,
                                timeout=self.PENDING_BUDGET): (dep, tool) for dep, tool in jobs}
            done, _ = _wait(futs, timeout=self.PENDING_BUDGET + 2)
            for fut, key in futs.items():
                if fut not in done:
                    results[key] = svcmod.ServicesError("the toolbox did not answer in time")
                    continue
                try:
                    results[key] = fut.result()
                except Exception as ex:  # noqa: BLE001 — one archive's failure is that archive's error
                    results[key] = ex
            pool.shutdown(wait=False, cancel_futures=True)

        archives = []
        for dep in deps:
            entry = {"archive": dep, "requests": [], "joining": [], "seat_terms": self._pending_seat_terms(
                results.get((dep, "seat_terms")), short, dep), "errors": []}
            if isinstance(results.get((dep, "seat_terms")), Exception):
                entry["errors"].append(f"seat_terms: {short(results[(dep, 'seat_terms')]) or 'no answer'}")
            for tool in ("requests", "joining"):
                got = results.get((dep, tool))
                if isinstance(got, Exception):
                    entry["errors"].append(f"{tool}: {short(got) or type(got).__name__}")
                    continue
                rows = got.get(tool) if isinstance(got, dict) else None
                if not isinstance(rows, list):
                    entry["errors"].append(f"{tool}: the toolbox answered something unexpected")
                    continue
                for u in (got.get("unread") or []) if tool == "requests" else []:      # a short list is never the whole one
                    if isinstance(u, dict):
                        which = f"request book {short(u['request_book'])}" if u.get("request_book") else "own request books"
                        entry["errors"].append(f"requests: {which} could not be read: {short(u.get('why') or 'no reason')}")
                for r in rows:
                    if not isinstance(r, dict) or not r.get("uuid"):
                        continue
                    if tool == "requests":
                        if not r.get("waits_for_you"):
                            continue          # the processor's own, or not routed to the custodian yet
                        amount = r.get("amount")
                        try:
                            note = json.dumps(r.get("params"), sort_keys=True, default=str) if r.get("params") else ""
                        except (TypeError, ValueError):
                            note = ""
                        own = short(r.get("request_book") or "")     # an operator's own book: one uuid may be in two
                        entry["requests"].append({
                            "id": f"{dep}:request:{own + ':' if own else ''}{short(r['uuid'])}", "uuid": short(r["uuid"]),
                            **({"request_book": own, "operator": short(r.get("operator") or ""),
                                "rotated": bool(r.get("rotated"))} if own else {}),
                            "kind": short(r.get("kind")), "requester": short(r.get("requester") or ""),
                            "target": short(r.get("target") or ""),
                            "amount_mai": (int(amount) / 10**12) if isinstance(amount, int) else None,
                            "note": short(note), "status": short(r.get("status") or ""),
                            "created_at": short(r.get("created_at") or ""), "approvable": bool(r.get("approvable")),
                            "namespace": short(r.get("namespace") or ""), "no_project": bool(r.get("no_project"))})
                    else:
                        entry["joining"].append({
                            "id": f"{dep}:joining:{short(r['uuid'])}", "uuid": short(r["uuid"]),
                            "name": short(r.get("name") or ""), "address": short(r.get("address") or ""),
                            "created_at": short(r.get("created_at") or ""), "verified": bool(r.get("verified"))})
            archives.append(entry)
        return {"service": "archivist-console",
                "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "archives": archives}

    @staticmethod
    def _pending_seat_terms(got: Any, short: Callable, dep: str) -> dict:
        """The seat-terms lane (seat expiry X3) for the pending view: whether the custodian's stop switch holds it
        ("sweeps paused"), and each OVERDUE seat (still on an hour after its end), which waits for the custodian."""
        lane = got.get("seat_terms") if isinstance(got, dict) else None
        if not isinstance(lane, dict):
            return {"paused": False, "overdue": []}
        overdue = []
        for i in lane.get("overdue") or []:
            if isinstance(i, dict) and i.get("id"):
                overdue.append({"id": f"{dep}:seat_term:{short(i['id'])}", "address": short(i.get("address") or ""),
                                "namespace": short(i.get("namespace") or ""), "ends_at": short(i.get("ends_at") or ""),
                                "since": short(i.get("raised_at") or ""), "last_error": short(i.get("last_error") or "")})
        out = {"paused": bool(lane.get("paused")), "overdue": overdue}
        if lane.get("paused") or lane.get("enabled") is False:
            out["note"] = short(lane.get("note") or "")
        return out

    def run_tool(self, dep: str, tool: str, params: dict, *, wait: float = 8.0,
                 timeout: Optional[float] = None) -> dict:
        """Start a toolbox run (the toolbox shares one already running for the same read) and wait a little for
        it. Raises ServicesError on a failure, or when it is still running. `timeout` bounds each `arann tool`
        call (the default is arann's own)."""
        kw = {} if timeout is None else {"timeout": timeout}
        started = self.arann.tool(dep, "run", tool, params=params, **kw)
        run_id = started.get("id") or ""
        end = time.monotonic() + wait
        while True:
            st = self.arann.tool(dep, "status", run_id, **kw)
            if st.get("state") == "done":
                return st.get("result") or {}
            if st.get("state") in ("failed", "parked"):     # parked: "waiting for sudo on the Archivist: act …"
                raise svcmod.ServicesError(st.get("error") or f"{tool} failed")
            if time.monotonic() >= end:
                raise svcmod.ServicesError(f"{tool} is still running; it shows here when you reload in a moment")
            time.sleep(1.0)

    def _node_join_act(self, dep: str, *, spec: str, rpc: str, bootnode: str, full: bool) -> actsmod.Act:
        """Run a node of someone else's chain here (F2.2c over `arann node join`). Nobody on this machine is
        that chain's custodian, so any identity this machine holds may confirm it: the act makes a folder
        and a node of THEIR chain on THIS machine, and signs nothing."""
        if not svcmod.DEPLOYMENT.match(dep or ""):
            raise svcmod.ServicesError("a name is lower-case letters, digits and '-', starting with a letter (up to 41)")
        if dep in svcmod.local_deployments(self.arann.home):
            raise svcmod.ServicesError(f"{dep} already exists on this machine; choose another name")
        argv = self.arann.node_join_argv(dep, spec=spec, rpc=rpc, bootnode=bootnode, full=full)
        allowed = frozenset(i["address"] for i in self.identities())
        kind = "full node (pruned state)" if full else "archive node (every block and every state)"
        title = f"Run a {('full' if full else 'archive')} node {dep}"
        lines = [f"Reads the chain's name, genesis and sudo from {rpc}, and refuses if the chainspec names a "
                 "different chain than their node runs (by name; the genesis itself is checked when the node "
                 "first starts). Nothing is written before those checks.",
                 f"Makes {os.path.join(self.arann.home, dep, 'arann')}: the chainspec byte for byte, a new p2p "
                 f"key, and a manifest for one service, an {kind}, with its own block of ports (the next free "
                 "block: `arann ports` lists them; Services shows its ports once it is made).",
                 f"Its bootnode is {bootnode}. It syncs from their network and is never a validator here.",
                 "Disk: an archive node keeps the whole chain and grows with it; a full node keeps recent state.",
                 "It does not start the node: start it from Services afterwards.",
                 "It signs nothing and writes nothing to any chain."]

        def run() -> str:
            self.arann.start_job(dep, "node-join", argv, on_end=lambda j, outcome: self.acts.record(
                act, act.confirmed_by, outcome, "" if outcome == "done" else f"exit {j.exit}"))
            return f"{title}: started. Its section appears on Services when it is ready."

        act = actsmod.Act(kind="chain.node-join", target=dep, title=title, lines=lines, run=run, command=argv,
                          needs_sign_in=True, allowed=allowed, back="/services", background=True)
        return act

    def _anyone_here(self) -> frozenset:
        """Every identity this machine holds: who may change what is only this console's own."""
        return frozenset(i["address"] for i in self.identities())

    def _watch_act(self, entry: dict) -> actsmod.Act:
        """Watch a chain: from then on this console calls the address given, so a sheet and a sign-in, as for forget."""
        name = entry["name"]

        def run() -> str:
            entries = src.watch_list(src.Reader(self.paths))     # read again: it may have changed since
            src.save_watch_list(self.paths, [x for x in entries if x["name"] != name] + [entry])
            return f"Watching {name}."
        return actsmod.Act(
            kind="watch.add", target=name, title=f"Watch {name}", run=run, back="/watching",
            needs_sign_in=True, local_ok=True, allowed=self._anyone_here(),
            lines=[f"Adds {name} to this console's own list ({self.paths.watch_file}), or replaces the entry of that name.",
                   f"From then on this console reads the chain at {', '.join(entry['rpc'])}.",
                   "Starts no node and writes nothing to any chain."])

    def _forget_act(self, name: str) -> actsmod.Act:
        """Stop watching a chain: this console's own list, so either sign-in here may do it."""
        def run() -> str:
            entries = src.watch_list(src.Reader(self.paths))     # read again: it may have changed since
            if not any(x["name"] == name for x in entries):
                return f"{name} was already off the watch list."
            src.save_watch_list(self.paths, [x for x in entries if x["name"] != name])
            return f"Stopped watching {name}. No node or chain was touched."
        return actsmod.Act(
            kind="watch.forget", target=name, title=f"Stop watching {name}", run=run, back="/watching",
            needs_sign_in=True, local_ok=True, allowed=self._anyone_here(),
            lines=[f"Removes {name} from this console's own list ({self.paths.watch_file}).",
                   "Starts or stops no node, deletes no data and writes nothing to any chain.",
                   "If another record on this machine also names the chain, it stays on the Watching page."])

    def _with_notice(self, path: str, notice: str) -> str:
        """`path` with an id that stands for `notice`. The words stay here: a page never shows words an address brought,
        because anyone can write an address."""
        key = secrets.token_urlsafe(9)
        with self._notice_lock:
            self._notices[key] = notice[:300]
            while len(self._notices) > 64:
                del self._notices[next(iter(self._notices))]
        return path + ("&" if "?" in path else "?") + "notice=" + key

    def _notice(self, query: Optional[dict]) -> str:
        with self._notice_lock:
            return self._notices.get((query or {}).get("notice", [""])[0], "")

    def _redirect(self, notice: str, back: str = "/chains") -> tuple[int, str, bytes, dict]:
        if not _BACK.fullmatch(back or ""):      # fullmatch: `$` alone would let "/x\n" through
            back = "/chains"
        return 303, "text/plain", b"", {"Location": self._with_notice(back, notice)}


def make_handler(app: Console):
    class Handler(BaseHTTPRequestHandler):
        server_version = "mnem-archivist-console"
        sys_version = ""

        def log_message(self, fmt, *args):   # quiet: one line per request, no headers or bodies
            if os.environ.get("MNEM_CONSOLE_LOG"):
                super().log_message(fmt, *args)

        def _send(self, status: int, ctype: str, body: bytes, extra: dict, *, head: bool = False) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            for k, v in {**SECURITY_HEADERS, **extra}.items():
                self.send_header(k, v)
            self.end_headers()
            if not head:
                self.wfile.write(body)

        def _intake(self, head: bool = False) -> None:
            n = 0
            if self.command == "POST":
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    n = -1
                if n < 0 or n > MAX_INTAKE_BODY:
                    self._send(413, "text/plain; charset=utf-8", b"too large", {})
                    return
            body = self.rfile.read(n) if n else b""
            try:
                status, hdrs, out = app.intake_proxy("GET" if head else self.command, self.path, body, self.headers)
            except Exception as ex:  # noqa: BLE001
                status, hdrs, out = 500, {"Content-Type": "text/plain; charset=utf-8"}, f"intake proxy: {type(ex).__name__}".encode()
            self.send_response(status)
            for k, v in {"Content-Type": "application/octet-stream", **hdrs}.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(out)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            if not head:
                self.wfile.write(out)

        def _refuse(self) -> bool:
            bad = gate(self.command, self.headers, port=app.port, path=urlsplit(self.path).path)
            if bad:
                self._send(bad[0], "text/plain; charset=utf-8", bad[1].encode(), {})
                return True
            return False

        def _dispatch_get(self, head: bool) -> None:
            if self._refuse():
                return
            parts = urlsplit(self.path)
            query = parse_qs(parts.query)
            if _cross_site(self.headers):
                query.pop("refresh", None)           # another site's link opens the page; it does not make it read again
            try:
                status, ctype, body, extra = app.get(parts.path, query, parse_cookies(self.headers.get("Cookie")),
                                                     page_key=self.headers.get("X-Page-Key") or "")
            except Exception as ex:  # noqa: BLE001 — a reader bug is a 500 page, never a crashed server
                status, ctype, body, extra = 500, "text/plain; charset=utf-8", f"console error: {type(ex).__name__}".encode(), {}
            self._send(status, ctype, body, extra, head=head)

        def _to_loopback(self, head: bool = False) -> None:
            """archivist.local is only a name to type: the console runs on 127.0.0.1 (see ARCHIVIST_HOST)."""
            path = self.path if self.path.startswith("/") and not self.path.startswith("//") else "/"
            self._send(302, "text/plain; charset=utf-8", b"", {"Location": f"http://127.0.0.1:{app.port}{path}"},
                       head=head)

        def do_GET(self):  # noqa: N802
            if is_intake_request(self.headers, port=app.port):
                return self._intake()
            if is_archivist_name(self.headers, port=app.port):
                return self._to_loopback()
            self._dispatch_get(False)

        def do_HEAD(self):  # noqa: N802
            if is_intake_request(self.headers, port=app.port):
                return self._intake(head=True)
            if is_archivist_name(self.headers, port=app.port):
                return self._to_loopback(head=True)
            self._dispatch_get(True)

        def do_POST(self):  # noqa: N802
            if is_intake_request(self.headers, port=app.port):
                return self._intake()
            if self._refuse():
                return
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = -1
            if n < 0 or n > MAX_BODY:
                self._send(413, "text/plain; charset=utf-8", b"form too large", {})
                return
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype != "application/x-www-form-urlencoded":
                self._send(415, "text/plain; charset=utf-8", b"forms only", {})
                return
            form = parse_qs(self.rfile.read(n).decode("utf-8", "replace"))
            parts = urlsplit(self.path)
            try:
                status, ctype, body, extra = app.post(parts.path, form, parse_cookies(self.headers.get("Cookie")))
            except Exception as ex:  # noqa: BLE001
                status, ctype, body, extra = 500, "text/plain; charset=utf-8", f"console error: {type(ex).__name__}".encode(), {}
            self._send(status, ctype, body, extra)

        def _not_allowed(self):
            if self._refuse():
                return
            self._send(405, "text/plain; charset=utf-8", b"method not allowed", {"Allow": "GET, HEAD, POST"})

        do_PUT = do_DELETE = do_PATCH = do_OPTIONS = _not_allowed  # noqa: N815

    return Handler


def serve(app: Console, host: str = "127.0.0.1") -> ThreadingHTTPServer:
    if host != "127.0.0.1":
        raise ValueError("the console binds to 127.0.0.1 only")
    srv = ThreadingHTTPServer((host, app.port), make_handler(app))
    srv.daemon_threads = True
    app.port = srv.server_address[1]          # port 0 → the one the OS chose; the Host gate checks it
    return srv
