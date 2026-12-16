"""Shared safety for the hand-mutation harnesses (mutants_p6a/p6b/p6c.py): a harness edits source files in place, so

  * it refuses to start unless `git diff --quiet` says `arann/` is clean (so what it restores IS the committed source), and
  * every file it is about to mutate is remembered first and put back on any exit: a normal one, an exception, SIGINT or SIGTERM.
"""
import atexit
import signal
import subprocess
import sys
from pathlib import Path

_saved: dict = {}


def require_clean(root: Path) -> None:
    r = subprocess.run(["git", "diff", "--quiet", "--", "arann"], cwd=root)
    if r.returncode != 0:
        raise SystemExit("REFUSED: arann/ has uncommitted changes; commit or stash them first (a harness restores files "
                         "to what is on disk when it starts, and must never bake a mutant into a working tree)")


def restore_all() -> None:
    for f, text in list(_saved.items()):
        try:
            f.write_text(text)
        except OSError:
            pass
    _saved.clear()


def remember(f: Path) -> None:
    _saved.setdefault(f, f.read_text())


def install() -> None:
    atexit.register(restore_all)
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, lambda n, fr: (restore_all(), sys.exit(130)))
