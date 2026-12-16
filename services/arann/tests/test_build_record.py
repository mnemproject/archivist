"""What build a local service starts as (auto-update plan S2): arann's launcher writes <data>/build/<svc>.json at
every start and points the service at it; the service's /version reads it (content.build_info)."""
import json
import os
import sys
from pathlib import Path

from arann import installed as ins
from arann import launch
from arann.manifest import parse

REPO = Path(__file__).resolve().parents[3]


def _m(tmp_path):
    raw = {"apiVersion": "arann/v1", "kind": "Deployment", "spec": {
        "project": "p",
        "toolchain": {"fake-gcs-server": {"version": "1.0", "bin": "fgs", "localBuild": "x"}},
        "services": [
            {"name": "index", "run": {"process": [sys.executable, "-m", "uvicorn"]}, "health": {"tcp": "127.0.0.1:1"}},
            {"name": "object-store", "run": {"process": ["{tool:fake-gcs-server}"]}, "health": {"tcp": "127.0.0.1:2"}},
            {"name": "mine", "run": {"process": ["my-worker"]}, "health": {"tcp": "127.0.0.1:3"}},
        ]}}
    return parse(raw, deployment="dep", data=tmp_path / "data", tools_dir=tmp_path / "tools")


def test_core_pin_reads_the_wheelhouse_pin():
    pin = ins.core_pin(REPO)
    line = [ln for ln in (REPO / "services/_wheels/mnem-core.txt").read_text().splitlines()
            if ln.startswith("mnem-core==")][0]
    assert line == f"mnem-core=={pin['version']} --hash=sha256:{pin['sha256']}"
    assert ins.core_pin(Path("/nonexistent")) == {}


def test_build_record_names_the_release_and_the_core(tmp_path):
    rec = ins.build_record("index", root=REPO, release={"version": "0.9.1", "commit": "c" * 40, "dirty": True})
    assert rec == {"schema": "mnem-build/v1", "service": "index", "version": "0.9.1", "commit": "c" * 40,
                   "mnem_core": ins.core_pin(REPO), "root": str(REPO), "dirty": True}
    real = ins.build_record("index", root=REPO)              # from this checkout, through ops/version.py
    assert real["commit"] and real["version"] != "unknown"


def test_write_then_read_keeps_the_pid_of_this_start(tmp_path):
    p = ins.write_build(tmp_path, "index", {"schema": "mnem-build/v1", "service": "index", "version": "1.0.0"})
    assert p == tmp_path / "build" / "index.json"
    body = ins.read_build(tmp_path, "index")
    assert body["pid"] == os.getpid() and body["version"] == "1.0.0" and body["started_at"]
    p.write_text(json.dumps({"schema": "other"}))
    assert ins.read_build(tmp_path, "index") is None
    assert ins.read_build(tmp_path, "nothing") is None


def test_the_launcher_points_only_the_archivists_own_code_at_a_build_file(tmp_path):
    m = _m(tmp_path)
    _, env, _ = launch.prepared(m, m.service("index"), {})
    assert env["MNEM_BUILD_FILE"] == str(tmp_path / "data" / "build" / "index.json")
    assert env["MNEM_BUILD_SERVICE"] == "index"
    for name in ("object-store", "mine"):       # a pinned third-party emulator; an operator's own service
        _, env, _ = launch.prepared(m, m.service(name), {})
        assert "MNEM_BUILD_FILE" not in env, name


def test_record_start_writes_what_the_service_then_reads(tmp_path, monkeypatch):
    from content import build_info as bi
    m = _m(tmp_path)
    _, env, _ = launch.prepared(m, m.service("index"), {})
    assert launch.not_ready(m, m.service("index"), {}) is None
    assert not (tmp_path / "data" / "build").exists(), "a dry run (prepared / not_ready) writes nothing"
    p = launch.record_start(m, m.service("index"), env)
    assert p == Path(env["MNEM_BUILD_FILE"]) and p.is_file()
    seen = bi.build_info("index", env=env, tree=None)
    rec = ins.read_build(m.data, "index")
    assert seen["version"] == rec["version"] and seen["commit"] == rec["commit"] and seen["service"] == "index"
    assert launch.record_start(m, m.service("mine"), {}) is None


def test_a_record_that_cannot_be_written_never_stops_the_start(tmp_path, monkeypatch):
    m = _m(tmp_path)
    _, env, _ = launch.prepared(m, m.service("index"), {})

    def boom(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(ins, "write_build", boom)
    assert launch.record_start(m, m.service("index"), env) is None
