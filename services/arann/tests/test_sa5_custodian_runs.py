"""SA5: the run record of the scheduled custodian agent. Temp folders, invented values, no key, no network."""
import hashlib
import json
import os
import re
import stat
import threading

import pytest

from arann import custodian_runs as R
from arann import custodian_task as C
from arann import tenantenv as T
from tests.test_sa4_tenantenv import make_env

U1 = "11111111-2222-3333-4444-555555555555"
U2 = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
RID = "0123456789abcdef"
H = hashlib.sha256(b"an invented digest").hexdigest()
T0 = 1_800_000_000.0          # 2027-01-15T08:00:00Z


@pytest.fixture
def env(tmp_path):
    return str(make_env(tmp_path))


def clock(t=T0):
    box = [t]
    def now():
        return box[0]
    now.box = box
    return now


def counts(seen=3, matched=1, left=2, failed=0):
    return {"seen": seen, "matched": matched, "left_for_human": left, "failed": failed}


def put(folder, *, now=T0, status="ok", **kw):
    kw.setdefault("counts", counts())
    kw.setdefault("rule_ids", [U1])
    kw.setdefault("digest_hash", H)
    return R.write_record(folder, "acme-archive", run_id=kw.pop("run_id", "%016x" % int(now)), started=now - 60,
                          ended=now, status=status, now=now, **kw)


def runs_dir(folder):
    return os.path.join(folder, "runs")


def files(folder):
    return sorted(n for n in os.listdir(runs_dir(folder)) if not n.startswith("."))


# ── the record's shape ───────────────────────────────────────────────────────────────────────────────────────

def test_record_is_bounded_and_content_free(env):
    put(env)
    (name,) = files(env)
    raw = open(os.path.join(runs_dir(env), name), "rb").read()
    rec = json.loads(raw)
    assert set(rec) == set(R.FIELDS) and rec["schema"] == R.SCHEMA
    assert rec["counts"] == counts() and rec["rule_ids"] == [U1] and rec["digest_hash"] == H
    assert rec["status"] == "ok" and rec["seq"] == 1 and rec["archive"] == "acme-archive"
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", rec["started"]) and rec["ended"] == "2027-01-15T08:00:00Z"
    assert len(raw) <= R.MAX_RECORD_BYTES
    assert raw == (json.dumps(rec, sort_keys=True, separators=(",", ":")) + "\n").encode()     # one compact, sorted line


def test_files_and_folder_modes(env):
    put(env)
    assert stat.S_IMODE(os.lstat(runs_dir(env)).st_mode) == 0o700
    (name,) = files(env)
    st = os.lstat(os.path.join(runs_dir(env), name))
    assert stat.S_IMODE(st.st_mode) == 0o600 and st.st_nlink == 1


def test_no_free_text_can_enter(env):
    with pytest.raises(TypeError):
        R.write_record(env, "acme-archive", run_id=RID, started=T0, ended=T0, status="ok", now=T0,
                       counts=counts(), rule_ids=[], digest_hash=None, body="an ask body")
    for bad in ({"seen": "3"}, {"seen": -1}, {"seen": True}, {"seen": 10**7}, {"seen": 1.5}):
        with pytest.raises(R.RunRecordError):
            put(env, counts={**counts(), **bad})
    with pytest.raises(R.RunRecordError):
        put(env, counts={"seen": 1, "matched": 0, "left_for_human": 0})                  # a missing count
    with pytest.raises(R.RunRecordError):
        put(env, counts={**counts(), "name": "x"})                                        # an extra one
    for bad in (["someone@example.org"], ["not-a-uuid"], [U1, 5], "rule", "", [U1.upper() + "x"], [U1 + "x"]):
        with pytest.raises(R.RunRecordError):
            put(env, rule_ids=bad)
    for bad in ("abc", H.upper(), H + "0", "0" + H, 5):
        with pytest.raises(R.RunRecordError):
            put(env, digest_hash=bad)
    for bad in ("done", "", None):
        with pytest.raises(R.RunRecordError):
            put(env, status=bad)
    with pytest.raises(R.RunRecordError):
        put(env, run_id="has a space")
    for bad in ("0123456789abcde", "0123456789abcdef0", "0123456789ABCDEF", "Alice-Smith-alice-example-org", "../../etc/pass1"):
        with pytest.raises(R.RunRecordError):
            put(env, run_id=bad)
    assert not os.path.isdir(runs_dir(env)) or files(env) == []


def test_rule_ids_deduplicated_and_capped(env):
    ids = [f"{i:08x}-2222-3333-4444-555555555555" for i in range(R.MAX_RULE_IDS + 10)]
    put(env, rule_ids=ids + ids[:3])
    rec = R.read_records(env, "acme-archive", now=T0)[0]
    assert rec["rule_ids"] == ids[:R.MAX_RULE_IDS] and rec["rule_ids_more"] == 10
    put(env, now=T0 + 1, rule_ids=[U1, U1, U2])
    assert R.read_records(env, "acme-archive", now=T0 + 1)[1]["rule_ids"] == [U1, U2]
    assert R.read_records(env, "acme-archive", now=T0 + 1)[1]["rule_ids_more"] == 0


def test_seq_counts_up(env):
    for i in range(3):
        put(env, now=T0 + i)
    assert [r["seq"] for r in R.read_records(env, "acme-archive", now=T0 + 5)] == [1, 2, 3]


# ── caps: oldest dropped, nothing rewritten ───────────────────────────────────────────────────────────────────

def test_count_cap_drops_oldest_and_never_rewrites(env, monkeypatch):
    monkeypatch.setattr(R, "MAX_RECORDS", 5)
    seen = {}
    for i in range(5):
        put(env, now=T0 + i)
    for n in files(env):
        p = os.path.join(runs_dir(env), n)
        seen[n] = (os.lstat(p).st_ino, open(p, "rb").read())
    put(env, now=T0 + 5)
    put(env, now=T0 + 6)
    now = files(env)
    assert len(now) == 5
    survivors = [n for n in now if n in seen]
    assert len(survivors) == 3 and survivors == sorted(seen)[2:]          # the two oldest went
    for n in survivors:
        p = os.path.join(runs_dir(env), n)
        assert (os.lstat(p).st_ino, open(p, "rb").read()) == seen[n]
    assert [r["seq"] for r in R.read_records(env, "acme-archive", now=T0 + 9)] == [3, 4, 5, 6, 7]


def test_byte_cap_drops_oldest_but_keeps_the_newest(env, monkeypatch):
    put(env)
    one = os.lstat(os.path.join(runs_dir(env), files(env)[0])).st_size
    monkeypatch.setattr(R, "MAX_TOTAL_BYTES", one * 2 + 1)
    for i in range(1, 6):
        put(env, now=T0 + i)
    assert len(files(env)) == 2
    assert [r["seq"] for r in R.read_records(env, "acme-archive", now=T0 + 9)] == [5, 6]
    monkeypatch.setattr(R, "MAX_TOTAL_BYTES", 1)                          # smaller than one record: the newest stays
    put(env, now=T0 + 7)
    assert len(files(env)) == 1 and R.read_records(env, "acme-archive", now=T0 + 9)[0]["seq"] == 7


# ── atomic, durable, exclusive ───────────────────────────────────────────────────────────────────────────────

def test_fsync_file_and_folder_and_replace_last(env, monkeypatch):
    calls = []
    real_fsync, real_replace = os.fsync, os.replace
    monkeypatch.setattr(os, "fsync", lambda fd: (calls.append(("fsync", stat.S_ISDIR(os.fstat(fd).st_mode))), real_fsync(fd))[1])
    monkeypatch.setattr(os, "replace", lambda *a, **k: (calls.append(("replace", None)), real_replace(*a, **k))[1])
    put(env)
    assert ("fsync", False) in calls and ("fsync", True) in calls and ("replace", None) in calls
    assert calls.index(("fsync", False)) < calls.index(("replace", None)) < len(calls) - calls[::-1].index(("fsync", True))


def test_temp_is_created_exclusive_0600_and_not_following_links(env, monkeypatch):
    opened = []
    real = os.open
    def spy(path, flags, mode=0o777, **kw):
        opened.append((str(path), flags, mode))
        return real(path, flags, mode, **kw)
    monkeypatch.setattr(os, "open", spy)
    put(env)
    tmp = [o for o in opened if os.path.basename(o[0]).startswith(".rec-")]
    assert len(tmp) == 1
    _, flags, mode = tmp[0]
    assert flags & os.O_EXCL and flags & os.O_CREAT and flags & os.O_NOFOLLOW and mode == 0o600


def test_failed_replace_leaves_no_record_and_no_temp(env, monkeypatch):
    put(env)
    before = files(env)
    def boom(*a, **k):
        raise OSError("disk")
    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(R.RunRecordError):
        put(env, now=T0 + 1)
    monkeypatch.undo()
    assert files(env) == before
    assert [n for n in os.listdir(runs_dir(env)) if n.startswith(".rec-")] == []


def test_leftover_temp_from_a_crashed_write_is_cleaned_not_fatal(env):
    put(env)
    stray = os.path.join(runs_dir(env), ".rec-deadbeef.tmp")
    open(stray, "w").write("{")
    os.chmod(stray, 0o600)
    put(env, now=T0 + 1)
    assert not os.path.exists(stray) and len(files(env)) == 2


def test_concurrent_writers_never_interleave(env):
    errs, n = [], 12
    def go(i):
        try:
            put(env, now=T0 + i, run_id="%016x" % (i + 1))
        except Exception as e:                                           # pragma: no cover
            errs.append(e)
    ts = [threading.Thread(target=go, args=(i,)) for i in range(n)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert errs == []
    recs = R.read_records(env, "acme-archive", now=T0 + 99)
    assert [r["seq"] for r in recs] == list(range(1, n + 1)) and len({r["run"] for r in recs}) == n


# ── refusals: links, modes, corrupt, future ──────────────────────────────────────────────────────────────────

def test_symlinked_runs_dir_refused(env, tmp_path):
    other = tmp_path / "elsewhere"
    other.mkdir(mode=0o700)
    os.symlink(other, runs_dir(env))
    with pytest.raises(R.RunRecordError, match="symlink|folder"):
        put(env)
    assert list(other.iterdir()) == []
    with pytest.raises(R.RunRecordError):
        R.read_records(env, "acme-archive", now=T0)


def test_symlinked_environment_folder_refused(env, tmp_path):
    link = tmp_path / "link-arch"
    os.symlink(env, link)
    with pytest.raises(R.RunRecordError):
        put(str(link))
    assert not os.path.isdir(runs_dir(env))


def test_runs_dir_must_be_0700_and_ours(env):
    os.mkdir(runs_dir(env), 0o755)
    os.chmod(runs_dir(env), 0o755)
    with pytest.raises(R.RunRecordError, match="0700"):
        put(env)
    with pytest.raises(R.RunRecordError, match="0700"):
        R.read_records(env, "acme-archive", now=T0)
    assert files(env) == []


def test_runs_dir_created_0700_even_under_a_loose_umask(env):
    old = os.umask(0)
    try:
        put(env)
    finally:
        os.umask(old)
    assert stat.S_IMODE(os.lstat(runs_dir(env)).st_mode) == 0o700
    assert stat.S_IMODE(os.lstat(os.path.join(runs_dir(env), files(env)[0])).st_mode) == 0o600


def test_symlinked_record_file_refused(env, tmp_path):
    put(env)
    p = os.path.join(runs_dir(env), files(env)[0])
    real = tmp_path / "real.json"
    real.write_text(open(p).read())
    os.chmod(real, 0o600)                                                  # a perfectly good record, behind a link
    os.unlink(p)
    os.symlink(real, p)
    with pytest.raises(R.RunRecordError, match="symlink"):
        R.read_records(env, "acme-archive", now=T0)
    with pytest.raises(R.RunRecordError):
        put(env, now=T0 + 1)


def _mangle(env, fn):
    p = os.path.join(runs_dir(env), files(env)[-1])
    rec = json.load(open(p))
    out = fn(rec)
    os.chmod(p, 0o600)
    open(p, "w").write(out if isinstance(out, str) else json.dumps(out))
    return p


@pytest.mark.parametrize("name,fn", [
    ("garbage", lambda r: "{not json"),
    ("not an object", lambda r: "[1]"),
    ("unknown field", lambda r: {**r, "ask_body": "x"}),
    ("missing field", lambda r: {k: v for k, v in r.items() if k != "counts"}),
    ("future schema", lambda r: {**r, "schema": "mnem.custodian-run/2"}),
    ("bad count", lambda r: {**r, "counts": {**r["counts"], "seen": -1}}),
    ("bad status", lambda r: {**r, "status": "weird"}),
    ("bad time", lambda r: {**r, "ended": "yesterday"}),
    ("ended before started", lambda r: {**r, "started": "2027-01-15T09:00:00Z"}),
    ("seq not matching its file", lambda r: {**r, "seq": 9}),
    ("other archive", lambda r: {**r, "archive": "other-arch"}),
    ("a rule id that is an email", lambda r: {**r, "rule_ids": ["someone@example.org"]}),
    ("ended in the future, started not", lambda r: {**r, "ended": "2099-01-01T00:00:00Z"}),
    ("bad digest hash", lambda r: {**r, "digest_hash": "abc"}),
    ("digest hash with a tail", lambda r: {**r, "digest_hash": H + "0"}),
    ("rule_ids_more negative", lambda r: {**r, "rule_ids_more": -1}),
    ("rule_ids_more a bool-ish string", lambda r: {**r, "rule_ids_more": "0"}),
    ("rule ids repeated", lambda r: {**r, "rule_ids": [U1, U1]}),
    ("time with a tail", lambda r: {**r, "ended": r["ended"] + "x"}),
    ("seq a float", lambda r: {**r, "seq": 2.0}),
])
def test_corrupt_record_fails_closed_and_nothing_is_reset(env, name, fn):
    put(env)
    put(env, now=T0 + 1)
    p = _mangle(env, fn)
    before = files(env)
    with pytest.raises(R.RunRecordError):
        R.read_records(env, "acme-archive", now=T0 + 5)
    with pytest.raises(R.RunRecordError):
        put(env, now=T0 + 5)                                              # does NOT start a new count at 1
    assert files(env) == before and os.path.exists(p)


def test_future_dated_record_fails_closed(env):
    put(env, now=T0 + 3 * 86400)                                          # a record from the future, as read at T0
    with pytest.raises(R.RunRecordError, match="future"):
        R.read_records(env, "acme-archive", now=T0)
    with pytest.raises(R.RunRecordError, match="future"):
        put(env, now=T0)
    assert len(files(env)) == 1
    assert R.read_records(env, "acme-archive", now=T0 + 3 * 86400 + R.CLOCK_SKEW_S)      # within the skew is fine


def test_small_clock_skew_is_tolerated(env):
    put(env, now=T0 + R.CLOCK_SKEW_S - 1)
    put(env, now=T0)
    assert len(files(env)) == 2


def test_wrong_mode_record_refused(env):
    put(env)
    os.chmod(os.path.join(runs_dir(env), files(env)[0]), 0o644)
    with pytest.raises(R.RunRecordError, match="0600"):
        R.read_records(env, "acme-archive", now=T0)


def test_hard_linked_record_refused(env, tmp_path):
    put(env)
    os.link(os.path.join(runs_dir(env), files(env)[0]), tmp_path / "second-name")
    with pytest.raises(R.RunRecordError, match="link"):
        R.read_records(env, "acme-archive", now=T0)


def test_oversized_record_refused(env):
    put(env)
    p = os.path.join(runs_dir(env), files(env)[0])
    open(p, "a").write(" " * (R.MAX_RECORD_BYTES + 1))
    with pytest.raises(R.RunRecordError, match="large"):
        R.read_records(env, "acme-archive", now=T0)


def test_stray_file_in_runs_refused(env):
    put(env)
    open(os.path.join(runs_dir(env), "notes.txt"), "w").write("hi")
    with pytest.raises(R.RunRecordError, match="unexpected"):
        R.read_records(env, "acme-archive", now=T0)


def test_seq_gap_or_duplicate_refused(env):
    for i in range(3):
        put(env, now=T0 + i)
    os.unlink(os.path.join(runs_dir(env), files(env)[1]))                 # a record vanished from the middle
    with pytest.raises(R.RunRecordError, match="sequence"):
        R.read_records(env, "acme-archive", now=T0 + 9)


def test_never_ran_is_empty_not_an_error(env):
    assert R.read_records(env, "acme-archive", now=T0) == []
    s = R.summary(env, "acme-archive", now=T0)
    assert s["count"] == 0 and s["last"] is None and s["ok"] is True and s["last_ok"] is None
    assert not os.path.exists(runs_dir(env))                              # reading creates nothing


def test_archive_must_be_named(env):
    with pytest.raises(R.RunRecordError):
        R.read_records(env, "Not Valid", now=T0)
    with pytest.raises(R.RunRecordError):
        R.write_record(env, "", run_id=RID, started=T0, ended=T0, status="ok", now=T0, counts=counts(),
                       rule_ids=[], digest_hash=None)


# ── the run: lock, crash, skip ───────────────────────────────────────────────────────────────────────────────

def test_recorded_run_writes_ok_and_releases_the_lock(env):
    ck = clock()
    with R.recorded_run(env, "acme-archive", clock=ck) as run:
        ck.box[0] += 90
        assert re.fullmatch(r"[0-9a-f]{16}", run.run_id)
        assert C.lock_is_live(os.path.join(env, C.LOCK_REL), now=ck.box[0])
        run.finish(counts=counts(), rule_ids=[U1], digest_hash=H)
    (rec,) = R.read_records(env, "acme-archive", now=ck.box[0])
    assert rec["status"] == "ok" and rec["run"] == run.run_id and rec["counts"] == counts()
    assert rec["started"] == "2027-01-15T08:00:00Z" and rec["ended"] == "2027-01-15T08:01:30Z"
    assert not os.path.exists(os.path.join(env, C.LOCK_REL))


def test_crash_leaves_a_failed_record_and_reraises(env):
    ck = clock()
    with pytest.raises(ZeroDivisionError):
        with R.recorded_run(env, "acme-archive", clock=ck) as run:
            run.note(counts(seen=4, matched=1, left=0, failed=0))
            1 / 0
    (rec,) = R.read_records(env, "acme-archive", now=T0)
    assert rec["status"] == "failed" and rec["counts"]["seen"] == 4 and rec["digest_hash"] is None
    assert "division" not in json.dumps(rec) and "ZeroDivision" not in json.dumps(rec)        # no exception text
    assert not os.path.exists(os.path.join(env, C.LOCK_REL))


def test_interrupt_also_leaves_a_failed_record(env):
    with pytest.raises(KeyboardInterrupt):
        with R.recorded_run(env, "acme-archive", clock=clock()):
            raise KeyboardInterrupt
    assert R.read_records(env, "acme-archive", now=T0)[0]["status"] == "failed"


def test_a_body_that_never_finished_is_failed(env):
    with R.recorded_run(env, "acme-archive", clock=clock()):
        pass
    (rec,) = R.read_records(env, "acme-archive", now=T0)
    assert rec["status"] == "failed" and rec["counts"] == counts(0, 0, 0, 0)


def test_finish_twice_refused_and_a_bad_finish_is_a_failed_record(env):
    with pytest.raises(R.RunRecordError):
        with R.recorded_run(env, "acme-archive", clock=clock()) as run:
            run.finish(counts=counts(), rule_ids=[U1], digest_hash=H)
            run.finish(counts=counts(), rule_ids=[U1], digest_hash=H)
    with pytest.raises(R.RunRecordError):
        with R.recorded_run(env, "acme-archive", clock=clock(T0 + 10)) as run:
            run.finish(counts=counts(seen=-5), rule_ids=[], digest_hash=None)
    recs = R.read_records(env, "acme-archive", now=T0 + 99)
    assert [r["status"] for r in recs] == ["failed", "failed"]            # an error after finish() is still a failed run


def test_a_failing_record_write_does_not_hide_the_crash(env, monkeypatch):
    def boom(*a, **k):
        raise R.RunRecordError("nope")
    monkeypatch.setattr(R, "write_record", boom)
    with pytest.raises(ValueError, match="the real crash"):
        with R.recorded_run(env, "acme-archive", clock=clock()):
            raise ValueError("the real crash")
    assert not os.path.exists(os.path.join(env, C.LOCK_REL))


def test_overlapping_run_is_refused_and_writes_nothing(env):
    ck = clock()
    with R.recorded_run(env, "acme-archive", clock=ck) as first:
        with pytest.raises(R.RunSkipped):
            with R.recorded_run(env, "acme-archive", clock=ck):
                raise AssertionError("must not run")                     # pragma: no cover
        assert files(env) == [] if os.path.isdir(runs_dir(env)) else True
        first.finish(counts=counts(), rule_ids=[], digest_hash=None)
    recs = R.read_records(env, "acme-archive", now=T0)
    assert len(recs) == 1 and recs[0]["run"] == first.run_id
    # the lock is the SA3 lock itself: a lock taken by `begin` blocks a recorded run too
    rid = C.begin(env, "acme-archive", now=T0)
    with pytest.raises(R.RunSkipped):
        with R.recorded_run(env, "acme-archive", clock=ck):
            pass
    C.release(env, rid)


def test_a_refused_environment_writes_no_record(env):
    os.chmod(env, 0o755)
    with pytest.raises(T.EnvCheckError):
        with R.recorded_run(env, "acme-archive", clock=clock()):
            pass
    os.chmod(env, 0o700)
    assert not os.path.isdir(runs_dir(env)) or files(env) == []


def test_a_corrupt_history_refuses_the_run_before_it_starts_work(env):
    put(env)
    open(os.path.join(runs_dir(env), files(env)[0]), "w").write("{")
    with pytest.raises(R.RunRecordError):
        with R.recorded_run(env, "acme-archive", clock=clock()):
            raise AssertionError("must not run")                          # pragma: no cover
    assert not os.path.exists(os.path.join(env, C.LOCK_REL))


# ── reading: summary, arann status, the CLI ──────────────────────────────────────────────────────────────────

def test_summary_reports_last_run_and_streak(env):
    put(env, now=T0)
    put(env, now=T0 + 10, status="failed", rule_ids=[], digest_hash=None, counts=counts(0, 0, 0, 0))
    put(env, now=T0 + 20, status="failed", rule_ids=[], digest_hash=None, counts=counts(0, 0, 0, 0))
    s = R.summary(env, "acme-archive", now=T0 + 30)
    assert s["count"] == 3 and s["last"]["status"] == "failed" and s["last"]["seq"] == 3
    assert s["last_ok"] == "2027-01-15T08:00:00Z" and s["consecutive_failures"] == 2 and s["ok"] is False
    put(env, now=T0 + 40)
    s = R.summary(env, "acme-archive", now=T0 + 50)
    assert s["ok"] is True and s["consecutive_failures"] == 0 and s["last_ok"] == "2027-01-15T08:00:40Z"


def test_arann_status_reads_the_runs(env, capsys):
    from arann import cli
    put(env)
    rc = cli.main(["status", "somedep", "--custodian-runs", env, "--archive", "acme-archive", "--json",
                   "--now", str(T0 + 5)])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and out["count"] == 1 and out["last"]["status"] == "ok" and out["archive"] == "acme-archive"
    put(env, now=T0 + 10, status="failed", rule_ids=[], digest_hash=None, counts=counts(0, 0, 0, 0))
    assert cli.main(["status", "somedep", "--custodian-runs", env, "--archive", "acme-archive", "--now", str(T0 + 15)]) == 3
    assert "failed" in capsys.readouterr().out


def test_arann_status_refuses_a_corrupt_history(env, capsys):
    from arann import cli
    put(env)
    open(os.path.join(runs_dir(env), files(env)[0]), "w").write("{")
    rc = cli.main(["status", "somedep", "--custodian-runs", env, "--archive", "acme-archive", "--now", str(T0 + 5)])
    assert rc == 1 and "REFUSED" in capsys.readouterr().err


def test_cli_record_takes_the_start_from_the_lock_and_never_free_text(env, capsys, monkeypatch):
    wall = [T0 + 30]
    monkeypatch.setattr(R, "_wall", lambda: wall[0])
    rid = C.begin(env, "acme-archive", now=T0)
    rc = R.main(["record", env, "--archive", "acme-archive", "--run", rid, "--status", "ok", "--seen", "3",
                 "--matched", "1", "--left", "2", "--failed", "0", "--rule", U1, "--digest-hash", H])
    assert rc == 0
    (rec,) = R.read_records(env, "acme-archive", now=T0 + 40)
    assert rec["run"] == rid and rec["started"] == "2027-01-15T08:00:00Z" and rec["ended"] == "2027-01-15T08:00:30Z"
    C.release(env, rid)
    # not the lock holder: refused, nothing written
    wall[0] = T0 + 50
    rc = R.main(["record", env, "--archive", "acme-archive", "--run", "0123456789abcdef", "--status", "ok", "--seen", "0",
                 "--matched", "0", "--left", "0", "--failed", "0"])
    assert rc == 1 and len(files(env)) == 1


def test_digest_hash_helper_is_sha256_of_the_text():
    assert R.digest_hash("a digest\n") == hashlib.sha256(b"a digest\n").hexdigest()
    assert R.digest_hash(None) is None and R.digest_hash("") is None


# ── the gaps the first mutation run showed ───────────────────────────────────────────────────────────────────

def test_a_record_renamed_to_another_run_id_is_refused(env):
    put(env)
    p = os.path.join(runs_dir(env), files(env)[0])
    os.rename(p, os.path.join(runs_dir(env), "0000000001-0123456789abcdee.json"))
    with pytest.raises(R.RunRecordError, match="file name"):
        R.read_records(env, "acme-archive", now=T0)


def test_garbage_and_deeply_nested_records_are_refused_not_crashed(env):
    put(env)
    p = os.path.join(runs_dir(env), files(env)[0])
    for body in ("{nope", "[" * 4090, "\xff\xfe"):
        open(p, "w", errors="surrogateescape").write(body)
        with pytest.raises(R.RunRecordError, match="not valid JSON"):
            R.read_records(env, "acme-archive", now=T0)


@pytest.mark.parametrize("mode", [0o640, 0o660, 0o400, 0o604, 0o755])
def test_any_record_mode_but_0600_refused(env, mode):
    put(env)
    os.chmod(os.path.join(runs_dir(env), files(env)[0]), mode)
    with pytest.raises(R.RunRecordError, match="0600"):
        R.read_records(env, "acme-archive", now=T0)


@pytest.mark.parametrize("mode", [0o750, 0o755, 0o770, 0o500, 0o701])
def test_any_runs_mode_but_0700_refused(env, mode):
    os.mkdir(runs_dir(env))
    os.chmod(runs_dir(env), mode)
    with pytest.raises(R.RunRecordError, match="0700"):
        put(env)


def test_hidden_stray_file_refused(env):
    put(env)
    open(os.path.join(runs_dir(env), ".hidden"), "w").write("x")
    with pytest.raises(R.RunRecordError, match="unexpected"):
        R.read_records(env, "acme-archive", now=T0)


def test_end_before_start_refused_on_write(env):
    with pytest.raises(R.RunRecordError, match="before it started"):
        R.write_record(env, "acme-archive", run_id=RID, started=T0, ended=T0 - 5, status="ok", now=T0, counts=counts(),
                       rule_ids=[], digest_hash=None)
    assert not os.path.isdir(runs_dir(env)) or files(env) == []


def test_future_end_refused_on_write(env):
    with pytest.raises(R.RunRecordError, match="future"):
        R.write_record(env, "acme-archive", run_id=RID, started=T0, ended=T0 + R.CLOCK_SKEW_S + 5, status="ok", now=T0,
                       counts=counts(), rule_ids=[], digest_hash=None)


def test_oversized_record_refused_on_write(env, monkeypatch):
    monkeypatch.setattr(R, "MAX_RECORD_BYTES", 100)
    with pytest.raises(R.RunRecordError, match="too large"):
        put(env)
    assert files(env) == []


def test_a_symlinked_guard_file_is_refused(env, tmp_path):
    os.mkdir(runs_dir(env), 0o700)
    target = tmp_path / "elsewhere.txt"
    target.write_text("")
    os.chmod(target, 0o600)                                            # a fine file behind a link: only O_NOFOLLOW refuses it
    os.symlink(target, os.path.join(runs_dir(env), ".records.guard"))
    with pytest.raises(R.RunRecordError, match="guard"):
        put(env)
    assert files(env) == []


def test_file_is_0600_even_under_a_restrictive_umask(env):
    old = os.umask(0o277)
    try:
        put(env)
    finally:
        os.umask(old)
    assert stat.S_IMODE(os.lstat(os.path.join(runs_dir(env), files(env)[0])).st_mode) == 0o600
    assert stat.S_IMODE(os.lstat(runs_dir(env)).st_mode) == 0o700


def test_short_writes_are_completed(env, monkeypatch):
    real = os.write
    monkeypatch.setattr(os, "write", lambda fd, data: real(fd, bytes(data)[:7]))
    put(env)
    monkeypatch.undo()
    assert R.read_records(env, "acme-archive", now=T0)[0]["seq"] == 1


def test_byte_cap_counts_what_it_dropped(env, monkeypatch):
    put(env)
    one = os.lstat(os.path.join(runs_dir(env), files(env)[0])).st_size
    monkeypatch.setattr(R, "MAX_TOTAL_BYTES", one * 3 + 1)
    for i in range(1, 5):
        put(env, now=T0 + i)
    assert len(files(env)) == 3 and [r["seq"] for r in R.read_records(env, "acme-archive", now=T0 + 9)] == [3, 4, 5]


def test_the_record_run_id_is_the_one_the_lock_holds(env):
    with R.recorded_run(env, "acme-archive", clock=clock()) as run:
        held = json.load(open(os.path.join(env, C.LOCK_REL)))["run"]
        run.finish(counts=counts(), rule_ids=[], digest_hash=None)
    assert held == run.run_id and R.read_records(env, "acme-archive", now=T0)[0]["run"] == held


def test_note_checks_its_counts(env):
    with pytest.raises(R.RunRecordError):
        with R.recorded_run(env, "acme-archive", clock=clock()) as run:
            run.note({"seen": -1, "matched": 0, "left_for_human": 0, "failed": 0})
    assert R.read_records(env, "acme-archive", now=T0)[0]["counts"] == counts(0, 0, 0, 0)


def test_default_clock_is_the_real_one(env):
    import time
    R.write_record(env, "acme-archive", run_id=RID, started=time.time() - 5, ended=time.time(), status="ok",
                   counts=counts(), rule_ids=[], digest_hash=None)
    assert len(R.read_records(env, "acme-archive")) == 1 and R.summary(env, "acme-archive")["ok"] is True


def test_cli_record_keeps_every_field(env, monkeypatch):
    monkeypatch.setattr(R, "_wall", lambda: T0 + 30)
    rid = C.begin(env, "acme-archive", now=T0)
    assert R.main(["record", env, "--archive", "acme-archive", "--run", rid, "--status", "failed", "--seen", "9",
                   "--matched", "4", "--left", "3", "--failed", "2", "--rule", U1, "--rule", U2, "--digest-hash", H,
                   ]) == 0
    (rec,) = R.read_records(env, "acme-archive", now=T0 + 40)
    assert rec["status"] == "failed" and rec["counts"] == counts(9, 4, 3, 2) and rec["rule_ids"] == [U1, U2]
    assert rec["digest_hash"] == H


def test_cli_status_exit_codes_and_text(env, capsys):
    put(env)
    assert R.main(["status", env, "--archive", "acme-archive", "--now", str(T0 + 5)]) == 0
    assert "last run 2027-01-15T08:00:00Z ok" in capsys.readouterr().out
    put(env, now=T0 + 10, status="failed", rule_ids=[], digest_hash=None, counts=counts(0, 0, 0, 0))
    assert R.main(["status", env, "--archive", "acme-archive", "--now", str(T0 + 15)]) == 3
    assert " failed (seen" in capsys.readouterr().out
    assert R.main(["status", env, "--archive", "acme-archive", "--now", "5"]) == 1          # a future-dated history: refused


def test_arann_status_needs_the_archive_and_honours_json(env, capsys):
    from arann import cli
    put(env)
    assert cli.main(["status", "somedep", "--custodian-runs", env]) == 1
    assert "--archive" in capsys.readouterr().err
    cli.main(["status", "somedep", "--custodian-runs", env, "--archive", "acme-archive", "--now", str(T0 + 5)])
    assert "records" in capsys.readouterr().out                                              # text, not JSON


def test_a_folder_named_like_a_record_is_refused(env):
    put(env)
    d = os.path.join(runs_dir(env), "0000000002-0123456789abcdee.json")
    os.mkdir(d)
    os.chmod(d, 0o600)
    with pytest.raises(R.RunRecordError, match="plain file"):
        R.read_records(env, "acme-archive", now=T0)


@pytest.mark.parametrize("started,ended", [("soon", T0), (T0, None), (float("nan"), T0), (T0, float("inf")), (True, T0),
                                           (-5, T0), (T0, 10 ** 13)])
def test_times_must_be_real_times(env, started, ended):
    with pytest.raises(R.RunRecordError):
        R.write_record(env, "acme-archive", run_id=RID, started=started, ended=ended, status="ok", now=T0 + 10,
                       counts=counts(), rule_ids=[], digest_hash=None)
    assert not os.path.isdir(runs_dir(env)) or files(env) == []


def test_folder_is_fsynced_again_after_a_drop(env, monkeypatch):
    monkeypatch.setattr(R, "MAX_RECORDS", 2)
    dir_syncs = []
    real = os.fsync
    monkeypatch.setattr(os, "fsync", lambda fd: (dir_syncs.append(stat.S_ISDIR(os.fstat(fd).st_mode)), real(fd))[1])
    put(env)
    put(env, now=T0 + 1)
    assert dir_syncs.count(True) == 2                                    # one per write, nothing dropped yet
    dir_syncs.clear()
    put(env, now=T0 + 2)                                                 # drops the oldest
    assert dir_syncs.count(True) == 2 and len(files(env)) == 2


# ═══ review round (#1550): each test below was RED against ed45fc92 unless a comment says otherwise ═══════════════

import subprocess
import sys
import time as _time
import types

ARANN_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(R.__file__)))  # ship-closure: optional (the folder holding the arann package under test, for subprocess tests)


def guard_path(env):
    return os.path.join(runs_dir(env), ".records.guard")


def hold(env, how):
    """Take a flock on the guard from the test, as another process would."""
    import fcntl
    if not os.path.isdir(runs_dir(env)):
        os.mkdir(runs_dir(env), 0o700)
    fd = os.open(guard_path(env), os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, how)
    return fd


def runs_in_thread(fn):
    out = {}
    def go():
        try:
            out["r"] = fn()
        except Exception as e:                                         # pragma: no cover
            out["e"] = e
    t = threading.Thread(target=go, daemon=True)
    t.start()
    return t, out


# 1: the guard, deterministically (these kill 'no guard' and 'shared guard' without the race)
@pytest.mark.parametrize("how", ["EX", "SH"])
def test_a_writer_waits_for_any_other_holder_of_the_guard(env, how):
    import fcntl
    fd = hold(env, getattr(fcntl, "LOCK_" + how))
    t, out = runs_in_thread(lambda: put(env))
    t.join(0.4)
    assert t.is_alive() and files(env) == []
    os.close(fd)
    t.join(5)
    assert not t.is_alive() and "e" not in out and len(files(env)) == 1


def test_a_reader_waits_for_a_writer_but_not_for_another_reader(env):
    import fcntl
    put(env)
    sh = hold(env, fcntl.LOCK_SH)
    t, out = runs_in_thread(lambda: R.read_records(env, "acme-archive", now=T0))
    t.join(5)
    assert not t.is_alive() and len(out["r"]) == 1                     # two readers do not block each other
    os.close(sh)
    ex = hold(env, fcntl.LOCK_EX)
    t, out = runs_in_thread(lambda: R.read_records(env, "acme-archive", now=T0))
    t.join(0.4)
    assert t.is_alive()                                                 # a prune may be running: the reader waits
    os.close(ex)
    t.join(5)
    assert not t.is_alive() and len(out["r"]) == 1


def test_a_read_creates_no_guard_file(env):
    put(env)
    os.unlink(guard_path(env))
    assert len(R.read_records(env, "acme-archive", now=T0)) == 1
    assert not os.path.exists(guard_path(env))


def test_guard_is_opened_without_create_first_then_exclusively(env, monkeypatch):
    seen = []
    real = os.open
    def spy(path, flags, mode=0o777, **kw):
        if str(path) == ".records.guard":
            seen.append(flags)
        return real(path, flags, mode, **kw)
    monkeypatch.setattr(os, "open", spy)
    put(env)                                                            # no guard yet
    put(env, now=T0 + 1)                                                # the guard exists
    assert not seen[0] & os.O_CREAT                                     # (a) try plain
    assert seen[1] & os.O_CREAT and seen[1] & os.O_EXCL                 # (b) create exclusively, never a bare O_CREAT
    assert all(f & os.O_NONBLOCK for f in seen)
    assert not seen[-1] & os.O_CREAT                                    # the guard exists: no create at all


def test_guard_open_survives_the_create_race(env, monkeypatch):
    real = os.open
    state = {"n": 0}
    def flaky(path, flags, mode=0o777, **kw):
        if str(path) == ".records.guard" and flags & os.O_CREAT and state["n"] < 3:
            state["n"] += 1
            raise FileNotFoundError(2, "the kernel's create race")
        return real(path, flags, mode, **kw)
    monkeypatch.setattr(os, "open", flaky)
    put(env)
    assert state["n"] == 3 and len(files(env)) == 1


def test_guard_open_gives_up_after_bounded_retries(env, monkeypatch):
    real = os.open
    def never(path, flags, mode=0o777, **kw):
        if str(path) == ".records.guard":
            raise FileNotFoundError(2, "gone")
        return real(path, flags, mode, **kw)
    monkeypatch.setattr(os, "open", never)
    with pytest.raises(R.RunRecordError, match="guard"):
        put(env)


def test_many_processes_creating_the_guard_at_once_never_refuse(env):
    code = ("import sys,json;sys.path.insert(0,%r);from arann import custodian_runs as R;import os\n"
            "try:\n R.write_record(%r,'acme-archive',run_id='%%016x'%%int(sys.argv[1]),started=%r,ended=%r,status='ok',"
            "counts={'seen':0,'matched':0,'left_for_human':0,'failed':0},rule_ids=[],digest_hash=None,now=%r)\n"
            " print('ok')\nexcept R.RunRecordError as e:\n print('REFUSED',e)\n") % (ARANN_ROOT, env, T0, T0, T0)
    for rnd in range(6):
        d = os.path.join(runs_dir(env), "")
        if os.path.isdir(runs_dir(env)):
            for n in os.listdir(runs_dir(env)):
                os.unlink(os.path.join(runs_dir(env), n))
        ps = [subprocess.Popen([sys.executable, "-c", code, str(rnd * 100 + i + 1)], stdout=subprocess.PIPE, text=True)
              for i in range(12)]
        outs = [p.communicate(timeout=60)[0].strip() for p in ps]
        assert outs == ["ok"] * 12, outs


def test_guard_must_be_a_plain_private_file_of_ours(env, tmp_path):
    put(env)
    g = guard_path(env)
    os.chmod(g, 0o666)
    with pytest.raises(R.RunRecordError, match="guard"):
        put(env, now=T0 + 1)
    os.chmod(g, 0o600)
    os.link(g, tmp_path / "second-name")
    with pytest.raises(R.RunRecordError, match="guard"):
        put(env, now=T0 + 1)
    os.unlink(tmp_path / "second-name")
    put(env, now=T0 + 1)


# 2: the SA3 lock's temp file
def test_the_run_locks_temp_file_is_not_a_stray(env):
    put(env)
    lock_tmp = os.path.join(runs_dir(env), ".run.lock.0123456789abcdef.tmp")
    open(lock_tmp, "w").write("{}")
    assert len(R.read_records(env, "acme-archive", now=T0)) == 1       # a run is starting: not a refusal
    put(env, now=T0 + 1)                                                # and a leftover from a killed begin is not forever
    assert R.summary(env, "acme-archive", now=T0 + 5)["count"] == 2


def test_begin_in_a_loop_never_makes_a_status_read_refuse(env):
    stop = threading.Event()
    def spin():
        while not stop.is_set():
            rid = C.begin(env, "acme-archive", now=T0)
            if rid:
                C.release(env, rid)
    put(env)
    t = threading.Thread(target=spin, daemon=True)
    t.start()
    try:
        for _ in range(400):
            R.read_records(env, "acme-archive", now=T0)
    finally:
        stop.set()
        t.join(5)


def test_a_refusal_names_the_stray_file(env):
    put(env)
    open(os.path.join(runs_dir(env), "notes.txt"), "w").write("x")
    with pytest.raises(R.RunRecordError, match=r"notes\.txt"):
        R.read_records(env, "acme-archive", now=T0)
    open(os.path.join(runs_dir(env), "notes.txt"), "w").close()
    os.rename(os.path.join(runs_dir(env), "notes.txt"), os.path.join(runs_dir(env), "Alice Smith@example.org"))
    with pytest.raises(R.RunRecordError) as e:
        R.read_records(env, "acme-archive", now=T0)
    assert "Alice" not in str(e.value) and "example" not in str(e.value)       # an odd name is not echoed


# 3: a reader during a prune
def test_status_reads_during_prunes_are_never_refused(env):
    base = ("import sys;sys.path.insert(0,%r);from arann import custodian_runs as R\nR.MAX_RECORDS=5\n" % ARANN_ROOT)
    writer = base + ("for i in range(160):\n R.write_record(%r,'acme-archive',run_id='%%016x'%%(i+1),started=%r,ended=%r,"
                     "status='ok',counts={'seen':0,'matched':0,'left_for_human':0,'failed':0},rule_ids=[],digest_hash=None,now=%r)\n"
                     % (env, T0, T0, T0))
    reader = base + ("import os\nbad=0;n=0\nwhile not os.path.exists(%r):\n try:\n  R.read_records(%r,'acme-archive',now=%r);n+=1\n"
                     " except R.RunRecordError as e:\n  bad+=1;print(e)\nprint('reads',n,'refused',bad)\n"
                     % (os.path.join(env, "done"), env, T0))
    # The guard must exist before the reader starts: a reader that finds no guard reads unlocked (by design, a reader
    # creates nothing), and a prune could then remove a file between its listing and its open. So one write first, and
    # each round clears the records but keeps the guard.
    put(env)
    for n in range(5):
        for name in os.listdir(runs_dir(env)):
            if name != ".records.guard":
                os.unlink(os.path.join(runs_dir(env), name))
        assert os.path.isfile(guard_path(env))
        done = os.path.join(env, "done")
        if os.path.exists(done):
            os.unlink(done)
        rd = subprocess.Popen([sys.executable, "-c", reader], stdout=subprocess.PIPE, text=True)
        wr = subprocess.run([sys.executable, "-c", writer], capture_output=True, text=True, timeout=120)
        open(done, "w").close()
        out = rd.communicate(timeout=60)[0]
        assert wr.returncode == 0, wr.stderr
        assert out.strip().splitlines()[-1].endswith("refused 0"), out


# 4: rule_ids_more through a run
def test_a_run_keeps_the_overflow_count(env):
    ids = [f"{i:08x}-2222-3333-4444-555555555555" for i in range(R.MAX_RULE_IDS + 10)]
    with R.recorded_run(env, "acme-archive", clock=clock()) as run:
        run.finish(counts=counts(), rule_ids=ids, digest_hash=None)
    (rec,) = R.read_records(env, "acme-archive", now=T0)
    assert len(rec["rule_ids"]) == R.MAX_RULE_IDS and rec["rule_ids_more"] == 10


# 5: FIFOs
def _fifo_refused(env, name, act):
    p = os.path.join(runs_dir(env), name)
    os.mkfifo(p, 0o600)
    t, out = runs_in_thread(act)
    t.join(5)
    assert not t.is_alive(), "hung on a FIFO"
    assert isinstance(out.get("e"), R.RunRecordError)


def test_a_fifo_named_like_a_record_does_not_hang_status(env):
    put(env)
    _fifo_refused(env, "0000000002-0123456789abcdee.json", lambda: R.read_records(env, "acme-archive", now=T0))


def test_a_fifo_as_the_guard_does_not_hang_the_writer_or_keep_the_run_lock(env):
    os.mkdir(runs_dir(env), 0o700)
    os.mkfifo(guard_path(env), 0o600)
    def act():
        with R.recorded_run(env, "acme-archive", clock=clock()):
            pass
    t, out = runs_in_thread(act)
    t.join(5)
    assert not t.is_alive(), "hung on a FIFO"
    assert isinstance(out.get("e"), R.RunRecordError)
    assert not os.path.exists(os.path.join(env, C.LOCK_REL))           # the run lock was released


# 6: the run id is not a free-text channel
def test_a_planted_name_in_a_file_name_is_refused(env):
    put(env)
    p = os.path.join(runs_dir(env), files(env)[0])
    rec = json.load(open(p))
    rec["run"] = "Alice-Smith"
    new = os.path.join(runs_dir(env), "0000000001-Alice-Smith.json")
    os.unlink(p)
    open(new, "w").write(json.dumps(rec))
    os.chmod(new, 0o600)
    with pytest.raises(R.RunRecordError):
        R.read_records(env, "acme-archive", now=T0)


# lower items
def test_non_ascii_digits_and_impossible_dates_are_refused(env):
    put(env)
    for bad in ("2027-01-45T08:00:00Z", "2027-13-15T08:00:00Z", "2027-01-15T99:99:99Z", "\u0662027-01-15T08:00:00Z",
                "2027-01-15T08:00:00Z "):
        p = _mangle(env, lambda r, bad=bad: {**r, "ended": bad})
        with pytest.raises(R.RunRecordError):
            R.read_records(env, "acme-archive", now=T0 + 10 ** 8)       # far ahead, so only the date itself can be the reason
        _mangle(env, lambda r: {**r, "ended": "2027-01-15T08:00:00Z"})
    os.rename(p, os.path.join(runs_dir(env), "\u0660000000001-" + "%016x" % int(T0) + ".json"))
    with pytest.raises(R.RunRecordError):
        R.read_records(env, "acme-archive", now=T0)


def test_recording_the_same_run_twice_is_refused(env):
    put(env)
    with pytest.raises(R.RunRecordError, match="already"):
        put(env, now=T0 + 1, run_id="%016x" % int(T0))
    assert len(files(env)) == 1


def test_the_record_command_has_no_clock_flag(env):
    with pytest.raises(SystemExit):
        R.main(["record", env, "--archive", "acme-archive", "--run", RID, "--status", "ok", "--seen", "0", "--matched", "0",
                "--left", "0", "--failed", "0", "--now", "99999999999"])


def test_rule_ids_more_is_bounded_on_read(env):
    put(env)
    _mangle(env, lambda r: {**r, "rule_ids_more": 10 ** 3000})
    with pytest.raises(R.RunRecordError):
        R.read_records(env, "acme-archive", now=T0)


def test_a_bad_field_set_on_the_run_still_leaves_a_failed_record(env):
    with R.recorded_run(env, "acme-archive", clock=clock()) as run:
        run.digest_hash = "A" * 64
        run.finished = True
    (rec,) = R.read_records(env, "acme-archive", now=T0)
    assert rec["status"] == "failed" and rec["digest_hash"] is None and rec["counts"] == counts(0, 0, 0, 0)


# the reviewer's surviving mutants
def test_uid_of_a_record_and_of_runs_is_checked(env, monkeypatch):
    put(env)
    ffd = R._open_folder(env)
    rfd = R._open_runs(ffd, create=False)
    name = files(env)[0]
    real = os.geteuid()
    monkeypatch.setattr(os, "geteuid", lambda: real + 1)
    with pytest.raises(R.RunRecordError, match="not ours"):
        R._read_one(rfd, name)
    with pytest.raises(R.RunRecordError, match="not ours"):
        R._open_runs(ffd, create=False)
    monkeypatch.undo()
    os.close(rfd)
    os.close(ffd)


def test_rule_ids_are_lower_cased(env):
    put(env, rule_ids=[U2.upper()])
    assert R.read_records(env, "acme-archive", now=T0)[0]["rule_ids"] == [U2]


def test_a_clock_that_steps_back_never_ends_a_run_before_it_started(env):
    ck = clock()
    with R.recorded_run(env, "acme-archive", clock=ck) as run:
        ck.box[0] -= 100
        run.finish(counts=counts(), rule_ids=[], digest_hash=None)
    (rec,) = R.read_records(env, "acme-archive", now=T0)
    assert rec["status"] == "ok" and rec["started"] == rec["ended"]


def test_an_empty_digest_hash_is_refused(env):
    with pytest.raises(R.RunRecordError):
        put(env, digest_hash="")


def test_seq_zero_is_refused_on_read(env):
    put(env)
    p = os.path.join(runs_dir(env), files(env)[0])
    rec = json.load(open(p))
    rec["seq"] = 0
    os.unlink(p)
    new = os.path.join(runs_dir(env), "0000000000-" + rec["run"] + ".json")
    open(new, "w").write(json.dumps(rec))
    os.chmod(new, 0o600)
    with pytest.raises(R.RunRecordError):
        R.read_records(env, "acme-archive", now=T0)


def test_guard_owner_is_checked(env, monkeypatch):
    put(env)
    ffd = R._open_folder(env)
    rfd = R._open_runs(ffd, create=False)
    real = os.geteuid()
    monkeypatch.setattr(os, "geteuid", lambda: real + 1)
    with pytest.raises(R.RunRecordError, match="guard"):
        R._open_guard(rfd, create=False)
    monkeypatch.undo()
    os.close(rfd)
    os.close(ffd)


def test_a_failed_chmod_of_a_new_guard_closes_its_descriptor(env, monkeypatch):
    os.mkdir(runs_dir(env), 0o700)
    ffd = R._open_folder(env)
    rfd = R._open_runs(ffd, create=False)
    opened, real_open = [], os.open
    def spy_open(*a, **kw):
        fd = real_open(*a, **kw)
        opened.append(fd)
        return fd
    def bad_fchmod(fd, mode):
        raise PermissionError(1, "invented: fchmod refused")
    monkeypatch.setattr(os, "open", spy_open)
    monkeypatch.setattr(os, "fchmod", bad_fchmod)
    with pytest.raises(R.RunRecordError, match="guard"):
        R._open_guard(rfd, create=True)
    monkeypatch.undo()
    assert opened, "the guard was never created"
    for fd in opened:
        with pytest.raises(OSError):
            os.fstat(fd)                                               # closed, not leaked
    os.close(rfd)
    os.close(ffd)
