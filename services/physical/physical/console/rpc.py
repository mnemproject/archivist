"""Read a Substrate node's state over JSON-RPC: HTTP(S) or WebSocket, stdlib only.

The console only ever READS, so this module only knows the safe methods it needs (`SAFE_METHODS`) and
refuses any other name before a byte leaves the machine. No `author_*`, no `system_peers`, no
`state_call`: nothing that could change a node or that an RPC behind `--rpc-methods safe` would refuse.

A `ws(s)://` endpoint gets a minimal RFC 6455 client (one connection per probe, every call on it in
turn); an `http(s)://` endpoint gets one POST per call. Every socket operation times out, AND each probe
has one wall-clock deadline (`PROBE_BUDGET`) checked inside every read loop.
"""
from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import os
import re
import socket
import ssl
import struct
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

SAFE_METHODS = frozenset({
    "system_chain", "system_health", "chain_getBlockHash", "chain_getHeader",
    "chain_getFinalizedHead", "state_getRuntimeVersion",
})
TIMEOUT = 4.0                         # one socket operation
PROBE_BUDGET = 8.0                    # one whole probe, wall clock: a node that trickles bytes or chatters
                                      # unrelated messages is cut off here, never allowed to hold a page
_MAX_UNRELATED = 64                   # messages without our id tolerated per call (subscriptions, junk)
_GENESIS_HEX = re.compile(r"^0x[0-9a-fA-F]{64}$")
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_MAX_FRAME = 4 * 1024 * 1024          # a header or a runtime version is a few KB; refuse anything absurd


class RpcError(Exception):
    pass


def is_private_endpoint(url: str) -> bool:
    """True for an endpoint on a private network address (10/8, 172.16/12, 192.168/16, fc00::/7) that
    is NOT this machine. The console never opens a tunnel; it says "not reachable from this machine"."""
    host = urlsplit(url).hostname or ""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_private and not ip.is_loopback


def _check_method(method: str) -> None:
    if method not in SAFE_METHODS:
        raise RpcError(f"method {method!r} is not one the console reads")


def _unwrap(reply: Any, method: str) -> Any:
    if not isinstance(reply, dict):
        raise RpcError(f"{method}: malformed reply")
    if reply.get("error"):
        err = reply["error"]
        msg = err.get("message") if isinstance(err, dict) else str(err)
        raise RpcError(f"{method}: {msg}")
    return reply.get("result")


# ── HTTP ──────────────────────────────────────────────────────────────────────────────────────────────

def _remaining(deadline: float, what: str) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise RpcError(f"{what}: node too slow (no answer within {PROBE_BUDGET:g} s)")
    return left


class HttpSession:
    def __init__(self, url: str, timeout: float = TIMEOUT, deadline: Optional[float] = None):
        self.url, self.timeout, self._id = url, timeout, 0
        self.deadline = deadline if deadline is not None else time.monotonic() + PROBE_BUDGET

    def call(self, method: str, params: Optional[list] = None) -> Any:
        _check_method(method)
        self._id += 1
        body = json.dumps({"jsonrpc": "2.0", "id": self._id, "method": method,
                           "params": params or []}).encode()
        req = urllib.request.Request(self.url, data=body, method="POST",
                                     headers={"Content-Type": "application/json"})
        try:
            left = _remaining(self.deadline, method)
            with urllib.request.urlopen(req, timeout=min(self.timeout, left)) as r:  # noqa: S310 — http(s) only
                raw = b""
                while len(raw) <= _MAX_FRAME:
                    _remaining(self.deadline, method)          # read1: one recv, so a trickle can't outlast it
                    chunk = r.read1(65536)
                    if not chunk:
                        break
                    raw += chunk
        except urllib.error.URLError as e:
            raise RpcError(f"{method}: {e.reason if hasattr(e, 'reason') else e}") from None
        except OSError as e:
            raise RpcError(f"{method}: {e}") from None
        if len(raw) > _MAX_FRAME:
            raise RpcError(f"{method}: reply too large")
        try:
            return _unwrap(json.loads(raw), method)
        except ValueError:
            raise RpcError(f"{method}: reply is not JSON") from None

    def close(self) -> None:
        pass


# ── WebSocket (RFC 6455, client side, text frames only) ───────────────────────────────────────────────

class WsSession:
    def __init__(self, url: str, timeout: float = TIMEOUT, deadline: Optional[float] = None):
        parts = urlsplit(url)
        self.timeout, self._id = timeout, 0
        self.deadline = deadline if deadline is not None else time.monotonic() + PROBE_BUDGET
        host = parts.hostname or ""
        port = parts.port or (443 if parts.scheme == "wss" else 80)
        path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        raw = None
        try:
            raw = socket.create_connection((host, port), timeout=min(timeout, _remaining(self.deadline, "connect")))
            if parts.scheme == "wss":
                raw = ssl.create_default_context().wrap_socket(raw, server_hostname=host)
        except OSError as e:
            if raw is not None:
                raw.close()
            raise RpcError(f"connect: {e}") from None
        self.sock = raw
        self.sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        host_hdr = host if parts.port is None else f"{host}:{port}"
        req = (f"GET {path} HTTP/1.1\r\nHost: {host_hdr}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
               f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
        try:
            self.sock.sendall(req.encode())
            head = b""
            while b"\r\n\r\n" not in head:
                self.sock.settimeout(min(self.timeout, _remaining(self.deadline, "connect")))
                chunk = self.sock.recv(4096)
                if not chunk:
                    raise RpcError("connect: closed during handshake")
                head += chunk
                if len(head) > 16384:
                    raise RpcError("connect: handshake too long")
        except (OSError, RpcError) as e:
            self.close()
            raise RpcError(str(e) if isinstance(e, RpcError) else f"connect: {e}") from None
        headers, _, rest = head.partition(b"\r\n\r\n")
        status_line = headers.split(b"\r\n", 1)[0].decode("latin-1")
        if status_line.split(" ")[1:2] != ["101"]:
            self.close()
            raise RpcError(f"connect: {status_line[:120]}")
        want = base64.b64encode(hashlib.sha1((key + _WS_GUID).encode()).digest()).decode()  # noqa: S324 — RFC 6455
        got = {k.strip().lower(): v.strip() for k, _, v in
               (ln.partition(":") for ln in headers.decode("latin-1").split("\r\n")[1:])}
        if got.get("sec-websocket-accept") != want:
            self.close()
            raise RpcError("connect: not a websocket endpoint (bad Sec-WebSocket-Accept)")
        self._buf = rest

    def _recv_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            self.sock.settimeout(min(self.timeout, _remaining(self.deadline, "read")))
            chunk = self.sock.recv(65536)
            if not chunk:
                raise RpcError("connection closed")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        mask = os.urandom(4)
        n = len(payload)
        if n < 126:
            hdr = struct.pack("!BB", 0x80 | opcode, 0x80 | n)
        elif n < 65536:
            hdr = struct.pack("!BBH", 0x80 | opcode, 0x80 | 126, n)
        else:
            hdr = struct.pack("!BBQ", 0x80 | opcode, 0x80 | 127, n)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(hdr + mask + masked)

    def _read_message(self) -> bytes:
        parts: list[bytes] = []
        total = 0
        while True:
            b0, b1 = self._recv_exact(2)
            fin, opcode, n = b0 & 0x80, b0 & 0x0F, b1 & 0x7F
            if n == 126:
                (n,) = struct.unpack("!H", self._recv_exact(2))
            elif n == 127:
                (n,) = struct.unpack("!Q", self._recv_exact(8))
            mask = self._recv_exact(4) if b1 & 0x80 else b""
            total += n
            if total > _MAX_FRAME:
                raise RpcError("reply too large")
            data = self._recv_exact(n)
            if mask:
                data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
            if opcode == 0x8:
                raise RpcError("connection closed by node")
            if opcode == 0x9:                       # ping → pong
                self._send_frame(0xA, data)
                continue
            if opcode == 0xA:
                continue
            parts.append(data)
            if fin:
                return b"".join(parts)

    def call(self, method: str, params: Optional[list] = None) -> Any:
        _check_method(method)
        self._id += 1
        want = self._id
        try:
            self._send_frame(0x1, json.dumps({"jsonrpc": "2.0", "id": want, "method": method,
                                              "params": params or []}).encode())
            for _ in range(_MAX_UNRELATED):
                msg = json.loads(self._read_message())
                if isinstance(msg, dict) and msg.get("id") == want:
                    return _unwrap(msg, method)
            raise RpcError(f"{method}: no reply among {_MAX_UNRELATED} messages")
        except OSError as e:
            raise RpcError(f"{method}: {e}") from None
        except ValueError:
            raise RpcError(f"{method}: reply is not JSON") from None

    def close(self) -> None:
        try:
            self.sock.close()
        except Exception:  # noqa: BLE001
            pass


def open_session(url: str, timeout: float = TIMEOUT):
    try:
        scheme = urlsplit(url).scheme
    except ValueError:
        raise RpcError("malformed endpoint") from None
    deadline = time.monotonic() + PROBE_BUDGET
    if scheme in ("http", "https"):
        return HttpSession(url, timeout, deadline)
    if scheme in ("ws", "wss"):
        return WsSession(url, timeout, deadline)
    raise RpcError(f"unsupported endpoint scheme {scheme!r}")


def _num(header: Any) -> Optional[int]:
    try:
        return int(header["number"], 16)
    except (TypeError, KeyError, ValueError):
        return None


def _dict(v: Any) -> dict:
    return v if isinstance(v, dict) else {}


def _int(v: Any) -> int:
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else 0


def _text(v: Any, n: int = 80) -> Optional[str]:
    return v[:n] if isinstance(v, str) and v else None


def probe(url: str, *, opener: Callable[[str], Any] = open_session) -> dict:
    """One reading of a node: {ok, error, chain, genesis, best, finalized, peers, syncing,
    spec_name, spec_version}. Never raises; an unreachable node is a reading too.

    A node's replies are untrusted: each is type-checked, and anything unexpected (a list where a dict
    belongs, a null, a reply nested deep enough to raise RecursionError) ends the reading with an error
    instead of reaching the page."""
    out: dict = {"url": url, "ok": False, "error": None}
    try:
        s = opener(url)
    except RpcError as e:
        out["error"] = str(e)
        return out
    except Exception as e:  # noqa: BLE001 — a reading, never a crash
        out["error"] = f"connect: {type(e).__name__}"
        return out
    try:
        out["chain"] = _text(s.call("system_chain"))
        health = _dict(s.call("system_health"))
        out["peers"] = _int(health.get("peers"))
        out["syncing"] = health.get("isSyncing") is True
        g = s.call("chain_getBlockHash", [0])
        out["genesis"] = g.lower() if isinstance(g, str) and _GENESIS_HEX.match(g) else None
        out["best"] = _num(s.call("chain_getHeader"))
        fin_hash = s.call("chain_getFinalizedHead")
        out["finalized"] = (_num(s.call("chain_getHeader", [fin_hash]))
                            if isinstance(fin_hash, str) and _GENESIS_HEX.match(fin_hash) else None)
        rv = _dict(s.call("state_getRuntimeVersion"))
        out["spec_name"] = _text(rv.get("specName"))
        out["spec_version"] = rv.get("specVersion") if isinstance(rv.get("specVersion"), int) else None
        if out["best"] is None:
            raise RpcError("chain_getHeader: no block number")
        out["ok"] = True
    except RpcError as e:
        out["error"] = str(e)
    except Exception as e:  # noqa: BLE001 — malformed reply: a reading, never a crash
        out["error"] = f"malformed reply ({type(e).__name__})"
    finally:
        s.close()
    return out
