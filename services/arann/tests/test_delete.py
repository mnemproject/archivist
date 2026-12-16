"""F2.2d: `arann delete` removes a deployment's data folder and never the vault; archive_node in status."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from arann import cli, ports


@pytest.fixture
def dep(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ARANN_HOME", str(tmp_path))
    assert cli.main(["init", "home"]) == 0
    m = cli.open_manifest("home")
    (m.data / "chain").mkdir(parents=True, exist_ok=True)
    (m.data / "chain" / "db").write_text("blocks")
    (m.data / "keys").mkdir(parents=True, exist_ok=True)
    (m.data / "keys" / "home-custodian-keyring.json").write_text('{"book": "KEY"}')
    vault = tmp_path / "vault-keys"                     # stands in for anything outside the data folder
    vault.mkdir()
    (vault / "join-keys.json").write_text("{}")
    calls = {"down": 0, "off": 0}
    from arann import backupcheck
    monkeypatch.setattr(backupcheck, "verified", lambda **kw: (True, "a complete tap (test)"))
    monkeypatch.setattr(cli.chain, "info", lambda url: SimpleNamespace(finalized=5000))   # no real network
    monkeypatch.setattr(cli, "keeper_for", lambda m: SimpleNamespace(off=lambda: calls.__setitem__("off", calls["off"] + 1)))
    capsys.readouterr()
    return tmp_path, m, vault, calls


def _running(monkeypatch, names):
    monkeypatch.setattr(cli.controller, "status",
                        lambda m, b: [SimpleNamespace(name=n, running=n in names) for n in ("chain", "index")])


def test_delete_needs_the_name_typed_back(dep, capsys):
    tmp, m, _, _ = dep
    assert cli.main(["delete", "home", "--confirm", "hom"]) == 2
    assert m.data.exists()


def test_delete_refuses_while_running_unless_stop(dep, monkeypatch, capsys):
    tmp, m, _, calls = dep
    _running(monkeypatch, {"chain"})
    assert cli.main(["delete", "home", "--confirm", "home"]) == 1
    assert "still running" in capsys.readouterr().err and m.data.exists()
    state = {"up": True}

    def down(m, b):
        state["up"] = False
        return SimpleNamespace(failed=[])
    monkeypatch.setattr(cli.controller, "down", down)
    monkeypatch.setattr(cli.controller, "status", lambda m, b: [SimpleNamespace(name="chain", running=state["up"])])
    assert cli.main(["delete", "home", "--confirm", "home", "--stop"]) == 0
    assert not m.data.exists()


def test_a_stop_that_fails_deletes_nothing(dep, monkeypatch, capsys):
    tmp, m, _, _ = dep
    _running(monkeypatch, {"chain"})
    monkeypatch.setattr(cli.controller, "down", lambda m, b: SimpleNamespace(failed=["chain"]))
    assert cli.main(["delete", "home", "--confirm", "home", "--stop"]) == 1
    assert "nothing was deleted" in capsys.readouterr().err and m.data.exists()


def test_delete_removes_the_data_folder_and_block_and_never_the_vault(dep, monkeypatch, capsys):
    tmp, m, vault, calls = dep
    _running(monkeypatch, set())
    assert ports.blocks(tmp) == {"home": 0}
    assert cli.main(["delete", "home", "--confirm", "home"]) == 0
    assert not m.data.exists() and not (tmp / "home").exists()
    assert ports.blocks(tmp) == {} and calls["off"] == 1
    assert (vault / "join-keys.json").exists()
    out = capsys.readouterr().out
    assert "vault is unchanged" in out and "keyring is kept" in out
    kept = list((tmp / "_arann" / "kept-keys").iterdir())
    assert len(kept) == 1 and (kept[0] / "home-custodian-keyring.json").read_text() == '{"book": "KEY"}'


def test_a_keep_timer_that_will_not_go_deletes_nothing(dep, monkeypatch, capsys):
    tmp, m, _, _ = dep
    _running(monkeypatch, set())

    def stuck():
        raise RuntimeError("launchd still has it")
    monkeypatch.setattr(cli, "keeper_for", lambda m: SimpleNamespace(off=stuck))
    assert cli.main(["delete", "home", "--confirm", "home"]) == 1
    assert m.data.exists()


def test_status_says_archive_node_from_the_pruning_flags(dep):
    tmp, m, _, _ = dep
    assert cli.status_record(m, [])["archive_node"] is True        # local.yaml keeps every state
    import yaml
    y = cli.manifest_path("home")
    raw = yaml.safe_load(y.read_text())
    ch = next(s for s in raw["spec"]["services"] if s["name"] == "chain")
    pa = ch["run"]["process"]
    i = pa.index("--state-pruning")
    del pa[i:i + 2]
    y.write_text(yaml.safe_dump(raw, sort_keys=False))
    assert cli.status_record(cli.open_manifest("home"), [])["archive_node"] is False


def test_a_stop_that_leaves_a_service_running_deletes_nothing(dep, monkeypatch, capsys):
    """A launchd stop can time out without an error: the status is read again before anything is removed."""
    tmp, m, _, _ = dep
    _running(monkeypatch, {"chain"})
    monkeypatch.setattr(cli.controller, "down", lambda m, b: SimpleNamespace(failed=[]))
    assert cli.main(["delete", "home", "--confirm", "home", "--stop"]) == 1
    assert "still running after the stop" in capsys.readouterr().err and m.data.exists()


def test_keep_healthy_goes_off_before_the_stop(dep, monkeypatch):
    tmp, m, _, calls = dep
    order = []
    monkeypatch.setattr(cli, "keeper_for", lambda m: SimpleNamespace(off=lambda: order.append("keep-off")))
    state = {"up": True}

    def down(m, b):
        order.append("down")
        state["up"] = False
        return SimpleNamespace(failed=[])
    monkeypatch.setattr(cli.controller, "down", down)
    monkeypatch.setattr(cli.controller, "status", lambda m, b: [SimpleNamespace(name="chain", running=state["up"])])
    assert cli.main(["delete", "home", "--confirm", "home", "--stop"]) == 0
    assert order == ["keep-off", "down"]


def test_a_symlinked_data_folder_is_refused(dep, monkeypatch, capsys, tmp_path):
    import shutil
    tmp, m, _, _ = dep
    _running(monkeypatch, set())
    real = tmp_path / "elsewhere"
    shutil.move(str(m.data), str(real))
    m.data.symlink_to(real)
    assert cli.main(["delete", "home", "--confirm", "home"]) == 1
    assert "symbolic link" in capsys.readouterr().err and real.exists()


def test_other_files_in_the_deployment_folder_are_left(dep, monkeypatch):
    tmp, m, _, _ = dep
    _running(monkeypatch, set())
    (m.data.parent / "deployment.json").write_text("{}")
    assert cli.main(["delete", "home", "--confirm", "home"]) == 0
    assert (m.data.parent / "deployment.json").exists() and not m.data.exists()
