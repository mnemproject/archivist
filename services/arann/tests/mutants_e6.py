"""Mutation check for arann/custsched.py (E6) and the custodian branch of custodian_task.begin: `python services/arann/tests/mutants_e6.py` (see mutants_e2.py; needs the room's sealed package, MNEM_READING_ROOM_DIR).

Each mutant is one text edit of custsched.py or custodian_task.py, written to a temp copy of the arann package; the E6, E2, SA3 and SA4 tests (E6 builds its
environments with the E2 test helpers) run against it and must FAIL (killed). Prints killed/survived; exits 1 if any survives that is not in EXPLAINED (an equivalent mutant, with its reason)."""
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
PKG = HERE.parent / "arann"
TESTS = ("test_e6_custsched.py", "test_e2_custenv.py", "test_sa3_custodian_task.py", "test_sa4_tenantenv.py")

M = [
    ("plan: unsound environment allowed", "custsched.py", "    if not rep.ok:\n        raise ScheduleError(\"the environment is not sound, so no task is planned", "    if False:\n        raise ScheduleError(\"the environment is not sound, so no task is planned"),
    ("plan: registers true", "custsched.py", "            \"registers\": False, \"limits\": LIMITS,\n            \"steps\"", "            \"registers\": True, \"limits\": LIMITS,\n            \"steps\""),
    ("plan: grant widened", "custsched.py", "\"anything_else\": False}", "\"anything_else\": True}"),
    ("plan: grant names the vault", "custsched.py", "\"grant\": {\"folder\": folder,", "\"grant\": {\"folder\": os.path.join(folder, \"vault\"),"),
    ("plan: task error not turned into a refusal", "custsched.py", "    except custodian_task.TaskError as e:\n        raise ScheduleError(str(e)) from None", "    except custodian_task.TaskError as e:\n        raise"),
    ("plan: ignores the schedule", "custsched.py", "custodian_task.generate(archive, folder, every_hours=every_hours)", "custodian_task.generate(archive, folder)"),
    ("record: any task name", "custsched.py", "    if task_id != custodian_task.task_id(archive):\n        raise ScheduleError(\"the task must be named", "    if False:\n        raise ScheduleError(\"the task must be named"),
    ("record: unsound environment allowed", "custsched.py", "    if not rep.ok:\n        raise ScheduleError(\"the environment is not sound: \"", "    if False:\n        raise ScheduleError(\"the environment is not sound: \""),
    ("record: another recorded task replaced", "custsched.py", "    if old is not None and old.get(\"scheduled_task_id\") != task_id:", "    if False:"),
    ("record: unreadable old record ignored", "custsched.py", "    old, bad = _read_record(folder)\n    if bad:\n        raise ScheduleError(\"; \".join(bad))", "    old, bad = _read_record(folder)"),
    ("record: own record not validated", "custsched.py", "    bad = _record_problems(rec, folder, archive)\n    if bad:\n        raise ScheduleError(\"; \".join(bad))\n    custenv._write_atomic", "    custenv._write_atomic"),
    ("record: written into the sidecar", "custsched.py", "TASK_FILE = \"task.json\"", "TASK_FILE = \"environment.json\""),
    ("rec: unknown field allowed", "custsched.py", "    p = [f\"unknown field in task.json\" for k in rec if k not in FIELDS][:1]", "    p = []"),
    ("rec: missing field allowed", "custsched.py", "    p += [f\"task.json is missing {k!r}\" for k in FIELDS if k not in rec]\n    if p:\n        return p", "    if p:\n        return p"),
    ("rec: schema not compared", "custsched.py", "    if rec[\"schema\"] != SCHEMA:", "    if False:"),
    ("rec: archive not compared", "custsched.py", "    if rec[\"archive\"] != archive:", "    if False:"),
    ("rec: task id not compared", "custsched.py", "    if rec[\"scheduled_task_id\"] != custodian_task.task_id(archive):", "    if False:"),
    ("rec: folder not compared", "custsched.py", "    if not (isinstance(rec[\"folder\"], str) and os.path.realpath(rec[\"folder\"]) == os.path.realpath(folder)):", "    if False:"),
    ("rec: cron not compared", "custsched.py", "        if custodian_task.cron_for(ev) != rec[\"cron\"]:", "        if False:"),
    ("rec: schedule not validated", "custsched.py", "    except custodian_task.TaskError:\n        p.append(\"task.json's schedule is not an allowed one\")", "    except custodian_task.TaskError:\n        pass"),
    ("rec: time not validated", "custsched.py", "    if not (isinstance(rec[\"registered_at\"], str) and _ISO.fullmatch(rec[\"registered_at\"])):", "    if False:"),
    ("rec: non-object allowed", "custsched.py", "    if not isinstance(rec, dict):\n        return [\"task.json is not an object\"]", "    if not isinstance(rec, dict):\n        return []"),
    ("read: loose mode allowed", "custsched.py", " or stat.S_IMODE(st.st_mode) != 0o600:\n        return None, [\"task.json is not a plain", ":\n        return None, [\"task.json is not a plain"),
    ("read: links allowed", "custsched.py", "or st.st_nlink != 1 or st.st_uid", "or st.st_uid"),
    ("read: symlink allowed", "custsched.py", "if not stat.S_ISREG(st.st_mode) or st.st_nlink", "if st.st_nlink"),
    ("read: owner not checked", "custsched.py", " or st.st_uid != os.geteuid() or stat.S_IMODE", " or stat.S_IMODE"),
    ("read: oversized allowed", "custsched.py", "    if st.st_size > MAX_BYTES:\n        return None, [\"task.json is too large\"]", "    if False:\n        pass"),
    ("read: symlink followed on open", "custsched.py", "os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)", "os.open(path, os.O_RDONLY | os.O_NONBLOCK)"),
    # ── review round 2: ACLs in plan/record/run, the record read's FIFO and inode recheck, the temp file
    ("plan: acl not checked", "custsched.py", "    acl = _acl(folder)\n    if acl:\n        raise ScheduleError(\"the environment is not sound, so no task is planned", "    acl = []\n    if acl:\n        raise ScheduleError(\"the environment is not sound, so no task is planned"),
    ("record: acl not checked", "custsched.py", "    acl = _acl(folder)\n    if acl:\n        raise ScheduleError(\"the environment is not sound: \"", "    acl = []\n    if acl:\n        raise ScheduleError(\"the environment is not sound: \""),
    ("run: acl not checked", "custsched.py", "    acl = _acl(folder)\n    if acl:\n        raise tenantenv.EnvCheckError", "    acl = []\n    if acl:\n        raise tenantenv.EnvCheckError"),
    ("acl: key not examined", "custsched.py", "os.path.join(folder, custenv.VAULT),\n                                  os.path.join(folder, custenv.VAULT, custenv.KEY_FILE)])", "os.path.join(folder, custenv.VAULT)])"),
    ("read: open blocks on a FIFO", "custsched.py", "os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)", "os.open(path, os.O_RDONLY | os.O_NOFOLLOW)"),
    ("read: no recheck after open", "custsched.py", "            if (fst.st_ino, fst.st_dev) != (st.st_ino, st.st_dev) or not stat.S_ISREG(fst.st_mode) or fst.st_nlink != 1:\n                return None", "            if False:\n                return None"),
    ("write: temp file kept on failure", "custenv.py", "    except BaseException:\n        with contextlib.suppress(OSError):\n            os.unlink(tmp)\n        raise", "    except BaseException:\n        raise"),
    ("write: temp name is the pid alone", "custenv.py", "    tmp = f\"{path}.{os.getpid()}.{secrets.token_hex(4)}.tmp\"", "    tmp = f\"{path}.{os.getpid()}.tmp\""),

    ("read: bad json allowed", "custsched.py", "    except (OSError, ValueError, RecursionError):\n        return None, [\"task.json cannot be read as JSON\"]", "    except (OSError, ValueError, RecursionError):\n        return None, []"),
    ("status: unsound record accepted", "custsched.py", "rec if rec is not None and not bad and not _record_problems(rec, folder, archive) else None", "rec"),
    ("require: environment check skipped", "custsched.py", "    rep = custenv.check(folder, archive)\n    if not rep.ok:\n        raise tenantenv.EnvCheckError", "    rep = custenv.check(folder, archive)\n    if False:\n        raise tenantenv.EnvCheckError"),
    ("require: missing record allowed", "custsched.py", "    if rec is None and not bad:\n        bad = [", "    if False:\n        bad = ["),
    ("require: record not validated", "custsched.py", "    bad = bad or _record_problems(rec, folder, archive)", "    bad = bad"),
    ("require: refusal not raised", "custsched.py", "    if bad:\n        raise tenantenv.EnvCheckError(\"run refused outside", "    if False:\n        raise tenantenv.EnvCheckError(\"run refused outside"),
    ("begin: custodian environment treated as tenant", "custodian_task.py", "    if _is_custodian_env(folder, archive):", "    if False:"),
    ("begin: every environment treated as custodian", "custodian_task.py", "    if _is_custodian_env(folder, archive):", "    if True:"),
    ("begin: kind not compared", "custodian_task.py", "    if isinstance(sc, dict) and sc.get(\"kind\") == tenantenv.CUSTODIAN_KIND:", "    if True:"),
    ("begin: custodian run skips the task record", "custodian_task.py", "        custsched.require_task(folder, archive)", "        custenv_check_only = True"),
    ("cli: refusal exits 0", "custsched.py", "        print(f\"REFUSED: {e}\")\n        return 1", "        print(f\"REFUSED: {e}\")\n        return 0"),
    ("custodian: sidecar kind alone decides", "custodian_task.py", "    if os.path.lexists(os.path.join(folder, custenv.VAULT, custenv.KEY_FILE)):\n        return True", "    if False:\n        return True"),
    ("custodian: package header ignored", "custodian_task.py", "            return sp.peek_header(sp.read_container(pkg))[\"kind\"] == tenantenv.CUSTODIAN_KIND", "            return False"),
    ("custodian: any package marks it", "custodian_task.py", "            return sp.peek_header(sp.read_container(pkg))[\"kind\"] == tenantenv.CUSTODIAN_KIND", "            return True"),
    ("custodian: key file opened", "custodian_task.py", "    if os.path.lexists(os.path.join(folder, custenv.VAULT, custenv.KEY_FILE)):\n        return True", "    if open(os.path.join(folder, custenv.VAULT, custenv.KEY_FILE), \"rb\") if os.path.lexists(os.path.join(folder, custenv.VAULT, custenv.KEY_FILE)) else False:\n        return True"),
    ("plan: limits dropped", "custsched.py", "\"registers\": False, \"limits\": LIMITS,", "\"registers\": False, \"limits\": [],"),
]


#: survivors that are EQUIVALENT to the original (no test can tell them apart by outcome); reported, not counted as failures
EXPLAINED = {
    "read: symlink allowed": "a symlink's own lstat mode is never 0600 by default, and one lchmod'ed to 0600 still fails the "
                             "O_NOFOLLOW open (ELOOP), and a FIFO fails the fstat recheck: the record is refused either way, "
                             "only the message differs",
    "read: symlink followed on open": "lstat already refuses a symlink; one swapped in after lstat is opened only if it "
                                      "leads to the very inode lstat saw (the fstat recheck), i.e. the same plain 0600 file "
                                      "of ours with one link: the same bytes are read",
}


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
    survived, explained, srcs = [], [], {n: (PKG / n).read_text() for n in {m[1] for m in M}}  # ship-closure: optional (the two arann modules named in the table above)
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
        why = EXPLAINED.get(name) if not killed else None
        print(("KILLED  " if killed else "EXPLAINED" if why else "SURVIVED"), name, f"({why})" if why else "", flush=True)
        if why:
            explained.append(name)
        elif not killed:
            survived.append(name)
    print(f"{len(M) - len(survived) - len(explained)} killed, {len(explained)} explained (equivalent), {len(survived)} survived")
    return 1 if survived else 0


if __name__ == "__main__":
    sys.exit(main())
