"""SA10: `arann tenant-env add | credential`: make a tenant archive's environment folder on this machine, and take the
agent's read credential (a console API key holding the `agent-inbox:read` capability, kept in `vault/agent-inbox-read.key`) at a
HIDDEN prompt (docs/design/archive-setup-and-local-custodian.md §5B, §6D; Q45 and Q48 decided 2026-12-15).

`add` validates EVERYTHING first (a name from the person's own ports file, tenant URL, the person's public address, the root),
then, under a lock, records a claim for the archive (one environment per archive across roots), and creates the 0700 folder
(built as `.partial-<random>`, renamed into place), the 0700 `vault/` (left empty) and the 0600 `environment.json` sidecar
(O_EXCL). The port is the archive's entry in the person's own `<ARANN_HOME>/_arann/tenant-ports.json` (outside the repository, so no tenant is named here; with ARANN_HOME unset that is ~/.mnem-archivist/_arann/tenant-ports.json); an archive without one is refused. Any failure part way removes
what this call made and takes the claim back, so there is never a half environment. It never touches an existing folder. It
makes no key: the person's identity is made by the Room (Q48) and only its PUBLIC address is given here.

`enter_credential` reads the key with `getpass` (no echo), only from a real terminal (so never from a pipe, an argument or
chat), checks it is key-shaped, and writes it 0600 in `vault/` without ever printing it. It refuses to replace an existing
credential unless told. There is no flag that carries a key."""
from __future__ import annotations

import fcntl
import getpass as _getpass
import json
import os
import re
import secrets
import shutil
import stat
import sys
import warnings
from pathlib import Path
from typing import Any, Callable, Optional

from . import custodian_task as _task
from .custenv import _fsync_dir
from . import tenantenv as T

CREDENTIAL_FILE = "agent-inbox-read.key"
#: THE PORTS FILE: the person's own, `<ARANN_HOME>/_arann/tenant-ports.json`, one port per tenant archive. It is NOT in the
#: repository (the code names no tenant): an archive that is not in it gets no environment (no port is invented, there is no
#: default table), and a missing file is refused with how to create it. Format (names here are invented):
EXAMPLE = '{"acme-archive": 8401, "widgets": 8402}'
#: where the file is when ARANN_HOME is not set (ARANN_HOME defaults to ~/.mnem-archivist, as `arann` itself does)
DEFAULT_PORTS_PATH_TEXT = "~/.mnem-archivist/_arann/tenant-ports.json"
PORTS_FILE = "tenant-ports.json"
PORT_MIN, PORT_MAX = 1024, 65535
_MAX_PORTS_FILE = 16 * 1024
_KEY_RE = re.compile(r"mnk_[A-Za-z0-9_-]{4,64}\.[A-Za-z0-9_-]{8,128}")


class AddError(ValueError):
    """A refusal. The message names what is wrong and never a key."""


def _check_name(name: Any) -> str:
    if not isinstance(name, str) or not T.valid_archive(name) or name in _task._NOT_AN_ARCHIVE:
        raise AddError("the environment name must be a real archive name (lowercase letters, digits and hyphens, 3 to 40 characters)")
    return name


def _sidecar(folder: str, name: str, tenant_url: str, address: str, port: int, now: str) -> dict:
    return {"schema": T.SCHEMA, "kind": T.KIND, "address": address, "archive": name, "folder": folder, "port": port,
            "tenant_url": tenant_url, "principal_book": None, "genesis": None, "last_seen": now, "package_fingerprint": None}


def _write_sidecar(folder: str, sc: dict) -> None:
    fd = os.open(os.path.join(folder, T.SIDECAR), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as f:
            fd = -1
            f.write(json.dumps(sc, indent=2) + "\n")
            f.flush()
            os.fsync(f.fileno())
    finally:
        if fd != -1:
            os.close(fd)


def _check_root(root: str) -> str:
    try:
        st = os.lstat(root)
    except OSError:
        raise AddError("the root folder does not exist") from None
    if not stat.S_ISDIR(st.st_mode):
        raise AddError("the root must be a plain folder (not a link)")
    if st.st_uid != os.geteuid():
        raise AddError("the root folder is not ours")
    if stat.S_IMODE(st.st_mode) & 0o022:
        raise AddError("the root folder can be written by others (group or world); tighten it first")
    return os.path.realpath(root)


def ports_path(home: Path) -> str:
    return os.path.join(str(home), "_arann", PORTS_FILE)


def _missing_message(path: str) -> str:
    return (f"no tenant ports file at {path} (by default {DEFAULT_PORTS_PATH_TEXT}, under ARANN_HOME). Create it (mode 0600) "
            f"with one port ({PORT_MIN} to {PORT_MAX}) per archive, for example {EXAMPLE}")


def _no_duplicate_keys(pairs: list) -> dict:
    out: dict = {}
    for k, v in pairs:
        if k in out:
            raise ValueError("a repeated key")
        out[k] = v
    return out


def load_ports(home: Path) -> dict:
    """The person's ports file as {archive: port}, or AddError. The folder and the file are opened without following a link and
    judged on the open handle: ours, mode 0600 or 0400 (nothing for group or others), one hard link, a regular file, at most
    16 KiB; strict JSON (a repeated key is refused, not "last one wins"); names real archive names; ports ints in range; no two
    archives on one port. Errors never echo a value from the file; only the unknown-archive message lists the archive NAMES in it (the person's own file, shown to the person)."""
    path = ports_path(home)
    d = os.path.dirname(path)
    try:
        dst = os.lstat(d)
    except FileNotFoundError:
        raise AddError(_missing_message(path)) from None
    if not stat.S_ISDIR(dst.st_mode) or dst.st_uid != os.geteuid() or stat.S_IMODE(dst.st_mode) & 0o022:
        raise AddError(f"{d} must be a plain folder of ours that others cannot write")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        raise AddError(_missing_message(path)) from None
    except OSError:
        raise AddError(f"{path} cannot be opened (is it a link?)") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_nlink != 1:
            raise AddError(f"{path} must be a plain file of ours with one link")
        if stat.S_IMODE(st.st_mode) not in (0o600, 0o400):
            raise AddError(f"{path} must be mode 0600 (or 0400): it holds the person's port assignments")
        if st.st_size > _MAX_PORTS_FILE:
            raise AddError(f"{path} is too large")
        data = os.read(fd, _MAX_PORTS_FILE + 1)
    finally:
        os.close(fd)
    try:
        doc = json.loads(data.decode("utf-8"), object_pairs_hook=_no_duplicate_keys)
    except (ValueError, UnicodeDecodeError):
        raise AddError(f"{path} is not strict JSON (a repeated key is refused). {_missing_message(path)}") from None
    if not isinstance(doc, dict) or not doc:
        raise AddError(f"{path} must be a JSON object of archive to port. {_missing_message(path)}")
    for k, v in doc.items():
        if not isinstance(k, str) or not T.valid_archive(k) or k in _task._NOT_AN_ARCHIVE:
            raise AddError(f"{path} has a key that is not an archive name")
        if type(v) is not int or not PORT_MIN <= v <= PORT_MAX:
            raise AddError(f"{path}: every port must be a whole number from {PORT_MIN} to {PORT_MAX}")
    if len(set(doc.values())) != len(doc):
        raise AddError(f"{path} gives one port to two archives")
    return doc


def _port_for(name: str, home: Path) -> int:
    table = load_ports(home)
    if name not in table:
        raise AddError(f"no assigned port for {name!r} in {ports_path(home)}; the archives with one are: "
                       f"{', '.join(sorted(table))}. Ports are never invented: add the archive to that file")
    return table[name]


def _claims_dir(home: Path) -> str:
    d = os.path.join(str(home), "_arann")
    os.makedirs(d, mode=0o700, exist_ok=True)
    if stat.S_IMODE(os.lstat(d).st_mode) != 0o700:
        os.chmod(d, 0o700)
    return d


def _read_claims(path: str) -> dict:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return {}
    except OSError:
        raise AddError("the environment claims file cannot be opened (a link?)") from None
    with os.fdopen(fd) as f:
        try:
            doc = json.load(f)
        except ValueError:
            raise AddError("the environment claims file is not readable; it is not reset, fix or remove it") from None
    if not isinstance(doc, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in doc.items()):
        raise AddError("the environment claims file is not the expected shape; it is not reset")
    return doc


def _write_claims(path: str, doc: dict) -> None:
    tmp = f"{path}.{secrets.token_hex(8)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as f:
            fd = -1
            f.write(json.dumps(doc, indent=2, sort_keys=True) + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        _fsync_dir(os.path.dirname(path))
    finally:
        if fd != -1:
            os.close(fd)
        if os.path.lexists(tmp):
            os.unlink(tmp)


def add(root: str, name: str, *, tenant_url: str, address: str, home: Path, now: str) -> dict:
    """Make `<root>/<name>/` (0700) with an empty 0700 `vault/` and the sidecar. Returns {folder, port, archive}.

    The port is the archive's entry in the person's ports file (an archive without one is refused). Built in a sibling
    `.partial-<random>` folder (0700) and RENAMED into place last, the parent synced, so a killed run leaves no half
    environment under the real name. One environment per archive name across roots: a claim file
    (`<home>/_arann/tenant-envs.json`, 0600, name to folder, checked and written under a lock) refuses a second root for a name
    whose first folder still exists."""
    name = _check_name(name)
    rootp = _check_root(root)
    port = _port_for(name, home)
    folder = os.path.join(rootp, name)
    probs = T.validate_sidecar(_sidecar(folder, name, tenant_url, address, port, now))
    if probs:
        raise AddError("; ".join(probs))
    if os.path.lexists(folder):
        raise AddError("that environment folder already exists; nothing was changed")
    cdir = _claims_dir(home)
    cpath = os.path.join(cdir, "tenant-envs.json")
    lockfd = os.open(os.path.join(cdir, "tenant-envs.lock"), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(lockfd, fcntl.LOCK_EX)
        claims = _read_claims(cpath)
        held = claims.get(name)
        if held is not None and held != folder and os.path.lexists(held):
            raise AddError("an environment for that archive already exists elsewhere; nothing was changed")
        prev = claims.get(name)
        claims[name] = folder                                # the claim FIRST: a kill at any later point keeps it
        try:
            _write_claims(cpath, claims)
        except OSError as e:
            raise AddError(f"could not record the environment claim ({type(e).__name__})") from None
        partial = os.path.join(rootp, f".partial-{secrets.token_hex(8)}")
        made_folder = False
        try:
            os.mkdir(partial, 0o700)
            os.chmod(partial, 0o700)
            os.mkdir(os.path.join(partial, T.VAULT), 0o700)
            os.chmod(os.path.join(partial, T.VAULT), 0o700)
            _write_sidecar(partial, _sidecar(folder, name, tenant_url, address, port, now))
            _fsync_dir(os.path.join(partial, T.VAULT))
            _fsync_dir(partial)
            try:
                os.mkdir(folder, 0o700)                      # take the name exclusively: rename would replace an empty folder
            except FileExistsError:                           # someone made it in the window since the exists check
                raise AddError("that environment folder appeared meanwhile; nothing was changed") from None
            made_folder = True
            os.rename(partial, folder)                       # onto our own empty folder
            _fsync_dir(rootp)
        except BaseException as e:
            # Decide from what is ON DISK, not from a flag an interrupt could skip: the environment has landed when the sidecar is
            # in the folder. Landed: keep the folder and its claim for good. Not landed: remove what this call made and the claim.
            landed = os.path.exists(os.path.join(folder, T.SIDECAR)) and made_folder
            if not landed:
                shutil.rmtree(partial, ignore_errors=True)
                if made_folder:
                    try:
                        os.rmdir(folder)
                    except OSError:
                        pass
                if prev is None:
                    claims.pop(name, None)
                else:
                    claims[name] = prev
                try:
                    _write_claims(cpath, claims)
                except OSError:
                    pass
            if isinstance(e, OSError):
                raise AddError(f"could not create the environment ({type(e).__name__})") from None
            raise
    finally:
        os.close(lockfd)
    return {"archive": name, "folder": folder, "port": port}


def _open_dir_at(path: str, what: str, *, dir_fd: Optional[int] = None) -> int:
    """Open a folder without following a link, and require it to be ours and mode 0700, judged on the open handle."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
    except OSError:
        raise AddError(f"{what} changed while the prompt was open (it is missing or a link)") from None
    st = os.fstat(fd)
    if st.st_uid != os.geteuid() or stat.S_IMODE(st.st_mode) != 0o700:
        os.close(fd)
        raise AddError(f"{what} is not a 0700 folder of ours any more")
    return fd


def st_gone(a: os.stat_result, b: os.stat_result) -> bool:
    """True when two stats are not the same directory (device and inode)."""
    return (a.st_dev, a.st_ino) != (b.st_dev, b.st_ino)


def _open_chain(path: str, what: str) -> int:
    """Open an absolute, already-resolved folder path COMPONENT BY COMPONENT from the root, each with O_NOFOLLOW|O_DIRECTORY
    through the previous handle, so a link swapped in at ANY level (not only the last) is refused. Returns the last handle."""
    parts = [c for c in path.split(os.sep) if c]
    fd = os.open(os.sep, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for c in parts:
            try:
                nxt = os.open(c, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            except OSError:
                raise AddError(f"{what} changed while the prompt was open (a part of its path is missing or a link)") from None
            os.close(fd)
            fd = nxt
        return fd
    except BaseException:
        os.close(fd)
        raise


def _hidden_prompt(getpass: Callable[[str], str]) -> str:
    """The hidden prompt; any fallback to a visible one (GetPassWarning) is an error, never an echo."""
    with warnings.catch_warnings():
        warnings.simplefilter("error", _getpass.GetPassWarning)
        try:
            return getpass("Read credential (typing is hidden): ")
        except _getpass.GetPassWarning:
            raise AddError("this terminal cannot hide what you type; nothing was asked or written") from None


def enter_credential(folder: str, *, getpass: Callable[[str], str] = _getpass.getpass, stdin: Any = None,
                     out: Any = None, replace: bool = False) -> dict:
    """Take the read credential at a hidden prompt and write it 0600 in `<folder>/vault/`. Prints no key.

    After the prompt the folder and `vault/` are opened again WITHOUT following a link and judged on the open handles
    (ours, 0700); every write goes through the vault handle (`dir_fd`), so a swap while the person typed cannot redirect it."""
    stdin = sys.stdin if stdin is None else stdin
    out = sys.stderr if out is None else out
    if not getattr(stdin, "isatty", lambda: False)():
        raise AddError("the credential is entered at a terminal prompt only (not from a pipe, an argument or chat)")
    folder = os.path.realpath(folder)                       # every link resolved BEFORE the prompt, then none is followed after
    problems = T.check(folder, os.path.basename(folder)).problems
    if problems:
        raise AddError("not a sound tenant environment folder: " + "; ".join(problems))
    if os.path.lexists(os.path.join(folder, T.VAULT, CREDENTIAL_FILE)) and not replace:
        raise AddError(f"vault/{CREDENTIAL_FILE} already exists; it is not replaced without --replace")
    before = (os.stat(folder), os.stat(os.path.join(folder, T.VAULT)))              # identity of both folders, before the prompt
    value = _hidden_prompt(getpass)
    if not isinstance(value, str) or not _KEY_RE.fullmatch(value.strip()) or value != value.strip():
        raise AddError("that is not a console API key (the value is not shown)")
    ffd = _open_chain(folder, "the environment folder")
    try:
        fst = os.fstat(ffd)
        if st_gone(fst, before[0]):
            raise AddError("the environment folder is not the folder the prompt started with")
        if fst.st_uid != os.geteuid() or stat.S_IMODE(fst.st_mode) != 0o700:
            raise AddError("the environment folder is not a 0700 folder of ours any more")
        vfd = _open_dir_at(T.VAULT, "vault/", dir_fd=ffd)
    finally:
        os.close(ffd)
    if st_gone(os.fstat(vfd), before[1]):
        os.close(vfd)
        raise AddError("vault/ is not the folder the prompt started with")
    tmp = f".{CREDENTIAL_FILE}.{secrets.token_hex(8)}.tmp"
    try:
        removed = 0
        for n in os.listdir(vfd):                            # leftovers of a killed run: plain files of ours only
            if n.startswith(f".{CREDENTIAL_FILE}.") and n.endswith(".tmp"):
                st = os.stat(n, dir_fd=vfd, follow_symlinks=False)
                if stat.S_ISREG(st.st_mode) and st.st_uid == os.geteuid():
                    os.unlink(n, dir_fd=vfd)
                    removed += 1
        if removed:
            print(f"removed {removed} leftover temp file(s) from an earlier run", file=out)
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=vfd)
        except OSError:
            raise AddError("could not make the temporary credential file; nothing was written") from None
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w") as f:
                fd = -1
                f.write(value + "\n")
                f.flush()
                os.fsync(f.fileno())
            try:
                if replace:
                    os.replace(tmp, CREDENTIAL_FILE, src_dir_fd=vfd, dst_dir_fd=vfd)
                else:
                    os.link(tmp, CREDENTIAL_FILE, src_dir_fd=vfd, dst_dir_fd=vfd, follow_symlinks=False)   # never an overwrite
                    os.unlink(tmp, dir_fd=vfd)
            except FileExistsError:
                raise AddError(f"vault/{CREDENTIAL_FILE} already exists; it is not replaced without --replace") from None
            os.fsync(vfd)
        finally:
            if fd != -1:
                os.close(fd)
            try:
                os.unlink(tmp, dir_fd=vfd)
            except OSError:
                pass
    finally:
        os.close(vfd)
    print(f"wrote vault/{CREDENTIAL_FILE} (mode 0600)", file=out)
    return {"file": f"vault/{CREDENTIAL_FILE}", "mode": "0600"}
