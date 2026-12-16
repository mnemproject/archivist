"""The deployment's secrets: one store, read by the launcher and listed (never shown) by the console.

docs/chain-console-plan.md F6. arann already keeps secrets: the capability key it makes
(`<data>/secrets/capability-key`) and the custodian's words in the operator vault, which the founding
recorded. This module puts one interface in front of them and lets the person add their own, for
example a Cloudflare API token for F7.

- **Built-in** secrets keep living where they live: the capability key file, and the vault seat for the
  custodian's words. They are listed with their place, but cannot be set or removed here.
- **Added** secrets are owner-only files in `<data>/secrets/` (folder 0700, file 0600), one per name, the
  same place and the same rules as the capability key. They are written atomically and read strictly: a
  regular file, owned by this user, with no group or other bits.
- `list()` returns **names, places and ages only**. Its code path never opens a secret file: it only
  calls `lstat`.
- A value reaches `put()` from the caller's stdin (`arann secrets <dep> set <name>`), never from an argv
  where `ps` would show it.

A macOS Keychain backend behind the same interface is a later step (the plan says so); the file store
works on every platform arann runs on, as the capability key already does.
"""
from __future__ import annotations

import os
import re
import secrets as _secrets
import stat as _stat
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

NAME = re.compile(r"^[a-z][a-z0-9-]{0,62}$")
#: built in to arann: listed with their place, never set or removed through this store
BUILT_IN = {
    "capability-key": "a file arann made: {data}/secrets/capability-key",
    "custodian-mnemonic": "the operator vault: the custodian seat the founding recorded",
    "local-signer": "a file arann made: {data}/secrets/local-signer.json (signs URLs for the local object store)",
    "intake-token": "a file arann made: {data}/secrets/intake-token.key (the archive's intake, custodian routes)",
    "toolbox-token": "a file arann made: {data}/secrets/toolbox-token.key (the archive's custodian toolbox)",
}
#: files in the secrets folder that belong to a built-in, never listed as an added secret
_BUILT_IN_FILES = {"capability-key", "local-signer.json", "intake-token.key", "toolbox-token.key"}
MAX_VALUE = 64 * 1024


class SecretError(RuntimeError):
    """A secret refused or unreadable; the message never contains a value."""


@dataclass
class Entry:
    name: str
    place: str
    built_in: bool
    modified: Optional[float]           # seconds since the epoch, from lstat; None when not there yet

    def as_dict(self, now: float) -> dict:
        return {"name": self.name, "place": self.place, "built_in": self.built_in,
                "age_s": None if self.modified is None else max(0, int(now - self.modified))}


def check_name(name: str) -> str:
    if not NAME.match(name or ""):
        raise SecretError("a secret's name is lower-case letters, digits and '-', starting with a letter")
    return name


class FileStore:
    def __init__(self, data: Path, clock: Callable[[], float] = time.time):
        self.data = data
        self.dir = data / "secrets"
        self.clock = clock

    def _path(self, name: str) -> Path:
        return self.dir / check_name(name)

    def list(self) -> list[Entry]:
        out = []
        out.append(Entry("capability-key", BUILT_IN["capability-key"].format(data=self.data), True,
                         _mtime(self.dir / "capability-key")))
        out.append(Entry("custodian-mnemonic", BUILT_IN["custodian-mnemonic"], True, None))
        out.append(Entry("local-signer", BUILT_IN["local-signer"].format(data=self.data), True,
                         _mtime(self.dir / "local-signer.json")))
        out.append(Entry("intake-token", BUILT_IN["intake-token"].format(data=self.data), True,
                         _mtime(self.dir / "intake-token.key")))
        out.append(Entry("toolbox-token", BUILT_IN["toolbox-token"].format(data=self.data), True,
                         _mtime(self.dir / "toolbox-token.key")))
        try:
            names = sorted(os.listdir(self.dir))
        except (FileNotFoundError, NotADirectoryError):
            names = []
        for n in names:
            if n in BUILT_IN or n in _BUILT_IN_FILES or not NAME.match(n):
                continue                    # temp files (".name.123.tmp") and anything odd are not secrets
            p = self.dir / n
            try:
                st = os.lstat(p)
            except FileNotFoundError:       # removed while we listed: simply not there
                continue
            if _stat.S_ISREG(st.st_mode):
                out.append(Entry(n, f"a file: {p}", False, st.st_mtime))
        return out

    def has(self, name: str) -> bool:
        return name not in BUILT_IN and self._path(name).is_file()

    def get(self, name: str) -> str:
        """The value, read strictly. For the launcher only."""
        if name in BUILT_IN:
            raise SecretError(f"{name} is built in; the launcher reads it from its own place")
        path = self._path(name)
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            raise SecretError(f"no secret named {name}: add it with `arann secrets <deployment> set {name}`") from None
        if not _stat.S_ISREG(st.st_mode):
            raise SecretError(f"the secret {name} is not a regular file")
        if st.st_uid != os.getuid():
            raise SecretError(f"the secret {name} is not owned by this user")
        if st.st_mode & 0o077:
            raise SecretError(f"the secret {name} is readable by others (mode {st.st_mode & 0o777:o}); it must be 0600")
        try:
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))   # never through a link swapped in
        except OSError as e:
            raise SecretError(f"the secret {name} cannot be opened ({type(e).__name__})") from None
        with os.fdopen(fd, "rb") as f:
            fst = os.fstat(f.fileno())
            if (fst.st_dev, fst.st_ino) != (st.st_dev, st.st_ino):   # the file opened is the one checked
                raise SecretError(f"the secret {name} changed while it was being read; try again")
            raw = f.read(MAX_VALUE + 1)
        if len(raw) > MAX_VALUE:
            raise SecretError(f"the secret {name} is larger than {MAX_VALUE} bytes; it was not written by arann")
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            raise SecretError(f"the secret {name} is not UTF-8 text") from None

    def put(self, name: str, value: str) -> None:
        if name in BUILT_IN:
            raise SecretError(f"{name} is built in and cannot be set here")
        check_name(name)
        if not value or len(value.encode("utf-8")) > MAX_VALUE:
            raise SecretError(f"a secret's value is 1 to {MAX_VALUE} bytes")
        self.dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.dir, 0o700)
        tmp = self.dir / f".{name}.{os.getpid()}.{_secrets.token_hex(4)}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(value)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self._path(name))
        finally:
            tmp.unlink(missing_ok=True)

    def remove(self, name: str) -> bool:
        if name in BUILT_IN:
            raise SecretError(f"{name} is built in and cannot be removed here")
        try:
            self._path(name).unlink()
            return True
        except FileNotFoundError:
            return False


def _mtime(p: Path) -> Optional[float]:
    try:
        return os.lstat(p).st_mtime
    except OSError:
        return None
