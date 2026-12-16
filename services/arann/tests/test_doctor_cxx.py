"""arann doctor: the C++ headers a from-source build needs, and the disk it takes (A9 finding, 2026-12-03)."""
from __future__ import annotations

from pathlib import Path

import yaml

from arann import doctor
from arann.manifest import parse

TEMPLATE = Path(__file__).resolve().parents[1] / "arann" / "local.yaml"


def _m(tmp_path):
    return parse(yaml.safe_load(TEMPLATE.read_text()), deployment="home", data=tmp_path / "d",
                 tools_dir=tmp_path / "t", plat="darwin-arm64")


def _run(tmp_path, cxx, free_gb=100):
    return {c.name: c for c in doctor.run(_m(tmp_path), java=lambda: (21, "openjdk 21"), in_use=lambda p: False,
                                          which=lambda n: "/usr/bin/" + n, free_bytes=lambda p: free_gb * 10**9,
                                          cxx=cxx)}


def test_broken_cxx_headers_are_named_with_the_fix(tmp_path):
    c = _run(tmp_path, lambda: (False, "/usr/bin/c++"))["c++ headers"]
    assert not c.ok and not c.required
    assert "metarium-node" in c.detail and "xcode-select --install" in c.detail and "-isystem" in c.detail


def test_working_cxx_passes(tmp_path):
    assert _run(tmp_path, lambda: (True, "/usr/bin/c++"))["c++ headers"].ok


def test_building_from_source_wants_more_disk(tmp_path):
    checks = _run(tmp_path, lambda: (True, "c++"), free_gb=17)
    assert checks["disk"].ok and not checks["disk to build"].ok and "25 GB" in checks["disk to build"].detail


def test_nothing_to_build_means_no_build_checks(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor, "is_installed", lambda *a: True)
    checks = _run(tmp_path, lambda: (False, "c++"))
    assert "c++ headers" not in checks and "disk to build" not in checks


def test_the_real_probe_returns_a_verdict_without_raising():
    ok, where = doctor._cxx()
    assert isinstance(ok, bool) and isinstance(where, str)


def test_a_tool_built_from_source_says_adopt_not_fetch(tmp_path):
    checks = _run(tmp_path, lambda: (True, "c++"))
    assert "arann adopt home metarium-node" in checks["tool metarium-node"].detail
    assert "run: arann fetch home" in checks["tool fake-gcs-server"].detail
