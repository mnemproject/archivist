"""The firewall rules Google opens in a new project are closed by the first step, and nobody else's are."""
import json

import pytest

from arann import gcpdefaultnet as dn

PROJ = "arann-new"
NET = f"https://www.googleapis.com/compute/v1/projects/{PROJ}/global/networks/default"
GOOGLES = [{"name": n, "network": NET, "description": d, "sourceRanges": ["0.0.0.0/0"]} for n, d in dn.RULES.items()] + [
    {"name": "default-allow-internal", "network": NET, "description": "Allow internal traffic on the default network"}]


class Google:
    def __init__(self, rules, machines=(), rc=0):
        self.rules, self.machines, self.rc, self.deleted = rules, list(machines), rc, None

    def __call__(self, argv):
        if argv[2:4] == ["firewall-rules", "list"]:
            return (0, json.dumps(self.rules)) if self.rules is not None else (1, "SERVICE_DISABLED")
        if argv[2:4] == ["instances", "list"]:
            return 0, json.dumps(self.machines)
        assert argv[2:4] == ["firewall-rules", "delete"] and "--quiet" in argv and argv[-2:] == ["--project", PROJ]
        self.deleted = argv[4:argv.index("--quiet")]
        return self.rc, ""


def close(g):
    return dn.close(PROJ, run=g, say=lambda _x: None)


def test_only_the_open_rules_google_made_are_removed():
    g = Google(GOOGLES + [{"name": "mine", "network": NET, "description": "", "sourceRanges": ["0.0.0.0/0"]}])
    assert close(g) == g.deleted == ["default-allow-icmp", "default-allow-rdp", "default-allow-ssh"]


@pytest.mark.parametrize("g", [
    Google([]), Google(None), Google(GOOGLES, machines=[{"name": "vm"}]),
    Google([{**r, "description": "I opened this"} for r in GOOGLES]),
    Google([{**r, "network": NET.replace("default", "other")} for r in GOOGLES])])
def test_anything_else_is_left_as_it_is(g):
    assert close(g) == [] and g.deleted is None


def test_a_refusal_is_not_called_done():
    assert close(Google(GOOGLES, rc=1)) == []
