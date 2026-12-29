"""An Archivist installed from the downloaded release zip: which version this copy is, moving it to a newer signed
release, and going back. The code half of `arann upgrade` for a copy with no git (a clone's is `ops/update.py`).

THE LAYOUT. Every version is a folder of its own, beside the one the person unzipped, and stays where it was set up
(its virtual environments hold absolute paths):

    <where they unzipped it>/
        archivist-0.9.0/  archivist-0.10.0/          whole versions, each with its own environments
        .archivist-install/
            current -> ../archivist-0.10.0           the version in use. Replacing this link IS the switch
            state.json                               the versions made here, and which one each came from
            files/<version>.json                     each file's sha256 as it was unpacked (a copy unzipped by hand has
                                                     the list inside the release instead: FILES.json)
            pins/<version>.json                      the signed suite pin each was checked against
            migrations.json                          the migrations that ran (shared, so none runs twice)

`.archivist-install` appears at the first update. An older version's `arann` hands every command to the current one
(`hand_over`), so a service unit or a timer made before an update follows it. That happens at most ONCE (`DISPATCHED`),
and only to a version whose Python is still there: otherwise the copy that was called does the work itself.

WHAT IS TRUSTED. For the Archivist's own code, only the signed suite pin, checked against the keys THIS version pins
(ops/release-pins.json). It must name this product, the line this copy follows, and the zip's size and sha256
(`download`). The feed only says where to look. Nothing is opened before its size and sha256 match, and the zip must then
hold exactly one folder, `archivist-<version>/`, whose RELEASE.json names the pin's product, version and commit.
NOT COVERED by that signature: the third-party Python packages. The new version's ops/setup.sh installs them from PyPI
(or the index pip is set up to use), as it does in a git clone: PyPI and pip's own checks are trusted for those. Only
mnem-core comes with the release and is pinned by its hash (services/_wheels).

WHOSE FOLDER IS IT. arann writes a marker (`MARK`) into every folder it makes, before anything else, and deletes a
folder only when that marker is inside and says the folder is still being made, looking again just before the delete. A
folder the person made, or a version that was finished, is never deleted, renamed or written into: the update stops
and says what is in the way. It also stops when a half-made folder holds a file that neither the release nor its setup
put there.

A NEW PROGRAM (the media server's binary) is not in the zip, and a downloaded copy cannot fetch one. The update goes ahead
and that service stays on the program it runs, which the plan and the result say. Only a release whose signed pin marks the
program `required` is refused, by `needs_program`, before any code moves.

THE ORDER, so that an interruption at any point leaves the current version working and the next try clean:
  1. read the feed, check the pin, refuse an older or equal version      nothing written
  2. take the lock, compare again (another update may have finished)     only the lock file
  3. download into memory, check size and sha256                         nothing written
  4. note the new version as "preparing", unpack it, move it into place  the current version is not touched
  5. its own ops/setup.sh, then it must start and say it is that version
  6. the release's migrations, by the rules of ops/migrations/README.md (the ONLY step that may touch the person's data)
  7. have the disk hold it all, note it as "ready", then replace the `current` link (one atomic rename)
A step that FAILS removes the half-made folder and its note, so the next try, or a copy unzipped by hand, starts clean.
One that is INTERRUPTED (Ctrl-C, the power) leaves them, and the next try removes that folder and starts again. The
version before is kept, and `rollback` puts the link back to it: one step, never two.

    python -m arann.zipinstall check | apply --yes [--to v0.10.0] [--pin SHA256] | rollback --yes
                              [--feed URL] [--json]
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Mapping, Optional

from . import installed as ins
from .manifest import REPO_ROOT

STATE = ".archivist-install"
SCHEMA = "mnem-zip-install/v1"
#: a release is about 15 MB today; nothing larger is read, whatever a pin says
MAX_ZIP = 256 * 1024 * 1024
MAX_UNPACKED = 1024 * 1024 * 1024
MAX_FILES = 50_000
SETUP_TIMEOUT = 3600
#: set for a child that must run the version it was started from (the self-test)
STAY = "ARANN_STAY_ON_THIS_VERSION"
#: set when an older version starts the one in use, so that one never starts another: at most one hop
DISPATCHED = "ARANN_HANDED_OVER"
#: written by arann into each version folder it makes, first thing; the proof it needs before it deletes one
MARK = ".arann-made-this.json"
MARK_SCHEMA = "mnem-zip-install-folder/v1"
#: the list of its own files a release carries (ops/release-zip.py): `{path: {size, sha256}}`, itself left out
FILES = "FILES.json"
#: what `file_list` gives for a list that should be there and cannot be read: itself a file that is not as it was
NO_LIST = {FILES: ""}
#: with `--exit-code`: the apply worked and found nothing to install, so the caller must not undo what it did not do
NOTHING_APPLIED = 3
#: what a new version's setup and self-test must not inherit: another tree's code, or a deployment's settings
_DROP = ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "PYTHONSTARTUP")
_DROP_PREFIX = ("MNEM_", "ARANN_")

UNCHANGED = "Nothing was changed"


class ZipInstallError(RuntimeError):
    """What happened, whether anything changed, and what to do next, in plain sentences."""


# ---- what this copy is --------------------------------------------------------------------------------------------

def identity(repo: Path = REPO_ROOT) -> Optional[dict]:
    """`{product, version, commit}` when this copy is a downloaded release, else None (a git checkout, or a release
    install that ops/mnem-update.py owns)."""
    repo = Path(repo).resolve()
    if repo.parent.parent.name == ".releases":
        return None
    return ins.version_tool().zip_release(repo)


def is_zip(repo: Path = REPO_ROOT) -> bool:
    return identity(repo) is not None


def arann_of(root: Path) -> Path:
    return Path(root) / "services" / "arann" / ".venv" / "bin" / "arann"


def can_start(root: Path) -> bool:
    """Its `arann` command and the Python that runs it are there. The Python is a link to the one it was made with, so
    it goes missing when that one is removed (Homebrew does this), while `arann` itself stays."""
    b = arann_of(root)
    return b.exists() and b.with_name("python").exists()


def cannot_start(root: Path, version: str) -> str:
    return (f"Version {version} is the one in use, but it cannot start: its Python, or its arann command, is not there any "
            f"more. Run ops/setup.sh in {root} to repair it, or go back to the version before (ops/update.py --rollback "
            f"--yes)")


# ---- the install's own state ----------------------------------------------------------------------------------------

def _write(p: Path, body) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(body, indent=2, sort_keys=True) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, p)


def _marker(folder: Path) -> Optional[dict]:
    """What arann wrote inside a folder it made, or None: not one of its folders."""
    try:
        if not stat.S_ISDIR(os.lstat(folder).st_mode):              # a link to a folder is not that folder
            return None
        fd = os.open(Path(folder) / MARK, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, encoding="utf-8") as fh:
            body = json.load(fh)
    except (OSError, ValueError):
        return None
    ok = isinstance(body, dict) and body.get("schema") == MARK_SCHEMA and isinstance(body.get("token"), str)
    return body if ok else None


def _half_made(folder: Path) -> bool:
    """arann made this folder and did not finish it: the only kind it may delete."""
    mk = _marker(folder)
    return bool(mk) and mk.get("finished") is False and Path(folder).name in (mk.get("folder"), f"staging-{mk['token']}")


def _in_the_way(folder: Path) -> ZipInstallError:
    return ZipInstallError(f"{folder} is already there and was not made by this update, so it was left alone. {UNCHANGED}. "
                           f"Move or rename it, then try again")


def _finish(folder: Path) -> None:
    """Say in arann's own marker that this version is finished: from here on nothing may delete the folder. A crash right
    after the switch leaves it unsaid, so it is said again wherever a version is found in use."""
    mk = _marker(folder)
    if mk and mk.get("finished") is not True:
        _write(Path(folder) / MARK, {**mk, "finished": True, "about": "arann made this folder for an update"})


def _remove_half_made(folder: Path, aside: Optional[Path] = None) -> None:
    """Delete a folder arann was still making, its marker last, so an interrupted delete can be finished later. The
    marker is looked for HERE, just before the delete, whatever was known earlier; without it nothing is touched. With
    `aside` (arann's own folder) it is moved there first, in one step: an interruption then leaves nothing where the
    next try puts the version."""
    if not os.path.lexists(folder):
        return
    if not _half_made(folder):
        raise _in_the_way(folder)
    if aside is not None:
        away = Path(aside) / f"staging-{_marker(folder)['token']}"
        os.rename(folder, away)
        folder = away
    for p in list(Path(folder).iterdir()):
        if p.name == MARK:
            continue
        if p.is_dir() and not p.is_symlink():
            shutil.rmtree(p)
        else:
            p.unlink()
    (Path(folder) / MARK).unlink()
    os.rmdir(folder)                                 # refuses when someone put a file in it meanwhile


# ---- a version's files, compared with the list it came with ----------------------------------------------------------

_MADE_DIRS = {"__pycache__", ".venv", ".pytest_cache", ".ruff_cache"}


def _made_here(rel: str) -> bool:
    """Neither the release's nor the person's: what Python, ops/setup.sh, Finder and this module leave in a version."""
    parts = rel.split("/")
    return (parts[-1] == ".DS_Store" or rel in (MARK, MARK + ".tmp")
            or any(p in _MADE_DIRS or p.endswith(".egg-info") for p in parts)
            or (len(parts) > 2 and parts[0] == "services" and parts[2] == "build"))


def _not_same(root: Path, want: Mapping) -> list:
    """The listed files that are missing from `root`, changed, or a link."""
    out = []
    for rel, sha in sorted(want.items()):
        p = Path(root) / rel
        try:
            same = not p.is_symlink() and hashlib.sha256(p.read_bytes()).hexdigest() == sha
        except (OSError, ValueError):                        # ValueError: a name no file can have
            same = False
        if not same:
            out.append(rel)
    return out


def _added(root: Path, want: Mapping, within: str = "") -> list:
    """The files and links under `root`/`within` that are not listed and were not `_made_here`."""
    out = []
    for d, dirs, files in os.walk(Path(root) / within):
        rel = lambda n: (Path(d) / n).relative_to(root).as_posix()                                  # noqa: B023, E731
        links = [n for n in dirs if (Path(d) / n).is_symlink()]
        dirs[:] = [n for n in dirs if n not in links and not _made_here(rel(n) + "/x")]
        out += [rel(n) for n in (*links, *files) if rel(n) not in want and rel(n) != FILES and not _made_here(rel(n))]
    return sorted(out)


def _json_list(p: Path) -> Optional[dict]:
    try:
        body = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return body if isinstance(body, dict) else None


def file_list(root: Path) -> Optional[dict]:
    """`{path: sha256}` of the files the copy at `root` came with: what arann noted as it unpacked it, else the list inside
    the release. None: there is no list (a release from before it had one, a git checkout), so nothing can be compared. A
    list that should be there (RELEASE.json names it) and is missing or damaged is `NO_LIST`."""
    root = Path(root).resolve()
    with contextlib.suppress(ZipInstallError, OSError):
        i = Install(root)
        body = i.read()
        v = i.member(body)
        noted = i.listed(v) if v and body["members"][v].get("token") and i.holds(body["members"][v]) else None
        if noted is not None:
            return noted
    if not os.path.lexists(root / FILES) and (_json_list(root / "RELEASE.json") or {}).get("files") != FILES:
        return None
    try:
        return {rel: str(e["sha256"]) for rel, e in _json_list(root / FILES)["files"].items()}
    except (AttributeError, KeyError, TypeError):
        return dict(NO_LIST)


def differs(root: Path, folders: Mapping | list | tuple) -> Optional[list]:
    """What in these folders of the copy at `root` is not as the release has it: changed, missing or added. None: this
    copy has no list to compare with."""
    want = file_list(root)
    if want is None:
        return None
    if want == NO_LIST:
        return [FILES]
    ours = {rel: sha for rel, sha in want.items() if any(rel.startswith(f"{f}/") for f in folders)}
    return sorted({*_not_same(root, ours), *(rel for f in folders for rel in _added(root, want, f))})


def first_few(names: list) -> str:
    return ", ".join(names[:3]) + (f" and {len(names) - 3} more" if len(names) > 3 else "")


class Install:
    """The versions beside `root` and which one is current. Reading never writes."""

    def __init__(self, root: Path = REPO_ROOT):
        self.root = Path(root).resolve()
        self.base = self.root.parent
        self.dir = self.base / STATE
        self.link = self.dir / "current"

    def _owners(self) -> set:
        """Whose files may steer this copy: the person running it, and whoever owns the copy itself."""
        return {os.geteuid(), os.stat(self.root).st_uid}

    def check_owner(self) -> None:
        """Refuse a `.archivist-install` someone else could have made (a zip unpacked in /tmp, say): it says which code
        runs."""
        try:
            st = os.lstat(self.dir)
        except FileNotFoundError:
            return
        if not stat.S_ISDIR(st.st_mode) or st.st_uid not in self._owners():
            raise ZipInstallError(f"{self.dir} is not a folder of yours, so it is not used: someone else on this computer "
                                  f"may have made it. {UNCHANGED}. Move the Archivist to a folder only you can write to")
        if st.st_mode & 0o022:
            raise ZipInstallError(f"Other people on this computer can write to {self.dir}, so it is not used. {UNCHANGED}. "
                                  f"If nobody else has changed it, run: chmod go-w {self.dir}")

    def _folder_ok(self, name: str) -> bool:
        try:
            st = os.lstat(self.base / name)
        except OSError:
            return False
        return stat.S_ISDIR(st.st_mode) and st.st_uid in self._owners()

    def holds(self, e: Mapping) -> bool:
        """The folder this entry describes is still there, and still the one it describes: one arann made carries the
        entry's token inside. A folder that was deleted, or put in its place by the person, is not it."""
        if not self._folder_ok(e["dir"]):
            return False
        return not e.get("token") or (_marker(self.base / e["dir"]) or {}).get("token") == e["token"]

    def read(self) -> Optional[dict]:
        """state.json, or None when no update ever ran here."""
        self.check_owner()
        try:
            body = json.loads((self.dir / "state.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            body = None
        ms = body.get("members") if isinstance(body, dict) and body.get("schema") == SCHEMA else None
        if not isinstance(ms, dict) or not all(
                isinstance(e, dict) and isinstance(e.get("dir"), str) and e["dir"] not in ("", ".", "..")
                and "/" not in e["dir"] for e in ms.values()):
            raise ZipInstallError(f"The record of installed versions ({self.dir / 'state.json'}) cannot be read. "
                                  f"{UNCHANGED}. Restore that file from a backup, or move {self.dir} aside and try again")
        return body

    def write(self, body: dict) -> None:
        _write(self.dir / "state.json", {**body, "schema": SCHEMA})

    def current(self, body: Optional[dict] = None) -> Optional[str]:
        """The version the `current` link names, when it is a ready one made here and its folder is still there."""
        body = self.read() if body is None else body
        if not body:
            return None
        try:
            name = Path(os.readlink(self.link)).name
        except OSError:
            return None
        for v, e in body["members"].items():
            if e["dir"] == name and e.get("state") == "ready" and self._folder_ok(name):
                return v
        return None

    def folder(self, body: dict, version: str) -> Path:
        return self.base / body["members"][version]["dir"]

    def member(self, body: Optional[dict]) -> Optional[str]:
        """The version whose folder `root` is, when it was made or adopted here. A folder the person put where one of
        ours was is their own copy, not this version."""
        for v, e in ((body or {}).get("members") or {}).items():
            if (self.base / e["dir"]).resolve() == self.root and (self.holds(e) or v == self.current(body)):
                return v
        return None

    def target(self) -> Optional[str]:
        try:
            return os.readlink(self.link)
        except OSError:
            return None

    def point(self, target: Optional[str]) -> None:
        """Put the link back to what `target()` said (None: there was no link)."""
        if self.target() == target:
            return
        if target is None:
            self.link.unlink(missing_ok=True)
            return
        self.switch(Path(target))

    def changed(self, version: str, folder: Path) -> list:
        """The release's own files in `folder` that are not as they were unpacked, and any migration step that was not
        in the release."""
        want = self.listed(version)
        return _changed(folder, want) if want is not None else ["(its list of files is missing)"]

    def listed(self, version: str) -> Optional[dict]:
        """`{path: sha256}` as it was noted when `version` was unpacked here, or None."""
        return _json_list(self.dir / "files" / f"{version}.json")

    def switch(self, folder: Path) -> None:
        """`current` becomes `folder`, atomically: a rename over the old link."""
        tmp = self.dir / "current.new"
        tmp.unlink(missing_ok=True)
        os.symlink(os.path.join("..", folder.name), tmp)
        os.replace(tmp, self.link)

    @contextlib.contextmanager
    def lock(self):
        import fcntl
        self.dir.mkdir(mode=0o700, exist_ok=True)
        self.check_owner()
        fd = os.open(self.dir / "lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise ZipInstallError(f"Another update of this Archivist is running. {UNCHANGED}. Wait for it to "
                                      f"finish, then look again") from None
            yield
        finally:
            os.close(fd)


def _changed(folder: Path, want: Mapping) -> list:
    return _not_same(folder, want) + [rel for rel in _added(folder, want, "ops/migrations")
                                      if not rel.rsplit("/", 1)[-1].startswith(".")]


def current_root(root: Path = REPO_ROOT) -> Path:
    """The folder of the version in use: `root` itself, unless it is an older version made here. Never raises."""
    root = Path(root).resolve()
    try:
        if not is_zip(root):
            return root
        ins_ = Install(root)
        body = ins_.read()
        cur = ins_.current(body) if ins_.member(body) else None
        return ins_.folder(body, cur).resolve() if cur else root
    except Exception:  # noqa: BLE001 — a question asked at every start: this copy still works
        return root


def current_arann(root: Path = REPO_ROOT) -> Optional[Path]:
    """The `arann` a timer or a converge must run in a zip install that has been updated: through the `current` link,
    so it follows every later update. None: this copy is all there is."""
    root = Path(root).resolve()
    try:
        ins_ = Install(root)
        body = ins_.read() if is_zip(root) else None
        if not body or not ins_.member(body) or not ins_.current(body):
            return None
        return arann_of(ins_.link) if can_start(ins_.link) else None
    except Exception:  # noqa: BLE001
        return None


def previous_root(root: Path = REPO_ROOT) -> Optional[Path]:
    """The folder of the version kept for rollback, or None. Never raises."""
    try:
        ins_ = Install(root)
        body = ins_.read() if is_zip(root) else None
        cur = ins_.current(body) if body else None
        prev = body["members"][cur].get("came_from") if cur else None
        return ins_.folder(body, prev) if prev in (body or {}).get("members", {}) else None
    except Exception:  # noqa: BLE001
        return None


def edited(root: Path = REPO_ROOT) -> Optional[list]:
    """The release files in this copy that are not as the release has them; None when that cannot be told (a copy unzipped
    by hand from a release with no list of its files). Never raises."""
    try:
        want = file_list(root)
        return None if want is None else _changed(Path(root).resolve(), want)
    except Exception:  # noqa: BLE001
        return None


def not_as_released(root: Path = REPO_ROOT) -> Optional[str]:
    """For someone who goes to the version at `root`: which of its files are not as its release has them (changed, missing, or
    added among its services), in one sentence, or None. Never raises."""
    try:
        odd = sorted({*(edited(root) or []), *(differs(root, ("services", "ops/migrations")) or [])})
        return (f"files of {_of(root)} are not as its release has them ({first_few(odd)}, in {root}); its services run on them "
                f"as they are") if odd else None
    except Exception:  # noqa: BLE001
        return None


def version_root(version: Optional[str], root: Path = REPO_ROOT) -> Optional[Path]:
    """The folder that holds `version` ready to run: `root` itself, or one beside it. None: not here. Never raises."""
    try:
        if not version:
            return None
        if (identity(root) or {}).get("version") == version:
            return Path(root)
        i = Install(root)
        body = i.read() if is_zip(root) else None
        e = ((body or {}).get("members") or {}).get(version)
        return i.folder(body, version) if e and e.get("state") == "ready" and i.holds(e) else None
    except Exception:  # noqa: BLE001
        return None


def _note(text: str) -> None:
    print(f"arann: {text}", file=sys.stderr, flush=True)


def _of(root: Path) -> str:
    return (identity(root) or {}).get("version", "unknown")


def _unfinished(root: Path) -> bool:
    """Is `root` a version whose update never finished? Never raises: it is only for a note."""
    try:
        i = Install(root)
        body = i.read() if is_zip(root) else None
        v = i.member(body)
        return v is not None and body["members"][v].get("state") != "ready"
    except Exception:  # noqa: BLE001
        return False


def _settle(root: Path) -> None:
    """The version in use finds its own marker unfinished (a crash right after the switch): say it is finished."""
    with contextlib.suppress(Exception):
        i = Install(root)
        body = i.read() if is_zip(root) else None
        v = i.current(body) if body else None
        if v and i.folder(body, v).resolve() == i.root and i.holds(body["members"][v]):
            _finish(i.root)


def hand_over(argv: list, *, root: Path = REPO_ROOT, env: Optional[Mapping[str, str]] = None,
              execv: Callable = os.execv, note: Callable[[str], None] = _note) -> None:
    """An older version's `arann` runs the current one instead (a service unit or a timer made before an update still
    names the older folder). Returns when this version is the current one, when it was itself handed the command (one
    hop, never two), or when the current one cannot start: this version then does the work, and says so."""
    e = os.environ if env is None else env
    root = Path(root).resolve()
    if e.get(STAY):
        return
    cur = current_root(root)
    if cur == root:
        os.environ.pop(DISPATCHED, None)             # arrived: what this process starts may be handed over once again
        _settle(root)
        if _unfinished(root):
            note(f"{root} is an update that was not finished. Run the update again from the version you had before")
        return
    if not can_start(cur):
        note(f"{cannot_start(cur, _of(cur))}. This is {_of(root)}, running instead")
        return
    if e.get(DISPATCHED):
        note(f"this command was already handed from one version to another, so it is not handed on again. This is "
             f"{_of(root)}, running it here. Run it from {cur}")
        return
    if _unfinished(root):
        note(f"{root} is an update that was not finished, so {_of(cur)} runs instead. Run the update again to finish it")
    b = arann_of(cur)
    kept = {k: os.environ.pop(k, None) for k in _DROP}         # another version's code: never this one's modules
    os.environ[DISPATCHED] = "1"
    try:
        execv(str(b), [str(b), *argv])
    except OSError as err:
        note(f"version {_of(cur)} is the one in use, but it did not start ({err.strerror or type(err).__name__}). This is "
             f"{_of(root)}, running instead. Run ops/setup.sh in {cur}")
    finally:                                                   # still here: it did not start
        os.environ.pop(DISPATCHED, None)
        os.environ.update({k: v for k, v in kept.items() if v is not None})


def rolled_back_from(root: Path = REPO_ROOT) -> Optional[str]:
    """The version the person went back from, while they are still where that put them. Never raises."""
    try:
        i = Install(root)
        body = i.read() if is_zip(root) else None
        return body.get("back_from") if body and body.get("back_on") and body["back_on"] == i.current(body) else None
    except Exception:  # noqa: BLE001
        return None


def saved_pin(version: str, commit: str, root: Path = REPO_ROOT, *, pins: Optional[list] = None) -> Optional[dict]:
    """The signed envelope this version was installed from, checked again now; None when there is none (the copy the
    person unzipped by hand) or it no longer checks."""
    f = Install(root).dir / "pins" / f"{version}.json"
    try:
        env = json.loads(f.read_text(encoding="utf-8"))
        ok, _why = ins.suite_pin().verify(env, pins, tag_version=version, tag_commit=commit)
    except Exception:  # noqa: BLE001
        return None
    return env if ok else None


# ---- the release: its signed description, then its bytes -------------------------------------------------------------

def download_of(pin: Mapping, version: str) -> tuple:
    """(`{name, size, sha256}` the SIGNED pin names for its zip, None), or (None, why it cannot be installed)."""
    d = pin.get("download")
    if not isinstance(d, Mapping):
        return None, (f"release {version}'s signed description does not name the download's sha256, so the download "
                      f"cannot be checked and is not installed")
    name = f"archivist-{version}.zip"
    size, sha = d.get("size"), d.get("sha256")
    if d.get("name") != name or not isinstance(size, int) or isinstance(size, bool) or size <= 0 \
            or not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha):
        return None, f"release {version}'s signed description of its download is not complete, so it is not installed"
    if size > MAX_ZIP:
        return None, f"release {version}'s download is {size >> 20} MB, more than the {MAX_ZIP >> 20} MB this accepts"
    return {"name": name, "size": size, "sha256": sha}, None


def download(url: str, want: Mapping, *, timeout: float = 60.0) -> bytes:
    """The zip at `url`, read no further than the signed size, and returned only when its size and sha256 are the
    signed ones."""
    from . import feed
    size, sha = want["size"], hashlib.sha256()
    buf = io.BytesIO()
    try:
        with feed.open_url(url, timeout=timeout) as r:
            while buf.tell() <= size:
                chunk = r.read(min(1 << 20, size + 1 - buf.tell()))
                if not chunk:
                    break
                buf.write(chunk)
                sha.update(chunk)
    except (OSError, feed.FeedError) as e:
        raise ZipInstallError(f"The release could not be downloaded ({e}). {UNCHANGED}. Check the internet connection "
                              f"and try again") from None
    if buf.tell() != size or sha.hexdigest() != want["sha256"]:
        raise ZipInstallError(f"The downloaded file is not the one the signed release names (its size or sha256 "
                              f"differs), so it was not opened. {UNCHANGED}. Try again later; if it happens again, "
                              f"tell the Archivist's makers")
    return buf.getvalue()


def open_zip(blob: bytes, *, product: str, version: str, commit: str, folder: str = "archivist",
             setup: str = "ops/setup.sh") -> list:
    """`[(path under the release's one folder, mode, bytes)]`, refusing whatever an installer must not write. Nothing
    is written here. `folder` and `setup`: another program's release (readingroom.py) names its own."""
    from mnem_core import code_release as cr
    refuse = f"so it was not unpacked. {UNCHANGED}. Tell the Archivist's makers"
    try:
        with zipfile.ZipFile(io.BytesIO(blob)) as zf:
            infos = zf.infolist()
            if len(infos) > MAX_FILES:
                raise ZipInstallError(f"The release holds {len(infos)} files, more than {MAX_FILES}, {refuse}")
            if sum(i.file_size for i in infos) > MAX_UNPACKED:
                raise ZipInstallError(f"The release unpacks to more than {MAX_UNPACKED >> 20} MB, {refuse}")
            execs = {i.filename for i in infos if (i.external_attr >> 16) & 0o100}
        # links, devices, `..`, absolute paths, backslashes, duplicates, names differing only in case, and a size
        # that is not what the zip declares: all refused by the one reader every release goes through
        files = cr.read_zip(blob, max_bytes=MAX_UNPACKED)
    except (cr.ReleaseError, zipfile.BadZipFile, ValueError) as e:
        raise ZipInstallError(f"The release holds something that is not safe to unpack ({e}), {refuse}") from None
    top = f"{folder}-{version}/"
    if not files or any(not p.startswith(top) or p == top for p in files):
        raise ZipInstallError(f"The release is not one folder named {top[:-1]}, {refuse}")
    out = [(p[len(top):], 0o755 if p in execs else 0o644, data) for p, data in sorted(files.items())]
    names = {p for p, _m, _d in out}
    if any(p.split("/")[0] in (".git", STATE, MARK) or ".venv" in p.split("/") for p in names):
        raise ZipInstallError(f"The release holds a folder that belongs to an installed copy, {refuse}")
    try:
        rel = json.loads(next(d for p, _m, d in out if p == "RELEASE.json"))
        says = (rel["product"], rel["version"], rel["source_commit"])
    except (StopIteration, ValueError, KeyError, TypeError):
        raise ZipInstallError(f"The release does not say which version it is (no RELEASE.json), {refuse}") from None
    if says != (product, version, commit):
        raise ZipInstallError(f"The release's own RELEASE.json names {says[0]} {says[1]} at {str(says[2])[:12]}, not the "
                              f"{product} {version} at {commit[:12]} its signature is for, {refuse}")
    if setup not in names:
        raise ZipInstallError(f"The release has no {setup}, {refuse}")
    return out


def unpack(files: list, dest: Path, marker: Optional[Mapping] = None) -> None:
    """Write `files` under `dest`, a new folder: nothing that exists is ever written over or through. `marker` goes in
    first, so a half-written folder already says whose it is."""
    dest.mkdir(mode=0o755)
    if marker is not None:
        _write(dest / MARK, dict(marker))
    for rel, mode, data in files:
        p = dest / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), mode)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.chmod(p, mode)


# ---- setting a version up, and seeing that it starts ---------------------------------------------------------------

def clean_env(**more) -> dict:
    env = {k: v for k, v in os.environ.items() if k not in _DROP and not k.startswith(_DROP_PREFIX)}
    return {**env, **more}


def run_setup(folder: Path, log: Path, script: str = "ops/setup.sh", **env: str) -> None:
    log.parent.mkdir(parents=True, exist_ok=True)
    base = getattr(sys, "_base_executable", None) or sys.executable
    with open(log, "w", encoding="utf-8") as fh:
        try:
            rc = subprocess.run(["bash", script], cwd=str(folder), env=clean_env(PYTHON=base, **env),
                                stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT, timeout=SETUP_TIMEOUT).returncode
        except subprocess.TimeoutExpired:
            raise ZipInstallError(f"its setup did not finish in {SETUP_TIMEOUT // 60} minutes (its output: {log})") from None
    if rc != 0:
        lines = [ln.strip() for ln in log.read_text(errors="replace").splitlines() if "FAILED" in ln or "WARN" in ln
                 or "ERROR" in ln][-3:]
        raise ZipInstallError(f"its setup failed ({'; '.join(lines)[:400] or f'exit {rc}'}; its output: {log})")


_SELFTEST = ("import json, arann.cli, arann.controller, arann.upgrade, arann.installed as i, arann.manifest as m;"
             "print(json.dumps({**i.archivist_release(), 'root': str(m.REPO_ROOT)}))")


def selftest(folder: Path, version: str, commit: str) -> None:
    """The version in `folder` starts: its `arann` runs, its modules import from its own folder, and it says it is
    `version` at `commit`."""
    b = arann_of(folder)
    if not b.exists():
        raise ZipInstallError(f"it has no arann command after its setup ({b})")
    env = clean_env(**{STAY: "1"})
    try:
        h = subprocess.run([str(b), "--help"], cwd=str(folder), env=env, capture_output=True, text=True, timeout=120)
        p = subprocess.run([str(b.with_name("python")), "-P", "-c", _SELFTEST], cwd=str(folder), env=env,
                           capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise ZipInstallError(f"it did not start ({type(e).__name__})") from None
    for r in (h, p):
        if r.returncode != 0:
            tail = (r.stderr or r.stdout).strip().splitlines()[-1:] or [f"exit {r.returncode}"]
            raise ZipInstallError(f"it did not start ({tail[0][:300]})")
    try:
        says = json.loads(p.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise ZipInstallError("it started but did not say which version it is") from None
    if (says.get("version"), says.get("commit")) != (version, commit) or Path(says.get("root", "")) != folder.resolve():
        raise ZipInstallError(f"it started as {says.get('version')} from {says.get('root')}, not as {version} from {folder}")


def _update_tool():
    if "mnem_ops_update" in sys.modules:
        return sys.modules["mnem_ops_update"]
    spec = importlib.util.spec_from_file_location("mnem_ops_update", REPO_ROOT / "ops" / "update.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["mnem_ops_update"] = mod
    spec.loader.exec_module(mod)
    return mod


def run_migrations(folder: Path) -> list:
    """The steps `folder` ships and this install has not run, through ops/update.py's own rules: oldest release first,
    each recorded the moment it finishes. A step that calls its own release's `arann` gets that release (STAY), not the
    one still in use."""
    up = _update_tool()
    env = {**{k: v for k, v in os.environ.items() if k not in (*_DROP, DISPATCHED)}, STAY: "1"}
    done = []
    for sid, step in up.pending_migrations(folder):
        try:
            up._run([str(step)], folder, env=env)
        except up.UpdateError as e:
            e.done = done
            raise
        up._record_migration(folder, sid)
        done.append(sid)
    return done


# ---- apply and rollback ---------------------------------------------------------------------------------------------

def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _standing(i: Install, me: dict) -> tuple:
    """(the state, the version in use, must this copy become part of it?), changing nothing. A copy the person unzipped
    by hand beside an older install joins it when it is newer than what that install runs."""
    V = ins.version_tool()
    body = i.read() or {"members": {}}
    cur, mine = i.current(body), i.member(body)
    if mine and cur:
        return body, cur, False
    if mine:                                   # the link, or the folder it named, is gone: this copy is what runs
        return body, mine, True
    if cur and not V.parse(me["version"]) > V.parse(cur):
        raise ZipInstallError(f"The Archivist in {i.base} is on {cur} ({i.folder(body, cur)}), and this copy "
                              f"({i.root}) is {me['version']}. {UNCHANGED}. Run the update from {i.folder(body, cur)}")
    e = body["members"].get(me["version"])
    if e and e["dir"] != i.root.name and i.holds(e):
        raise ZipInstallError(f"{me['version']} is already installed in {i.folder(body, me['version'])}. {UNCHANGED}. "
                              f"Run the update from there")
    return body, me["version"], True


def _seed_migrations(i: Install) -> None:
    """The migrations this copy ran before its first update join the record every version shares."""
    seed, shared = i.root / ".mnem-update" / "migrations.json", i.dir / "migrations.json"
    if seed.exists() and not shared.exists():
        _write(shared, json.loads(seed.read_text(encoding="utf-8")))


def release_at(url: str, root: Path, *, line: str, read=None, pins: Optional[list] = None) -> tuple:
    """(feed record, its verified pin, its download): the release the feed names, or a plain refusal."""
    from . import feed
    try:
        rec = feed.load(url, read)
    except Exception as e:  # noqa: BLE001 — unreachable, absent, malformed
        raise ZipInstallError(f"The release feed at {url} could not be read ({str(e)[:300] or type(e).__name__}). "
                              f"{UNCHANGED}. Check the internet connection and try again") from None
    v = feed.verify(rec, root, pins=pins, line=line)
    if not v["ok"]:
        raise ZipInstallError(f"The release the feed names is not used: {v['why']}. {UNCHANGED}")
    return rec, v["pin"], download_of(v["pin"], rec["version"])[0]


def crossed(pin: Mapping, version: str, since: str) -> dict:
    """What the person must be told about moving from `since` to `version`: the flags of EVERY release on the way, from
    the signed history, never only the newest one's."""
    from . import upgrade
    latest = {**pin, "_signed": True, "_signature": "signed", "_tag": f"v{version}"}
    rows, covered = upgrade.releases_in(latest, since)
    if not rows:                                       # nothing to move to: nothing to warn of
        return {"breaking": False, "chain_write": False, "releases": [], "release_migrations": []}
    f = upgrade.release_flags(latest, rows)
    out = {"breaking": f["breaking"], "chain_write": f["chain_write"], "releases": f["releases"]}
    if not covered:
        out["note"] = (f"release {version} does not describe every release after {since}, so it is treated as breaking and as "
                       f"writing to a chain: read its notes before you say yes")
    return {**out, "release_migrations": f["migrations"]}


def needs_program(pin: Mapping, since: str, *, only: Optional[set] = None) -> Optional[str]:
    """Why a downloaded copy on `since` cannot take the release `pin` signs, or None: it, or a release on the way, marks a
    program of its own (`binary:<name>`) `required`, and this copy cannot fetch one. The ONE check, for `apply` here and
    for `arann upgrade`. `only`: just these sources. Never the chain's node: no update swaps it, marked or not."""
    from . import upgrade
    for r in [pin, *upgrade._history(dict(pin))]:
        srcs = r.get("sources")
        if not isinstance(srcs, Mapping) or not ins._older(since, r.get("version")):
            continue
        names = sorted(s.split(":", 1)[1] for s, e in srcs.items() if s.startswith("binary:") and s != ins.CHAIN_NODE
                       and isinstance(e, Mapping) and e.get("required") and (only is None or s in only))
        if names:
            return (f"Release {r['version']} runs only with the new program that comes with it ({', '.join(names)}), and a "
                    f"downloaded copy cannot fetch a program")
    return None


def pin_id(pin: Mapping) -> str:
    """The sha256 of a signed description: two of them for one version are two different releases."""
    return hashlib.sha256(ins.suite_pin().canonical({k: v for k, v in pin.items() if not k.startswith("_")})).hexdigest()


def apply(root: Path = REPO_ROOT, *, url: str, line: str = "nightly", to: Optional[str] = None, read=None,
          pins: Optional[list] = None, fetch: Callable[[str, Mapping], bytes] = download,
          setup: Callable[[Path, Path], None] = run_setup, check: Callable[[Path, str, str], None] = selftest,
          migrate: Callable[[Path], list] = run_migrations, say: Callable[[str], None] = print,
          pin_sha: Optional[str] = None) -> dict:
    """Install the release the feed names beside this one, and switch to it. `to` and `pin_sha`: exactly the release the
    person was shown (its version, and the sha256 of its signed description)."""
    V = ins.version_tool()
    me = identity(root)
    if me is None:
        raise ZipInstallError(f"{root} is not a downloaded release. {UNCHANGED}. A git checkout is updated with "
                              f"ops/update.py")
    i = Install(root)
    rec, pin, want = release_at(url, i.root, line=line, read=read, pins=pins)
    version, commit = rec["version"], pin["commit"]
    if to is not None and V.parse(to) != V.parse(version):
        raise ZipInstallError(f"The feed now names {version}, not {to.lstrip('v')} (what the plan showed). {UNCHANGED}. "
                              f"Check for updates again and look at the new plan")
    if pin_sha is not None and pin_sha != pin_id(pin):
        raise ZipInstallError(f"The feed now describes {version} differently from what the plan showed. {UNCHANGED}. Check "
                              f"for updates again and look at the new plan")

    def nothing_newer(body: dict, cur_v: str) -> Optional[dict]:
        if V.parse(version) < V.parse(cur_v):
            raise ZipInstallError(f"The feed names {version}, which is older than the {cur_v} you run, so it is not "
                                  f"installed. {UNCHANGED}. To go back to the version before, use the rollback")
        if V.parse(version) > V.parse(cur_v):
            why = needs_program(pin, cur_v)
            if why:
                raise ZipInstallError(f"{why}. {UNCHANGED}. Update from a git checkout of the Archivist")
            return None
        used = i.folder(body, cur_v) if cur_v in body["members"] else i.root
        if used.resolve() != i.root and not can_start(used):
            raise ZipInstallError(f"{cannot_start(used, cur_v)}. {UNCHANGED}")
        return {"applied": False, "current": cur_v, "reason": f"already on {cur_v}, the newest release"}
    body, cur_v, _join = _standing(i, me)
    out = nothing_newer(body, cur_v)
    if out:
        return out
    with i.lock():
        body, cur_v, join = _standing(i, me)             # again: another update may have finished while this one waited
        out = nothing_newer(body, cur_v)
        if out:
            return out
        e = body["members"].get(cur_v)
        if e and e.get("token") and not i.holds(e) and _of(i.folder(body, cur_v)) == cur_v:
            # the person deleted the folder arann made and unzipped the same version there: it is theirs, and still the
            # version to go back to
            body["members"][cur_v] = {**{k: e[k] for k in ("dir", "came_from", "migrations") if k in e}, "state": "ready",
                                      "commit": identity(i.folder(body, cur_v))["commit"], "at": _now(),
                                      "by": "unzipped by hand"}
        elif e and e.get("token"):
            with contextlib.suppress(OSError):
                _finish(i.folder(body, cur_v))
        folder = i.base / f"archivist-{version}"

        def nothing_of_theirs() -> None:
            """Refuse when the half-made folder holds a file that is neither the release's nor its setup's."""
            if not os.path.lexists(folder):
                return
            if not _half_made(folder):
                raise _in_the_way(folder)
            was = i.listed(version)
            if was is None:
                raise _in_the_way(folder)
            odd = [rel for rel in _not_same(folder, was) if os.path.lexists(folder / rel)] + _added(folder, was)
            if odd:
                raise ZipInstallError(f"{folder} is left from an update that did not finish, but it holds files that update "
                                      f"did not put there ({first_few(odd)}), so it was left alone. {UNCHANGED}. Move or "
                                      f"rename it, then try again")
        known = body["members"].get(version)
        if known and not i.holds(known):                 # deleted, or the person's own folder is there now
            known = None
        kept = bool(known) and known.get("state") == "ready"
        if kept and known.get("sha256") != want["sha256"]:
            raise ZipInstallError(f"{version} is already in {i.base / known['dir']}, but it did not come from this "
                                  f"release. {UNCHANGED}. Move that folder aside and try again")
        if kept:
            folder = i.base / known["dir"]               # rolled back from it earlier: it is set up already
            odd = i.changed(version, folder)
            if odd:
                raise ZipInstallError(f"Version {version} is still in {folder}, but its files are not as they were installed "
                                      f"({first_few(odd)}), so it "
                                      f"is not used again. {UNCHANGED}. Move that folder aside and try again: a fresh copy "
                                      f"is then installed")
        else:
            nothing_of_theirs()
            say(f"  downloading {version} ({want['size'] / 1e6:.1f} MB)")
            blob = fetch(rec["files"] + "/" + want["name"], want)
            files = open_zip(blob, product=pin["product"], version=version, commit=commit)
            del blob
        flags = crossed(pin, version, cur_v)
        before, link = {**body, "members": dict(body["members"])}, i.target()
        if not kept:
            before["members"].pop(version, None)
        token = known.get("token", "") if kept else secrets.token_hex(16)
        staging = i.dir / f"staging-{token}"
        marker = {"schema": MARK_SCHEMA, "token": token, "folder": folder.name, "version": version, "finished": False,
                  "about": "arann made this folder for an update, and removes it if the update does not finish"}
        ran: list = []
        try:
            _seed_migrations(i)
            if kept:
                entry = dict(known)
                say(f"  {version} is still here; checking that it starts")
                check(folder, version, commit)
            else:
                nothing_of_theirs()                                  # again: it is deleted here
                _remove_half_made(folder, aside=i.dir)               # an earlier try that was interrupted
                for old in i.dir.glob("staging-*"):
                    if _half_made(old):
                        _remove_half_made(old)
                entry = {"dir": folder.name, "commit": commit, "state": "preparing", "at": _now(),
                         "sha256": want["sha256"], "token": token}
                i.write({**before, "members": {**before["members"], version: entry}})
                say(f"  unpacking it beside {cur_v}")
                unpack(files, staging, marker)
                _write(i.dir / "files" / f"{version}.json", {p: hashlib.sha256(d).hexdigest() for p, _m, d in files})
                if os.path.lexists(folder):                          # made while the release was downloading
                    raise _in_the_way(folder)
                os.rename(staging, folder)
                say("  setting it up (this takes some minutes); your archive keeps running")
                setup(folder, i.dir / "logs" / f"setup-{version}.log")
                check(folder, version, commit)
            try:
                ran = migrate(folder)
            except Exception as e:  # noqa: BLE001 — which steps finished is part of the answer
                ran = list(getattr(e, "done", []))
                raise
            _write(i.dir / "pins" / f"{version}.json", rec["suite_pin"])
            members = dict(before["members"])
            if join:                                                 # only now: until here nothing follows this copy
                i.switch(i.root)
                mine = members.get(me["version"])
                if mine and i.holds(mine):
                    members[me["version"]] = {**mine, "state": "ready"}
                else:
                    members[me["version"]] = {"dir": i.root.name, "commit": me["commit"], "state": "ready", "at": _now(),
                                              "by": "unzipped by hand"}
            os.sync()                                                # a power cut must not leave a "ready" version cut short
            members[version] = {**entry, "state": "ready", "came_from": cur_v, "migrations": ran, "at": _now()}
            i.write({**before, "members": members, "back_on": None})
            i.switch(folder)
        except Exception as e:  # noqa: BLE001 — say it plainly; an interruption (Ctrl-C, a crash) needs no words
            with contextlib.suppress(OSError):
                i.point(link)
            with contextlib.suppress(OSError):
                i.write(before)
            if not kept:
                with contextlib.suppress(OSError, ZipInstallError):
                    if _half_made(staging):
                        _remove_half_made(staging)
                with contextlib.suppress(OSError, ZipInstallError):
                    if _half_made(folder):
                        nothing_of_theirs()
                        _remove_half_made(folder, aside=i.dir)
            did = (f"These data migrations finished and are recorded, so they will not run again: {', '.join(ran)}. "
                   if ran else "")
            why = str(e).replace(f" {UNCHANGED}.", "").rstrip(". ")
            raise ZipInstallError(f"Version {version} could not be installed: {why}. You are still on {cur_v}, which was "
                                  f"not changed. {did}Try again, or stay on {cur_v}") from None
        with contextlib.suppress(OSError):                           # done: from here on nothing may delete this folder
            _finish(folder)
    return {"applied": True, "from": cur_v, "to": version, "commit": commit, "folder": str(folder), "migrations": ran,
            **{k: v for k, v in flags.items() if k != "release_migrations"}}


def rollback(root: Path = REPO_ROOT, *, check: Callable[[Path, str, str], None] = selftest) -> dict:
    """Back to the version the current one was installed from: one step. Asked again after it went back (a converge that
    did not finish), it moves nothing and says so, so the services can be brought to it again."""
    i = Install(root)
    if identity(root) is None:
        raise ZipInstallError(f"{root} is not a downloaded release. {UNCHANGED}")
    body = i.read()
    if not body or not i.current(body):
        gone = next((v for v, e in (body or {"members": {}})["members"].items() if e.get("state") == "ready" and i.target()
                     and Path(i.target()).name == e["dir"]), None)
        if gone:
            raise ZipInstallError(f"The folder of {gone}, the version that was in use, is not there any more, so this copy "
                                  f"({_of(i.root)}) is already what runs. {UNCHANGED}. To have {gone} again, run the update")
        raise ZipInstallError(f"There is no earlier version to go back to: this copy was never updated here. {UNCHANGED}")
    with i.lock():
        body = i.read()
        cur = i.current(body)
        if body.get("back_on") == cur:
            return {"rolled_back": False, "current": cur, "reason": f"you already went back to {cur}, and there is nothing "
                    f"further to go back to"}
        prev = body["members"][cur].get("came_from")
        e = body["members"].get(prev) if prev else None
        if not e or not i.holds(e):
            raise ZipInstallError(f"The version before {cur} is not here any more, so there is nothing to go back to. "
                                  f"{UNCHANGED}")
        try:
            check(i.folder(body, prev), prev, e["commit"])
        except ZipInstallError as err:
            raise ZipInstallError(f"Version {prev} does not start any more: {err}. You are still on {cur}, which was not "
                                  f"changed. Run ops/setup.sh in {i.folder(body, prev)}, then roll back again") from None
        try:
            i.write({**body, "back_on": prev, "back_from": cur})
            i.switch(i.folder(body, prev))
            with contextlib.suppress(OSError):
                for v in (cur, prev):
                    _finish(i.folder(body, v))
        except OSError as err:
            raise ZipInstallError(f"Going back to {prev} failed ({err.strerror or type(err).__name__}). You are still on "
                                  f"{cur}, which was not changed. Check that the disk is not full, then try again") from None
    out = {"rolled_back": True, "from": cur, "to": prev, "folder": str(i.folder(body, prev))}
    ran = body["members"][cur].get("migrations") or []
    if ran:
        out["migrations_not_undone"] = ran
        out["note"] = "these data migrations ran in that update and stay applied: " + ", ".join(ran)
    odd = not_as_released(i.folder(body, prev))
    if odd:
        out["warning"] = odd
    return out


def look(root: Path = REPO_ROOT, *, url: str, line: str = "nightly", read=None, pins: Optional[list] = None) -> dict:
    """The check: the version in use, the release the feed names, and what every release in between says. Writes
    nothing."""
    from . import feed
    V = ins.version_tool()
    used = current_root(root)
    have = _of(used)
    rec, pin, _d = release_at(url, Path(root).resolve(), line=line, read=read, pins=pins)
    newer = ins._older(have, rec["version"])
    res = {"current": have, "latest": rec["version"], "update_available": newer, "signed": True, "pin": pin_id(pin),
           "created_at": pin.get("created_at"), **crossed(pin, rec["version"], have)}
    why = needs_program(pin, have) if newer else None
    warn = [f"{why}, so it is not installed here. Update from a git checkout of the Archivist" if why else None,
            feed.old_release(pin)]
    if used != Path(root).resolve() and not can_start(used):
        warn.append(cannot_start(used, have))
    seen = [have]
    with contextlib.suppress(ZipInstallError):
        i = Install(root)
        seen += [v for v, e in (i.read() or {"members": {}})["members"].items() if saved_pin(v, str(e.get("commit")), root,
                                                                                            pins=pins)]
    top = max(seen, key=V.parse)
    if V.parse(rec["version"]) < V.parse(top):
        warn.append(feed.went_back(rec["version"], top))
    return {**res, "warnings": [w for w in warn if w]}


# ---- the command `arann upgrade` and ops/update.py start ----------------------------------------------------------

def command(*args: str, root: Path = REPO_ROOT) -> list:
    """Run this module as the version in use (its own code reads its own pinned keys); as this version when that one
    cannot start, so an update or a rollback can still repair it."""
    cur = current_root(root)
    py = str(arann_of(cur).with_name("python")) if can_start(cur) else sys.executable
    return [py, "-P", "-m", "arann.zipinstall", *args]


def main(argv: Optional[list] = None) -> int:
    from . import feed
    ap = argparse.ArgumentParser(prog="arann.zipinstall", description=__doc__.split("\n\n")[0])
    ap.add_argument("act", choices=("check", "apply", "rollback"))
    ap.add_argument("--feed", default=None)
    ap.add_argument("--line", default=feed.DEFAULT_LINE)
    ap.add_argument("--to", default=None)
    ap.add_argument("--pin", default=None, help="the `pin` the check showed: refuse any other description of the release")
    ap.add_argument("--yes", action="store_true")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--exit-code", action="store_true", help=f"with apply: exit {NOTHING_APPLIED} when there was nothing to install")
    a = ap.parse_args(argv)
    url = a.feed or os.environ.get(feed.ENV) or feed.default_url(a.line)
    cur = current_root()
    if cur != REPO_ROOT and can_start(cur) and not os.environ.get(STAY):   # an older version's folder: the one in use does it
        if os.environ.get(DISPATCHED):
            print(f"refused: this command was already handed from one version to another, so it is not handed on again. "
                  f"{UNCHANGED}. Run it from {cur}", file=sys.stderr)
            return 2
        env = {**{k: v for k, v in os.environ.items() if k not in _DROP}, DISPATCHED: "1"}
        try:
            return subprocess.run([*command(), *(sys.argv[1:] if argv is None else argv)], env=env).returncode
        except OSError as e:
            _note(f"version {_of(cur)} is the one in use, but it did not start ({e.strerror or type(e).__name__}); "
                  f"{_of(REPO_ROOT)} does this instead. Run ops/setup.sh in {cur}")
    os.environ.pop(DISPATCHED, None)                       # arrived
    try:
        if identity() is None:
            raise ZipInstallError(f"{REPO_ROOT} is not a downloaded release. {UNCHANGED}")
        if a.act != "check" and not a.yes:
            raise ZipInstallError(f"An update changes the code you run. {UNCHANGED}. Ask the person, then run it again "
                                  f"with --yes")
        if a.act == "check":
            res = look(url=url, line=a.line)
        elif a.act == "apply":
            res = apply(url=url, line=a.line, to=a.to, pin_sha=a.pin,
                        say=(lambda s: print(s, file=sys.stderr, flush=True)) if a.json else
                        (lambda s: print(s, flush=True)))
        else:
            res = rollback()
    except ZipInstallError as e:
        print(f"refused: {e}", file=sys.stderr)
        return 2
    except OSError as e:
        print(f"refused: {e.strerror or type(e).__name__}{f' ({e.filename})' if e.filename else ''}. You are still on the "
              f"version you had. Check that the disk is not full and that you can write to {REPO_ROOT.parent}, then try "
              f"again", file=sys.stderr)
        return 2
    try:
        print(json.dumps(res, indent=2) if a.json else "\n".join(
            f"{k}: {', '.join(map(str, v)) or 'none' if isinstance(v, list) else v}" for k, v in res.items()), flush=True)
    except OSError:                          # nobody reads it any more (a closed pipe): what was done is still done
        with contextlib.suppress(OSError, ValueError):       # and Python's own flush at the end must not say otherwise
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    return NOTHING_APPLIED if a.exit_code and a.act == "apply" and not res["applied"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
