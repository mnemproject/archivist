"""ops/infra-probe.py — the consolidated custodian infra probe (Stage-3 observability Part 3). Every check
is a pure function over injected I/O (the ops/rpc-pool-watch.py pattern; loaded here via importlib as in
tests/test_rpc_pool_watch.py). No network, no real launchctl, no subprocess to a real script."""
import importlib.util
import os
import sys

_OPS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "ops")


def _load():
    spec = importlib.util.spec_from_file_location("_infra_probe", os.path.join(_OPS, "infra-probe.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_infra_probe"] = mod
    spec.loader.exec_module(mod)
    return mod


ip = _load()
AT = "2026-07-13T00:00:00+00:00"


# ---- check_disk ------------------------------------------------------------------------------------------

def test_check_disk_thresholds():
    usages = {
        "/data": (70, 100),      # 70% -> up
        "/warn": (85, 100),      # 85% -> degraded
        "/act": (95, 100),       # 95% -> down
        "/dead": (0, 0),         # un-probeable -> unknown
    }
    res = {c["provider_ref"]: c["status"] for c in ip.check_disk(usages, checked_at=AT)}
    assert res["disk:/data"] == ip.UP
    assert res["disk:/warn"] == ip.DEGRADED
    assert res["disk:/act"] == ip.DOWN
    assert res["disk:/dead"] == ip.UNKNOWN


def test_check_disk_boundary_is_degraded_at_exactly_warn():
    # frac == warn (0.80) is degraded (>=), not up
    r = ip.check_disk({"/m": (80, 100)}, checked_at=AT)[0]
    assert r["status"] == ip.DEGRADED


# ---- check_units -----------------------------------------------------------------------------------------

def test_check_units_running_crashed_missing():
    expected = ["com.mnem.arann.demo.listener", "com.mnem.arann.demo.processor", "com.mnem.arann.demo.extra"]
    observed = {
        "com.mnem.arann.demo.listener": {"loaded": True, "running": True, "last_exit": 0},
        "com.mnem.arann.demo.processor": {"loaded": True, "running": False, "last_exit": 1},
        # extra not loaded at all
    }
    res = {c["provider_ref"]: c["status"] for c in ip.check_units(expected, observed, checked_at=AT)}
    assert res["unit:com.mnem.arann.demo.listener"] == ip.UP
    assert res["unit:com.mnem.arann.demo.processor"] == ip.DOWN     # loaded-but-not-running
    assert res["unit:com.mnem.arann.demo.extra"] == ip.DOWN         # missing


def test_check_units_running_with_prior_crash_is_degraded():
    # the unit is UP right now (KeepAlive restarted it) — a prior nonzero exit is evidence of a
    # possible crash loop worth investigating, not a live outage
    observed = {"u": {"loaded": True, "running": True, "last_exit": 137}}
    r = ip.check_units(["u"], observed, checked_at=AT)[0]
    assert r["status"] == ip.DEGRADED and "prior crash" in r["detail"]


# ---- check_orphans ---------------------------------------------------------------------------------------

def test_check_orphans_flags_unsupervised_runner():
    ps = ["/usr/bin/python watch-channels.py --custodian 5X", "sshd: root"]
    # no listener unit running -> the watch-channels process is an orphan
    orphans = ip.check_orphans(ps, expected_units_running=set(), checked_at=AT)
    assert len(orphans) == 1
    assert orphans[0]["provider_ref"] == "orphan:watch-channels.py"
    assert orphans[0]["status"] == ip.DEGRADED


def test_check_orphans_silent_when_supervised():
    ps = ["python watch-channels.py"]
    orphans = ip.check_orphans(ps, expected_units_running={"listener"}, checked_at=AT)
    assert orphans == []


# ---- classify_acl_status / classify_integrity_status -----------------------------------------------------

def test_classify_acl_status():
    assert ip.classify_acl_status({"ok": True, "cursor_lag": 0})[0] == ip.UP
    st, detail = ip.classify_acl_status({"ok": False, "reason": "finality stall"})
    assert st == ip.DEGRADED and "finality stall" in detail
    assert ip.classify_acl_status("unreachable")[0] == ip.UNKNOWN


def test_classify_integrity_status():
    assert ip.classify_integrity_status({"ok": True})[0] == ip.UP
    st, detail = ip.classify_integrity_status(
        {"ok": False, "alarm_count": 2, "alarms": [{"kind": "missing_leaf"}, {"kind": "unreadable_tree"}]})
    assert st == ip.DOWN and "SEV" in detail and "missing_leaf" in detail
    assert ip.classify_integrity_status(None)[0] == ip.UNKNOWN


# ---- check_index (three sub-checks) ----------------------------------------------------------------------

def test_check_index_maps_all_three_gauges():
    def http_get(url, **_):
        if url.endswith("/health"):
            return 200, {"ok": True}
        if url.endswith("/acl/status"):
            return 200, {"ok": False, "reason": "cursor halted"}
        if url.endswith("/integrity/status"):
            return 200, {"ok": False, "alarm_count": 1, "alarms": [{"kind": "missing_leaf"}]}
        raise AssertionError(url)

    res = {c["provider_ref"].split(":")[0]: c["status"]
           for c in ip.check_index("http://idx:8067", http_get=http_get, checked_at=AT)}
    assert res["index"] == ip.UP               # /health 200
    assert res["index-acl"] == ip.DEGRADED     # acl ok:false
    assert res["index-integrity"] == ip.DOWN   # integrity ok:false -> SEV down


def test_check_index_health_down_when_unreachable():
    checks = ip.check_index("http://idx:8067", http_get=lambda u, **_: (0, "refused"), checked_at=AT)
    health = next(c for c in checks if c["provider_ref"].startswith("index:"))
    assert health["status"] == ip.DOWN


# ---- check_chain -----------------------------------------------------------------------------------------

def test_check_chain_advancing_up():
    c = ip.check_chain("ws://n", prev_head=100,
                       system_health=lambda u: {"peers": 3, "isSyncing": False},
                       head_number=lambda u: 105, checked_at=AT)
    assert c["status"] == ip.UP


def test_check_chain_stuck_down():
    c = ip.check_chain("ws://n", prev_head=105,
                       system_health=lambda u: {"peers": 3, "isSyncing": False},
                       head_number=lambda u: 105, checked_at=AT)
    assert c["status"] == ip.DOWN and "stuck" in c["detail"]


def test_check_chain_syncing_degraded():
    c = ip.check_chain("ws://n", prev_head=None,
                       system_health=lambda u: {"peers": 2, "isSyncing": True},
                       head_number=lambda u: 50, checked_at=AT)
    assert c["status"] == ip.DEGRADED


def test_check_chain_no_peers_down():
    c = ip.check_chain("ws://n", system_health=lambda u: {"peers": 0, "isSyncing": False},
                       head_number=lambda u: 50, checked_at=AT)
    assert c["status"] == ip.DOWN and "peers" in c["detail"]


def test_check_chain_rpc_error_down():
    def boom(u):
        raise ConnectionError("refused")
    c = ip.check_chain("ws://n", system_health=boom, head_number=boom, checked_at=AT)
    assert c["status"] == ip.DOWN and "rpc error" in c["detail"]


# ---- run_canary ------------------------------------------------------------------------------------------

class _Proc:
    def __init__(self, returncode, stderr="", stdout=""):
        self.returncode, self.stderr, self.stdout = returncode, stderr, stdout


def test_run_canary_exit_zero_up():
    c = ip.run_canary("durable-write", ["x"], run=lambda *a, **k: _Proc(0), checked_at=AT)
    assert c["status"] == ip.UP


def test_run_canary_nonzero_down_carries_last_stderr_line():
    proc = _Proc(1, stderr="line one\n❌ DURABLE WRITE BROKEN at: mint")
    c = ip.run_canary("durable-write", ["x"], run=lambda *a, **k: proc, checked_at=AT)
    assert c["status"] == ip.DOWN and "DURABLE WRITE BROKEN" in c["detail"] and "exit 1" in c["detail"]


def test_run_canary_launch_failure_down():
    def boom(*a, **k):
        raise FileNotFoundError("no such script")
    c = ip.run_canary("x", ["x"], run=boom, checked_at=AT)
    assert c["status"] == ip.DOWN and "could not run" in c["detail"]


# ---- run_rpc_pool ----------------------------------------------------------------------------------------

def test_run_rpc_pool_scale_up_degraded():
    proc = _Proc(1, stdout='{"recommendation": {"action": "scale-up"}}')
    c = ip.run_rpc_pool(["ws://a"], run=lambda *a, **k: proc, checked_at=AT)
    assert c["status"] == ip.DEGRADED


def test_run_rpc_pool_hold_up():
    proc = _Proc(0, stdout='{"recommendation": {"action": "hold"}}')
    c = ip.run_rpc_pool(["ws://a"], run=lambda *a, **k: proc, checked_at=AT)
    assert c["status"] == ip.UP


def test_run_rpc_pool_empty_skips():
    assert ip.run_rpc_pool([], run=lambda *a, **k: _Proc(0), checked_at=AT) is None


# ---- expected_units --------------------------------------------------------------------------------------

def test_expected_units_from_name_and_records():
    labels = ip.expected_units("mnem archives",
                               service_records=[{"unit": "com.mnem.media.svc"}, {"label": "x.y"}])
    assert "com.mnem.arann.mnem-archives.listener" in labels    # name sanitized
    assert "com.mnem.arann.mnem-archives.processor" in labels
    assert "com.mnem.media.svc" in labels and "x.y" in labels
    assert labels == sorted(labels)


def test_expected_units_empty_without_name_or_records():
    assert ip.expected_units(None) == []


# ---- to_service_health -----------------------------------------------------------------------------------

def test_to_service_health_is_build_service_health_valid():
    check = ip._check("disk:/", ip.DEGRADED, "85% used", kind="disk", checked_at=AT)
    y = ip.to_service_health(check)
    assert y["provider_ref"] == "disk:/" and y["status"] == ip.DEGRADED
    assert y["app_id"] == "arann" and y["checked_at"] == AT and y["detail"] == "85% used"
    assert y["ytype"] == "/ytypes/service_health/" and y["uuid"]
    # deterministic uuid on provider_ref (supersede semantics)
    y2 = ip.to_service_health(ip._check("disk:/", ip.UP, "10% used", kind="disk", checked_at=AT))
    assert y2["uuid"] == y["uuid"]


def test_check_never_emits_a_status_outside_the_vocabulary():
    r = ip._check("x", "bananas", "bad", kind="k", checked_at=AT)
    assert r["status"] == ip.UNKNOWN


# ---- probe_all report + exit codes -----------------------------------------------------------------------

def _stub_io(index_body):
    def http_get(url, **_):
        if url.endswith("/health"):
            return 200, {"ok": True}
        if url.endswith("/acl/status"):
            return 200, index_body["acl"]
        if url.endswith("/integrity/status"):
            return 200, index_body["integrity"]
        if url.endswith("/healthz"):
            return 200, {"ok": True}
        if url.rstrip("/") == "http://m":
            return 404, "not found"    # the media gateway has NO health route — 404 from a healthy process
        return 0, "n/a"
    return http_get


def test_probe_all_all_up_exit_0():
    cfg = {"mounts": ["/"], "index_url": "http://idx", "media": "http://m", "processor": "http://p"}
    report = ip.probe_all(
        cfg,
        http_get=_stub_io({"acl": {"ok": True}, "integrity": {"ok": True}}),
        disk=lambda mounts: {m: (10, 100) for m in mounts},
        units_observed=lambda: {},
        process_table=lambda: [],
    )
    assert report["overall"] == ip.UP
    assert ip.exit_code(report) == 0
    refs = {c["provider_ref"] for c in report["checks"]}
    assert any(r.startswith("media:") for r in refs) and any(r.startswith("processor:") for r in refs)


def test_probe_all_degraded_exit_1():
    cfg = {"mounts": ["/"], "index_url": "http://idx"}
    report = ip.probe_all(
        cfg,
        http_get=_stub_io({"acl": {"ok": False, "reason": "halted"}, "integrity": {"ok": True}}),
        disk=lambda mounts: {m: (10, 100) for m in mounts},
        units_observed=lambda: {},
        process_table=lambda: [],
    )
    assert report["overall"] == ip.DEGRADED
    assert ip.exit_code(report) == 1


def test_probe_all_down_exit_2():
    cfg = {"mounts": ["/"], "index_url": "http://idx"}
    report = ip.probe_all(
        cfg,
        http_get=_stub_io({"acl": {"ok": True}, "integrity": {"ok": False, "alarm_count": 1, "alarms": []}}),
        disk=lambda mounts: {m: (10, 100) for m in mounts},
        units_observed=lambda: {},
        process_table=lambda: [],
    )
    assert report["overall"] == ip.DOWN
    assert ip.exit_code(report) == 2


def test_probe_all_records_chain_head_for_state_diff():
    cfg = {"mounts": ["/"], "rpc": ["ws://n"]}
    calls = []

    def head_number(u):
        calls.append(u)
        return 500

    report = ip.probe_all(
        cfg, disk=lambda mounts: {m: (10, 100) for m in mounts},
        units_observed=lambda: {}, process_table=lambda: [],
        system_health=lambda u: {"peers": 2, "isSyncing": False}, head_number=head_number,
    )
    assert report["heads"] == {"ws://n": 500}
    assert calls == ["ws://n"]          # ONE rpc read per node per cycle — the head rides the check
    chain = [c for c in report["checks"] if c["provider_ref"] == "chain:ws://n"][0]
    assert "head" not in chain          # popped into `heads` — the CheckResult stays a pure status row


def test_media_liveness_any_http_answer_is_up_transport_failure_is_down():
    """The vendored media gateway exposes no health route (permalink/stream routes only): a 404 from
    GET / proves a serving process; only an unreachable socket is down."""
    cfg = {"media": "http://m"}
    up = ip.probe_all(cfg, http_get=lambda url, **_: (404, "not found"),
                      disk=lambda m: {}, units_observed=lambda: {}, process_table=lambda: [])
    media = [c for c in up["checks"] if c["provider_ref"].startswith("media:")][0]
    assert media["status"] == ip.UP and "404" in media["detail"]
    down = ip.probe_all(cfg, http_get=lambda url, **_: (0, "connection refused"),
                        disk=lambda m: {}, units_observed=lambda: {}, process_table=lambda: [])
    media = [c for c in down["checks"] if c["provider_ref"].startswith("media:")][0]
    assert media["status"] == ip.DOWN


# ---- changed_checks (filing churn control) ---------------------------------------------------------------

def test_changed_checks_only_diffs_unless_refresh_all():
    checks = [ip._check("a", ip.UP, "", kind="k", checked_at=AT),
              ip._check("b", ip.DOWN, "", kind="k", checked_at=AT)]
    last = {"a": ip.UP, "b": ip.UP}
    diffed = ip.changed_checks(checks, last, refresh_all=False)
    assert [c["provider_ref"] for c in diffed] == ["b"]           # only b changed
    assert len(ip.changed_checks(checks, last, refresh_all=True)) == 2
    assert ip.changed_checks(checks, {"a": ip.UP, "b": ip.DOWN}, refresh_all=False) == []
