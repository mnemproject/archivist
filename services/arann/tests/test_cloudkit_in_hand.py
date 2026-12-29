"""One real console kit, when CLOUD_KIT names its folder: does THIS arann accept it, and can it call it?

The other kit tests (test_console_bridge.py) use a made-up kit. The nightly sets CLOUD_KIT for the tests of a new
kit and for every release's gate, to the kit about to be carried, so a kit whose deploy tool dropped a flag arann passes, or whose code this Python cannot read, is stopped there
and not in somebody's upgrade. Without CLOUD_KIT there is nothing to look at."""
import ast
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from arann import cloudkit
from arann import console_bridge as cb

KIT = os.environ.get("CLOUD_KIT")
pytestmark = pytest.mark.skipif(not KIT, reason="no CLOUD_KIT: no real console kit to look at")


def test_arann_accepts_the_kit_and_python_can_read_it():
    body = cloudkit.verify(Path(KIT))
    for rel in body["files"]:
        if rel.endswith(".py"):
            ast.parse((Path(KIT) / rel).read_bytes(), rel)


def test_the_kits_deploy_tool_takes_every_flag_arann_passes(tmp_path):
    kit, commit = Path(KIT), cloudkit.verify(Path(KIT))["source_commit"]
    calls = []

    class M:
        data = tmp_path
    settings = tmp_path / "s.json"
    settings.write_text("{}")
    entries = {"console": {"commit": "0" * 40, "detail": {"settings": str(settings)}}}
    root = tmp_path / "release"
    (root / "services").mkdir(parents=True)
    (root / "services" / "_cloudkit").symlink_to(kit)
    go = cb.console_upgrader(M, {"version": "0.9.0"}, call=lambda argv: calls.append(argv) or 0, repo_root=root)
    assert go(entries, {"sources": {"console": {"commit": commit}}}) == ["console"]
    [argv] = calls
    said = subprocess.run([sys.executable, "-B", argv[1], "--help"], capture_output=True, text=True, timeout=60)
    assert said.returncode == 0, said.stderr
    known = set(re.findall(r"--[a-z][a-z-]*", said.stdout))
    assert "upgrade" in said.stdout and {a for a in argv[2:] if a.startswith("--")} <= known
