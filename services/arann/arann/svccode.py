"""Per-service code: one local service runs another release than the checkout (auto-update plan S5).

Every local Archivist service runs from this checkout by default. To move ONE service to release N (or back), arann
gives it its own code tree and a pin naming it:

    $ARANN_HOME/_arann/code/<commit>/          the release's tree (`git archive` of that commit), read-only by use
    <data>/code/<service>.json                 {version, commit, root}: the pin `arann launch` reads at every start

With a pin, `arann launch` puts that tree's service folders first on PYTHONPATH (before the venv's editable installs,
which point at the checkout) and runs a command that names this checkout from the tree instead, and the start record
(BUILD.json) names the pin's version and commit. With no pin, nothing changes. `arann up` records the pin's version in
installed.json, so what installed.json says is what the launcher started.

The venv is shared, so a per-service move is refused when the release needs another mnem-core than the venv runs, or
changes any dependency: those go through Update all (the whole checkout, `ops/update.py`, then a converge that
reinstalls mnem-core from services/_wheels by hash).

It holds paths, versions and commits only.
"""
from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path
from typing import Mapping, Optional

from .manifest import REPO_ROOT, Manifest

_COMMIT = re.compile(r"[0-9a-f]{40}")
MARK = ".arann-code-complete"
#: what a release changes that a shared venv cannot follow per service
DEPENDENCY_PATHS = ("services/*/pyproject.toml", "services/_wheels", "ops/setup.sh", "ops/venv-deps.sh")


class CodeError(RuntimeError):
    pass


def code_root(m: Manifest, commit: str) -> Path:
    return Path(m.tools_dir).parent / "code" / commit


def pin_file(data: Path, service: str) -> Path:
    return Path(data) / "code" / f"{service}.json"


def read_pin(data: Path, service: str) -> Optional[dict]:
    try:
        body = json.loads(pin_file(data, service).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(body, dict) or not _COMMIT.fullmatch(str(body.get("commit", ""))) \
            or not isinstance(body.get("root"), str) or not isinstance(body.get("version"), str):
        return None
    return body


def set_pin(data: Path, service: str, *, version: str, commit: str, root: Path) -> dict:
    if not _COMMIT.fullmatch(commit or ""):
        raise CodeError(f"{commit!r} is not a full commit id")
    body = {"version": version, "commit": commit, "root": str(root)}
    p = pin_file(data, service)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(body, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, p)
    return body


def clear_pin(data: Path, service: str) -> None:
    pin_file(data, service).unlink(missing_ok=True)


def active_pin(data: Path, service: str) -> Optional[dict]:
    """The pin, only while its tree is complete on disk (a pin whose tree is gone runs the checkout, and says so in
    the start record)."""
    p = read_pin(data, service)
    root = Path(p["root"]) if p else None
    # a tree arann made for THIS commit (<…>/code/<commit>), complete: a pin naming any other folder is not followed
    if p and root.name == p["commit"] and root.parent.name == "code" and (root / MARK).is_file():
        return p
    return None


def _git(repo: Path, *args: str, binary: bool = False):
    p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=not binary)
    if p.returncode != 0:
        err = p.stderr if isinstance(p.stderr, str) else p.stderr.decode(errors="replace")
        raise CodeError(f"git {' '.join(args[:2])} failed: {err.strip()[:300]}")
    return p.stdout


def resolve(repo: Path, ref: str) -> str:
    return _git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}").strip()


def materialize(m: Manifest, commit: str, repo: Path = REPO_ROOT) -> Path:
    """The release's tree at `code_root(m, commit)`, made once from this checkout's git objects (never its working
    tree) and marked complete only when fully written. A tree already there is reused."""
    if not _COMMIT.fullmatch(commit or ""):
        raise CodeError(f"{commit!r} is not a full commit id")
    root = code_root(m, commit)
    if (root / MARK).is_file():
        return root
    data = _git(repo, "archive", "--format=tar", commit, binary=True)
    root.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=f".{commit[:12]}-", dir=root.parent))
    try:
        with tarfile.open(fileobj=io.BytesIO(data)) as tf:
            tf.extractall(tmp, filter="data")
        (tmp / MARK).write_text(commit + "\n")
        if root.exists():                         # a partial tree from an interrupted run: replaced whole
            shutil.rmtree(root)
        os.replace(tmp, root)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    return root


def pythonpath(root: Path) -> list[str]:
    """The tree's service folders, as the test recipe puts them first: every services/<name> that holds a package."""
    out = []
    services = Path(root) / "services"
    for d in sorted(services.iterdir()) if services.is_dir() else []:
        if d.is_dir() and not d.name.startswith(("_", ".")) and any(
                (c / "__init__.py").is_file() for c in d.iterdir() if c.is_dir()):
            out.append(str(d))
    return out


def launch_env(env: Mapping[str, str], argv: list, pin: Mapping, repo: Path = REPO_ROOT) -> tuple[dict, list]:
    """(env, argv) for a service started from `pin`'s tree: its service folders first on PYTHONPATH, and any argument
    naming a file in this checkout pointed at the same file in the tree."""
    root = str(pin["root"])
    env = dict(env)
    env["PYTHONPATH"] = os.pathsep.join(pythonpath(Path(root)) + ([env["PYTHONPATH"]] if env.get("PYTHONPATH") else []))
    here = str(repo).rstrip("/") + "/"
    out = list(argv[:1])            # the interpreter (`{python}`: the venv, which may sit inside the checkout) stays
    for a in argv[1:]:
        rel = a[len(here):] if isinstance(a, str) and a.startswith(here) else None
        # only a FILE of the release (a script such as ops/watch-channels.py): never anything in a venv, which no
        # release tree carries, and never a path the tree does not hold
        if rel and "/.venv/" not in f"/{rel}" and (Path(root) / rel).is_file():
            out.append(f"{root}/{rel}")
        else:
            out.append(a)
    return env, out


def changes_dependencies(repo: Path, from_commit: str, to_commit: str) -> list[str]:
    """The dependency files that differ between the two commits (empty: a per-service move is possible)."""
    out = _git(repo, "diff", "--name-only", from_commit, to_commit, "--", *DEPENDENCY_PATHS)
    return [ln for ln in out.splitlines() if ln.strip()]


def core_at(repo: Path, commit: str) -> dict:
    """The mnem-core a commit pins (services/_wheels/mnem-core.txt at that commit): {version, sha256} or {}."""
    try:
        text = _git(repo, "show", f"{commit}:services/_wheels/mnem-core.txt")
    except CodeError:
        return {}
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("mnem-core==") and "--hash=sha256:" in line:
            return {"version": line.split("==", 1)[1].split()[0], "sha256": line.split("--hash=sha256:", 1)[1].split()[0]}
    return {}


def venv_core() -> Optional[str]:
    """The mnem-core the venv the services run in has installed (it is THIS process's venv: `{python}`)."""
    try:
        from importlib.metadata import version
        return version("mnem-core")
    except Exception:  # noqa: BLE001
        return None
