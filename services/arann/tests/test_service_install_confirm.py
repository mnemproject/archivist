"""arann confirms what a service RUNS before a `service_install` is filed (auto-update plan S3), and keeps what
could not be filed (the custodian's signature waits) pending until it is filed or no longer true."""
import os
import sys
from datetime import datetime, timedelta, timezone

from arann import installed as ins
from arann.manifest import parse

V = {"version": "0.5.0", "commit": "c" * 40}
CORE = {"version": "0.17.1", "sha256": "ab" * 32}


def _m(tmp_path):
    raw = {"apiVersion": "arann/v1", "kind": "Deployment", "spec": {"project": "p", "services": [
        {"name": "index", "run": {"process": [sys.executable]}, "health": {"http": "http://127.0.0.1:8067/health"}},
        {"name": "ticker", "run": {"process": [sys.executable]}, "health": {"process": True}},
    ]}}
    return parse(raw, deployment="home", data=tmp_path / "data", tools_dir=tmp_path / "tools")


def test_an_http_service_is_confirmed_by_its_own_version_route(tmp_path):
    m = _m(tmp_path)
    asked = []

    def fetch(url):
        asked.append(url)
        return {**V, "service": "index", "mnem_core": CORE}
    c = ins.confirm(m, "index", V, fetch=fetch)
    assert c["ok"] and c["confirmed_by"] == "version_probe" and asked == ["http://127.0.0.1:8067/version"]
    assert not ins.confirm(m, "index", {**V, "version": "0.6.0"}, fetch=fetch)["ok"]
    assert not ins.confirm(m, "index", V, fetch=lambda u: None)["ok"]
    assert not ins.confirm(m, "index", V, fetch=lambda u: {"version": "unknown", "commit": ""})["ok"]
    assert not ins.confirm(m, "nope", V, fetch=fetch)["ok"]


def test_a_worker_is_confirmed_by_a_live_start_record_newer_than_the_restart(tmp_path):
    m = _m(tmp_path)
    t0 = datetime.now(timezone.utc)
    assert "no start record" in ins.confirm(m, "ticker", V)["why"]
    ins.write_build(m.data, "ticker", {"schema": ins.BUILD_SCHEMA, **V}, pid=os.getpid(), now=t0)
    assert ins.confirm(m, "ticker", V, since=t0)["ok"]
    assert ins.confirm(m, "ticker", V, since=t0)["confirmed_by"] == "start_record"
    assert "before this restart" in ins.confirm(m, "ticker", V, since=t0 + timedelta(seconds=5))["why"]
    assert "not running" in ins.confirm(m, "ticker", V, alive=lambda pid: False)["why"]


def test_the_record_is_built_from_what_the_service_said(tmp_path):
    m = _m(tmp_path)
    ins.record(m.data, "home", {"index": {"where": "local", "source": "archivist", "version": "0.4.0",
                                          "commit": "b" * 40}}, by="arann up")
    ins.record(m.data, "home", {"index": {"where": "local", "source": "archivist", **V}}, by="arann up")
    c = ins.confirm(m, "index", V, fetch=lambda u: {**V, "mnem_core": CORE, "extra": "ignored"})
    rec = ins.install_record(m, "index", c, by="arann upgrade")
    assert rec["version"] == "0.5.0" and rec["previous_version"] == "0.4.0" and rec["mnem_core"] == CORE
    assert rec["confirmed_by"] == "version_probe" and rec["deployment"] == "home" and "extra" not in rec
    import pytest
    with pytest.raises(ins.InstalledError):
        ins.install_record(m, "index", {"ok": False, "why": "no"}, by="x")


def test_unfiled_records_wait_and_are_dropped_once_no_longer_true(tmp_path):
    m = _m(tmp_path)
    ins.record(m.data, "home", {"index": {"where": "local", "source": "archivist", **V}}, by="arann up")
    rec = ins.install_record(m, "index", ins.confirm(m, "index", V, fetch=lambda u: dict(V)), by="t")
    calls = []

    def refused(tool, params):
        calls.append((tool, params))
        return {"status": "failed", "reason": "the wallet did not answer"}
    out = ins.file_installs(m, [rec], refused, say=lambda s: None)
    assert out["status"] == "pending" and ins.read_pending(m.data) == [rec]

    def ok(tool, params):
        calls.append((tool, params))
        return {"status": "done", "filed": params["records"]}
    assert ins.file_installs(m, [], ok)["status"] == "done"        # the pending one is filed on the next call
    assert calls[-1] == ("file_service_installs", {"records": [rec]}) and ins.read_pending(m.data) == []

    ins.file_installs(m, [rec], refused, say=lambda s: None)
    ins.record(m.data, "home", {"index": {"where": "local", "source": "archivist", "version": "0.6.0",
                                          "commit": "d" * 40}}, by="arann up")    # it moved since
    n = len(calls)
    assert ins.file_installs(m, [], ok) == {"status": "done", "filed": []} and len(calls) == n
    assert ins.read_pending(m.data) == []


def test_an_unreachable_toolbox_never_raises(tmp_path):
    m = _m(tmp_path)

    def gone(tool, params):
        raise SystemExit("toolbox unreachable")
    ins.record(m.data, "home", {"index": {"where": "local", "source": "archivist", **V}}, by="arann up")
    rec = ins.install_record(m, "index", ins.confirm(m, "index", V, fetch=lambda u: dict(V)), by="t")
    assert ins.file_installs(m, [rec], gone, say=lambda s: None)["status"] == "pending"


def test_with_no_toolbox_the_records_wait_and_say_why(tmp_path):
    m = _m(tmp_path)
    ins.record(m.data, "home", {"index": {"where": "local", "source": "archivist", **V}}, by="arann up")
    rec = ins.install_record(m, "index", ins.confirm(m, "index", V, fetch=lambda u: dict(V)), by="t")
    out = ins.file_installs(m, [rec], None, say=lambda s: None)
    assert out["status"] == "pending" and "runs no toolbox" in out["reason"] and ins.read_pending(m.data) == [rec]
