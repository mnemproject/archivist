"""The controller over a fake backend and fake health: order, idempotence, failure, scrubbed env."""
import stat
import subprocess
import sys
import time

import pytest

from arann import controller
from arann.backends import SessionBackend, label_for
from arann.manifest import parse

SHA = "ab" * 32


class FakeBackend:
    name = "fake"

    def __init__(self, healthy_after_start=True):
        self.running: set[str] = set()
        self.calls: list[tuple] = []
        self.envs: dict[str, dict] = {}
        self.healthy_after_start = healthy_after_start
        self.uptimes: dict[str, float] = {}

    def start(self, label, argv, env, log):
        self.calls.append(("start", label))
        self.envs[label] = dict(env)
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("booting\nfatal: port busy\n")
        self.running.add(label)

    def stop(self, label):
        self.calls.append(("stop", label))
        self.running.discard(label)

    def is_running(self, label):
        return label in self.running

    def uptime(self, label):
        return self.uptimes.get(label, 3600.0) if label in self.running else None


def manifest(tmp_path, *, init=False):
    services = [
        {"name": "db", "run": {"process": ["db-bin"]}, "health": {"tcp": "127.0.0.1:1"}},
        {"name": "api", "dependsOn": ["db"], "run": {"process": ["api-bin"]}, "health": {"tcp": "127.0.0.1:2"},
         "env": {"API_ONLY": "1"}},
    ]
    if init:
        services[0]["init"] = {"run": [sys.executable, "-c",
                                       "import os,sys; os.makedirs(sys.argv[1])", "{data}/db/ready"],
                               "creates": "{data}/db/ready"}
    raw = {"apiVersion": "arann/v1", "kind": "Deployment",
           "spec": {"project": "p", "services": services, "exports": {"SHARED": "yes"},
                    "localSigner": {"path": "{data}/secrets/s.json"}}}
    return parse(raw, deployment="dep", data=tmp_path / "data", tools_dir=tmp_path / "tools")


def health_from(backend, m):
    """Healthy exactly when the backend runs the service whose probe this is."""
    by_probe = {s.health: label_for(m.deployment, s.name) for s in m.services}
    return lambda h: backend.healthy_after_start and by_probe[h] in backend.running


def test_up_starts_in_dependency_order_and_is_idempotent(tmp_path):
    m = manifest(tmp_path)
    b = FakeBackend()
    out = []
    assert controller.up(m, b, check=health_from(b, m), say=out.append, timeout=1).started == ["db", "api"]
    assert [c for c in b.calls if c[0] == "start"] == [("start", "com.mnem.arann.dep.svc.db"),
                                                      ("start", "com.mnem.arann.dep.svc.api")]
    b.calls.clear()
    assert controller.up(m, b, check=health_from(b, m), say=out.append, timeout=1).started == []
    assert b.calls == []
    assert any("already up" in line for line in out)


def test_up_makes_the_owner_only_signer(tmp_path):
    m = manifest(tmp_path)
    b = FakeBackend()
    controller.up(m, b, check=health_from(b, m), say=lambda s: None, timeout=1)
    assert m.local_signer.is_file()
    assert stat.S_IMODE(m.local_signer.stat().st_mode) == 0o600


def test_units_carry_only_the_launcher_and_basic_env(tmp_path):
    m = manifest(tmp_path)
    b = FakeBackend()
    argvs = {}
    orig = b.start

    def start(label, argv, env, log):
        argvs[label] = list(argv)
        orig(label, argv, env, log)
    b.start = start
    base = {"PATH": "/usr/bin", "HOME": "/h", "MNEM_OPERATOR_MNEMONIC": "secret words", "AWS_SECRET": "x"}
    controller.up(m, b, check=health_from(b, m), say=lambda s: None, timeout=1, base_env=base)
    assert b.envs["com.mnem.arann.dep.svc.api"] == {"PATH": "/usr/bin", "HOME": "/h"}
    argv = argvs["com.mnem.arann.dep.svc.api"]
    assert argv[1:5] == ["launch", "dep", "api", "--home"] and argv[0].endswith("/arann")
    assert not any("=" in a for a in argv)                 # no env value in the unit's argv


def test_the_launcher_builds_the_scrubbed_env(tmp_path):
    from arann import launch
    m = manifest(tmp_path)
    base = {"PATH": "/usr/bin", "HOME": "/h", "MNEM_OPERATOR_MNEMONIC": "secret words", "AWS_SECRET": "x"}
    argv, env, workdir = launch.prepared(m, m.service("api"), base)
    assert env == {"PATH": "/usr/bin", "HOME": "/h", "SHARED": "yes", "API_ONLY": "1"}
    assert argv == ["api-bin"] and workdir == str(tmp_path / "data")


def test_unhealthy_service_is_stopped_and_its_log_tail_reported(tmp_path, monkeypatch):
    monkeypatch.setattr(controller, "START_GRACE", 0.0)
    m = manifest(tmp_path)
    b = FakeBackend(healthy_after_start=False)
    with pytest.raises(controller.UpError, match="fatal: port busy") as e:
        controller.up(m, b, check=lambda h: False, say=lambda s: None, timeout=0.3)
    assert "db did not become healthy" in str(e.value)
    assert ("stop", "com.mnem.arann.dep.svc.db") in b.calls
    assert ("start", "com.mnem.arann.dep.svc.api") not in b.calls     # nothing after a failed dependency


def test_a_stranger_on_the_port_is_refused(tmp_path):
    m = manifest(tmp_path)
    b = FakeBackend()
    with pytest.raises(controller.UpError, match="not started by arann"):
        controller.up(m, b, check=lambda h: True, say=lambda s: None, timeout=1)
    assert b.calls == []


def test_init_runs_once(tmp_path):
    m = manifest(tmp_path, init=True)
    b = FakeBackend()
    runs = []

    def run_init(argv, **kw):
        runs.append(argv)
        return subprocess.run(argv, **kw)

    controller.up(m, b, check=health_from(b, m), say=lambda s: None, timeout=1, run_init=run_init)
    assert len(runs) == 1 and (tmp_path / "data" / "db" / "ready").is_dir()
    controller.down(m, b, say=lambda s: None)
    controller.up(m, b, check=health_from(b, m), say=lambda s: None, timeout=1, run_init=run_init)
    assert len(runs) == 1


def test_failed_init_stops_up(tmp_path):
    m = manifest(tmp_path, init=True)
    b = FakeBackend()
    bad = lambda argv, **kw: subprocess.CompletedProcess(argv, 3, "", "no java")  # noqa: E731
    with pytest.raises(controller.UpError, match="setup failed .exit 3.:\nno java"):
        controller.up(m, b, check=health_from(b, m), say=lambda s: None, timeout=1, run_init=bad)
    assert b.calls == []


def test_down_stops_in_reverse_order_and_status_reports(tmp_path):
    m = manifest(tmp_path)
    b = FakeBackend()
    check = health_from(b, m)
    controller.up(m, b, check=check, say=lambda s: None, timeout=1)
    assert all(r.running and r.healthy for r in controller.status(m, b, check=check))
    assert controller.down(m, b, say=lambda s: None) == ["api", "db"]
    assert not any(r.running for r in controller.status(m, b, check=check))


def test_an_image_service_needs_the_compose_renderer(tmp_path):
    raw = {"apiVersion": "arann/v1", "kind": "Deployment",
           "spec": {"project": "p", "services": [{"name": "x", "run": {"image": "busybox"},
                                                    "health": {"tcp": "127.0.0.1:1"}}]}}
    m = parse(raw, deployment="dep", data=tmp_path / "d", tools_dir=tmp_path / "t")
    with pytest.raises(controller.UpError, match="compose renderer"):
        controller.up(m, FakeBackend(), check=lambda h: False, say=lambda s: None)


def test_session_backend_runs_and_stops_a_real_process(tmp_path):
    b = SessionBackend(tmp_path / "run")
    label = "com.mnem.arann.dep.svc.sleeper"
    b.start(label, [sys.executable, "-c", "import time; print('hi', flush=True); time.sleep(60)"],
            {"PATH": "/usr/bin"}, tmp_path / "logs" / "s.log")
    assert b.is_running(label)
    deadline = time.monotonic() + 5
    while "hi" not in (tmp_path / "logs" / "s.log").read_text() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert "hi" in (tmp_path / "logs" / "s.log").read_text()
    b.stop(label, grace=5)
    assert not b.is_running(label)
    assert not (tmp_path / "run" / f"{label}.json").exists()


def test_session_backend_never_signals_a_reused_pid(tmp_path, monkeypatch):
    """A stale identity file (say, after a reboot) whose pid now belongs to something else: not ours, so
    status says down and stop sends nothing."""
    import json
    import os
    from arann import backends
    b = SessionBackend(tmp_path / "run")
    (tmp_path / "run").mkdir()
    label = "com.mnem.arann.dep.svc.old"
    (tmp_path / "run" / f"{label}.json").write_text(json.dumps({"pid": os.getpid(), "start": "Mon Jan  1 00:00:00 2001",
                                                               "program": "x"}))
    sent = []
    monkeypatch.setattr(backends.os, "killpg", lambda *a: sent.append(a))
    assert not b.is_running(label)
    b.stop(label)
    assert sent == []
    assert not (tmp_path / "run" / f"{label}.json").exists()


def test_session_backend_ignores_a_pid_owned_by_someone_else(tmp_path):
    import json
    b = SessionBackend(tmp_path / "run", start_time=lambda pid: "same")
    (tmp_path / "run").mkdir()
    label = "com.mnem.arann.dep.svc.root"
    (tmp_path / "run" / f"{label}.json").write_text(json.dumps({"pid": 1, "start": "same", "program": "x"}))
    assert not b.is_running(label)
    b.stop(label)                                   # no PermissionError escapes


def test_session_start_replaces_an_earlier_copy(tmp_path):
    b = SessionBackend(tmp_path / "run")
    label = "com.mnem.arann.dep.svc.dup"
    argv = [sys.executable, "-c", "import time; time.sleep(60)"]
    b.start(label, argv, {"PATH": "/usr/bin"}, tmp_path / "l.log")
    import json
    first = json.loads((tmp_path / "run" / f"{label}.json").read_text())["pid"]
    b.start(label, argv, {"PATH": "/usr/bin"}, tmp_path / "l.log")
    second = json.loads((tmp_path / "run" / f"{label}.json").read_text())["pid"]
    from arann.backends import _alive
    assert first != second and not _alive(first)
    b.stop(label, grace=5)


def test_a_job_that_is_briefly_not_running_after_start_is_still_waited_for(tmp_path):
    """launchd: right after bootstrap the job reads "not running"; the controller must keep waiting."""
    m = manifest(tmp_path)

    class SlowStart(FakeBackend):
        def __init__(self):
            super().__init__()
            self.polls = 0

        def is_running(self, label):
            if label in self.running:
                self.polls += 1
                return self.polls > 3           # "not running" for the first few looks
            return False

    b = SlowStart()
    by_probe = {s.health: label_for(m.deployment, s.name) for s in m.services}
    probes = {}

    def check(h):                               # healthy a few probes after its own start
        label = by_probe[h]
        if label not in b.running:
            return False
        probes[label] = probes.get(label, 0) + 1
        return probes[label] > 3
    assert controller.up(m, b, check=check, say=lambda s: None, timeout=5).started == ["db", "api"]


def test_launch_resolves_founding_values_and_secrets(tmp_path, monkeypatch):
    import json
    import stat
    from arann import launch
    raw = {"apiVersion": "arann/v1", "kind": "Deployment",
           "spec": {"project": "p", "services": [{
               "name": "proc", "run": {"process": ["bin", "--who", "{founding:custodian_addr}"]},
               "health": {"process": True}, "workdir": "{data}/proc",
               "env": {"KEY": "{secret:capability-key}", "WORDS": "{secret:custodian-mnemonic}",
                       "CH": "{founding:books.custodian.req_cid}"}}]}}
    m = parse(raw, deployment="dep", data=tmp_path / "data", tools_dir=tmp_path / "t")
    with pytest.raises(launch.LaunchError, match="arann found"):
        launch.prepared(m, m.service("proc"), {})
    (tmp_path / "data").mkdir(exist_ok=True)
    (tmp_path / "data" / "founding.json").write_text(json.dumps({
        "custodian_addr": "5Cust", "books": {"custodian": {"req_cid": 4}},
        "vault_identity": "custodian--5cust", "operator_vault": str(tmp_path / "vault")}))
    monkeypatch.setattr(launch, "custodian_mnemonic", lambda m: "w1 w2")
    argv, env, workdir = launch.prepared(m, m.service("proc"), {})
    assert argv == ["bin", "--who", "5Cust"] and env["CH"] == "4" and env["WORDS"] == "w1 w2"
    assert len(env["KEY"]) == 64 and workdir == str(tmp_path / "data" / "proc")
    keyfile = tmp_path / "data" / "secrets" / "capability-key"
    assert stat.S_IMODE(keyfile.stat().st_mode) == 0o600
    assert launch.prepared(m, m.service("proc"), {})[1]["KEY"] == env["KEY"]      # made once, then reused


def test_dependents_of_a_waiting_service_wait_too(tmp_path):
    raw = {"apiVersion": "arann/v1", "kind": "Deployment",
           "spec": {"project": "p", "services": [
               {"name": "base", "run": {"process": ["b"]}, "health": {"tcp": "127.0.0.1:1"}},
               {"name": "needs", "run": {"process": ["n"]}, "health": {"tcp": "127.0.0.1:2"},
                "requires": [{"path": "{data}/founding.json", "hint": "found first"}]},
               {"name": "after", "dependsOn": ["needs"], "run": {"process": ["a"]}, "health": {"tcp": "127.0.0.1:3"}}]}}
    m = parse(raw, deployment="dep", data=tmp_path / "d", tools_dir=tmp_path / "t")
    b = FakeBackend()
    said = []
    assert controller.up(m, b, check=health_from(b, m), say=said.append, timeout=1).started == ["base"]
    assert any("needs: waiting — found first" in x for x in said)
    assert any("after: waiting — needs needs" in x for x in said)
