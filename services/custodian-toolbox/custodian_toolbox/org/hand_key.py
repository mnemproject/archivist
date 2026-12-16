"""The console-hand key (A4b): a key shared ONLY by the custodian console and the hand (the toolbox), used to sign and to
verify the console's approval of a person-add (`approval.py`).

NOT the bearer token. The bearer `toolbox-token` is what every local caller of the toolbox holds (arann's `tool` and `org`
commands read it), so a key derived from it let any caller mint an approval. This key is a SEPARATE random 256-bit secret:
nothing else is derived from it and it is derived from nothing.

WHERE IT LIVES. The hand makes it the first time it starts, as one hex line in a file with mode 0600, owned by the hand's
OS user, inside a folder with mode 0700 (design §4.6, §6B.4 mitigation 1: where the hand runs as its own OS user, the agent's
user cannot read it; on one shared OS user it is only as private as that user's own files, which the design says plainly).
The path is `$MNEM_CONSOLE_HAND_KEY_FILE` (the `*_FILE` rule: a path, never the value, in the environment).

NEVER PRINTED OR LOGGED. No function here returns the key to anything that prints; the errors name the PATH and what is
wrong with it, never a byte of the key.

HOW THE CONSOLE GETS ITS COPY is the plan's open question (see the PR body): the design says the hand holds the key and
the console asks the hand, but it does not say how a key made by the hand reaches the console that signs. This module
provides only the hand's side, one clearly named step, `provision_copy`: write the key to a file the person names (a
path the console reads through its own `*_FILE`), 0600 in a 0700 folder, refusing to overwrite a different key. It is a
file copy on one machine. It is NOT a transport between machines and none is invented here.
"""
from __future__ import annotations

import os
import re
import secrets as _secrets
import stat as _stat
from pathlib import Path

ENV_FILE = "MNEM_CONSOLE_HAND_KEY_FILE"
_HEX = re.compile(r"[0-9a-f]{64}")


class HandKeyError(RuntimeError):
    """The key file is missing, wrong or unsafe. The message names the path and the fault, never the key."""


def _check_folder(folder: Path) -> None:
    try:
        st = os.lstat(folder)
    except OSError as e:
        raise HandKeyError(f"the console-hand key's folder {folder} cannot be read ({type(e).__name__})") from None
    if not _stat.S_ISDIR(st.st_mode):
        raise HandKeyError(f"the console-hand key's folder {folder} is not a plain folder")
    if st.st_uid != os.getuid():
        raise HandKeyError(f"the console-hand key's folder {folder} is not owned by this user")
    if st.st_mode & 0o077:
        raise HandKeyError(f"the console-hand key's folder {folder} is open to others (mode {st.st_mode & 0o777:o}); "
                           "it must be 0700")


def read(path) -> bytes:
    """The key's bytes, from a regular file that is 0600 and ours, in a 0700 folder; 64 hex characters. Never a symlink."""
    p = Path(path)
    _check_folder(p.parent)
    try:
        st = os.lstat(p)
    except OSError as e:
        raise HandKeyError(f"the console-hand key {p} cannot be read ({type(e).__name__})") from None
    if not _stat.S_ISREG(st.st_mode):
        raise HandKeyError(f"the console-hand key {p} is not a plain file")
    if st.st_uid != os.getuid():
        raise HandKeyError(f"the console-hand key {p} is not owned by this user")
    if st.st_mode & 0o077:
        raise HandKeyError(f"the console-hand key {p} is readable by others (mode {st.st_mode & 0o777:o}); it must be 0600")
    try:
        fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            raw = os.read(fd, 256)
        finally:
            os.close(fd)
        text = raw.decode("ascii").strip()
    except (OSError, UnicodeDecodeError):
        raise HandKeyError(f"the console-hand key {p} cannot be read") from None
    if not _HEX.fullmatch(text):
        raise HandKeyError(f"the console-hand key {p} is damaged (not 64 hex characters); do not delete it if a console "
                           "holds a copy: restore it, or make a new one and give the console the new copy")
    return text.encode("ascii")


def _write_new(path: Path, text: str) -> bool:
    """Write `text` as a new 0600 file at `path`; False when something is already there (never replaced)."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{_secrets.token_hex(4)}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text + "\n")
            f.flush()
            os.fsync(f.fileno())
        try:
            os.link(tmp, path)                                # refuses an existing name: never replaces a key
        except FileExistsError:
            return False
        return True
    finally:
        tmp.unlink(missing_ok=True)


def ensure(path) -> bytes:
    """The hand's setup step: make the key if the file is not there (random, 0600, in a 0700 folder), then read it back
    through `read`'s checks. An existing key is kept as it is, so a restart never changes it."""
    p = Path(path)
    if not os.path.lexists(p):
        p.parent.mkdir(parents=True, mode=0o700, exist_ok=True)      # two first starts may race: both are fine
        _write_new(p, _secrets.token_hex(32))
    return read(p)


def provision_copy(src, dest) -> None:
    """The hand's side of giving the console its copy: write the hand's key to `dest` (0600, in a 0700 folder). Refuses
    when `dest` already holds a DIFFERENT key (it never overwrites one); the same key again is a no-op. Prints nothing."""
    key = read(src)
    d = Path(dest)
    d.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    _check_folder(d.parent)                                   # an existing folder must be ours and 0700 too
    if os.path.lexists(d):
        if read(d) != key:
            raise HandKeyError(f"{d} already holds a different key; nothing was written")
        return
    if not _write_new(d, key.decode("ascii")):
        raise HandKeyError(f"{d} appeared while it was being written; nothing was overwritten")


__all__ = ["ENV_FILE", "HandKeyError", "ensure", "provision_copy", "read"]
