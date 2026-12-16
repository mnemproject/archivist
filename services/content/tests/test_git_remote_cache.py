"""WK9: where git-remote-mnem keeps its kilai worktree cache is configurable (`remote.<r>.mnemcache` /
$MNEM_GIT_CACHE) with a size cap (`remote.<r>.mnemcachemax` / $MNEM_GIT_CACHE_MAX); the default stays
~/.cache/mnem-git when neither is set."""
import importlib.util
import os
import subprocess
import sys

import pytest

from content.git_remote import (CACHE_MARKER, DEFAULT_CACHE_ROOT, claim_cache, RemoteError, cache_dir, cache_settings, dir_size,
                                fresh_worktree_dir, parse_size)

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))


def cfg_of(**kv):
    return lambda key: kv.get(key, "")


def test_the_default_is_unchanged_when_nothing_is_set():
    root, cap = cache_settings(cfg_of(), {})
    assert root == os.path.expanduser("~/.cache/mnem-git") and DEFAULT_CACHE_ROOT == "~/.cache/mnem-git"
    assert cap is None
    assert cache_dir(root, "mnembyte", 32) == os.path.join(os.path.expanduser("~/.cache/mnem-git"), "mnembyte", "ch32")


def test_the_remotes_setting_beats_the_environment_which_beats_the_default(tmp_path):
    a, b = str(tmp_path / "a"), str(tmp_path / "b")
    assert cache_settings(cfg_of(mnemcache=a), {"MNEM_GIT_CACHE": b})[0] == a
    assert cache_settings(cfg_of(), {"MNEM_GIT_CACHE": b})[0] == b


def test_a_tilde_is_expanded_and_a_relative_path_is_refused():
    assert cache_settings(cfg_of(mnemcache="~/agent/cache"), {})[0] == os.path.expanduser("~/agent/cache")
    for bad in ("cache", "./cache", "../x"):
        with pytest.raises(RemoteError, match="absolute"):
            cache_settings(cfg_of(mnemcache=bad), {})


@pytest.mark.parametrize("text,n", [("4096", 4096), ("1k", 1024), ("500M", 500 << 20), ("2G", 2 << 30),
                                    ("1.5g", int(1.5 * (1 << 30))), ("3MB", 3 << 20), (" 10t ", 10 << 40)])
def test_sizes_parse(text, n):
    assert parse_size(text) == n


@pytest.mark.parametrize("bad", ["", "abc", "0", "-5M", "12x", "M", "inf", "nan", "1e400", "1e3", "5 GB", "1_000", "1e999g", "9" * 400, "9" * 400 + "g"])
def test_bad_sizes_are_refused(bad):
    with pytest.raises(RemoteError):
        parse_size(bad)


def test_the_cap_comes_from_the_remote_or_the_environment():
    assert cache_settings(cfg_of(mnemcachemax="2G"), {})[1] == 2 << 30
    assert cache_settings(cfg_of(), {"MNEM_GIT_CACHE_MAX": "500M"})[1] == 500 << 20
    assert cache_settings(cfg_of(mnemcachemax="1G"), {"MNEM_GIT_CACHE_MAX": "500M"})[1] == 1 << 30
    with pytest.raises(RemoteError):
        cache_settings(cfg_of(mnemcachemax="lots"), {})


def fill(cache, store_bytes):
    claim_cache(str(cache), str(cache.parent))
    os.makedirs(cache / "store" / "ab", exist_ok=True)
    (cache / "store" / "ab" / "obj").write_bytes(b"x" * store_bytes)
    (cache / "clone-project.json").write_text("{}")                     # worktree state: always rebuilt
    (cache / ".lock").write_text("")


def test_a_store_over_the_cap_is_cleared_and_one_under_it_is_kept(tmp_path):
    cache = tmp_path / "c"
    fill(cache, 1000)
    msgs = []
    fresh_worktree_dir(str(cache), max_store_bytes=2000, log=msgs.append)
    assert (cache / "store/ab/obj").exists() and msgs == []             # under the cap: kept, as before
    fresh_worktree_dir(str(cache), max_store_bytes=1000)
    assert (cache / "store/ab/obj").exists()                            # exactly at the cap: kept
    fresh_worktree_dir(str(cache), max_store_bytes=999, log=msgs.append)
    assert not (cache / "store").exists() and (cache / ".lock").exists()
    assert not (cache / "clone-project.json").exists()                  # the usual emptying still happens
    assert len(msgs) == 1 and "over the 999 cap" in msgs[0]


def test_without_a_cap_the_store_is_always_kept(tmp_path):
    cache = tmp_path / "c"
    fill(cache, 5000)
    fresh_worktree_dir(str(cache))
    assert (cache / "store/ab/obj").exists() and not (cache / "clone-project.json").exists()
    assert dir_size(str(cache / "store")) == 5000


# ---- the helper script and `wire` use it --------------------------------------------------------------------

def _load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, path)
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    loader.exec_module(mod)
    return mod


import importlib.machinery  # noqa: E402


def test_the_helper_locks_the_configured_cache_and_not_the_hard_coded_one(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    mine = tmp_path / "agent-cache"
    for k, v in (("mnembook", "b1"), ("mnemchannel", "5"), ("mnemcache", str(mine))):
        subprocess.run(["git", "-C", str(repo), "config", f"remote.origin.{k}", v], check=True)
    monkeypatch.chdir(repo)
    helper = _load("git_remote_mnem_wk9", os.path.join(_ROOT, "ops", "git-remote-mnem"))

    class Signer:
        ss58_address = "5Fake"
    monkeypatch.setattr(helper, "bind_operator", lambda *a, **k: Signer())
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    pytest.importorskip("bootstrap.kilai")
    port = helper._kilai_port("origin", "dep/ch5")
    assert (mine / "dep" / "ch5" / ".lock").exists()
    assert not (home / ".cache").exists()
    # the cap reaches the worktree rebuild: an over-cap store is cleared before the (stubbed) clone starts
    store = mine / "dep" / "ch5" / "store"
    store.mkdir()
    (store / "obj").write_bytes(b"x" * 2048)
    subprocess.run(["git", "-C", str(repo), "config", "remote.origin.mnemcachemax", "1024"], check=True)
    helper2 = _load("git_remote_mnem_wk9c", os.path.join(_ROOT, "ops", "git-remote-mnem"))
    monkeypatch.setattr(helper2, "bind_operator", lambda *a, **k: Signer())
    port.cache_lock.close()
    import bootstrap.kilai as bk

    class Stop(Exception):
        pass

    def stub(*a, **k):
        raise Stop()
    monkeypatch.setattr(bk, "build_stacks", stub)
    port2 = helper2._kilai_port("origin", "dep/ch5")
    with pytest.raises(Stop):
        port2.open_worktree()
    assert not store.exists()
    port2.cache_lock.close()


def test_the_helper_falls_back_to_the_default_cache_when_nothing_is_set(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    for k, v in (("mnembook", "b1"), ("mnemchannel", "5")):
        subprocess.run(["git", "-C", str(repo), "config", f"remote.origin.{k}", v], check=True)
    monkeypatch.chdir(repo)
    monkeypatch.delenv("MNEM_GIT_CACHE", raising=False)
    helper = _load("git_remote_mnem_wk9b", os.path.join(_ROOT, "ops", "git-remote-mnem"))

    class Signer:
        ss58_address = "5Fake"
    monkeypatch.setattr(helper, "bind_operator", lambda *a, **k: Signer())
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    pytest.importorskip("bootstrap.kilai")
    port = helper._kilai_port("origin", "dep/ch5")
    assert (home / ".cache" / "mnem-git" / "dep" / "ch5" / ".lock").exists()
    port.cache_lock.close()


def test_wire_records_the_cache_and_refuses_a_bad_one_before_changing_anything(tmp_path):
    spec = importlib.util.spec_from_file_location("codebook_remote_wk9", os.path.join(_ROOT, "ops", "codebook-remote.py"))
    cr = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cr)
    work = tmp_path / "work"
    work.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)
    subprocess.run(["git", "-C", str(work), "remote", "add", "origin", str(tmp_path / "github.git")], check=True)

    def cfg(key):
        return subprocess.run(["git", "-C", str(work), "config", "--get", f"remote.origin.{key}"],
                              capture_output=True, text=True).stdout.strip()
    book = f"mnem::dir:{tmp_path / 'book'}"
    with pytest.raises(SystemExit, match="absolute"):
        cr.main(["wire", str(work), "--remote", book, "--no-helper", "--cache", "relative/dir"])
    with pytest.raises(SystemExit, match="cache size"):
        cr.main(["wire", str(work), "--remote", book, "--no-helper", "--cache-max", "lots"])
    assert subprocess.run(["git", "-C", str(work), "remote"], capture_output=True,
                          text=True).stdout.split() == ["origin"]                    # nothing was wired
    assert cr.main(["wire", str(work), "--remote", book, "--no-helper", "--cache", str(tmp_path / "c"),
                    "--cache-max", "500M"]) == 0
    assert cfg("mnemcache") == str(tmp_path / "c") and cfg("mnemcachemax") == "500M"


# ---- the wipe only ever touches a folder the helper made (review of #1487) ------------------------------------

def test_a_users_existing_folder_under_a_configured_root_is_refused_and_left_alone(tmp_path):
    root = tmp_path / "mine"
    thesis = root / "acme" / "ch3"
    (thesis / "photos").mkdir(parents=True)
    (thesis / "thesis.txt").write_text("years of work")
    with pytest.raises(RemoteError, match="not empty and was not made by git-remote-mnem"):
        claim_cache(str(thesis), str(root))
    with pytest.raises(RemoteError, match="was not claimed"):
        fresh_worktree_dir(str(thesis))                                   # defence in depth: the wipe itself refuses
    assert (thesis / "thesis.txt").read_text() == "years of work" and (thesis / "photos").is_dir()


def test_an_empty_or_missing_folder_is_claimed_and_a_marked_one_is_reused(tmp_path):
    root = tmp_path / "r"
    cache = root / "dep" / "ch1"
    claim_cache(str(cache), str(root))
    assert (cache / CACHE_MARKER).is_file()
    (cache / "junk").write_text("x")
    claim_cache(str(cache), str(root))                                     # marked: fine, and still ours to wipe
    assert fresh_worktree_dir(str(cache)) == str(cache)
    assert not (cache / "junk").exists() and (cache / CACHE_MARKER).exists()


def test_the_old_default_layout_is_adopted_once_but_a_configured_root_is_not(tmp_path):
    old = tmp_path / "old-default"
    cache = old / "dep" / "ch1"
    (cache / "store").mkdir(parents=True)
    (cache / "clone-project.json").write_text("{}")                        # what the helper left before the marker
    claim_cache(str(cache), str(old), adopt_root=str(old))
    assert (cache / CACHE_MARKER).is_file() and (cache / "store").is_dir()
    other = tmp_path / "other" / "dep" / "ch1"
    other.mkdir(parents=True)
    (other / "x").write_text("1")
    with pytest.raises(RemoteError, match="not empty"):
        claim_cache(str(other), str(tmp_path / "other"), adopt_root=str(old))


def test_a_symlinked_cache_folder_or_parent_is_refused_and_its_target_untouched(tmp_path):
    home = tmp_path / "home"
    (home / "photos").mkdir(parents=True)
    (home / "notes.txt").write_text("keep")
    root = tmp_path / "root"
    (root / "dep").mkdir(parents=True)
    os.symlink(home, root / "dep" / "ch1")                                 # <root>/dep/ch1 -> a home-like folder
    with pytest.raises(RemoteError, match="symbolic link"):
        claim_cache(str(root / "dep" / "ch1"), str(root))
    os.symlink(home, root / "linked")                                      # a parent below the root
    with pytest.raises(RemoteError, match="symbolic link"):
        claim_cache(str(root / "linked" / "ch1"), str(root))
    with pytest.raises(RemoteError):
        fresh_worktree_dir(str(root / "dep" / "ch1"))
    assert sorted(os.listdir(home)) == ["notes.txt", "photos"]


def test_a_symlinked_store_is_a_clear_refusal_not_a_crash(tmp_path):
    root = tmp_path / "r"
    cache = root / "dep" / "ch1"
    claim_cache(str(cache), str(root))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "f").write_bytes(b"x" * 100)
    os.symlink(elsewhere, cache / "store")
    with pytest.raises(RemoteError, match="store.*symbolic link"):
        fresh_worktree_dir(str(cache), max_store_bytes=10)
    assert (elsewhere / "f").exists()


def test_the_helper_refuses_a_users_folder_before_wiping_it(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    mine = tmp_path / "docs"
    (mine / "dep" / "ch5").mkdir(parents=True)
    (mine / "dep" / "ch5" / "thesis.txt").write_text("keep")
    for k, v in (("mnembook", "b1"), ("mnemchannel", "5"), ("mnemcache", str(mine))):
        subprocess.run(["git", "-C", str(repo), "config", f"remote.origin.{k}", v], check=True)
    monkeypatch.chdir(repo)
    helper = _load("git_remote_mnem_wk9d", os.path.join(_ROOT, "ops", "git-remote-mnem"))

    class Signer:
        ss58_address = "5Fake"
    monkeypatch.setattr(helper, "bind_operator", lambda *a, **k: Signer())
    with pytest.raises(SystemExit, match="refusing to empty"):
        helper._kilai_port("origin", "dep/ch5")
    assert (mine / "dep" / "ch5" / "thesis.txt").read_text() == "keep"


def test_a_cache_path_that_escapes_its_root_is_refused(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "keep.txt").write_text("x")
    with pytest.raises(RemoteError, match="not under its root"):
        claim_cache(str(root / ".." / "victim"), str(root))              # a `..` deployment name
    assert (victim / "keep.txt").exists() and not (victim / CACHE_MARKER).exists()
