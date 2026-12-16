"""P6b: the setup's choice (three presets and Custom, each with its table), the ONE door that writes `config.json`, preset
3's authenticator, begin's config step; and the two P6a follow-ups (the plain-file sentence, the combined `both` case)."""
import json
import os
import sys

import pytest

from arann import archconfig as ac
from arann import cli


def req(preset="1", sets=None, **declared):
    return ac.apply_request(None, preset=preset, sets=sets, declared=declared or None, deployment="home")


def digest_of(cur, r):
    return ac.plan(cur, r)["digest"]


@pytest.fixture
def dep(tmp_path, monkeypatch):
    monkeypatch.setenv("ARANN_HOME", str(tmp_path))
    assert cli.main(["init", "home"]) == 0
    return cli.open_manifest("home")


@pytest.fixture
def no_cloud(monkeypatch):
    """Nothing in setup may start a process: a cloud step is only PLANNED."""
    import subprocess

    def boom(*a, **k):
        raise AssertionError("setup started a process")
    monkeypatch.setattr(subprocess, "run", boom)
    monkeypatch.setattr(subprocess, "Popen", boom)


# ---- P6a follow-ups ----

def test_a_link_or_folder_gets_its_own_sentence_not_unreadable(tmp_path):
    target = tmp_path / "elsewhere.json"
    target.write_text("{}")
    os.symlink(target, ac.path(tmp_path))
    with pytest.raises(ac.ConfigError, match="not a plain file"):
        ac.read(tmp_path)
    os.unlink(ac.path(tmp_path))
    ac.path(tmp_path).mkdir()
    with pytest.raises(ac.ConfigError, match=r"not a plain file \(a link, folder or device\)"):
        ac.read(tmp_path)


def test_unreadable_still_says_unreadable(tmp_path):
    ac.path(tmp_path).write_text("{not json")
    with pytest.raises(ac.ConfigError, match=r"unreadable \(JSONDecodeError\)"):
        ac.read(tmp_path)


@pytest.mark.parametrize("side", ["local", "both"])
@pytest.mark.parametrize("chain", ["cloud", "both"])
def test_secure_channel_local_console_stack_with_hybrid_chain_is_not_beyond_the_table(chain, side):
    c = ac.from_preset("3", "home", key_backup=True, secure_channel=True)
    c["services"].update({"chain": chain, "console": side, "auth": side, "custodian-session": side})
    got = ac.validate(c)
    assert "beyond-the-table" not in {r["rule"] for r in got["refusals"]}
    assert got["refusals"] == []


def test_the_same_without_a_declared_channel_is_refused():
    c = ac.from_preset("3", "home", key_backup=True)
    c["services"].update({"chain": "both", "console": "local", "auth": "local", "custodian-session": "local"})
    assert "approvals-over-open-internet" in {r["rule"] for r in ac.validate(c)["refusals"]}


# ---- the offer ----

def test_offer_is_three_presets_and_custom_each_with_its_table():
    o = ac.offer()
    assert [x["id"] for x in o] == ["1", "2", "3", "custom"]
    assert [x["id"] for x in o if x["default"]] == ["3"]                    # §6A.3
    for x in o[:3]:
        assert x["table"] == ac.summary(ac.from_preset(x["id"]))
        assert x["exposure"] and x["mandatory_local"] and x["optional"] and x["key"]
    assert o[0]["key"] == "this machine" and o[2]["key"].startswith("Secret Manager")
    names = {r["service"] for r in o[3]["table"]}
    assert names == set(ac.SELF_RUN) and "control-api" not in names


def test_offer_renders_every_option_and_the_card_asks_the_question():
    text = ac.render_offer("home")
    for t in ("Localhost", "Local custodian + cloud archive", "Completely cloud", "Custom", "the default for a new archive"):
        assert t in text
    card = ac.setup_card("home")
    assert card["state"] == "ready" and len(card["options"]) == 4 and card["ask"].startswith("Which:") and card["ask"].endswith("Custom?")
    assert "moves no service" in card["signs"]


def test_config_offer_needs_no_archive_and_writes_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ARANN_HOME", str(tmp_path / "none"))
    assert cli.main(["config", "offer"]) == 0
    assert "Where should this archive run?" in capsys.readouterr().out
    assert cli.main(["config", "offer", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["step"] == "where"
    assert not (tmp_path / "none").exists()


# ---- the apply door ----

def test_nothing_but_the_door_writes_the_record(dep, capsys):
    assert cli.main(["config", "show", "home"]) == 0
    assert cli.main(["config", "plan", "home", "--preset", "1"]) == 0
    assert cli.main(["config", "offer", "home"]) == 0
    assert not ac.path(dep.data).exists()


def test_apply_needs_the_yes_and_the_plans_digest(dep, no_cloud):
    r = req("1")
    d = digest_of(None, r)
    for kw in ({"yes": False, "expect": d}, {"yes": True, "expect": None}, {"yes": True, "expect": "0" * 64},
               {"yes": True, "expect": d + "x"}):
        with pytest.raises(ac.SetupRefused):
            ac.apply_setup(dep.data, r, **kw)
        assert not ac.path(dep.data).exists()
    res = ac.apply_setup(dep.data, r, yes=True, expect=d)
    assert res["status"] == "written" and res["moved"] == "nothing"
    assert ac.read(dep.data) == ac._norm(r)


def test_the_digest_is_bound_to_the_request_and_to_the_record_as_it_is(dep):
    d1, d2 = digest_of(None, req("1")), digest_of(None, req("2"))
    assert d1 != d2
    ac.apply_setup(dep.data, req("1"), yes=True, expect=d1)
    cur = ac.read(dep.data)
    assert digest_of(cur, req("1")) != d1                                    # a record now exists: a different plan
    with pytest.raises(ac.SetupRefused, match="not the plan you were shown"):
        ac.apply_setup(dep.data, req("1", key_backup=True), yes=True, expect=digest_of(None, req("1", key_backup=True)))


def test_the_record_is_0600_plain_and_leaves_no_temp_file(dep):
    ac.apply_setup(dep.data, req("1"), yes=True, expect=digest_of(None, req("1")))
    p = ac.path(dep.data)
    assert (p.stat().st_mode & 0o777) == 0o600 and not p.is_symlink()
    assert not any(x.name.endswith(".tmp") for x in dep.data.iterdir())
    assert not any(x.name.startswith(".config.json") for x in dep.data.iterdir())


def test_a_refused_config_is_never_written(dep):
    r = req("3")                                                             # cloud key, no recorded backup
    assert "key-without-backup" in {x["rule"] for x in ac.validate(r)["refusals"]}
    with pytest.raises(ac.SetupRefused, match="validator refuses this:"):
        ac.apply_setup(dep.data, r, yes=True, expect=digest_of(None, r))
    assert not ac.path(dep.data).exists()


def test_preset_3_cannot_declare_its_authenticator_away(dep):
    r = req("3", key_backup=True, authenticator=False)
    with pytest.raises(ac.SetupRefused, match="cannot be declared away"):
        ac.apply_setup(dep.data, r, yes=True, expect=digest_of(None, r))
    assert not ac.path(dep.data).exists()
    ok = req("3", key_backup=True)
    assert ok["declared"]["authenticator"] is True
    assert ac.apply_setup(dep.data, ok, yes=True, expect=digest_of(None, ok))["status"] == "written"


def test_a_preset_label_must_match_its_services(dep):
    r = req("1")
    r["services"]["door"] = "local"                                          # edited by hand, still called preset 1
    with pytest.raises(ac.SetupRefused, match="not preset 1's"):
        ac.apply_setup(dep.data, r, yes=True, expect=digest_of(None, r))
    r2 = req("2", sets={"intake": "off"})
    assert r2["preset"] == "custom"
    ac.apply_setup(dep.data, r2, yes=True, expect=digest_of(None, r2))       # custom is the honest label


def test_preset_1_and_2_may_not_put_the_console_on_the_internet(dep):
    r = req("1")
    r["declared"].update(console_exposure="internet", authenticator=True)     # the validator alone would allow this
    assert ac.validate(r)["refusals"] == []
    with pytest.raises(ac.SetupRefused):
        ac.apply_setup(dep.data, r, yes=True, expect=digest_of(None, r))


def test_an_existing_record_is_not_a_place_to_move_services(dep):
    ac.apply_setup(dep.data, req("1"), yes=True, expect=digest_of(None, req("1")))
    cur = ac.read(dep.data)
    r = ac.apply_request(cur, preset="2", deployment="home")
    with pytest.raises(ac.SetupRefused, match="arann config run"):
        ac.apply_setup(dep.data, r, yes=True, expect=digest_of(cur, r))
    assert ac.read(dep.data) == cur


def test_relabelling_a_record_custom_with_the_same_services_is_written(dep):
    ac.apply_setup(dep.data, req("1"), yes=True, expect=digest_of(None, req("1")))
    cur = ac.read(dep.data)
    r = ac.apply_request(cur, preset="custom")
    assert ac.apply_setup(dep.data, r, yes=True, expect=digest_of(cur, r))["status"] == "written"
    assert ac.read(dep.data)["preset"] == "custom"


def test_a_declaration_alone_may_be_recorded_and_the_same_again_is_a_noop(dep):
    ac.apply_setup(dep.data, req("1"), yes=True, expect=digest_of(None, req("1")))
    cur = ac.read(dep.data)
    r = ac.apply_request(cur, declared={"key_backup": True})
    assert ac.apply_setup(dep.data, r, yes=True, expect=digest_of(cur, r))["status"] == "written"
    cur2 = ac.read(dep.data)
    assert cur2["declared"]["key_backup"] is True
    before = os.stat(ac.path(dep.data)).st_mtime_ns
    again = ac.apply_request(cur2)
    assert ac.apply_setup(dep.data, again, yes=True, expect=digest_of(cur2, again))["status"] == "already"
    assert os.stat(ac.path(dep.data)).st_mtime_ns == before


def test_the_writer_will_not_follow_a_link_or_hold_a_key(dep, tmp_path, monkeypatch):
    victim = tmp_path / "victim.txt"
    victim.write_text("keep")
    os.symlink(victim, ac.path(dep.data))
    with pytest.raises(ac.SetupRefused, match="not a plain file"):
        ac.write_record(dep.data, req("1"))
    assert victim.read_text() == "keep"
    os.unlink(ac.path(dep.data))
    monkeypatch.setattr(ac.keyscan, "scan_value", lambda v: ["somewhere"])
    with pytest.raises(ac.SetupRefused, match="key material"):
        ac.write_record(dep.data, req("1"))
    assert not ac.path(dep.data).exists()


def test_a_free_text_deployment_that_looks_like_a_key_is_not_a_name(dep):
    for bad in ("0123456789abcdef" * 4, " ".join(["abandon"] * 11 + ["about"]), "Upper", "../x", "dGVzdA=="):
        r = req("1")
        r["deployment"] = bad
        with pytest.raises(ac.ConfigError, match="deployment name"):
            ac.write_record(dep.data, r)
    assert not ac.path(dep.data).exists()


def test_the_temp_file_is_private_exclusive_and_never_a_link(dep, tmp_path, monkeypatch):
    victim = tmp_path / "victim.txt"
    victim.write_text("keep")
    monkeypatch.setattr(ac.secrets, "token_hex", lambda n: "00" * n)
    tmp = dep.data / f".config.json.{os.getpid()}.{'00' * 4}.tmp"
    os.symlink(victim, tmp)
    with pytest.raises(ac.SetupRefused, match="private temp file"):
        ac.write_record(dep.data, req("1"))
    os.unlink(tmp)
    tmp.write_text("x" * 5000)                           # another writer's file at the same name: never reused
    with pytest.raises(ac.SetupRefused, match="private temp file"):
        ac.write_record(dep.data, req("1"))
    assert tmp.read_text() == "x" * 5000 and victim.read_text() == "keep" and not ac.path(dep.data).exists()


def test_a_failed_rename_leaves_the_old_record_whole(dep, monkeypatch):
    ac.apply_setup(dep.data, req("1"), yes=True, expect=digest_of(None, req("1")))
    before = ac.path(dep.data).read_text()

    def boom(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(os, "replace", boom)
    r = ac.apply_request(ac.read(dep.data), declared={"key_backup": True})
    with pytest.raises(OSError):
        ac.write_record(dep.data, r)
    assert ac.path(dep.data).read_text() == before
    assert not [p for p in dep.data.iterdir() if p.name.endswith(".tmp")]


def test_apply_reads_checks_and_writes_under_the_journal_lock(dep, monkeypatch):
    import contextlib
    held = []

    @contextlib.contextmanager
    def lock(data):
        held.append(1)
        yield
        held.pop()
    monkeypatch.setattr(ac.journal, "_locked", lock)
    seen = []
    real = ac.write_record
    monkeypatch.setattr(ac, "write_record", lambda d, c: (seen.append(bool(held)), real(d, c))[1])
    ac.apply_setup(dep.data, req("1"), yes=True, expect=digest_of(None, req("1")))
    assert seen == [True]


def test_apply_waits_for_a_real_lock_holder(dep):
    import fcntl
    from arann import journal as jn
    with jn._locked(dep.data):
        fd = os.open(jn.moves_dir(dep.data) / ".lock", os.O_RDWR)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)


def test_apply_refuses_while_a_change_or_move_is_open(dep):
    from arann import journal as jn
    ac.apply_setup(dep.data, req("1"), yes=True, expect=digest_of(None, req("1")))
    cur = ac.read(dep.data)
    jn.create(dep.data, direction="config-run", agreement={"a": 1}, plan={"steps": [{"name": "s"}]})
    r = ac.apply_request(cur, declared={"key_backup": True})
    with pytest.raises(ac.SetupRefused, match="config-run .* is open"):
        ac.apply_setup(dep.data, r, yes=True, expect=digest_of(cur, r))
    assert ac.read(dep.data) == cur


def test_the_writer_alone_refuses_a_refused_record(dep):
    with pytest.raises(ac.SetupRefused, match="the validator refuses this record"):
        ac.write_record(dep.data, req("3"))
    assert not ac.path(dep.data).exists()


def test_a_stray_temp_file_beside_the_record_does_not_block_a_write(dep):
    (dep.data / "config.json.tmp").write_text("half")
    ac.write_record(dep.data, req("1"))
    assert ac.read(dep.data)["preset"] == "1"


def test_cloud_steps_are_planned_text_only(no_cloud):
    assert ac.planned_cloud_steps(ac.from_preset("1"), "home") == []
    steps = ac.planned_cloud_steps(ac.from_preset("2"), "home")
    assert steps and all(s.startswith(("PLANNED, not run", "not built yet")) for s in steps)
    assert any("touches no project, domain or tenant" in s for s in steps)
    assert "not built yet (P6d)" in " ".join(ac.planned_cloud_steps(ac.from_preset("3"), "home"))


# ---- the commands ----

def test_plan_prints_a_digest_and_the_exact_apply_command(dep, capsys):
    assert cli.main(["config", "plan", "home", "--preset", "1"]) == 0
    out = capsys.readouterr().out
    d = ac.plan(None, req("1"))["digest"]
    assert f"digest: {d}" in out and f"arann config apply home --preset 1 --yes --expect {d}" in out


def test_apply_command_round_trip(dep, capsys, no_cloud):
    d = ac.plan(None, req("1"))["digest"]
    assert cli.main(["config", "apply", "home", "--preset", "1"]) == 1                       # no yes
    assert cli.main(["config", "apply", "home", "--preset", "1", "--yes", "--expect", "bad"]) == 1
    assert cli.main(["config", "apply", "home", "--preset", "1", "--expect", d]) == 1       # the right digest, no yes
    assert not ac.path(dep.data).exists()
    capsys.readouterr()
    assert cli.main(["config", "apply", "home", "--preset", "1", "--yes", "--expect", d]) == 0
    assert "nothing was started, stopped or moved" in capsys.readouterr().out
    assert ac.read(dep.data)["preset"] == "1"
    assert cli.main(["config", "show", "home"]) == 0


def test_apply_preset_3_prints_its_planned_cloud_steps_and_runs_none(dep, capsys, no_cloud):
    d = ac.plan(None, req("3", key_backup=True))["digest"]
    assert cli.main(["config", "apply", "home", "--preset", "3", "--key-backup", "--yes", "--expect", d]) == 0
    out = capsys.readouterr().out
    assert "PLANNED, not run" in out and "not built yet (P6d)" in out


# ---- begin's config step ----

class A:
    def __init__(self, **kw):
        self.preset, self.yes, self.expect = kw.get("preset"), kw.get("yes", False), kw.get("expect")


def test_begin_with_no_choice_and_no_terminal_goes_on_and_says_so(dep, capsys, monkeypatch):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    assert cli._config_step(dep, A()) is None
    assert "no config record" in capsys.readouterr().err and not ac.path(dep.data).exists()


def test_begin_preset_1_without_a_yes_prints_the_command_and_writes_nothing(dep, capsys, monkeypatch):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    assert cli._config_step(dep, A(preset="1")) == 1
    d = ac.plan(None, ac.from_preset("1", "home"))["digest"]
    assert f"--preset 1 --yes --expect {d}" in capsys.readouterr().err
    assert not ac.path(dep.data).exists()


def test_begin_preset_1_with_the_digest_writes_the_record_and_goes_on(dep, monkeypatch, no_cloud):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    d = ac.plan(None, ac.from_preset("1", "home"))["digest"]
    assert cli._config_step(dep, A(preset="1", yes=True, expect="bad")) == 1
    assert cli._config_step(dep, A(preset="1", expect=d)) == 1                              # --expect without --yes
    assert not ac.path(dep.data).exists()
    assert cli._config_step(dep, A(preset="1", yes=True, expect=d)) is None
    assert ac.read(dep.data)["preset"] == "1"
    assert cli._config_step(dep, A()) is None                                               # a later run: nothing asked


def test_begin_preset_2_is_planned_and_neither_written_nor_run(dep, capsys, monkeypatch, no_cloud):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    assert cli._config_step(dep, A(preset="2")) == 1
    cap = capsys.readouterr()
    assert "PLANNED, not run" in cap.out and "run by nothing yet" in cap.err
    assert not ac.path(dep.data).exists()


def test_begin_preset_3_is_refused_until_the_key_backup_is_recorded(dep, capsys, monkeypatch, no_cloud):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    assert cli._config_step(dep, A(preset="3")) == 1
    cap = capsys.readouterr()
    assert "key-without-backup" in cap.out and "cannot proceed as it is" in cap.err
    assert not ac.path(dep.data).exists()


def test_begin_will_not_change_a_recorded_preset(dep, capsys, monkeypatch):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    ac.apply_setup(dep.data, req("1"), yes=True, expect=digest_of(None, req("1")))
    assert cli._config_step(dep, A(preset="2")) == 1
    assert "arann config plan home --preset 2" in capsys.readouterr().err
    assert cli._config_step(dep, A(preset="1")) is None


def test_begin_offers_the_choice_to_a_person_at_a_terminal_and_enter_skips(dep, capsys, monkeypatch):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda *_: "")
    assert cli._config_step(dep, A()) is None
    assert "Where should this archive run?" in capsys.readouterr().out and not ac.path(dep.data).exists()
    monkeypatch.setattr("builtins.input", lambda *_: "9")
    assert cli._config_step(dep, A()) == 1
    assert "choose 1, 2 or 3 here" in capsys.readouterr().err


def test_begin_takes_only_presets_1_to_3(dep):
    with pytest.raises(SystemExit):
        cli.main(["begin", "home", "--preset", "custom"])
