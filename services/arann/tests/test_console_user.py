"""S4c: the console's logins, made in the person's own terminal; a password reset an agent may run (on the person's word) goes to the
clipboard, never into a chat."""
import dataclasses
import json
import os
from importlib import resources

import pytest
import yaml

from arann import console
from arann.launch import paused_marker
from arann.manifest import parse

OK = lambda email: None                                  # noqa: E731 — the person's own terminal
REFUSED = lambda email: "it is not at a terminal"        # noqa: E731


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    """The datastore answers, and no coding agent's marker leaks in from whatever runs these tests."""
    monkeypatch.setattr("arann.health.probe", lambda health, **kw: True)
    for k in console.AGENT_MARKERS:
        monkeypatch.delenv(k, raising=False)
    for prefix, spared in console.AGENT_PREFIXES:               # CODEX_* too, from the same list the guard reads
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


def _run(seen):
    def run(argv, env, cwd):
        seen.append((argv, env, cwd))
        return 0
    return run


def test_add_runs_the_auth_admin_with_console_auth_s_own_settings(m):
    seen = []
    assert console.user(m, "add", "Me@Example.org", name="Me", at_terminal=OK, run=_run(seen)) == 0
    argv, env, cwd = seen[0]
    assert argv[0] == str(m.data / "console" / "current" / "venv" / "bin" / "python")
    assert argv[1:] == ["-m", "auth_service.admin", "create-user", "me@example.org", "--name=Me"]
    assert env["SELFHOST"] == "1" and env["SIGNUP_MODE"] == "closed" and env["REQUIRE_2FA"] == "1"
    assert env["ACTIVE_PEPPER_FILE"] == str(m.data / "secrets" / "console-pepper")
    assert env["DATASTORE_NAMESPACE"] == "home-console-auth"
    assert not any(k in env for k in ("ACTIVE_PEPPER", "SESSION_SECRET"))       # files only, never values


def test_the_environment_is_console_auth_s_prepared_one(m, monkeypatch):
    seen, given = [], []

    def prepared(mm, svc, base):
        given.append((svc.name, base))
        return ["x"], {"FROM_PREPARED": "1"}, "/work"
    monkeypatch.setattr("arann.launch.prepared", prepared)
    console.user(m, "show", "me@example.org", at_terminal=REFUSED, run=_run(seen))
    assert given[0][0] == "console-auth"
    assert seen[0][1:] == ({"FROM_PREPARED": "1"}, "/work")


def test_a_name_is_one_token_and_one_line(m):
    seen = []
    console.user(m, "add", "me@example.org", name="-x Me ", at_terminal=OK, run=_run(seen))
    assert seen[0][0][-1] == "--name=-x Me"                  # a leading '-' stays part of the name
    for bad in ("", "  ", "a\nb", "a\x1bb", "x" * 201):
        with pytest.raises(console.ConsoleError, match="one line"):
            console.user(m, "add", "me@example.org", name=bad, at_terminal=OK, run=_run([]))


@pytest.mark.parametrize("action", console.PRINTS_SECRETS)
def test_what_prints_a_secret_runs_only_at_the_person_s_terminal(m, action):
    with pytest.raises(console.ConsoleError, match="in your own terminal"):
        console.user(m, action, "me@example.org", at_terminal=REFUSED, run=_run([]))


class _Tty:
    def __init__(self, tty):
        self.tty = tty

    def isatty(self):
        return self.tty


def test_the_terminal_guard(monkeypatch):
    asked = []
    monkeypatch.setattr("getpass.getpass", lambda prompt: asked.append(prompt) or "Me@Example.org ")
    monkeypatch.setattr("sys.stdin", _Tty(True))
    monkeypatch.setattr("sys.stdout", _Tty(True))
    assert console._at_the_person_s_terminal("me@example.org", env={}) is None
    assert asked                                                                    # the email, typed again
    assert "did not match" in console._at_the_person_s_terminal("you@example.org", env={})
    for marker in ("CLAUDECODE", "CODEX_SANDBOX", "CURSOR_AGENT"):
        assert marker in console._at_the_person_s_terminal("me@example.org", env={marker: "1"})
    monkeypatch.setattr("sys.stdout", _Tty(False))
    assert "not at a terminal" in console._at_the_person_s_terminal("me@example.org", env={})
    monkeypatch.setattr("sys.stdout", _Tty(True))
    monkeypatch.setattr("sys.stdin", _Tty(False))
    assert "not at a terminal" in console._at_the_person_s_terminal("me@example.org", env={})


def test_an_agent_marker_refuses_even_at_a_tty(m, monkeypatch):
    monkeypatch.setattr("sys.stdin", _Tty(True))
    monkeypatch.setattr("sys.stdout", _Tty(True))
    monkeypatch.setattr("getpass.getpass", lambda prompt: pytest.fail("asked although an agent runs it"))
    monkeypatch.setenv("CLAUDECODE", "1")
    with pytest.raises(console.ConsoleError, match="CLAUDECODE is set"):
        console.user(m, "reset-2fa", "me@example.org", run=_run([]))


def test_a_clipboard_reset_and_show_may_run_anywhere(m):
    seen = []
    console.user(m, "reset-password", "me@example.org", to_clipboard=True, at_terminal=REFUSED, run=_run(seen))
    console.user(m, "show", "me@example.org", at_terminal=REFUSED, run=_run(seen))
    assert seen[0][0][3:] == ["reset-password", "me@example.org", "--to-clipboard"]
    assert seen[1][0][3:] == ["show", "me@example.org"]
    with pytest.raises(console.ConsoleError, match="reset-password only"):
        console.user(m, "show", "me@example.org", to_clipboard=True, at_terminal=OK, run=_run([]))


def test_refusals(m):
    for kw, why in (({"action": "drop"}, "one of"), ({"email": "nobody"}, "not an email"),
                    ({"action": "add", "to_clipboard": True}, "reset-password only"),
                    ({"action": "show", "name": "x"}, "add only")):
        args = {"action": "show", "email": "me@example.org", **kw}
        with pytest.raises(console.ConsoleError, match=why):
            console.user(m, args.pop("action"), args.pop("email"), at_terminal=OK, run=_run([]), **args)
    (m.data / "console" / "current").unlink()
    with pytest.raises(console.ConsoleError, match="not installed"):
        console.user(m, "show", "me@example.org", run=_run([]))


def test_the_datastore_down_refuses(m, monkeypatch):
    monkeypatch.setattr("arann.health.probe", lambda health, **kw: False)
    with pytest.raises(console.ConsoleError, match="datastore is not running: arann up home"):
        console.user(m, "show", "me@example.org", run=_run([]))
    seen = []                                                       # an explicit check wins over the probe
    console.user(m, "show", "me@example.org", run=_run(seen), check=lambda health: True)
    assert seen


def test_console_auth_paused_refuses(m):
    marker = paused_marker(m.data, "console-auth")
    marker.parent.mkdir(parents=True)
    marker.write_text("switch-over")
    seen = []
    with pytest.raises(console.ConsoleError, match="cannot be changed while console-auth is paused"):
        console.user(m, "show", "me@example.org", run=_run(seen))
    assert not seen


def test_an_old_manifest_refuses(m):
    old = dataclasses.replace(m, services=tuple(s for s in m.services if s.name != "console-auth"))
    with pytest.raises(console.ConsoleError, match="init home --refresh"):
        console.user(old, "show", "me@example.org", run=_run([]))


@pytest.fixture
def cli(monkeypatch, m):
    from arann import cli
    monkeypatch.setattr(cli, "open_manifest", lambda dep: m)
    calls = []

    def user(mm, what, email, **kw):
        calls.append((what, email, kw))
        return 0
    monkeypatch.setattr(console, "user", user)
    return cli, calls


def test_cli_user_forms(cli):
    main, calls = cli[0].main, cli[1]
    assert main(["console", "home", "user", "add", "me@example.org", "--name", "Me"]) == 0
    assert main(["console", "home", "user", "--name", "Me Too", "add", "me@example.org"]) == 0       # intermixed
    assert main(["console", "home", "user", "reset-password", "--to-clipboard", "me@example.org"]) == 0
    assert calls == [("add", "me@example.org", {"name": "Me", "to_clipboard": False}),
                     ("add", "me@example.org", {"name": "Me Too", "to_clipboard": False}),
                     ("reset-password", "me@example.org", {"name": None, "to_clipboard": True})]


def test_cli_user_needs_an_action_and_an_email(cli, capsys):
    main = cli[0].main
    assert main(["console", "home", "user", "add"]) == 1
    assert "user <add|" in capsys.readouterr().err
    assert main(["console", "home", "user", "drop", "me@example.org"]) == 1
    assert main(["console", "home", "user", "add", "me@example.org", "--owner", "x"]) == 1
    assert not cli[1]


def test_cli_user_refused_away_from_a_terminal(monkeypatch, m, capsys):
    from arann import cli
    monkeypatch.setattr(cli, "open_manifest", lambda dep: m)
    monkeypatch.setattr("sys.stdin.isatty", lambda: False, raising=False)
    assert cli.main(["console", "home", "user", "add", "me@example.org"]) == 1
    assert "in your own terminal" in capsys.readouterr().err


def test_cli_install_options_still_parse_after_the_remainder(monkeypatch, cli):
    seen = []
    monkeypatch.setattr(console, "install", lambda *a, **kw: seen.append(kw) or 0, raising=False)
    cli[0].main(["console", "home", "install", "--owner", "a@example.org", "--owner", "b@example.org",
                 "--commit", "c0ffee"])
    assert seen[0]["owners"] == ["a@example.org", "b@example.org"] and seen[0]["commit"] == "c0ffee"
    assert cli[0].main(["console", "home", "install", "--bogus"]) == 1


# ---- review round 2 -------------------------------------------------------------------------------------------------

def test_a_clipboard_reset_carries_the_display_through(m, monkeypatch):
    """admin's clipboard probe on Linux needs the display; prepared() does not pass it on."""
    for k, v in (("DISPLAY", ":0"), ("WAYLAND_DISPLAY", "wayland-0"), ("XDG_RUNTIME_DIR", "/run/user/1000")):
        monkeypatch.setenv(k, v)
    seen = []
    console.user(m, "reset-password", "me@example.org", to_clipboard=True, at_terminal=REFUSED, run=_run(seen))
    env = seen[0][1]
    assert (env["DISPLAY"], env["WAYLAND_DISPLAY"], env["XDG_RUNTIME_DIR"]) == (":0", "wayland-0", "/run/user/1000")
    console.user(m, "show", "me@example.org", at_terminal=REFUSED, run=_run(seen))       # only for the clipboard
    assert "WAYLAND_DISPLAY" not in seen[1][1]
    monkeypatch.delenv("WAYLAND_DISPLAY")                                                # unset stays unset
    console.user(m, "reset-password", "me@example.org", to_clipboard=True, at_terminal=REFUSED, run=_run(seen))
    assert "WAYLAND_DISPLAY" not in seen[2][1] and seen[2][1]["DISPLAY"] == ":0"


def test_agent_markers_empty_values_and_the_codex_prefix(monkeypatch):
    monkeypatch.setattr("getpass.getpass", lambda prompt: "me@example.org")
    monkeypatch.setattr("sys.stdin", _Tty(True))
    monkeypatch.setattr("sys.stdout", _Tty(True))
    for marker in ("CLAUDECODE", "CODEX_SANDBOX", "CODEX_CI", "CODEX_MANAGED_BY_NPM"):
        assert marker in console._at_the_person_s_terminal("me@example.org", env={marker: ""})    # set, though empty
    assert console._at_the_person_s_terminal("me@example.org", env={"CODEX_HOME": "/x"}) is None  # the person's own
    assert console._at_the_person_s_terminal("me@example.org", env={"CURSOR_SOMETHING": "1"}) is None
    assert console._agent_marker({"CODEX_HOME": "", "CODEXY": "1"}) is None


def test_an_agent_marker_s_refusal_says_another_terminal(m, monkeypatch):
    monkeypatch.setenv("CURSOR_TRACE_ID", "")
    with pytest.raises(console.ConsoleError, match=r"from another terminal \(not inside an AI tool\)"):
        console.user(m, "add", "me@example.org", at_terminal=OK, run=_run([]))


@pytest.mark.parametrize("bad", ["-x@example.org", "--to-clipboard@example.org", "me\x00@example.org",
                                 "me\x1b@example.org", "me@exa\x7fmple.org"])
def test_an_email_never_starts_with_a_dash_nor_holds_a_control(m, bad):
    with pytest.raises(console.ConsoleError, match="not an email"):
        console.user(m, "show", bad, at_terminal=OK, run=_run([]))
    with pytest.raises(console.ConsoleError, match="not an email"):
        console.user_argv(m, "show", bad)
    with pytest.raises(console.ConsoleError, match="not an email"):
        console._owners([bad])


def test_an_agent_cannot_disable_but_may_enable(m, monkeypatch):
    monkeypatch.setattr("getpass.getpass", lambda prompt: pytest.fail("disable asks nothing at the terminal"))
    monkeypatch.setenv("CLAUDECODE", "1")
    with pytest.raises(console.ConsoleError, match="CLAUDECODE is set"):
        console.user(m, "disable", "me@example.org", run=_run([]))
    seen = []
    console.user(m, "enable", "me@example.org", run=_run(seen))
    assert seen[0][0][3:] == ["enable-user", "me@example.org"]
    monkeypatch.delenv("CLAUDECODE")
    monkeypatch.setattr("sys.stdin", _Tty(False))                     # no tty and no retype for disable
    console.user(m, "disable", "me@example.org", run=_run(seen))
    assert seen[1][0][3:] == ["disable-user", "me@example.org"]


def test_paused_and_unprepared_refuse_before_the_email_is_asked_again(m, monkeypatch):
    marker = paused_marker(m.data, "console-auth")
    marker.parent.mkdir(parents=True)
    marker.write_text("switch-over")
    asked = lambda email: pytest.fail("asked at the terminal although it is paused")  # noqa: E731
    with pytest.raises(console.ConsoleError, match="cannot be changed while console-auth is paused"):
        console.user(m, "add", "me@example.org", at_terminal=asked, run=_run([]))
    marker.unlink()
    from arann.launch import LaunchError

    def prepared(*a):
        raise LaunchError("console-auth runs on GCP now")
    monkeypatch.setattr("arann.launch.prepared", prepared)
    with pytest.raises(console.ConsoleError, match="runs on GCP"):
        console.user(m, "add", "me@example.org", at_terminal=asked, run=_run([]))


def test_a_pause_is_read_from_its_marker_not_from_a_message(m, monkeypatch):
    from arann.launch import LaunchError

    def prepared(*a):
        raise LaunchError("the paused-files folder is unreadable")
    monkeypatch.setattr("arann.launch.prepared", prepared)
    with pytest.raises(console.ConsoleError, match="paused-files folder is unreadable"):
        console.user(m, "show", "me@example.org", at_terminal=OK, run=_run([]))


def test_a_child_killed_by_a_signal_returns_1(m):
    assert console.user(m, "show", "me@example.org", at_terminal=OK, run=lambda a, env, cwd: -9) == 1
    assert console.user(m, "show", "me@example.org", at_terminal=OK, run=lambda a, env, cwd: 3) == 3


def test_ctrl_c_at_the_prompt_goes_up_to_the_cli(monkeypatch, m, capsys):
    from arann import cli

    def interrupted(prompt):
        raise KeyboardInterrupt
    monkeypatch.setattr("getpass.getpass", interrupted)
    monkeypatch.setattr("sys.stdin", _Tty(True))
    monkeypatch.setattr("sys.stdout", _Tty(True))
    with pytest.raises(KeyboardInterrupt):
        console._at_the_person_s_terminal("me@example.org", env={})
    monkeypatch.setattr(cli, "open_manifest", lambda dep: m)
    assert cli.main(["console", "home", "user", "add", "me@example.org"]) == 130
    assert "stopped" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [["console", "home", "user", "--help"], ["console", "home", "user", "add", "-h"],
                                  ["console", "home", "install", "--help"]])
def test_cli_help_prints_help(cli, capsys, argv):
    assert cli[0].main(argv) == 0
    out = capsys.readouterr()
    assert "usage:" in out.out and "console:" not in out.err
    assert not cli[1]


def test_cli_install_options_before_user_refuse(cli, capsys):
    main = cli[0].main
    assert main(["console", "home", "--owner", "x@example.org", "user", "add", "me@example.org"]) == 1
    assert "--owner" in capsys.readouterr().err
    assert not cli[1]



# ---- second review: CODEX_* in the fixture; Unicode controls; XAUTHORITY; no abbreviations; foreign options ----

@pytest.mark.parametrize("bad", ["me\u202e@example.org", "me\x9b@example.org", "me\u200b@example.org"])
def test_an_email_with_a_unicode_control_or_format_character_is_refused(bad):
    with pytest.raises(console.ConsoleError):
        console._email(bad)


def test_a_name_with_a_bidi_override_is_refused(tmp_path):
    with pytest.raises(console.ConsoleError, match="--name"):
        console.user_argv(types_m(tmp_path), "add", "me@example.org", name="Me\u202eevil")


def types_m(tmp_path):
    import types
    return types.SimpleNamespace(data=tmp_path, deployment="home")


def test_xauthority_rides_with_the_clipboard_only():
    assert "XAUTHORITY" in console.CLIPBOARD_ENV


def test_cli_takes_no_abbreviated_flags(cli):
    main = cli[0].main
    assert main(["console", "home", "user", "reset-password", "me@example.org", "--to-clip"]) == 1
    assert main(["console", "home", "install", "--comm", "abc"]) == 1
    assert not cli[1]


@pytest.mark.parametrize("argv", [["status", "--owner", "x@example.org"], ["status", "--purge"],
                                  ["uninstall", "--owner", "x@example.org"], ["uninstall", "--json"],
                                  ["install", "--purge"]])
def test_cli_refuses_an_option_the_action_does_not_take(cli, capsys, argv):
    assert cli[0].main(["console", "home", *argv]) == 1
    assert "does not take" in capsys.readouterr().err


def test_cli_ctrl_c_during_a_user_action_is_130_not_a_traceback(monkeypatch, cli, capsys):
    def stopped(*a, **k):
        raise KeyboardInterrupt
    monkeypatch.setattr(console, "user", stopped)
    assert cli[0].main(["console", "home", "user", "show", "me@example.org"]) == 130
    assert "stopped" in capsys.readouterr().err



# ---- third review: real names pass; abbreviations before the action; XAUTHORITY reaches the child ----

@pytest.mark.parametrize("name", ["José", "Jose\u0301", "علی\u200cرضا", "ශ්\u200dර", "Nguyễn Thị", "Ana\u00adMaria",
                                  "\U0001F469\u200d\U0001F4BB Dev"])
def test_real_names_with_joiners_and_marks_pass(tmp_path, name):
    argv = console.user_argv(types_m(tmp_path), "add", "me@example.org", name=name)
    assert argv[-1] == f"--name={name}"


@pytest.mark.parametrize("name", ["Me\u202eevil", "Me\u200bthere", "Me\u2028Two", "Me\u2029Two", "Me\x1b[2J",
                                  "Me\ufeff", "Me\u2066x", "Bob\u0378", "Bob\ufdd0", "Bob\uffff",
                                  "\u200d\u200c\u00ad", "\u3164", "\u2800"])
def test_names_that_hide_or_break_lines_are_refused(tmp_path, name):
    with pytest.raises(console.ConsoleError, match="--name"):
        console.user_argv(types_m(tmp_path), "add", "me@example.org", name=name)


def test_the_email_stays_strict_about_joiners():
    with pytest.raises(console.ConsoleError):
        console._email("me\u200d@example.org")


@pytest.mark.parametrize("argv", [["--pur", "uninstall"], ["--comm", "abc", "install"], ["install", "--json"]])
def test_no_abbreviation_or_unused_option_anywhere(cli, capsys, argv):
    try:
        rc = cli[0].main(["console", "home", *argv])
    except SystemExit as e:                                  # argparse's own refusal
        rc = e.code
    assert rc not in (0, None) and not cli[1]


def test_a_name_of_dash_h_is_never_help(cli, capsys):
    assert cli[0].main(["console", "home", "user", "add", "me@example.org", "--name", "-h"]) == 1   # not help: refused
    assert "usage:" not in capsys.readouterr().out
    assert cli[0].main(["console", "home", "user", "add", "me@example.org", "--name=-h"]) == 0     # the way to say it
    assert cli[1] == [("add", "me@example.org", {"name": "-h", "to_clipboard": False})]


def test_xauthority_reaches_the_child_with_the_clipboard_only(m, monkeypatch):
    monkeypatch.setenv("XAUTHORITY", "/run/user/1000/gdm/Xauthority")
    seen = []
    console.user(m, "reset-password", "me@example.org", to_clipboard=True, at_terminal=REFUSED, run=_run(seen))
    console.user(m, "show", "me@example.org", at_terminal=REFUSED, run=_run(seen))
    assert seen[0][1]["XAUTHORITY"] == "/run/user/1000/gdm/Xauthority" and "XAUTHORITY" not in seen[1][1]


def test_source_and_converge_take_their_value_and_nothing_else(monkeypatch, cli, capsys):
    got = []
    monkeypatch.setattr(console, "set_source", lambda m, p: got.append(("source", str(p))))
    monkeypatch.setattr(console, "source_checkout", lambda m: "/src")
    monkeypatch.setattr(console, "converge", lambda m, c: got.append(("converge", c)))
    main = cli[0].main
    assert main(["console", "home", "source", "/src/mnem-cloud"]) == 0
    assert main(["console", "home", "converge", "a" * 40]) == 0
    assert got == [("source", "/src/mnem-cloud"), ("converge", "a" * 40)]
    assert main(["console", "home", "converge"]) == 1
    assert main(["console", "home", "converge", "a" * 40, "--owner", "x@example.org"]) == 1
    assert main(["console", "home", "install", "foo"]) == 1
    assert "takes no value" in capsys.readouterr().err


def test_a_user_action_runs_under_the_console_lock(m, tmp_path):
    seen = []

    def run(argv, env, cwd):
        with pytest.raises(console.ConsoleError, match="another console change"):
            with console._console_lock(m.data):                    # a converge or uninstall now is refused
                pass
        seen.append(argv)
        return 0
    assert console.user(m, "show", "me@example.org", at_terminal=OK, run=run) == 0 and seen
    with console._console_lock(m.data):                            # a held lock: the user action waits, then says so
        import time
        t = time.monotonic()
        orig = console._console_lock
        try:
            console._console_lock = lambda data, **kw: orig(data, wait=0.2)
            with pytest.raises(console.ConsoleError, match="waited"):
                console.user(m, "show", "me@example.org", at_terminal=OK, run=lambda *a, **k: 0)
        finally:
            console._console_lock = orig
        assert time.monotonic() - t < 5


@pytest.mark.parametrize("argv,msg", [(["converge", "a" * 40, "b" * 40], "takes one value"),
                                      (["converge", "--purge", "a" * 40], "does not take --purge"),
                                      (["source", "-odd"], "./-name"),
                                      (["status", "foo"], "takes no value"),
                                      (["uninstall", "foo"], "takes no value")])
def test_source_converge_and_strays_say_what_is_wrong(cli, capsys, argv, msg):
    assert cli[0].main(["console", "home", *argv]) == 1
    assert msg in capsys.readouterr().err


def test_source_and_converge_help_is_their_own(cli, capsys):
    assert cli[0].main(["console", "home", "converge", "-h"]) == 0
    out = capsys.readouterr().out
    assert "40 hex" in out and "--owner" not in out



def test_what_changed_between_the_prompt_and_the_lock_is_refused(m, monkeypatch):
    """Under the lock the console is looked at again: an uninstall or a pause that landed meanwhile stops it."""
    def after_prompt(email):
        from arann.launch import paused_marker
        paused_marker(m.data, "console-auth").parent.mkdir(parents=True, exist_ok=True)
        paused_marker(m.data, "console-auth").write_text("x")
        return None
    with pytest.raises(console.ConsoleError, match="paused"):
        console.user(m, "add", "me@example.org", at_terminal=after_prompt, run=lambda *a, **k: pytest.fail("ran"))


def test_the_lock_is_released_when_admin_fails(m):
    def boom(*a, **k):
        raise RuntimeError("admin died")
    with pytest.raises(RuntimeError):
        console.user(m, "show", "me@example.org", at_terminal=OK, run=boom)
    with console._console_lock(m.data):                             # free again
        pass
