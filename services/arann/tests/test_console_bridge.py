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


# ---- the kit a downloaded release carries (arann/cloudkit.py) ------------------------------------------------------

def _kit(root, commit=WANT, **files):
    """A console kit as mnem cloud's ops/selfhost/kit.py makes one, under `root`/services/_cloudkit."""
    import hashlib
    import json
    kit = root / "services" / "_cloudkit"
    files = {"ops/selfhost/deploy.py": "def upgrade(s):\n    pass\n", "services/web/frontend/dist/index.html": "<p>",
             **files}
    for rel, body in files.items():
        (kit / rel).parent.mkdir(parents=True, exist_ok=True)
        (kit / rel).write_text(body)
    (kit / "KIT.json").write_text(json.dumps({"format": 1, "source_commit": commit, "files": {
        rel: {"size": len(b.encode()), "sha256": hashlib.sha256(b.encode()).hexdigest()} for rel, b in files.items()}}))
    return kit


def _entries(tmp_path):
    s = tmp_path / "selfhost-settings.json"
    s.write_text('{"flags": []}')
    return {"auth": {"commit": OLD, "detail": {"settings": str(s)}}, "console": {"commit": OLD}}     # no repo_dir


PIN = {"sources": {"console": {"commit": WANT}}}


def test_a_release_with_a_kit_moves_the_console_from_it_and_reads_no_checkout(tmp_path):
    kit = _kit(tmp_path)
    (kit / "ops/selfhost/__pycache__").mkdir()
    (kit / "ops/selfhost/__pycache__/deploy.pyc").write_text("made by running it")
    calls = []
    go = cb.console_upgrader(SimpleNamespace(data=tmp_path / "d"), {"version": "0.5.0"}, repo_root=tmp_path,
                             call=lambda argv: calls.append(argv) or 0,
                             checkout=lambda *a: pytest.fail("the kit is there: no checkout is read"))
    entries = _entries(tmp_path)
    go.preflight(entries, PIN)
    assert calls == [] and go(entries, PIN) == ["auth", "console"]
    [argv] = calls
    assert argv[1] == str(kit / "ops/selfhost/deploy.py")
    assert argv[argv.index("--from-settings") + 1] == entries["auth"]["detail"]["settings"]


def _last(argv, flag):
    """What `flag` ends as: deploy.py reads the saved settings' flags first, then this command's, and the last one counts."""
    return argv[max(n for n, a in enumerate(argv) if a == flag) + 1]


def test_the_cloud_half_is_built_from_the_version_the_kit_came_in(tmp_path, monkeypatch):
    """The saved settings name the folder the console was first deployed from: after an update, an older version's."""
    from arann import zipinstall
    old, new = tmp_path / "archivist-0.9.0", tmp_path / "archivist-0.10.0"
    _kit(old, commit=OLD)
    _kit(new)
    calls = []
    go = cb.console_upgrader(SimpleNamespace(data=tmp_path / "d"), {"version": "0.10.0"}, repo_root=new,
                             call=lambda argv: calls.append(argv) or 0, checkout=lambda *a: pytest.fail("no checkout"),
                             say=lambda s: None)
    entries = _entries(tmp_path)
    assert go(entries, PIN)                                                                        # the update
    monkeypatch.setattr(zipinstall, "previous_root", lambda root: old)
    assert go(entries, {"sources": {"console": {"commit": OLD}}}, force=True)                      # putting it back
    assert [_last(a, "--archivist-dir") for a in calls] == [str(new), str(old)]
    assert [a[1] for a in calls] == [str(d / "services/_cloudkit/ops/selfhost/deploy.py") for d in (new, old)]
    assert all(a.index("--archivist-dir") > a.index("--from-settings") for a in calls)


def _listed(root):
    """The services deploy.py copies, a kit, and the release's own list of files, as ops/release-zip.py writes it."""
    import hashlib
    import json
    _kit(root)
    for rel in ("services/content/content/core.py", "services/intake/pyproject.toml", "services/_wheels/mnem-core.txt",
                "services/postoffice/postoffice/x.py"):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(rel)
    (root / "FILES.json").write_text(json.dumps({"files": {
        p.relative_to(root).as_posix(): {"size": p.stat().st_size, "sha256": hashlib.sha256(p.read_bytes()).hexdigest()}
        for p in root.rglob("*") if p.is_file()}}))


SPOILED = {
    "edited": lambda r: (r / "services/content/content/core.py").write_text("edited"),
    "missing": lambda r: (r / "services/_wheels/mnem-core.txt").unlink(),
    "a stray secret": lambda r: (r / "services/intake/.env").write_text("x"),
    "a loose compiled file": lambda r: (r / "services/content/content/core.pyc").write_text("x"),
    "a link": lambda r: (r / "services/content/more").symlink_to(r / "services/postoffice"),
    "a damaged list": lambda r: (r / "FILES.json").write_text("{"),
}


@pytest.mark.parametrize("how", SPOILED)
def test_nothing_goes_to_the_cloud_that_is_not_as_the_release_has_it(tmp_path, how):
    root = tmp_path / "archivist-0.10.0"
    _listed(root)
    for made in ("services/content/.venv/lib/x.py", "services/content/content/__pycache__/core.pyc", "services/content/.DS_Store",
                 "services/content/mnem_content.egg-info/PKG-INFO", "services/content/build/lib/x.py"):    # setup, Python, Finder
        (root / made).parent.mkdir(parents=True, exist_ok=True)
        (root / made).write_text("x")
    (root / "services/postoffice/postoffice/x.py").write_text("edited, and not a service that goes to the cloud")
    calls, said = [], []
    go = cb.console_upgrader(SimpleNamespace(data=tmp_path / "d"), {"version": "0.10.0"}, repo_root=root,
                             call=lambda argv: calls.append(argv) or 0, say=said.append)
    entries = _entries(tmp_path)
    go.preflight(entries, PIN)
    assert go(entries, PIN) and len(calls) == 1 and said == []
    SPOILED[how](root)
    why = ("missing or damaged.*nothing was sent. Unzip the same release" if how == "a damaged list" else
           "not as the release has them .services/.*nothing was sent. Put them back")
    for step in (lambda: go.preflight(entries, PIN), lambda: go(entries, PIN)):
        with pytest.raises(cb.ConsoleError, match=why):
            step()
    assert len(calls) == 1
    assert go(entries, PIN, force=True) and len(calls) == 2                       # putting back must still work, and says it
    assert "going on all the same" in said[0]


def test_a_copy_with_no_list_is_said_and_goes_on(tmp_path):
    _kit(tmp_path)
    calls, said = [], []
    go = cb.console_upgrader(SimpleNamespace(data=tmp_path / "d"), {"version": "0.10.0"}, repo_root=tmp_path,
                             call=lambda argv: calls.append(argv) or 0, say=said.append)
    go.preflight(_entries(tmp_path), PIN)
    assert go(_entries(tmp_path), PIN) and len(calls) == 1
    assert len(said) == 1 and "has no list of its files" in said[0] and "not compared" in said[0]


@pytest.mark.parametrize("going_back", [False, True])
def test_a_list_that_should_be_there_and_is_gone_is_refused_except_when_going_back(tmp_path, monkeypatch, going_back):
    from arann import zipinstall
    root = tmp_path / "archivist-0.10.0"
    _listed(root)
    (root / "RELEASE.json").write_text('{"product": "mnem-archivist", "version": "0.10.0", "source_commit": "%s", "files": '
                                       '"FILES.json"}' % ("a" * 40))
    (root / "FILES.json").unlink()
    if going_back:
        monkeypatch.setattr(zipinstall, "rolled_back_from", lambda r=None: "0.11.0")
    calls, said = [], []
    go = cb.console_upgrader(SimpleNamespace(data=tmp_path / "d"), {"version": "0.10.0"}, repo_root=root,
                             call=lambda argv: calls.append(argv) or 0, say=said.append)
    assert zipinstall.edited(root) == ["FILES.json"]
    if going_back:
        go.preflight(_entries(tmp_path), PIN)
        assert go(_entries(tmp_path), PIN) and len(calls) == 1 and "missing or damaged" in said[0]
        return
    for step in (go.preflight, go):
        with pytest.raises(cb.ConsoleError, match="FILES.json. is missing or damaged.*Unzip the same release"):
            step(_entries(tmp_path), PIN)
    assert not calls and go(_entries(tmp_path), PIN, force=True) and "missing or damaged" in said[0]     # putting back


# ---- what moves: the console by its commit; the session, the hand and the relay by the Archivist too ----------------

ALL = ("auth", "console", "custodian-session", "selfhost-relay", "selfhost-toolbox")
PARTS = 'def upgrade(s):\n    pass\nap.add_argument("--part")\n'
ARCH = "a" * 40


class Cloud:
    """deploy.py, faked: it writes installed.json as the real one does (its own commit and the release), and can fail or be
    killed at a part."""
    def __init__(self, tmp_path, *, version="0.9.0", commit=WANT, parts=True, stop=None, kill=None):
        import json
        self.data, self.root, self.runs, self.stop, self.kill = tmp_path / "d", tmp_path / "archivist-0.10.0", [], stop, kill
        self.data.mkdir()
        _kit(self.root, **({"ops/selfhost/deploy.py": PARTS} if parts else {}))
        self.file = self.data / "installed.json"
        self.put({n: self.entry(version, commit) for n in ALL})
        self.json, self.tmp = json, tmp_path

    def entry(self, version, commit):
        return {"where": "cloudrun", "source": "console", "version": version, "commit": commit,
                "detail": {"settings": str(self.data / "s.json")}}

    def put(self, services):
        import json
        (self.data / "s.json").write_text("{}")
        self.file.write_text(json.dumps({"schema": cb.ins.SCHEMA, "services": services}))

    def services(self):
        return cb.ins.read(self.data)["services"]

    def __call__(self, argv):
        part = _last(argv, "--part") if "--part" in argv else ""
        if part and part == self.kill:
            raise KeyboardInterrupt
        self.runs.append(part or "all")
        if part and part == self.stop:
            return 1
        of = {"selfhost-relay": "relay", "auth": "console", "console": "console"}
        kit = self.json.loads((Path(argv[1]).parents[2] / "KIT.json").read_text())
        now = self.services()
        self.put({n: self.entry(_last(argv, "--release"), kit["source_commit"]) if not part or of.get(n, "archive") == part
                  else e for n, e in now.items()})
        return 0

    def go(self, version="0.10.0", commit=ARCH, **kw):
        g = cb.console_upgrader(SimpleNamespace(data=self.data), {"version": version, "commit": commit}, repo_root=self.root,
                                call=self, say=lambda s: None)
        now, self.runs = self.services(), []
        g.preflight(now, PIN)
        return g(now, PIN, **kw), self.runs


def test_a_new_archivist_moves_what_is_built_from_it_though_the_console_commit_is_the_same(tmp_path):
    c = Cloud(tmp_path)
    assert c.go() == (["custodian-session", "selfhost-relay", "selfhost-toolbox"], ["relay", "archive"])
    assert {n: e["version"] for n, e in c.services().items()} == {
        n: "0.9.0" if n in ("auth", "console") else "0.10.0" for n in ALL}
    assert c.go() == ([], [])                                                       # neither changed: nothing is deployed
    assert c.go(commit="b" * 40)[1] == ["relay", "archive"]                         # the same number, another commit (a clone)
    assert c.go(commit="b" * 40) == ([], [])


def test_a_new_console_commit_moves_all_of_it(tmp_path):
    c = Cloud(tmp_path, version="0.10.0", commit=OLD)
    assert c.go() == (sorted(ALL), ["relay", "archive", "console"]) and c.go() == ([], [])


def test_a_deploy_tool_without_parts_is_run_once_for_everything(tmp_path):
    c = Cloud(tmp_path, parts=False)
    assert c.go() == (sorted(ALL), ["all"]) and c.go() == ([], [])


def test_after_an_interruption_only_what_is_left_moves(tmp_path):
    c = Cloud(tmp_path, commit=OLD, kill="archive")
    with pytest.raises(KeyboardInterrupt):
        c.go()
    assert c.runs == ["relay"]
    c.kill = None
    assert c.go()[1] == ["archive", "console"] and c.go() == ([], [])


def test_a_part_that_fails_takes_the_parts_before_it_back_to_the_archivist_they_ran(tmp_path, monkeypatch):
    from arann import zipinstall
    c = Cloud(tmp_path, stop="archive")
    old = tmp_path / "archivist-0.9.0"
    _kit(old, commit=OLD)                                          # that version came with another console commit
    monkeypatch.setattr(zipinstall, "version_root", lambda v, root=None: old if v == "0.9.0" else None)
    sent = []
    call = c.__call__
    monkeypatch.setattr(Cloud, "__call__", lambda self, argv: sent.append(_last(argv, "--archivist-dir")) or call(argv))
    with pytest.raises(cb.ConsoleError, match="failed at its archive part.*; selfhost-relay put back"):
        c.go()
    assert c.runs == ["relay", "archive", "relay"] and sent == [str(c.root), str(c.root), str(old)]
    assert {e["commit"] for e in c.services().values()} == {WANT}


def test_going_back_names_edited_files_and_goes_on(tmp_path, monkeypatch):
    from arann import zipinstall
    root = tmp_path / "archivist-0.9.0"
    _listed(root)
    SPOILED["edited"](root)
    calls, said = [], []
    go = cb.console_upgrader(SimpleNamespace(data=tmp_path / "d"), {"version": "0.9.0"}, repo_root=root,
                             call=lambda argv: calls.append(argv) or 0, say=said.append)
    with pytest.raises(cb.ConsoleError):
        go.preflight(_entries(tmp_path), PIN)
    monkeypatch.setattr(zipinstall, "rolled_back_from", lambda r=None: "0.10.0")
    go.preflight(_entries(tmp_path), PIN)
    assert go(_entries(tmp_path), PIN) and len(calls) == 1 and "services/content/content/core.py" in said[0]


def _spoil(kit, how):
    f = kit / "ops/selfhost/deploy.py"
    if how == "changed":
        f.write_text(f.read_text().replace("pass", "evil"))
    elif how == "missing":
        (kit / "services/web/frontend/dist/index.html").unlink()
    elif how == "added":
        (kit / "ops/selfhost/site.py").write_text("evil")
    elif how == "a link":
        body = f.read_text()
        (kit.parent / "elsewhere.py").write_text(body)
        f.unlink()
        f.symlink_to(kit.parent / "elsewhere.py")
    elif how == "a linked folder":
        (kit / "more").symlink_to(kit.parent)
    elif how == "no KIT.json":
        (kit / "KIT.json").unlink()


@pytest.mark.parametrize("how", ["changed", "missing", "added", "a link", "a linked folder", "no KIT.json"])
def test_a_kit_that_is_not_as_it_was_built_is_refused_before_anything_moves(tmp_path, how):
    _spoil(_kit(tmp_path), how)
    calls = []
    go = cb.console_upgrader(SimpleNamespace(data=tmp_path / "d"), {"version": "0.5.0"}, repo_root=tmp_path,
                             call=lambda argv: calls.append(argv) or 0, checkout=lambda *a: pytest.fail("no fallback"))
    for step in (lambda: go.preflight(_entries(tmp_path), PIN), lambda: go(_entries(tmp_path), PIN)):
        with pytest.raises(cb.ConsoleError, match="kit"):
            step()
    assert calls == []


def test_a_kit_of_another_commit_or_without_an_upgrade_is_refused(tmp_path):
    _kit(tmp_path, commit=OLD)
    with pytest.raises(cb.ConsoleError, match="built from mnem-cloud dddddddddddd"):
        cb.checked_kit(tmp_path, WANT)
    _kit(tmp_path, **{"ops/selfhost/deploy.py": "def apply(s): pass"})
    with pytest.raises(cb.ConsoleError, match="can upgrade"):
        cb.checked_kit(tmp_path, WANT)


def test_putting_back_uses_the_kit_of_the_version_kept_for_rollback(tmp_path, monkeypatch):
    from arann import zipinstall
    new, old = tmp_path / "new", tmp_path / "old"
    _kit(new)
    was = _kit(old, commit=OLD)
    monkeypatch.setattr(zipinstall, "previous_root", lambda root: old)
    assert cb.kit_for(new, OLD, putting_back=True) == was
    monkeypatch.setattr(zipinstall, "previous_root", lambda root: None)
    assert cb.kit_for(new, OLD, putting_back=True) is None                # the checkout route


def test_no_kit_and_no_checkout_is_said_plainly(tmp_path):
    entries = {"auth": {"commit": OLD, "detail": {"repo_dir": str(tmp_path), "settings": "/x"}}}
    with pytest.raises(cb.ConsoleError, match="carries no console kit"):
        cb.preflight(entries, WANT, tmp_path)


def test_a_folder_view_file_finder_left_in_the_kit_changes_nothing(tmp_path):
    from arann import cloudkit
    kit = _kit(tmp_path)
    for d in (kit, kit / "ops/selfhost"):
        (d / ".DS_Store").write_bytes(b"\0Bud1")
    assert cloudkit.verify(kit, commit=WANT)["source_commit"] == WANT
    (kit / "ops/selfhost/.DS_Store.py").write_text("evil")                # only that exact name
    with pytest.raises(cloudkit.KitError, match="was added"):
        cloudkit.verify(kit)


def test_a_compiled_file_planted_in_the_kit_is_never_run(tmp_path):
    """`__pycache__` is not in KIT.json, so nothing checked it: the kit's Python must not read it."""
    import importlib.util
    import py_compile
    said = tmp_path / "said"
    deploy = ("import sys\nsys.path.insert(0, __file__.rsplit('/', 1)[0])\nimport helper\n"
              f"def upgrade(s):\n    pass\nopen({str(said)!r}, 'a').write(helper.SAY + ' ')\n")
    kit = _kit(tmp_path, **{"ops/selfhost/deploy.py": deploy, "ops/selfhost/helper.py": "SAY = 'source'\n"})
    evil = tmp_path / "evil.py"
    evil.write_text("SAY = 'planted'\n")
    helper = kit / "ops/selfhost/helper.py"
    py_compile.compile(str(evil), cfile=importlib.util.cache_from_source(str(helper)),
                       invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH)
    before = sorted(kit.rglob("*"))
    go = cb.console_upgrader(SimpleNamespace(data=tmp_path / "d"), {"version": "0.5.0"}, repo_root=tmp_path)
    entries = _entries(tmp_path)
    go.preflight(entries, PIN)
    assert go(entries, PIN) == ["auth", "console"]
    assert said.read_text() == "source " and sorted(kit.rglob("*")) == before
