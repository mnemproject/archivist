"""The console half of `arann upgrade` (S6 U4): mnem cloud's `ops/selfhost/deploy.py upgrade`, run from a checkout of
the console commit the release pins.

The console's installed.json entries (written by `deploy.py apply --installed …`) name where its code lives
(`repo_dir`: the person's mnem-cloud checkout) and the settings `apply` saved (`settings`: flags only, never a secret).
To move the console to commit C, arann fetches that checkout, makes a detached worktree of C under
`<data>/upgrade/console-<C12>/`, and runs its `deploy.py upgrade --from-settings … --yes`, which deploys each service with
no traffic, checks it, then moves the traffic, and records the result in this deployment's installed.json. Going back is
the same call at the earlier commit: its versions exist, so only the traffic moves.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Callable, Optional

Call = Callable[[list], int]


class ConsoleError(RuntimeError):
    pass


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                          env={**__import__("os").environ, "GIT_TERMINAL_PROMPT": "0"})


def where_from(entries: dict) -> dict:
    for e in entries.values():
        d = e.get("detail") or {}
        if d.get("repo_dir") and d.get("settings"):
            return {"repo_dir": d["repo_dir"], "settings": d["settings"]}
    raise ConsoleError("the console's installed.json entries do not say where its checkout and settings are; deploy it "
                       "once more with `deploy.py apply --installed <data>/installed.json --release <version>`, then "
                       "upgrade")


def worktree_at(repo: Path, commit: str, dest: Path) -> Path:
    if not re.fullmatch(r"[0-9a-f]{40}", commit or ""):
        raise ConsoleError(f"the release pins no valid console commit ({commit!r})")
    if dest.exists():
        head = _git(dest, "rev-parse", "HEAD").stdout.strip()
        if head == commit and not _git(dest, "status", "--porcelain").stdout.strip():
            return dest
        raise ConsoleError(f"{dest} exists and is not a clean checkout of {commit[:12]}; remove it and try again")
    if _git(repo, "cat-file", "-e", f"{commit}^{{commit}}").returncode != 0:
        _git(repo, "fetch", "--quiet", "origin")
        if _git(repo, "cat-file", "-e", f"{commit}^{{commit}}").returncode != 0:
            raise ConsoleError(f"the console commit {commit[:12]} is not in {repo} even after a fetch")
    dest.parent.mkdir(parents=True, exist_ok=True)
    p = _git(repo, "worktree", "add", "--detach", str(dest), commit)
    if p.returncode != 0:
        raise ConsoleError(f"could not check out the console at {commit[:12]}: {p.stderr.strip()[-300:]}")
    return dest


def can_upgrade(repo: Path, commit: str) -> bool:
    """Does mnem cloud at `commit` have `deploy.py upgrade` (U4)? A console from before it cannot be moved by arann."""
    p = _git(repo, "show", f"{commit}:ops/selfhost/deploy.py")
    return p.returncode == 0 and "def upgrade(" in p.stdout


def preflight(entries: dict, want: Optional[str]) -> None:
    """Everything the console step needs, checked BEFORE any service moves: where its checkout and settings are,
    the commit is there (fetched if not), and the console at that commit can be upgraded by arann."""
    if not want:
        return
    if all(e.get("commit") == want for e in entries.values()):
        return
    w = where_from(entries)
    repo = Path(w["repo_dir"]).expanduser()
    if not re.fullmatch(r"[0-9a-f]{40}", want):
        raise ConsoleError(f"the release pins no valid console commit ({want!r})")
    if _git(repo, "cat-file", "-e", f"{want}^{{commit}}").returncode != 0:
        _git(repo, "fetch", "--quiet", "origin")
        if _git(repo, "cat-file", "-e", f"{want}^{{commit}}").returncode != 0:
            raise ConsoleError(f"the console commit {want[:12]} is not in {repo} even after a fetch")
    if not can_upgrade(repo, want):
        raise ConsoleError(f"mnem cloud at {want[:12]} has no `deploy.py upgrade`, so arann cannot move the console "
                           "there; move it by hand with deploy.py apply (nothing was moved)")


def console_upgrader(m, here: dict, *, call: Optional[Call] = None, checkout: Callable = worktree_at):
    """(entries, pin) -> the console services moved. `pin` names the console commit to move to. `go.preflight(entries,
    pin)` checks it can, before anything moves."""
    cwd = Path(m.data) / "upgrade"
    run = call or (lambda argv: subprocess.run(argv, cwd=str(cwd)).returncode)

    def go(entries: dict, pin: dict, force: bool = False) -> list:
        """`force`: run even when the entries already name `want` (putting back: they hold the OLD record)."""
        want = (((pin or {}).get("sources") or {}).get("console") or {}).get("commit")
        if not want or (not force and all(e.get("commit") == want for e in entries.values())):
            return []
        w = where_from(entries)
        wt = checkout(Path(w["repo_dir"]).expanduser(), want, Path(m.data) / "upgrade" / f"console-{want[:12]}")
        argv = ["python3", str(wt / "ops" / "selfhost" / "deploy.py"), "upgrade", "--from-settings", w["settings"],
                "--yes", "--installed", str(Path(m.data) / "installed.json"), "--release", here["version"]]
        cwd.mkdir(parents=True, exist_ok=True)
        if run(argv) != 0:
            raise ConsoleError(f"the console's upgrade to {want[:12]} failed (deploy.py put back what it had moved)")
        return sorted(entries)
    go.preflight = lambda entries, pin: preflight(
        entries, (((pin or {}).get("sources") or {}).get("console") or {}).get("commit"))
    return go
