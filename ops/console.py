#!/usr/bin/env python3
"""The Archivist chain console: a local web console over every chain this machine knows.

    ops/console.py serve [--port 8000]      # http://127.0.0.1:8000
    ops/console.py open [--port 8000]       # start it if it is not running, and open it signed in (`arann ui`)
    ops/console.py snapshot [--json]        # the same picture, in the terminal

Plan of record: docs/chain-console-plan.md. It reads deployment records, the tapping shelf and live RPC
(safe methods only); it never reads key material and never writes to a chain. It changes this machine only
through a confirmation sheet: its own watch list (~/.mnem-archivist/console/chains.json), and (F5) starting
and stopping arann's services by calling the arann CLI, which needs a mnempass sign-in (F2.1). Every act is
logged in ~/.mnem-archivist/console/acts.jsonl.

Since 2026-12-07 it is the minimal Archivist UI: Overview, Services and the chain pages. The custodian's pages
(members, requests, books, people, secrets) moved to the custodian console (mnem cloud); their old routes answer
410.

Run it with arann's venv (`services/arann/.venv/bin/python ops/console.py serve`) for sign-in, or with the
physical service's venv for the read pages alone (it lacks substrate-interface, which sign-in needs).
"""
from __future__ import annotations

import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "services", "physical"))

from physical.console import locallink, model, server  # noqa: E402
from physical.console import sources as src  # noqa: E402
from physical.local_units import launchctl_units  # noqa: E402


def _units() -> dict:
    return launchctl_units(("com.mnem.", model.SHELF_WATCHER_LABEL))


def cmd_serve(a) -> int:
    import signal
    import time as _time

    from physical.console import mdns
    app = server.Console(src.Paths.from_env(), port=a.port, units=_units, repo_root=ROOT)
    try:
        srv = server.serve(app)
    except OSError as e:
        print(f"the Archivist page could not use port {a.port} ({e.strerror or type(e).__name__})", file=sys.stderr)
        return 1
    app.claim_port(by_ui=a.by_ui)            # only the server that holds the port leaves its key
    pub = None if a.no_mdns else mdns.Publisher(app.port)

    def _stop(*_a):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, _stop)     # a plain `kill` stops the name publishers too
    print(f"Archivist console: http://127.0.0.1:{app.port}/  (ctrl-c to stop)", flush=True)
    try:
        if pub is not None:
            pub.publish()
            _time.sleep(0.5)                 # a responder that cannot start exits at once: check, then say
            names = pub.publish([])          # (publishes nothing new; returns those still running)
            if "intake" in names:
                print(f"  local intakes on this computer: http://intake.local:{app.port}/join/<archive>; "
                      f"archivist.local:{app.port} opens this console", flush=True)
            else:
                print("  (no mDNS responder here: intake.local and archivist.local are not published)", flush=True)
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if pub is not None:
            pub.stop()
        srv.server_close()
    return 0


def _listening(port: int) -> bool:
    import socket
    try:
        socket.create_connection(("127.0.0.1", port), timeout=2).close()
    except OSError:
        return False
    return True


def _alive(console_dir: str, port: int) -> "dict | None":
    """What this person's Archivist page on the port says of itself, proven; {} when something else holds the port; None
    when nothing does."""
    import secrets
    import urllib.request
    if not _listening(port):
        return None
    key, nonce = locallink.read_key(console_dir, port), secrets.token_hex(16)
    if not key:
        return {}
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))      # never through a proxy
        with opener.open(f"http://127.0.0.1:{port}/api/alive?nonce={nonce}", timeout=5) as r:
            got = json.loads(r.read(4096))
    except Exception:  # noqa: BLE001 — anything but the right answer is not our page
        return {}
    return got if locallink.is_alive(key, port, nonce, got) else {}


def _start(console_dir: str, port: int) -> bool:
    """Start the page in the background (it outlives this terminal) and wait until it answers."""
    import subprocess
    import time
    os.makedirs(console_dir, mode=0o700, exist_ok=True)
    fd = os.open(os.path.join(console_dir, "page.log"), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a") as log:
        p = subprocess.Popen([sys.executable, os.path.abspath(__file__), "serve", "--by-ui", "--port", str(port)],
                             stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True, cwd=ROOT)
    end = time.monotonic() + 20
    while time.monotonic() < end:
        if _alive(console_dir, port):
            return True
        if p.poll() is not None:
            return False
        time.sleep(0.2)
    return False


def _stop_older(port: int, pid: int) -> bool:
    """End a page that `arann ui` started and that has just proven its process id, and wait until the port is free."""
    import signal
    import time
    os.kill(pid, signal.SIGTERM)
    end = time.monotonic() + 10
    while time.monotonic() < end:
        if not _listening(port):
            return True
        time.sleep(0.1)
    return False


def cmd_open(a) -> int:
    """`arann ui`. The link it opens works once, for two minutes, on this computer only; it is not printed unless asked."""
    import time
    import webbrowser
    from pathlib import Path
    console_dir = os.path.join(src.Paths.from_env().archivist, "console")
    state = _alive(console_dir, a.port)
    if state and state["version"] != locallink.code_version():      # the code moved since it started (an update)
        if not state["by_ui"]:
            print("The Archivist page that is running is from before the last update. You started it yourself, so stop it "
                  "yourself, then run `arann ui` again.", file=sys.stderr)
        elif state["busy"]:
            print("The Archivist page that is running is from before the last update. It is busy now: run `arann ui` again "
                  "when that is done, and the new page starts.", file=sys.stderr)
        elif _stop_older(a.port, state["pid"]):
            state = None
        else:
            print("The Archivist page from before the last update did not stop. Try `arann ui` again in a moment.",
                  file=sys.stderr)
            return 1
    if state == {}:
        print(f"Another program, or an older Archivist page, is using port {a.port}. Stop it, or choose another port:\n"
              f"  arann ui --port {a.port + 1}", file=sys.stderr)
        return 1
    if state is None and not _start(console_dir, a.port):
        print(f"The Archivist page did not start. The reason is at the end of {os.path.join(console_dir, 'page.log')}",
              file=sys.stderr)
        return 1
    token = locallink.mint(console_dir, a.port, clock=time.time)
    if a.print_link:
        print(f"Open this in a browser on this computer within 2 minutes. It works once:\n  "
              f"{locallink.url(a.port, token)}")
        return 0
    by_hand = ("To get a link to open yourself:\n  arann ui --print-link"
               + ("" if a.port == 8000 else f" --port {a.port}"))
    page = locallink.opener(console_dir, a.port, token)
    try:
        if not webbrowser.open(Path(page).as_uri()):  # ship-closure: optional (a private page this command wrote a line above, never a repo file)
            print(f"No browser could be opened. {by_hand}", file=sys.stderr)
            return 1
        end = time.monotonic() + locallink.TTL
        while time.monotonic() < end and locallink.waiting(console_dir, token):
            time.sleep(0.25)
        if locallink.waiting(console_dir, token):
            print(f"The browser did not open the page. {by_hand}", file=sys.stderr)
            return 1
    finally:
        os.unlink(page)
    print(f"The Archivist is open in your browser: http://127.0.0.1:{a.port}/")
    return 0


def cmd_snapshot(a) -> int:
    snap = model.snapshot(src.Paths.from_env(), model.Prober(), units=_units, show_retired=a.retired)
    if a.json:
        print(json.dumps(snap, indent=2, default=str))
        return 0
    print(f"{snap['machine']}  read {snap['read_at']}")
    print(f"{'chain':24} {'role here':28} {'health':9} {'best':>10} {'final':>10} {'peers':>5}")
    for c in snap["chains"]:
        print(f"{c['name'][:24]:24} {', '.join(c['roles_here'])[:28]:28} {c['status']:9} "
              f"{c['best'] if c['best'] is not None else '—':>10} "
              f"{c['finalized'] if c['finalized'] is not None else '—':>10} "
              f"{c['peers'] if c['peers'] is not None else '—':>5}")
    for b in snap["backups"]:
        print(f"  {b['series_id']}: {b['headline']}")
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve")
    s.add_argument("--port", type=int, default=8000)
    s.add_argument("--no-mdns", action="store_true", help="do not publish archivist.local and intake.local")
    s.add_argument("--by-ui", action="store_true", help=argparse.SUPPRESS)      # `open` started it, so it may restart it
    s.set_defaults(fn=cmd_serve)
    o = sub.add_parser("open")
    o.add_argument("--port", type=int, default=8000)
    o.add_argument("--print-link", action="store_true", help="print the one-time link instead of opening a browser")
    o.set_defaults(fn=cmd_open)
    n = sub.add_parser("snapshot")
    n.add_argument("--json", action="store_true")
    n.add_argument("--retired", action="store_true", help="include abandoned/superseded deployments")
    n.set_defaults(fn=cmd_snapshot)
    a = p.parse_args(argv)
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main())
