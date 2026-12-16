"""E6: the last setup step: the plan for the task `custodian-<archive>-archives` and the one folder grant, its record, and a run
refused outside its environment. Registers nothing (no scheduler is called). Temp folders, invented values."""
import json
import os
import shutil
import stat

import pytest

from arann import custenv as C
from arann import custodian_task as T
from arann import custsched as S
from arann import tenantenv as TE
from tests.test_e2_custenv import FAST, PASS, PHRASE, SP, fake_derive, make  # noqa: F401


@pytest.fixture
def home(tmp_path_factory):
    return tmp_path_factory.mktemp("w") / "archives"      # a neutral path (no secret-looking word in it)


@pytest.fixture
def env(home):
    make(home)
    return str(home / "acme-archive")


def test_the_plan_names_the_task_the_schedule_and_the_one_grant(home, env):
    p = S.plan("acme-archive", home=str(home))
    assert p["scheduled_task_id"] == "custodian-acme-archive-archives" and p["task"]["task_id"] == p["scheduled_task_id"]
    assert p["task"]["every_hours"] == 2 and p["task"]["cron"] == "0 */2 * * *" and p["registers"] is False
    assert p["grant"] == {"folder": env, "access": "read and write this one folder", "anything_else": False}
    assert T.validate(p["task"]) == []
    assert p["task"]["lock"]["policy"] == "skip-while-live"


def test_the_plan_carries_no_key_and_no_key_path(home, env):
    text = json.dumps(S.plan("acme-archive", home=str(home)))
    assert PHRASE not in text and "custodian.key" not in text and "vault" not in text and "invented" not in text


def test_the_plan_writes_nothing(home, env):
    before = sorted(os.listdir(env))
    S.plan("acme-archive", home=str(home))
    assert sorted(os.listdir(env)) == before


def test_the_plan_takes_another_schedule(home, env):
    assert S.plan("acme-archive", home=str(home), every_hours=6)["task"]["cron"] == "0 */6 * * *"
    with pytest.raises(S.ScheduleError):
        S.plan("acme-archive", home=str(home), every_hours=5)


def test_the_plan_is_refused_for_an_unsound_environment(home, env):
    os.chmod(env, 0o755)
    with pytest.raises(S.ScheduleError, match="not sound"):
        S.plan("acme-archive", home=str(home))


def test_the_plan_is_refused_without_an_environment_or_an_archive_name(home):
    with pytest.raises(S.ScheduleError):
        S.plan("acme-archive", home=str(home))
    for bad in ("", "x", "../a", None):
        with pytest.raises((S.ScheduleError, C.EnvError)):
            S.plan(bad, home=str(home))


def test_record_writes_task_json_0600_and_status_reads_it(home, env):
    assert S.status("acme-archive", home=str(home)) is None
    rec = S.record("acme-archive", "custodian-acme-archive-archives", home=str(home), now="2026-12-14T08:00:00Z")
    p = os.path.join(env, "task.json")
    assert stat.S_IMODE(os.lstat(p).st_mode) == 0o600
    assert json.loads(open(p).read()) == rec and rec["registered_at"] == "2026-12-14T08:00:00Z"
    assert S.status("acme-archive", home=str(home)) == rec
    assert C.check(env, "acme-archive").ok                      # the room's contract files are untouched by the record


def test_the_record_is_not_a_sidecar_field(home, env):
    S.record("acme-archive", "custodian-acme-archive-archives", home=str(home))
    assert "scheduled_task_id" not in json.loads(open(os.path.join(env, "environment.json")).read())


def test_record_refuses_another_task_name(home, env):
    for bad in ("custodian-other-archives", "acme-archive", "custodian-acme-archive-archive", ""):
        with pytest.raises(S.ScheduleError, match="must be named"):
            S.record("acme-archive", bad, home=str(home))
    assert not os.path.exists(os.path.join(env, "task.json"))


def test_record_refuses_an_unsound_environment(home, env):
    os.chmod(os.path.join(env, "vault", "custodian.key"), 0o644)
    with pytest.raises(S.ScheduleError, match="not sound"):
        S.record("acme-archive", "custodian-acme-archive-archives", home=str(home))


def test_record_twice_for_the_same_id_is_fine_and_another_is_never_recorded(home, env):
    S.record("acme-archive", "custodian-acme-archive-archives", home=str(home))
    S.record("acme-archive", "custodian-acme-archive-archives", home=str(home), every_hours=4)
    rec = json.loads(open(os.path.join(env, "task.json")).read())
    rec["scheduled_task_id"] = "custodian-other-archives"
    with open(os.path.join(env, "task.json"), "w") as f:
        json.dump(rec, f)
    os.chmod(os.path.join(env, "task.json"), 0o600)
    with pytest.raises(S.ScheduleError, match="another task is already recorded"):
        S.record("acme-archive", "custodian-acme-archive-archives", home=str(home))


@pytest.mark.parametrize("m", [0o644, 0o640, 0o666, 0o400])
def test_a_task_record_with_loose_mode_is_ignored_and_refuses_a_run(home, env, m):
    S.record("acme-archive", "custodian-acme-archive-archives", home=str(home))
    os.chmod(os.path.join(env, "task.json"), m)
    assert S.status("acme-archive", home=str(home)) is None
    with pytest.raises(TE.EnvCheckError, match="refused"):
        S.require_task(env, "acme-archive")


def test_a_symlinked_or_hardlinked_task_record_refuses_a_run(home, env, tmp_path):
    S.record("acme-archive", "custodian-acme-archive-archives", home=str(home))
    p = os.path.join(env, "task.json")
    os.link(p, tmp_path / "alias")
    with pytest.raises(TE.EnvCheckError):
        S.require_task(env, "acme-archive")
    os.unlink(tmp_path / "alias")
    keep = tmp_path / "kept"
    shutil.move(p, keep)
    os.symlink(keep, p)
    with pytest.raises(TE.EnvCheckError):
        S.require_task(env, "acme-archive")


@pytest.mark.parametrize("over", [{"archive": "other-archive"}, {"scheduled_task_id": "custodian-other-archives"},
                                  {"folder": "/elsewhere/acme-archive"}, {"cron": "* * * * *"}, {"every_hours": 5},
                                  {"registered_at": "yesterday"}, {"schema": "x"}, {"extra": "y"}])
def test_a_wrong_task_record_refuses_a_run(home, env, over):
    S.record("acme-archive", "custodian-acme-archive-archives", home=str(home))
    p = os.path.join(env, "task.json")
    rec = json.loads(open(p).read())
    rec.update(over)
    open(p, "w").write(json.dumps(rec))
    with pytest.raises(TE.EnvCheckError, match="refused"):
        S.require_task(env, "acme-archive")


def test_a_task_record_missing_a_field_or_not_json_refuses_a_run(home, env):
    S.record("acme-archive", "custodian-acme-archive-archives", home=str(home))
    p = os.path.join(env, "task.json")
    rec = json.loads(open(p).read())
    del rec["cron"]
    open(p, "w").write(json.dumps(rec))
    with pytest.raises(TE.EnvCheckError):
        S.require_task(env, "acme-archive")
    open(p, "w").write("{nope")
    with pytest.raises(TE.EnvCheckError):
        S.require_task(env, "acme-archive")
    open(p, "w").write("[]")
    with pytest.raises(TE.EnvCheckError):
        S.require_task(env, "acme-archive")


# ── a run (custodian_task.begin) ─────────────────────────────────────────────────────────────────────────────

def test_a_run_goes_while_the_environment_is_present_and_stops_when_it_is_deleted(home, env):
    S.record("acme-archive", "custodian-acme-archive-archives", home=str(home))
    rid = T.begin(env, "acme-archive")
    assert rid and T.release(env, rid)
    assert T.begin(env, "acme-archive")                                     # present: runs again (the lock was released)
    C.delete("acme-archive", home=str(home), confirm="acme-archive")
    with pytest.raises(TE.EnvCheckError, match="does not exist"):
        T.begin(env, "acme-archive")


def test_a_run_is_refused_before_the_task_is_recorded(home, env):
    with pytest.raises(TE.EnvCheckError, match="no scheduled task is recorded"):
        T.begin(env, "acme-archive")


def test_a_run_is_refused_for_a_wrong_mode_or_a_key_that_is_gone(home, env):
    S.record("acme-archive", "custodian-acme-archive-archives", home=str(home))
    os.chmod(env, 0o755)
    with pytest.raises(TE.EnvCheckError):
        T.begin(env, "acme-archive")
    os.chmod(env, 0o700)
    os.unlink(os.path.join(env, "vault", "custodian.key"))
    with pytest.raises(TE.EnvCheckError):
        T.begin(env, "acme-archive")


def test_a_run_for_another_archive_is_refused(home, env):
    S.record("acme-archive", "custodian-acme-archive-archives", home=str(home))
    other = os.path.join(os.path.dirname(env), "beta-archive")
    shutil.copytree(env, other, symlinks=True)
    with pytest.raises(TE.EnvCheckError):                                   # the copy's sidecar names acme-archive
        T.begin(other, "beta-archive")


def test_a_second_run_is_skipped_while_one_is_live(home, env):
    S.record("acme-archive", "custodian-acme-archive-archives", home=str(home))
    assert T.begin(env, "acme-archive")
    assert T.begin(env, "acme-archive") is None


def test_the_tenant_run_gate_is_unchanged(tmp_path):
    from tests.test_sa4_tenantenv import make_env
    f = make_env(tmp_path)
    assert T.begin(str(f), "acme-archive")                                  # a tenant environment needs no task record


def test_a_custodian_run_cli_refuses_and_allows(home, env, capsys):
    assert T.main(["begin", env, "--archive", "acme-archive"]) == 1
    assert "REFUSED" in capsys.readouterr().out
    S.record("acme-archive", "custodian-acme-archive-archives", home=str(home))
    assert T.main(["begin", env, "--archive", "acme-archive"]) == 0


def test_the_cli_plan_record_status(home, env, capsys):
    assert S.main(["--home", str(home), "status", "acme-archive"]) == 1
    assert S.main(["--home", str(home), "plan", "acme-archive"]) == 0
    out = capsys.readouterr().out
    assert "custodian-acme-archive-archives" in out and PHRASE not in out
    assert S.main(["--home", str(home), "record", "acme-archive", "--task-id", "custodian-acme-archive-archives"]) == 0
    assert S.main(["--home", str(home), "status", "acme-archive"]) == 0
    assert S.main(["--home", str(home), "record", "acme-archive", "--task-id", "nope"]) == 1


def test_nothing_in_this_step_registers_a_scheduler_or_writes_outside_the_folder(home, env, tmp_path, monkeypatch):
    """No subprocess but the ACL read (`/bin/ls -led <path>`), no write under ~/.claude: the module is files and checks only."""
    import subprocess
    def run(argv, *a, **k):
        if list(argv[:2]) == ["/bin/ls", "-led"]:                # custhand.acl_problems on macOS: answered here, no ACL
            return subprocess.CompletedProcess(argv, 0, "", "")
        raise AssertionError("a process was started")
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: (_ for _ in ()).throw(AssertionError("a process was started")))
    S.plan("acme-archive", home=str(home))
    S.record("acme-archive", "custodian-acme-archive-archives", home=str(home))
    assert sorted(os.listdir(env)) == ["acme-archive.sealed", "environment.json", "task.json", "vault"]


def _write_task(env, **over):
    p = os.path.join(env, "task.json")
    rec = json.loads(open(p).read())
    rec.update(over)
    open(p, "w").write(json.dumps(rec))
    os.chmod(p, 0o600)


def test_record_refuses_over_an_unreadable_existing_record(home, env):
    S.record("acme-archive", "custodian-acme-archive-archives", home=str(home))
    os.chmod(os.path.join(env, "task.json"), 0o644)
    with pytest.raises(S.ScheduleError, match="not a plain 0600"):
        S.record("acme-archive", "custodian-acme-archive-archives", home=str(home))


def test_record_refuses_a_time_that_is_not_utc(home, env):
    with pytest.raises(S.ScheduleError, match="registered_at"):
        S.record("acme-archive", "custodian-acme-archive-archives", home=str(home), now="yesterday")


def test_status_ignores_a_record_that_names_another_archive_or_folder(home, env):
    S.record("acme-archive", "custodian-acme-archive-archives", home=str(home))
    _write_task(env, archive="other-archive")
    assert S.status("acme-archive", home=str(home)) is None


def test_the_reasons_a_record_is_refused_are_told(home, env):
    S.record("acme-archive", "custodian-acme-archive-archives", home=str(home))
    p = os.path.join(env, "task.json")
    open(p, "w").write("{nope")
    with pytest.raises(TE.EnvCheckError, match="cannot be read as JSON"):
        S.require_task(env, "acme-archive")
    open(p, "w").write(json.dumps({"x": "y" * 5000}))
    with pytest.raises(TE.EnvCheckError, match="too large"):
        S.require_task(env, "acme-archive")


def test_a_record_not_ours_is_refused(home, env, monkeypatch):
    S.record("acme-archive", "custodian-acme-archive-archives", home=str(home))
    me = os.geteuid()
    monkeypatch.setattr(S.os, "geteuid", lambda: me + 1)
    rec, bad = S._read_record(env)
    assert rec is None and bad and "not a plain 0600" in bad[0]


# ── review round 1 ───────────────────────────────────────────────────────────────────────────────────────────

def _as_tenant(env):
    """Rewrite the sidecar as a perfectly valid TENANT sidecar (what an agent with the folder grant could do)."""
    from tests.test_sa4_tenantenv import sidecar
    p = os.path.join(env, "environment.json")
    os.unlink(p)
    with open(p, "w") as f:
        json.dump(sidecar(env, archive="acme-archive"), f)
    os.chmod(p, 0o600)


def test_a_tenant_sidecar_in_a_custodian_folder_does_not_skip_the_task_gate(home, env):
    _as_tenant(env)
    assert not os.path.exists(os.path.join(env, "task.json"))
    with pytest.raises(TE.EnvCheckError, match="refused"):
        T.begin(env, "acme-archive")


def test_a_deleted_sidecar_does_not_skip_the_task_gate(home, env):
    os.unlink(os.path.join(env, "environment.json"))
    with pytest.raises(TE.EnvCheckError, match="refused"):
        T.begin(env, "acme-archive")


def test_the_package_header_alone_marks_the_folder_custodian(home, env):
    """No custodian key file and a valid tenant sidecar and another 0600 file in the vault: only the sealed header says custodian."""
    os.unlink(os.path.join(env, "vault", "custodian.key"))
    with open(os.path.join(env, "vault", "invented.bin"), "w") as f:
        f.write("x")
    os.chmod(os.path.join(env, "vault", "invented.bin"), 0o600)
    _as_tenant(env)
    assert T._is_custodian_env(env, "acme-archive") is True
    with pytest.raises(TE.EnvCheckError):
        T.begin(env, "acme-archive")


def test_the_key_file_alone_marks_the_folder_custodian_without_opening_it(home, env, monkeypatch):
    _as_tenant(env)
    os.unlink(os.path.join(env, "acme-archive.sealed"))
    opened = []
    real = open
    monkeypatch.setattr("builtins.open", lambda p, *a, **k: (opened.append(str(p)), real(p, *a, **k))[1])
    assert T._is_custodian_env(env, "acme-archive") is True
    assert not any(x.endswith("custodian.key") for x in opened)


def test_a_real_tenant_folder_is_not_custodian(tmp_path):
    from tests.test_sa4_tenantenv import make_env
    f = make_env(tmp_path)
    assert T._is_custodian_env(str(f), "acme-archive") is False


def test_an_unreadable_package_does_not_mark_a_tenant_folder_custodian(tmp_path):
    from tests.test_sa4_tenantenv import make_env
    f = make_env(tmp_path)
    p = os.path.join(str(f), "acme-archive.sealed")
    open(p, "w").write("not a package")
    assert T._is_custodian_env(str(f), "acme-archive") is False


def test_the_task_record_is_documented_as_self_attested():
    for mod in (S, T):
        doc = " ".join(mod.__doc__.split())
        assert "SELF-ATTESTED" in doc and "not a security boundary" in doc


def test_the_plan_states_its_limits(home, env):
    lim = S.plan("acme-archive", home=str(home))["limits"]
    text = " ".join(lim)
    assert "root" in text and "self-attested" in text and "folder grant" in text and "Time Machine" in text


# ── review round 2 ───────────────────────────────────────────────────────────────────────────────────────────

import sys  # noqa: E402
import subprocess  # noqa: E402
import threading  # noqa: E402

from arann import custhand as H  # noqa: E402

DARWIN = sys.platform == "darwin"
ACL = ["the key file: an extended ACL is set (the mode bits are not the whole access)"]


def _acl_on_key(monkeypatch):
    seen = []

    def fake(paths):
        seen.append(list(paths))
        return ACL
    monkeypatch.setattr(H, "acl_problems", fake)
    return seen


def test_the_plan_is_refused_while_an_acl_is_set(home, env, monkeypatch):
    seen = _acl_on_key(monkeypatch)
    with pytest.raises(S.ScheduleError, match="extended ACL"):
        S.plan("acme-archive", home=str(home))
    assert seen == [[env, os.path.join(env, "vault"), os.path.join(env, "vault", "custodian.key")]]


def test_record_is_refused_while_an_acl_is_set(home, env, monkeypatch):
    _acl_on_key(monkeypatch)
    with pytest.raises(S.ScheduleError, match="extended ACL"):
        S.record("acme-archive", "custodian-acme-archive-archives", home=str(home))
    assert not os.path.exists(os.path.join(env, "task.json"))


def test_a_run_is_refused_while_an_acl_is_set(home, env, monkeypatch):
    S.record("acme-archive", "custodian-acme-archive-archives", home=str(home))
    _acl_on_key(monkeypatch)
    with pytest.raises(TE.EnvCheckError, match="extended ACL"):
        S.require_task(env, "acme-archive")
    with pytest.raises(TE.EnvCheckError, match="extended ACL"):
        T.begin(env, "acme-archive")


@pytest.mark.skipif(not DARWIN, reason="a real extended ACL is made with macOS `chmod +a`")
def test_a_real_acl_on_the_key_refuses_plan_record_and_run(home, env):
    S.record("acme-archive", "custodian-acme-archive-archives", home=str(home))
    subprocess.run(["/bin/chmod", "+a", "user:nobody allow read", os.path.join(env, "vault", "custodian.key")], check=True)
    assert C.check(env, "acme-archive").ok                     # the stat-only check cannot see it
    with pytest.raises(S.ScheduleError, match="extended ACL"):
        S.plan("acme-archive", home=str(home))
    with pytest.raises(S.ScheduleError, match="extended ACL"):
        S.record("acme-archive", "custodian-acme-archive-archives", home=str(home))
    with pytest.raises(TE.EnvCheckError, match="extended ACL"):
        S.require_task(env, "acme-archive")


def test_a_record_replaced_between_lstat_and_open_is_refused(home, env, monkeypatch):
    S.record("acme-archive", "custodian-acme-archive-archives", home=str(home))
    p = os.path.join(env, "task.json")
    real = os.lstat
    state = {"n": 0}

    def lstat(path, *a, **k):
        st = real(path, *a, **k)
        if str(path) == p and state["n"] == 0:
            state["n"] = 1
            t = p + ".new"
            shutil.copy(p, t)
            os.chmod(t, 0o600)
            os.replace(t, p)                                   # same bytes, another inode
        return st
    monkeypatch.setattr(S.os, "lstat", lstat)
    rec, bad = S._read_record(env)
    assert rec is None and any("changed while" in b for b in bad)


def test_a_fifo_swapped_in_for_the_record_does_not_hang_the_run(home, env, monkeypatch):
    S.record("acme-archive", "custodian-acme-archive-archives", home=str(home))
    p = os.path.join(env, "task.json")
    real = os.lstat
    state = {"n": 0}

    def lstat(path, *a, **k):
        st = real(path, *a, **k)
        if str(path) == p and state["n"] == 0:
            state["n"] = 1
            os.unlink(p)
            os.mkfifo(p, 0o600)
        return st
    monkeypatch.setattr(S.os, "lstat", lstat)
    out = {}
    t = threading.Thread(target=lambda: out.setdefault("r", S._read_record(env)), daemon=True)
    t.start()
    t.join(10)
    hung = t.is_alive()
    if hung:                                                   # unblock the stuck open so the run can go on
        try:
            os.close(os.open(p, os.O_WRONLY | os.O_NONBLOCK))
        except OSError:
            pass
        t.join(5)
    assert not hung, "reading task.json blocked opening a FIFO"
    assert out["r"][0] is None and out["r"][1]


def _tmps(env):
    return [n for n in os.listdir(env) if n.startswith("task.json.") and n.endswith(".tmp")]


def test_a_record_that_fails_part_way_leaves_no_temp_file(home, env, monkeypatch):
    def boom(src, dst):
        raise OSError("disk full")
    monkeypatch.setattr(C.os, "replace", boom)
    with pytest.raises(OSError):
        S.record("acme-archive", "custodian-acme-archive-archives", home=str(home))
    monkeypatch.undo()
    assert _tmps(env) == [] and not os.path.exists(os.path.join(env, "task.json"))
    assert C.check(env, "acme-archive").ok                     # no stray file left to trouble the environment


def test_a_stale_temp_file_from_a_killed_record_does_not_block_a_later_one(home, env):
    stale = os.path.join(env, f"task.json.{os.getpid()}.tmp")  # what a kill between create and rename would have left
    with open(os.open(stale, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
        f.write("{")
    rec = S.record("acme-archive", "custodian-acme-archive-archives", home=str(home))
    assert S.status("acme-archive", home=str(home)) == rec
