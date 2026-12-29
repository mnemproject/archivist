"""Backups of a deployment's CUSTODY to an encrypted disk (docs/local-console-and-move-up-plan.md §3, step B1).

    arann backup <dep> target <path>     record the backup volume (an encrypted one, never an iCloud-synced path)
    arann backup <dep> now [--stop] [--keep N]   copy the custody part (and the data part, at rest) there,
                                         with a sha256 MANIFEST; keep the last N
    arann backup <dep> status [--json]   needed | fresh | stale, with the reasons
    arann backup <dep> verify [--json]   re-hash the latest backup against its MANIFEST

THE CUSTODY PART (small, and unrecoverable if lost):
  - the key vault: `$MNEM_VAULT`, else the one the founding recorded (`keyring_locations`), else `~/mnem`;
    a recorded key vault other than `$MNEM_VAULT` is kept as well (`vault-recorded`);
  - the operator vault: `$MNEM_OPERATOR_VAULT`, else the founding's `operator_vault`, else `~/.mnem-vault`
    (and the recorded one too when they differ);
  - every keyring location the founding recorded that is not already inside one of those;
  - the deployment's book keyring (`<data>/keys/`), `<data>/secrets/`, `founding.json`, the raw chainspec and
    the manifest (`arann.yaml`);
  - the node's keys: `<data>/chain/chains/*/keystore` and `*/network` (the validator's session keys and its
    p2p identity; small, and in no other backup while the node runs).
The same homes `ops/backup-secrets.sh` copies, in arann's own data layout.

THE DATA PART (decision 4: yes): the folders the local services write under `<data>`, namely the chain's
database (`chain/`), the object store's bytes (`object-store/`), the Datastore emulator (`datastore/`), the
intake's deposits and the toolbox's state, each only for a service that runs here. It is copied only at rest:
the caller (`cli._backup_now`) holds the copy lock (`arann up` refuses while it is held), marks the deployment
`up: false` (so keep-healthy leaves it), and with `--stop` stops a running deployment and starts it again
after. (A tap on the shelf is the other form of a chain backup; making one needs a volume marker and the
archive node's block ranges, which a local deployment does not have yet.) It goes into the same folder with
the same MANIFEST; retention keeps the newest backup holding each data folder too. `status` is stale when the
data part is missing, older than 24h, or the chain is more than 1000 blocks past the finalized height it
recorded (`backupcheck.MAX_LAG`); the shelf's tap check is reported apart as `chain_tap`.

NOTHING IS SKIPPED SILENTLY. A folder that cannot be read, a link that points nowhere, a folder link that
loops, a socket or pipe: each stops the backup (and makes `status` stale) with a sentence naming the path.
A linked folder is followed. A part that was in the last backup and is missing now is refused unless the person
says it is gone on purpose (`--allow-missing`), and retention always keeps the newest backup holding each part.

THE CUSTODY FINGERPRINT is a sha256 over the sorted (part, relative path, size, sha256 of content) of the
custody files. The operator vault's caches (whoami, books, state, VAULT.md) are re-derivable and rewritten on
every refresh, so only its `deployments/*/identities/*/keys/**` count toward the fingerprint (the rule
`ops/verify-backup.py` uses); the whole tree is still copied.

DURABILITY. Each file is fsynced, then every folder of the staged copy, then the deployment's backup folder
after the rename (and on macOS one F_FULLFSYNC); only then are `latest`, `<data>/backup/last.json` and
retention written. `last.json` holds HASHES ONLY: when, which target, the fingerprint, a hashed entry per
custody file (so "N files differ" can be said without names or contents), and how many files each part had.
Nothing in this module prints, logs or returns a file's content.
"""
from __future__ import annotations

import contextlib
import datetime
import fcntl
import glob
import hashlib
import json
import os
import plistlib
import re
import shutil
import stat as _st
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Optional

DEFAULT_KEEP = 14
DEFAULT_KEEP_DATA = 3                      # snapshots holding the data part: each is a full copy of it
DATA_SPACE_MARGIN = 64 * 1024 * 1024       # left free on the target after a data copy (plus 5% of the copy)
MAX_AGE_S = 24 * 3600
MANIFEST = "MANIFEST.json"
LATEST = "latest"
STAMP = re.compile(r"^\d{8}T\d{6}Z(-\d+)?$")
# a stage folder of `now` (mkdtemp): `.<stamp>.<archive tag>.<random>.partial`, nothing else
PARTIAL = re.compile(r"^\.\d{8}T\d{6}Z\.([0-9a-f]{12})\..+\.partial$")

Probe = Callable[[Path], "tuple[bool, str]"]


class BackupError(RuntimeError):
    """A backup refused or failed; the message names paths and counts, never a file's content."""


# ---- the custody part ----------------------------------------------------------------------------------

@dataclass(frozen=True)
class Part:
    name: str               # the folder in a backup, e.g. "vault"
    label: str              # for people: "the key vault"
    source: Path            # a file or a folder
    counts: Callable[[str], bool] = lambda rel: True     # does this file count toward the fingerprint?
    skip_dir: Callable[[Path, str], bool] = lambda d, rel: False   # leave this folder out of the backup entirely


def _operator_keys_only(rel: str) -> bool:
    p = rel.split("/")
    return len(p) >= 6 and p[0] == "deployments" and p[2] == "identities" and p[4] == "keys"


def _machine_keys_dir(d: Path, rel: str) -> bool:
    """The `keys/` folder of a MACHINE identity in the operator vault. A machine key has no backup by design
    (it is retired with the machine, never moved), so it is neither copied nor fingerprinted. Reads only the
    `kind` field of identity.json, never a key."""
    p = rel.split("/")
    if not (len(p) == 5 and p[0] == "deployments" and p[2] == "identities" and p[4] == "keys"):
        return False
    try:
        rec = json.loads((d.parent / "identity.json").read_text())
    except (OSError, ValueError):
        return False
    return isinstance(rec, dict) and rec.get("kind") == "machine"


def _abs(raw: str) -> Path:
    return Path(os.path.abspath(os.path.expanduser(os.path.expandvars(raw))))


def founding_record(data: Path) -> dict:
    try:
        rec = json.loads((Path(data) / "founding.json").read_text())
        return rec if isinstance(rec, dict) else {}
    except (OSError, ValueError):
        return {}


def recorded_key_vault(rec: dict) -> Optional[Path]:
    """The key vault the founding wrote to: its keyring home is `<vault>/custodian/<dep>/<identity>/<file>`."""
    for loc in rec.get("keyring_locations") or []:
        if not isinstance(loc, str):
            continue
        p = _abs(loc).parts
        # not arann's own copy, <ARANN_HOME>/<dep>/arann/keys/<file> (a deployment may be named "custodian")
        if len(p) >= 6 and p[-4] == "custodian" and not (p[-2] == "keys" and p[-3] == "arann"):
            return Path(*p[:-4])
    return None


def _recorded_operator_vault(rec: dict) -> Optional[Path]:
    v = rec.get("operator_vault")
    return _abs(v) if isinstance(v, str) and v else None


def key_vault_root(data: Path, env: Optional[dict] = None) -> Path:
    env = os.environ if env is None else env
    if env.get("MNEM_VAULT"):
        return _abs(env["MNEM_VAULT"])
    return recorded_key_vault(founding_record(data)) or _abs("~/mnem")


def operator_vault_root(data: Path, env: Optional[dict] = None) -> Path:
    env = os.environ if env is None else env
    if env.get("MNEM_OPERATOR_VAULT"):
        return _abs(env["MNEM_OPERATOR_VAULT"])
    return _recorded_operator_vault(founding_record(data)) or _abs("~/.mnem-vault")


def _inside(p: Path, roots: Iterable[Path]) -> bool:
    return any(p == r or r in p.parents for r in roots)


def custody_parts(data: Path, env: Optional[dict] = None) -> list[Part]:
    data = Path(data)
    rec = founding_record(data)
    kv, ov = key_vault_root(data, env), operator_vault_root(data, env)
    parts = [Part("vault", "the key vault", kv),
             Part("operator-vault", "the operator vault", ov, _operator_keys_only, _machine_keys_dir)]
    rkv, rov = recorded_key_vault(rec), _recorded_operator_vault(rec)
    if rkv and rkv != kv:
        parts.append(Part("vault-recorded", "the key vault the founding recorded", rkv))
    if rov and rov != ov:
        parts.append(Part("operator-vault-recorded", "the operator vault the founding recorded", rov,
                          _operator_keys_only, _machine_keys_dir))
    covered = [p.source for p in parts] + [data / "keys"]
    n = 0
    for loc in rec.get("keyring_locations") or []:
        if isinstance(loc, str) and not _inside(_abs(loc), covered):
            n += 1
            parts.append(Part(f"recorded-keyring-{n}", f"a keyring the founding recorded ({_abs(loc).name})",
                              _abs(loc)))
    parts += [
        Part("keys", "the book keyring", data / "keys"),
        Part("secrets", "the deployment's secrets", data / "secrets"),
        Part("founding", "founding.json", data / "founding.json"),
        Part("chainspec", "the raw chainspec", data / "chain" / "spec.raw.json"),
        Part("manifest", "the manifest (arann.yaml)", data / "arann.yaml"),
    ]
    chains = data / "chain" / "chains"
    if os.path.islink(chains) and not chains.exists():
        raise BackupError(f"the node's keys: {chains} is a link that points nowhere")
    if chains.is_dir():                                    # a linked folder is followed, as _walk follows one
        try:
            kids = sorted(chains.iterdir())
        except OSError as e:
            raise BackupError(f"the node's keys: the folder {chains} cannot be read ({e.strerror})") from None
        for c in kids:
            for sub, what in (("keystore", "keystore"), ("network", "network key")):
                if (c / sub).exists() or (c / sub).is_symlink():
                    parts.append(Part(f"node/{c.name}/{sub}", f"the node's {what} ({c.name})", c / sub))
    return parts


#: the DATA part: (path in <data>, the service that writes it, part name, label). A path may be a folder or a
#: file. Left out ON PURPOSE, because each can be rebuilt or holds nothing of the archive's:
#:   media-store/   the media server's cache (MS_STORE_ROOT): the archive's durable copy of every byte is the
#:                  object-store bucket (backed up above), and a local miss is served from it again.
#:   logs/, run/    logs and the session backend's pid files.
#:   door/          the network door's on/off marker (the person turns it on again).
#:   backup/        this module's own records.
DATA_FOLDERS = (
    ("chain", "chain", "chain", "the chain's database"),
    ("object-store", "object-store", "object-store", "the object store's bytes"),
    ("datastore", "datastore", "datastore", "the Datastore emulator"),
    ("intake", "intake", "intake", "the intake's deposits"),
    ("toolbox", "toolbox", "toolbox", "the toolbox's state"),
    # the auto-approver's state (AUTOAPPROVER_STATE_DIR, processor/state) and the processor's private index
    # (MNEM_INDEX_DB): its whole workdir, so a rule or a seat it recorded is not lost
    ("processor", "processor", "processor", "the processor's state"),
    ("watcher", "watcher", "watcher", "the watcher's state"),          # watch-state.sqlite: where it got to
    ("watchlist.json", "watcher", "watchlist", "the watcher's watchlist"),
    # P6c: where each service runs (names only, never a key). It belongs to the archive, not to one service, so it is kept
    # while ANY part runs here (service ""): losing it loses the person's declarations (a recorded key backup, a secure channel)
    ("config.json", "", "config", "where each service runs (the config record)"),
)


def data_parts(data: Path, local_services: Optional[Iterable[str]] = None) -> list[Part]:
    """The data folders (and files) here, of services that run HERE (a part placed on GCP is not on this disk).
    A link counts even when it points nowhere (a detached disk): walking it then stops the data part with a
    sentence, never a silent skip. None of it counts toward the custody fingerprint."""
    local = None if local_services is None else set(local_services)
    out = []
    for rel, service, name, label in DATA_FOLDERS:
        src = Path(data) / rel
        if (local is None or not service or service in local) and os.path.lexists(src):
            out.append(Part(f"data/{name}", label, src, lambda r: False))
    return out


def data_gone(data: Path, local_services: Optional[Iterable[str]], last: Optional[dict]) -> list[tuple[str, str]]:
    """(part, label) of each data part the last data backup held that is not here any more (of a service that
    still runs here: one moved to GCP is not "gone")."""
    d = (last or {}).get("data")
    held = set(d.get("parts") or []) if isinstance(d, dict) else set()
    local = None if local_services is None else set(local_services)
    return [(f"data/{name}", label) for rel, service, name, label in DATA_FOLDERS
            if f"data/{name}" in held and (local is None or not service or service in local)
            and not os.path.lexists(Path(data) / rel)]


def _short(part: str) -> str:
    return part.split("/", 1)[1]


def _holds_files(src: Path) -> bool:
    """Does a data folder hold at least one file? (It stops at the first.)"""
    if src.is_file():
        return True
    for _root, _dirs, files in os.walk(src):
        if files:
            return True
    return False


# ---- the copy lock: `arann up` does not start a service while the data part is being copied -------------
#
# A flock on <data>/backup/copying.lock, held for the whole copy. The file also records the pid and the
# deployment's state from before the backup. The kernel lets go of a flock when its process dies (SIGKILL, a
# crash, a reboot), so a lock file that nobody holds is a copy that was interrupted: the next `arann up`,
# keep-healthy tick or backup puts the state back and lifts the backup's pauses (recover_interrupted). A pid
# in the file is never trusted alone (a pid is reused after a reboot).

#: the reason written in a pause marker the backup made (only these are lifted after a copy that was killed)
HELD_WHY = "held by arann backup while the data part is copied"


def copy_lock(data: Path) -> Path:
    return backup_dir(data) / "copying.lock"


def _read_lock(fd: int) -> dict:
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        raw = b""
        while chunk := os.read(fd, 65536):
            raw += chunk
        rec = json.loads(raw.decode() or "{}")
    except (OSError, ValueError):
        return {}
    if isinstance(rec, int):                     # a lock from before the flock: a bare pid
        return {"pid": rec}
    return rec if isinstance(rec, dict) else {}


def _open_lock(data: Path, flags: int) -> Optional[int]:
    try:
        return os.open(copy_lock(data), flags | getattr(os, "O_CLOEXEC", 0), 0o600)
    except FileNotFoundError:
        return None


def _same_file(fd: int, path: Path) -> bool:
    """Is the file open on `fd` still the one at `path`? (A releaser unlinks it before it lets go.)"""
    try:
        a, b = os.fstat(fd), os.stat(path)
    except OSError:
        return False
    return (a.st_dev, a.st_ino) == (b.st_dev, b.st_ino)


def copy_in_progress(data: Path) -> Optional[int]:
    """The pid copying the data part now (0 if it cannot be read), or None. A lock file that no process holds
    is not a copy in progress, whatever pid it names."""
    fd = _open_lock(data, os.O_RDONLY)
    if fd is None:
        return None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            pid = _read_lock(fd).get("pid")
            return pid if isinstance(pid, int) and pid > 0 else 0
        return None
    finally:
        os.close(fd)                              # (closing lets go of the shared lock taken just now)


class CopyLock:
    """The copy lock this process holds. `update(**fields)` rewrites its record; `release()` removes it."""

    def __init__(self, data: Path, fd: int, record: dict, inherited: Optional[dict] = None):
        self.data, self.path, self.fd, self.record = Path(data), copy_lock(data), fd, dict(record)
        self.inherited = inherited                # a dead copy's record this lock was taken over from

    def _write(self) -> None:
        """Written over the old record in place, never cut first: a shorter record is padded with spaces to the
        old length (JSON reads it the same), so a kill at any point leaves a whole record, never an empty file."""
        raw = (json.dumps(self.record, sort_keys=True) + "\n").encode()
        old = os.fstat(self.fd).st_size
        if len(raw) < old:
            raw = raw[:-1] + b" " * (old - len(raw)) + b"\n"
        os.pwrite(self.fd, raw, 0)
        _fsync(self.fd)

    def update(self, **fields) -> None:
        self.record.update(fields)
        self._write()

    def release(self) -> None:
        if self.fd is None:
            return
        try:
            if _same_file(self.fd, self.path):
                self.path.unlink(missing_ok=True)     # unlinked while still held: nobody sees it unheld
        finally:
            os.close(self.fd)
            self.fd = None


def hold_copy_lock(data: Path, *, state_before: Optional[dict] = None, tries: int = 20) -> CopyLock:
    """Take the copy lock (refused while another live backup holds it), recording this pid and the state from
    before. The record is written while the flock is held: there is no window where a file exists that
    counts as a lock but says nothing."""
    lock = copy_lock(data)
    _backup_folder(data)
    for i in range(tries):
        fd = os.open(lock, os.O_RDWR | os.O_CREAT | getattr(os, "O_CLOEXEC", 0), 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            if i == tries - 1:
                # held all along: a live backup (a reader only takes it shared for a moment, and the pid in
                # the file is not trusted alone: it may be a dead one's)
                other = copy_in_progress(data)
                raise BackupError(f"another backup (pid {other or '?'}) is copying the data part now") from None
            time.sleep(0.05)
            continue
        if not _same_file(fd, lock):              # released (unlinked) while we waited: take a new one
            os.close(fd)
            continue
        # a record here is a dead copy's (we hold the flock): its state_before is the one from before THAT copy
        # (the up:false now is its own), so it is kept, and the caller settles the rest (`inherited`)
        dead = _read_lock(fd) or None
        if dead and "state_before" in dead:
            state_before = dead["state_before"]
        held = CopyLock(data, fd, {"pid": os.getpid(), "state_before": state_before}, inherited=dead)
        try:
            held._write()
        except BaseException:
            held.release()
            raise
        return held
    raise BackupError(f"the copy lock {lock} could not be taken")


# ---- the gate: `arann up` (and a move's start) against a backup's data copy ------------------------------
#
# <data>/backup/gate.lock, never removed. Whatever starts services (`arann up`, keep-healthy's tick through it,
# the move's start) holds it SHARED for its whole run; a backup copying the data part holds it EXCLUSIVELY
# from before it reads what runs until it has started again what it stopped. So an `up` already past its
# check cannot start the chain under a copy, and a backup cannot begin while an `up` is still starting things.

def gate_path(data: Path) -> Path:
    return backup_dir(data) / "gate.lock"


def _take_gate(data: Path, mode: int, tries: int) -> Optional["_RunLock"]:
    p = gate_path(data)
    _backup_folder(data)
    for i in range(tries):
        fd = os.open(p, os.O_RDWR | os.O_CREAT | getattr(os, "O_CLOEXEC", 0), 0o600)
        try:
            fcntl.flock(fd, mode | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            if i < tries - 1:
                time.sleep(0.05)
            continue
        return _RunLock(fd)
    return None


def enter_gate(data: Path, tries: int = 1) -> "_RunLock":
    """For `arann up` and the move's start: held (shared) for the whole run. Refused while a backup copies."""
    g = _take_gate(Path(data), fcntl.LOCK_SH, tries)
    if g is None:
        pid = copy_in_progress(Path(data))
        raise BackupError(f"a backup (pid {pid or '?'}) is copying the data part; start it after the copy (the "
                          f"backup starts again itself what it stopped)")
    return g


def close_gate(data: Path, tries: int = 20) -> "_RunLock":
    """For a backup copying the data part: held (exclusive) until it has started again what it stopped."""
    g = _take_gate(Path(data), fcntl.LOCK_EX, tries)
    if g is None:
        raise BackupError("an up, down, delete or move is running now; the data part is copied only at rest: "
                          "run the backup again when it is done")
    return g


def interrupted_copy(data: Path) -> Optional[dict]:
    """What a copy that was interrupted (its process gone) recorded, or None: no lock file, or a live copy."""
    fd = _open_lock(data, os.O_RDONLY)
    if fd is None:
        return None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return None
        return _read_lock(fd)
    finally:
        os.close(fd)


def recover_interrupted(data: Path, restore: Callable[[dict], None]) -> Optional[dict]:
    """A copy that was interrupted: `restore(record)` (the caller puts its state back and lifts the backup's
    pauses), then the lock file is removed. None when there is nothing to recover, or a live copy holds it."""
    path = copy_lock(data)
    fd = _open_lock(data, os.O_RDWR)
    if fd is None:
        return None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return None
        if not _same_file(fd, path):
            return None
        rec = _read_lock(fd)
        restore(rec)
        path.unlink(missing_ok=True)
        return rec
    finally:
        os.close(fd)


@dataclass
class Item:
    part: str
    rel: str                # relative to the part's source; a file part uses its own name
    src: Path
    counts: bool

    @property
    def dest(self) -> str:
        return f"{self.part}/{self.rel}"


def _walk(part: Part, links: Optional[list] = None) -> list[Item]:
    """Every file of a part. Linked folders are followed (a loop is refused; each is added to `links` as
    (label, path), so its disk can be checked too); anything that cannot be read, a link that points nowhere,
    or a file that is not a regular file stops the backup with a sentence."""
    src = part.source
    try:
        top = os.stat(src)
    except FileNotFoundError:
        if os.path.islink(src):
            raise BackupError(f"{part.label}: {src} is a link that points nowhere") from None
        return []
    except OSError as e:
        raise BackupError(f"{part.label}: {src} cannot be read ({e.strerror})") from None
    if _st.S_ISREG(top.st_mode):
        return [Item(part.name, src.name, src, part.counts(src.name))]
    if not _st.S_ISDIR(top.st_mode):
        raise BackupError(f"{part.label}: {src} is not a regular file or folder; arann cannot back it up")
    out: list[Item] = []

    def visit(d: Path, rel: str, ancestors: frozenset) -> None:
        try:
            with os.scandir(d) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError as e:
            raise BackupError(f"{part.label}: the folder {d} cannot be read ({e.strerror}); nothing was backed "
                              f"up") from None
        for e in entries:
            p, r = Path(e.path), f"{rel}/{e.name}" if rel else e.name
            try:
                st = os.stat(p)                           # follows a link
            except FileNotFoundError:
                raise BackupError(f"{part.label}: {p} is a link that points nowhere; remove it or point it at "
                                  f"what it should hold") from None
            except OSError as ex:
                raise BackupError(f"{part.label}: {p} cannot be read ({ex.strerror})") from None
            if _st.S_ISDIR(st.st_mode):
                key = (st.st_dev, st.st_ino)
                if key in ancestors:
                    raise BackupError(f"{part.label}: the folder link {p} loops back into a folder above it")
                if part.skip_dir(p, r):
                    continue
                if links is not None and os.path.islink(p):
                    links.append((part.label, p))
                visit(p, r, ancestors | {key})
            elif _st.S_ISREG(st.st_mode):
                if links is not None and os.path.islink(p):
                    links.append((part.label, p))            # a key FILE linked in from another disk
                out.append(Item(part.name, r, p, part.counts(r)))
            else:
                raise BackupError(f"{part.label}: {p} is not a regular file (a socket, pipe or device); arann "
                                  f"cannot back it up. Move it out of {src}")
    visit(src, "", frozenset({(top.st_dev, top.st_ino)}))
    return out


def custody_items(parts: list[Part], links: Optional[list] = None) -> list[Item]:
    return [it for part in parts for it in _walk(part, links)]


def check_linked_disks(target: Path, links: list) -> None:
    """A folder linked INTO a part (a vault's folder on a USB stick) must not be on the target's disk either:
    `_check_target` sees only each part's root."""
    if not links:
        return
    mine = physical_disks(Path(target))
    for label, p in links:
        real = Path(os.path.realpath(p))
        try:
            theirs = physical_disks(real)
        except OSError as e:
            raise BackupError(f"{label}: arann cannot tell which disk holds the linked folder {p} "
                              f"({e.strerror}); refused") from None
        if not mine or not theirs:
            raise BackupError(f"{label}: arann cannot tell which physical disk holds the linked folder {p}; "
                              f"refused")
        if mine & theirs:
            raise BackupError(f"{label}: the linked folder {p} ({real}) is on the same physical disk as the "
                              f"target; a backup must survive losing that disk. Nothing was copied")


def _sha256_file(p: Path) -> tuple[str, int]:
    h = hashlib.sha256()
    n = 0
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
            n += len(chunk)
    return h.hexdigest(), n


def _hash_source(p: Path) -> tuple[str, int]:
    try:
        return _sha256_file(p)
    except OSError as e:
        raise BackupError(f"{p} cannot be read ({e.strerror})") from None


def _entry_key(part: str, rel: str) -> str:
    return part + ":" + hashlib.sha256(rel.encode()).hexdigest()[:32]


def _entry_val(rel: str, size: int, sha: str) -> str:
    return hashlib.sha256(f"{rel}\0{size}\0{sha}".encode()).hexdigest()


def fingerprint_of(rows: list[tuple[str, str, int, str]]) -> tuple[str, dict]:
    """(fingerprint, entries) from (part, rel, size, sha256) rows that count. Entries map a hashed name to a
    hash of (name, size, content hash): enough to count what differs, with no name or content in clear."""
    h = hashlib.sha256()
    entries = {}
    for part, rel, size, sha in sorted(rows):
        h.update(f"{part}/{rel}\0{size}\0{sha}\n".encode())
        entries[_entry_key(part, rel)] = _entry_val(rel, size, sha)
    return h.hexdigest(), entries


def _part_counts(items: Iterable[Item]) -> dict:
    counts: dict = {}
    for it in items:
        counts[it.part] = counts.get(it.part, 0) + 1
    return counts


def custody_now(data: Path, env: Optional[dict] = None) -> dict:
    """The custody files as they are now: {fingerprint, entries, files, bytes, parts, labels, missing}.
    BackupError when any of them cannot be read (the same refusal as `now`)."""
    parts = custody_parts(data, env)
    items = custody_items(parts)
    rows, size = [], 0
    for it in items:
        sha, n = _hash_source(it.src)
        size += n
        if it.counts:
            rows.append((it.part, it.rel, n, sha))
    fp, entries = fingerprint_of(rows)
    return {"fingerprint": fp, "entries": entries, "files": len(items), "bytes": size,
            "parts": _part_counts(items), "labels": {p.name: p.label for p in parts}, "part_objs": parts,
            "missing": [p.label for p in parts if not p.source.exists()]}


def lost_parts(last: Optional[dict], parts_now: dict) -> list[str]:
    """Parts the last backup held files of, with no file now."""
    before = (last or {}).get("parts")
    if not isinstance(before, dict):
        return []
    return sorted(p for p, n in before.items() if isinstance(n, int) and n > 0 and not parts_now.get(p))


def _lost_label(name: str, labels: dict) -> str:
    return labels.get(name) or {"vault": "the key vault", "operator-vault": "the operator vault"}.get(name, name)


_VAULT_VARS = {"vault": "$MNEM_VAULT", "operator-vault": "$MNEM_OPERATOR_VAULT"}


def custody_problems(*, data: Path, last: Optional[dict], parts: list, counts: dict, entries: dict) -> list[str]:
    """Why the custody part as found now must not replace the last backup without the person's word:
      - a founded archive whose key vault or operator vault cannot be found (its first backup included);
      - a part the last backup held files of, with none now;
      - a part most of whose files (by path) the last backup held are gone: another vault in its place."""
    out = []
    labels = {p.name: p.label for p in parts}
    if (Path(data) / "founding.json").exists():
        for p in parts:
            if p.name in _VAULT_VARS and not counts.get(p.name):
                out.append(f"{p.label} cannot be found ({p.source}; is {_VAULT_VARS[p.name]} set as when the "
                           f"archive was founded?)")
    lost = lost_parts(last, counts)
    for name in lost:
        out.append(f"{_lost_label(name, labels)} was in the last backup but is missing now")
    before: dict = {}
    for k in ((last or {}).get("entries") or {}):
        before.setdefault(k.split(":", 1)[0], []).append(k)
    for name, keys in sorted(before.items()):
        if name in lost:
            continue
        gone = sum(1 for k in keys if k not in entries)
        if gone * 2 > len(keys):
            out.append(f"{_lost_label(name, labels)}: {gone} of {len(keys)} files the last backup held are gone")
    return out


# ---- the target: an encrypted volume, never an iCloud-synced path --------------------------------------

def icloud_synced(path: Path, home: Optional[Path] = None) -> bool:
    """`ops/backup-secrets.sh`'s rule: under ~/Desktop or ~/Documents when Desktop & Documents sync to iCloud
    (the CloudDocs/Desktop folder exists), or anywhere under iCloud Drive's own folders."""
    home = Path(home or Path.home())
    s = str(path)
    if "/Mobile Documents/" in s + "/" or "/com~apple~CloudDocs/" in s + "/":
        return True
    synced = (home / "Library" / "Mobile Documents" / "com~apple~CloudDocs" / "Desktop").exists()
    if synced:
        for top in (home / "Desktop", home / "Documents"):
            for t in {top, top.resolve() if top.exists() else top}:
                if path == t or t in path.parents:
                    return True
    return False


def mount_point(path: Path) -> Path:
    p = Path(path)
    while not os.path.ismount(p) and p != p.parent:
        p = p.parent
    return p


def _dev_node(path, *, stat=os.stat, devs: Optional[list] = None) -> Optional[str]:
    """The block device (`/dev/diskNsM`) whose st_rdev is the st_dev of `path` itself: the volume really holding
    it, which walking up to a mount point can miss across firmlinks."""
    try:
        want = stat(str(path)).st_dev
    except OSError:
        return None
    for cand in devs if devs is not None else sorted(glob.glob("/dev/disk*")):
        try:
            s = stat(cand)
        except (OSError, KeyError):
            continue
        if _st.S_ISBLK(s.st_mode) and getattr(s, "st_rdev", None) == want:
            return cand
    return None


def _macos_encrypted(what, run=subprocess.run) -> tuple[bool, str]:
    """`what`: a device node (preferred) or a mount point."""
    try:
        r = run(["diskutil", "info", "-plist", str(what)], capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"diskutil could not describe {what} ({type(e).__name__})"
    if r.returncode != 0:
        return False, f"diskutil does not know the volume at {what}"
    try:
        info = plistlib.loads(r.stdout)
    except Exception:  # noqa: BLE001 — an unreadable answer is not "encrypted"
        return False, f"diskutil's answer about {what} could not be read"
    name = info.get("VolumeName") or str(what)
    fs = info.get("FilesystemType") or "?"
    hits = [k for k in ("FileVault", "Encryption", "Encrypted") if info.get(k) is True]
    if hits:
        return True, f"{name} ({fs}) is encrypted ({', '.join(hits)})"
    if info.get("BusProtocol") == "Disk Image" and info.get("DeviceNode"):
        # an encrypted disk image (hdiutil create -encryption) encrypts below APFS, so diskutil reports the
        # volume itself as unencrypted; hdiutil knows whether the image that holds this device is encrypted
        img = _image_for(str(info["DeviceNode"]), run)
        if img is not None and img.get("image-encrypted") is True:
            return True, f"{name} ({fs}) is on an encrypted disk image ({img.get('image-path', '?')})"
    return False, f"{name} ({fs}) is not encrypted; make an encrypted volume in Disk Utility (APFS, Encrypted)"


def _image_for(dev: str, run=subprocess.run) -> Optional[dict]:
    """The attached disk image (from `hdiutil info -plist`) one of whose devices is `dev`, or None."""
    try:
        r = run(["hdiutil", "info", "-plist"], capture_output=True, timeout=30)
        if r.returncode != 0:
            return None
        images = plistlib.loads(r.stdout).get("images") or []
    except Exception:  # noqa: BLE001 — no answer means no image is known
        return None
    for im in images:
        if any(isinstance(e, dict) and e.get("dev-entry") == dev for e in im.get("system-entities") or []):
            return im
    return None


def _linux_mount_device(mount: Path, majmin: Optional[str] = None) -> Optional[str]:
    """The source device of the mount holding a path: matched by the path's own major:minor when given (the
    volume really holding it), else by its mount point."""
    try:
        lines = Path("/proc/self/mountinfo").read_text().splitlines()
    except OSError:
        return None
    by_dev = by_mount = None
    for line in lines:
        left, _, right = line.partition(" - ")
        f, r = left.split(), right.split()
        if len(f) < 5 or len(r) < 2:
            continue
        if majmin and f[2] == majmin:
            by_dev = r[1]
        if f[4] == str(mount):
            by_mount = r[1]                         # the last mount on this point wins
    return by_dev or by_mount


def _dm_is_crypt(name: str, sys_block: Path, depth: int = 0) -> bool:
    if depth > 8:
        return False
    d = sys_block / name
    try:
        if (d / "dm" / "uuid").read_text().strip().startswith("CRYPT-"):
            return True
    except OSError:
        pass
    slaves = d / "slaves"
    return slaves.is_dir() and any(_dm_is_crypt(s.name, sys_block, depth + 1) for s in slaves.iterdir())


def _linux_encrypted(path: Path, sys_block: Path = Path("/sys/block")) -> tuple[bool, str]:
    try:
        d = os.stat(path).st_dev
        majmin = f"{os.major(d)}:{os.minor(d)}"
    except OSError:
        majmin = None
    mount = mount_point(path)
    dev = _linux_mount_device(mount, majmin)
    if not dev or not dev.startswith("/dev/"):
        return False, f"the device under {mount} could not be found"
    real = os.path.basename(os.path.realpath(dev))
    if real.startswith("dm-") and _dm_is_crypt(real, sys_block):
        return True, f"{dev} is a dm-crypt (LUKS) mapping"
    return False, f"{dev} is not a dm-crypt (LUKS) mapping; use a LUKS-encrypted volume"


def os_probe(path: Path) -> tuple[bool, str]:
    """(encrypted?, why) for the volume holding `path`, as the OS reports it."""
    if sys.platform == "darwin":
        return _macos_encrypted(_dev_node(path) or mount_point(path))
    if sys.platform.startswith("linux"):
        return _linux_encrypted(Path(path))
    return False, f"arann cannot tell whether a volume is encrypted on {sys.platform}"


def _dev(p: Path) -> int:
    return os.stat(p).st_dev


def _hdiutil_images(run=subprocess.run) -> Optional[list]:
    """The attached disk images (`hdiutil info -plist`), or None when hdiutil does not answer."""
    try:
        r = run(["hdiutil", "info", "-plist"], capture_output=True, timeout=30)
        if r.returncode != 0:
            return None
        images = plistlib.loads(r.stdout).get("images") or []
    except Exception:  # noqa: BLE001
        return None
    return [im for im in images if isinstance(im, dict)]


def _macos_node_of(path) -> Optional[str]:
    """The /dev node (or mount point) of the volume holding a FILE, or None when it is not there."""
    try:
        return _dev_node(path) or str(mount_point(Path(path)))
    except OSError:
        return None


def _macos_physical_disks(what, run=subprocess.run, *, node_of: Optional[Callable] = None, depth: int = 0) -> set:
    """The whole disks under a volume: its APFS container's physical stores (`disk0s2` → `disk0`), else its
    parent whole disk. An APFS volume added to the internal container is on disk0 like the data. A whole disk
    that is an attached disk IMAGE is replaced by the disks holding the image's file (recursively: an image
    inside an image), since losing that disk loses the image. Empty when any of it cannot be told."""
    node_of = node_of or _macos_node_of
    if depth > 8:
        return set()
    try:
        r = run(["diskutil", "info", "-plist", str(what)], capture_output=True, timeout=30)
        info = plistlib.loads(r.stdout) if r.returncode == 0 else {}
    except Exception:  # noqa: BLE001 — no answer: no disk known (the caller refuses)
        return set()
    out = set()
    for s in info.get("APFSPhysicalStores") or []:
        m = re.match(r"(disk\d+)", str(s.get("APFSPhysicalStore") or "")) if isinstance(s, dict) else None
        if m:
            out.add(m.group(1))
    if not out and info.get("ParentWholeDisk"):
        out.add(str(info["ParentWholeDisk"]))
    if not out:
        return set()
    images = _hdiutil_images(run)
    if images is None:
        return set()                             # cannot tell an image from a disk: the caller refuses
    final: set = set()
    for d in sorted(out):
        im = next((im for im in images if any(isinstance(e, dict) and e.get("dev-entry") == f"/dev/{d}"
                                               for e in im.get("system-entities") or [])), None)
        if im is None:
            final.add(d)
            continue
        backing = im.get("image-path")
        node = node_of(backing) if backing else None
        below = _macos_physical_disks(node, run, node_of=node_of, depth=depth + 1) if node else set()
        if not below:
            return set()
        final |= below
    return final


class _Unknown(Exception):
    pass


def _majmin_of(path) -> Optional[str]:
    try:
        d = os.stat(path).st_dev
    except OSError:
        return None
    return f"{os.major(d)}:{os.minor(d)}"


def _linux_physical_disks(majmin: str, sys_root: Path = Path("/sys"), depth: int = 0,
                          dev_of: Optional[Callable] = None) -> set:
    """The whole disks under a block device, by sysfs: through dm/md `slaves` to the leaves, from a partition
    (…/block/sda/sda2) to its disk (sda), and from a loop device to the disk holding its backing file
    (LUKS on a loop file is on the file's disk). Empty when any of it cannot be told."""
    try:
        return _linux_disks(majmin, sys_root, depth, dev_of or _majmin_of)
    except _Unknown:
        return set()


def _linux_disks(majmin: str, sys_root: Path, depth: int, dev_of: Callable) -> set:
    if depth > 8:
        raise _Unknown()
    try:
        node = (sys_root / "dev" / "block" / majmin).resolve(strict=True)
    except OSError:
        raise _Unknown() from None
    return _sysfs_leaves(node, depth, sys_root=sys_root, dev_of=dev_of)


def _sysfs_leaves(node: Path, depth: int = 0, *, sys_root: Path = Path("/sys"),
                  dev_of: Callable = _majmin_of) -> set:
    if depth > 8:
        raise _Unknown()
    slaves = node / "slaves"
    kids = sorted(slaves.iterdir()) if slaves.is_dir() else []
    if kids:
        out: set = set()
        for k in kids:
            out |= _sysfs_leaves(k.resolve(), depth + 1, sys_root=sys_root, dev_of=dev_of)
        return out
    whole = node if node.parent.name == "block" else node.parent
    backing = whole / "loop" / "backing_file"
    if backing.exists():
        try:
            src = backing.read_text().strip()
        except OSError:
            raise _Unknown() from None
        mm = dev_of(src) if src else None
        if not mm:
            raise _Unknown()
        return _linux_disks(mm, sys_root, depth + 1, dev_of)
    return {whole.name}


def physical_disks(path) -> frozenset:
    """The physical disks holding `path` (empty when they cannot be told)."""
    if sys.platform == "darwin":
        return frozenset(_macos_physical_disks(_dev_node(path) or mount_point(Path(path))))
    if sys.platform.startswith("linux"):
        d = os.stat(path).st_dev
        return frozenset(_linux_physical_disks(f"{os.major(d)}:{os.minor(d)}"))
    return frozenset()


def _check_target(path: Path, *, data: Path, probe: Probe, device: Callable[[Path], int],
                  home: Optional[Path], env: Optional[dict] = None) -> tuple[str, int]:
    path = Path(os.path.abspath(os.path.expanduser(str(path))))
    if not path.is_dir():
        raise BackupError(f"{path} is not a folder (is the disk attached?)")
    real = path.resolve()
    if icloud_synced(path, home) or icloud_synced(real, home) or _image_in_icloud(real, home):
        raise BackupError(f"{path} is under an iCloud-synced folder; keys must not sync to iCloud. "
                          f"Use a folder on an encrypted disk")
    ok, why = probe(real)
    if not ok:
        raise BackupError(f"{path}: {why}")
    return why, apart(path, real, data=data, device=device, env=env)


def _image_in_icloud(real: Path, home: Optional[Path] = None) -> bool:
    """Is `real` on an attached disk image whose file sits in an iCloud-synced folder?"""
    if sys.platform != "darwin":
        return False
    img = _image_for(_dev_node(real) or "")
    file = str((img or {}).get("image-path") or "")
    return bool(file) and (icloud_synced(Path(file), home) or icloud_synced(Path(file).resolve(), home))


def apart(path: Path, real: Path, *, data: Path, device: Callable[[Path], int] = _dev, env: Optional[dict] = None) -> int:
    """The device `real` is on, when it is on another physical disk than the data and every custody source; else BackupError."""
    try:
        dev, data_dev = device(real), device(Path(data))
        mine, theirs = physical_disks(real), physical_disks(Path(data))
    except OSError as e:
        raise BackupError(f"{path}: arann cannot tell which disk it is on ({e.strerror}); refused") from None
    if dev == data_dev:
        raise BackupError(f"{path} is on the same volume as the deployment's data; a backup must survive "
                          f"losing this disk. Use another (encrypted) disk")
    if not mine or not theirs:
        raise BackupError(f"{path}: arann cannot tell which physical disk holds it or the deployment's data; "
                          f"refused")
    if mine & theirs:
        raise BackupError(f"{path} is on the same physical disk as the deployment's data "
                          f"({', '.join(sorted(mine & theirs))}); a backup must survive losing this disk. Use "
                          f"another (encrypted) disk")
    # and not on the disk of anything it copies: the key vault, the operator vault, a recorded keyring (a USB
    # stick holding the vault must not also hold its only backup)
    try:
        sources = custody_parts(Path(data), env)
    except BackupError:
        sources = []                 # a custody problem (a dangling link): `now` refuses it with its sentence
    for part in sources:
        if not part.source.exists():
            continue
        try:
            src_disks = physical_disks(part.source)
        except OSError as e:
            raise BackupError(f"{path}: arann cannot tell which disk holds {part.label} ({e.strerror}); "
                              f"refused") from None
        if not src_disks:
            raise BackupError(f"{path}: arann cannot tell which physical disk holds {part.label}; refused")
        if mine & src_disks:
            raise BackupError(f"{path} is on the same physical disk as {part.label} ({part.source}); a backup "
                              f"must survive losing that disk. Use another (encrypted) disk")
    return dev


def check_target(path: Path, *, data: Path, probe: Probe = os_probe, device: Callable[[Path], int] = _dev,
                 home: Optional[Path] = None, env: Optional[dict] = None) -> str:
    """The reason a target is acceptable, or BackupError with the reason it is not: a folder, not iCloud,
    encrypted, on another volume AND another physical disk than the data and every custody source."""
    return _check_target(path, data=data, probe=probe, device=device, home=home, env=env)[0]


# ---- the record ----------------------------------------------------------------------------------------

def backup_dir(data: Path) -> Path:
    return Path(data) / "backup"


def _backup_folder(data: Path) -> Path:
    """<data>/backup, made if needed, but never <data> itself: a backup running while `arann delete` removes
    the deployment must not bring its folder back."""
    d = backup_dir(data)
    if not Path(data).is_dir():
        raise BackupError(f"{data} is not there (the deployment was deleted?); nothing was written")
    d.mkdir(exist_ok=True)
    os.chmod(d, 0o700)
    return d


def _read_json(p: Path) -> Optional[dict]:
    try:
        v = json.loads(p.read_text())
        return v if isinstance(v, dict) else None
    except (OSError, ValueError):
        return None


def _fsync(fd: int) -> None:
    os.fsync(fd)


def _sync_dir(p: Path) -> None:
    """fsync a folder, so the names in it (a new file, a rename) are on the disk."""
    fd = os.open(p, os.O_RDONLY)
    try:
        _fsync(fd)
    except OSError:
        pass                                   # a filesystem that cannot sync a folder: nothing more to do
    finally:
        os.close(fd)


def _full_sync(p: Path) -> None:
    """macOS: fsync leaves data in the drive's cache; F_FULLFSYNC flushes it (once, for the whole copy)."""
    try:
        import fcntl
        if hasattr(fcntl, "F_FULLFSYNC"):
            fd = os.open(p, os.O_RDONLY)
            try:
                fcntl.fcntl(fd, fcntl.F_FULLFSYNC)
            except OSError:
                pass
            finally:
                os.close(fd)
    except ImportError:
        pass


def _write_json(p: Path, obj: dict) -> None:
    p.parent.mkdir(exist_ok=True)              # not <data> itself: a deleted deployment stays deleted
    os.chmod(p.parent, 0o700)
    fd, tmp = tempfile.mkstemp(prefix=f".{p.name}.", suffix=".tmp", dir=p.parent)    # 0600, its own name
    try:
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(obj, indent=2) + "\n")
            f.flush()
            _fsync(f.fileno())
        os.replace(tmp, p)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    _sync_dir(p.parent)


class _RunLock:
    def __init__(self, fd: int):
        self.fd = fd

    def release(self) -> None:
        if self.fd is not None:
            os.close(self.fd)              # closing lets go of the flock
            self.fd = None


def hold_run_lock(data: Path, deployment: str, tries: int = 20) -> _RunLock:
    """One `backup now` (or `delete`) at a time per deployment (they would share last.json and retention). A
    flock: the kernel lets go of it when the process dies, so nothing is left to clean up. Tried for about a
    second: a `status` takes it shared for an instant (run_in_progress), and that must not refuse a backup."""
    p = _backup_folder(data) / "now.lock"
    fd = os.open(p, os.O_RDWR | os.O_CREAT | getattr(os, "O_CLOEXEC", 0), 0o600)
    for i in range(tries):
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return _RunLock(fd)
        except BlockingIOError:
            if i < tries - 1:
                time.sleep(0.05)
    os.close(fd)
    raise BackupError(f"another backup of {deployment} is running now; try again when it is done")


def run_in_progress(data: Path) -> bool:
    """A `backup now` holds now.lock (its stage folder on the target is its own, not a dead run's)."""
    try:
        fd = os.open(backup_dir(data) / "now.lock", os.O_RDONLY | getattr(os, "O_CLOEXEC", 0))
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return False
    except BlockingIOError:
        return True
    finally:
        os.close(fd)


def read_target(data: Path) -> Optional[Path]:
    rec = _read_json(backup_dir(data) / "target.json")
    return Path(rec["path"]) if rec and isinstance(rec.get("path"), str) else None


def read_box(data: Path) -> Optional[dict]:
    """The locked box the target is in (`checklistrun.locked_box`): `{image, volume}`, or None when it is in none."""
    rec, target = _read_json(backup_dir(data) / "box.json"), read_target(data)
    ok = rec and target and all(isinstance(rec.get(k), str) for k in ("image", "volume")) and rec["volume"] == str(target)
    return {"image": rec["image"], "volume": rec["volume"]} if ok else None


def note_box(data: Path, image: Path, volume: Path) -> None:
    _write_json(_backup_folder(data) / "box.json", {"image": str(image), "volume": str(volume)})


def box_open(image: Path, volume: Path) -> bool:
    """Is the disk mounted at `volume` the image file `image`?"""
    for im in _hdiutil_images() or []:
        if any(isinstance(e, dict) and e.get("mount-point") == str(volume) for e in im.get("system-entities") or []):
            with contextlib.suppress(OSError):
                return os.path.samefile(str(im.get("image-path")), image)
    return False


def set_target(path: Path, *, data: Path, probe: Probe = os_probe, device: Callable[[Path], int] = _dev,
               home: Optional[Path] = None, clock: Callable[[], float] = time.time,
               env: Optional[dict] = None) -> dict:
    why = check_target(path, data=data, probe=probe, device=device, home=home, env=env)
    p = Path(os.path.abspath(os.path.expanduser(str(path))))
    rec = {"path": str(p), "why": why, "set_at": _iso(clock())}
    _write_json(backup_dir(data) / "target.json", rec)
    return rec


def preflight(*, data: Path, deployment: str, probe: Probe = os_probe, device: Callable[[Path], int] = _dev,
              home: Optional[Path] = None, env: Optional[dict] = None) -> tuple[Path, int]:
    """(target, its device), checked now (attached, encrypted, not iCloud, not this disk): run before anything
    else. The device is what `deployment_dir` holds the write to."""
    target = read_target(data)
    if target is None:
        raise BackupError(f"no backup target yet: arann backup {deployment} target <folder on an encrypted disk>")
    box = read_box(data)
    if box and not Path(target).is_dir():
        raise BackupError(f"your locked box ({Path(box['image']).name}) is closed. Attach the disk it is on and run: "
                          f"arann install {deployment} keys-backup")
    _why, dev = _check_target(target, data=data, probe=probe, device=device, home=home, env=env)
    return target, dev


def _iso(t: float) -> str:
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).isoformat(timespec="seconds")


def _stamp(t: float) -> str:
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


# ---- now -----------------------------------------------------------------------------------------------

def _copy_hashed(src: Path, dst: Path) -> tuple[str, int]:
    """Copy src to dst (0600, fsynced), hashing exactly the bytes written."""
    h = hashlib.sha256()
    n = 0
    try:
        fi = open(src, "rb")
    except OSError as e:
        raise BackupError(f"{src} cannot be read ({e.strerror}); nothing was backed up") from None
    with fi:
        fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as fo:
            try:
                for chunk in iter(lambda: fi.read(1 << 20), b""):
                    fo.write(chunk)
                    h.update(chunk)
                    n += len(chunk)
            except OSError as e:
                raise BackupError(f"copying {src} failed ({e.strerror}); nothing was backed up") from None
            fo.flush()
            _fsync(fo.fileno())
    os.chmod(dst, 0o600)
    return h.hexdigest(), n


def _mkdirs(base: Path, rel_dir: str, made: set) -> Path:
    d = base
    for seg in [s for s in rel_dir.split("/") if s]:
        d = d / seg
        if d not in made:
            d.mkdir(mode=0o700)
            os.chmod(d, 0o700)
            made.add(d)
    return d


def snapshots(dep_dir: Path) -> list[Path]:
    if not dep_dir.is_dir():
        return []
    return sorted((p for p in dep_dir.iterdir() if p.is_dir() and not p.is_symlink() and STAMP.match(p.name)),
                  key=_stamp_key)


def _stamp_key(p: Path) -> tuple:
    """`…Z`, `…Z-2`, `…Z-10` in that order (the suffix numerically)."""
    base, _, n = p.name.partition("-")
    return base, int(n) if n.isdigit() else 1


def latest(dep_dir: Path) -> Optional[Path]:
    return latest_info(dep_dir)[0]


def latest_info(dep_dir: Path) -> tuple[Optional[Path], Optional[str]]:
    """(the backup `latest` names, None), or, when the pointer is missing or broken, (the newest backup, a
    sentence saying so)."""
    link = dep_dir / LATEST
    name = None
    try:
        if link.is_symlink():
            name = os.readlink(link).rstrip("/").split("/")[-1]
        elif link.is_file():
            name = link.read_text().strip()
    except OSError:
        name = None
    if name and STAMP.match(name) and (dep_dir / name).is_dir():
        return dep_dir / name, None
    snaps = snapshots(dep_dir)
    if not snaps:
        return None, None
    what = (f"the `latest` pointer is broken (it names {name!r}, which is not a backup here)" if name else
            "the `latest` pointer is broken or missing")
    return snaps[-1], f"{what}; the newest backup, {snaps[-1].name}, is used. The next `backup now` sets it again"


def _point_latest(dep_dir: Path, name: str) -> None:
    tmp = dep_dir / f".{LATEST}.{os.getpid()}.tmp"
    if tmp.is_symlink() or tmp.exists():
        tmp.unlink()
    try:
        os.symlink(name, tmp)
    except OSError:                       # a volume without symlinks: a one-line file names it instead
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(name + "\n")
            f.flush()
            _fsync(f.fileno())
    os.replace(tmp, dep_dir / LATEST)


def deployment_dir(target: Path, deployment: str, device: Callable[[Path], int] = _dev,
                   checked_dev: Optional[int] = None) -> Path:
    """`<target>/<deployment>`: a real folder on the checked disk. A link there, another volume mounted there,
    or another disk now at the target's path would lead the copy off the disk whose encryption was checked:
    the target and the folder must both be on `checked_dev`, the device seen when the target was checked."""
    dep = Path(target) / deployment
    if os.path.islink(dep):
        raise BackupError(f"{dep} is a link; arann writes backups only into a real folder on the checked disk. "
                          f"Remove the link")
    try:
        if checked_dev is not None and device(Path(target).resolve()) != checked_dev:
            raise BackupError(f"the disk at {target} changed since it was checked; nothing was copied")
        if not dep.exists():
            dep.mkdir(mode=0o700)
        elif not dep.is_dir():
            raise BackupError(f"{dep} is not a folder")
        os.chmod(dep, 0o700)
        want = checked_dev if checked_dev is not None else device(Path(target).resolve())
        if device(dep.resolve()) != want:
            raise BackupError(f"{dep} is on another volume than the checked target {target}; nothing was copied")
    except OSError as e:
        raise BackupError(f"{dep} cannot be checked ({e.strerror}); nothing was copied") from None
    return dep


def archive_identity(data: Path) -> dict:
    """Which archive this is, by what does not change: the chain's genesis (recorded at the first `up`), the
    raw chainspec it was founded with, the custodian. Hashes only (last.json and the MANIFEST hold no
    content of a custody file, not even the custodian's address)."""
    data = Path(data)
    try:
        genesis = (data / "chain" / "genesis-hash").read_text().strip() or None
    except OSError:
        genesis = None
    try:
        spec = _sha256_file(data / "chain" / "spec.raw.json")[0]
    except OSError:
        spec = None
    custodian = founding_record(data).get("custodian_addr")
    return {"genesis": genesis, "chainspec": spec,
            "custodian": hashlib.sha256(custodian.encode()).hexdigest()[:32] if isinstance(custodian, str) else None}


_IDENTITY_KEYS = ("genesis", "chainspec", "custodian")


def _shared_key(a: dict, b: dict) -> Optional[str]:
    """The strongest thing both know: the genesis, else the chainspec, else the custodian."""
    return next((k for k in _IDENTITY_KEYS if a.get(k) and b.get(k)), None)


def same_archive(a: dict, b: dict) -> Optional[bool]:
    """None when they share nothing (a backup from before arann recorded it)."""
    k = _shared_key(a, b)
    return None if k is None else a[k] == b[k]


def check_folder_archive(dep_dir: Path, ident: dict, deployment: str) -> None:
    """Two archives with the same deployment name would share <target>/<deployment>, and retention would then
    remove the other one's backups: a folder holding another archive's backups is refused."""
    for s in snapshots(dep_dir):
        other = (_read_json(s / MANIFEST) or {}).get("archive")
        if isinstance(other, dict) and same_archive(ident, other) is False:
            k = _shared_key(ident, other)
            raise BackupError(f"{dep_dir} holds the backups of another archive named {deployment} (its {k} is "
                              f"{str(other[k])[:18]}…, this one's {str(ident[k])[:18]}…). Nothing was copied and "
                              f"its backups are not touched. Back this archive up to another folder: arann backup "
                              f"{deployment} target <another folder on an encrypted disk>")


def _manifest_parts(man: dict) -> set:
    p = man.get("parts")
    if isinstance(p, dict):
        return {k for k, v in p.items() if v}
    files = man.get("files") if isinstance(man.get("files"), dict) else {}
    return {k.split("/", 1)[0] for k in files}


def _custody_paths(man: dict) -> set:
    """The custody files a backup holds, by path: not the data part (it churns), and of the operator vaults only
    the keys (their caches churn too)."""
    out = set()
    for dest in (man.get("files") or {}):
        part, _, rel = dest.partition("/")
        if part == "data":
            continue
        if part in ("operator-vault", "operator-vault-recorded") and not _operator_keys_only(rel):
            continue
        out.add(dest)
    return out


def stage_tag(ident: dict) -> str:
    """A short tag of this archive in its stage folders' names, from what does not change at the first `up`
    (the chainspec and the custodian; the genesis is recorded only then)."""
    return hashlib.sha256(f"{ident.get('chainspec')}|{ident.get('custodian')}".encode()).hexdigest()[:12]


def _partials(dep_dir: Path, tag: str) -> list[str]:
    """This archive's stage folders (`.<stamp>.<tag>.<random>.partial`) of runs that were interrupted."""
    try:
        return sorted(p.name for p in dep_dir.iterdir() if (mt := PARTIAL.match(p.name)) and mt.group(1) == tag
                      and p.is_dir() and not p.is_symlink())
    except OSError:
        return []


def _height_on_target(dep_dir: Path, genesis: Optional[str]) -> Optional[int]:
    """The finalized height of the NEWEST data backup of this genesis that recorded one (None: none known). Not
    the highest: after a rollback taken on purpose (--allow-older-chain) the daily runs compare with it, and
    the higher copy is kept by retention anyway."""
    if not genesis:
        return None
    for s in reversed(snapshots(dep_dir)):
        d = (_read_json(s / MANIFEST) or {}).get("data")
        if isinstance(d, dict) and d.get("genesis") == genesis and isinstance(d.get("finalized"), int):
            return d["finalized"]
    return None


def _retain(dep_dir: Path, keep: int, current: str, keep_data: int = DEFAULT_KEEP_DATA) -> tuple[list, list]:
    """Remove all but the last `keep`, and of the backups holding the data part (each a full copy of it) all but
    the last `keep_data`; never the current one, never the newest backup holding each part, and never the
    newest backup holding a custody FILE (by path) that no kept backup holds: a vault replaced by another one
    (same part name, other files) keeps its last copy however many backups follow. The last `keep_data` data
    backups always stay (custody-only runs between them do not count), and so do the newest, the highest
    (by finalized height) and the newest with a height (the one the height check compares with) of each
    genesis."""
    if keep_data < 1:
        raise BackupError("--keep-data must be at least 1")
    snaps = snapshots(dep_dir)
    mans = {s.name: _read_json(s / MANIFEST) or {} for s in snaps}
    with_data = [s.name for s in snaps if mans[s.name].get("has_data")]
    # the newest data backup of each chain (by genesis): chain/ wiped or set up again must not let the
    # newer copies push out the only copy of the earlier chain's database; and the one with the highest
    # finalized height of each (an at-rest copy records none, and must not push out a higher one)
    newest_of: dict = {}
    highest_of: dict = {}
    newest_with_height: dict = {}       # what the next run's height check compares with (_height_on_target)
    for n in with_data:
        d = mans[n].get("data")
        g = d.get("genesis") if isinstance(d, dict) else None
        newest_of[g] = n
        h = d.get("finalized") if isinstance(d, dict) else None
        if isinstance(h, int):
            newest_with_height[g] = n
            if g not in highest_of or h >= highest_of[g][0]:
                highest_of[g] = (h, n)
    last_of_chain = (set(newest_of.values()) | {n for _h, n in highest_of.values()}
                     | set(newest_with_height.values()))
    kept_data = set(with_data[-keep_data:])                # --keep-data N: the last N data backups, always
    drop_data = set(with_data) - kept_data - {current} - last_of_chain
    protect = {current} | {s.name for s in snaps[-keep:]} | last_of_chain | kept_data
    protect -= drop_data
    seen: set = set()
    for s in reversed(snaps):
        holds = _manifest_parts(mans[s.name])
        if holds - seen:
            protect.add(s.name)
            seen |= holds
    held: set = set()
    for name in protect:
        held |= _custody_paths(mans.get(name, {}))
    for s in reversed(snaps):
        if s.name in protect:
            continue
        mine = _custody_paths(mans[s.name])
        if mine - held:
            protect.add(s.name)
            held |= mine
    removed, not_removed = [], []
    old_ones = {s.name for s in snaps[:-keep]} | drop_data
    for old in snaps:
        if old.name in old_ones and old.name not in protect:
            shutil.rmtree(old, ignore_errors=True)
            (not_removed if os.path.lexists(old) else removed).append(old.name)
    return removed, not_removed


def now(*, data: Path, deployment: str, run_lock_held: bool = False, **kw) -> dict:
    """Copy the custody part (and, `with_data`, the data part: the caller holds the copy lock and nothing runs)
    to `<target>/<deployment>/<stamp>/`, check it, sync it, point `latest` at it, write
    `<data>/backup/last.json`, then keep the last `keep` (and the newest holding each part). Counts and places
    only in what it returns. `finalized()` is the chain's finalized height, read BEFORE the chain stopped.
    One run at a time per deployment (a flock); a disk that fails under it (full, an I/O error) is a sentence,
    not a traceback, and the half-made copy is removed.

    Custody is copied first. The data part is copied after it, or dropped with a reason in `data_error`
    (something in a data folder that cannot be read or is not a regular file, or not enough free space on the
    target), and the custody backup completes either way.

    `run_lock_held`: the caller took now.lock itself (hold_run_lock), before it stopped anything."""
    lock = None if run_lock_held else hold_run_lock(Path(data), deployment)
    try:
        return _now(data=Path(data), deployment=deployment, **kw)
    except OSError as e:
        where = f": {e.filename}" if e.filename else ""
        raise BackupError(f"writing the backup failed ({e.strerror or e}{where}); a half-made copy is removed, "
                          f"`latest` moves only after a full copy. Check the target disk and run it again") from None
    finally:
        if lock is not None:
            lock.release()


def _now(*, data: Path, deployment: str, env: Optional[dict] = None, keep: int = DEFAULT_KEEP,
         keep_data: int = DEFAULT_KEEP_DATA,
         probe: Probe = os_probe, device: Callable[[Path], int] = _dev, home: Optional[Path] = None,
         finalized: Callable[[], Optional[int]] = lambda: None, clock: Callable[[], float] = time.time,
         allow_missing: bool = False, allow_older_chain: bool = False, with_data: bool = False,
         local_services: Optional[Iterable[str]] = None,
         free: Callable[[Path], int] = lambda p: shutil.disk_usage(p).free,
         at_rest: Optional[Callable[[], Optional[str]]] = None) -> dict:
    """`at_rest()` (with the data part): asked after the data copy; a sentence back means something was live
    during it, and the data part is dropped with that reason."""
    if keep < 1:
        raise BackupError("--keep must be at least 1")
    if keep_data < 1:
        raise BackupError("--keep-data must be at least 1")
    target, checked_dev = preflight(data=data, deployment=deployment, probe=probe, device=device, home=home,
                                    env=env)
    parts = custody_parts(data, env)
    links: list = []
    items = custody_items(parts, links)
    if not items:
        raise BackupError("there is nothing to back up yet (no vault, keyring, secrets or founding record)")
    check_linked_disks(target, links)
    counts = _part_counts(items)
    prev = _read_json(backup_dir(data) / "last.json")
    # the entries as they are now, by path, to see what of the last backup is gone (no content is read twice:
    # the names alone decide it)
    now_keys = {_entry_key(it.part, it.rel): True for it in items if it.counts}
    problems = custody_problems(data=data, last=prev, parts=parts, counts=counts, entries=now_keys)
    if problems and not allow_missing:
        raise BackupError("; ".join(problems) + f"; nothing was copied and no backup was removed. If that is "
                          f"meant (a vault moved or retired for good): arann backup {deployment} now "
                          f"--allow-missing")
    custody_counts = counts

    dep_dir = deployment_dir(target, deployment, device, checked_dev)
    ident = archive_identity(data)
    check_folder_archive(dep_dir, ident, deployment)
    # this run holds now.lock, so a stage folder here is a dead run's (killed mid-copy): it goes
    removed_partial = _partials(dep_dir, stage_tag(ident))
    for n in removed_partial:
        shutil.rmtree(dep_dir / n, ignore_errors=True)
    try:
        fin = finalized()
    except Exception:  # noqa: BLE001 — a chain that does not answer is simply not recorded
        fin = None
    data_error: Optional[str] = None
    ditems: list[Item] = []
    if with_data:
        try:
            gone = data_gone(data, local_services, prev)
            if gone and not allow_missing:
                raise BackupError("; ".join(f"{label} ({_short(name)}) was in the last data backup and is gone now"
                                            for name, label in gone)
                                  + f". If that is meant: arann backup {deployment} now --data --allow-missing")
            ahead = _height_on_target(dep_dir, ident.get("genesis"))
            if isinstance(fin, int) and ahead is not None and fin < ahead and not allow_older_chain:
                raise BackupError(f"the chain's finalized height ({fin}) is below the last data backup's of the "
                                  f"same genesis ({ahead}): chain/ looks restored or rolled back (the higher copy is "
                                  f"kept either way). If going back is meant: arann backup {deployment} now --data "
                                  f"--allow-older-chain")
            dparts = data_parts(data, local_services)
            dlinks: list = []
            ditems = custody_items(dparts, dlinks)
            # the data folders' own disks too (an object store linked onto the target's disk)
            check_linked_disks(target, [(p.label, p.source) for p in dparts] + dlinks)
            need = sum(os.stat(it.src).st_size for it in ditems + items)
            room = free(dep_dir)
            margin = DATA_SPACE_MARGIN + need // 20
            if need + margin > room:
                data_error = (f"not enough free space on the target for the data part: it needs "
                              f"{need + margin:,} bytes (with a margin), {room:,} are free")
        except BackupError as e:
            data_error = str(e)
        except OSError as e:
            data_error = f"a data folder cannot be read ({e.strerror}: {e.filename})"
        if data_error:
            ditems = []

    t = clock()
    stage = Path(tempfile.mkdtemp(prefix=f".{_stamp(t)}.{stage_tag(ident)}.", suffix=".partial", dir=dep_dir))
    try:
        os.chmod(stage, 0o700)
        made: set = set()
        files, rows = {}, []
        for it in items:                                  # custody first
            rel_dir, _, fn = it.dest.rpartition("/")
            sha, n = _copy_hashed(it.src, _mkdirs(stage, rel_dir, made) / fn)
            files[it.dest] = {"sha256": sha, "size": n}
            if it.counts:
                rows.append((it.part, it.rel, n, sha))
        try:
            for it in ditems:                             # then the data part, or none of it
                rel_dir, _, fn = it.dest.rpartition("/")
                sha, n = _copy_hashed(it.src, _mkdirs(stage, rel_dir, made) / fn)
                files[it.dest] = {"sha256": sha, "size": n}
            if ditems and at_rest is not None:
                live = at_rest()                          # read again AFTER the copy: was it at rest all along?
                if live:
                    raise BackupError(live)
        except (BackupError, OSError) as e:
            data_error = (str(e) if isinstance(e, BackupError) else
                          f"a data file could not be copied ({e.strerror}: {e.filename})")
            shutil.rmtree(stage / "data", ignore_errors=True)
            files = {k: v for k, v in files.items() if not k.startswith("data/")}
            made = {d for d in made if d.is_dir()}
            ditems = []
        items = items + ditems
        counts = _part_counts(items)
        has_data = bool(ditems)
        size = sum(f["size"] for f in files.values())
        fp, entries = fingerprint_of(rows)
        manifest = {"format": 1, "kind": "arann backup", "deployment": deployment, "created": _iso(t),
                    "fingerprint": fp, "archive": ident, "has_data": has_data,
                    "data": {"genesis": ident.get("genesis"), "finalized": fin} if has_data else None,
                    "parts": counts, "files": files}
        fd = os.open(stage / MANIFEST, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
            f.flush()
            _fsync(f.fileno())
        bad = verify_dir(stage)["problems"]
        if bad:
            raise BackupError(f"the copy does not match what was read ({len(bad)} file(s)); nothing was kept")
        for d in sorted(made, key=lambda p: len(p.parts), reverse=True):
            _sync_dir(d)
        _sync_dir(stage)
        i = 1
        name = _stamp(t)
        while (dep_dir / name).exists():
            i += 1
            name = f"{_stamp(t)}-{i}"
        os.rename(stage, dep_dir / name)
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)
        raise
    _sync_dir(dep_dir)
    _full_sync(dep_dir)                  # the copy is on the disk (not only in its cache) before `latest` moves
    _point_latest(dep_dir, name)
    _sync_dir(dep_dir)
    dsize = sum(files[it.dest]["size"] for it in ditems)
    carried = (prev or {}).get("data")
    data_rec = ({"when": _iso(t), "at": t, "snapshot": name, "genesis": ident.get("genesis"),
                 "finalized": fin, "files": len(ditems),
                 "bytes": dsize, "parts": sorted({it.part for it in ditems})}
                if has_data else (carried if isinstance(carried, dict)
                                  and (prev or {}).get("target") == str(target) else None))
    # "parts" is the CUSTODY parts only: a custody-only run must not count the data folders as gone
    last = {"when": _iso(t), "at": t, "target": str(target), "snapshot": name, "fingerprint": fp,
            "entries": entries, "files": len(files), "bytes": size, "parts": custody_counts, "finalized": fin,
            "archive": ident, "data": data_rec}
    _write_json(backup_dir(data) / "last.json", last)
    removed, not_removed = _retain(dep_dir, keep, name, keep_data)
    return {"deployment": deployment, "snapshot": str(dep_dir / name), "files": len(files), "bytes": size,
            "parts": counts, "missing": [p.label for p in parts if not p.source.exists()],
            "allowed_missing": problems, "with_data": has_data, "data_bytes": dsize, "data_error": data_error,
            "removed": removed, "not_removed": not_removed, "removed_partial": removed_partial,
            "kept": len(snapshots(dep_dir)), "finalized": fin}


# ---- verify --------------------------------------------------------------------------------------------

def verify_dir(snap: Path) -> dict:
    """Re-hash every file of a backup against its MANIFEST: {files, problems} (problems name paths only)."""
    snap = Path(snap)
    man = _read_json(snap / MANIFEST)
    if not man or not isinstance(man.get("files"), dict):
        return {"snapshot": str(snap), "files": 0, "problems": [f"{MANIFEST} is missing or unreadable"]}
    problems = []
    listed = man["files"]
    for rel, want in sorted(listed.items()):
        p = snap / rel
        segs = rel.split("/")
        # an absolute key (or an empty first segment) would name a file outside the backup
        if os.path.isabs(rel) or not segs[0] or ".." in segs:
            problems.append(f"{rel}: not inside the backup")
            continue
        # no link anywhere on the way: a linked FOLDER inside the backup would hash files outside it
        if not p.is_file() or any((snap / "/".join(segs[:i])).is_symlink() for i in range(1, len(segs) + 1)):
            problems.append(f"{rel}: missing")
            continue
        try:
            sha, n = _sha256_file(p)
        except OSError:
            problems.append(f"{rel}: cannot be read")
            continue
        if sha != want.get("sha256") or n != want.get("size"):
            problems.append(f"{rel}: hash differs")
    for dirpath, _dirs, fns in os.walk(snap, onerror=lambda e: problems.append(f"{e.filename}: cannot be read")):
        for fn in fns:
            rel = (Path(dirpath) / fn).relative_to(snap).as_posix()
            if rel != MANIFEST and rel not in listed:
                problems.append(f"{rel}: not in the manifest")
    return {"snapshot": str(snap), "files": len(listed), "problems": problems,
            "fingerprint": man.get("fingerprint")}


def verify(*, data: Path, deployment: str) -> dict:
    target = read_target(data)
    if target is None:
        raise BackupError(f"no backup target yet: arann backup {deployment} target <folder>")
    snap, note = latest_info(target / deployment)
    if snap is None:
        raise BackupError(f"no backup of {deployment} on {target} (is the disk attached?)")
    out = verify_dir(snap)
    out["ok"] = not out["problems"]
    out["note"] = note
    # the data backup status calls fresh is last.data.snapshot, which need not be `latest` (a custody-only
    # run moves `latest` on): it is re-hashed too
    rec = (_read_json(backup_dir(data) / "last.json") or {}).get("data")
    ds = rec.get("snapshot") if isinstance(rec, dict) else None
    if isinstance(ds, str) and STAMP.match(ds) and ds != snap.name:
        dsnap = target / deployment / ds
        dv = verify_dir(dsnap) if dsnap.is_dir() else {
            "snapshot": str(dsnap), "files": 0, "problems": [f"the data backup {ds} is not on the target any more"]}
        out["data_snapshot"] = dv
        out["ok"] = out["ok"] and not dv["problems"]
    elif isinstance(ds, str) and ds == snap.name:
        out["data_snapshot"] = {"snapshot": out["snapshot"], "files": out["files"], "problems": out["problems"]}
    return out


# ---- status --------------------------------------------------------------------------------------------

_PART_LABEL = {"vault": "key vault", "operator-vault": "operator vault", "keys": "book keyring",
               "secrets": "secrets", "founding": "founding.json", "chainspec": "chainspec", "manifest": "manifest",
               "vault-recorded": "recorded key vault", "operator-vault-recorded": "recorded operator vault"}


def _short_label(part: str) -> str:
    if part.startswith("node/"):
        return "node keys"
    if part.startswith("recorded-keyring-"):
        return "recorded keyrings"
    return _PART_LABEL.get(part, part)


def _differ(old: dict, new: dict) -> dict:
    by_part: dict = {}
    for k in set(old) | set(new):
        if old.get(k) != new.get(k):
            part = _short_label(k.split(":", 1)[0])
            by_part[part] = by_part.get(part, 0) + 1
    return by_part


def _data_state(*, data: Path, deployment: str, last: Optional[dict], target: Optional[Path], now_t: float,
                finalized: Callable[[], Optional[int]], local_services: Optional[Iterable[str]]) -> dict:
    """The data part: none (nothing here to copy), needed, fresh, or stale (older than 24h, gone from an attached
    target, or the chain more than MAX_LAG blocks past the finalized height the last data backup recorded)."""
    from .backupcheck import MAX_LAG
    parts_here = data_parts(data, local_services)
    here = [p.name for p in parts_here]
    gone = data_gone(data, local_services, last)
    if not here and not gone:
        return {"state": "none", "reasons": [], "parts": []}
    d = (last or {}).get("data") if isinstance((last or {}).get("data"), dict) else None
    if not d:
        return {"state": "needed", "parts": here, "reasons": [
            f"the data part (chain, object store, datastore) has not been backed up yet: "
            f"arann backup {deployment} now --data (add --stop if it runs)"]}
    reasons = [f"{label} ({_short(name)}) was in the last data backup and is gone now" for name, label in gone]
    held = set(d.get("parts") or [])
    for p in parts_here:
        if not p.source.exists():
            reasons.append(f"{p.label} ({_short(p.name)}) is a link that points nowhere "
                           f"({os.readlink(p.source) if p.source.is_symlink() else p.source}); "
                           f"is its disk attached?")
        elif p.name not in held and _holds_files(p.source):
            reasons.append(f"{p.label} ({_short(p.name)}) holds files but was not in the last data backup")
    at = d.get("at")
    if isinstance(at, (int, float)) and now_t - at > MAX_AGE_S:
        reasons.append(f"the data part is older than 24h ({int((now_t - at) // 3600)} h)")
    snap = d.get("snapshot")
    if target and target.is_dir() and isinstance(snap, str) and not (target / deployment / snap / MANIFEST).is_file():
        reasons.append(f"the last data backup ({snap}) is not on the target any more")
    try:
        fin = finalized()
    except Exception:  # noqa: BLE001 — a chain that does not answer is not compared
        fin = None
    then = d.get("finalized")
    if isinstance(fin, int) and isinstance(then, int) and fin - then > MAX_LAG:
        reasons.append(f"the chain is {fin - then:,} blocks past the last data backup (block {then:,}; "
                       f"more than {MAX_LAG:,})")
    return {"state": "stale" if reasons else "fresh", "reasons": reasons, "parts": here,
            "when": d.get("when"), "finalized": then, "finalized_now": fin, "snapshot": snap}


def status(*, data: Path, deployment: str, env: Optional[dict] = None,
           clock: Callable[[], float] = time.time, data_check: Optional[Callable[[], tuple]] = None,
           finalized: Callable[[], Optional[int]] = lambda: None,
           local_services: Optional[Iterable[str]] = None) -> dict:
    """{state: needed|fresh|stale, reasons, data, chain_tap, ...}. The state covers custody AND the data part;
    `data_check()` → (ok, why) of the shelf's chain tap (backupcheck), reported apart as `chain_tap`."""
    data = Path(data)
    target = read_target(data)
    last = _read_json(backup_dir(data) / "last.json")
    try:
        cur, unreadable = custody_now(data, env), None
    except BackupError as e:
        cur, unreadable = None, str(e)
    out = {"deployment": deployment, "target": str(target) if target else None,
           "target_present": bool(target and target.is_dir()),
           "custody_files": cur["files"] if cur else None, "custody_bytes": cur["bytes"] if cur else None,
           "missing": cur["missing"] if cur else [], "last": None, "reasons": []}
    reasons = []
    if unreadable:
        reasons.append(f"custody cannot be read: {unreadable}")
    if cur:
        # the same refusals `now` makes: a vault that cannot be found, a part gone, another vault in its place
        reasons += custody_problems(data=data, last=last, parts=cur["part_objs"], counts=cur["parts"],
                                    entries=cur["entries"])
    if not last or not isinstance(last.get("fingerprint"), str):
        out["state"] = "needed"
        out["reasons"] = reasons + ["no backup yet" if target else "no backup yet, and no target: arann backup "
                                    f"{deployment} target <folder on an encrypted disk>"]
    else:
        out["last"] = {k: last.get(k) for k in ("when", "target", "snapshot", "files", "bytes", "finalized")}
        if cur:
            if last["fingerprint"] != cur["fingerprint"]:
                diff = _differ(last.get("entries") or {}, cur["entries"])
                n = sum(diff.values())
                where = ", ".join(f"{p} {c}" for p, c in sorted(diff.items()))
                files = "1 file differs" if n == 1 else f"{n} files differ"
                reasons.append(f"custody changed since the last backup: {files}" + (f" ({where})" if where else ""))
        at = last.get("at")
        if isinstance(at, (int, float)):
            age = clock() - at
            out["last"]["age_s"] = int(max(0, age))
            if age > MAX_AGE_S:
                reasons.append(f"older than 24h ({int(age // 3600)} h)")
        if target is None:
            # `now` and `verify` refuse without it, so the last backup cannot be checked or repeated
            reasons.append(f"the backup target is not recorded any more ({backup_dir(data) / 'target.json'} is "
                           f"gone or unreadable); set it again: arann backup {deployment} target <folder>")
        elif last.get("target") != str(target):
            reasons.append("the target changed since the last backup")
        elif target and not target.is_dir():
            reasons.append(f"not verified: the target is not attached ({target}); attach it to check the "
                           f"last backup is there")
        elif target and isinstance(last.get("snapshot"), str) \
                and not (target / deployment / last["snapshot"] / MANIFEST).is_file():
            reasons.append(f"the last backup ({last['snapshot']}) is not on the target any more")
        if target and target.is_dir():
            _snap, note = latest_info(target / deployment)
            if note:
                reasons.append(note)
            # a running `now` holds now.lock: its stage is not a dead run's
            dead = [] if run_in_progress(data) else _partials(target / deployment, stage_tag(archive_identity(data)))
            if dead:
                reasons.append(f"a half-made backup from an interrupted run is on the target ({', '.join(dead)}); "
                               f"the next `backup now` removes it")
    out["data"] = _data_state(data=data, deployment=deployment, last=last, target=target, now_t=clock(),
                              finalized=finalized, local_services=local_services)
    if out.get("state") != "needed":            # no backup at all is "needed", whatever the data part says
        reasons += out["data"]["reasons"]
        out["state"] = "stale" if reasons else "fresh"
        out["reasons"] = reasons
    from .backupdrill import last_drill
    drill = last_drill(data)
    if drill:
        # tied to the backup it drilled: a drill of an older snapshot says nothing about the current one
        current = {(last or {}).get("snapshot"), ((last or {}).get("data") or {}).get("snapshot")} - {None}
        drill["current"] = drill.get("snapshot") in current
        out["drill"] = drill
        if not drill["current"]:
            out["drill_note"] = "the current backup has not been restore-drilled: arann backup " + deployment + " drill"
        if drill.get("ok") is False and drill["current"] and out.get("state") != "needed":
            out["reasons"].append(f"the last restore drill FAILED ({', '.join(drill.get('failed') or [])}): "
                                  f"arann backup {deployment} drill")
            out["state"] = "stale"
    if data_check is not None:
        try:
            ok, why = data_check()
        except Exception as e:  # noqa: BLE001 — reported, never fatal
            ok, why = False, f"the chain tap could not be checked ({type(e).__name__})"
        out["chain_tap"] = {"ok": bool(ok), "why": why}
    return out
