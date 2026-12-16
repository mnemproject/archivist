"""The hand's start gate for a custodian environment (plan §6B.4, row E3). PRESET 2 ONLY.

The hand signs as the custodian. It reads the live key from the environment's own `vault/custodian.key` (plain, 0600; the
person's decision, §6B.4) and REFUSES TO START when anything about the environment is off:

  * the folder, `vault/` or any file in it has the wrong mode or owner, is a symlink or a special file, or has a second hard
    link (the stat-only check, `custenv.check`, which never opens the key);
  * the sidecar is missing, malformed, key-shaped, or names another archive or folder; its `package_fingerprint` differs from
    the package header's; a second environment has the same address;
  * any extended ACL on the folder, `vault/` or the key (an ACL can grant another account access the mode bits do not show):
    macOS from `/bin/ls -led` of the PATHS (never an `ls` found on PATH), Linux from the `system.posix_acl_*` extended attributes, neither opening the key; on a
    platform where neither can be read the gate refuses (it fails closed);
  * the key file is missing, empty or implausibly large. The key is `lstat`ed BEFORE the environment check; it is then reopened
    WITHOUT following a link and the opened file must be the very file that first `lstat` saw (same device and inode), a plain
    file, 0600, ours, one link: a replacement at any moment from before the check to the read is refused.

WHAT THIS GATE CANNOT COVER (said plainly; the plain-key model of §6B.4 accepts them): root or an administrator; any other
process running as the SAME user (including the agent, when it is not a separate account); copies made by Spotlight, Time
Machine or another backup of the folder; and a file's content, which is never examined (an old copy of the key elsewhere is
not found). FileVault and a screen lock are the plan's answer, not this module's.

THE SEPARATE OS USER (plan §6B.4, mitigation 1; optional, the recommended default for the custodian). The hand runs as the
account that OWNS the vault; the scheduled agent runs as ANOTHER account that must not be able to read the key. When an agent
user is named (`agent_user`, a user name, or a numeric uid and gids for tests), `agent_can_read` walks the path from the
environment folder to the key by `lstat` and applies the permission bits as the kernel would for that user: an owner, a group
member or anyone else gets in only if the bits say so (no root special case: root can read anything, which is why this guards
the agent's ordinary user, and why FileVault and a locked screen stay in the plan). The hand then refuses to start while that
user could read the key. Making the second account is a sudo act and the person's own; this module never does it.

KEYS. The key is returned to the caller in memory and is never printed, logged, put in an error message or an argv.
"""
from __future__ import annotations

import errno
import os
import re
import stat
import sys
from typing import Optional

from . import custenv, tenantenv

MAX_KEY_BYTES = 4096
#: the system `ls` by absolute path: an `ls` earlier on PATH could print no ACL and pass the gate
LS = "/bin/ls"


class HandStartError(RuntimeError):
    """The hand refuses to start. The message names what is wrong, never a value that could be a key."""


# ── the separate OS user ─────────────────────────────────────────────────────────────────────────────────────

def _acl_darwin(path: str) -> list:
    import subprocess
    try:
        r = subprocess.run([LS, "-led", "--", path], capture_output=True, text=True, timeout=10)   # never `ls` from PATH
    except (OSError, subprocess.SubprocessError):
        return ["ACLs cannot be examined here (ls failed)"]
    if r.returncode != 0:
        return ["ACLs cannot be examined here (ls failed)"]
    entries = [ln for ln in r.stdout.splitlines() if re.match(r"^\s+\d+: ", ln)]
    return ["an extended ACL is set (the mode bits are not the whole access)"] if entries else []


def acl_problems(paths: list) -> list:
    """Extended ACLs on these paths (empty when there are none). Never opens a path: macOS reads `ls -led`, Linux the
    `system.posix_acl_access` / `system.posix_acl_default` attributes. Fails closed where neither can be read."""
    out: list = []
    for p in paths:
        if sys.platform == "darwin":
            found = _acl_darwin(p)
        elif hasattr(os, "listxattr"):
            try:
                names = os.listxattr(p, follow_symlinks=False)
            except OSError as e:
                found = [] if e.errno in (errno.ENOTSUP, errno.ENODATA) else ["ACLs cannot be examined here"]
            else:
                found = (["an extended ACL is set (the mode bits are not the whole access)"]
                         if any(n in ("system.posix_acl_access", "system.posix_acl_default") for n in names) else [])
        else:
            found = ["ACLs cannot be examined on this platform"]
        for f in found:
            where = "the key file" if p.endswith(custenv.KEY_FILE) else ("vault/" if p.endswith(custenv.VAULT) else "the environment folder")
            out.append(f"{where}: {f}")
    return out


def _can(st: os.stat_result, uid: int, gids: tuple, want: int) -> bool:
    """Would a user (uid, gids) be allowed `want` (4 read, 2 write, 1 search) on an object with this stat, by its mode bits?"""
    m = stat.S_IMODE(st.st_mode)
    if uid == st.st_uid:
        bits = (m >> 6) & 7
    elif st.st_gid in gids:
        bits = (m >> 3) & 7
    else:
        bits = m & 7
    return bits & want == want


def agent_can_read(folder: str, uid: int, gids: tuple = ()) -> bool:
    """True when a user with this uid and groups could read `vault/custodian.key`: they must be able to search every folder on
    the way (the environment folder, then `vault/`) and read the file. Stat only; nothing is opened."""
    folder = os.path.abspath(folder)
    chain = [folder, os.path.join(folder, custenv.VAULT)]
    try:
        for d in chain:
            if not _can(os.lstat(d), uid, tuple(gids), 1):
                return False
        return _can(os.lstat(os.path.join(chain[-1], custenv.KEY_FILE)), uid, tuple(gids), 4)
    except OSError:
        return False


def resolve_user(agent_user: str) -> tuple:
    """(uid, gids) of a named OS user. Raises `HandStartError` for a name that does not exist."""
    import grp
    import pwd
    try:
        pw = pwd.getpwnam(agent_user)
    except KeyError:
        raise HandStartError("the agent user named does not exist on this machine") from None
    gids = {pw.pw_gid} | {g.gr_gid for g in grp.getgrall() if agent_user in g.gr_mem}
    return pw.pw_uid, tuple(sorted(gids))


def separation_problems(folder: str, agent_uid: int, agent_gids: tuple = ()) -> list:
    """What stops the agent's account from being separate from the hand's. Empty when it cannot read the key."""
    p = []
    try:
        owner = os.lstat(os.path.join(folder, custenv.VAULT, custenv.KEY_FILE)).st_uid
    except OSError:
        return ["the key file cannot be examined"]
    if owner == agent_uid:
        p.append("the agent's account owns the key: the hand and the agent are the same user")
    if agent_can_read(folder, agent_uid, agent_gids):
        p.append("the agent's account can read the key file")
    return p


# ── the gate ─────────────────────────────────────────────────────────────────────────────────────────────────

def _open_key(folder: str, seen: Optional[os.stat_result] = None) -> str:
    """Open the key. `seen` is the `lstat` taken BEFORE the environment check (read_key passes it); with none, one is taken now."""
    path = os.path.join(folder, custenv.VAULT, custenv.KEY_FILE)
    if seen is None:
        try:
            seen = os.lstat(path)
        except OSError:
            raise HandStartError("the key file is missing") from None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)      # a FIFO swapped in never blocks the open
    except OSError:
        raise HandStartError("the key file cannot be opened (a link, or no access)") from None
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if (st.st_ino, st.st_dev) != (seen.st_ino, seen.st_dev):
            raise HandStartError("the key file changed while it was opened")
        if not stat.S_ISREG(st.st_mode) or stat.S_IMODE(st.st_mode) != 0o600 or st.st_uid != os.geteuid() or st.st_nlink != 1:
            raise HandStartError("the key file is not a plain 0600 file of ours with one link")
        if st.st_size == 0 or st.st_size > MAX_KEY_BYTES:
            raise HandStartError("the key file is empty or not the size of a key")
        raw = f.read(MAX_KEY_BYTES + 1)
    try:
        key = raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        raise HandStartError("the key file is not text") from None
    if not key:
        raise HandStartError("the key file is empty")
    return key


def read_key(folder: str, archive: str, *, agent_user: Optional[str] = None, agent_uid: Optional[int] = None,
             agent_gids: tuple = ()) -> str:
    """The gate. Check the environment (stat only), then the separate-user rule when an agent user is named, then open the key.
    Returns the key text in memory; raises `HandStartError` (the hand does not start) on ANY problem."""
    if not tenantenv.valid_archive(archive):
        raise HandStartError("the archive must be named (a valid archive name)")
    folder = os.path.abspath(os.path.expanduser(str(folder)))
    key_path = os.path.join(folder, custenv.VAULT, custenv.KEY_FILE)
    try:
        seen = os.lstat(key_path)                     # BEFORE the check: the opened file must be this one
    except OSError:
        seen = None
    rep = custenv.check(folder, archive)
    if not rep.ok:
        raise HandStartError("the hand will not start: " + "; ".join(rep.problems))
    acl = acl_problems([folder, os.path.join(folder, custenv.VAULT), key_path])
    if acl:
        raise HandStartError("the hand will not start: " + "; ".join(acl))
    if seen is None:
        raise HandStartError("the key file is missing")
    if agent_user is not None:
        agent_uid, agent_gids = resolve_user(agent_user)
    if agent_uid is not None:
        bad = separation_problems(folder, agent_uid, tuple(agent_gids))
        if bad:
            raise HandStartError("the hand will not start: " + "; ".join(bad))
    return _open_key(folder, seen)


def main(argv: Optional[list] = None) -> int:
    """`python -m arann.custhand check <folder> --archive <name> [--agent-user <name>]`: the start gate WITHOUT returning the key
    (it opens it to prove it can be read, and prints nothing from it). Exit 0 to start, 1 to refuse."""
    import argparse
    ap = argparse.ArgumentParser(prog="python -m arann.custhand")
    ap.add_argument("cmd", choices=["check"])
    ap.add_argument("folder")
    ap.add_argument("--archive", required=True)
    ap.add_argument("--agent-user", help="the OS user the scheduled agent runs as: refuse while it can read the key")
    a = ap.parse_args(argv)
    try:
        read_key(a.folder, a.archive, agent_user=a.agent_user)
    except (HandStartError, custenv.EnvError) as e:
        print(f"REFUSED: {e}")
        return 1
    print("ok: the hand may start")
    return 0


if __name__ == "__main__":
    sys.exit(main())
