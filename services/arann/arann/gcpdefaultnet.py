"""The open doors Google puts in every new project: turning Compute on makes a network called `default` whose rules let the
whole internet reach SSH, RDP and ping. Nothing arann makes uses that network, and the GCP doctor refuses to go on while such
a rule is there, so the checklist's first step closes them.

Only the three rules Google itself made are removed, each known by its name, its network AND the description Google gives
it, and only while the project has no machine at all. Any other rule is the person's: the doctor names it. The network stays.
"""
from __future__ import annotations

from typing import Callable

from . import gcpdoctor as gd

RULES = {"default-allow-icmp": "Allow ICMP from anywhere", "default-allow-rdp": "Allow RDP from anywhere",
         "default-allow-ssh": "Allow SSH from anywhere"}
WORDS = "nothing new here: it closes the three doors Google leaves open to the internet in every new project"


def close(project: str, *, run: Callable, say: Callable) -> list:
    """The rules it removed. What cannot be read or removed is left for the doctor to say."""
    P = ["--project", project]
    rules, _ = gd._json(run, ["gcloud", "compute", "firewall-rules", "list", "--format=json", *P])
    ours = sorted(r["name"] for r in rules if r.get("name") in RULES and r.get("description") == RULES[r["name"]]
                  and str(r.get("network") or "").endswith(f"/projects/{project}/global/networks/default")
                  ) if isinstance(rules, list) else []
    if not ours:
        return []
    machines, _ = gd._json(run, ["gcloud", "compute", "instances", "list", "--format=json", *P])
    if machines != []:
        return []
    rc, out = run(["gcloud", "compute", "firewall-rules", "delete", *ours, "--quiet", *P])
    say(f"Closed what Google left open to the internet: {', '.join(ours)}" if rc == 0
        else f"Google did not remove its open firewall rules: {out.strip()[-300:]}")
    return ours if rc == 0 else []
