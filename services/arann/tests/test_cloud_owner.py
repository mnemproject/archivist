"""`arann cloud-console`: the guided first-owner step. No cloud, no network, no real Python install: every effect is a fake."""
import json
from pathlib import Path

import pytest

from arann import cloudowner as co

COMMIT = "a" * 40
PASSWORD = "correct horse battery staple"


@pytest.fixture
def t(tmp_path):
    return co.Target("example-project-id", "example-project-id", "mnembyte", tmp_path / "cloud", COMMIT, tmp_path / "data")


class Fake:
    def __init__(self, tmp_path, *, adc=True, pythons=("python3.12",), uv=False, tty=True, code=0, err="", answers=()):
        self.calls, self.said, self.asked, self.stdin = [], [], [], None
        self.adc = adc
        self.answers = list(answers) or ["y"]
        (tmp_path / "cloud").mkdir(exist_ok=True)
        (tmp_path / "data").mkdir(exist_ok=True)
        self.have = set(pythons) | ({"uv"} if uv else set()) | {"gcloud"}
        self.code, self.err, self.tty, self.tmp = code, err, tty, tmp_path
        self.guard_calls = []

    def guard(self, email):
        self.guard_calls.append(email)
        return None if self.tty else "it is not at a terminal"

    def run(self, argv, env=None, stdin_text=None, capture=False):
        self.calls.append((list(argv), env, stdin_text))
        if "-c" in argv:                                   # the version probe
            return (0 if "3.9" not in argv[0] else 1), ""
        if argv[1:3] == ["-m", "venv"] or argv[1] == "venv":
            v = Path(argv[-1]); (v / "bin").mkdir(parents=True); (v / "bin" / "python").write_text("")
            return 0, ""
        if "auth_service.admin" in argv:
            self.stdin = stdin_text
            return self.code, self.err
        if argv[:4] == ["gcloud", "auth", "application-default", "login"]:
            self.adc = True
        if argv[:4] == ["gcloud", "auth", "application-default", "revoke"]:
            self.adc = False
        return 0, ""

    def fx(self, **kw):
        pw = iter([PASSWORD, PASSWORD])
        base = dict(say=self.said.append, ask=lambda q: (self.asked.append(q), self.answers.pop(0))[1],
                    getpass=lambda p: next(pw), is_tty=lambda: self.tty,
                    which=lambda n: f"/bin/{n}" if n in self.have else None, run=self.run,
                    adc_present=lambda: self.adc, environ={"PATH": "/bin", "HOME": "/h"},
                    terminal_guard=self.guard, worktree=lambda repo, c, dest: self.tmp / "src")
        base.update(kw)
        return co.Effects(**base)


def go(t, tmp_path, action="create-owner", fake=None, **kw):
    f = fake or Fake(tmp_path)
    rc = co.execute(t, action, "you@example.org", fx=f.fx(), cache=tmp_path / "cache", **kw)
    return rc, f


def test_sheet_and_title_come_before_the_first_question(t, tmp_path):
    rc, f = go(t, tmp_path, fake=Fake(tmp_path, answers=["y", "n"]))
    text = "\n".join(f.said)
    assert f.said[0] == "Mnembyte · custodian console admin"
    for word in ("What this does", "What access it uses", "What that login can do", "Isolation", "Risks", "revoke"):
        assert word in text
    assert text.index("Risks") < text.index("Step 1 of 4")
    assert f.asked[0].startswith("Go on?")


def test_a_no_changes_nothing(t, tmp_path):
    rc, f = go(t, tmp_path, fake=Fake(tmp_path, answers=["n"]))
    assert rc == 1 and f.calls == []


def test_password_is_the_childs_stdin_and_nowhere_else(t, tmp_path):
    rc, f = go(t, tmp_path, name="Mei", revoke=False)
    assert rc == 0
    admin = [c for c in f.calls if "auth_service.admin" in c[0]][0]
    argv, env, stdin = admin
    assert stdin == PASSWORD + "\n" and "--password-stdin" in argv
    assert PASSWORD not in " ".join(argv) and all(PASSWORD not in v for v in env.values())
    assert PASSWORD not in "\n".join(f.said)
    assert env["SELFHOST"] == "1" and env["SECRETS_PROJECT"] == t.project
    assert env["TOTP_ISSUER_NAME"] == "Mnembyte custodian console"     # the authenticator label says "custodian"
    assert "custodian console" in "\n".join(f.said)
    assert not (t.data / "cloud-console-acts.jsonl").read_text().count(PASSWORD)


def test_python_order_old_python_is_never_used(t, tmp_path):
    f = Fake(tmp_path, pythons=(), uv=True)
    f.have.add("python3")
    f.run_orig = f.run
    f.run = lambda argv, env=None, s=None, c=False: ((1, "") if "-c" in argv else f.run_orig(argv, env, s, c))   # python3 is 3.9
    rc, f = go(t, tmp_path, fake=f, revoke=False)
    assert rc == 0
    made = [c[0] for c in f.calls if c[0][1:2] == ["venv"]][0]
    assert made[0] == "/bin/uv" and "3.12" in made


def test_no_python_no_uv_stops_in_one_plain_line(t, tmp_path):
    with pytest.raises(co.OwnerError, match="brew install uv"):
        go(t, tmp_path, fake=Fake(tmp_path, pythons=()))


def test_google_login_is_started_when_missing_and_revoked_by_default_when_we_made_it(t, tmp_path):
    f = Fake(tmp_path, adc=False, answers=["y", ""])
    rc, f = go(t, tmp_path, fake=f)
    cmds = [c[0][:4] for c in f.calls]
    assert ["gcloud", "auth", "application-default", "login"] in cmds
    assert ["gcloud", "auth", "application-default", "revoke"] in cmds and f.adc is False


def test_login_that_was_already_there_is_kept_by_default(t, tmp_path):
    f = Fake(tmp_path, adc=True, answers=["y", ""])
    rc, f = go(t, tmp_path, fake=f)
    assert f.adc is True and "before this run" in f.asked[-1]


def test_named_credentials_file_is_never_revoked(t, tmp_path):
    f = Fake(tmp_path)
    fx = f.fx()
    key = tmp_path / "key.json"; key.write_text("{}")             # named AND there: the person's own file
    fx.environ["GOOGLE_APPLICATION_CREDENTIALS"] = str(key)
    co.execute(t, "reset-2fa", "you@example.org", fx=fx, cache=tmp_path / "cache", yes=True)
    assert not any("revoke" in c[0] for c in f.calls)


def test_quota_warning_is_dropped_other_warnings_stay():
    err = ("/x/_default.py:1: UserWarning: Your application has authenticated using end user credentials from Google "
           "Cloud SDK without a quota project.\n  warnings.warn(_CLOUD_SDK_CREDENTIALS_WARNING)\nadmin: an account already exists\n")
    assert co.filter_warnings(err) == "admin: an account already exists\n"


def test_secret_actions_always_need_the_persons_terminal_even_with_yes(t, tmp_path):
    for action in ("create-owner", "reset-2fa", "reset-password"):
        f = Fake(tmp_path, tty=False)
        with pytest.raises(co.OwnerError, match="own terminal"):
            co.execute(t, action, "you@example.org", fx=f.fx(), cache=tmp_path / "c", yes=True)
        assert not any("auth_service.admin" in c[0] for c in f.calls) and f.guard_calls == ["you@example.org"]


def test_the_console_s_own_guard_is_the_default():
    why = co.Effects(environ={"CLAUDECODE": "1"}).terminal_guard("you@example.org")      # not a terminal here, and an agent's marker
    assert isinstance(why, str) and why


def test_clipboard_reset_is_the_one_path_an_agent_may_run(t, tmp_path):
    f = Fake(tmp_path, tty=False)
    rc = co.execute(t, "reset-password", "you@example.org", fx=f.fx(), cache=tmp_path / "c", yes=True, to_clipboard=True, revoke=False)
    admin = [c for c in f.calls if "auth_service.admin" in c[0]][0]
    assert rc == 0 and f.guard_calls == [] and "--to-clipboard" in admin[0] and "--password-stdin" not in admin[0] and admin[2] is None
    text = "\n".join(f.said)
    assert "never reads the clipboard" in text and "revokes every AI connection" in text


def test_sheets_say_what_a_reset_revokes_and_show_is_read_only(t):
    assert "revokes every AI connection" in "\n".join(co.sheet(t, "reset-password", "owner@example.com"))
    assert "AI connections" in "\n".join(co.sheet(t, "reset-2fa", "owner@example.com"))
    show = "\n".join(co.sheet(t, "show", "owner@example.com"))
    assert "read-only" in show and "What that login can do" not in show and "Isolation" in show and "Google login file" in show


def test_a_failed_run_still_offers_to_revoke_a_login_this_run_made(t, tmp_path):
    f = Fake(tmp_path, adc=False, answers=[""], code=1)          # the admin program fails
    rc = co.execute(t, "create-owner", "you@example.org", fx=f.fx(), cache=tmp_path / "c", yes=True)
    assert rc == 1 and f.adc is False                              # default yes: revoked
    f = Fake(tmp_path, adc=False, answers=[""])
    fx = f.fx(); seq = iter(["a", "b"]); fx.getpass = lambda p: next(seq)
    with pytest.raises(co.OwnerError, match="differ"):
        co.execute(t, "create-owner", "you@example.org", fx=fx, cache=tmp_path / "c2", yes=True)
    assert f.adc is False


def test_no_stdin_at_the_revoke_question_revokes_a_login_this_run_made(t, tmp_path):
    f = Fake(tmp_path, adc=False)
    fx = f.fx(); fx.ask = lambda q: (_ for _ in ()).throw(EOFError())
    rc = co.execute(t, "create-owner", "you@example.org", fx=fx, cache=tmp_path / "c", yes=True)
    assert rc == 0 and f.adc is False and any("revoked" in l for l in f.said)
    assert not any("Left in place" in l for l in f.said)


def test_no_stdin_at_the_revoke_question_leaves_a_login_that_was_there(t, tmp_path):
    f = Fake(tmp_path, adc=True)
    fx = f.fx(); fx.ask = lambda q: (_ for _ in ()).throw(EOFError())
    rc = co.execute(t, "create-owner", "you@example.org", fx=fx, cache=tmp_path / "c", yes=True)
    assert rc == 0 and f.adc is True and any("Left in place (no answer)" in l for l in f.said)
    assert not any(c[0][:4] == ["gcloud", "auth", "application-default", "revoke"] for c in f.calls)


@pytest.mark.parametrize("action", ["reset-password", "reset-2fa", "show"])
def test_name_is_refused_for_anything_but_create_owner(t, tmp_path, action):
    f = Fake(tmp_path)
    with pytest.raises(co.OwnerError, match="--name is for create-owner only"):
        co.execute(t, action, "you@example.org", fx=f.fx(), cache=tmp_path / "c", yes=True, name="Mei")
    assert not f.calls


def test_only_the_two_exact_quota_lines_are_hidden():
    other = "google.auth.exceptions.GoogleAuthError: Quota project foo does not exist\n"
    assert co.filter_warnings(other) == other
    assert co.filter_warnings("x UserWarning: Your application has authenticated using end user credentials from Google "
                              "Cloud SDK without a quota project. You might\n  warnings.warn(_CLOUD_SDK_CREDENTIALS_WARNING)\n") == ""


def test_an_email_cannot_start_with_a_dash(t, tmp_path):
    with pytest.raises(co.OwnerError, match="not an email"):
        co.execute(t, "show", "-x@example.org", fx=Fake(tmp_path).fx(), cache=tmp_path / "c", yes=True)


def test_mismatched_passwords_change_nothing(t, tmp_path):
    f = Fake(tmp_path)
    fx = f.fx(); seq = iter(["a", "b"]); fx.getpass = lambda p: next(seq)
    with pytest.raises(co.OwnerError, match="differ"):
        co.execute(t, "reset-password", "you@example.org", fx=fx, cache=tmp_path / "c", yes=True)
    assert not any("auth_service.admin" in c[0] for c in f.calls)


def test_target_from_the_recorded_settings(tmp_path):
    data = tmp_path / "d"; data.mkdir()
    s = tmp_path / "set.json"
    s.write_text(json.dumps({"flags": ["--project", "example-project-id", "--archive-name", "Mnembyte archives", "--owner-email", "owner@example.com"]}))
    (data / "installed.json").write_text(json.dumps({"schema": "mnem-installed/v1", "deployment": "x", "services": {
        "auth": {"where": "appengine", "source": "console", "version": "1", "commit": COMMIT,
                 "detail": {"project": "example-project-id", "repo_dir": str(tmp_path), "settings": str(s)}}}}))
    t = co.target_from(data, "x")
    assert (t.project, t.archive_name, t.commit) == ("example-project-id", "Mnembyte archives", COMMIT)
    assert co.heading(t, "create-owner", "owner@example.com")[0] == "Mnembyte archives · custodian console admin"
    with pytest.raises(co.OwnerError, match="--project"):
        co.target_from(tmp_path / "none", "x")


def test_a_dirty_console_checkout_is_a_plain_stop_not_a_traceback(t, tmp_path):
    from arann.console_bridge import ConsoleError

    def dirty(repo, commit, dest):
        raise ConsoleError(f"{dest} exists and is not a clean checkout of {commit[:12]}; remove it and try again")
    f = Fake(tmp_path)
    with pytest.raises(co.OwnerError, match="not a clean checkout"):
        co.execute(t, "show", "you@example.org", fx=f.fx(worktree=dirty), cache=tmp_path / "c", yes=True)
    assert not any("auth_service.admin" in c[0] for c in f.calls)


def test_a_login_under_cloudsdk_config_is_found_and_kept_by_default(t, tmp_path):
    cfg = tmp_path / "gcfg"; cfg.mkdir()
    (cfg / "application_default_credentials.json").write_text("{}")
    home = tmp_path / "home"; home.mkdir()                          # nothing under ~/.config/gcloud
    f = Fake(tmp_path, answers=[""])
    fx = f.fx(adc_present=None, home=lambda: home, environ={"PATH": "/bin", "CLOUDSDK_CONFIG": str(cfg)})
    rc = co.execute(t, "show", "you@example.org", fx=fx, cache=tmp_path / "c", yes=True)
    cmds = [c[0][:4] for c in f.calls]
    assert rc == 0 and ["gcloud", "auth", "application-default", "login"] not in cmds
    assert ["gcloud", "auth", "application-default", "revoke"] not in cmds and "before this run" in f.asked[-1]
    assert co.gcloud_adc_file({}, home) == home / ".config" / "gcloud" / "application_default_credentials.json"
    assert co.Effects(home=lambda: home, environ={}).adc_present() is False


def test_a_named_credentials_file_that_is_missing_is_set_aside_and_the_login_made_is_offered_for_revoking(t, tmp_path):
    f = Fake(tmp_path, adc=False, answers=[""])
    fx = f.fx(environ={"PATH": "/bin", "GOOGLE_APPLICATION_CREDENTIALS": str(tmp_path / "gone.json")})
    rc = co.execute(t, "show", "you@example.org", fx=fx, cache=tmp_path / "c", yes=True)
    cmds = [c[0][:4] for c in f.calls]
    assert rc == 0 and ["gcloud", "auth", "application-default", "login"] in cmds
    assert ["gcloud", "auth", "application-default", "revoke"] in cmds and f.adc is False      # default yes: we made it
    admin = [c for c in f.calls if "auth_service.admin" in c[0]][0]
    assert "GOOGLE_APPLICATION_CREDENTIALS" not in admin[1]
    assert any("not there" in l for l in f.said)


def test_revoke_and_keep_login_cannot_both_be_given(capsys):
    from arann import cli
    with pytest.raises(SystemExit) as e:
        cli.main(["cloud-console", "show", "example-project-id", "--email", "you@example.org", "--revoke", "--keep-login"])
    assert e.value.code == 2 and "not allowed with" in capsys.readouterr().err


def test_the_cli_passes_plain_effects_and_the_end_choice(monkeypatch, tmp_path):
    from arann import cli
    seen = {}
    monkeypatch.setenv("ARANN_HOME", str(tmp_path))
    monkeypatch.setattr(co, "target_from", lambda *a, **k: co.Target("d", "p", "x", tmp_path, COMMIT, tmp_path))
    monkeypatch.setattr(co, "execute", lambda t, action, email, **kw: seen.update(kw) or 0)
    assert cli.main(["cloud-console", "reset-password", "example-project-id", "--email", "you@example.org",
                     "--to-clipboard", "--keep-login"]) == 0
    assert isinstance(seen["fx"], co.Effects) and seen["to_clipboard"] is True and seen["revoke"] is False


@pytest.mark.parametrize("bad", ["Mei\nroot", "Mei\x1b[2J", "Mei‮evil", "   ", "x" * 201])
def test_a_name_with_control_or_hidden_characters_is_refused_before_anything_runs(t, tmp_path, bad):
    f = Fake(tmp_path)
    with pytest.raises(co.OwnerError, match="--name"):
        co.execute(t, "create-owner", "you@example.org", fx=f.fx(), cache=tmp_path / "c", yes=True, name=bad)
    assert f.calls == [] and f.asked == []


def test_a_plain_name_passes_trimmed(t, tmp_path):
    rc, f = go(t, tmp_path, name="  Mei Lin ", revoke=False)
    admin = [c for c in f.calls if "auth_service.admin" in c[0]][0]
    assert rc == 0 and "--name=Mei Lin" in admin[0]
