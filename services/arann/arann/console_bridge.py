"""The console half of `arann upgrade` (S6 U4): mnem cloud's `ops/selfhost/deploy.py upgrade`, run from a checkout of
the console commit the release pins.

The console's installed.json entries (written by `deploy.py apply --installed …`) name where its code lives
(`repo_dir`: the person's mnem-cloud checkout) and the settings `apply` saved (`settings`: flags only, never a secret).
To move the console to commit C, arann fetches that checkout, makes a detached worktree of C under
`<data>/upgrade/console-<C12>/`, and runs its `deploy.py upgrade --from-settings … --yes`, which deploys each service with
no traffic, checks it, then moves the traffic, and records the result in this deployment's installed.json. Going back is
the same call at the earlier commit: its versions exist, so only the traffic moves.

A DOWNLOADED release carries the console itself (`services/_cloudkit/`, `arann.cloudkit`), so a person without a
mnem-cloud checkout can move it: when the kit is there it is used, its every file checked against KIT.json first, and
no checkout is read. A release without one takes the checkout route above.

THE ARCHIVIST'S OWN HALF. `deploy.py` builds the cloud hand, the session and the relay from this repository's services too
(`installed.ARCHIVIST_BUILT`), taken from the `--archivist-dir` in the saved settings. In a downloaded copy that names one
version's folder, the one the console was first deployed from. So the folder of the version being moved to is passed, or,
when putting back, of the version they ran. Before that, those services are compared with the release's own list of files
(`check_copied`).

WHAT MOVES. Those three when the mnem-cloud commit OR the Archivist changed; the console itself and its sign-in, which hold
none of the Archivist's code, when the commit did. A `deploy.py` that takes `--part` is run once for each part that is behind,
and records each as it lands, so a run after an interruption moves only what is left.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Callable, Optional

from . import cloudkit, installed as ins, zipinstall
from .manifest import REPO_ROOT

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


def settings_of(entries: dict) -> str:
    """Where the console's saved settings are (all the kit route needs from installed.json)."""
    for e in entries.values():
        s = (e.get("detail") or {}).get("settings")
        if s:
            return s
    raise ConsoleError("the console's installed.json entries do not say where its settings are, so it cannot be moved; "
                       "deploy it once more with `deploy.py apply --installed <data>/installed.json --release "
                       "<version>`, then upgrade")


def checked_kit(repo: Path, commit: str) -> Optional[Path]:
    """This release's console kit, checked file by file and built from `commit`; None when the release has none."""
    kit = cloudkit.find(repo)
    if kit is None:
        return None
    try:
        cloudkit.verify(kit, commit=commit)
    except cloudkit.KitError as e:
        raise ConsoleError(str(e)) from None
    return kit


def kit_for(repo: Path, commit: str, *, putting_back: bool = False, first: Optional[Path] = None) -> Optional[Path]:
    """The kit to move the console to `commit` with. Putting back after a failed step asks for the EARLIER commit,
    which this release's kit is not: that is the kit of the version the services ran (`first`), or the one kept for rollback, else the
    checkout route (None)."""
    if not putting_back:
        return checked_kit(repo, commit)
    for root in (first, repo, zipinstall.previous_root(repo)):
        try:
            kit = checked_kit(root, commit) if root is not None else None
        except ConsoleError:
            continue
        if kit is not None:
            return kit
    return None


#: what mnem cloud's ops/selfhost/deploy.py copies from `--archivist-dir` (its assemble_session, assemble_toolbox and
#: assemble_relay, and the mnem-core wheel each installs)
COPIED = tuple(f"services/{s}" for s in ("_wheels", "physical", "bootstrap", "content", "mnembook", "index", "intake",
                                         "custodian-toolbox"))


def check_copied(root: Path, *, refuse: bool = True, say: Callable[[str], None] = print) -> None:
    """Refuse when the services `deploy.py` copies to Google Cloud from the Archivist at `root` are not as its release has
    them: an edited file, a missing one, or one that was added (a stray secret, say), or when the release came with a list of
    its files and that list is gone. Says so when it never had one. `refuse` False (putting back, or after a rollback, which
    must still work): only say it."""
    odd = zipinstall.differs(root, COPIED)
    if odd is None:
        say(f"  note: {root} has no list of its files, so what goes to Google Cloud was not compared with the release")
        return
    if odd == [zipinstall.FILES]:
        what = (f"the list of this release's files ({root / zipinstall.FILES}) is missing or damaged, so what goes to Google "
                f"Cloud cannot be compared with the release")
        if refuse:
            raise ConsoleError(f"{what}, and nothing was sent. Unzip the same release somewhere else, copy its "
                               f"{zipinstall.FILES} back here, then try again")
        say(f"  note: {what}; going on all the same, to be back on the earlier version")
        return
    what = f"files that go to Google Cloud are not as the release has them ({zipinstall.first_few(odd)}, in {root})"
    if odd and refuse:
        raise ConsoleError(f"{what}, so nothing was sent. Put them back as they were, and take out what was added, then try "
                           f"again")
    if odd:
        say(f"  note: {what}; going on all the same, to be back on the earlier version")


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


def behind(entries: dict, want: str, here: Optional[dict]) -> dict:
    """The console services not yet built from mnem-cloud `want` and, for those that hold its code, this Archivist."""
    return {n: e for n, e in entries.items() if e.get("commit") != want or (
        here is not None and ins.other_archivist(n, e, here.get("version"), here.get("commit")))}


def _parts(entries: dict) -> list:
    """`entries` by the part of deploy.py that places them, in the order it does: [(part, {name: entry})]."""
    of = {"selfhost-relay": "relay", "selfhost-keeper": "keeper", "auth": "console", "console": "console"}
    rows = [(p, {n: e for n, e in entries.items() if of.get(n, "archive") == p}) for p in ("relay", "archive", "keeper", "console")]
    return [(p, es) for p, es in rows if es]


def _takes_parts(deploy: Path) -> bool:
    try:
        return '"--part"' in deploy.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return False


def _ran_from(entries: dict, repo_root: Path) -> Optional[Path]:
    """The folder of the Archivist these services were built from, when a version of it is still here."""
    had = {e.get("version") for n, e in entries.items() if n in ins.ARCHIVIST_BUILT} or \
        {e.get("version") for e in entries.values()}
    return zipinstall.version_root(had.pop(), repo_root) if len(had) == 1 else None


def preflight(entries: dict, want: Optional[str], repo_root: Path = REPO_ROOT, here: Optional[dict] = None) -> None:
    """Everything the console step needs, checked BEFORE any service moves: where its checkout and settings are,
    the commit is there (fetched if not), and the console at that commit can be upgraded by arann."""
    if not want or not behind(entries, want, here):
        return
    if checked_kit(repo_root, want) is not None:
        settings = Path(settings_of(entries)).expanduser()
        if not settings.is_file():
            raise ConsoleError(f"the console's saved settings are not at {settings}, so it cannot be moved")
        check_copied(repo_root, refuse=zipinstall.rolled_back_from(repo_root) is None,
                     say=lambda _s: None)                      # said once, when it is used
        return
    if zipinstall.is_zip(repo_root):
        check_copied(repo_root, refuse=zipinstall.rolled_back_from(repo_root) is None, say=lambda _s: None)
    w = where_from(entries)
    repo = Path(w["repo_dir"]).expanduser()
    if not (repo / ".git").exists():
        raise ConsoleError(f"this release carries no console kit, and {repo} is not a mnem-cloud checkout, so arann has "
                           f"no code to move the console with")
    if not re.fullmatch(r"[0-9a-f]{40}", want):
        raise ConsoleError(f"the release pins no valid console commit ({want!r})")
    if _git(repo, "cat-file", "-e", f"{want}^{{commit}}").returncode != 0:
        _git(repo, "fetch", "--quiet", "origin")
        if _git(repo, "cat-file", "-e", f"{want}^{{commit}}").returncode != 0:
            raise ConsoleError(f"the console commit {want[:12]} is not in {repo} even after a fetch")
    if not can_upgrade(repo, want):
        raise ConsoleError(f"mnem cloud at {want[:12]} has no `deploy.py upgrade`, so arann cannot move the console "
                           "there; move it by hand with deploy.py apply (nothing was moved)")


def _run_kit(argv: list, cwd: str) -> int:
    """The kit's own Python, never a compiled copy left beside it: those are not in KIT.json, so nothing checked them. An
    empty folder stands in for every `__pycache__`, for this process and whatever Python it starts."""
    with tempfile.TemporaryDirectory(prefix="arann-kit-") as empty:
        env = {**os.environ, "PYTHONPYCACHEPREFIX": empty, "PYTHONDONTWRITEBYTECODE": "1"}
        return subprocess.run(argv, cwd=cwd, env=env).returncode


def console_upgrader(m, here: dict, *, call: Optional[Call] = None, checkout: Callable = worktree_at,
                     repo_root: Path = REPO_ROOT, say: Callable[[str], None] = print):
    """(entries, pin) -> the console services moved. `pin` names the console commit to move to. `go.preflight(entries,
    pin)` checks it can, before anything moves."""
    cwd = Path(m.data) / "upgrade"
    run = call or (lambda argv: subprocess.run(argv, cwd=str(cwd)).returncode)
    run_kit = call or (lambda argv: _run_kit(argv, str(cwd)))

    def go(entries: dict, pin: dict, force: bool = False) -> list:
        """`force`: run for all of `entries` even when they already name `want` (putting back: they hold the OLD record)."""
        want = (((pin or {}).get("sources") or {}).get("console") or {}).get("commit")
        todo = (entries if force else behind(entries, want, here)) if want else {}
        if not todo:
            return []
        root = (_ran_from(todo, repo_root) if force else None)
        kit = kit_for(repo_root, want, putting_back=force, first=root)     # checked again: this is when it is used
        if kit is not None:
            settings, wt, python = settings_of(entries), kit, sys.executable
        else:
            w, python = where_from(entries), "python3"
            settings = w["settings"]
            wt = checkout(Path(w["repo_dir"]).expanduser(), want, Path(m.data) / "upgrade" / f"console-{want[:12]}")
        root = root or (kit.parents[1] if kit is not None else repo_root)
        me = zipinstall.identity(root) or here                 # the Archivist that is sent, and so the one recorded
        deploy = wt / "ops" / "selfhost" / "deploy.py"
        argv = [python, str(deploy), "upgrade", "--from-settings", settings,
                "--yes", "--installed", str(Path(m.data) / "installed.json"), "--release", me["version"]]
        if kit is not None or any(n in ins.ARCHIVIST_BUILT for n in entries):
            argv += ["--archivist-dir", str(root)]            # after the saved settings' own, so it is the one used
        if kit is not None or zipinstall.is_zip(root):
            check_copied(root, refuse=not force and zipinstall.rolled_back_from(repo_root) is None, say=say)
        cwd.mkdir(parents=True, exist_ok=True)
        by_part = _takes_parts(deploy)
        done: dict = {}
        for part, es in _parts(todo) if by_part else [("", entries)]:
            if (run_kit if kit is not None else run)([*argv, *(["--part", part] if part else [])]) != 0:
                raise ConsoleError(f"the console's upgrade to {want[:12]} failed{f' at its {part} part' if part else ''} "
                                   f"(deploy.py put back what it had moved)" + ("" if force else _put_back(done)))
            done.update(es)
            if me.get("commit"):
                try:
                    ins.note_archivist(m.data, es, me["commit"])
                except (OSError, ins.InstalledError) as e:     # it is deployed; its release was recorded by deploy.py
                    say(f"  note: could not note which Archivist {', '.join(sorted(es))} came from ({e})")
        return sorted(done)

    def _put_back(done: dict) -> str:
        """The parts that landed before the one that failed go back too, so a failed step leaves nothing moved."""
        said = []
        for old in sorted({e.get("commit") or "" for e in done.values()}):
            was = {n: e for n, e in done.items() if (e.get("commit") or "") == old}
            try:
                if not old:
                    raise ConsoleError("no earlier commit was recorded")
                go(was, {"sources": {"console": {"commit": old}}}, force=True)
                said.append(f"{', '.join(sorted(was))} put back")
            except Exception as e:  # noqa: BLE001 — the rest is still tried
                said.append(f"{', '.join(sorted(was))} COULD NOT BE PUT BACK ({e})")
        return "".join(f"; {x}" for x in said)
    go.preflight = lambda entries, pin: preflight(
        entries, (((pin or {}).get("sources") or {}).get("console") or {}).get("commit"), repo_root, here)
    return go
