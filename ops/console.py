#!/usr/bin/env python3
"""The Archivist chain console: a local web console over every chain this machine knows.

    ops/console.py serve [--port 8000]      # http://127.0.0.1:8000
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

from physical.console import model, server  # noqa: E402
from physical.console import sources as src  # noqa: E402
from physical.local_units import launchctl_units  # noqa: E402


def _units() -> dict:
    return launchctl_units(("com.mnem.", model.SHELF_WATCHER_LABEL))


def cmd_serve(a) -> int:
    import signal
    import time as _time

    from physical.console import mdns
    app = server.Console(src.Paths.from_env(), port=a.port, units=_units, repo_root=ROOT)
    srv = server.serve(app)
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
    s.set_defaults(fn=cmd_serve)
    n = sub.add_parser("snapshot")
    n.add_argument("--json", action="store_true")
    n.add_argument("--retired", action="store_true", help="include abandoned/superseded deployments")
    n.set_defaults(fn=cmd_snapshot)
    a = p.parse_args(argv)
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main())
