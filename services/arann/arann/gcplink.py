"""The link from this machine's node to a cloud node (hybrid H3b, docs/hybrid-mode-plan.md §3).

A cloud node made by `arann apply --role` allows P2P only from Google's IAP range, so nothing can reach it except a
tunnel the person's own login opens. This machine DIALS OUT: an IAP tunnel `127.0.0.1:<port> -> VM:30333`, and the
local chain node told to keep a reserved connection to `/ip4/127.0.0.1/tcp/<port>/p2p/<the VM's peer id>`. A p2p
connection carries blocks both ways, so the VM syncs from this machine through it.

What this module does, and no more:
  make()      read the VM's serial console for its peer id (`peer id: …`, which node.sh prints at boot; no RPC, no
              SSH), and write `$data/gcp/link.json`: names, a port and a public peer id. No key, no secret.
  overlay()   the deployment as it runs: one more local unit, `gcp-p2p-tunnel` (the gcloud tunnel, restarted when
              dead, with the account the link was made under), as `gcpplace.overlay` does for the RPC tunnel.
  node_args() the chain service's command line gets `--reserved-nodes <that address>` (launch.prepared).
  remove()    the record deleted; the next start of the chain has no peer, the tunnel unit is gone.

It never creates a GCP resource, never signs, never reads a key. The chain service picks the new argument up at its
next start; a running node is not touched.
"""
from __future__ import annotations

import dataclasses
import json
import re
from pathlib import Path
from typing import Callable, Optional

from . import gcpnode
from .manifest import Health, Manifest, Service

FORMAT = "arann-gcp-link/1"
RECORD = Path("gcp") / "link.json"
UNIT = "gcp-p2p-tunnel"
VM_P2P_PORT = 30333
PEER_ID = re.compile(r"\b(12D3Koo[1-9A-HJ-NP-Za-km-z]{40,60}|Qm[1-9A-HJ-NP-Za-km-z]{44})\b")
_PEER_LINE = re.compile(r"peer id:\s*(\S+)")
Run = Callable[[list], tuple]


class LinkError(ValueError):
    """The link cannot be made, or its record is unreadable."""


def path(data: Path) -> Path:
    return Path(data) / RECORD


def read(data: Path) -> Optional[dict]:
    p = path(data)
    if not p.exists():
        return None
    try:
        body = json.loads(p.read_text())
    except (OSError, ValueError) as e:
        raise LinkError(f"cannot read {p}: {e}") from None
    ok = (isinstance(body, dict) and body.get("format") == FORMAT and isinstance(body.get("vm"), str)
          and isinstance(body.get("node"), int) and isinstance(body.get("zone"), str)
          and isinstance(body.get("project"), str) and isinstance(body.get("gcloud"), str)
          and isinstance(body.get("local_port"), int) and not isinstance(body.get("local_port"), bool)
          and 1024 <= body["local_port"] <= 65535
          and isinstance(body.get("peer_id"), str) and PEER_ID.fullmatch(body["peer_id"]))
    if not ok:
        raise LinkError(f"{p} is not arann's record of its link to a cloud node")
    return body


def address(rec: dict) -> str:
    return f"/ip4/127.0.0.1/tcp/{rec['local_port']}/p2p/{rec['peer_id']}"


def default_port(m: Manifest) -> int:
    """The chain's own p2p port plus 10000 (30333 -> 40333, as the move's tunnel uses): moves with the deployment's
    port block, so two deployments on one machine do not share it."""
    svc = m.service("chain")
    p2p = svc.ports[1] if len(svc.ports) > 1 else VM_P2P_PORT
    return p2p + 10000


def tunnel_argv(rec: dict) -> tuple[str, ...]:
    return (rec["gcloud"], "compute", "start-iap-tunnel", rec["vm"], str(VM_P2P_PORT),
            f"--local-host-port=127.0.0.1:{rec['local_port']}", "--zone", rec["zone"], "--project", rec["project"])


def serial_argv(gcloud: str, entry: dict, project: str) -> list[str]:
    """The one read `make` does against GCP: the VM's serial console (output only; it changes nothing)."""
    return [gcloud, "compute", "instances", "get-serial-port-output", entry["vm"], "--zone", entry["zone"],
            "--project", project]


def peer_from_serial(text: str) -> Optional[str]:
    """The LAST `peer id: <id>` the node's boot script printed (a VM rebooted onto the same node-key prints the same)."""
    found = [m.group(1) for m in _PEER_LINE.finditer(text) if PEER_ID.fullmatch(m.group(1))]
    return found[-1] if found else None


def plan(m: Manifest, *, node: Optional[int], local_port: Optional[int], gcloud: str,
         in_use: Callable[[int], bool] = None) -> dict:
    """What `make` would read and write, with no call: the entry, the argv, the port."""
    rec = gcpnode.read(m.data)
    if not rec or not rec["nodes"]:
        raise LinkError(f"{m.deployment} has no cloud node recorded (arann apply {m.deployment} --role validator|node first)")
    nodes = rec["nodes"]
    if node is None:
        if len(nodes) != 1:
            raise LinkError(f"{m.deployment} has cloud nodes {', '.join(str(e['node']) for e in nodes)}; say which: --node N")
        entry = nodes[0]
    else:
        entry = next((e for e in nodes if e["node"] == node), None)
        if entry is None:
            raise LinkError(f"node {node} is not a recorded cloud node of {m.deployment}")
    chain = m.service("chain")
    if chain.where != "local":
        raise LinkError("the chain's node runs on GCP, not here: there is no local node to link (shape A keeps it here)")
    port = local_port if local_port is not None else default_port(m)
    if not 1024 <= port <= 65535:
        raise LinkError(f"--local-port {port} is not a user port (1024 to 65535)")
    taken = {p for s in m.services for p in s.ports}
    if port in taken:
        raise LinkError(f"port {port} is already used by a service of {m.deployment}; pick another with --local-port")
    # a foreign listener on the port would make the tunnel fail to bind while a tcp probe still passed: refuse it here.
    # The port of the link already recorded is allowed (its own tunnel may be what listens there)
    check = in_use if in_use is not None else port_in_use
    old = read(m.data)
    if check(port) and not (old and old["local_port"] == port):
        raise LinkError(f"something already listens on 127.0.0.1:{port}; the tunnel could not bind it. Pick another "
                        f"with --local-port")
    return {"entry": entry, "project": rec["project"], "port": port,
            "serial": serial_argv(gcloud, entry, rec["project"])}


def port_in_use(port: int) -> bool:
    from .health import port_in_use as _in_use
    return _in_use(port)


def make(m: Manifest, *, node: Optional[int], local_port: Optional[int], gcloud: str, account: Optional[str],
         run: Run, in_use: Callable[[int], bool] = None) -> dict:
    """Read the VM's peer id and write the link record. Idempotent: the same VM and port rewrite the same record."""
    p = plan(m, node=node, local_port=local_port, gcloud=gcloud, in_use=in_use)
    code, out = run(p["serial"])
    if code != 0:
        raise LinkError(f"could not read the serial console of {p['entry']['vm']}: {str(out).strip()[:300]}")
    peer = peer_from_serial(str(out))
    if peer is None:
        raise LinkError(f"{p['entry']['vm']} has not printed its peer id yet (its boot script is still running, or it "
                        f"failed): read it again in a minute")
    e = p["entry"]
    body = {"format": FORMAT, "deployment": m.deployment, "node": e["node"], "vm": e["vm"], "zone": e["zone"],
            "project": p["project"], "gcloud": gcloud, "account": account, "local_port": p["port"], "peer_id": peer}
    from . import journal as jr
    jr._write_atomic(path(m.data), body)
    return body


def remove(data: Path) -> bool:
    p = path(data)
    if not p.exists():
        return False
    p.unlink()
    return True


def overlay(m: Manifest, rec: dict) -> Manifest:
    """`m` as it runs: the tunnel unit added. The chain does not depend on it: the reserved connection retries until
    the tunnel is up, and a dead tunnel must not stop this machine's own chain."""
    if any(s.name == UNIT for s in m.services):
        return m
    unit = Service(name=UNIT, where="local", process=tunnel_argv(rec),
                   env={"CLOUDSDK_CORE_ACCOUNT": rec["account"]} if rec.get("account") else {},
                   ports=(rec["local_port"],), health=Health(tcp=f"127.0.0.1:{rec['local_port']}"),
                   restart_unhealthy=True)
    return dataclasses.replace(m, services=(unit, *m.services))


def node_args(argv: list[str], data: Path) -> list[str]:
    """The chain service's command line with the reserved connection to the cloud node, if a link is recorded."""
    rec = read(data)       # a damaged record raises: the chain is not started on a guess
    if rec is None:
        return list(argv)
    out = list(argv)
    addr = address(rec)
    if addr not in out:
        out += ["--reserved-nodes", addr]
    return out
