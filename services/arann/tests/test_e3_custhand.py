"""E3: the hand's start gate. Wrong modes refused; the key read only after the stat-only check; the separate-OS-user rule.

The separate-user rule is tested with invented uids and gids against real files (the permission bits are evaluated for a user
other than the test's own). A test with a SECOND real OS account needs two accounts on the machine and is NOT run here."""
import os
import shutil

import pytest

from arann import custenv as C
from arann import custhand as H
from tests.test_e2_custenv import FAST, PASS, PHRASE, SP, fake_derive, make  # noqa: F401  (SP skips the module without the room)

ME = os.geteuid()
OTHER = ME + 4242          # an invented uid that is not ours
OTHER_GID = os.getegid() + 4242


@pytest.fixture
def home(tmp_path):
    return tmp_path / "archives"


@pytest.fixture
def env(home):
    make(home)
    return str(home / "acme-archive")


def test_the_hand_starts_on_a_sound_environment_and_gets_the_key(env):
    assert H.read_key(env, "acme-archive") == PHRASE


def test_the_cli_says_ok_and_prints_nothing_of_the_key(env, capsys):
    assert H.main(["check", env, "--archive", "acme-archive"]) == 0
    out = capsys.readouterr().out
    assert "ok" in out and PHRASE not in out and "invented" not in out


@pytest.mark.parametrize("m", [0o755, 0o750, 0o770, 0o777, 0o500, 0o600])
def test_wrong_folder_mode_refuses_to_start(env, m):
    os.chmod(env, m)
    with pytest.raises(H.HandStartError, match="will not start"):
        H.read_key(env, "acme-archive")


@pytest.mark.parametrize("m", [0o755, 0o750, 0o777, 0o500])
def test_wrong_vault_mode_refuses_to_start(env, m):
    os.chmod(os.path.join(env, "vault"), m)
    with pytest.raises(H.HandStartError, match="will not start"):
        H.read_key(env, "acme-archive")


@pytest.mark.parametrize("m", [0o644, 0o640, 0o660, 0o666, 0o400, 0o700, 0o000])
def test_wrong_key_mode_refuses_to_start(env, m):
    os.chmod(os.path.join(env, "vault", "custodian.key"), m)
    with pytest.raises(H.HandStartError, match="will not start"):
        H.read_key(env, "acme-archive")


def test_a_missing_key_file_refuses_to_start(env):
    os.unlink(os.path.join(env, "vault", "custodian.key"))
    with pytest.raises(H.HandStartError, match="custodian.key is missing"):
        H.read_key(env, "acme-archive")


def test_a_missing_environment_refuses_to_start(home):
    with pytest.raises(H.HandStartError, match="does not exist"):
        H.read_key(str(home / "acme-archive"), "acme-archive")


def test_a_symlinked_key_refuses_to_start(env, tmp_path):
    k = os.path.join(env, "vault", "custodian.key")
    t = tmp_path / "elsewhere"
    t.write_text("another invented phrase")
    os.chmod(t, 0o600)
    os.unlink(k)
    os.symlink(t, k)
    with pytest.raises(H.HandStartError):
        H.read_key(env, "acme-archive")


def test_a_hardlinked_key_refuses_to_start(env, tmp_path):
    os.link(os.path.join(env, "vault", "custodian.key"), tmp_path / "alias")
    with pytest.raises(H.HandStartError, match="hard link"):
        H.read_key(env, "acme-archive")


def test_a_swap_after_the_check_is_refused(env, tmp_path, monkeypatch):
    """The check passes, then the key file is swapped for a link before it is opened: O_NOFOLLOW and the inode comparison refuse."""
    real = C.check

    def swapping(folder, archive=None, **kw):
        rep = real(folder, archive, **kw)
        k = os.path.join(folder, "vault", "custodian.key")
        t = tmp_path / "planted"
        t.write_text("a planted phrase")
        os.chmod(t, 0o600)
        os.unlink(k)
        os.symlink(t, k)
        return rep
    monkeypatch.setattr(C, "check", swapping)
    with pytest.raises(H.HandStartError, match="cannot be opened"):
        H.read_key(env, "acme-archive")


def test_a_replacement_file_after_the_check_is_refused_by_inode(env, monkeypatch):
    """The check passes; the file is replaced by another plain 0600 file; the opened inode is not the one the check saw."""
    k = os.path.join(env, "vault", "custodian.key")
    calls = {"n": 0}
    real_lstat = os.lstat

    def lstat(p, *a, **kw):
        st = real_lstat(p, *a, **kw)
        if str(p) == k:
            calls["n"] += 1
            if calls["n"] == 1:                 # the first look is `_open_key`'s: then swap
                tmp = k + ".new"
                with open(tmp, "w") as f:
                    f.write("a replacement phrase")
                os.chmod(tmp, 0o600)
                os.replace(tmp, k)
        return st
    monkeypatch.setattr(H.os, "lstat", lstat)
    with pytest.raises(H.HandStartError, match="changed while"):
        H._open_key(env)


def test_an_empty_key_refuses_to_start(env):
    k = os.path.join(env, "vault", "custodian.key")
    open(k, "w").close()
    with pytest.raises(H.HandStartError, match="size of a key"):
        H._open_key(env)


def test_a_huge_key_file_refuses_to_start(env):
    k = os.path.join(env, "vault", "custodian.key")
    with open(k, "w") as f:
        f.write("a" * (H.MAX_KEY_BYTES + 1))
    with pytest.raises(H.HandStartError, match="not the size of a key"):
        H._open_key(env)


def test_a_binary_key_file_refuses_to_start(env):
    k = os.path.join(env, "vault", "custodian.key")
    with open(k, "wb") as f:
        f.write(b"\xff\xfe\xfa binary")
    with pytest.raises(H.HandStartError, match="not text"):
        H._open_key(env)


def test_a_whitespace_only_key_refuses_to_start(env):
    k = os.path.join(env, "vault", "custodian.key")
    with open(k, "w") as f:
        f.write("  \n ")
    with pytest.raises(H.HandStartError, match="empty"):
        H._open_key(env)


def test_a_key_file_that_is_not_ours_refuses_to_start(env, monkeypatch):
    monkeypatch.setattr(H.os, "geteuid", lambda: ME + 1)
    with pytest.raises(H.HandStartError):
        H._open_key(env)


def test_an_unnamed_archive_refuses_to_start(env):
    for bad in ("", "A", "../x", None):
        with pytest.raises(H.HandStartError, match="must be named"):
            H.read_key(env, bad)


def test_the_wrong_archive_refuses_to_start(env):
    with pytest.raises(H.HandStartError, match="different archive"):
        H.read_key(env, "other-archive")


def test_a_package_fingerprint_mismatch_refuses_to_start(env, tmp_path):
    make(tmp_path / "b", archive="acme-archive", phrase="a second invented phrase seven eight nine")
    shutil.copy(tmp_path / "b" / "acme-archive" / "acme-archive.sealed", os.path.join(env, "acme-archive.sealed"))
    os.chmod(os.path.join(env, "acme-archive.sealed"), 0o600)
    with pytest.raises(H.HandStartError, match="does not match the backup package"):
        H.read_key(env, "acme-archive")


def test_a_malformed_sidecar_refuses_to_start(env):
    with open(os.path.join(env, "environment.json"), "w") as f:
        f.write("{oops")
    with pytest.raises(H.HandStartError):
        H.read_key(env, "acme-archive")


def test_the_refusal_text_never_carries_the_key(env):
    os.chmod(os.path.join(env, "vault", "custodian.key"), 0o644)
    with pytest.raises(H.HandStartError) as e:
        H.read_key(env, "acme-archive")
    assert PHRASE not in str(e.value) and "invented" not in str(e.value)


def test_the_cli_refuses_with_a_nonzero_exit(env, capsys):
    os.chmod(env, 0o755)
    assert H.main(["check", env, "--archive", "acme-archive"]) == 1
    assert "REFUSED" in capsys.readouterr().out


# ── the separate OS user ─────────────────────────────────────────────────────────────────────────────────────

def test_another_user_cannot_read_a_0700_0600_environment(env):
    assert H.agent_can_read(env, OTHER, (OTHER_GID,)) is False
    assert H.separation_problems(env, OTHER, (OTHER_GID,)) == []


def test_the_owner_can_read(env):
    assert H.agent_can_read(env, ME, (os.getegid(),)) is True


def test_a_group_member_can_read_only_if_the_group_bits_allow(env):
    key = os.path.join(env, "vault", "custodian.key")
    gid = os.lstat(key).st_gid
    assert H.agent_can_read(env, OTHER, (gid,)) is False
    for p, m in ((env, 0o750), (os.path.join(env, "vault"), 0o750), (key, 0o640)):
        os.chmod(p, m)
    assert H.agent_can_read(env, OTHER, (gid,)) is True
    assert H.agent_can_read(env, OTHER, (OTHER_GID,)) is False            # not in the group, and 'other' has nothing


def test_any_user_can_read_when_other_bits_allow(env):
    for p, m in ((env, 0o755), (os.path.join(env, "vault"), 0o755), (os.path.join(env, "vault", "custodian.key"), 0o644)):
        os.chmod(p, m)
    assert H.agent_can_read(env, OTHER, ()) is True


def test_a_folder_without_search_for_the_agent_hides_a_readable_key(env):
    os.chmod(os.path.join(env, "vault", "custodian.key"), 0o644)
    os.chmod(os.path.join(env, "vault"), 0o755)                           # but the environment folder stays 0700
    assert H.agent_can_read(env, OTHER, ()) is False


def test_an_unreadable_path_is_not_readable_for_the_agent(home):
    assert H.agent_can_read(str(home / "nope"), OTHER, ()) is False


def test_the_agent_owning_the_key_is_not_a_separate_user(env):
    p = H.separation_problems(env, ME, (os.getegid(),))
    assert any("same user" in x for x in p) and any("can read" in x for x in p)


def test_the_hand_refuses_while_the_named_agent_can_read(env, monkeypatch):
    monkeypatch.setattr(H, "resolve_user", lambda name: (ME, (os.getegid(),)))
    with pytest.raises(H.HandStartError, match="same user|can read"):
        H.read_key(env, "acme-archive", agent_user="the-agent")


def test_the_hand_starts_when_the_named_agent_cannot_read(env, monkeypatch):
    monkeypatch.setattr(H, "resolve_user", lambda name: (OTHER, (OTHER_GID,)))
    assert H.read_key(env, "acme-archive", agent_user="the-agent") == PHRASE


def test_the_hand_takes_an_agent_uid_directly(env):
    assert H.read_key(env, "acme-archive", agent_uid=OTHER, agent_gids=(OTHER_GID,)) == PHRASE
    with pytest.raises(H.HandStartError):
        H.read_key(env, "acme-archive", agent_uid=ME, agent_gids=(os.getegid(),))


def test_an_agent_user_that_does_not_exist_refuses_to_start(env):
    with pytest.raises(H.HandStartError, match="does not exist"):
        H.read_key(env, "acme-archive", agent_user="no-such-user-xyzzy")


def test_a_real_account_resolves(env):
    uid, gids = H.resolve_user("root")
    assert uid == 0 and 0 in gids
    assert H.agent_can_read(env, 0, gids) is False          # root's gid/uid bits: group 0 is not the owner's group on a 0700 folder


def test_the_key_reader_itself_refuses_a_missing_key(env):
    os.unlink(os.path.join(env, "vault", "custodian.key"))
    with pytest.raises(H.HandStartError, match="missing"):
        H._open_key(env)


def test_the_key_reader_itself_refuses_a_file_that_is_not_regular(env, monkeypatch):
    """Everything else about the opened file looks right (0600, ours, one link, same inode); only its type is not a plain file."""
    import stat as S
    real = os.fstat

    def fstat(fd):
        st = real(fd)
        return os.stat_result((S.S_IFIFO | 0o600, st.st_ino, st.st_dev, 1, st.st_uid, st.st_gid, 10, 0, 0, 0))
    monkeypatch.setattr(H.os, "fstat", fstat)
    with pytest.raises(H.HandStartError, match="not a plain 0600"):
        H._open_key(env)


def test_the_key_reader_itself_refuses_a_loose_mode_and_a_second_link(env, tmp_path):
    k = os.path.join(env, "vault", "custodian.key")
    os.chmod(k, 0o644)
    with pytest.raises(H.HandStartError, match="not a plain 0600"):
        H._open_key(env)
    os.chmod(k, 0o600)
    os.link(k, tmp_path / "alias")
    with pytest.raises(H.HandStartError, match="not a plain 0600"):
        H._open_key(env)


def test_the_key_reader_itself_refuses_a_key_that_is_not_ours(env, monkeypatch):
    monkeypatch.setattr(H.os, "geteuid", lambda: ME + 1)
    with pytest.raises(H.HandStartError, match="not a plain 0600"):
        H._open_key(env)


def test_search_and_read_are_each_required_for_the_agent(env):
    key = os.path.join(env, "vault", "custodian.key")
    gid = os.lstat(key).st_gid
    for p, m in ((env, 0o744), (os.path.join(env, "vault"), 0o755), (key, 0o644)):   # read but no search on the folder
        os.chmod(p, m)
    assert H.agent_can_read(env, OTHER, ()) is False
    os.chmod(env, 0o755)
    os.chmod(key, 0o640)                                                              # folders open, key not readable by others
    assert H.agent_can_read(env, OTHER, ()) is False
    for p, m in ((env, 0o750), (os.path.join(env, "vault"), 0o750), (key, 0o600)):    # group may search, may not read
        os.chmod(p, m)
    assert H.agent_can_read(env, OTHER, (gid,)) is False


def test_resolve_user_counts_supplementary_groups(monkeypatch):
    import grp
    import pwd
    from types import SimpleNamespace as NS
    monkeypatch.setattr(pwd, "getpwnam", lambda n: NS(pw_uid=777, pw_gid=700))
    monkeypatch.setattr(grp, "getgrall", lambda: [NS(gr_gid=701, gr_mem=["agent"]), NS(gr_gid=702, gr_mem=["someone-else"])])
    assert H.resolve_user("agent") == (777, (700, 701))


# ── review round 1 ───────────────────────────────────────────────────────────────────────────────────────────

import subprocess  # noqa: E402
import sys  # noqa: E402

DARWIN = sys.platform == "darwin"


def _vault(env):
    return os.path.join(env, "vault")


def _key(env):
    return os.path.join(env, "vault", "custodian.key")


@pytest.mark.skipif(not DARWIN, reason="a real extended ACL is made with macOS `chmod +a`")
@pytest.mark.parametrize("which", ["folder", "vault", "key"])
def test_a_real_extended_acl_refuses_to_start_wherever_it_is(env, which):
    target = {"folder": env, "vault": _vault(env), "key": _key(env)}[which]
    subprocess.run(["chmod", "+a", "user:nobody allow read,search", target], check=True)
    assert C.check(env, "acme-archive").ok                      # the stat-only check cannot see it
    with pytest.raises(H.HandStartError, match="extended ACL"):
        H.read_key(env, "acme-archive", agent_uid=OTHER, agent_gids=(OTHER_GID,))


@pytest.mark.skipif(not DARWIN, reason="macOS")
def test_a_real_acl_is_named_by_place_not_by_content(env):
    subprocess.run(["chmod", "+a", "user:nobody allow read", _key(env)], check=True)
    p = H.acl_problems([env, _vault(env), _key(env)])
    assert p == ["the key file: an extended ACL is set (the mode bits are not the whole access)"]
    assert H.acl_problems([env, _vault(env)]) == []


def test_the_linux_acl_attributes_are_refused(env, monkeypatch):
    monkeypatch.setattr(H.sys, "platform", "linux")
    monkeypatch.setattr(H.os, "listxattr", lambda p, follow_symlinks=True: ["user.x", "system.posix_acl_access"], raising=False)
    assert len(H.acl_problems([env, _vault(env), _key(env)])) == 3
    monkeypatch.setattr(H.os, "listxattr", lambda p, follow_symlinks=True: ["system.posix_acl_default"], raising=False)
    assert H.acl_problems([env])
    monkeypatch.setattr(H.os, "listxattr", lambda p, follow_symlinks=True: ["user.other"], raising=False)
    assert H.acl_problems([env, _key(env)]) == []


def test_linux_without_xattr_support_is_not_an_acl_and_other_errors_fail_closed(env, monkeypatch):
    import errno
    monkeypatch.setattr(H.sys, "platform", "linux")

    def unsupported(p, follow_symlinks=True):
        raise OSError(errno.ENOTSUP, "no xattrs")
    monkeypatch.setattr(H.os, "listxattr", unsupported, raising=False)
    assert H.acl_problems([env]) == []

    def denied(p, follow_symlinks=True):
        raise OSError(errno.EIO, "io")
    monkeypatch.setattr(H.os, "listxattr", denied, raising=False)
    assert H.acl_problems([env])


def test_a_platform_that_cannot_be_examined_fails_closed(env, monkeypatch):
    monkeypatch.setattr(H.sys, "platform", "plan9")
    monkeypatch.delattr(H.os, "listxattr", raising=False)
    assert "cannot be examined" in H.acl_problems([env])[0]


@pytest.mark.skipif(not DARWIN, reason="macOS")
def test_a_failed_ls_fails_closed(env, monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(OSError("no ls")))
    assert "cannot be examined" in H.acl_problems([env])[0]


def test_a_key_replaced_during_the_check_is_refused_by_the_lstat_taken_before_it(env, monkeypatch):
    """The replacement is another plain 0600 file of ours: every stat looks right; only the inode is not the first one's."""
    real = C.check

    def replacing(folder, archive=None, **kw):
        rep = real(folder, archive, **kw)
        k = _key(folder)
        tmp = k + ".new"
        with open(tmp, "w") as f:
            f.write("a replacement phrase")
        os.chmod(tmp, 0o600)
        os.replace(tmp, k)
        return rep
    monkeypatch.setattr(C, "check", replacing)
    with pytest.raises(H.HandStartError, match="changed while"):
        H.read_key(env, "acme-archive")


def test_the_key_vanishing_between_lstat_and_check_is_a_refusal(env, monkeypatch):
    real = C.check

    def vanish(folder, archive=None, **kw):
        os.unlink(_key(folder))
        return real(folder, archive, **kw)
    monkeypatch.setattr(C, "check", vanish)
    with pytest.raises(H.HandStartError):
        H.read_key(env, "acme-archive")


def test_the_docstring_states_what_the_gate_cannot_cover():
    d = H.__doc__
    for phrase in ("root or an administrator", "SAME user", "Spotlight", "Time", "fails closed"):
        assert phrase in d


@pytest.mark.skipif(not DARWIN, reason="macOS")
def test_an_ls_that_exits_nonzero_fails_closed(env, monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 1, "", "boom"))
    assert "cannot be examined" in H.acl_problems([env])[0]


def test_a_key_already_gone_before_the_check_is_refused_even_if_the_check_says_ok(env, monkeypatch):
    """The key is absent at the FIRST lstat and planted again during the check (which then passes): the hand still refuses,
    because the file it would open is not one it saw before the check."""
    k = _key(env)
    raw = open(k, "rb").read()
    os.unlink(k)
    real = C.check

    def plant(folder, archive=None, **kw):
        with open(os.open(k, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
            f.write(raw)
        return real(folder, archive, **kw)
    monkeypatch.setattr(C, "check", plant)
    with pytest.raises(H.HandStartError, match="missing"):
        H.read_key(env, "acme-archive")
    assert os.path.exists(k)                                   # the planted key was there for the open: it was not used


# ── review round 2 ───────────────────────────────────────────────────────────────────────────────────────────

def test_one_bit_of_two_is_not_enough(env):
    """want=6 (read and write) on a 0604 file: 'other' has read only, so the answer is no (every wanted bit is needed)."""
    k = _key(env)
    os.chmod(k, 0o604)
    st = os.lstat(k)
    assert H._can(st, OTHER, (), 6) is False
    assert H._can(st, OTHER, (), 4) is True
    assert H._can(st, OTHER, (), 2) is False


def test_the_acl_check_runs_the_system_ls_not_one_from_path(env, monkeypatch):
    seen = []
    monkeypatch.setattr(H.sys, "platform", "darwin")
    monkeypatch.setattr(subprocess, "run", lambda argv, **k: seen.append(argv) or subprocess.CompletedProcess(argv, 0, "", ""))
    H.acl_problems([env])
    assert seen and seen[0][0] == "/bin/ls"


@pytest.mark.skipif(not DARWIN, reason="a real extended ACL is made with macOS `chmod +a`")
def test_an_ls_planted_on_path_cannot_hide_an_acl(env, tmp_path, monkeypatch):
    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "ls").write_text("#!/bin/sh\necho 'drwx------  2 x  staff  64 Jan  1 00:00 x'\nexit 0\n")
    os.chmod(fake / "ls", 0o755)
    subprocess.run(["/bin/chmod", "+a", "user:nobody allow read", _key(env)], check=True)
    monkeypatch.setenv("PATH", str(fake) + os.pathsep + os.environ.get("PATH", ""))
    with pytest.raises(H.HandStartError, match="extended ACL"):
        H.read_key(env, "acme-archive")


def test_a_fifo_swapped_in_after_the_check_does_not_hang_the_key_read(env, monkeypatch):
    import threading
    k = _key(env)
    real = C.check

    def swap(folder, archive=None, **kw):
        rep = real(folder, archive, **kw)
        os.unlink(k)
        os.mkfifo(k, 0o600)
        return rep
    monkeypatch.setattr(C, "check", swap)
    monkeypatch.setattr(H, "acl_problems", lambda paths: [])
    out = {}

    def run():
        try:
            H.read_key(env, "acme-archive")
            out["r"] = "started"
        except H.HandStartError as e:
            out["r"] = str(e)
    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(10)
    hung = t.is_alive()
    if hung:                                                   # unblock the stuck open so the run can go on
        try:
            os.close(os.open(k, os.O_WRONLY | os.O_NONBLOCK))
        except OSError:
            pass
        t.join(5)
    assert not hung, "the key read blocked opening a FIFO"
    assert "changed while" in out["r"]
