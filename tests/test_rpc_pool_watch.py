"""ops/rpc-pool-watch.py — the custodian's RPC-pool gauge + evidence-based scaling proposal (§10
item 6). Pure pieces under test: the probe (injected connect), the recommendation policy, and the
fold-in of the index's ACL gauges."""
import importlib.util
import os
import sys

_OPS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "ops")


def _load():
    spec = importlib.util.spec_from_file_location("_rpw", os.path.join(_OPS, "rpc-pool-watch.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_rpw"] = mod
    spec.loader.exec_module(mod)
    return mod


class _FastClient:
    def chain_head_number(self):
        return 100


class _DeadConnect:
    def __call__(self, url):
        raise ConnectionError("refused")


def test_probe_times_reads_and_survives_a_dead_endpoint():
    rpw = _load()
    ok = rpw.probe_endpoint("ws://fast", probes=2, connect=lambda u: _FastClient())
    assert ok["ok"] and ok["read_ms_p50"] >= 0.0 and ok["error"] is None
    dead = rpw.probe_endpoint("ws://dead", probes=2, connect=_DeadConnect())
    assert not dead["ok"] and "refused" in dead["error"]


def test_recommendation_policy():
    rpw = _load()
    up = {"url": "a", "ok": True, "read_ms_p50": 50.0}
    slow = {"url": "b", "ok": True, "read_ms_p50": 2000.0}
    down = {"url": "c", "ok": False, "read_ms_p50": None}
    assert rpw.recommend([up, down])["action"] == "scale-up"            # a dead node is evidence
    assert rpw.recommend([up, slow])["action"] == "scale-up"            # a slow node is evidence
    assert rpw.recommend([up, up, up])["action"] == "scale-down-candidate"   # all idle-fast, pool > 2
    assert rpw.recommend([up, up])["action"] == "hold"                  # never below redundancy
    mixed = {"url": "d", "ok": True, "read_ms_p50": 500.0}              # fine but not idle-fast
    assert rpw.recommend([up, up, mixed])["action"] == "hold"
