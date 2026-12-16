#!/usr/bin/env python3
"""The custodian's LOCAL TICK DISPATCHER — the receiving half of the wake plane.

The chain watcher is a dumb sensor: with `--wake-webhook` it POSTs one canonical tick
(`{"channel_id", "label", "root"}`) for ANY in-scope channel's anchor. THIS process is where
deployment knowledge lives: the routes file says what each channel IS, and the dispatcher routes the
tick to the right PROCESSOR — the request processor's `/tick`, a code-redeploy processor, whatever a
future route names — or IGNORES it (logged; an ignore is a successful handling, not an error, so the
watcher never retries it). The watcher senses, the dispatcher decides, the processors act — none of
them is the intelligence tier (that stays in the scheduled request loop; a tick only says "look now").

  wake-dispatch.py --routes routes.json --port 8071          # 127.0.0.1 only — a local plane

The routes file (re-read on every tick, so edits are live — the watchlist-reload spirit):

  {"routes": [
     {"channel_id": 4,  "kind": "request-book", "forward": "http://127.0.0.1:8070/tick"},
     {"channel_id": 2,  "kind": "request-book", "forward": "http://127.0.0.1:8070/tick"},
     {"channel_id": 15, "kind": "code-book",    "cmd": ["ops/rebuild-cycle.py", "--app", "loops",
                                                        "--root", "{root}"]}
   ]}

Route kinds: `forward` re-POSTs the SAME payload to the named processor and mirrors its status back
(a non-2xx makes the watcher's delivery retry — the dispatcher is an honest relay, never a swallow);
`cmd` spawns the argv with `{channel_id}`/`{root}`/`{label}` substituted, fire-and-forget (the spawned
processor owns its own outcome — a rebuild's gates live in `decide_redeploy`, not here). A channel
with NO route is ignored with a log line. `GET /healthz` reports `{ok, routes}` for supervision.

Hand-write the routes file today; render it from the inventory book's records tomorrow
(config-in-inventory, docs/kilai-treebook-design.md slice B) — the book stays the source of truth for
what each channel is."""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def _log(msg: str) -> None:
    print(f"[wake-dispatch] {msg}", flush=True)


def load_routes(path: str) -> dict:
    """`{channel_id: route-row}` from the routes file. A row carries ONE action: `forward` or `cmd`."""
    with open(path, encoding="utf-8") as f:
        doc = json.load(f)
    out: dict[int, dict] = {}
    for row in doc.get("routes") or []:
        if row.get("forward") or row.get("cmd"):   # a row with no action routes nowhere — skip it
            out[int(row["channel_id"])] = row
    return out


def decide(payload: dict, routes: dict) -> tuple:
    """The routing decision, pure: `("forward", url)` | `("spawn", argv)` | `("ignore", None)`.
    `cmd` argv elements get `{channel_id}` / `{root}` / `{label}` substituted (render_hook's rule)."""
    try:
        cid = int(payload.get("channel_id"))
    except (TypeError, ValueError):
        return ("ignore", None)
    row = routes.get(cid)
    if row is None:
        return ("ignore", None)
    if row.get("forward"):
        return ("forward", str(row["forward"]))
    subs = {"channel_id": str(cid), "root": str(payload.get("root") or ""),
            "label": str(payload.get("label") or "")}
    return ("spawn", [str(a).format(**subs) for a in row["cmd"]])


def forward_tick(url: str, body: bytes) -> int:
    """Relay the tick payload verbatim; the downstream status is the dispatcher's answer."""
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"},
                                 method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return getattr(resp, "status", 200)
    except urllib.error.HTTPError as e:
        return e.code
    except Exception as e:  # noqa: BLE001 — downstream unreachable: the watcher's retry handles it
        _log(f"forward to {url} failed: {e}")
        return 502


def handle_tick(body: bytes, routes: dict, *, forward=forward_tick, spawn=subprocess.Popen) -> int:
    """One tick, one decision, one status — the seam tests drive. 200 = handled (incl. ignore);
    the downstream's status when forwarding (an honest relay); 400 = not a tick at all."""
    try:
        payload = json.loads(body)
        assert isinstance(payload, dict)
    except Exception:  # noqa: BLE001 — malformed body: reject, don't guess
        return 400
    action, arg = decide(payload, routes)
    label = payload.get("label") or payload.get("channel_id")
    if action == "ignore":
        _log(f"ignored tick for channel {payload.get('channel_id')} ({label}): no route")
        return 200
    if action == "forward":
        status = forward(arg, body)
        _log(f"forwarded tick for channel {payload.get('channel_id')} ({label}) → {arg}: {status}")
        return status
    _log(f"spawn for channel {payload.get('channel_id')} ({label}): {' '.join(arg)}")
    spawn(arg)                       # fire-and-forget: the processor owns its own outcome
    return 200


def main() -> int:
    ap = argparse.ArgumentParser(description="Route watcher wake ticks to local processors.")
    ap.add_argument("--routes", required=True, help="the routes JSON (re-read on every tick)")
    ap.add_argument("--port", type=int, default=8071)
    ap.add_argument("--host", default="127.0.0.1",
                    help="bind address — keep it loopback; the wake plane is local by design")
    args = ap.parse_args()

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802 — BaseHTTPRequestHandler's contract
            if self.path.rstrip("/") != "/tick":
                self.send_response(404)
                self.end_headers()
                return
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            try:
                routes = load_routes(args.routes)
            except Exception as e:  # noqa: BLE001 — a broken routes file must be LOUD, not a 200
                _log(f"routes file unreadable ({e}); tick rejected")
                self.send_response(500)
                self.end_headers()
                return
            status = handle_tick(body, routes)
            self.send_response(status)
            self.end_headers()

        def do_GET(self):  # noqa: N802
            if self.path.rstrip("/") != "/healthz":
                self.send_response(404)
                self.end_headers()
                return
            try:
                n = len(load_routes(args.routes))
                body = json.dumps({"ok": True, "routes": n}).encode()
            except Exception as e:  # noqa: BLE001
                body = json.dumps({"ok": False, "error": str(e)}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_a):   # our _log lines carry the signal; silence the access log
            return

    load_routes(args.routes)          # fail fast on a broken file at boot, not on the first tick
    srv = ThreadingHTTPServer((args.host, args.port), _Handler)
    _log(f"listening on {args.host}:{args.port}, routes from {args.routes}")
    srv.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
