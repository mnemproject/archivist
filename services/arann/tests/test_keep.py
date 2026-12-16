"""`arann keep` (docs/chain-console-plan.md, F5b): an `arann up --resident` timer for a resident deployment.

launchctl and systemctl are replaced by a recording `run`; the units are rendered by pure functions and
checked as text (and the plist as a real plist through plistlib).
"""
from __future__ import annotations

import plistlib
import subprocess
from pathlib import Path

import pytest

from arann import keep


class Run:
    def __init__(self, fail: tuple = ()):
        self.calls: list[list[str]] = []
        self.fail = fail
        self.loaded = False

    def __call__(self, cmd):
        cmd = list(cmd)
        self.calls.append(cmd)
        if cmd[:2] == ["launchctl", "bootstrap"]:
            self.loaded = "bootstrap" not in self.fail
        if cmd[:2] == ["launchctl", "bootout"]:
            self.loaded = False
        if cmd[:3] == ["systemctl", "--user", "enable"] and "enable" not in self.fail:
            self.enabled = True
        if cmd[:3] == ["systemctl", "--user", "disable"]:
            self.enabled = False
        code = 0
        if cmd[:3] == ["systemctl", "--user", "is-enabled"]:
            code = 0 if getattr(self, "enabled", False) else 1
        if any(f in cmd for f in self.fail):
            code = 5
        if cmd[:2] == ["launchctl", "print"]:
            code = 0 if self.loaded else 113
        return subprocess.CompletedProcess(cmd, code, "", "boom" if code else "")


def keeper(tmp_path, system="Darwin", run=None):
    return keep.Keeper("zeta", home=tmp_path / "home", log=tmp_path / "home/zeta/arann/logs/keep-healthy.log",
                       env={"PATH": "/usr/bin:/bin", "HOME": "/Users/x"}, system=system, run=run or Run(),
                       agents_dir=tmp_path / "agents", units_dir=tmp_path / "units", arann=lambda: "/venv/bin/arann")


def test_the_timer_runs_a_tick_never_a_bare_up():
    assert keep.keep_argv("/venv/bin/arann", "zeta") == ["/venv/bin/arann", "keep", "zeta", "tick"]
    assert keep.keep_label("zeta") == "com.mnem.arann.zeta.keep"
    assert ".svc." not in keep.keep_label("zeta")           # status counts .svc. units as services


def test_the_plist_is_a_timer_not_a_keepalive(tmp_path):
    text = keep.render_keep_plist("com.mnem.arann.zeta.keep", ["/venv/bin/arann", "keep", "zeta", "tick"],
                                  {"PATH": "/usr/bin", "ARANN_HOME": "/h"}, Path("/h/zeta/arann/logs/k.log"))
    pl = plistlib.loads(text.encode())
    assert pl["StartInterval"] == keep.INTERVAL and pl["RunAtLoad"] is False and "KeepAlive" not in pl
    assert pl["ProgramArguments"] == ["/usr/bin/env", "-i", "ARANN_HOME=/h", "PATH=/usr/bin",
                                      "/venv/bin/arann", "keep", "zeta", "tick"]
    assert pl["StandardOutPath"] == "/h/zeta/arann/logs/k.log"


def test_the_systemd_units_are_a_oneshot_and_its_timer():
    service, timer = keep.render_keep_units("com.mnem.arann.zeta.keep", ["/a b/arann", "up", "zeta", "--resident"],
                                            {"PATH": "/usr/bin"}, Path("/h/k.log"))
    assert "Type=oneshot" in service and "Restart=" not in service
    assert 'ExecStart="/usr/bin/env" "-i" "PATH=/usr/bin" "/a b/arann" "up" "zeta" "--resident"' in service
    assert f"OnUnitActiveSec={keep.INTERVAL}" in timer and "Unit=com.mnem.arann.zeta.keep.service" in timer
    with pytest.raises(ValueError):
        keep.render_keep_units("l", ["a"], {}, Path("/h/\nx"))


@pytest.mark.parametrize("backend", [None, "session", "bogus"])
def test_only_a_resident_deployment_can_be_kept(tmp_path, backend):
    run = Run()
    k = keeper(tmp_path, run=run)
    with pytest.raises(keep.KeepError, match="not running resident"):
        k.on(backend)
    assert run.calls == [] and not (tmp_path / "agents").exists()   # refused before anything is written


def test_on_off_and_status_on_macos(tmp_path):
    run = Run()
    k = keeper(tmp_path, run=run)
    assert not k.is_on()
    k.on("launchd")
    plist = tmp_path / "agents" / "com.mnem.arann.zeta.keep.plist"
    assert plist.is_file() and k.is_on()
    pl = plistlib.loads(plist.read_bytes())
    assert "ARANN_HOME=" + str(tmp_path / "home") in pl["ProgramArguments"]
    assert ["launchctl", "bootstrap", f"gui/{__import__('os').getuid()}", str(plist)] in run.calls
    k.off()
    assert not plist.exists() and not k.is_on()


def test_a_failed_bootstrap_leaves_no_plist_behind(tmp_path):
    k = keeper(tmp_path, run=Run(fail=("bootstrap",)))
    with pytest.raises(keep.KeepError, match="bootstrap"):
        k.on("launchd")
    assert not (tmp_path / "agents" / "com.mnem.arann.zeta.keep.plist").exists() and not k.is_on()


def test_on_and_off_on_linux(tmp_path):
    run = Run()
    k = keeper(tmp_path, system="Linux", run=run)
    k.on("systemd")
    assert (tmp_path / "units" / "com.mnem.arann.zeta.keep.timer").is_file()
    assert ["systemctl", "--user", "enable", "--now", "com.mnem.arann.zeta.keep.timer"] in run.calls
    k.off()
    assert not list((tmp_path / "units").iterdir())
    assert ["systemctl", "--user", "disable", "--now", "com.mnem.arann.zeta.keep.timer"] in run.calls


def test_the_cli_gives_the_timer_only_the_non_secret_basics(tmp_path, monkeypatch):
    """keeper_for builds the unit's env from controller.unit_env: a secret in the caller's environment never
    reaches the plist."""
    from arann import cli
    monkeypatch.setenv("ARANN_HOME", str(tmp_path / "h"))
    monkeypatch.setenv("MNEM_DECOY_TOKEN", "DECOY-7f3a")
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    assert cli.main(["init", "zeta"]) == 0
    k = cli.keeper_for(cli.open_manifest("zeta"))
    assert "MNEM_DECOY_TOKEN" not in k.env and k.env["ARANN_HOME"] == str((tmp_path / "h").resolve())
    k._run, k.agents, k.system, k._arann = Run(), tmp_path / "agents", "Darwin", (lambda: "/venv/bin/arann")
    k.on("launchd")
    assert "DECOY-7f3a" not in (tmp_path / "agents" / "com.mnem.arann.zeta.keep.plist").read_text()


@pytest.mark.parametrize("state,go", [
    ({"backend": "launchd", "up": True}, True),
    ({"backend": "systemd", "up": True}, True),
    ({"backend": "launchd", "up": False}, False),        # the person stopped it: it stays stopped
    ({"backend": "session", "up": True}, False),
    ({"backend": "launchd"}, False),                     # no record that it should be up
    ({}, False),
])
def test_a_tick_runs_up_only_for_a_deployment_left_up_and_resident(state, go):
    assert keep.should_tick(state)[0] is go


def test_a_tick_leaves_a_stopped_deployment_stopped(tmp_path, monkeypatch, capsys):
    """The review's case: keep on, then Stop to copy the chain's data. The next tick must not start it."""
    import json as _json
    from arann import cli
    monkeypatch.setenv("ARANN_HOME", str(tmp_path))
    assert cli.main(["init", "zeta"]) == 0
    m = cli.open_manifest("zeta")
    started = []
    monkeypatch.setattr(cli, "cmd_up", lambda a: started.append((a.deployment, a.session)) or 0)
    (m.data / cli.STATE).write_text(_json.dumps({"backend": "launchd", "up": False}))
    capsys.readouterr()
    assert cli.main(["keep", "zeta", "tick"]) == 0
    assert started == [] and "stays stopped" in capsys.readouterr().out
    (m.data / cli.STATE).write_text(_json.dumps({"backend": "launchd", "up": True}))
    assert cli.main(["keep", "zeta", "tick"]) == 0
    assert started == [("zeta", False)]                  # resident, never a bare up


def test_off_that_does_not_unload_is_an_error_and_keeps_the_plist(tmp_path):
    class Stuck(Run):
        def __call__(self, cmd):
            r = super().__call__(cmd)
            if cmd[:2] == ["launchctl", "bootout"]:
                self.loaded = True                       # launchd refuses to let go
            return r
    run = Stuck()
    k = keeper(tmp_path, run=run)
    k._sleep = lambda s: None
    k.gone_timeout = 0.5
    k.on("launchd")
    with pytest.raises(keep.KeepError, match="still has"):
        k.off()
    assert (tmp_path / "agents" / "com.mnem.arann.zeta.keep.plist").exists()


def test_on_waits_for_a_previous_timer_to_be_gone_before_bootstrapping(tmp_path):
    class Slow(Run):
        def __init__(self):
            super().__init__()
            self.gone_after = 3
        def __call__(self, cmd):
            if cmd[:2] == ["launchctl", "print"] and self.gone_after > 0 and not self.loaded and any(
                    c[:2] == ["launchctl", "bootout"] for c in self.calls) and not any(
                    c[:2] == ["launchctl", "bootstrap"] for c in self.calls):
                self.gone_after -= 1
                self.calls.append(list(cmd))
                return subprocess.CompletedProcess(cmd, 0, "", "")     # still tearing down
            return super().__call__(cmd)
    run = Slow()
    k = keeper(tmp_path, run=run)
    k._sleep = lambda s: None
    k.on("launchd")
    i_boot = next(i for i, c in enumerate(run.calls) if c[:2] == ["launchctl", "bootstrap"])
    prints_before = [c for c in run.calls[:i_boot] if c[:2] == ["launchctl", "print"]]
    assert len(prints_before) >= 3 and k.is_on()


def test_linux_status_reads_systemd(tmp_path):
    run = Run()
    k = keeper(tmp_path, system="Linux", run=run)
    assert not k.is_on()                                 # nothing enabled yet
    k.on("systemd")
    assert k.is_on()
    assert ["systemctl", "--user", "is-enabled", "--quiet", "com.mnem.arann.zeta.keep.timer"] in run.calls


def test_a_failed_enable_on_linux_leaves_no_unit_files(tmp_path):
    k = keeper(tmp_path, system="Linux", run=Run(fail=("enable",)))
    with pytest.raises(keep.KeepError, match="enable"):
        k.on("systemd")
    assert not list((tmp_path / "units").iterdir())


# ── the CLI: `arann keep <dep> on|off|status` ───────────────────────────────────────────────────────

def _cli_deployment(tmp_path, monkeypatch, backend):
    import json as _json
    from arann import cli
    monkeypatch.setenv("ARANN_HOME", str(tmp_path))
    assert cli.main(["init", "home"]) == 0
    m = cli.open_manifest("home")
    if backend:
        (m.data / cli.STATE).write_text(_json.dumps({"backend": backend, "up": True}))
    made = {}

    def fake_keeper(m):
        k = keeper(tmp_path, run=Run())
        made["k"] = k
        return k
    monkeypatch.setattr(cli, "keeper_for", fake_keeper)
    return cli, made


def test_cli_keep_on_status_off(tmp_path, monkeypatch, capsys):
    import json as _json
    cli, made = _cli_deployment(tmp_path, monkeypatch, "launchd")
    capsys.readouterr()                                       # init's own output
    assert cli.main(["keep", "home", "status", "--json"]) == 0
    assert _json.loads(capsys.readouterr().out)["on"] is False
    assert cli.main(["keep", "home", "on"]) == 0
    assert "kept healthy" in capsys.readouterr().out and made["k"].is_on()


@pytest.mark.parametrize("backend", [None, "session"])
def test_cli_keep_on_is_refused_for_a_session_deployment(tmp_path, monkeypatch, capsys, backend):
    cli, made = _cli_deployment(tmp_path, monkeypatch, backend)
    assert cli.main(["keep", "home", "on"]) == 1
    assert "not running resident" in capsys.readouterr().err
    assert made["k"]._run.calls == []


def test_cli_keep_on_fails_when_the_timer_does_not_load(tmp_path, monkeypatch, capsys):
    """'on' reads the timer back: a bootstrap that 'succeeds' but leaves nothing loaded is a failure."""
    from arann import cli
    _cli_deployment(tmp_path, monkeypatch, "launchd")

    class Silent(Run):
        def __call__(self, cmd):
            r = super().__call__(cmd)
            self.loaded = False                     # launchd forgets it at once
            return r
    monkeypatch.setattr(cli, "keeper_for", lambda m: keeper(tmp_path, run=Silent()))
    assert cli.main(["keep", "home", "on"]) == 1
    assert "not loaded" in capsys.readouterr().err


# ── review of #1105, round 2: a tick never restarts or stops a running unit ─────────────────────────

class FakeBackend:
    name = "launchd"

    def __init__(self, running):
        self.running = set(running)
        self.started, self.stopped = [], []

    def is_running(self, label):
        return label in self.running

    def start(self, label, argv, env, log):
        self.started.append(label)
        self.running.add(label)

    def stop(self, label):
        self.stopped.append(label)
        self.running.discard(label)

    def uptime(self, label):
        return 999.0


def _two_services(tmp_path):
    import yaml as _yaml
    from arann.manifest import parse
    raw = {"apiVersion": "arann/v1", "kind": "Deployment", "spec": {"project": "p", "services": [
        {"name": "db", "run": {"process": ["/bin/true"]}, "ports": [7001], "health": {"tcp": "127.0.0.1:7001"}},
        {"name": "api", "run": {"process": ["/bin/true"]}, "ports": [7002], "health": {"tcp": "127.0.0.1:7002"},
         "dependsOn": ["db"]}]}}
    return parse(raw, deployment="zeta", data=tmp_path / "d", tools_dir=tmp_path / "t", plat="darwin-arm64")


def test_a_tick_leaves_a_running_but_unhealthy_unit_alone_and_starts_a_missing_one(tmp_path, monkeypatch):
    from arann import controller
    from arann.backends import label_for
    m = _two_services(tmp_path)
    b = FakeBackend(running=[label_for("zeta", "db")])             # db runs but will not answer its probe
    monkeypatch.setattr(controller, "launcher_argv", lambda m, s: ["/bin/true"])
    said = []
    # api answers once its unit runs; db never answers
    check = lambda h: h.tcp == "127.0.0.1:7002" and label_for("zeta", "api") in b.running  # noqa: E731
    controller.up(m, b, check=check, say=said.append, ready=lambda *a: None, leave_running=True, timeout=1)
    assert b.stopped == [] and label_for("zeta", "db") not in b.started
    assert b.started == [label_for("zeta", "api")]
    assert any("db: running but not answering" in s for s in said)


def test_a_person_s_up_still_restarts_an_unhealthy_unit(tmp_path, monkeypatch):
    """Only the tick leaves running units alone; `arann up` by a person keeps today's behaviour."""
    from arann import controller
    from arann.backends import label_for
    m = _two_services(tmp_path)
    b = FakeBackend(running=[label_for("zeta", "db")])
    monkeypatch.setattr(controller, "launcher_argv", lambda m, s: ["/bin/true"])
    monkeypatch.setattr(controller, "wait_healthy", lambda *a, **k: True)
    controller.up(m, b, check=lambda h: False, say=lambda s: None, ready=lambda *a: None, timeout=1)
    assert label_for("zeta", "db") in b.started


def test_the_tick_asks_up_to_leave_running_units_alone(tmp_path, monkeypatch):
    import json as _json
    from arann import cli
    monkeypatch.setenv("ARANN_HOME", str(tmp_path))
    assert cli.main(["init", "zeta"]) == 0
    m = cli.open_manifest("zeta")
    (m.data / cli.STATE).write_text(_json.dumps({"backend": "launchd", "up": True}))
    seen = {}
    monkeypatch.setattr(cli, "cmd_up", lambda a: seen.update(leave=a.leave_running, session=a.session) or 0)
    assert cli.main(["keep", "zeta", "tick"]) == 0
    assert seen == {"leave": True, "session": False}
