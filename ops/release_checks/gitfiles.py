"""Read the files of a COMMIT (not the working tree), so a check judges exactly what is being released.

`ops/ship.py list` is the intended source of the ship list; it is not on main yet (#1442), so the checks that
need a file list use `git ls-tree` over the commit and say so in their evidence. Swap `list_files` for the ship
list when it lands."""
import subprocess

MAX_BYTES = 1_000_000


class GitError(Exception):
    pass


def _git(root, *args):
    try:
        p = subprocess.run(["git", "-C", root] + list(args), capture_output=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as e:
        raise GitError("git could not run (%s)" % type(e).__name__)
    if p.returncode != 0:
        raise GitError("git %s failed" % args[0])
    return p.stdout


def list_files(root, commit, *prefixes):
    """Tracked regular-file paths at `commit`, under any of `prefixes` (all when none given)."""
    out = _git(root, "ls-tree", "-r", "-z", "--name-only", commit, *(["--"] + list(prefixes) if prefixes else []))
    return sorted(p for p in out.decode("utf-8", "replace").split("\0") if p)


def read_text(root, commit, path):
    """The file's text at `commit`, or None when it is binary or larger than MAX_BYTES."""
    data = _git(root, "show", "%s:%s" % (commit, path))
    if len(data) > MAX_BYTES or b"\0" in data:
        return None
    return data.decode("utf-8", "replace")
