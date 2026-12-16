"""The daily update check and the opt-in auto-update (S6 U6): `arann upgrade --check/--auto`, `arann keep tick`."""
import json
import subprocess
from datetime import datetime, timedelta, timezone
from importlib import resources

import pytest
import yaml

from arann import installed as ins, upgrade as up
from arann.manifest import parse

NEW = "b" * 40
HERE = {"version": "0.4.0", "commit": NEW, "dirty": False, "tag": "v0.4.0", "pin": None}
NOW = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)


def manifest(tmp_path):
    raw = yaml.safe_load(resources.files("arann").joinpath("local.yaml").read_text())
    return parse(raw, deployment="dep", data=tmp_path / "data", tools_dir=tmp_path / "tools")


def fetched(*a, **k):
    return subprocess.CompletedProcess(a, 0, json.dumps({"fetched": True}), "")


@pytest.fixture
def m(tmp_path, monkeypatch):
    m = manifest(tmp_path)
    m.data.mkdir(parents=True)
    ins.record(m.data, "dep", {"processor": {"where": "local", "source": "archivist", "version": "0.4.0",
                                             "commit": NEW}}, by="t")
    monkeypatch.setattr(up, "checkout", lambda repo=None: HERE)
    monkeypatch.setattr(up, "releases_since", lambda v, repo=None: [])
    return m


def release(monkeypatch, **flags):
    pin = {"version": "0.5.0", "_signed": True, "_signature": "ok", "_tag": "v0.5.0", **flags}
    monkeypatch.setattr(ins, "latest_pin", lambda repo=None: pin)


def test_the_check_records_what_would_move_and_moves_nothing(m, monkeypatch):
    release(monkeypatch)
    body = up.check(m, run=fetched, now=NOW)
    assert body["available"] and body["code_moves"] and body["latest"] == "0.5.0" and body["behind"] == ["processor"]
    assert up.read_check(m.data)["services"][0]["name"] == "processor"
    assert ins.read(m.data)["services"]["processor"]["version"] == "0.4.0"
    assert not up.due(m.data, NOW + timedelta(hours=23)) and up.due(m.data, NOW + timedelta(hours=24))


def test_nothing_newer_is_nothing_to_move(m, monkeypatch):
    monkeypatch.setattr(ins, "latest_pin", lambda repo=None: None)
    body = up.check(m, run=fetched, now=NOW)
    assert not body["available"] and body["behind"] == []


def test_a_fetch_that_fails_is_recorded_and_stops_auto_update(m, monkeypatch):
    release(monkeypatch)
    body = up.check(m, run=lambda *a, **k: subprocess.CompletedProcess(a, 0, json.dumps(
        {"fetched": False, "fetch_error": "no network"}), ""), now=NOW)
    assert body["fetch_error"] == "no network"
    assert up.auto_allowed(body) == (False, "the release tags could not be fetched (no network)")


@pytest.mark.parametrize("flags,why", [({"_signed": False, "_signature": "no pinned key"}, "not verified"),
                                       ({"breaking": True}, "breaking"), ({"chain_write": True}, "chain")])
def test_auto_update_never_applies_an_unverified_breaking_or_chain_writing_release(m, monkeypatch, flags, why):
    release(monkeypatch, **flags)
    up.set_auto(m.data, "nightly")
    applied = []
    line = up.daily(m, now=NOW, run=fetched, apply=lambda *a, **k: applied.append(k), say=lambda s: None)
    assert not applied and "did not apply it" in line and why in line


def test_auto_update_applies_a_signed_quiet_release_to_the_planned_tag(m, monkeypatch):
    release(monkeypatch)
    applied = []
    assert "waiting for the person" in up.daily(m, now=NOW, run=fetched, apply=lambda *a, **k: applied.append(k))
    assert not applied                                              # off by default: the person decides
    up.set_auto(m.data, "nightly")
    assert up.daily(m, now=NOW + timedelta(hours=1), run=fetched) is None      # not due again within the day
    line = up.daily(m, now=NOW + timedelta(days=1), run=fetched, apply=lambda *a, **k: applied.append(k) or {},
                    say=lambda s: None)
    assert applied == [{"code_moves": True, "to": "v0.5.0", "say": applied[0]["say"]}] and "applied" in line
    assert up.read_check(m.data)["last_auto"]["outcome"] == "applied"


def test_a_failed_auto_update_is_recorded_not_raised(m, monkeypatch):
    release(monkeypatch)
    up.set_auto(m.data, "nightly")

    def boom(*a, **k):
        raise up.UpgradeError("index version did not answer")
    line = up.daily(m, now=NOW, run=fetched, apply=boom, say=lambda s: None)
    assert "auto-update failed: index version did not answer" in line
    assert up.read_check(m.data)["last_auto"]["outcome"] == "failed"


def test_cli_check_and_auto(m, monkeypatch, capsys, tmp_path):
    from arann import cli
    release(monkeypatch)
    monkeypatch.setattr(cli, "open_manifest", lambda d: m)
    monkeypatch.setattr(up, "fetch_tags", lambda run=None: None)
    assert cli.main(["upgrade", "dep", "--check"]) == 0
    assert "latest 0.5.0" in capsys.readouterr().out
    assert cli.main(["upgrade", "dep", "--auto", "nightly"]) == 1                 # the person's opt-in: --yes
    assert up.auto_mode(m.data) == "off"
    assert cli.main(["upgrade", "dep", "--auto", "nightly", "--yes"]) == 0 and up.auto_mode(m.data) == "nightly"
    assert cli.main(["upgrade", "dep", "--auto", "off"]) == 0 and up.auto_mode(m.data) == "off"


def test_keep_tick_runs_the_daily_check_and_a_failure_never_stops_it(m, monkeypatch, capsys):
    from arann import cli, keep
    monkeypatch.setattr(cli, "open_manifest", lambda d: m)
    monkeypatch.setattr(cli, "keeper_for", lambda mm: object())
    monkeypatch.setattr(keep, "should_tick", lambda st: (True, "up and resident"))
    monkeypatch.setattr(cli, "_state", lambda mm: {})
    monkeypatch.setattr(cli, "cmd_up", lambda a: 0)

    def boom(mm):
        raise RuntimeError("git broke")
    monkeypatch.setattr(up, "daily", boom)
    assert cli.main(["keep", "dep", "tick"]) == 0
    assert "update check failed (git broke)" in capsys.readouterr().out
    monkeypatch.setattr(up, "daily", lambda mm: "update available for dep: 0.4.0 → 0.5.0")
    assert cli.main(["keep", "dep", "tick"]) == 0
    assert "update available for dep" in capsys.readouterr().out


def test_the_flags_cover_every_release_a_service_crosses_not_only_the_checkout(m, monkeypatch):
    """Two deployments share a checkout: the other one already moved the code to 0.4.0 across a breaking 0.3.5;
    this one's services still run 0.3.0, so its plan counts 0.3.5 too."""
    ins.record(m.data, "dep", {"processor": {"where": "local", "source": "archivist", "version": "0.3.0",
                                             "commit": "a" * 40}}, by="t")
    monkeypatch.setattr(ins, "latest_pin", lambda repo=None: {"version": "0.4.0", "_signed": True, "_signature": "ok",
                                                              "_tag": "v0.4.0"})
    asked = []

    def since(v, repo=None):
        asked.append(v)
        return [{"tag": "v0.3.5", "version": "0.3.5", "signed": True, "signature": "ok", "pin": {"breaking": True}},
                {"tag": "v0.4.0", "version": "0.4.0", "signed": True, "signature": "ok", "pin": {}}]
    monkeypatch.setattr(up, "releases_since", since)
    monkeypatch.setattr(up, "checkout", lambda repo=None: {**HERE, "tag": "v0.4.0"})
    body = up.check(m, run=fetched, now=NOW)
    assert asked == ["0.3.0"] and body["release"]["breaking"] and not body["code_moves"]
    up.set_auto(m.data, "nightly")
    assert up.auto_allowed(body)[0] is False and "breaking" in up.auto_allowed(body)[1]


def test_auto_update_never_moves_services_to_code_in_no_release(m, monkeypatch):
    monkeypatch.setattr(ins, "latest_pin", lambda repo=None: {"version": "0.4.0", "_signed": True, "_signature": "ok",
                                                              "_tag": "v0.4.0"})
    monkeypatch.setattr(up, "checkout", lambda repo=None: {**HERE, "version": "0.4.3", "tag": "v0.4.0",
                                                           "commit": "f" * 40})
    body = up.check(m, run=fetched, now=NOW)
    assert body["available"] and not body["code_moves"] and not body["at_release"]
    assert "not exactly a verified release" in up.auto_allowed(body)[1]


def test_a_failed_auto_update_waits_for_the_person(m, monkeypatch):
    release(monkeypatch)
    up.set_auto(m.data, "nightly")

    def boom(*a, **k):
        raise up.UpgradeError("x")
    up.daily(m, now=NOW, run=fetched, apply=boom, say=lambda s: None)
    applied = []
    line = up.daily(m, now=NOW + timedelta(days=1), run=fetched, apply=lambda *a, **k: applied.append(1))
    assert not applied and "waits until the person" in line
    up.check(m, fetch=False, now=NOW + timedelta(days=1))          # the person's Check clears it (on the test's clock)
    assert up.daily(m, now=NOW + timedelta(days=2), run=fetched, apply=lambda *a, **k: applied.append(1) or {},
                    say=lambda s: None) and applied == [1]


def test_a_check_that_fails_is_stamped_so_the_next_tick_does_not_fetch_again(m, monkeypatch):
    def broken(mm):
        raise ins.InstalledError("installed.json is not readable")
    monkeypatch.setattr(up, "plan_for", lambda mm, here=None: broken(mm))
    assert "update check failed" in up.daily(m, now=NOW, run=fetched)
    assert up.read_check(m.data)["error"] == "installed.json is not readable"
    assert up.daily(m, now=NOW + timedelta(hours=1), run=fetched) is None


def test_one_upgrade_at_a_time(m):
    with up.upgrade_lock(m.data):
        with pytest.raises(up.Locked):
            with up.upgrade_lock(m.data):
                pass
    with up.upgrade_lock(m.data):                                  # released when the first one ends
        pass


def test_apply_refuses_a_plan_that_changed_and_refreshes_the_check_after(m, monkeypatch, capsys):
    from arann import cli
    release(monkeypatch)
    monkeypatch.setattr(cli, "open_manifest", lambda d: m)
    monkeypatch.setattr(up, "fetch_tags", lambda run=None: None)
    up.check(m)
    seen = up.read_check(m.data)["plan_id"]
    ran = []
    monkeypatch.setattr(up, "orchestrate", lambda *a, **k: ran.append(k) or {"applied": True})
    assert cli.main(["upgrade", "dep", "--apply", "--yes", "--expect-plan", "f" * 16]) == 1
    assert "plan changed" in capsys.readouterr().err and not ran
    stamp = up.read_check(m.data)["checked_at"]
    assert cli.main(["upgrade", "dep", "--apply", "--yes", "--expect-plan", seen]) == 0 and ran
    assert up.read_check(m.data)["checked_at"] >= stamp                         # refreshed after the apply


def test_apply_without_a_code_move_needs_the_checkout_to_be_a_verified_release(m, monkeypatch, capsys):
    from arann import cli
    monkeypatch.setattr(cli, "open_manifest", lambda d: m)
    ins.record(m.data, "dep", {"processor": {"where": "local", "source": "archivist", "version": "0.4.0",
                                             "commit": "a" * 40}}, by="t")
    monkeypatch.setattr(ins, "latest_pin", lambda repo=None: {"version": "0.4.0", "_signed": True, "_signature": "ok",
                                                              "_tag": "v0.4.0"})
    monkeypatch.setattr(up, "checkout", lambda repo=None: {**HERE, "version": "0.4.3", "commit": "f" * 40})
    ran = []
    monkeypatch.setattr(up, "orchestrate", lambda *a, **k: ran.append(k) or {"applied": True})
    assert cli.main(["upgrade", "dep", "--apply", "--yes"]) == 1
    assert "not exactly a verified release" in capsys.readouterr().err and not ran


def test_auto_update_needs_the_checkout_itself_to_be_the_verified_release(m, monkeypatch):
    """The checkout is exactly on tag v0.4.0, but that tag has no pin: latest_pin falls back to a signed 0.3.0, so
    the release looks signed. Auto-update must not converge onto 0.4.0's unverified code."""
    monkeypatch.setattr(ins, "latest_pin", lambda repo=None: {"version": "0.3.0", "_signed": True, "_signature": "ok",
                                                              "_tag": "v0.3.0"})
    ins.record(m.data, "dep", {"processor": {"where": "local", "source": "archivist", "version": "0.4.0",
                                             "commit": "a" * 40}}, by="t")
    monkeypatch.setattr(up, "checkout", lambda repo=None: {**HERE, "tag": "v0.4.0"})
    body = up.check(m, run=fetched, now=NOW)
    assert body["available"] and body["at_release"] and not body["verified_here"]
    assert "not exactly a verified release" in up.auto_allowed(body)[1]


def test_a_failed_check_keeps_a_failed_auto_update_blocking(m, monkeypatch):
    release(monkeypatch)
    up.set_auto(m.data, "nightly")

    def boom(*a, **k):
        raise up.UpgradeError("x")
    up.daily(m, now=NOW, run=fetched, apply=boom, say=lambda s: None)
    real = up.plan_for
    monkeypatch.setattr(up, "plan_for", lambda mm, here=None: (_ for _ in ()).throw(RuntimeError("git broke")))
    up.daily(m, now=NOW + timedelta(days=1), run=fetched)
    assert up.read_check(m.data)["last_auto"]["outcome"] == "failed"
    monkeypatch.setattr(up, "plan_for", real)
    applied = []
    line = up.daily(m, now=NOW + timedelta(days=2), run=fetched, apply=lambda *a, **k: applied.append(1))
    assert not applied and "waits until the person" in line
