"""`arann console <dep> acts on|off` (S2g): the console may sign what an owner approves only after the person says so, and only
from a console and a manifest that keep new keys, take the one-writer lock and check who calls."""
import json
from importlib import resources

import pytest
import yaml

from arann import cli, console
from arann.backends import label_for
from arann.manifest import parse
from arann.secretstore import FileStore


class Backend:
    def __init__(self, *running):
        self.up = {label_for("home", n) for n in running}

    def is_running(self, label):
        return label in self.up if label in {label_for("home", n) for n in console.SERVICES} else True    # the archive is up


@pytest.fixture
def home(tmp_path):
    raw = yaml.safe_load(resources.files("arann").joinpath("local.yaml").read_text())
    data = tmp_path / "data"
    build = tmp_path / "build"
    data.mkdir()
    (data / "founding.json").write_text("{}")
    for rel, marker in console.ACTS_MARKERS:
        f = build / "src" / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(marker)
    (build / "console.json").write_text(json.dumps({"commit": "c" * 40, "dir": str(build), "archivist": "x"}))
    console._point(console.Places(data), build)
    return parse(raw, deployment="home", data=data, tools_dir=tmp_path / "tools")


def turn(m, on, *running, restart=None, said=None):
    console.acts(m, on, backend=Backend(*running), check=lambda h: True, restart=restart or (lambda *a, **k: None),
                 say=(said if said is not None else []).append)


def test_off_until_told_and_off_again_at_once(home):
    assert console.acts_on(home.data) is False
    turn(home, True)
    path = home.data / "console" / "acts"
    assert console.acts_on(home.data) and json.loads((path / "on.json").read_text()) == {"on": True}
    assert (path.stat().st_mode & 0o077) == 0
    turn(home, False, *console.SERVICES, restart=lambda *a, **k: pytest.fail("off restarts nothing"))
    assert console.acts_on(home.data) is False


def test_what_runs_is_restarted_before_an_act_is_accepted(home):
    seen = []
    turn(home, True, *console.SERVICES, restart=lambda m, b, *, say, names: seen.append((names, console.acts_on(m.data))))
    assert seen == [(["console-hand", "console-session", "console"], False)] and console.acts_on(home.data)


def test_a_restart_that_fails_leaves_them_off_even_when_they_were_on(home):
    turn(home, True)

    def fails(*a, **k):
        raise console.ConsoleError("did not become healthy")
    with pytest.raises(console.ConsoleError, match="healthy.*arann up home"):
        turn(home, True, "console-session", restart=fails)
    assert console.acts_on(home.data) is False


def test_a_console_installed_before_the_token_gets_one_when_it_starts(home, monkeypatch):
    """After `init --refresh` the manifest names a file no install made. Both services make or find the same one."""
    from arann import launch
    monkeypatch.setattr("arann.controller.service_env", lambda m, svc, base: {
        k: v for k, v in svc.env.items() if k == "MNEM_SESSION_TOKEN_FILE"})
    path = home.data / "secrets" / "console-session-token"
    seen = []
    for name in ("console-session", "console"):
        launch.prepared(home, home.service(name), {})
        seen.append(path.read_text())
    assert seen[0] == seen[1] and len(seen[0]) == 64 and (path.stat().st_mode & 0o077) == 0
    assert FileStore(home.data).get("console-session-token") == seen[0]
    launch.prepared(home, home.service("console-auth"), {})
    assert [p.name for p in path.parent.iterdir()] == [path.name]


def test_off_is_written_even_while_another_console_change_runs(home):
    turn(home, True)
    with console._console_lock(home.data), pytest.raises(console.ConsoleError, match="is running"):
        console.acts(home, False, say=lambda *_: None, wait=0)
    assert console.acts_on(home.data) is False


def test_off_wins_over_an_on_that_is_still_restarting(home):
    def restart(*a, **k):
        with pytest.raises(console.ConsoleError, match="is running"):
            console.acts(home, False, say=lambda *_: None, wait=0)
    with pytest.raises(console.ConsoleError, match="stay off"):
        turn(home, True, *console.SERVICES, restart=restart)
    assert console.acts_on(home.data) is False


def test_uninstall_forgets_what_was_approved(home):
    turn(home, True)
    q = home.data / "console" / "acts" / "queue.sqlite"
    q.write_text("x")
    console._uninstall(home.data, say=lambda *_: None)
    assert not q.exists()


@pytest.mark.parametrize("which", range(len(console.ACTS_MARKERS)))
def test_an_older_console_is_refused(home, which):
    f = home.data / "console" / "current" / "src" / console.ACTS_MARKERS[which][0]
    f.write_text("older")
    with pytest.raises(console.ConsoleError, match="older than this"):
        turn(home, True)
    f.unlink()
    with pytest.raises(console.ConsoleError, match="older than this"):
        turn(home, True)
    assert console.acts_on(home.data) is False


@pytest.mark.parametrize("service, name", [("console-hand", "MNEM_KEYRING_SAVE"), ("console-hand", "MNEM_OPERATOR_PQ_WORDS"), ("console-session", "CHAIN_TASKS_LOCAL_DIR"),
                                           ("console", "MNEM_SESSION_TOKEN_FILE")])
def test_an_older_manifest_is_refused(home, service, name):
    home.service(service).env.pop(name)
    with pytest.raises(console.ConsoleError, match="init home --refresh"):
        turn(home, True)
    assert console.acts_on(home.data) is False


def test_no_console_is_refused_and_uninstall_turns_them_off(home):
    turn(home, True)
    console._uninstall(home.data, say=lambda *_: None)
    assert console.acts_on(home.data) is False
    with pytest.raises(console.ConsoleError, match="not installed"):
        turn(home, True)


@pytest.mark.parametrize("text", ["", "[]", '{"on": 1}', '{"on": "true"}'])
def test_anything_but_a_plain_yes_is_off(home, text):
    turn(home, True)
    (home.data / "console" / "acts" / "on.json").write_text(text)
    assert console.acts_on(home.data) is False


def test_the_manifest_gives_every_writer_one_lock_and_both_ends_one_token(home):
    env = {n: home.service(n).env for n in ("toolbox", "processor", "console-hand", "console-session", "console")}
    assert len({env[n]["MNEM_ONE_WRITER_LOCK"] for n in ("toolbox", "processor", "console-hand")}) == 1
    assert len({env[n]["MNEM_KEYRING_PATH"] for n in ("toolbox", "processor", "console-hand")}) == 1
    assert env["console-hand"]["MNEM_KEYRING_SAVE"] == "1"
    for k in ("MNEM_OPERATOR_PQ_WORDS", "MNEM_OPERATOR_PQ_NATIVE_SINCE"):       # one escrow for both
        assert env["console-hand"][k] == env["processor"][k] != ""
    assert env["console-session"]["MNEM_SESSION_TOKEN_FILE"] == env["console"]["MNEM_SESSION_TOKEN_FILE"] == \
        str(home.data / "secrets" / "console-session-token")
    assert env["console-session"]["SESSION_SELF_URL"] == env["console"]["GATEWAY_URL"]
    assert env["console-session"]["CHAIN_TASKS_LOCAL_DIR"] == str(home.data / "console" / "acts")


def test_the_command(home, monkeypatch, capsys):
    monkeypatch.setattr(cli, "open_manifest", lambda dep: home)
    called = []
    monkeypatch.setattr(console, "acts", lambda m, on: called.append(on))
    run = lambda *rest: cli.main(["console", "home", *rest])  # noqa: E731
    assert run("acts", "on") == 0 and run("acts", "off") == 0 and called == [True, False]
    assert run("acts") == 1 and run("acts", "yes") == 1 and run("acts", "on", "off") == 1 and run("acts", "--json", "on") == 1
    assert called == [True, False]
    capsys.readouterr()
    monkeypatch.setattr(console, "adopted", lambda tools: [])
    assert run("status", "--json") == 0 and json.loads(capsys.readouterr().out)["acts"] is False
