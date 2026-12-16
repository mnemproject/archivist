"""Mutation check for arann/custodian_runs.py (SA5) and its `arann status` wiring: `python services/arann/tests/mutate_sa5.py`.

Each mutant is one text edit of a module, written to a temp copy of the arann package; the SA5 test file runs against it
and must FAIL (killed). Prints killed/survived and exits 1 if any survives. A collection error or crash is not a kill."""
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
PKG = HERE.parent / "arann"
SERVICES = HERE.parent.parent                              # <repo>/services
DEPS = ("custodian-toolbox", "mnembook", "index", "bootstrap")     # the sibling packages the tests import beyond arann


def _pythonpath(root: Path) -> str:
    """The staged package first, then this checkout's dependency packages, then whatever the caller already set."""
    paths = [str(root), *(str(SERVICES / d) for d in DEPS if (SERVICES / d).is_dir())]
    if os.environ.get("PYTHONPATH"):
        paths.append(os.environ["PYTHONPATH"])
    return os.pathsep.join(paths)


TESTS = ("test_sa5_custodian_runs.py",)
HELPERS = ("test_sa4_tenantenv.py", "conftest.py")          # imported by the test file (make_env), not run

R = "custodian_runs.py"
# (name, module, old text (must match exactly once), new text)
M = [
    # ── shape and content
    ("shape: an extra field is allowed on read", R, "set(rec) != set(FIELDS)", "not set(FIELDS) <= set(rec)"),
    ("shape: a missing field is allowed on read", R, "set(rec) != set(FIELDS)", "not set(rec) <= set(FIELDS)"),
    ("shape: another schema is accepted", R, "    if rec[\"schema\"] != SCHEMA:", "    if False:"),
    ("shape: another archive's record is accepted", R, "    if rec[\"archive\"] != archive:", "    if False:"),
    ("shape: seq not tied to the file name", R, "rec[\"seq\"] == int(m.group(1)) and rec[\"run\"] == m.group(2))", "True)"),
    ("shape: run id not tied to the file name", R, " and rec[\"run\"] == m.group(2))", ")"),
    ("shape: seq 0 or a bool accepted", R, "type(rec[\"seq\"]) is int and rec[\"seq\"] > 0 and", "rec[\"seq\"] != -1 and"),
    ("shape: unknown status accepted", R, "    if rec[\"status\"] not in STATUSES:", "    if False:"),
    ("shape: bad times accepted", R, "    if t0 is None or t1 is None or t1 < t0:", "    if False:"),
    ("shape: end before start accepted on read", R, "    if t0 is None or t1 is None or t1 < t0:", "    if t0 is None or t1 is None:"),
    ("shape: counts not checked on read", R, "        _norm_counts(rec[\"counts\"])\n        ids", "        ids"),
    ("shape: rule ids not checked on read", R, "        ids, _more = _norm_rules(rec[\"rule_ids\"])", "        ids = rec[\"rule_ids\"]"),
    ("shape: hash not checked on read", R, "        _norm_hash(rec[\"digest_hash\"])\n    except", "        pass\n    except"),
    ("shape: rule id list order/dup not checked", R, "    if ids != rec[\"rule_ids\"]:", "    if False:"),
    ("input: counts may be negative", R, "return type(v) is int and 0 <= v <= MAX_COUNT", "return type(v) is int and v <= MAX_COUNT"),
    ("input: counts may be huge", R, "return type(v) is int and 0 <= v <= MAX_COUNT", "return type(v) is int and 0 <= v"),
    ("input: bool counts accepted", R, "return type(v) is int and 0 <= v <= MAX_COUNT", "return isinstance(v, int) and 0 <= v <= MAX_COUNT"),
    ("input: extra count keys accepted", R, "isinstance(c, dict) and set(c) == set(COUNT_FIELDS) and", "isinstance(c, dict) and set(COUNT_FIELDS) <= set(c) and"),
    ("input: missing count keys accepted", R, "isinstance(c, dict) and set(c) == set(COUNT_FIELDS) and", "isinstance(c, dict) and set(c) <= set(COUNT_FIELDS) and"),
    ("input: any string is a rule id", R, "all(isinstance(i, str) and _UUID.fullmatch(i) for i in ids)", "all(isinstance(i, str) for i in ids)"),
    ("input: a bare string is a rule id list", R, "isinstance(ids, (list, tuple)) and", "isinstance(ids, (list, tuple, str)) and"),
    ("input: rule ids not deduplicated", R, "        if i.lower() not in seen:\n            seen.append(i.lower())", "        seen.append(i.lower())"),
    ("input: rule ids not capped", R, "    return seen[:MAX_RULE_IDS], max(0, len(seen) - MAX_RULE_IDS)", "    return seen, 0"),
    ("input: the overflow count is dropped", R, "max(0, len(seen) - MAX_RULE_IDS)", "0"),
    ("input: hash may be anything", R, "    if h is not None and not (isinstance(h, str) and _HEX64.fullmatch(h)):", "    if False:"),
    ("input: run id may be anything", R, "    if not (isinstance(r, str) and _RUN_RE.fullmatch(r)):", "    if False:"),
    ("input: archive may be anything", R, "    if not tenantenv.valid_archive(a):", "    if False:"),
    ("input: status may be anything", R, "    if status not in STATUSES:\n        raise RunRecordError(\"status must be ok or failed\")", "    pass"),
    ("input: times not checked", R, "        if not (isinstance(t, (int, float)) and not isinstance(t, bool) and t == t and 0 <= t < 253402300800):", "        if False:"),
    ("input: end before start accepted on write", R, "    if int(ended) < int(started):", "    if False:"),
    ("input: future end accepted on write", R, "    if ended > now + CLOCK_SKEW_S:", "    if False:"),
    ("input: oversized record accepted", R, "                if len(data) > MAX_RECORD_BYTES:", "                if False:"),
    # ── fail closed
    ("closed: a future-dated end is accepted", R, "    if t1 > now + CLOCK_SKEW_S:", "    if t0 > now + CLOCK_SKEW_S:"),
    ("closed: future dates never refused", R, "    if t1 > now + CLOCK_SKEW_S:", "    if False:"),
    ("closed: no clock skew allowed", R, "    if t1 > now + CLOCK_SKEW_S:", "    if t1 > now:"),
    ("closed: skew far too large", R, "CLOCK_SKEW_S = 300", "CLOCK_SKEW_S = 10 ** 9"),
    ("closed: a gap in the sequence is allowed", R, "        if b[\"seq\"] != a[\"seq\"] + 1:", "        if b[\"seq\"] <= a[\"seq\"]:"),
    ("closed: sequence not checked", R, "        if b[\"seq\"] != a[\"seq\"] + 1:", "        if False:"),
    ("closed: bad JSON read as empty", R, "    except (ValueError, RecursionError):\n        raise RunRecordError(\"a record is not valid JSON\") from None", "    except (ValueError, RecursionError):\n        rec = {}"),
    ("closed: a read error on a record is skipped", R, "    except OSError:\n        raise RunRecordError(\"a record is a symlink or cannot be opened\") from None", "    except OSError:\n        return {}, 0"),
    ("closed: a corrupt history does not stop a write", R, "                existing = _scan(rfd, archive, now)\n", "                try:\n                    existing = _scan(rfd, archive, now)\n                except RunRecordError:\n                    existing = []\n"),
    ("closed: a record's mode is not checked", R, "        if st.st_uid != os.geteuid() or stat.S_IMODE(st.st_mode) != 0o600:", "        if False:"),
    ("closed: a group-readable record is accepted", R, "stat.S_IMODE(st.st_mode) != 0o600:\n            raise RunRecordError(f\"a record is mode", "stat.S_IMODE(st.st_mode) & 0o007:\n            raise RunRecordError(f\"a record is mode"),
    ("closed: a hard-linked record is accepted", R, "        if st.st_nlink != 1:", "        if False:"),
    ("closed: a non-file record is accepted", R, "        if not stat.S_ISREG(st.st_mode):", "        if False:"),
    ("closed: an oversized record is accepted", R, "        if st.st_size > MAX_RECORD_BYTES:", "        if False:"),
    # ── folders and links
    ("links: the environment folder may be a symlink", R, "os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)\n    except OSError:\n        raise RunRecordError(\"the environment folder", "os.O_RDONLY | os.O_DIRECTORY)\n    except OSError:\n        raise RunRecordError(\"the environment folder"),
    ("links: runs/ may be a symlink", R, "    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW", "    flags = os.O_RDONLY | os.O_DIRECTORY"),
    ("links: runs/ mode not checked", R, "    if st.st_uid != os.geteuid() or stat.S_IMODE(st.st_mode) != 0o700:\n        os.close(rfd)", "    if False:\n        os.close(rfd)"),
    ("links: runs/ may be 0750", R, "    if st.st_uid != os.geteuid() or stat.S_IMODE(st.st_mode) != 0o700:\n        os.close(rfd)", "    if st.st_uid != os.geteuid() or stat.S_IMODE(st.st_mode) & 0o007:\n        os.close(rfd)"),
    ("links: runs/ not forced to 0700 at creation", R, "            os.fchmod(rfd, 0o700)\n", "            pass\n"),
    ("links: a read creates runs/", R, "        if not create:\n            return None", "        if False:\n            return None"),
    # ── atomic and durable
    ("atomic: no exclusive create", R, "os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=rfd)", "os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=rfd)"),
    ("atomic: temp follows symlinks", R, "os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=rfd)", "os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=rfd)"),
    ("atomic: temp mode not 0600", R, "os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=rfd)", "os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=rfd)"),
    ("atomic: file mode not forced", R, "            os.fchmod(fd, 0o600)\n", "            pass\n"),
    ("atomic: the file is not fsynced", R, "            os.fsync(fd)\n        finally:", "            pass\n        finally:"),
    ("atomic: the folder is not fsynced after the write", R, "        placed = True\n        os.fsync(rfd)", "        placed = True"),
    ("atomic: written in place, not replaced", R, "        os.replace(tmp, name, src_dir_fd=rfd, dst_dir_fd=rfd)", "        os.rename(tmp, name, src_dir_fd=rfd, dst_dir_fd=rfd)\n        os.fsync(rfd)\n        os.write(os.open(name, os.O_WRONLY, dir_fd=rfd), b\"\")"),
    ("atomic: a failed write leaves its temp", R, "        if not placed:\n            with contextlib.suppress(OSError):\n                os.unlink(tmp, dir_fd=rfd)", "        if False:\n            pass"),
    ("atomic: a failed write is not reported", R, "        raise RunRecordError(\"the record could not be written\") from None", "        pass"),
    ("atomic: a short write is not retried", R, "                view = view[os.write(fd, view):]", "                os.write(fd, view)\n                view = view[len(view):]"),
    ("atomic: crashed temps pile up", R, "        if _TMP_RE.fullmatch(stale):\n            with contextlib.suppress(OSError):\n                os.unlink(stale, dir_fd=rfd)", "        if False:\n            pass"),
    ("atomic: seq always starts at 1", R, "                seq = existing[-1][1][\"seq\"] + 1 if existing else 1", "                seq = 1"),
    ("atomic: seq repeats the last", R, "existing[-1][1][\"seq\"] + 1 if existing", "existing[-1][1][\"seq\"] if existing"),
    ("atomic: the record is not newline-terminated JSON of sorted keys", R, "json.dumps(rec, sort_keys=True, separators=(\",\", \":\")) + \"\\n\"", "json.dumps(rec, sort_keys=True, ensure_ascii=False) + \"\\n\""),
    # ── caps
    ("caps: the count cap is off by one", R, "len(entries) > MAX_RECORDS or", "len(entries) >= MAX_RECORDS or"),
    ("caps: the count cap is ignored", R, "len(entries) > MAX_RECORDS or", "False or"),
    ("caps: the byte cap is ignored", R, " or total > MAX_TOTAL_BYTES):", "):"),
    ("caps: the newest may be dropped", R, "    while len(entries) > 1 and (", "    while len(entries) > 0 and ("),
    ("caps: the NEWEST is dropped, not the oldest", R, "        name, _rec, size = entries.pop(0)", "        name, _rec, size = entries.pop()"),
    ("caps: size is not subtracted", R, "        total -= size\n", "        pass\n"),
    ("caps: the new record is not counted", R, "_prune(rfd, existing + [(name, rec, len(data))])", "_prune(rfd, list(existing))"),
    ("caps: the folder is not fsynced after a drop", R, "    if dropped:\n        os.fsync(rfd)", "    pass"),
    ("caps: nothing is ever pruned", R, "                _prune(rfd, existing + [(name, rec, len(data))])", "                pass"),
    ("caps: a pruned record is rewritten, not removed", R, "        os.unlink(name, dir_fd=rfd)\n        total -= size", "        os.truncate(os.open(name, os.O_WRONLY, dir_fd=rfd), 0)\n        total -= size"),
    # ── the run
    ("run: a skipped run proceeds", R, "    if rid is None:\n        raise RunSkipped(", "    if False:\n        raise RunSkipped("),
    ("run: the lock is never released", R, "    finally:\n        _task.release(folder, rid)", "    finally:\n        pass"),
    ("run: the environment is not checked", R, "    rid = _task.begin(folder, archive, now=t0)", "    rid = _task.acquire(folder, now=t0)"),
    ("run: the history is not checked before work", R, "        read_records(folder, archive, now=clock())\n        run = Run(rid, t0)", "        run = Run(rid, t0)"),
    ("run: a crash leaves no record", R, "            with contextlib.suppress(RunRecordError, OSError):        # a failed record write must not hide the crash\n                _write_for(folder, archive, run, \"failed\", clock)", "            pass"),
    ("run: a crash is recorded ok", R, "                _write_for(folder, archive, run, \"failed\", clock)\n            raise", "                _write_for(folder, archive, run, \"ok\", clock)\n            raise"),
    ("run: a failed record write hides the crash", R, "            with contextlib.suppress(RunRecordError, OSError):        # a failed", "            with contextlib.suppress(KeyError):        # a failed"),
    ("run: only Exception is caught (Ctrl-C leaves no record)", R, "        except BaseException:\n            with", "        except Exception:\n            with"),
    ("run: the crash is swallowed", R, "                _write_for(folder, archive, run, \"failed\", clock)\n            raise", "                _write_for(folder, archive, run, \"failed\", clock)\n            return"),
    ("run: an unfinished run is recorded ok", R, "\"ok\" if run.finished else \"failed\"", "\"ok\""),
    ("run: a finished run is recorded failed", R, "\"ok\" if run.finished else \"failed\"", "\"failed\""),
    ("run: the run id is not the lock's", R, "        run = Run(rid, t0)", "        run = Run(\"0000000000000000\", t0)"),
    ("run: finish twice allowed", R, "        if self.finished:\n            raise RunRecordError(\"finish was already called for this run\")", "        if False:\n            raise RunRecordError(\"\")"),
    ("run: note stores unchecked counts", R, "        self.counts = _norm_counts(counts)\n\n    def finish", "        self.counts = counts\n\n    def finish"),
    # ── reading
    ("read: a record from another run order is sorted wrong", R, "    for name in sorted(os.listdir(rfd)):", "    for name in sorted(os.listdir(rfd), reverse=True):"),
    ("read: the streak counts every failure", R, "        if r[\"status\"] != \"failed\":\n            break\n        streak += 1", "        if r[\"status\"] == \"failed\":\n            streak += 1"),
    ("read: last_ok is the first ok", R, "\"last_ok\": ok_runs[-1][\"ended\"] if ok_runs else None", "\"last_ok\": ok_runs[0][\"ended\"] if ok_runs else None"),
    ("read: last_ok is the last record", R, "\"last_ok\": ok_runs[-1][\"ended\"] if ok_runs else None", "\"last_ok\": recs[-1][\"ended\"] if recs else None"),
    ("read: a failed last run reads ok", R, "\"ok\": not recs or recs[-1][\"status\"] == \"ok\"", "\"ok\": True"),
    ("read: the last record is the first", R, "\"last\": recs[-1] if recs else None", "\"last\": recs[0] if recs else None"),
    ("read: count is wrong", R, "\"count\": len(recs),", "\"count\": len(recs) + 1,"),
    ("read: the archive is not named on read", R, "    _norm_archive(archive)\n    now = time.time() if now is None else now\n    ffd = _open_folder(folder)", "    now = time.time() if now is None else now\n    ffd = _open_folder(folder)"),
    ("read: the default clock is zero", R, "    _norm_archive(archive)\n    now = time.time() if now is None else now\n    ffd = _open_folder(folder)", "    _norm_archive(archive)\n    now = 0 if now is None else now\n    ffd = _open_folder(folder)"),
    ("hash: not sha256 of the text", R, "hashlib.sha256(text.encode(\"utf-8\")).hexdigest() if text else None", "hashlib.sha1(text.encode(\"utf-8\")).hexdigest() if text else None"),
    ("hash: empty text hashed", R, "hashlib.sha256(text.encode(\"utf-8\")).hexdigest() if text else None", "hashlib.sha256((text or \"\").encode(\"utf-8\")).hexdigest()"),
    # ── command line and arann status
    ("cli: record by a run that does not hold the lock", R, "        if lock is None or lock[\"run\"] != a.run:", "        if False:"),
    ("cli: record start is the end", R, "started=float(lock[\"at\"]), ended=max(now, float(lock[\"at\"])),", "started=now, ended=max(now, float(lock[\"at\"])),"),
    ("cli: record ignores the rules", R, "rule_ids=a.rule, digest_hash=a.digest_hash, now=now)", "rule_ids=[], digest_hash=a.digest_hash, now=now)"),
    ("cli: record ignores the hash", R, "rule_ids=a.rule, digest_hash=a.digest_hash, now=now)", "rule_ids=a.rule, digest_hash=None, now=now)"),
    ("cli: record ignores --failed", R, "\"failed\": a.failed},", "\"failed\": 0},"),
    ("cli: a refusal exits 0", R, "        print(f\"REFUSED: {e}\", file=sys.stderr)\n        return 1", "        print(f\"REFUSED: {e}\", file=sys.stderr)\n        return 0"),
    ("status: a failed last run exits 0", "cli.py", "    return 0 if s[\"ok\"] else 3\n\n\ndef cmd_status", "    return 0\n\n\ndef cmd_status"),
    ("status: a corrupt history exits 0", "cli.py", "        print(f\"REFUSED: {e}\", file=sys.stderr)\n        return 1\n    print(json.dumps(s, indent=2)", "        print(f\"REFUSED: {e}\", file=sys.stderr)\n        return 0\n    print(json.dumps(s, indent=2)"),
    ("status: --custodian-runs is ignored", "cli.py", "    if getattr(a, \"custodian_runs\", None):\n        return _custodian_runs_status(a)\n", ""),
    ("status: the archive is not required", "cli.py", "    if not a.archive:\n        print(\"status: --custodian-runs needs", "    if False:\n        print(\"status: --custodian-runs needs"),
    ("status: json flag ignored", "cli.py", "print(json.dumps(s, indent=2) if getattr(a, \"json\", False) else cr.render_summary(s))", "print(cr.render_summary(s))"),
    ("status: the text hides a failure", R, "    return (f\"{s['archive']}: last run {last['ended']} {last['status']} (seen", "    return (f\"{s['archive']}: last run {last['ended']} ok (seen"),
    # ── the review round (#1550)
    ("shape: rule_ids_more not checked", R, "    if type(rec[\"rule_ids_more\"]) is not int or not 0 <= rec[\"rule_ids_more\"] <= MAX_COUNT:", "    if False:"),
    ("shape: rule_ids_more unbounded above", R, "not 0 <= rec[\"rule_ids_more\"] <= MAX_COUNT:", "rec[\"rule_ids_more\"] < 0:"),
    ("closed: a stray file is ignored", R, "        if not _NAME_RE.fullmatch(name):\n            shown", "        if not _NAME_RE.fullmatch(name):\n            continue\n            shown"),
    ("closed: every dot-file is ignored", R, "        if name in _IGNORED or _TMP_RE.fullmatch(name) or _LOCK_TMP_RE.fullmatch(name):", "        if name in _IGNORED or name.startswith(\".\") or _TMP_RE.fullmatch(name) or _LOCK_TMP_RE.fullmatch(name):"),
    ("closed: the SA3 lock's temp file is a stray", R, " or _LOCK_TMP_RE.fullmatch(name):", ":"),
    ("closed: the lock temp pattern takes any dot-file", R, "_LOCK_TMP_RE = re.compile(r\"\\.run\\.lock\\.[A-Za-z0-9_-]+\\.tmp\")", "_LOCK_TMP_RE = re.compile(r\"\\..*\")"),
    ("closed: an odd file name is echoed", R, "            shown = name if _SAFE_NAME.fullmatch(name) else \"(a name with unusual characters)\"", "            shown = name"),
    ("closed: the stray's name is not said", R, "            shown = name if _SAFE_NAME.fullmatch(name) else", "            shown = \"(a file)\" if True else"),
    ("links: a symlinked guard file is accepted", R, "    base = os.O_NOFOLLOW | os.O_NONBLOCK ", "    base = os.O_NONBLOCK "),
    ("links: a FIFO guard hangs (no NONBLOCK)", R, "    base = os.O_NOFOLLOW | os.O_NONBLOCK ", "    base = os.O_NOFOLLOW "),
    ("links: a record read follows symlinks", R, "os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=rfd)      # NONBLOCK", "os.O_RDONLY | os.O_NONBLOCK, dir_fd=rfd)      # NONBLOCK"),
    ("links: a FIFO record hangs (no NONBLOCK)", R, "os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=rfd)      # NONBLOCK", "os.O_RDONLY | os.O_NOFOLLOW, dir_fd=rfd)      # NONBLOCK"),
    ("guard: created without O_EXCL (the kernel race)", R, "os.O_WRONLY | os.O_CREAT | os.O_EXCL | base, 0o600, dir_fd=rfd)", "os.O_WRONLY | os.O_CREAT | base, 0o600, dir_fd=rfd)"),
    ("guard: a lost create race is a refusal", R, "            except (FileExistsError, FileNotFoundError):\n                continue", "            except (FileExistsError, FileNotFoundError):\n                break"),
    ("guard: a ENOENT on create is a refusal", R, "            except (FileExistsError, FileNotFoundError):", "            except FileExistsError:"),
    ("guard: no retry bound", R, "_GUARD_TRIES = 20", "_GUARD_TRIES = 10 ** 12"),
    ("guard: one try only", R, "_GUARD_TRIES = 20", "_GUARD_TRIES = 1"),
    ("guard: a reader creates it", R, "    fd = _open_guard(rfd, create=not shared)", "    fd = _open_guard(rfd, create=True)"),
    ("guard: created file mode not forced", R, "                os.fchmod(fd, 0o600)                       # only", "                pass                       # only"),
    ("guard: a non-file guard accepted", R, "        if not (stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and st.st_uid == os.geteuid()\n                and stat.S_IMODE(st.st_mode) == 0o600):", "        if False:"),
    ("guard: hard links accepted", R, "stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and st.st_uid", "stat.S_ISREG(st.st_mode) and st.st_uid"),
    ("guard: any mode accepted", R, " and stat.S_IMODE(st.st_mode) == 0o600):\n            os.close(fd)", "):\n            os.close(fd)"),
    ("guard: another owner accepted", R, "st.st_nlink == 1 and st.st_uid == os.geteuid()\n", "st.st_nlink == 1\n"),
    ("guard: no lock taken", R, "            fcntl.flock(fd, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)", "            pass"),
    ("guard: writers take it shared", R, "fcntl.LOCK_SH if shared else fcntl.LOCK_EX", "fcntl.LOCK_SH"),
    ("guard: readers take it exclusive", R, "fcntl.LOCK_SH if shared else fcntl.LOCK_EX", "fcntl.LOCK_EX"),
    ("guard: readers take no lock", R, "            with _guard(rfd, shared=True):\n                return", "            if True:\n                return"),
    ("run: the start time is the end time", R, "    fields = dict(run_id=run.run_id, started=run.started,", "    fields = dict(run_id=run.run_id, started=end,"),
    ("run: ended not clamped to started", R, "ended=max(end, run.started), now=end)", "ended=end, now=end)"),
    ("run: finish stores unchecked values", R, "        c, r, h = _norm_counts(counts), _unique_rules(rule_ids), _norm_hash(digest_hash)", "        c, r, h = counts, list(rule_ids), digest_hash"),
    ("run: finish drops the overflow ids", R, "_unique_rules(rule_ids), _norm_hash(digest_hash)", "_norm_rules(rule_ids)[0], _norm_hash(digest_hash)"),
    ("run: a crash drops the counts so far", R, "        return write_record(folder, archive, status=status, counts=run.counts,", "        return write_record(folder, archive, status=status, counts={k: 0 for k in COUNT_FIELDS},"),
    ("run: no fallback record for a bad field", R, "    except RunRecordError:\n        # a field set", "    except KeyError:\n        # a field set"),
    ("run: the fallback says ok", R, "        return write_record(folder, archive, status=\"failed\", counts={k: 0", "        return write_record(folder, archive, status=\"ok\", counts={k: 0"),
    ("run: the fallback keeps the bad digest", R, "                            digest_hash=None, **fields)", "                            digest_hash=run.digest_hash, **fields)"),
    ("write: the same run may be recorded twice", R, "                if any(e[1][\"run\"] == run_id for e in existing):", "                if False:"),
    ("write: only the last record is checked for the run id", R, "any(e[1][\"run\"] == run_id for e in existing)", "existing[-1][1][\"run\"] == run_id"),
    ("cli: record ignores the wall clock hook", R, "        now = _wall()\n", "        now = time.time()\n"),
    ("time: roll-over dates accepted", R, "        return t if _fmt(t) == text else None", "        return t"),
    ("time: ValueError not caught", R, "    except (ValueError, OverflowError, OSError):\n        return None", "    except OverflowError:\n        return None"),
    ("name: non-ASCII digits in the seq accepted", R, "_NAME_RE = re.compile(r\"([0-9]{10})-", "_NAME_RE = re.compile(r\"(\\d{10})-"),
    ("name: any run id text accepted in a file name", R, "-([0-9a-f]{16})\\.json\")", "-([0-9a-zA-Z-]{1,64})\\.json\")"),
    ("name: run id may be longer on write", R, "_RUN_RE = re.compile(r\"[0-9a-f]{16}\")", "_RUN_RE = re.compile(r\"[0-9a-f]{16,64}\")"),
    ("name: run id may be upper-case or free text on write", R, "_RUN_RE = re.compile(r\"[0-9a-f]{16}\")", "_RUN_RE = re.compile(r\"[0-9A-Za-z_-]{16}\")"),
    ("input: rule ids not lower-cased", R, "        if i.lower() not in seen:\n            seen.append(i.lower())", "        if i not in seen:\n            seen.append(i)"),
    ("input: an empty digest hash accepted", R, "    if h is not None and not (isinstance(h, str) and _HEX64.fullmatch(h)):", "    if h and not (isinstance(h, str) and _HEX64.fullmatch(h)):"),
    ("shape: seq 0 accepted on read", R, "type(rec[\"seq\"]) is int and rec[\"seq\"] > 0 and", "type(rec[\"seq\"]) is int and rec[\"seq\"] >= 0 and"),
    ("closed: the owner of a record is not checked", R, "        if st.st_uid != os.geteuid() or stat.S_IMODE(st.st_mode) != 0o600:", "        if stat.S_IMODE(st.st_mode) != 0o600:"),
    ("closed: the owner of runs/ is not checked", R, "    if st.st_uid != os.geteuid() or stat.S_IMODE(st.st_mode) != 0o700:\n        os.close(rfd)", "    if stat.S_IMODE(st.st_mode) != 0o700:\n        os.close(rfd)"),
]


def _stage(root: Path, mod: str = None, text: str = None) -> None:
    shutil.copytree(PKG, root / "arann", ignore=shutil.ignore_patterns("__pycache__"))
    if mod:
        (root / "arann" / mod).write_text(text)
    (root / "tests").mkdir()
    (root / "tests" / "__init__.py").write_text("")
    for t in (*TESTS, *HELPERS):
        shutil.copy(HERE / t, root / "tests" / t)  # ship-closure: optional (the test files named in TESTS and HELPERS above)


def _run(root: Path, *extra: str):
    try:
        return subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-W", "ignore", *extra,
                               *[f"tests/{t}" for t in TESTS]], cwd=root, capture_output=True, text=True, timeout=240,
                              env={**os.environ, "PYTHONPATH": _pythonpath(root)})
    except subprocess.TimeoutExpired:                  # a mutant that hangs (an unbounded loop) is caught by the hang
        return subprocess.CompletedProcess([], 1, "1 failed (timed out)", "")


def baseline_is_green() -> bool:
    """The unmutated package must pass the tests, or every mutant would look killed."""
    with tempfile.TemporaryDirectory() as d:
        _stage(Path(d))
        r = _run(Path(d))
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
            _stage(Path(d), mod, srcs[mod].replace(old, new))
            r = _run(Path(d), "-x")
        killed = r.returncode == 1 and "failed" in r.stdout            # a collection error or crash is not a kill
        print(("KILLED  " if killed else "SURVIVED"), name, flush=True)
        if not killed:
            survived.append(name)
    print(f"{len(M) - len(survived)} killed, {len(survived)} survived")
    return 1 if survived else 0


if __name__ == "__main__":
    sys.exit(main())
