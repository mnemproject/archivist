"""B2: the console's ports (8075-8078) are named when another program holds them, on an older deployment whose
manifest never listed them: `arann ports` and `arann doctor` say which port and what to do."""
from __future__ import annotations

import json
from pathlib import Path

import yaml

from arann import cli, doctor, ports
from arann.manifest import parse

TEMPLATE = Path(__file__).resolve().parents[1] / "arann" / "local.yaml"


def _older_manifest(tmp_path, offset=0):
    """A manifest from before the console: none of the services that use 8075-8078."""
    raw = yaml.safe_load(TEMPLATE.read_text())
    raw["spec"]["portOffset"] = offset
    raw["spec"]["services"] = [s for s in raw["spec"]["services"]
                               if not (set(ports.CONSOLE_PORTS) & {int(str(x).split(":")[1].rstrip("}")) for x in s.get("ports") or []
                                                                  if "{port:" in str(x)})]
    return parse(raw, deployment="old", data=tmp_path / "d", tools_dir=tmp_path / "t", plat="darwin-arm64")


def test_console_clashes_are_only_ports_the_manifest_does_not_name_and_something_holds():
    held = {8075, 8077, 8176}
    assert ports.console_clashes(0, [], in_use=held.__contains__) == [8075, 8077]
    assert ports.console_clashes(0, [8075], in_use=held.__contains__) == [8077]      # the doctor's own check covers it
    assert ports.console_clashes(100, [], in_use=held.__contains__) == [8176]        # the block's offset
    assert ports.console_clashes(0, [], in_use=lambda p: False) == []
    assert "lsof -nP -iTCP:8075" in ports.clash_advice(8075)


def test_doctor_names_a_clash_on_a_console_port_an_older_manifest_never_listed(tmp_path):
    m = _older_manifest(tmp_path)
    assert not (set(ports.CONSOLE_PORTS) & {p for s in m.services for p in s.ports})
    busy = {8076}
    checks = doctor.run(m, in_use=busy.__contains__, java=lambda: (17, "17"), which=lambda n: "/x/" + n,
                        free_bytes=lambda p: 10**12, cxx=lambda: (True, "c++"))
    bad = [c for c in checks if c.name == "port 8076 (console)"]
    assert len(bad) == 1 and not bad[0].ok and not bad[0].required and "lsof" in bad[0].detail
    assert "port 8075 (console)" not in {c.name for c in checks}
    assert doctor.ok(checks) or all(c.ok for c in checks if c.required)            # a warning, never a FAIL
    again = doctor.run(m, in_use=lambda p: p == 8176, offset=100, java=lambda: (17, "17"), which=lambda n: "/x/" + n,
                       free_bytes=lambda p: 10**12, cxx=lambda: (True, "c++"))
    assert "port 8176 (console)" in {c.name for c in again}


def test_arann_ports_lists_the_clash_under_its_deployment(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ARANN_HOME", str(tmp_path / "home"))
    (tmp_path / "home" / "_arann").mkdir(parents=True)
    (tmp_path / "home" / "_arann" / "ports.json").write_text(json.dumps({"format": ports.FORMAT, "blocks": {"old": 1}}))
    monkeypatch.setattr(ports, "port_in_use", lambda p: p == 8177)
    assert cli.main(["ports"]) == 0
    out = capsys.readouterr().out
    assert "old" in out and "CLASH" in out and "port 8177" in out and "lsof" in out
    assert cli.main(["ports", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["blocks"][0]["console_clashes"] == [8177]
    monkeypatch.setattr(ports, "port_in_use", lambda p: False)
    assert cli.main(["ports"]) == 0
    assert "CLASH" not in capsys.readouterr().out


def test_arann_ports_lists_the_oldest_deployments_too_and_says_when_the_manifest_cannot_be_read(
        tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    monkeypatch.setenv("ARANN_HOME", str(home))
    (home / "oldest" / "arann").mkdir(parents=True)
    (home / "oldest" / "arann" / "something.txt").write_text("x")                  # made before port blocks: block 0
    monkeypatch.setattr(ports, "port_in_use", lambda p: p == 8078)
    assert cli.main(["ports", "--json"]) == 0
    row = json.loads(capsys.readouterr().out)["blocks"][0]
    assert row["deployment"] == "oldest" and row["registered"] is False and row["offset"] == 0
    assert row["console_clashes"] == [8078] and row["manifest_readable"] is False
    assert cli.main(["ports"]) == 0
    out = capsys.readouterr().out
    assert "unregistered" in out and "manifest cannot be read" in out and "arann init oldest --refresh" in out
    assert "another program" in ports.clash_advice(8078) and "cannot be read" not in ports.clash_advice(8078)
