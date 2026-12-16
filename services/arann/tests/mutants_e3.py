"""Mutation check for arann/custhand.py (E3): `python services/arann/tests/mutants_e3.py` (see mutants_e2.py; needs the room's sealed package, MNEM_READING_ROOM_DIR).

Each mutant is one text edit of custhand.py, written to a temp copy of the arann package; the E3 tests (which build their
environments with the E2 test helpers) run against it and must FAIL (killed). Prints killed/survived; exits 1 if any survives."""
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
PKG = HERE.parent / "arann"
TESTS = ("test_e3_custhand.py", "test_e2_custenv.py", "test_sa4_tenantenv.py")

M = [
    ("gate: environment check skipped", "custhand.py", "    if not rep.ok:\n        raise HandStartError(\"the hand will not start: \" + \"; \".join(rep.problems))", "    if False:\n        raise HandStartError(\"the hand will not start: \" + \"; \".join(rep.problems))"),
    ("gate: archive name not validated", "custhand.py", "    if not tenantenv.valid_archive(archive):\n        raise HandStartError(\"the archive must be named", "    if False:\n        raise HandStartError(\"the archive must be named"),
    ("gate: agent user resolved but not applied", "custhand.py", "    if agent_uid is not None:\n        bad = separation_problems", "    if False:\n        bad = separation_problems"),
    ("gate: agent user name ignored", "custhand.py", "    if agent_user is not None:\n        agent_uid, agent_gids = resolve_user(agent_user)", "    if False:\n        agent_uid, agent_gids = resolve_user(agent_user)"),
    ("gate: separation problems not raised", "custhand.py", "        if bad:\n            raise HandStartError(\"the hand will not start: \" + \"; \".join(bad))", "        if False:\n            raise HandStartError(\"the hand will not start: \" + \"; \".join(bad))"),
    ("gate: check run on the wrong kind (tenant)", "custhand.py", "rep = custenv.check(folder, archive)", "rep = tenantenv.check(folder, archive)"),
    ("key: missing file allowed", "custhand.py", "        raise HandStartError(\"the key file is missing\") from None", "        return \"\""),
    ("key: symlink followed", "custhand.py", "os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)", "os.O_RDONLY | os.O_NONBLOCK)"),
    ("key: open blocks on a FIFO", "custhand.py", "os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)", "os.O_RDONLY | os.O_NOFOLLOW)"),
    ("acl: ls taken from PATH", "custhand.py", "LS = \"/bin/ls\"", "LS = \"ls\""),
    ("key: swap by inode not noticed", "custhand.py", "        if (st.st_ino, st.st_dev) != (seen.st_ino, seen.st_dev):", "        if False:"),
    ("key: non-regular file allowed", "custhand.py", "if not stat.S_ISREG(st.st_mode) or stat.S_IMODE(st.st_mode) != 0o600 or st.st_uid != os.geteuid() or st.st_nlink != 1:", "if stat.S_IMODE(st.st_mode) != 0o600 or st.st_uid != os.geteuid() or st.st_nlink != 1:"),
    ("key: mode not checked on the open file", "custhand.py", "or stat.S_IMODE(st.st_mode) != 0o600 or st.st_uid != os.geteuid() or st.st_nlink != 1:", "or st.st_uid != os.geteuid() or st.st_nlink != 1:"),
    ("key: owner not checked on the open file", "custhand.py", "or st.st_uid != os.geteuid() or st.st_nlink != 1:\n            raise HandStartError(\"the key file is not a plain", "or st.st_nlink != 1:\n            raise HandStartError(\"the key file is not a plain"),
    ("key: links not checked on the open file", "custhand.py", "or st.st_uid != os.geteuid() or st.st_nlink != 1:\n            raise HandStartError(\"the key file is not a plain", "or st.st_uid != os.geteuid():\n            raise HandStartError(\"the key file is not a plain"),
    ("key: empty file allowed", "custhand.py", "        if st.st_size == 0 or st.st_size > MAX_KEY_BYTES:", "        if st.st_size > MAX_KEY_BYTES:"),
    ("key: huge file allowed", "custhand.py", "        if st.st_size == 0 or st.st_size > MAX_KEY_BYTES:", "        if st.st_size == 0:"),
    ("key: binary decoded loosely", "custhand.py", "key = raw.decode(\"utf-8\").strip()", "key = raw.decode(\"utf-8\", \"ignore\").strip()"),
    ("key: blank key allowed", "custhand.py", "    if not key:\n        raise HandStartError(\"the key file is empty\")", "    if False:\n        raise HandStartError(\"the key file is empty\")"),
    ("key: not stripped", "custhand.py", "key = raw.decode(\"utf-8\").strip()", "key = raw.decode(\"utf-8\")"),
    ("user: owner bits ignored", "custhand.py", "    if uid == st.st_uid:\n        bits = (m >> 6) & 7", "    if False:\n        bits = (m >> 6) & 7"),
    ("user: group bits ignored", "custhand.py", "    elif st.st_gid in gids:\n        bits = (m >> 3) & 7", "    elif False:\n        bits = (m >> 3) & 7"),
    ("user: group bits taken from other", "custhand.py", "        bits = (m >> 3) & 7\n    else:", "        bits = m & 7\n    else:"),
    ("user: other bits ignored", "custhand.py", "    else:\n        bits = m & 7\n    return bits & want == want", "    else:\n        bits = 0\n    return bits & want == want"),
    ("user: any bit is enough", "custhand.py", "    return bits & want == want", "    return bits & want != 0"),
    ("user: folder search not required", "custhand.py", "            if not _can(os.lstat(d), uid, tuple(gids), 1):\n                return False", "            pass"),
    ("user: file read bit not required", "custhand.py", "        return _can(os.lstat(os.path.join(chain[-1], custenv.KEY_FILE)), uid, tuple(gids), 4)", "        return True"),
    ("user: unreadable path counts as readable", "custhand.py", "    except OSError:\n        return False\n\n\ndef resolve_user", "    except OSError:\n        return True\n\n\ndef resolve_user"),
    ("user: owner-is-agent not flagged", "custhand.py", "    if owner == agent_uid:", "    if False:"),
    ("user: readability not flagged", "custhand.py", "    if agent_can_read(folder, agent_uid, agent_gids):", "    if False:"),
    ("user: unknown user accepted", "custhand.py", "        raise HandStartError(\"the agent user named does not exist on this machine\") from None", "        return (-1, ())"),
    ("user: supplementary groups dropped", "custhand.py", "gids = {pw.pw_gid} | {g.gr_gid for g in grp.getgrall() if agent_user in g.gr_mem}", "gids = {pw.pw_gid}"),
    ("cli: refusal exits 0", "custhand.py", "        print(f\"REFUSED: {e}\")\n        return 1", "        print(f\"REFUSED: {e}\")\n        return 0"),
    ("acl: not checked", "custhand.py", "    if acl:\n        raise HandStartError", "    if False:\n        raise HandStartError"),
    ("acl: folder not examined", "custhand.py", "acl_problems([folder, os.path.join(folder, custenv.VAULT), key_path])", "acl_problems([os.path.join(folder, custenv.VAULT), key_path])"),
    ("acl: vault not examined", "custhand.py", "acl_problems([folder, os.path.join(folder, custenv.VAULT), key_path])", "acl_problems([folder, key_path])"),
    ("acl: key not examined", "custhand.py", "acl_problems([folder, os.path.join(folder, custenv.VAULT), key_path])", "acl_problems([folder, os.path.join(folder, custenv.VAULT)])"),
    ("acl: darwin entries ignored", "custhand.py", "    return [\"an extended ACL is set (the mode bits are not the whole access)\"] if entries else []", "    return []"),
    ("acl: darwin ls failure allowed", "custhand.py", "    if r.returncode != 0:\n        return [\"ACLs cannot be examined here (ls failed)\"]", "    if False:\n        return []"),
    ("acl: darwin ls error allowed", "custhand.py", "    except (OSError, subprocess.SubprocessError):\n        return [\"ACLs cannot be examined here (ls failed)\"]", "    except (OSError, subprocess.SubprocessError):\n        return []"),
    ("acl: linux access attribute ignored", "custhand.py", "n in (\"system.posix_acl_access\", \"system.posix_acl_default\")", "n in (\"system.posix_acl_default\",)"),
    ("acl: linux default attribute ignored", "custhand.py", "n in (\"system.posix_acl_access\", \"system.posix_acl_default\")", "n in (\"system.posix_acl_access\",)"),
    ("acl: linux other errors allowed", "custhand.py", "found = [] if e.errno in (errno.ENOTSUP, errno.ENODATA) else [\"ACLs cannot be examined here\"]", "found = []"),
    ("acl: unexaminable platform allowed", "custhand.py", "            found = [\"ACLs cannot be examined on this platform\"]", "            found = []"),
    ("seen: lstat taken after the check", "custhand.py", "        seen = os.lstat(key_path)                     # BEFORE the check: the opened file must be this one", "        seen = None"),
    ("seen: missing key before the check accepted", "custhand.py", "    if seen is None:\n        raise HandStartError(\"the key file is missing\")", "    if False:\n        raise HandStartError(\"the key file is missing\")"),
]


def baseline_is_green() -> bool:
    """The unmutated package must pass the tests, or every mutant would look killed."""
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        shutil.copytree(PKG, root / "arann", ignore=shutil.ignore_patterns("__pycache__"))
        (root / "tests").mkdir()
        (root / "tests" / "__init__.py").write_text("")
        for t in (*TESTS, "conftest.py"):
            shutil.copy(HERE / t, root / "tests" / t)  # ship-closure: optional (the test files named in TESTS above)
        r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-W", "ignore",
                            *[f"tests/{t}" for t in TESTS]], cwd=root, capture_output=True, text=True,
                           env={**os.environ, "PYTHONPATH": os.pathsep.join([str(root), os.environ.get("PYTHONPATH", "")])})
    print(r.stdout.strip().splitlines()[-1] if r.stdout.strip() else r.stderr[-300:])
    return r.returncode == 0


def main() -> int:
    if not baseline_is_green():
        print("the unmutated baseline FAILS: fix the tests first")
        return 2
    survived, srcs = [], {n: (PKG / n).read_text() for n in {m[1] for m in M}}  # ship-closure: optional (the two arann modules named in the table above)
    for name, mod, old, new in M:
        assert srcs[mod].count(old) == 1, f"mutant {name!r}: pattern must match exactly once ({srcs[mod].count(old)})"
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            shutil.copytree(PKG, root / "arann", ignore=shutil.ignore_patterns("__pycache__"))
            (root / "arann" / mod).write_text(srcs[mod].replace(old, new))
            (root / "tests").mkdir()
            (root / "tests" / "__init__.py").write_text("")
            shutil.copy(HERE / "conftest.py", root / "tests" / "conftest.py")
            for t in TESTS:
                shutil.copy(HERE / t, root / "tests" / t)  # ship-closure: optional (the test files named in TESTS above)
            r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", "-W", "ignore",
                                *[f"tests/{t}" for t in TESTS]], cwd=root, capture_output=True, text=True,
                               env={**os.environ, "PYTHONPATH": os.pathsep.join([str(root), os.environ.get("PYTHONPATH", "")])})
        killed = r.returncode == 1 and "failed" in r.stdout            # a collection error or crash is not a kill
        print(("KILLED  " if killed else "SURVIVED"), name, flush=True)
        if not killed:
            survived.append(name)
    print(f"{len(M) - len(survived)} killed, {len(survived)} survived")
    return 1 if survived else 0


if __name__ == "__main__":
    sys.exit(main())
