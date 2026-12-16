"""B1: scheduled backups (`arann backup <dep> schedule on|off|status|tick`, backupsched.py). The timer is
keep-healthy's machinery with another label and command; a tick is `backup now --data` through the same code
(`cli._backup_now`), so it is rollback-aware exactly as that is. launchctl and systemctl are recording doubles;
the chain and the services are the doubles of test_backup."""
from __future__ import annotations

import json
import os
import plistlib
import time
from pathlib import Path

import pytest

from arann import backup as bk
from arann import backupsched as sched
from arann import cli, keep

from test_backup import (BEFORE, _cli_world, _physical_disks, _scratch_home, _state_file, _write)  # noqa: F401
from test_keep import Run

RESIDENT = {"backend": "launchd", "up": True}


def _fake_scheduler(monkeypatch, tmp_path, system="Darwin"):
    run = Run()
    real = sched.Scheduler

    def make(deployment, **kw):
        kw.update(system=system, run=run, agents_dir=tmp_path / "agents", units_dir=tmp_path / "units",
                  arann=lambda: "/venv/bin/arann")
        return real(deployment, **kw)
    monkeypatch.setattr(sched, "Scheduler", make)
    return run


def _config(data):
    return json.loads((data / "backup" / "schedule.json").read_text())


# ---- the pure parts ----------------------------------------------------------------------------------------

def test_the_timer_runs_a_tick_under_its_own_label():
    assert sched.argv("/v/arann", "zeta") == ["/v/arann", "backup", "zeta", "schedule", "tick"]
    assert sched.label("zeta") == "com.mnem.arann.zeta.backup"
    assert ".svc." not in sched.label("zeta") and sched.label("zeta") != keep.keep_label("zeta")


def test_the_config_roundtrips_and_refuses_what_would_hammer_the_disk(tmp_path):
    data = tmp_path / "d"
    data.mkdir()
    rec = sched.write_config(data, every_h=6, stop=True, keep_n=5, keep_data=2, now_iso="2026-12-08T00:00:00Z")
    assert sched.read_config(data) == {"every_s": 6 * 3600, "stop": True, "keep": 5, "keep_data": 2,
                                       "since": "2026-12-08T00:00:00Z", "vaults": None} and rec["every_s"] == 21600
    for bad in (0.5, 0, -1):
        with pytest.raises(bk.BackupError, match="at least 1 hour"):
            sched.write_config(data, every_h=bad, stop=False, keep_n=1, keep_data=1, now_iso="x")
    with pytest.raises(bk.BackupError, match="at least 1"):
        sched.write_config(data, every_h=2, stop=False, keep_n=0, keep_data=1, now_iso="x")
    (data / "backup" / "schedule.json").write_text("{not json")
    assert sched.read_config(data) is None                 # a broken file is no schedule, never a crash
    sched.remove_config(data)
    sched.remove_config(data)                              # and removing twice is fine


def test_due_follows_the_last_data_backup():
    cfg = {"every_s": 3600}
    assert sched.due(cfg, None, 1000.0)[0] is True
    assert sched.due(cfg, {"data": None, "at": 999.0}, 1000.0)[0] is True        # custody-only does not count
    last = {"data": {"at": 1000.0}}
    assert sched.due(cfg, last, 1000.0 + 3000)[0] is False
    assert sched.due(cfg, last, 1000.0 + 3240)[0] is True                        # 90%: a timer is never early
    assert sched.next_due(cfg, last) == bk._iso(1000.0 + 3240) and sched.next_due(cfg, None) is None


def test_the_plist_carries_the_interval_and_no_setting(tmp_path, monkeypatch):
    run = _fake_scheduler(monkeypatch, tmp_path)
    k = sched.Scheduler("zeta", home=tmp_path / "h", log=tmp_path / "h/zeta/arann/logs/b.log",
                        env={"PATH": "/usr/bin", "HOME": "/Users/x"})
    k.on(None, interval=6 * 3600)                    # a custody-only schedule needs no resident deployment
    pl = plistlib.loads((tmp_path / "agents" / "com.mnem.arann.zeta.backup.plist").read_bytes())
    assert pl["StartInterval"] == sched.TICK_S == 3600 and pl["RunAtLoad"] is False and pl["Label"] == "com.mnem.arann.zeta.backup"
    assert pl["ProgramArguments"][-4:] == ["backup", "zeta", "schedule", "tick"]
    assert k.is_on()
    k.off()
    assert not k.is_on() and not (tmp_path / "agents" / "com.mnem.arann.zeta.backup.plist").exists()


def test_the_linux_units_say_what_they_are(tmp_path, monkeypatch):
    _fake_scheduler(monkeypatch, tmp_path, system="Linux")
    k = sched.Scheduler("zeta", home=tmp_path / "h", log=tmp_path / "h/b.log", env={"PATH": "/usr/bin"})
    k.on(None)
    timer = (tmp_path / "units" / "com.mnem.arann.zeta.backup.timer").read_text()
    service = (tmp_path / "units" / "com.mnem.arann.zeta.backup.service").read_text()
    assert "OnCalendar=hourly" in timer and "Persistent=true" in timer and "OnUnitActiveSec" not in timer \
        and "scheduled backup" in timer and "keep-healthy" not in timer + service
    assert '"schedule"' in service and '"tick"' in service


def test_keep_healthy_is_unchanged_by_the_refactor(tmp_path):
    k = keep.Keeper("zeta", home=tmp_path / "h", log=tmp_path / "l", env={"PATH": "/usr/bin"}, system="Linux",
                    run=Run(), agents_dir=tmp_path / "a", units_dir=tmp_path / "u", arann=lambda: "/v/arann")
    k.on("launchd")
    assert "keep-healthy" in (tmp_path / "u" / "com.mnem.arann.zeta.keep.timer").read_text()
    assert f"OnUnitActiveSec={keep.INTERVAL}" in (tmp_path / "u" / "com.mnem.arann.zeta.keep.timer").read_text()
    with pytest.raises(keep.KeepError, match="not running resident"):
        k.on("session")


# ---- through the cli ---------------------------------------------------------------------------------------

def test_on_writes_the_settings_and_loads_the_timer(tmp_path, monkeypatch, capsys):
    data, calls = _cli_world(tmp_path, monkeypatch, running=False)
    run = _fake_scheduler(monkeypatch, tmp_path)
    assert cli.main(["backup", "zeta", "schedule", "on", "--every", "12", "--keep", "7", "--keep-data", "2"]) == 0
    out = capsys.readouterr().out
    assert "every 12 h" in out and "com.mnem.arann.zeta.backup" in out and "--stop" in out
    cfg = _config(data)
    assert (cfg["every_s"], cfg["stop"], cfg["keep"], cfg["keep_data"]) == (43200, False, 7, 2)
    pl = plistlib.loads((tmp_path / "agents" / "com.mnem.arann.zeta.backup.plist").read_bytes())
    assert pl["StartInterval"] == 3600            # fires hourly; the 12 h is `due`'s
    assert cli.main(["backup", "zeta", "schedule", "status", "--json"]) == 0
    st = json.loads(capsys.readouterr().out)
    assert st["on"] is True and st["settings"]["every_s"] == 43200 and st["next_due"] is None
    assert calls == []                                                          # nothing was stopped or started
    assert cli.main(["backup", "zeta", "schedule", "off"]) == 0
    assert not (data / "backup" / "schedule.json").exists() and not run.loaded


def test_stop_is_refused_for_a_session_deployment_and_nothing_is_left_behind(tmp_path, monkeypatch, capsys):
    data, calls = _cli_world(tmp_path, monkeypatch, running=False)              # backend: session
    _fake_scheduler(monkeypatch, tmp_path)
    assert cli.main(["backup", "zeta", "schedule", "on", "--stop"]) == 1
    assert "not resident" in capsys.readouterr().err
    assert not (data / "backup" / "schedule.json").exists() and not (tmp_path / "agents").exists()


def test_a_timer_that_will_not_load_leaves_no_settings(tmp_path, monkeypatch, capsys):
    data, _calls = _cli_world(tmp_path, monkeypatch, running=False)
    real = sched.Scheduler

    def make(deployment, **kw):
        kw.update(system="Darwin", run=Run(fail=("bootstrap",)), agents_dir=tmp_path / "agents",
                  units_dir=tmp_path / "units", arann=lambda: "/v/arann")
        return real(deployment, **kw)
    monkeypatch.setattr(sched, "Scheduler", make)
    assert cli.main(["backup", "zeta", "schedule", "on"]) == 1
    assert "bootstrap" in capsys.readouterr().err and not (data / "backup" / "schedule.json").exists()


def test_an_unusable_target_or_interval_is_said_before_anything_is_set(tmp_path, monkeypatch, capsys):
    data, _c = _cli_world(tmp_path, monkeypatch, running=False)
    _fake_scheduler(monkeypatch, tmp_path)
    assert cli.main(["backup", "zeta", "schedule", "on", "--every", "0.2"]) == 1
    assert "at least 1 hour" in capsys.readouterr().err
    monkeypatch.setattr(bk, "preflight", lambda **k: (_ for _ in ()).throw(bk.BackupError("not encrypted")))
    assert cli.main(["backup", "zeta", "schedule", "on"]) == 1
    assert "not encrypted" in capsys.readouterr().err and not (data / "backup" / "schedule.json").exists()


def _set(data, **kw):
    sched.write_config(data, every_h=kw.pop("every_h", 24), stop=kw.pop("stop", False), keep_n=14, keep_data=3,
                       now_iso=bk._iso(time.time()))


def test_a_tick_with_no_schedule_does_nothing(tmp_path, monkeypatch, capsys):
    data, calls = _cli_world(tmp_path, monkeypatch, running=False)
    assert cli.main(["backup", "zeta", "schedule", "tick"]) == 0
    assert "no schedule is set" in capsys.readouterr().out and calls == []
    assert not (data / "backup" / "last.json").exists()


def test_a_due_tick_copies_the_data_part_and_a_second_one_is_not_due(tmp_path, monkeypatch, capsys):
    data, calls = _cli_world(tmp_path, monkeypatch, running=False)
    _set(data)
    assert cli.main(["backup", "zeta", "schedule", "tick"]) == 0
    out = capsys.readouterr().out
    assert "no data backup yet" in out and "done" in out and calls == []
    last = json.loads((data / "backup" / "last.json").read_text())
    assert last["data"]["finalized"] == 777 and _state_file(data) == BEFORE and not bk.copy_lock(data).exists()
    assert cli.main(["backup", "zeta", "schedule", "tick"]) == 0
    assert "not due" in capsys.readouterr().out
    assert json.loads((data / "backup" / "last.json").read_text())["snapshot"] == last["snapshot"]
    # and a day later it is due again
    rec = json.loads((data / "backup" / "last.json").read_text())
    rec["data"]["at"] -= 25 * 3600
    (data / "backup" / "last.json").write_text(json.dumps(rec))
    assert cli.main(["backup", "zeta", "schedule", "tick"]) == 0
    assert json.loads((data / "backup" / "last.json").read_text())["snapshot"] != last["snapshot"]


def test_a_tick_with_stop_stops_copies_and_starts_again_and_puts_the_state_back(tmp_path, monkeypatch, capsys):
    data, calls = _cli_world(tmp_path, monkeypatch)                  # running
    (data / "arann-state.json").write_text(json.dumps(RESIDENT))
    _set(data, stop=True)
    assert cli.main(["backup", "zeta", "schedule", "tick"]) == 0
    assert calls == ["down", "up"] and _state_file(data) == RESIDENT and not bk.copy_lock(data).exists()
    assert json.loads((data / "backup" / "last.json").read_text())["data"] is not None


def test_a_tick_whose_restart_fails_is_rollback_aware_and_exits_1(tmp_path, monkeypatch, capsys):
    data, calls = _cli_world(tmp_path, monkeypatch, up_rc=1)
    (data / "arann-state.json").write_text(json.dumps(RESIDENT))
    _set(data, stop=True)
    assert cli.main(["backup", "zeta", "schedule", "tick"]) == 1
    cap = capsys.readouterr()
    assert calls == ["down", "up"] and _state_file(data) == RESIDENT        # keep-healthy starts it next tick
    assert "did not start again" in cap.err and "finished with exit 1" in cap.out
    assert not bk.copy_lock(data).exists()


def test_a_tick_that_crashes_mid_copy_leaves_a_lock_the_next_tick_settles(tmp_path, monkeypatch, capsys):
    data, calls = _cli_world(tmp_path, monkeypatch)
    (data / "arann-state.json").write_text(json.dumps(RESIDENT))
    _set(data, stop=True)

    def killed(**k):
        raise KeyboardInterrupt
    real = bk.now
    monkeypatch.setattr(bk, "now", killed)
    with pytest.raises(KeyboardInterrupt):
        cli.main(["backup", "zeta", "schedule", "tick"])
    assert calls == ["down", "up"] and _state_file(data) == RESIDENT and not bk.copy_lock(data).exists()
    monkeypatch.setattr(bk, "now", real)
    assert cli.main(["backup", "zeta", "schedule", "tick"]) == 0


def test_a_running_deployment_without_stop_gets_custody_and_the_tick_says_the_data_was_not(tmp_path, monkeypatch,
                                                                                          capsys):
    data, calls = _cli_world(tmp_path, monkeypatch)
    _set(data, stop=False)
    assert cli.main(["backup", "zeta", "schedule", "tick"]) == 1
    cap = capsys.readouterr()
    assert calls == [] and "the data part was NOT copied" in cap.err
    last = json.loads((data / "backup" / "last.json").read_text())
    assert last["data"] is None and isinstance(last["fingerprint"], str)         # custody was copied
    assert _state_file(data) == BEFORE


def test_a_tick_never_says_the_person_word(tmp_path, monkeypatch):
    data, _c = _cli_world(tmp_path, monkeypatch, running=False)
    _set(data)
    seen = {}

    def spy(m, a, b):
        seen.update(vars(a))
        return 0
    monkeypatch.setattr(cli, "_backup_now", spy)
    assert cli.main(["backup", "zeta", "schedule", "tick"]) == 0
    assert seen["allow_missing"] is False and seen["allow_older_chain"] is False and seen["data"] is True
    assert (seen["keep"], seen["keep_data"], seen["stop"]) == (14, 3, False)


def test_a_refusal_is_a_logged_exit_1_not_a_forced_backup(tmp_path, monkeypatch, capsys):
    data, calls = _cli_world(tmp_path, monkeypatch, running=False)
    _set(data)
    assert cli.main(["backup", "zeta", "schedule", "tick"]) == 0
    rec = json.loads((data / "backup" / "last.json").read_text())
    rec["data"]["at"] -= 25 * 3600
    (data / "backup" / "last.json").write_text(json.dumps(rec))
    shutil_rm = __import__("shutil").rmtree
    shutil_rm(data / "datastore")                                   # a part the last backup held is gone
    capsys.readouterr()
    assert cli.main(["backup", "zeta", "schedule", "tick"]) == 1
    cap = capsys.readouterr()
    assert "was in the last data backup and is gone now" in cap.err + cap.out
    after = json.loads((data / "backup" / "last.json").read_text())
    # custody is still copied (a refused data part never stops it), but the data backup on record is the old one
    assert after["data"]["snapshot"] == rec["data"]["snapshot"] and after["snapshot"] != rec["snapshot"]


def test_a_tick_leaves_it_alone_while_the_cloud_side_is_paused_or_a_console_change_runs(tmp_path, monkeypatch,
                                                                                         capsys):
    data, calls = _cli_world(tmp_path, monkeypatch, running=False)
    _set(data)
    from arann import console, gcppause
    monkeypatch.setattr(gcppause, "state", lambda d: {"state": "paused"})
    assert cli.main(["backup", "zeta", "schedule", "tick"]) == 0
    assert "the cloud side is paused" in capsys.readouterr().out and not (data / "backup" / "last.json").exists()
    monkeypatch.setattr(gcppause, "state", lambda d: None)

    def busy(*a, **k):
        raise console.ConsoleError("busy")
    monkeypatch.setattr(console, "console_lock", busy)
    assert cli.main(["backup", "zeta", "schedule", "tick"]) == 0
    assert "a console change is running" in capsys.readouterr().out


def test_a_stop_schedule_whose_deployment_is_no_longer_resident_is_said_not_stopped(tmp_path, monkeypatch, capsys):
    data, calls = _cli_world(tmp_path, monkeypatch)                  # backend: session
    _set(data, stop=True)
    assert cli.main(["backup", "zeta", "schedule", "tick"]) == 1
    assert "not resident" in capsys.readouterr().err and calls == []


def test_a_tick_puts_back_an_interrupted_copy_first(tmp_path, monkeypatch, capsys):
    data, calls = _cli_world(tmp_path, monkeypatch, running=False)
    _set(data)
    seen = []
    monkeypatch.setattr(cli, "_recover_interrupted_copy", lambda m: seen.append("recovered"))
    assert cli.main(["backup", "zeta", "schedule", "tick"]) == 0
    assert seen and set(seen) == {"recovered"}             # `backup now`'s own path puts an interrupted copy back


def test_status_names_the_schedule(tmp_path, monkeypatch, capsys):
    data, _c = _cli_world(tmp_path, monkeypatch, running=False)
    _fake_scheduler(monkeypatch, tmp_path)
    assert cli.main(["backup", "zeta", "schedule"]) == 0               # default is status
    assert "scheduled backup is off" in capsys.readouterr().out
    assert cli.main(["backup", "zeta", "schedule", "on", "--every", "3"]) == 0
    capsys.readouterr()
    assert cli.main(["backup", "zeta", "schedule", "status"]) == 0
    assert "is on, every 3 h" in capsys.readouterr().out
    assert cli.main(["backup", "zeta", "schedule", "bogus"]) == 2


def test_a_broken_settings_file_is_a_failed_tick_not_a_silent_skip(tmp_path, monkeypatch, capsys):
    data, calls = _cli_world(tmp_path, monkeypatch, running=False)
    _write(data / "backup" / "schedule.json", "{not json")
    assert cli.main(["backup", "zeta", "schedule", "tick"]) == 1
    assert "NOT run" in capsys.readouterr().err and calls == []


def test_a_tick_leaves_it_alone_during_an_upgrade_and_while_a_drill_holds_the_lock(tmp_path, monkeypatch, capsys):
    data, calls = _cli_world(tmp_path, monkeypatch, running=False)
    _set(data)
    from arann import upgrade
    with upgrade.upgrade_lock(data):
        assert cli.main(["backup", "zeta", "schedule", "tick"]) == 0
    assert "an upgrade is running" in capsys.readouterr().out and calls == []
    lock = bk.hold_run_lock(data, "zeta")
    try:
        assert cli.main(["backup", "zeta", "schedule", "tick"]) == 0
    finally:
        lock.release()
    assert "skipped" in capsys.readouterr().out and not (data / "backup" / "last.json").exists()


def test_a_failure_that_is_not_a_keep_error_leaves_no_settings(tmp_path, monkeypatch, capsys):
    data, _c = _cli_world(tmp_path, monkeypatch, running=False)
    real = sched.Scheduler

    def make(deployment, **kw):
        k = real(deployment, **kw)
        k.on = lambda *a, **kw: (_ for _ in ()).throw(OSError("disk"))
        return k
    monkeypatch.setattr(sched, "Scheduler", make)
    assert cli.main(["backup", "zeta", "schedule", "on"]) == 1
    assert "could not be installed" in capsys.readouterr().err and not (data / "backup" / "schedule.json").exists()


def test_delete_turns_the_scheduled_backup_off_too(tmp_path, monkeypatch, capsys):
    data, _c = _cli_world(tmp_path, monkeypatch, running=False)
    run = _fake_scheduler(monkeypatch, tmp_path)
    cli.main(["backup", "zeta", "schedule", "on"])
    assert run.loaded
    monkeypatch.setattr(cli, "keeper_for", lambda m: type("K", (), {"off": lambda self: None})())
    monkeypatch.setattr(cli.backupcheck if hasattr(cli, "backupcheck") else __import__("arann.backupcheck",
                        fromlist=["x"]), "verified", lambda **k: (True, "ok"))
    cli.main(["delete", "zeta", "--confirm", "zeta", "--no-backup"])
    assert not run.loaded


# ---- review of #1314 --------------------------------------------------------------------------------------

def test_m1_turning_the_schedule_off_or_on_waits_for_a_running_backup(tmp_path, monkeypatch, capsys):
    data, _c = _cli_world(tmp_path, monkeypatch, running=False)
    run = _fake_scheduler(monkeypatch, tmp_path)
    assert cli.main(["backup", "zeta", "schedule", "on"]) == 0
    before = list(run.calls)
    lock = bk.hold_run_lock(data, "zeta")                       # a scheduled backup is running
    try:
        for argv in (["off"], ["on", "--every", "5"]):
            assert cli.main(["backup", "zeta", "schedule", *argv]) == 1
            assert "another backup" in capsys.readouterr().err
    finally:
        lock.release()
    assert run.calls == before and run.loaded and _config(data)["every_s"] == 24 * 3600     # nothing was bootout'd
    copy = bk.hold_copy_lock(data)
    try:
        assert cli.main(["backup", "zeta", "schedule", "off"]) == 1
        assert "copying the data part" in capsys.readouterr().err
    finally:
        copy.release()
    assert run.calls == before


def _delete_world(tmp_path, monkeypatch):
    data, _c = _cli_world(tmp_path, monkeypatch, running=False)
    run = _fake_scheduler(monkeypatch, tmp_path)
    assert cli.main(["backup", "zeta", "schedule", "on"]) == 0
    from arann import backupcheck
    monkeypatch.setattr(backupcheck, "verified", lambda **k: (True, "ok"))
    return data, run


def test_m1_delete_does_not_run_under_a_running_backup(tmp_path, monkeypatch, capsys):
    data, run = _delete_world(tmp_path, monkeypatch)
    lock = bk.hold_run_lock(data, "zeta")
    try:
        assert cli.main(["delete", "zeta", "--confirm", "zeta", "--no-backup"]) == 1
    finally:
        lock.release()
    assert "nothing was deleted" in capsys.readouterr().err and run.loaded and data.is_dir()


def test_l3_a_backup_timer_that_will_not_go_leaves_keep_healthy_as_it_was(tmp_path, monkeypatch, capsys):
    data, run = _delete_world(tmp_path, monkeypatch)
    touched = []
    monkeypatch.setattr(cli, "keeper_for", lambda m: type("K", (), {"off": lambda self: touched.append("off")})())
    real_off = keep.Keeper.off

    def off(self):
        if self.label.endswith(".backup"):
            raise keep.KeepError("still loaded")
        return real_off(self)
    monkeypatch.setattr(keep.Keeper, "off", off)
    assert cli.main(["delete", "zeta", "--confirm", "zeta", "--no-backup"]) == 1
    assert touched == [] and "nothing was deleted" in capsys.readouterr().err and data.is_dir()


def test_l3_keep_healthy_that_will_not_go_puts_the_backup_timer_back(tmp_path, monkeypatch, capsys):
    data, run = _delete_world(tmp_path, monkeypatch)

    def refuse(self):
        raise RuntimeError("launchd said no")
    monkeypatch.setattr(cli, "keeper_for", lambda m: type("K", (), {"off": refuse})())
    assert cli.main(["delete", "zeta", "--confirm", "zeta", "--no-backup"]) == 1
    assert "keep-healthy could not be turned off" in capsys.readouterr().err
    assert run.loaded and data.is_dir()                             # the backup timer is back on


def test_m3_schedule_on_records_the_vaults_and_a_tick_under_env_i_uses_them(tmp_path, monkeypatch, capsys):
    data, _c = _cli_world(tmp_path, monkeypatch, running=False)
    _fake_scheduler(monkeypatch, tmp_path)
    assert cli.main(["backup", "zeta", "schedule", "on"]) == 0
    assert _config(data)["vaults"] == {"key": str(tmp_path / "vault"), "operator": str(tmp_path / "opvault"),
                                       "founding_key": "", "founding_operator": ""}
    monkeypatch.delenv("MNEM_VAULT")
    monkeypatch.delenv("MNEM_OPERATOR_VAULT")                       # what the unit's `env -i` leaves
    seen = {}

    def spy(m, a, b):
        seen.update(key=os.environ.get("MNEM_VAULT"), op=os.environ.get("MNEM_OPERATOR_VAULT"))
        return 0
    monkeypatch.setattr(cli, "_backup_now", spy)
    assert cli.main(["backup", "zeta", "schedule", "tick"]) == 0
    assert seen == {"key": str(tmp_path / "vault"), "op": str(tmp_path / "opvault")}
    assert "MNEM_VAULT" not in os.environ and "MNEM_OPERATOR_VAULT" not in os.environ      # and put back


def test_m3_a_tick_that_would_back_up_another_vault_refuses(tmp_path, monkeypatch, capsys):
    data, _c = _cli_world(tmp_path, monkeypatch, running=False)
    _fake_scheduler(monkeypatch, tmp_path)
    assert cli.main(["backup", "zeta", "schedule", "on"]) == 0
    monkeypatch.setenv("MNEM_VAULT", str(tmp_path / "another-vault"))
    monkeypatch.setattr(cli, "_backup_now", lambda *a: pytest.fail("backed up the wrong vault"))
    assert cli.main(["backup", "zeta", "schedule", "tick"]) == 1
    assert "not the one" in capsys.readouterr().err


def test_l6_a_stopping_tick_waits_for_a_pause_a_person_made(tmp_path, monkeypatch, capsys):
    data, calls = _cli_world(tmp_path, monkeypatch)
    (data / "arann-state.json").write_text(json.dumps(RESIDENT))
    _set(data, stop=True)
    from arann import switchover as so
    so.pause(data, "chain", why="a move's switch-over")
    assert cli.main(["backup", "zeta", "schedule", "tick"]) == 0
    assert "paused on purpose" in capsys.readouterr().out and calls == []
    so.resume(data, "chain")
    assert cli.main(["backup", "zeta", "schedule", "tick"]) == 0 and calls == ["down", "up"]


def test_l8_flags_of_another_action_are_refused(tmp_path, monkeypatch, capsys):
    _cli_world(tmp_path, monkeypatch, running=False)
    for argv in (["now", "--every", "3"], ["status", "--snapshot", "x"], ["now", "--scratch", "/x"],
                 ["verify", "--keep-temp"], ["schedule", "status", "--every", "3"]):
        assert cli.main(["backup", "zeta", *argv]) == 2
        assert "does not apply here" in capsys.readouterr().err


# ---- second review of the fixes ----------------------------------------------------------------------------

def test_m3_a_founding_record_that_moved_its_vault_stops_the_tick(tmp_path, monkeypatch, capsys):
    data, _c = _cli_world(tmp_path, monkeypatch, running=False)
    _fake_scheduler(monkeypatch, tmp_path)
    assert cli.main(["backup", "zeta", "schedule", "on"]) == 0
    assert _config(data)["vaults"]["founding_key"] == ""                # the founding named none then
    assert sched.founding_moved(data, sched.read_config(data)) is None
    keyring = tmp_path / "newvault" / "custodian" / "zeta" / "seat" / "k.json"     # a vault the record now names
    (data / "founding.json").write_text(json.dumps({"keyring_locations": [str(keyring)]}))
    monkeypatch.delenv("MNEM_VAULT")
    monkeypatch.setattr(cli, "_backup_now", lambda *a: pytest.fail("backed up the old recorded vault"))
    assert cli.main(["backup", "zeta", "schedule", "tick"]) == 1
    err = capsys.readouterr().err
    assert "NOT run" in err and "founding record's key vault" in err


def test_l6_an_unreadable_pause_marker_is_a_persons_pause_not_a_crash(tmp_path, monkeypatch, capsys):
    data, calls = _cli_world(tmp_path, monkeypatch)
    (data / "arann-state.json").write_text(json.dumps(RESIDENT))
    _set(data, stop=True)
    (data / "paused").mkdir(exist_ok=True)
    (data / "paused" / "chain").write_bytes(b"\xff\xfe\x00bad")
    assert cli.main(["backup", "zeta", "schedule", "tick"]) == 0
    assert "paused on purpose" in capsys.readouterr().out and calls == []


@pytest.mark.parametrize("late", ["still running", "started meanwhile"])
def test_l3_any_refusal_of_delete_puts_the_backup_timer_back(tmp_path, monkeypatch, capsys, late):
    data, calls = _cli_world(tmp_path, monkeypatch, running=True)          # running, and no --stop
    run = _fake_scheduler(monkeypatch, tmp_path)
    assert cli.main(["backup", "zeta", "schedule", "on"]) == 0
    from arann import backupcheck
    monkeypatch.setattr(backupcheck, "verified", lambda **k: (True, "ok"))
    assert cli.main(["delete", "zeta", "--confirm", "zeta", "--no-backup"]) == 1
    assert "still running" in capsys.readouterr().err
    assert run.loaded and data.is_dir()
