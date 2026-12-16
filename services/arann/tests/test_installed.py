"""installed.json (S6 U2): each service's release, recorded by up/apply, compared with the latest suite pin."""
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from arann import installed as ins
from arann.manifest import host_platform, parse, tool_bin

REL = {"version": "0.3.0", "commit": "c" * 40}
T1 = datetime(2026, 12, 7, 1, tzinfo=timezone.utc)
T2 = datetime(2026, 12, 8, 1, tzinfo=timezone.utc)


def _manifest(tmp_path):
    raw = {"apiVersion": "arann/v1", "kind": "Deployment", "spec": {
        "project": "p1",
        "toolchain": {"metarium-node": {"version": "9.9", "bin": "bin/node", "localBuild": "cargo build"}},
        "services": [
            {"name": "chain", "run": {"process": ["{tool:metarium-node}"]}, "health": {"tcp": "127.0.0.1:1"}},
            {"name": "index", "run": {"process": ["echo"]}, "health": {"tcp": "127.0.0.1:2"}},
        ]}}
    return parse(raw, deployment="dep", data=tmp_path / "data", tools_dir=tmp_path / "tools")


def test_record_keeps_previous_and_skips_unchanged(tmp_path):
    e = {"index": {"where": "local", "source": "archivist", "version": "0.3.0", "commit": "a" * 40}}
    ins.record(tmp_path, "dep", e, by="arann up", now=T1)
    ins.record(tmp_path, "dep", e, by="arann up", now=T2)                       # unchanged: time kept
    body = ins.read(tmp_path)
    assert body["services"]["index"]["at"].startswith("2026-12-07") and "previous" not in body["services"]["index"]
    e2 = {"index": {**e["index"], "version": "0.4.0", "commit": "b" * 40}}
    ins.record(tmp_path, "dep", e2, by="arann upgrade", now=T2)
    s = ins.read(tmp_path)["services"]["index"]
    assert s["version"] == "0.4.0" and s["previous"]["version"] == "0.3.0" and "previous" not in s["previous"]
    ins.record(tmp_path, "dep", {"other": {"where": "appengine", "source": "console", "version": "0.4.0",
                                           "commit": "d" * 40}}, by="deploy.py")
    assert set(ins.read(tmp_path)["services"]) == {"index", "other"}          # one writer keeps the others


def test_record_refuses_unknown_fields_and_places(tmp_path):
    with pytest.raises(ins.InstalledError):
        ins.record(tmp_path, "dep", {"x": {"where": "local", "token": "s3cret"}}, by="t")
    with pytest.raises(ins.InstalledError):
        ins.record(tmp_path, "dep", {"x": {"where": "mars"}}, by="t")
    (tmp_path / "installed.json").write_text("{bad")
    with pytest.raises(ins.InstalledError):
        ins.read(tmp_path)


def test_local_entries_carry_the_release_and_the_binary_digest(tmp_path):
    m = _manifest(tmp_path)
    b = tool_bin(m.tools_dir, m.toolchain["metarium-node"], host_platform())
    b.parent.mkdir(parents=True)
    b.write_bytes(b"node-binary")
    got = ins.local_entries(m, release=REL)
    assert got["index"] == {"where": "local", "source": "archivist", **REL}
    import hashlib
    assert got["chain"]["source"] == "binary:metarium-node"
    assert got["chain"]["digest"] == hashlib.sha256(b"node-binary").hexdigest()
    assert got["chain"]["detail"]["tool_version"] == "9.9"
    assert set(ins.local_entries(m, ["index"], release=REL)) == {"index"}


def test_gcp_entries_from_the_placement():
    p = {"project": "proj", "region": "r1", "zone": "r1-a", "node": "node-1",
         "to_gcp": ["index", "media", "chain", "object-store"]}
    got = ins.gcp_entries(p, release=REL, index_version="a123")
    assert set(got) == {"index", "media", "chain"}
    assert got["index"]["where"] == "appengine" and got["index"]["detail"]["version"] == "a123"
    assert got["media"]["where"] == "cloudrun" and got["chain"]["detail"]["vm"] == "node-1"


def _pin(version, archivist, console=None, node=None):
    sources = {"archivist": {"commit": archivist}}
    if console:
        sources["console"] = {"commit": console}
    if node:
        sources["binary:metarium-node"] = {"platforms": {host_platform(): {"sha256": node}, "linux-x86_64": {"sha256": node}}}
    return {"version": version, "sources": sources}


def test_compare_marks_what_is_behind_and_not_what_is_ahead():
    inst = {"services": {
        "index": {"where": "local", "source": "archivist", "version": "0.3.0", "commit": "a" * 40},
        "console": {"where": "appengine", "source": "console", "version": "0.3.0", "commit": "b" * 40},
        "chain": {"where": "gce", "source": "binary:metarium-node", "version": "0.3.0", "digest": "1" * 64},
        "ahead": {"where": "local", "source": "archivist", "version": "0.4.3", "commit": "e" * 40}}}
    rows = {r["name"]: r for r in ins.compare(inst, _pin("0.4.0", "f" * 40, console="b" * 40, node="2" * 64))}
    assert rows["index"]["behind"] and rows["chain"]["behind"]
    assert not rows["console"]["behind"]                                   # its commit did not move
    assert not rows["ahead"]["behind"]                                     # a checkout past the release
    assert all(r["latest"] == "0.4.0" for r in rows.values())
    assert not any(r["behind"] for r in ins.compare(inst, None))
    text = "\n".join(ins.render(list(rows.values())))
    assert "→ 0.4.0 available" in text and "(current)" in text


def _git(cwd, *a):
    return subprocess.run(["git", *a], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


def test_latest_pin_reads_the_newest_tag_with_a_pin(tmp_path, monkeypatch):
    for k, v in dict(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.org", GIT_COMMITTER_NAME="t",
                     GIT_COMMITTER_EMAIL="t@example.org", GIT_CONFIG_GLOBAL="/dev/null").items():
        monkeypatch.setenv(k, v)
    SP = ins.suite_pin()
    r = tmp_path / "r"
    r.mkdir()
    _git(r, "init", "-q", "-b", "main")
    (r / "a").write_text("1")
    _git(r, "add", "-A")
    _git(r, "commit", "-qm", "one")
    sha = _git(r, "rev-parse", "HEAD")
    assert ins.latest_pin(r) is None
    pin = SP.build(product="mnem-archivist", version="0.1.0", commit=sha, breaking=False, chain_write=[],
                   migrations=[])
    _git(r, "tag", "-a", "v0.1.0", "-m", SP.embed("mnem 0.1.0\n\nbreaking: false\n", SP.unsigned(pin)))
    got = ins.latest_pin(r)
    assert got["version"] == "0.1.0" and got["_tag"] == "v0.1.0" and got["_signed"] is False


def test_where_shows_each_service_release(tmp_path, monkeypatch):
    from arann import where
    m = _manifest(tmp_path)
    ins.record(m.data, "dep", {"index": {"where": "local", "source": "archivist", "version": "0.3.0",
                                         "commit": "a" * 40}}, by="arann up")
    monkeypatch.setattr(ins, "latest_pin", lambda repo=None: {**_pin("0.4.0", "f" * 40), "_tag": "v0.4.0",
                                                              "_signed": True, "_signature": "ok"})

    def rpc(url, method, params=None):
        raise ConnectionError("down")
    pic = where.picture(m, status_rows=[], rpc=rpc)
    assert pic.latest["version"] == "0.4.0" and pic.installed[0]["behind"]
    out = pic.render()
    assert "Installed (release per service), latest 0.4.0:" in out and "arann upgrade dep --plan" in out
    assert json.loads(json.dumps(pic.as_json()))["installed"][0]["name"] == "index"


def test_a_new_mtime_alone_does_not_rotate_previous(tmp_path):
    e = {"chain": {"where": "local", "source": "binary:metarium-node", "version": "0.3.0", "commit": "a" * 40,
                   "digest": "1" * 64, "detail": {"tool_version": "9", "stamp": "10:1"}}}
    ins.record(tmp_path, "dep", e, by="t")
    ins.record(tmp_path, "dep", {"chain": {**e["chain"], "version": "0.4.0"}}, by="t")
    ins.record(tmp_path, "dep", {"chain": {**e["chain"], "version": "0.4.0",
                                           "detail": {"tool_version": "9", "stamp": "10:2"}}}, by="t")
    s = ins.read(tmp_path)["services"]["chain"]
    assert s["previous"]["version"] == "0.3.0" and s["detail"]["stamp"] == "10:2"


@pytest.mark.parametrize("pin", [{"sources": {"archivist": "x"}}, {"sources": [1]}, {"version": "1"}, "x",
                                 {"sources": {"binary:metarium-node": {"platforms": "x"}}}])
def test_a_malformed_pin_never_crashes_compare(pin):
    inst = {"services": {"index": {"where": "local", "source": "archivist", "version": "0.3.0", "commit": "a"},
                         "chain": {"where": "gce", "source": "binary:metarium-node", "version": "0.3.0"},
                         "bad": "not a dict"}}
    rows = ins.compare(inst, pin)
    assert {r["name"] for r in rows} == {"index", "chain"} and not any(r["behind"] for r in rows)


def test_a_binary_with_a_different_digest_is_behind_even_at_the_same_version():
    inst = {"services": {"chain": {"where": "local", "source": "binary:metarium-node", "version": "0.4.0",
                                   "digest": "1" * 64},
                         "vm": {"where": "gce", "source": "binary:metarium-node", "version": "0.3.0"}}}
    rows = {r["name"]: r for r in ins.compare(inst, _pin("0.4.0", "f" * 40, node="2" * 64))}
    assert rows["chain"]["behind"]
    assert rows["vm"]["behind"]                       # no digest recorded: an older release is behind


def test_up_records_only_what_it_started_and_marks_the_rest_unknown(tmp_path, monkeypatch):
    from arann import cli, controller
    m = _manifest(tmp_path)
    monkeypatch.setattr(ins, "archivist_release", lambda repo=None: REL)
    ins.record(m.data, "dep", {"chain": {"where": "local", "source": "binary:metarium-node", "version": "0.2.0"}},
               by="t")
    cli._record_installed_local(m, controller.UpResult(started=["index"], waiting={}))
    s = ins.read(m.data)["services"]
    assert s["index"]["version"] == "0.3.0"
    assert s["chain"]["version"] == "0.2.0"           # already running and known: left as it was
    m2 = _manifest(tmp_path / "two")
    cli._record_installed_local(m2, controller.UpResult(started=[], waiting={"index": "no founding"}))
    s = ins.read(m2.data)["services"]
    assert s["chain"]["version"] == "unknown" and "index" not in s


def test_apply_records_the_parts_with_the_node_digest(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from arann import gcpapply, gcpplace
    from arann.gcprender import NodeBinary
    monkeypatch.setattr(ins, "archivist_release", lambda repo=None: REL)
    monkeypatch.setattr(gcpplace, "read", lambda data: {"project": "p", "region": "r", "zone": "z", "node": "n",
                                                        "to_gcp": ["chain", "media"]})
    built = []
    run = SimpleNamespace(data=tmp_path, say=lambda s: None, version_id=lambda: built.append(1) or "a1",
                          plan=SimpleNamespace(deployment="dep", settings=SimpleNamespace(
                              node_binary=NodeBinary("gs://b/n", "3" * 64))))
    gcpapply._record_installed_parts(run)
    s = ins.read(tmp_path)["services"]
    assert s["chain"]["digest"] == "3" * 64 and s["media"]["source"] == "archivist" and "index" not in s
    assert built == []                                # no App Engine assembly when the index is not placed


def test_where_survives_a_crafted_pin(tmp_path, monkeypatch):
    from arann import where
    m = _manifest(tmp_path)
    ins.record(m.data, "dep", {"index": {"where": "local", "source": "archivist", "version": "0.3.0"}}, by="t")
    monkeypatch.setattr(ins, "latest_pin", lambda repo=None: {"sources": [1], "_tag": "v9.0.0", "_signed": False,
                                                              "_signature": "x"})
    pic = where.picture(m, status_rows=[], rpc=lambda *a, **k: (_ for _ in ()).throw(ConnectionError()))
    assert pic.installed_error and "Installed" in pic.render()


def test_arann_up_never_restamps_a_console_service_arann_console_recorded(tmp_path, monkeypatch):
    """S4b's local console services are recorded by `arann console` with the mnem-cloud commit; `arann up`
    restarting them must not overwrite that with the Archivist's commit."""
    import sys
    import types
    from importlib import resources
    import yaml
    from arann.manifest import parse
    raw = yaml.safe_load(resources.files("arann").joinpath("local.yaml").read_text())
    m = parse(raw, deployment="dep", data=tmp_path / "data", tools_dir=tmp_path / "tools")
    m.data.mkdir(parents=True)
    names = [s.name for s in m.local_services()]
    mine, by_name = names[0], names[1]
    ins.record(m.data, "dep", {mine: {"where": "local", "source": "console", "version": "0.4.0",
                                      "commit": "c" * 40, "detail": {"tool_dir": "/x"}}}, by="arann console")
    fake = types.ModuleType("arann.console")
    fake.SERVICES = (by_name,)
    monkeypatch.setitem(sys.modules, "arann.console", fake)
    import arann
    monkeypatch.setattr(arann, "console", fake, raising=False)
    got = ins.local_entries(m, prior=ins.read(m.data)["services"],
                            release={"version": "0.5.0", "commit": "a" * 40})
    assert mine not in got and by_name not in got and len(got) == len(names) - 2
    ins.record_local(m)
    assert ins.read(m.data)["services"][mine]["commit"] == "c" * 40
