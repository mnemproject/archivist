"""A5: `arann down` keeps the mode the deployment ran in, so a bare `arann up` brings it back the same way
(a session deployment never comes back as resident launchd/systemd units)."""
import json

from arann import cli
from arann.backends import SessionBackend


def _deployment(tmp_path, monkeypatch):
    monkeypatch.setenv("ARANN_HOME", str(tmp_path))
    assert cli.main(["init", "home"]) == 0
    return cli.open_manifest("home")


def test_down_keeps_the_mode_and_a_bare_up_reuses_it(tmp_path, monkeypatch):
    m = _deployment(tmp_path, monkeypatch)
    state = m.data / cli.STATE
    state.write_text(json.dumps({"backend": "session"}) + "\n")         # as `up --session` left it (pre-A5)
    monkeypatch.setattr(cli.controller, "down", lambda m, b: [])
    assert cli.main(["down", "home"]) == 0
    assert json.loads(state.read_text()) == {"backend": "session", "up": False}
    assert isinstance(cli.backend_for(m), SessionBackend)                # a bare up stays in session mode


def test_an_explicit_mode_switches_a_deployment_that_is_down(tmp_path, monkeypatch, capsys):
    m = _deployment(tmp_path, monkeypatch)
    (m.data / cli.STATE).write_text(json.dumps({"backend": "session", "up": False}) + "\n")
    monkeypatch.setattr(cli.toolchain, "is_installed", lambda *a: True)
    seen = {}

    def fake_up(m, b, timeout):
        seen["backend"] = b.name
        raise cli.controller.UpError("stop here")
    monkeypatch.setattr(cli.controller, "up", fake_up)
    monkeypatch.setattr(cli, "resident_backend", lambda: type("R", (), {"name": "launchd"})())
    assert cli.main(["up", "home", "--resident"]) == 1                   # stopped by the fake, not refused
    assert seen["backend"] == "launchd"
    assert "was started with" not in capsys.readouterr().err


def test_switching_mode_while_running_is_still_refused(tmp_path, monkeypatch, capsys):
    m = _deployment(tmp_path, monkeypatch)
    (m.data / cli.STATE).write_text(json.dumps({"backend": "session", "up": True}) + "\n")
    monkeypatch.setattr(cli.toolchain, "is_installed", lambda *a: True)
    monkeypatch.setattr(cli, "resident_backend", lambda: type("R", (), {"name": "launchd"})())
    assert cli.main(["up", "home", "--resident"]) == 1
    assert "was started with session" in capsys.readouterr().err


def test_an_old_state_file_counts_as_running_so_a_switch_is_refused(tmp_path, monkeypatch, capsys):
    m = _deployment(tmp_path, monkeypatch)
    (m.data / cli.STATE).write_text(json.dumps({"backend": "session"}) + "\n")   # pre-A5: no "up" field
    monkeypatch.setattr(cli.toolchain, "is_installed", lambda *a: True)
    monkeypatch.setattr(cli, "resident_backend", lambda: type("R", (), {"name": "launchd"})())
    assert cli.main(["up", "home", "--resident"]) == 1
    assert "was started with session" in capsys.readouterr().err


def test_down_with_no_state_file_records_the_resident_default(tmp_path, monkeypatch):
    m = _deployment(tmp_path, monkeypatch)
    monkeypatch.setattr(cli.controller, "down", lambda m, b: cli.controller.DownResult())
    monkeypatch.setattr(cli, "resident_backend", lambda: type("R", (), {"name": "launchd"})())
    assert cli.main(["down", "home"]) == 0
    assert json.loads((m.data / cli.STATE).read_text()) == {"backend": "launchd", "up": False}


def test_a_unit_that_would_not_stop_keeps_the_deployment_running(tmp_path, monkeypatch, capsys):
    m = _deployment(tmp_path, monkeypatch)
    (m.data / cli.STATE).write_text(json.dumps({"backend": "session", "up": True}) + "\n")
    monkeypatch.setattr(cli.controller, "down", lambda m, b: cli.controller.DownResult(["index"], ["chain"]))
    assert cli.main(["down", "home"]) == 1
    assert json.loads((m.data / cli.STATE).read_text())["up"] is True
    assert "could not stop chain" in capsys.readouterr().err


def test_a_folder_moved_from_a_mac_to_linux_is_not_refused(tmp_path, monkeypatch, capsys):
    m = _deployment(tmp_path, monkeypatch)
    (m.data / cli.STATE).write_text(json.dumps({"backend": "launchd", "up": True}) + "\n")
    monkeypatch.setattr(cli.toolchain, "is_installed", lambda *a: True)
    monkeypatch.setattr(cli, "resident_backend", lambda: type("R", (), {"name": "systemd"})())

    def fake_up(m, b, timeout):
        raise cli.controller.UpError("stop here")
    monkeypatch.setattr(cli.controller, "up", fake_up)
    assert cli.main(["up", "home"]) == 1
    assert "was started with" not in capsys.readouterr().err
