"""Mutation check for arann/tenantadd.py (SA10): `python services/arann/tests/mutate_sa10.py` (run it in the background).
Each mutant is one text edit written to a temp copy of the arann package; the SA10 test file runs against it and must FAIL."""
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
PKG = HERE.parent / "arann"
TESTS = ("test_sa10_tenant_add.py",)
HELPERS = ("conftest.py",)
R = "tenantadd.py"
# EQUIVALENT mutants, deliberately not run (each is a redundant guard, not an untested rule):
#  - "ports: non-regular file allowed": a directory fails the hard-link count and a FIFO yields no JSON, so the same AddError follows;
#  - "ports: size unbounded" / "ports: read unbounded": each bound alone suffices (an over-long read is truncated and then is not JSON);
#  - "ports: bool accepted": True is 1, below the lowest allowed port, so the range check refuses it either way.
# More EQUIVALENT mutants, deliberately not run:
#  - "folder followed as a link after the prompt" (the vault open): a vault swapped for a link to a DIFFERENT folder fails the
#    vault identity check, and a link to the SAME inode writes into the right folder anyway;
#  - "partial removed after the rename": after the rename the partial path no longer exists, so removing it is a no-op;
#  - "folder not resolved before the prompt", "chain not opened component by component", "chain follows links": a parent
#    swapped for a link or a look-alike changes the folder's identity (device and inode), which the identity checks refuse;
#    a link to the same inode lands the key in the right folder. The component-wise open is defence in depth.
# - "an existing folder allowed": the explicit exists check is now redundant with the exclusive mkdir of the folder name (it
#   refuses an existing folder the same way, with the same effects); the race test pins the mkdir.
M = [
            ("root link allowed", "    if not stat.S_ISDIR(st.st_mode):\n        raise AddError(\"the root must", "    if False:\n        raise AddError(\"the root must"),
    ("root owner unchecked", "    if st.st_uid != os.geteuid():\n        raise AddError(\"the root folder is not ours\")", "    if False:\n        raise AddError(\"the root folder is not ours\")"),
    ("root group-writable allowed", "if stat.S_IMODE(st.st_mode) & 0o022:", "if stat.S_IMODE(st.st_mode) & 0o002:"),
    ("root world-writable allowed", "if stat.S_IMODE(st.st_mode) & 0o022:", "if stat.S_IMODE(st.st_mode) & 0o020:"),
    ("sidecar not validated first", "    if probs:\n        raise AddError(\"; \".join(probs))", "    if False:\n        raise AddError(\"; \".join(probs))"),
        ("no partial folder: built in place", "            os.rename(partial, folder)", "            pass"),
    ('partial mode not 0700', '            os.mkdir(partial, 0o700)\n            os.chmod(partial, 0o700)', '            os.mkdir(partial, 0o755)\n            os.chmod(partial, 0o755)'),
    ('vault mode not 0700', '            os.mkdir(os.path.join(partial, T.VAULT), 0o700)\n            os.chmod(os.path.join(partial, T.VAULT), 0o700)', '            os.mkdir(os.path.join(partial, T.VAULT), 0o755)\n            os.chmod(os.path.join(partial, T.VAULT), 0o755)'),
    ("sidecar mode not 0600", "        os.fchmod(fd, 0o600)\n        with os.fdopen(fd, \"w\") as f:\n            fd = -1\n            f.write(json.dumps(sc", "        os.fchmod(fd, 0o644)\n        with os.fdopen(fd, \"w\") as f:\n            fd = -1\n            f.write(json.dumps(sc"),
    ("sidecar written without O_EXCL", "os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)\n    try:\n        os.fchmod(fd, 0o600)\n        with os.fdopen(fd, \"w\") as f:\n            fd = -1\n            f.write(json.dumps(sc", "os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)\n    try:\n        os.fchmod(fd, 0o600)\n        with os.fdopen(fd, \"w\") as f:\n            fd = -1\n            f.write(json.dumps(sc"),
    ("sidecar written through a link", "os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)\n    try:\n        os.fchmod(fd, 0o600)\n        with os.fdopen(fd, \"w\") as f:\n            fd = -1\n            f.write(json.dumps(sc", "os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)\n    try:\n        os.fchmod(fd, 0o600)\n        with os.fdopen(fd, \"w\") as f:\n            fd = -1\n            f.write(json.dumps(sc"),
    ("parent folder not synced", "        _fsync_dir(rootp)\n", "        pass\n"),
    ('partial left behind on failure', '            if not landed:\n                shutil.rmtree(partial, ignore_errors=True)', '            if not landed:\n                pass'),
    ("credential from a non-terminal", "    if not getattr(stdin, \"isatty\", lambda: False)():", "    if not hasattr(stdin, \"isatty\"):"),
    ("no terminal check at all", "    if not getattr(stdin, \"isatty\", lambda: False)():", "    if False:"),
    ("environment not checked first", "    if problems:\n        raise AddError(\"not a sound", "    if False:\n        raise AddError(\"not a sound"),
    ("replace without --replace", "    if os.path.lexists(os.path.join(folder, T.VAULT, CREDENTIAL_FILE)) and not replace:", "    if False:"),
    ("echo fallback allowed", "        warnings.simplefilter(\"error\", _getpass.GetPassWarning)", "        warnings.simplefilter(\"ignore\", _getpass.GetPassWarning)"),
    ("key shape not checked", "    if not isinstance(value, str) or not _KEY_RE.fullmatch(value.strip()) or value != value.strip():", "    if not isinstance(value, str):"),
    ("key shape by search", "_KEY_RE.fullmatch(value.strip())", "_KEY_RE.search(value.strip())"),
    ("whitespace around the key allowed", " or value != value.strip():", ":"),
        ("handle not judged (owner/mode)", "    if st.st_uid != os.geteuid() or stat.S_IMODE(st.st_mode) != 0o700:\n        os.close(fd)", "    if False:\n        os.close(fd)"),
    ("handle mode 0755 allowed", "stat.S_IMODE(st.st_mode) != 0o700:\n        os.close(fd)", "stat.S_IMODE(st.st_mode) & 0o007:\n        os.close(fd)"),
    ("vault opened by path after the prompt", "        vfd = _open_dir_at(T.VAULT, \"vault/\", dir_fd=ffd)", "        vfd = _open_dir_at(os.path.join(folder, T.VAULT), \"vault/\")"),
    ("temp file without O_EXCL", "os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=vfd)", "os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600, dir_fd=vfd)"),
        ("temp file raw error", "        except OSError:\n            raise AddError(\"could not make the temporary", "        except ZeroDivisionError:\n            raise AddError(\"could not make the temporary"),
    ("temp name fixed", "    tmp = f\".{CREDENTIAL_FILE}.{secrets.token_hex(8)}.tmp\"", "    tmp = f\".{CREDENTIAL_FILE}.tmp\""),
    ("leftovers kept", "                    os.unlink(n, dir_fd=vfd)\n                    removed += 1", "                    removed += 1"),
    ("leftovers unreported", "        if removed:\n            print(", "        if False:\n            print("),
    ("credential file mode not 0600", "        os.fchmod(fd, 0o600)\n            with os.fdopen(fd, \"w\") as f:\n                fd = -1\n                f.write(value", "        os.fchmod(fd, 0o644)\n            with os.fdopen(fd, \"w\") as f:\n                fd = -1\n                f.write(value"),
    ("a concurrent credential overwritten", "                    os.link(tmp, CREDENTIAL_FILE, src_dir_fd=vfd, dst_dir_fd=vfd, follow_symlinks=False)   # never an overwrite\n                    os.unlink(tmp, dir_fd=vfd)", "                    os.replace(tmp, CREDENTIAL_FILE, src_dir_fd=vfd, dst_dir_fd=vfd)"),
    ("replace does not replace", "                if replace:\n                    os.replace(", "                if False:\n                    os.replace("),
    ("vault directory not synced", "            os.fsync(vfd)\n", "            pass\n"),
    ("the key is printed", "    print(f\"wrote vault/{CREDENTIAL_FILE} (mode 0600)\", file=out)", "    print(f\"wrote vault/{CREDENTIAL_FILE} {value}\", file=out)"),
    ("the key is returned", "    return {\"file\": f\"vault/{CREDENTIAL_FILE}\", \"mode\": \"0600\"}", "    return {\"file\": f\"vault/{CREDENTIAL_FILE}\", \"mode\": \"0600\", \"key\": value}"),
    ("the prompt is echoed", "getpass: Callable[[str], str] = _getpass.getpass", "getpass: Callable[[str], str] = lambda p: input(p)"),
    ("temp left behind", "            try:\n                os.unlink(tmp, dir_fd=vfd)\n            except OSError:\n                pass\n    finally:", "            pass\n    finally:"),
                ("claim written after the rename", "        claims[name] = folder                                # the claim FIRST: a kill at any later point keeps it\n        try:\n            _write_claims(cpath, claims)\n        except OSError as e:\n            raise AddError(f\"could not record the environment claim ({type(e).__name__})\") from None\n", ""),
    ("claims checked after the build", "        held = claims.get(name)\n        if held is not None and held != folder and os.path.lexists(held):", "        held = None\n        if held is not None and held != folder and os.path.lexists(held):"),
    ("a live claim elsewhere allowed", "if held is not None and held != folder and os.path.lexists(held):", "if False:"),
    ("a stale claim blocks forever", "if held is not None and held != folder and os.path.lexists(held):", "if held is not None and held != folder:"),
    ('claim not written', '        claims[name] = folder                                # the claim FIRST: a kill at any later point keeps it\n        try:\n            _write_claims(cpath, claims)', '        claims[name] = folder\n        try:\n            pass'),
    ('claim kept when the build fails', '                if prev is None:\n                    claims.pop(name, None)\n                else:\n                    claims[name] = prev\n                try:\n                    _write_claims(cpath, claims)\n                except OSError:\n                    pass\n            if isinstance(e, OSError):', '                pass\n            if isinstance(e, OSError):'),
    ("claims file mode not 0600", "os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)\n    try:\n        os.fchmod(fd, 0o600)\n        with os.fdopen(fd, \"w\") as f:\n            fd = -1\n            f.write(json.dumps(doc", "os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)\n    try:\n        os.fchmod(fd, 0o644)\n        with os.fdopen(fd, \"w\") as f:\n            fd = -1\n            f.write(json.dumps(doc"),
    ("claims dir mode not 0700", "    os.makedirs(d, mode=0o700, exist_ok=True)\n    if stat.S_IMODE(os.lstat(d).st_mode) != 0o700:\n        os.chmod(d, 0o700)", "    os.makedirs(d, mode=0o755, exist_ok=True)"),
    ("corrupt claims reset", "            raise AddError(\"the environment claims file is not readable; it is not reset, fix or remove it\") from None", "            return {}"),
    ("claims shape unchecked", "    if not isinstance(doc, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in doc.items()):", "    if False:"),
    ("claims file followed as a link", "        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)\n    except FileNotFoundError:", "        fd = os.open(path, os.O_RDONLY)\n    except FileNotFoundError:"),
    ("no lock around the claims", "        fcntl.flock(lockfd, fcntl.LOCK_EX)", "        pass"),
    ("ports: an unknown archive gets a port", "    if name not in table:", "    if False:"),
    ("ports: port taken from nowhere", "    return table[name]", "    return 8078"),
    ("ports: file missing treated as empty", "    except FileNotFoundError:\n        raise AddError(_missing_message(path)) from None\n    if not stat.S_ISDIR", "    except FileNotFoundError:\n        return {}\n    if not stat.S_ISDIR"),
    ("ports: folder owner unchecked", "dst.st_uid != os.geteuid() or stat.S_IMODE(dst.st_mode) & 0o022:", "stat.S_IMODE(dst.st_mode) & 0o022:"),
    ("ports: folder group-writable allowed", "stat.S_IMODE(dst.st_mode) & 0o022:", "stat.S_IMODE(dst.st_mode) & 0o002:"),
    ("ports: folder a link allowed", "if not stat.S_ISDIR(dst.st_mode) or dst.st_uid", "if dst.st_uid"),
    ("ports: file followed as a link", "fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)\n    except FileNotFoundError:\n        raise AddError(_missing_message(path)) from None\n    except OSError:", "fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)\n    except FileNotFoundError:\n        raise AddError(_missing_message(path)) from None\n    except OSError:"),
    ("ports: file owner unchecked", "if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_nlink != 1:", "if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:"),
    ("ports: hard links allowed", "if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_nlink != 1:", "if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid():"),
        ("ports: any mode allowed", "        if stat.S_IMODE(st.st_mode) not in (0o600, 0o400):", "        if False:"),
    ("ports: group-readable allowed", "        if stat.S_IMODE(st.st_mode) not in (0o600, 0o400):", "        if stat.S_IMODE(st.st_mode) & 0o007:"),
    ("ports: executable allowed", "stat.S_IMODE(st.st_mode) not in (0o600, 0o400)", "stat.S_IMODE(st.st_mode) & 0o077"),
            ("ports: repeated key allowed", "        if k in out:\n            raise ValueError(\"a repeated key\")", "        if False:\n            raise ValueError(\"a repeated key\")"),
    ("ports: non-object accepted", "    if not isinstance(doc, dict) or not doc:", "    if False:"),
    ("ports: empty table accepted", "    if not isinstance(doc, dict) or not doc:", "    if not isinstance(doc, dict):"),
    ("ports: key shape unchecked", "if not isinstance(k, str) or not T.valid_archive(k) or k in _task._NOT_AN_ARCHIVE:", "if not isinstance(k, str):"),
    ("ports: reserved names allowed", " or k in _task._NOT_AN_ARCHIVE:", ":"),
    ("ports: value type unchecked", "if type(v) is not int or not PORT_MIN <= v <= PORT_MAX:", "if not PORT_MIN <= int(v) <= PORT_MAX:"),
        ("ports: low bound off", "PORT_MIN, PORT_MAX = 1024, 65535", "PORT_MIN, PORT_MAX = 1023, 65535"),
    ("ports: low bound far off", "PORT_MIN, PORT_MAX = 1024, 65535", "PORT_MIN, PORT_MAX = 1, 65535"),
    ("ports: high bound off", "PORT_MIN, PORT_MAX = 1024, 65535", "PORT_MIN, PORT_MAX = 1024, 65536"),
    ("ports: duplicate ports allowed", "    if len(set(doc.values())) != len(doc):", "    if False:"),
    ("ports: invalid json message echoes the content", "        raise AddError(f\"{path} is not strict JSON (a repeated key is refused). {_missing_message(path)}\") from None", "        raise AddError(f\"{path}: {data[:60]!r}\") from None"),
        ('claim rolled back after the rename', '            landed = os.path.exists(os.path.join(folder, T.SIDECAR)) and made_folder', '            landed = False'),
                    ("folder identity unchecked", "        if st_gone(fst, before[0]):", "        if False:"),
    ("vault identity unchecked", "    if st_gone(os.fstat(vfd), before[1]):", "    if False:"),
    ("identity compares only the device", "    return (a.st_dev, a.st_ino) != (b.st_dev, b.st_ino)", "    return a.st_dev != b.st_dev"),
    ("identity compares only the inode", "    return (a.st_dev, a.st_ino) != (b.st_dev, b.st_ino)", "    return a.st_ino != b.st_ino"),
    ("folder handle not judged", "        if fst.st_uid != os.geteuid() or stat.S_IMODE(fst.st_mode) != 0o700:", "        if False:"),
    ("default path not in the message", "(by default {DEFAULT_PORTS_PATH_TEXT}, under ARANN_HOME)", "(under ARANN_HOME)"),
    ("landed judged by the folder alone", "            landed = os.path.exists(os.path.join(folder, T.SIDECAR)) and made_folder", "            landed = made_folder"),
    ("landed never true when the sidecar is there", "            landed = os.path.exists(os.path.join(folder, T.SIDECAR)) and made_folder", "            landed = os.path.exists(os.path.join(folder, T.SIDECAR)) and not made_folder"),
    ("the exclusive mkdir is skipped", "                os.mkdir(folder, 0o700)                      # take the name exclusively: rename would replace an empty folder", "                pass"),
    ("the race refusal is swallowed", "                raise AddError(\"that environment folder appeared meanwhile; nothing was changed\") from None", "                pass"),
    ("the empty folder is left on failure", "                if made_folder:\n                    try:\n                        os.rmdir(folder)\n                    except OSError:\n                        pass\n", ""),
    ("made_folder never set", "            made_folder = True\n", ""),
    ("the docstring claims no value is shown", "Errors never echo a value from the file; only the unknown-archive message lists", "No value from the file is echoed in an error; the unknown-archive message lists"),
]


def main() -> int:
    survived = []
    srcs = {R: (PKG / R).read_text()}
    for name, old, new in M:
        assert srcs[R].count(old) == 1, f"mutant {name!r}: pattern must match exactly once ({srcs[R].count(old)})"
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            shutil.copytree(PKG, root / "arann", ignore=shutil.ignore_patterns("__pycache__"))
            (root / "arann" / R).write_text(srcs[R].replace(old, new))
            (root / "tests").mkdir()
            (root / "tests" / "__init__.py").write_text("")
            for t in (*TESTS, *HELPERS):
                shutil.copy(HERE / t, root / "tests" / t)  # ship-closure: optional (the test files named in TESTS and HELPERS above)
            r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", "-W", "ignore",
                                *[f"tests/{t}" for t in TESTS]], cwd=root, capture_output=True, text=True,
                               env={**os.environ, "PYTHONPATH": os.pathsep.join([str(root), os.environ.get("PYTHONPATH", "")])})
        killed = r.returncode == 1 and "failed" in r.stdout
        print(("KILLED  " if killed else "SURVIVED"), name, flush=True)
        if not killed:
            survived.append(name)
    print(f"{len(M) - len(survived)} killed, {len(survived)} survived")
    return 1 if survived else 0


if __name__ == "__main__":
    sys.exit(main())
