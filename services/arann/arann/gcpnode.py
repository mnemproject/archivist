"""The cloud nodes of a chain that keeps running on this machine (hybrid H3, docs/hybrid-mode-plan.md §3).

`arann apply <dep> --role validator|node` makes ONE more node of the chain as a GCE VM (`gcprender.render_node`).
That is not a placement: the deployment's own chain stays `where: local`, so nothing here changes what `arann up`
starts. This module is the record of what an apply made, `$data/gcp/nodes.json` (names and places only, never a
key), which `arann chain nodes` reads to list the VM even when it cannot reach it.

Node numbers: a cloud node is node 2 or higher (node 1 is the chain's first validator). One number is one VM and, for
a validator, one keystore secret that is set once; the record refuses a second VM for a number, and a second
project for the deployment.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

from .gcprender import GcpPlan, names

FORMAT = "arann-gcp-nodes/1"
RECORD = Path("gcp") / "nodes.json"
ROLES = ("validator", "node")


class NodeRecordError(ValueError):
    """The record is unreadable, or an apply would contradict it."""


def path(data: Path) -> Path:
    return Path(data) / RECORD


def read(data: Path) -> Optional[dict]:
    """{"format", "deployment", "project", "nodes": [{node, role, vm, zone, region, disk, keystore_secret}]} or None."""
    p = path(data)
    if not p.exists():
        return None
    try:
        body = json.loads(p.read_text())
    except (OSError, ValueError) as e:
        raise NodeRecordError(f"cannot read {p}: {e}") from None
    if (not isinstance(body, dict) or body.get("format") != FORMAT or not isinstance(body.get("nodes"), list)
            or not isinstance(body.get("project"), str)):
        raise NodeRecordError(f"{p} is not arann's record of its cloud nodes")
    for e in body["nodes"]:
        if (not isinstance(e, dict) or not isinstance(e.get("node"), int) or e.get("role") not in ROLES
                or not isinstance(e.get("vm"), str)):
            raise NodeRecordError(f"{p} holds an entry that is not a cloud node")
    return body


def numbers(data: Path) -> list[int]:
    rec = read(data)
    return sorted(e["node"] for e in rec["nodes"]) if rec else []


def next_number(data: Path) -> int:
    """The default node number for a new cloud node: 2, or one past the highest recorded."""
    have = numbers(data)
    return max(have) + 1 if have else 2


def check(data: Path, plan: GcpPlan) -> None:
    """Refused BEFORE anything is made: another project, or a number that already has a VM of another role."""
    if not plan.node:
        raise NodeRecordError("this plan is not a cloud node's")
    rec = read(data)
    if not rec:
        return
    if rec["project"] != plan.settings.project:
        raise NodeRecordError(f"{plan.deployment}'s cloud nodes are in {rec['project']}; one in "
                              f"{plan.settings.project} would not be listed with them")
    for e in rec["nodes"]:
        if e["node"] == plan.node["number"] and e["role"] != plan.node["role"]:
            raise NodeRecordError(f"node {e['node']} is already a cloud {e['role']} ({e['vm']}); a number is one VM, "
                                  f"one role. Pick another with --node")


def record(data: Path, plan: GcpPlan) -> dict:
    """Write what a finished node apply made. Idempotent for the same node and role."""
    check(data, plan)
    s, num, role = plan.settings, plan.node["number"], plan.node["role"]
    n = names(plan.deployment, s, num)
    entry = {"node": num, "role": role, "vm": n["node"], "zone": s.node_zone, "region": s.region,
             "disk": n["chain_disk"], "keystore_secret": n["keystore"] if role == "validator" else None}
    rec = read(data) or {"format": FORMAT, "deployment": plan.deployment, "project": s.project, "nodes": []}
    rec["nodes"] = sorted([e for e in rec["nodes"] if e["node"] != num] + [entry], key=lambda e: e["node"])
    from . import journal as jr
    jr._write_atomic(path(data), rec)
    return rec


def as_others(data: Path) -> list[dict]:
    """The recorded VMs as `chain.nodes` `other_nodes` rows: named and placed, not seen."""
    rec = read(data)
    return [{"name": e["vm"], "where": f"GCE VM {e['vm']}",
             "health": "not seen from here (its RPC is on the VM; open its IAP tunnel to read it)"}
            for e in (rec["nodes"] if rec else [])]
