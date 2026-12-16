"""ops/kilai.py `collect_dir_items` — the one-cascade `import-dir` verb's file gatherer. Pins the
`is_file()`/`not is_symlink()` filter (a submodule gitlink is listed by `git ls-files` but is a
DIRECTORY on disk; a symlink is not bytes to seal) and the non-git filesystem-walk fallback. These
are exactly the entries that crashed the seal / corrupted the tree on the mnemchain-testnet run.
"""
import importlib.util
import os
import subprocess

import pytest

_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
_spec = importlib.util.spec_from_file_location("kilai_cli", os.path.join(_REPO, "ops", "kilai.py"))
kc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(kc)


def test_collect_walks_a_plain_directory(tmp_path):
    (tmp_path / "sub").mkdir()
    (tmp_path / "a.txt").write_bytes(b"alpha")
    (tmp_path / "sub" / "b.txt").write_bytes(b"beta")
    items = kc.collect_dir_items(str(tmp_path))
    got = {it["path"]: it["data"] for it in items}
    assert got == {"a.txt": b"alpha", os.path.join("sub", "b.txt"): b"beta"}


def test_collect_skips_symlinks(tmp_path):
    (tmp_path / "real.txt").write_bytes(b"real")
    os.symlink(tmp_path / "real.txt", tmp_path / "link.txt")     # a symlink → not a leaf to seal
    paths = {it["path"] for it in kc.collect_dir_items(str(tmp_path))}
    assert paths == {"real.txt"}


def test_collect_uses_git_ls_files_and_skips_gitlinks(tmp_path):
    """A git repo: `git ls-files` drives the list, and a submodule gitlink (listed but a directory on
    disk) is filtered by `is_file()`. .gitignored files are absent (that's the point of ls-files)."""
    def git(*args):
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True,
                       capture_output=True, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    git("init", "-q")
    git("config", "user.email", "t@t")
    git("config", "user.name", "t")
    (tmp_path / "tracked.txt").write_bytes(b"tracked")
    (tmp_path / "ignored.txt").write_bytes(b"ignored")
    (tmp_path / ".gitignore").write_text("ignored.txt\n")
    # a fake gitlink: an entry recorded at mode 160000 whose on-disk path is a DIRECTORY
    (tmp_path / "submod").mkdir()
    (tmp_path / "submod" / "inner").write_bytes(b"inner")
    subprocess.run(["git", "-C", str(tmp_path), "add", "tracked.txt", ".gitignore"],
                   check=True, capture_output=True)
    # stage a gitlink entry directly in the index (avoids needing a real submodule): mode 160000 at
    # `submod`, whose on-disk path is a DIRECTORY. git ls-files lists it; is_file() must skip it.
    subprocess.run(["git", "-C", str(tmp_path), "update-index", "--add", "--cacheinfo",
                    "160000,1234567890123456789012345678901234567890,submod"],
                   check=True, capture_output=True)
    paths = {it["path"] for it in kc.collect_dir_items(str(tmp_path))}
    assert "tracked.txt" in paths
    assert "ignored.txt" not in paths          # git ls-files honours .gitignore
    assert "submod" not in paths               # the gitlink is a directory on disk → filtered


def test_collect_rejects_a_non_directory(tmp_path):
    f = tmp_path / "afile"
    f.write_bytes(b"x")
    with pytest.raises(SystemExit):
        kc.collect_dir_items(str(f))
