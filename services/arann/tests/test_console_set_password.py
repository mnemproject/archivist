"""S4c part 2: the Archivist UI's "Show my console password" runs `auth_service.admin reset-password --password-stdin`
through `console.set_password`; the password is the caller's, goes on stdin only, and is never printed or passed on."""
import io
import json
import os
import subprocess
from importlib import resources

import pytest
import yaml

from arann import console, console_ui
from arann.launch import paused_marker
from arann.manifest import parse

PW = "Abcdefgh23456789JKLM"


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    monkeypatch.setattr("arann.health.probe", lambda health, **kw: True)
    for k in console.AGENT_MARKERS:                       # these tests run inside coding agents' shells
        monkeypatch.delenv(k, raising=False)
    for prefix, spared in console.AGENT_PREFIXES:
        for k in [k for k in os.environ if k.startswith(prefix) and k not in spared]:
            monkeypatch.delenv(k)


@pytest.fixture
def m(tmp_path):
    data = tmp_path / "data"
    build = tmp_path / "tools" / "console" / ("c0ffee" + "0" * 34 + "-" + "a" * 16)
    build.mkdir(parents=True)
    (build / "console.json").write_text(json.dumps({"commit": "c0ffee" + "0" * 34}))
    (data / "console").mkdir(parents=True)
    (data / "console" / "current").symlink_to(build)
    raw = yaml.safe_load(resources.files("arann").joinpath("local.yaml").read_text())
    return parse(raw, deployment="home", data=data, tools_dir=tmp_path / "tools")


def _run(seen, code=0, err=""):
    def run(argv, env, cwd, stdin):
        seen.append((argv, env, cwd, stdin))
        return subprocess.CompletedProcess(argv, code, "password set\n", err)
    return run


def test_the_password_goes_on_stdin_to_admin_and_nowhere_else(m):
    seen = []
    console.set_password(m, "Me@Example.org", PW, run=_run(seen))
    argv, env, cwd, stdin = seen[0]
    assert argv[1:] == ["-m", "auth_service.admin", "reset-password", "me@example.org", "--password-stdin"]
    assert stdin == PW + "\n"
    assert PW not in " ".join(argv) and PW not in json.dumps(env)
    assert env["ACTIVE_PEPPER_FILE"] == str(m.data / "secrets" / "console-pepper")      # console-auth's own settings


def test_h1_no_terminal_is_needed_but_a_coding_agent_may_not_set_a_password(m, monkeypatch):
    seen = []
    console.set_password(m, "me@example.org", PW, run=_run(seen))                  # no terminal asked
    assert len(seen) == 1
    for marker in ("CLAUDECODE", "CURSOR_AGENT", "CODEX_THREAD_ID"):
        monkeypatch.setenv(marker, "1")
        with pytest.raises(console.ConsoleError, match="coding agent"):
            console.set_password(m, "me@example.org", PW, run=_run(seen))
        monkeypatch.delenv(marker)
    assert len(seen) == 1                                                          # nothing ran under a marker
    monkeypatch.setenv("CODEX_HOME", "/h")                                         # the person's own setting
    console.set_password(m, "me@example.org", PW, run=_run(seen))
    assert len(seen) == 2


def test_h1_the_helper_refuses_under_an_agent_marker_and_says_so(m, monkeypatch, capsys):
    monkeypatch.setattr(console_ui, "_open", lambda dep: m)
    monkeypatch.setenv("CLAUDECODE", "1")
    assert console_ui.main(["set-password", "home", "me@example.org"], stdin=io.StringIO(PW + "\n")) == 1
    assert "coding agent" in capsys.readouterr().err


@pytest.mark.parametrize("bad", ["", "short", "a\nb" * 5, "x" * 201])
def test_a_bad_password_is_refused_before_anything_runs(m, bad):
    seen = []
    with pytest.raises(console.ConsoleError, match="one line of 8 to 200"):
        console.set_password(m, "me@example.org", bad, run=_run(seen))
    assert not seen


def test_refusals_are_the_same_as_for_the_terminal_command(m, tmp_path):
    seen = []
    with pytest.raises(console.ConsoleError, match="not an email|email"):
        console.set_password(m, "nope", PW, run=_run(seen))
    paused_marker(m.data, "console-auth").parent.mkdir(parents=True, exist_ok=True)
    paused_marker(m.data, "console-auth").write_text("switch-over")
    with pytest.raises(console.ConsoleError, match="paused"):
        console.set_password(m, "me@example.org", PW, run=_run(seen))
    (m.data / "console" / "current").unlink()
    with pytest.raises(console.ConsoleError, match="not installed"):
        console.set_password(m, "me@example.org", PW, run=_run(seen))
    assert not seen


def test_a_datastore_that_is_down_is_refused(m, monkeypatch):
    monkeypatch.setattr("arann.health.probe", lambda health, **kw: False)
    with pytest.raises(console.ConsoleError, match="datastore is not running"):
        console.set_password(m, "me@example.org", PW, run=_run([]))


def test_a_refusal_from_admin_is_one_line_and_never_holds_the_password(m):
    with pytest.raises(console.ConsoleError) as ex:
        console.set_password(m, "me@example.org", PW, run=_run([], 1, f"admin: no account for {PW}\n"))
    assert PW not in str(ex.value) and "no account" in str(ex.value)


def test_owners_are_the_recorded_emails_and_nothing_else(m):
    assert console.owners(m.data) == []
    from arann import secretstore
    secretstore.FileStore(m.data).put("console-owners", "me@example.org, you@example.org,not-an-email")
    assert console.owners(m.data) == ["me@example.org", "you@example.org"]


def test_new_password_is_twenty_unambiguous_characters():
    seen = {console.new_password() for _ in range(50)}
    assert len(seen) == 50 and all(len(p) == 20 and not set(p) & set("0O1lI") for p in seen)


# ---- the helper the UI runs --------------------------------------------------------------------------

def test_the_helper_prints_owners_as_json(m, monkeypatch, capsys):
    monkeypatch.setattr(console_ui, "_open", lambda dep: m)
    from arann import secretstore
    secretstore.FileStore(m.data).put("console-owners", "me@example.org")
    assert console_ui.main(["owners", "home"]) == 0
    assert json.loads(capsys.readouterr().out) == {"owners": ["me@example.org"]}


def test_the_helper_reads_the_password_from_stdin_and_prints_only_the_outcome(m, monkeypatch, capsys):
    monkeypatch.setattr(console_ui, "_open", lambda dep: m)
    got = []
    monkeypatch.setattr(console, "set_password", lambda mm, email, pw, **kw: got.append((email, pw)))
    assert console_ui.main(["set-password", "home", "me@example.org"], stdin=io.StringIO(PW + "\n")) == 0
    out = capsys.readouterr()
    assert got == [("me@example.org", PW)] and out.out == "password set\n" and PW not in out.err


def test_the_helper_says_one_line_on_a_refusal_and_usage_otherwise(m, monkeypatch, capsys):
    monkeypatch.setattr(console_ui, "_open", lambda dep: m)

    def refuse(*a, **k):
        raise console.ConsoleError("the custodian console is not installed: arann console home install")
    monkeypatch.setattr(console, "set_password", refuse)
    assert console_ui.main(["set-password", "home", "me@example.org"], stdin=io.StringIO(PW + "\n")) == 1
    assert "not installed" in capsys.readouterr().err
    assert console_ui.main(["frobnicate"]) == 2 and console_ui.main([]) == 2
    assert console_ui.main(["set-password", "home", "me@example.org", PW]) == 2    # a password argument is never taken


def test_a_timeout_or_crash_of_admin_says_the_password_may_have_changed(m):
    def slow(argv, env, cwd, stdin):
        raise subprocess.TimeoutExpired(argv, 1)
    with pytest.raises(console.ConsoleError, match="may or may not"):
        console.set_password(m, "me@example.org", PW, run=slow)


def test_the_password_is_scrubbed_before_the_line_is_cut(m):
    with pytest.raises(console.ConsoleError) as ex:
        console.set_password(m, "me@example.org", PW, run=_run([], 1, "y" * 190 + PW + "\n"))
    assert PW[:5] not in str(ex.value)


def test_the_helper_never_prints_a_traceback(m, monkeypatch, capsys):
    monkeypatch.setattr(console_ui, "_open", lambda dep: m)

    def boom(*a, **k):
        raise subprocess.TimeoutExpired(["/x/python"], 1)
    monkeypatch.setattr(console, "set_password", boom)
    assert console_ui.main(["set-password", "home", "me@example.org"], stdin=io.StringIO(PW + "\n")) == 1
    err = capsys.readouterr().err
    assert "TimeoutExpired" in err and "/x/python" not in err and "may or may not" in err
