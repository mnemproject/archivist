"""The console half of arann upgrade (S6 U4): deploy.py upgrade run from a checkout of the pinned console commit."""
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from arann import console_bridge as cb

WANT, OLD = "c" * 40, "d" * 40
ENTRIES = {"auth": {"where": "appengine", "source": "console", "commit": OLD,
                    "detail": {"repo_dir": "/x/mnem-cloud", "settings": "/x/build/selfhost-settings.json"}},
           "console": {"where": "appengine", "source": "console", "commit": OLD}}


def test_it_runs_deploy_upgrade_from_the_pinned_commit(tmp_path):
    m = SimpleNamespace(data=tmp_path)
    calls, outs = [], []
    go = cb.console_upgrader(m, {"version": "0.5.0"}, call=lambda argv: calls.append(argv) or 0,
                             checkout=lambda repo, c, dest: outs.append((repo, c, dest)) or dest)
    assert go(ENTRIES, {"sources": {"console": {"commit": WANT}}}) == ["auth", "console"]
    [(repo, c, dest)] = outs
    assert repo == Path("/x/mnem-cloud") and c == WANT and dest == tmp_path / "upgrade" / f"console-{WANT[:12]}"
    [argv] = calls
    assert argv[1] == str(dest / "ops" / "selfhost" / "deploy.py") and argv[2] == "upgrade"
    assert argv[argv.index("--from-settings") + 1] == "/x/build/selfhost-settings.json" and "--yes" in argv
    assert argv[argv.index("--release") + 1] == "0.5.0"
    assert argv[argv.index("--installed") + 1] == str(tmp_path / "installed.json")


def test_nothing_runs_when_the_console_is_at_the_pin_unless_forced(tmp_path):
    m = SimpleNamespace(data=tmp_path)
    calls = []
    go = cb.console_upgrader(m, {"version": "0.5.0"}, call=lambda argv: calls.append(argv) or 0,
                             checkout=lambda repo, c, dest: dest)
    assert go(ENTRIES, {"sources": {"console": {"commit": OLD}}}) == [] and calls == []
    assert go(ENTRIES, {"sources": {}}) == []
    assert go(ENTRIES, {"sources": {"console": {"commit": OLD}}}, force=True) and len(calls) == 1


def test_a_failed_console_upgrade_and_missing_settings_are_refused(tmp_path):
    m = SimpleNamespace(data=tmp_path)
    go = cb.console_upgrader(m, {"version": "0.5.0"}, call=lambda argv: 1, checkout=lambda r, c, d: d)
    with pytest.raises(cb.ConsoleError):
        go(ENTRIES, {"sources": {"console": {"commit": WANT}}})
    bare = {"auth": {"commit": OLD, "detail": {"project": "p"}}}
    with pytest.raises(cb.ConsoleError) as e:
        go(bare, {"sources": {"console": {"commit": WANT}}})
    assert "deploy.py apply --installed" in str(e.value)


def _git(cwd, *a):
    return subprocess.run(["git", *a], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


def test_worktree_at_checks_out_the_commit_once(tmp_path, monkeypatch):
    for k, v in dict(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.org", GIT_COMMITTER_NAME="t",
                     GIT_COMMITTER_EMAIL="t@example.org", GIT_CONFIG_GLOBAL="/dev/null").items():
        monkeypatch.setenv(k, v)
    repo = tmp_path / "cloud"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "f").write_text("1")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "one")
    sha = _git(repo, "rev-parse", "HEAD")
    dest = tmp_path / "data" / "upgrade" / "console-x"
    assert cb.worktree_at(repo, sha, dest) == dest and (dest / "f").read_text() == "1"
    assert cb.worktree_at(repo, sha, dest) == dest                      # again: reused
    with pytest.raises(cb.ConsoleError):
        cb.worktree_at(repo, "e" * 40, tmp_path / "other")               # not there even after a fetch
    with pytest.raises(cb.ConsoleError):
        cb.worktree_at(repo, "not-a-sha", tmp_path / "o2")


def test_a_console_step_that_cannot_run_stops_the_converge_before_anything_moves(tmp_path, monkeypatch):
    from arann import console_bridge as cb, upgrade as up
    import test_upgrade as T
    m = T.manifest(tmp_path)
    T.placed(m)
    from arann import installed as ins
    ins.record(m.data, "dep", {
        "index": {"where": "appengine", "source": "archivist", "version": "0.3.0", "commit": T.OLD,
                  "detail": {"project": "proj-12345", "service": "index", "version": "aold"}},
        "console": {"where": "appengine", "source": "console", "version": "0.3.0", "commit": "d" * 40}}, by="t")

    def go(entries, pin, force=False):
        raise AssertionError("must not run")
    go.preflight = lambda entries, pin: cb.preflight(entries, "c" * 40)
    g = T.Gcloud()
    with pytest.raises(up.UpgradeError) as e:
        up.Converge(m=m, here=T.HERE, run=g, fetch=lambda u: 200, backend=T.Backend(), say=lambda s: None,
                    sleep=lambda s: None, console=go).all()
    assert "do not say where its checkout" in str(e.value) and "nothing had moved" in str(e.value)
    assert g.calls == []


def test_a_console_commit_without_deploy_upgrade_is_refused(tmp_path):
    import subprocess
    from arann import console_bridge as cb
    repo = tmp_path / "cloud"
    (repo / "ops/selfhost").mkdir(parents=True)
    (repo / "ops/selfhost/deploy.py").write_text("def apply(): pass\n")
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e",
           "GIT_CONFIG_GLOBAL": "/dev/null", "PATH": "/usr/bin:/bin"}
    for a in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "x"]):
        subprocess.run(["git", "-C", str(repo), *a], check=True, env=env)
    head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    entries = {"console": {"commit": "d" * 40, "detail": {"repo_dir": str(repo), "settings": "/x/s.json"}}}
    with pytest.raises(cb.ConsoleError) as e:
        cb.preflight(entries, head)
    assert "has no `deploy.py upgrade`" in str(e.value)
