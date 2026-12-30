"""The archive's door to the local network (docs/local-custodian-plan.md §6, D3).

Every other service of a local archive binds 127.0.0.1: the object store and the Datastore emulators have no
authentication at all, and the console and the toolbox are the custodian's. The door is the ONE process that
listens on the network, and only while the person has opened it (`arann door <dep> open`, which writes
`{data}/door/open`; the door re-reads it on every request). It passes exactly what a joiner's Reading Room needs:

    GET  /                                       the intake's discovery (which archive this is, how to join)
    /join/<dep>…, /info/<dep>, /restore/<dep>…   the intake's public routes, for THIS archive only
    /rpc                                         the chain node's RPC (WebSocket or POST), safe methods only,
                                                 re-checked here by name
    /index/…                                     the index's reads, and its signature-checked authorize routes;
                                                 the per-book listing routes only when the request is signed
    /media/<book>/objects…                       the media server's object routes (capability-gated by it); a
                                                 redirect into the content bucket is fetched here and streamed
    /store/…                                     an object-store URL ONLY when the index signed it through this
                                                 door (taken from the signed-URL fields of a successful authorize
                                                 answer, never from anything else), with the method it was signed
                                                 for, before it expires, and on an object path of this archive's
                                                 content bucket. The emulator checks no signature, so the door does.

Never: the console, the toolbox, the request processor, the intake's custodian routes, the emulators' own APIs.
Only from the local network (private, link-local and loopback addresses), only under the door's own names (a DNS
rebinding page is refused), and only on the network it was opened on: if this machine moves to another network
the door stops answering until it is opened again. The door holds no key and no token.

Its name on the network is `<dep>-archive.local`, published over mDNS to this machine's network address while it
runs (`<dep>.local` is each Reading Room's own name, so it is not reused)."""
from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import parse_qs, urlsplit

DEP = r"[a-z][a-z0-9-]{0,62}"
UUID = r"[0-9a-fA-F-]{8,64}"
KURI = r"[A-Za-z0-9_.:=+-]{1,256}"

#: the intake routes a joiner uses (the same set the console passes under intake.local, L0)
INTAKE_PUBLIC = (
    ("GET", re.compile(rf"/info/(?P<dep>{DEP})")),
    ("GET", re.compile(rf"/join/(?P<dep>{DEP})(/skill\.md|/[A-Za-z0-9-]{{1,64}})?")),
    ("POST", re.compile(rf"/join/(?P<dep>{DEP})")),
    ("POST", re.compile(rf"/restore/(?P<dep>{DEP})")),
    ("GET", re.compile(rf"/restore/(?P<dep>{DEP})/[A-Za-z0-9-]{{1,64}}")),
    # the address-kind lane: a signed ask and its poll (never `/address-kinds/pending` or `/respond`, which are the
    # custodian's, gated by the intake's token and not passed)
    ("POST", re.compile(rf"/address-kind/(?P<dep>{DEP})")),
    ("GET", re.compile(rf"/address-kind/(?P<dep>{DEP})/[A-Za-z0-9-]{{1,64}}")),
)
#: index routes open to anyone on the network: chain-public facts, and the authorize routes, which verify a chain
#: signature themselves. NOT the bare /authorize (the principal-trusting lane), /metrics, /acl/status,
#: /integrity/status, or any route not listed.
INDEX_PUBLIC = (
    ("GET", re.compile(r"/health")),
    ("GET", re.compile(rf"/books/{UUID}/(root_kuri|head)")),
    ("POST", re.compile(r"/books/versions")),            # the same fact as /root_kuri, for many books at once
    ("GET", re.compile(r"/principal-book")),
    ("GET", re.compile(r"/public/feed")),
    ("POST", re.compile(r"/authorize-(request|batch|prefix|write|write-prefix|write-batch)")),
    ("POST", re.compile(r"/presence-batch")),
)
#: index routes that list a book's paths: answered unsigned during the index's accept-both transition, so the door
#: passes them only with the signed X-Mnem-Token + X-Mnem-Delegation (which the index then checks)
INDEX_SIGNED = (
    ("GET", re.compile(rf"/books/{UUID}/(list|recent|row|folders)")),
    ("POST", re.compile(rf"/books/{UUID}/resolve")),
)
#: the authorize answers whose signed-URL fields are the ONLY source of /store URLs, and the method each signs
MINTING = {"/authorize-request": "GET", "/authorize-batch": "GET", "/authorize-write": "PUT",
           "/authorize-write-batch": "PUT"}
#: the media server's object routes (content/gateway_backend.py): every one is capability-gated by the media
#: server itself; the write ones answer 503 on a local node (writes go through the index's signed PUT)
MEDIA_PUBLIC = (
    ("GET", re.compile(rf"/{UUID}/objects/{KURI}")),
    ("POST", re.compile(rf"/{UUID}/objects(/batch|/put|/put-levels)?")),
)
MAX_BODY = 8 * 1024 * 1024 + 64 * 1024      # an object (PUT_OBJECT_MAX_BYTES) and a little framing
MAX_JSON_BODY = 1024 * 1024
MAX_MINTED = 20000                           # signed URLs remembered at once
MAX_MINTED_KEY = 2048                        # a signed object URL's path + query is a few hundred bytes
MAX_MINT_PER_ANSWER = 512                    # an authorize batch is at most 128 grants
MAX_TTL = 3600.0                             # never longer than an hour, whatever a URL says
MAX_RPC_FRAME = 4 * 1024 * 1024
MAX_SOCKETS = 32                             # concurrent RPC WebSockets: the node allows 100 in all
MAX_SOCKETS_PER_CLIENT = 4                   # so one device cannot take them all
#: response headers passed back from the services behind the door
PASS_HEADERS = ("location", "content-type", "cache-control", "content-security-policy", "x-content-type-options", "etag",
                "x-mnem-kuri", "content-range", "accept-ranges", "content-length", "last-modified")
#: request headers passed on (each is checked by the service it reaches)
FORWARD_HEADERS = ("content-type", "accept", "range", "if-none-match", "x-mnem-capability", "x-mnem-token",
                   "x-mnem-delegation", "x-mnem-invite", "content-md5", "x-goog-content-sha256", "x-goog-hash")
#: JSON-RPC methods passed to the node (prefixes), a second wall behind the node's own --rpc-methods safe
RPC_ALLOWED = ("chain_", "state_", "childstate_", "payment_", "chainHead_", "chainSpec_", "transaction_",
               "transactionWatch_", "archive_", "rpc_methods", "author_submitExtrinsic",
               "author_submitAndWatchExtrinsic", "author_unwatchExtrinsic", "author_pendingExtrinsics",
               "grandpa_roundState", "grandpa_proveFinality", "grandpa_subscribeJustifications",
               "grandpa_unsubscribeJustifications", "system_name", "system_version", "system_chain",
               "system_chainType", "system_properties", "system_health", "system_accountNextIndex",
               "system_syncState", "account_nextIndex")


def store_object(dep: str) -> "re.Pattern":
    """An object path in this archive's content bucket: `/<bucket>/<book>/<scheme>/<ab>/<cd>/<hash>`."""
    return re.compile(rf"/arann-{re.escape(dep)}-content/{UUID}/[a-z0-9]{{1,16}}/[0-9a-zA-Z]{{2}}/[0-9a-zA-Z]{{2}}"
                      r"/[0-9A-Za-z_-]{1,256}")


def route(method: str, path: str, dep: str, *, signed: bool = False) -> Optional[tuple[str, str]]:
    """(service, path behind it) for a request the door passes; None for everything else. Every pattern must
    match the WHOLE path (a trailing newline or anything else after it is refused)."""
    m = "GET" if method == "HEAD" else method
    if path == "/" and m == "GET":
        return "intake", "/"
    for verb, rx in INTAKE_PUBLIC:
        hit = rx.fullmatch(path)
        if hit and verb == m:
            return ("intake", path) if hit.group("dep") == dep else None
    if path.startswith("/index/"):
        rest = path[len("/index"):]
        if any(verb == m and rx.fullmatch(rest) for verb, rx in INDEX_PUBLIC):
            return "index", rest
        if signed and any(verb == m and rx.fullmatch(rest) for verb, rx in INDEX_SIGNED):
            return "index", rest
        return None
    if path.startswith("/media/"):
        rest = path[len("/media"):]
        return ("media", rest) if any(verb == m and rx.fullmatch(rest) for verb, rx in MEDIA_PUBLIC) else None
    if path.startswith("/store/") and m in ("GET", "PUT"):
        rest = path[len("/store"):]
        return ("store", rest) if store_object(dep).fullmatch(rest) else None
    if path == "/rpc" and m == "POST":
        return "rpc", "/"
    return None


class Minted:
    """The object-store URLs the index signed through this door, each until it expires. The emulator behind the
    door checks no signature, so a /store request passes only when its path and query are one of these."""

    def __init__(self, *, now: Callable[[], float] = time.monotonic):
        self._now, self._urls, self._lock = now, {}, threading.Lock()

    def add(self, path_and_query: str, method: str) -> bool:
        if len(path_and_query) > MAX_MINTED_KEY:
            return False
        q = parse_qs(urlsplit(path_and_query).query)
        if "X-Goog-Signature" not in q:
            return False
        try:
            ttl = float((q.get("X-Goog-Expires") or ["300"])[0])
        except ValueError:
            ttl = 300.0
        with self._lock:
            now = self._now()
            if len(self._urls) >= MAX_MINTED:
                self._urls = {k: v for k, v in self._urls.items() if v[0] > now}
                if len(self._urls) >= MAX_MINTED:
                    # still full of live URLs: forget the ones expiring soonest (a flood cannot lock others out
                    # for long; a forgotten URL is only re-authorized)
                    keep = sorted(self._urls.items(), key=lambda kv: kv[1][0])[MAX_MINTED // 10:]
                    self._urls = dict(keep)
            self._urls[path_and_query] = (now + min(max(ttl, 0.0), MAX_TTL), method)
            return True

    def ok(self, path_and_query: str, method: str) -> bool:
        """Only the exact URL, only before it expires, and only with the method it was signed for: a read URL
        can never PUT (overwrite) the object."""
        with self._lock:
            got = self._urls.get(path_and_query)
            if got is None or got[0] <= self._now():
                self._urls.pop(path_and_query, None)
                return False
            return got[1] == method


def signed_urls(answer: Any) -> list[tuple[str, dict, str]]:
    """The (field, holder, value) of each signed URL in an authorize answer: `redirect_url` / `put_url` at the
    top level or in `grants[*]`. Nothing else in an answer is ever taken as a URL to remember."""
    out = []
    holders = [answer] if isinstance(answer, dict) else []
    if isinstance(answer, dict) and isinstance(answer.get("grants"), list):
        holders += [g for g in answer["grants"] if isinstance(g, dict)]
    for h in holders:
        for field in ("redirect_url", "put_url"):
            if isinstance(h.get(field), str):
                out.append((field, h, h[field]))
    return out


class Rewriter:
    """Turns the signed object-store URLs of an authorize answer into this door's /store URLs, remembering each."""

    def __init__(self, store_base: str, minted: Minted, dep: str):
        self.base, self.minted, self.obj = store_base.rstrip("/"), minted, store_object(dep)

    def answer(self, body: Any, public: str, method: str) -> Any:
        for n, (field, holder, url) in enumerate(signed_urls(body)):
            if n >= MAX_MINT_PER_ANSWER or not url.startswith(self.base + "/"):
                continue
            rest = url[len(self.base):]
            if self.obj.fullmatch(urlsplit(rest).path) and self.minted.add(rest, method):
                holder[field] = f"{public.rstrip('/')}/store{rest}"
        return body


def rpc_allowed(text: str) -> bool:
    """Every call in a JSON-RPC message (or batch) names an allowed method."""
    try:
        msg = json.loads(text)
    except ValueError:
        return False
    calls = msg if isinstance(msg, list) else [msg]
    if not calls or len(calls) > 64:
        return False
    for c in calls:
        meth = c.get("method") if isinstance(c, dict) else None
        if not isinstance(meth, str) or not meth.startswith(RPC_ALLOWED):
            return False
    return True


def network_address() -> Optional[str]:
    """This machine's address on its local network (the interface the default route leaves by). Nothing is sent:
    a UDP connect only picks the route."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.0.2.1", 9))              # TEST-NET-1: never routed anywhere, never answered
        ip = s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()
    return None if ip.startswith("127.") else ip


def subnet_of(ip: Optional[str]) -> Optional[str]:
    """An address's /24, which the door takes as "this network" for its clients."""
    if not ip:
        return None
    try:
        return str(ipaddress.ip_network(f"{ip}/24", strict=False))
    except ValueError:
        return None


def gateway_mac() -> Optional[str]:
    """The hardware address of this machine's default gateway (the router): two networks with the same default
    subnet (a home and a café both on 10.0.0.0/24) still have different routers."""
    try:
        if sys.platform == "darwin":
            out = subprocess.run(["route", "-n", "get", "default"], capture_output=True, text=True, timeout=3).stdout
            gw = next((ln.split()[-1] for ln in out.splitlines() if ln.strip().startswith("gateway:")), None)
            if not gw:
                return None
            arp = subprocess.run(["arp", "-n", gw], capture_output=True, text=True, timeout=3).stdout
        else:
            out = subprocess.run(["ip", "route", "show", "default"], capture_output=True, text=True, timeout=3).stdout
            parts = out.split()
            gw = parts[parts.index("via") + 1] if "via" in parts else None
            if not gw:
                return None
            arp = subprocess.run(["ip", "neigh", "show", gw], capture_output=True, text=True, timeout=3).stdout
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return None
    m = re.search(r"\b([0-9a-fA-F]{1,2}(?::[0-9a-fA-F]{1,2}){5})\b", arp)
    return ":".join(x.zfill(2) for x in m.group(1).lower().split(":")) if m else None


def network_of(ip: Optional[str], router: Callable[[], Optional[str]] = gateway_mac) -> Optional[str]:
    """The network the door was opened ON, as it compares it: the address's /24 AND the router's hardware address.
    A new address on the same home network keeps the door open; another network, even one with the same default
    subnet, does not. Unknown is never "the same"."""
    sub, mac = subnet_of(ip), router() if ip else None
    return f"{sub} via {mac}" if sub and mac else None


def local_client(host: Optional[str], own: Optional[str] = None) -> bool:
    """A client on THIS local network: loopback, link-local, or an address in this machine's own subnet (`own`, its
    network address). Never a public address, nor a private one elsewhere (a container bridge, a VPN peer)."""
    try:
        a = ipaddress.ip_address((host or "").split("%")[0])
    except ValueError:
        return False
    if a.version == 6 and a.ipv4_mapped:
        a = a.ipv4_mapped
    if a.is_loopback or a.is_link_local:
        return True
    sub = subnet_of(own)
    return bool(sub) and a.version == 4 and a in ipaddress.ip_network(sub)


def public_name(dep: str) -> str:
    return f"{dep}-archive"


def mdns_command(name: str, port: int, address: str) -> Optional[list]:
    if sys.platform == "darwin" and shutil.which("dns-sd"):
        return ["dns-sd", "-P", name, "_http._tcp", "local", str(port), f"{name}.local", address]
    if shutil.which("avahi-publish"):
        return ["avahi-publish", "-a", "-R", f"{name}.local", address]
    return None


class Announcer:
    """Publishes `<dep>-archive.local` → this machine's network address while the door is open on that network,
    and withdraws it otherwise."""

    def __init__(self, dep: str, port: int, *, address: Callable[[], Optional[str]] = network_address,
                 spawn: Callable = None, command_for: Callable = mdns_command):
        self.name, self.port, self._address, self._command_for = public_name(dep), port, address, command_for
        self._spawn = spawn or (lambda argv: subprocess.Popen(argv, stdin=subprocess.DEVNULL,
                                                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        self._proc, self.published = None, None

    def tick(self, allowed: bool = True) -> Optional[str]:
        ip = self._address() if allowed else None
        alive = self._proc is not None and self._proc.poll() is None
        if ip == self.published and (alive or ip is None):
            return ip
        self.stop()
        argv = self._command_for(self.name, self.port, ip) if ip else None
        if argv:
            self._proc, self.published = self._spawn(argv), ip
        return self.published

    def stop(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self._proc.kill()
        self._proc, self.published = None, None


class Gate:
    """Whether the door is open right now: its marker exists, and this machine is still on the network it was
    opened on (`network` in the marker). Read on every request, so a closed door answers nothing even before its
    process is stopped."""

    def __init__(self, marker: Optional[str], *, address: Callable[[], Optional[str]] = network_address,
                 now: Callable[[], float] = time.monotonic, network: Callable[[Optional[str]], Optional[str]] = None):
        self.marker, self._address, self._now = marker, address, now
        self._network = network or network_of
        self._cache: tuple[float, Optional[str]] = (-1e9, None)

    def why_closed(self) -> Optional[str]:
        if self.marker is None:
            return None                          # tests: always open
        try:
            opened = json.loads(Path(self.marker).read_text() or "{}")
        except (OSError, ValueError):
            return "the door is closed"
        if self._now() - self._cache[0] > 10:
            self._cache = (self._now(), self._network(self._address()))
        now_on = self._cache[1]
        if not opened.get("network") or now_on != opened["network"]:
            return ("this machine is on another network than the one the door was opened on: open it again to "
                    "serve this one")
        return None


def endpoints(dep: str, port: int) -> dict:
    """What a joiner on the network is told (their join response): this door, by its network name."""
    base = f"http://{public_name(dep)}.local:{port}"
    return {"rpc": f"ws://{public_name(dep)}.local:{port}/rpc", "content_index": f"{base}/index",
            "media": f"{base}/media", "intake": base}


def create_app(*, dep: str, upstream: dict, port: int = 8074, minted: Optional[Minted] = None, client: Any = None,
               ws_connect: Optional[Callable] = None, gate: Optional[Gate] = None,
               address: Callable[[], Optional[str]] = network_address):
    """The door. `upstream`: {intake, index, media, store: http base URLs; rpc: the node's ws URL} — all on
    127.0.0.1. `client`: an httpx.AsyncClient (tests pass one over a transport)."""
    import httpx
    from starlette.applications import Starlette
    from starlette.background import BackgroundTask
    from starlette.requests import Request
    from starlette.responses import JSONResponse, Response, StreamingResponse
    from starlette.routing import Route, WebSocketRoute
    from starlette.websockets import WebSocket

    minted = minted or Minted()
    gate = gate or Gate(None)
    rewriter = Rewriter(upstream["store"], minted, dep)
    http = client or httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=5.0), follow_redirects=False)
    rpc_http = upstream["rpc"].replace("ws://", "http://", 1)
    obj = store_object(dep)
    sockets = asyncio.Semaphore(MAX_SOCKETS)
    per_client: dict = {}
    # the node allows 100 connections in all, which the archive's own services also use
    rpc_client = client or httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=5.0), follow_redirects=False,
                                              limits=httpx.Limits(max_connections=16, max_keepalive_connections=8))

    def hosts() -> set:
        names = {f"{public_name(dep)}.local", "localhost", "127.0.0.1"}
        ip = address()
        if ip:
            names.add(ip)
        return names

    def host_ok(host: str) -> bool:
        h = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
        return h.lower() in hosts()

    def origin_ok(origin: Optional[str]) -> bool:
        """No Origin (a program, a Reading Room), or this door itself (its name AND its port): a web page elsewhere,
        another port of this machine included, is refused."""
        if not origin:
            return True
        parts = urlsplit(origin)
        try:
            oport = parts.port or 80
        except ValueError:
            return False
        return parts.scheme == "http" and oport == port and (parts.hostname or "").lower() in hosts()

    def refuse(req_host: str, client_host: Optional[str], origin: Optional[str]) -> Optional[tuple[int, str]]:
        if not local_client(client_host, address()):
            return 403, "only the local network reaches this door"
        if not host_ok(req_host):
            return 421, "not a name of this door"
        if not origin_ok(origin):
            return 403, "not from a page of this door"
        closed = gate.why_closed()
        if closed:
            return 503, closed
        return None

    def public_base(req: Request) -> str:
        return f"http://{req.headers.get('host')}"

    async def read_body(req: Request, cap: int) -> Optional[bytes]:
        size = req.headers.get("content-length")
        if size is not None and (not size.isdigit() or int(size) > cap):
            return None
        out = bytearray()
        async for chunk in req.stream():
            out += chunk
            if len(out) > cap:
                return None
        return bytes(out)

    def streamed(r: Any, method: str, raw_bytes: bool = False) -> Response:
        headers = {k: v for k, v in r.headers.items() if k.lower() in PASS_HEADERS}
        if raw_bytes:
            # sealed objects, never a page: an uploaded HTML object must not run on the door's origin
            headers.update({"content-type": "application/octet-stream", "x-content-type-options": "nosniff",
                            "content-disposition": "attachment"})
        if method == "HEAD":
            return Response(b"", status_code=r.status_code, headers=headers, background=BackgroundTask(r.aclose))
        try:
            body = r.content                     # already read (an in-memory response): pass it as it is
        except httpx.ResponseNotRead:
            return StreamingResponse(r.aiter_raw(), status_code=r.status_code, headers=headers,
                                     background=BackgroundTask(r.aclose))
        headers.pop("content-length", None)
        return Response(body, status_code=r.status_code, headers=headers)

    async def door(req: Request) -> Response:
        bad = refuse(req.headers.get("host", ""), req.client.host if req.client else None, req.headers.get("origin"))
        if bad:
            return JSONResponse({"error": bad[1]}, status_code=bad[0])
        path, method = req.url.path, req.method
        signed = bool(req.headers.get("x-mnem-token") and req.headers.get("x-mnem-delegation"))
        hit = route(method, path, dep, signed=signed)
        if hit is None:
            return JSONResponse({"error": "not through this door"}, status_code=404)
        svc, rest = hit
        query = req.url.query
        target = rest + (f"?{query}" if query else "")
        if svc == "store" and not minted.ok(target, "GET" if method == "HEAD" else method):
            return JSONResponse({"error": "not a URL the index signed for this door, or it expired"}, status_code=403)
        body = b""
        if method in ("POST", "PUT"):
            got = await read_body(req, MAX_BODY if svc in ("store", "media") else MAX_JSON_BODY)
            if got is None:
                return JSONResponse({"error": "too large"}, status_code=413)
            body = got
        base = rpc_http if svc == "rpc" else upstream[svc]
        headers = {k: v for k, v in req.headers.items() if k.lower() in FORWARD_HEADERS}
        if svc == "intake":
            # the intake builds its links (skill.md, the join page) from the Host it is called by: this door's
            headers.update({"host": req.headers.get("host", ""), "x-forwarded-proto": "http"})
        if svc == "rpc":
            if not rpc_allowed(body.decode("utf-8", "replace")):
                return JSONResponse({"error": "that RPC method is not passed through this door"}, status_code=403)
        try:
            via = rpc_client if svc == "rpc" else http
            out = via.build_request(method, base.rstrip("/") + target, content=body or None, headers=headers)
            r = await via.send(out, stream=True)
        except (httpx.HTTPError, httpx.InvalidURL, ValueError) as e:
            return JSONResponse({"error": f"{svc} is not answering ({type(e).__name__})"}, status_code=502)
        loc = r.headers.get("location", "")
        if svc == "media" and 300 <= r.status_code < 400 and loc.startswith(upstream["store"].rstrip("/") + "/"):
            # the media server checked the capability and points at the object in the content bucket (unsigned,
            # on 127.0.0.1): the door fetches it and streams it, never handing out a bucket URL
            await r.aclose()
            inner = urlsplit(loc[len(upstream["store"].rstrip("/")):]).path     # the path only, never a query
            if not obj.fullmatch(inner):
                return JSONResponse({"error": "the media server pointed outside this archive's objects"},
                                    status_code=502)
            fwd = {k: v for k, v in headers.items() if k in ("range", "if-none-match")}
            try:
                r = await http.send(http.build_request("GET", upstream["store"].rstrip("/") + inner, headers=fwd),
                                    stream=True)
            except httpx.HTTPError as e:
                return JSONResponse({"error": f"the object store is not answering ({type(e).__name__})"},
                                    status_code=502)
            return streamed(r, method, raw_bytes=True)
        if loc and not (loc.startswith("/") and not loc.startswith("//")) and not loc.startswith(public_base(req) + "/"):
            await r.aclose()                     # a redirect naming anything but this door (127.0.0.1) is not passed
            return JSONResponse({"error": f"{svc} answered a redirect the door does not pass"}, status_code=502)
        if svc == "index" and rest in MINTING and 200 <= r.status_code < 300:
            raw = await r.aread()
            await r.aclose()
            try:
                answer = rewriter.answer(json.loads(raw), public_base(req), MINTING[rest])
                raw = json.dumps(answer).encode()
            except ValueError:
                pass
            return Response(raw, status_code=r.status_code, media_type="application/json")
        return streamed(r, method, raw_bytes=svc in ("store", "media"))

    async def rpc_ws(ws: WebSocket) -> None:
        who = ws.client.host if ws.client else None
        bad = refuse(ws.headers.get("host", ""), who, ws.headers.get("origin"))
        if bad or sockets.locked() or per_client.get(who, 0) >= MAX_SOCKETS_PER_CLIENT:
            await ws.close(code=1008)
            return
        per_client[who] = per_client.get(who, 0) + 1
        try:
            await serve_ws(ws)
        finally:
            per_client[who] -= 1
            if per_client[who] <= 0:
                per_client.pop(who, None)

    async def serve_ws(ws: WebSocket) -> None:
        async with sockets:
            await ws.accept()
            if ws_connect is not None:
                connect = ws_connect
            else:
                import websockets
                connect = lambda: websockets.connect(upstream["rpc"], max_size=MAX_RPC_FRAME)  # noqa: E731
            try:
                async with connect() as node:
                    async def down() -> None:
                        async for msg in node:
                            if isinstance(msg, bytes):
                                await ws.send_bytes(msg)
                            else:
                                await ws.send_text(msg)

                    async def up() -> None:
                        while True:
                            msg = await ws.receive()
                            if msg.get("type") == "websocket.disconnect":
                                return
                            data = msg.get("text")
                            if data is None and msg.get("bytes") is not None:
                                data = msg["bytes"].decode("utf-8", "replace")
                            if data is None or len(data) > MAX_RPC_FRAME or not rpc_allowed(data):
                                return               # a method the door does not pass ends the connection
                            await node.send(data)
                    tasks = [asyncio.create_task(down()), asyncio.create_task(up())]
                    _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                    for t in pending:
                        t.cancel()
            except Exception:  # noqa: BLE001 — a dropped node connection closes this one, never the door
                pass
            try:
                await ws.close()
            except Exception:  # noqa: BLE001
                pass

    async def healthz(req: Request) -> Response:
        from content.build_info import health_fields
        return JSONResponse({"ok": True, **health_fields("door")})

    async def version(req: Request) -> Response:
        """What build this door runs (auto-update plan S1): the door's own, never a service behind it."""
        from content.build_info import version_body
        return JSONResponse(version_body("door"))

    return Starlette(routes=[
        Route("/healthz", healthz, methods=["GET"]),
        Route("/version", version, methods=["GET"]),
        WebSocketRoute("/rpc", rpc_ws),
        Route("/{path:path}", door, methods=["GET", "HEAD", "POST", "PUT"]),
    ])


def live_app():  # pragma: no cover — wired by local.yaml
    dep, port = os.environ["DOOR_DEPLOYMENT"], int(os.environ["DOOR_PORT"])
    upstream = {k: os.environ[f"DOOR_{k.upper()}"] for k in ("intake", "index", "media", "store", "rpc")}
    gate = Gate(os.environ["DOOR_MARKER"])
    announcer = Announcer(dep, port)

    def keep_announcing() -> None:
        while True:
            try:
                announcer.tick(allowed=gate.why_closed() is None)
            except Exception:  # noqa: BLE001 — no responder: the door still answers its address
                pass
            time.sleep(30)
    threading.Thread(target=keep_announcing, name="door mdns", daemon=True).start()
    return create_app(dep=dep, upstream=upstream, port=port, gate=gate)
