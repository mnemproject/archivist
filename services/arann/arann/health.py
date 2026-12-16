"""Health probes: is a declared service answering?"""
from __future__ import annotations

import http.client
import json
import socket
import time
import urllib.error
import urllib.request
from typing import Callable, Optional

from .manifest import Health

Probe = Callable[[Health], bool]


def probe(health: Optional[Health], *, timeout: float = 2.0) -> bool:
    """True when the service answers. An HTTP reply below 500 counts (the emulators answer their root
    with 200 or 404, both of which mean "up"); a TCP probe only needs the port to accept."""
    if health is None:
        return False
    if health.rpc:
        return rpc_answers(health.rpc, timeout=max(timeout, RPC_TIMEOUT))
    if health.http:
        try:
            with urllib.request.urlopen(health.http, timeout=timeout) as r:
                return r.status < 500
        except urllib.error.HTTPError as e:
            return e.code < 500
        except (urllib.error.URLError, OSError, ValueError):
            return False
    host, _, port = (health.tcp or "").rpartition(":")
    try:
        with socket.create_connection((host or "127.0.0.1", int(port)), timeout=timeout):
            return True
    except (OSError, ValueError):
        return False


RPC_TIMEOUT = 5.0     # the request crosses a whole IAP tunnel to the node: give it more than a local port


def rpc_answers(url: str, *, timeout: float = RPC_TIMEOUT) -> bool:
    """True when a JSON-RPC node behind `url` answers `system_health` with a result: the request crosses the
    whole path (a tunnel included), so a port that only accepts is not enough."""
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "system_health", "params": []}).encode()
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 (a local address from the manifest)
            reply = json.loads(r.read(65536) or b"{}")
        return isinstance(reply, dict) and "result" in reply
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException):
        return False


def wait_healthy(health: Optional[Health], *, timeout: float, interval: float = 0.25,
                 check: Probe = probe, alive: Callable[[], bool] = lambda: True,
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep) -> bool:
    """Poll until healthy, the deadline passes, or `alive()` says the process already died."""
    deadline = clock() + timeout
    while True:
        if check(health):
            return True
        if not alive() or clock() >= deadline:
            return False
        sleep(interval)


def port_in_use(port: int, host: str = "127.0.0.1") -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex((host, port)) == 0
