"""The run record of the scheduled custodian agent (SA5; plan §5B.4 step 5, row SA5).

After every scheduled run the agent writes ONE small record into `<environment folder>/runs/`. It says that a run
happened and how it went, and nothing about what was in the Inbox. No network, no key, no clock of its own (the caller's).

THE RECORD (`mnem.custodian-run/1`, exactly these fields, anything else refused on read):
  schema, archive, run (the SA3 run id), seq (a counter, 1, 2, 3 ...), status (`ok` | `failed`), started and ended
  (UTC `2027-01-15T08:00:00Z`), counts {seen, matched, left_for_human, failed} (whole numbers), rule_ids (the uuids of the
  rules that matched, at most MAX_RULE_IDS, with rule_ids_more saying how many more there were), digest_hash (the SHA-256 of
  the digest text the run filed, or null when none was filed). There is NO field for an ask's body, a name or an email, and
  the writer takes no free text: ids are uuids, the hash is 64 hex, the rest are numbers and two words.

WHERE AND HOW. One file per run, `runs/<seq:010d>-<run>.json`, in a 0700 folder, mode 0600. APPEND-ONLY: a record is never
opened for writing again. A new one is written to a temp file made with O_EXCL and mode 0600 (`.rec-<random>.tmp`), the file
is fsynced, `os.replace` puts it in place, and the folder is fsynced. Past the caps (MAX_RECORDS files or MAX_TOTAL_BYTES
bytes) the OLDEST files are removed, never the newest. Every open goes through the folder's descriptor with O_NOFOLLOW, so a
symlink (the environment folder, `runs/`, or a record) is refused, not followed. Writers take an exclusive flock on
`runs/.records.guard` around read-count-write-prune, so two writers never interleave.

FAIL CLOSED. Before it writes, and whenever `arann status` reads, the whole history is checked: a record that is corrupt,
unknown in a field, of another schema, the wrong mode, hard-linked, too large, out of sequence, or dated more than
CLOCK_SKEW_S ahead of `now` REFUSES the read and the write. The counter is never started again from a record that cannot be
read, because a reset counter would hide that history was lost. The person looks at the file, and removes or restores it.

KNOWN LIMITS. `O_NOFOLLOW` covers the LAST path component only: a symlink in a parent of the environment folder is followed
(macOS keeps `/tmp` and `/var` that way), so the folder's own path is the person's to keep clean (SA4's check lstats it).
A history cut from the NEWEST end (the latest records deleted) cannot be seen: the next write reuses their sequence numbers.
Deleting from the middle, or the oldest by hand, is seen (a gap) only for the middle. Readers take the guard SHARED, writers
EXCLUSIVE, so a reader waits for a write or prune in progress and never sees a half-pruned listing.

THE RUN. `recorded_run(folder, archive)` is the SA3 `begin` (environment check, then the run lock) plus the record: a run
that is skipped because another is live raises `RunSkipped` and writes nothing; one that crashes (any exception, Ctrl-C
included) or ends without `finish` still leaves a `failed` record, with no exception text in it, and the original error
propagates. The lock is released in every case.
"""
from __future__ import annotations

import calendar
import contextlib
import fcntl
import hashlib
import json
import os
import re
import secrets
import stat
import sys
import time
from typing import Any, Callable, Iterator, Optional

from . import custodian_task as _task
from . import tenantenv

SCHEMA = "mnem.custodian-run/1"
FIELDS = ("schema", "archive", "run", "seq", "status", "started", "ended", "counts", "rule_ids", "rule_ids_more",
          "digest_hash")
COUNT_FIELDS = ("seen", "matched", "left_for_human", "failed")
STATUSES = ("ok", "failed")
RUNS = "runs"
MAX_RECORDS = 240                 # 20 days at one run every 2 hours
MAX_TOTAL_BYTES = 512 * 1024
MAX_RECORD_BYTES = 4096
MAX_RULE_IDS = 50
MAX_COUNT = 1_000_000
#: a record dated this far past `now` is "from the future"; less is an ordinary clock difference
CLOCK_SKEW_S = 300
_GUARD = ".records.guard"
_IGNORED = frozenset({".run.lock", ".run.lock.guard", _GUARD})      # the SA3 lock files and ours
#: the SA3 lock's temp file (`acquire` writes `.run.lock.<run id>.tmp`, then replaces): present while a run starts, or for good if `begin` was killed
_LOCK_TMP_RE = re.compile(r"\.run\.lock\.[A-Za-z0-9_-]+\.tmp")
_SAFE_NAME = re.compile(r"[A-Za-z0-9._-]{1,80}")
_TMP_RE = re.compile(r"\.rec-[0-9a-f]+\.tmp")
_NAME_RE = re.compile(r"([0-9]{10})-([0-9a-f]{16})\.json")
_RUN_RE = re.compile(r"[0-9a-f]{16}")             # the SA3 run id: token_hex(8); no free text can ride in it
_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_HEX64 = re.compile(r"[0-9a-f]{64}")
_TIME = re.compile(r"([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})Z")


class RunRecordError(RuntimeError):
    """A record is refused, or the history cannot be trusted. The message names what is wrong, never a value."""


class RunSkipped(RuntimeError):
    """Another run is live (its lock is held); this one does nothing and writes no record."""


# ── plain checks ─────────────────────────────────────────────────────────────────────────────────────────────

def _fmt(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(t)))


def _parse(text: Any) -> Optional[int]:
    m = _TIME.fullmatch(text) if isinstance(text, str) else None
    if not m:
        return None
    try:
        t = calendar.timegm(tuple(int(x) for x in m.groups()) + (0, 0, 0))
        return t if _fmt(t) == text else None                # 2027-01-45 or 99:99:99 roll over; they are not times
    except (ValueError, OverflowError, OSError):
        return None


def _is_count(v: Any) -> bool:
    return type(v) is int and 0 <= v <= MAX_COUNT


def _norm_counts(c: Any) -> dict:
    if not (isinstance(c, dict) and set(c) == set(COUNT_FIELDS) and all(_is_count(c[k]) for k in COUNT_FIELDS)):
        raise RunRecordError(f"counts must be exactly {', '.join(COUNT_FIELDS)}, each a whole number 0..{MAX_COUNT}")
    return {k: c[k] for k in COUNT_FIELDS}


def _unique_rules(ids: Any) -> list:
    """The rule uuids, lower-cased and de-duplicated, ALL of them (the cap is `write_record`'s)."""
    if not (isinstance(ids, (list, tuple)) and all(isinstance(i, str) and _UUID.fullmatch(i) for i in ids)):
        raise RunRecordError("rule_ids must be a list of rule uuids")
    seen: list = []
    for i in ids:
        if i.lower() not in seen:
            seen.append(i.lower())
    return seen


def _norm_rules(ids: Any) -> tuple:
    seen = _unique_rules(ids)
    return seen[:MAX_RULE_IDS], max(0, len(seen) - MAX_RULE_IDS)


def _norm_hash(h: Any) -> Optional[str]:
    if h is not None and not (isinstance(h, str) and _HEX64.fullmatch(h)):
        raise RunRecordError("digest_hash must be 64 lowercase hex, or null")
    return h


def _norm_run(r: Any) -> str:
    if not (isinstance(r, str) and _RUN_RE.fullmatch(r)):
        raise RunRecordError("the run id is not a plain id")
    return r


def _norm_archive(a: Any) -> str:
    if not tenantenv.valid_archive(a):
        raise RunRecordError("the archive must be named (a valid archive name)")
    return a


def digest_hash(text: Optional[str]) -> Optional[str]:
    """The `digest_hash` for the digest text a run filed (None when no digest was filed)."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest() if text else None


# ── the folders, opened without following a link ─────────────────────────────────────────────────────────────

def _open_folder(folder: str) -> int:
    try:
        return os.open(os.path.abspath(os.path.expanduser(str(folder))), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        raise RunRecordError("the environment folder cannot be opened (it is missing, not a folder, or a symlink)") from None


def _open_runs(ffd: int, *, create: bool) -> Optional[int]:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        rfd = os.open(RUNS, flags, dir_fd=ffd)
    except FileNotFoundError:
        if not create:
            return None
        try:
            os.mkdir(RUNS, 0o700, dir_fd=ffd)
        except FileExistsError:
            pass
        except OSError:
            raise RunRecordError("runs/ cannot be created") from None
        try:
            rfd = os.open(RUNS, flags, dir_fd=ffd)
            os.fchmod(rfd, 0o700)
        except OSError:
            raise RunRecordError("runs/ is a symlink or not a folder") from None
    except OSError:
        raise RunRecordError("runs/ is a symlink or not a folder") from None
    st = os.fstat(rfd)
    if st.st_uid != os.geteuid() or stat.S_IMODE(st.st_mode) != 0o700:
        os.close(rfd)
        raise RunRecordError(f"runs/ is mode {stat.S_IMODE(st.st_mode):04o}, not 0700 (or not ours)")
    return rfd


_GUARD_TRIES = 20


def _open_guard(rfd: int, *, create: bool) -> Optional[int]:
    """The guard file's descriptor, or None (a reader, and there is no guard yet). Never a bare `O_CREAT` open: on macOS
    `openat(O_CREAT)` without `O_EXCL` can fail with ENOENT when several openers create the same file at once. So: open
    what is there; if it is missing, create it with `O_EXCL`; if someone else won (or the kernel said ENOENT), look again."""
    base = os.O_NOFOLLOW | os.O_NONBLOCK                   # NONBLOCK: a FIFO planted under this name must not hang us
    for _ in range(_GUARD_TRIES):
        try:
            fd = os.open(_GUARD, os.O_RDONLY | base, dir_fd=rfd)
        except FileNotFoundError:
            if not create:
                return None
            try:
                fd = os.open(_GUARD, os.O_WRONLY | os.O_CREAT | os.O_EXCL | base, 0o600, dir_fd=rfd)
            except (FileExistsError, FileNotFoundError):
                continue
            except OSError:
                break
            try:
                os.fchmod(fd, 0o600)                       # only a file WE just made: a wrong mode we find is refused below
            except OSError:
                os.close(fd)                               # every error path past an open closes what it opened
                break
        except OSError:
            break
        try:
            st = os.fstat(fd)
        except OSError:
            os.close(fd)
            break
        if not (stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and st.st_uid == os.geteuid()
                and stat.S_IMODE(st.st_mode) == 0o600):
            os.close(fd)
            raise RunRecordError("runs/.records.guard is not a plain file of ours with mode 0600 and one link")
        return fd
    raise RunRecordError("runs/.records.guard cannot be opened (a symlink, or not ours)")


@contextlib.contextmanager
def _guard(rfd: int, *, shared: bool = False) -> Iterator[None]:
    """Writers hold it exclusively (read, count, write, prune); readers hold it shared if it exists, so a prune never
    removes a file between a reader's listing and its read. A reader creates nothing."""
    fd = _open_guard(rfd, create=not shared)
    try:
        if fd is not None:
            fcntl.flock(fd, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
        yield
    finally:
        if fd is not None:
            os.close(fd)


# ── reading and checking the history ─────────────────────────────────────────────────────────────────────────

def _read_one(rfd: int, name: str) -> tuple:
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=rfd)      # NONBLOCK: a FIFO must not hang us
    except OSError:
        raise RunRecordError("a record is a symlink or cannot be opened") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise RunRecordError("a record is not a plain file")
        if st.st_nlink != 1:
            raise RunRecordError("a record has more than one hard link")
        if st.st_uid != os.geteuid() or stat.S_IMODE(st.st_mode) != 0o600:
            raise RunRecordError(f"a record is mode {stat.S_IMODE(st.st_mode):04o}, not 0600 (or not ours)")
        if st.st_size > MAX_RECORD_BYTES:
            raise RunRecordError("a record is too large")
        raw = os.read(fd, MAX_RECORD_BYTES + 1)
    finally:
        os.close(fd)
    try:
        rec = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        raise RunRecordError("a record is not valid JSON") from None
    return rec, len(raw)


def _check(rec: Any, name: str, archive: str, now: float) -> dict:
    m = _NAME_RE.fullmatch(name)
    if not isinstance(rec, dict) or set(rec) != set(FIELDS):
        raise RunRecordError("a record is not an object with exactly the run-record fields")
    if rec["schema"] != SCHEMA:
        raise RunRecordError("a record has another schema (written by a newer or older version)")
    if rec["archive"] != archive:
        raise RunRecordError("a record names a different archive")
    if not (type(rec["seq"]) is int and rec["seq"] > 0 and rec["seq"] == int(m.group(1)) and rec["run"] == m.group(2)):
        raise RunRecordError("a record's sequence or run id does not match its file name")
    if rec["status"] not in STATUSES:
        raise RunRecordError("a record has an unknown status")
    t0, t1 = _parse(rec["started"]), _parse(rec["ended"])
    if t0 is None or t1 is None or t1 < t0:
        raise RunRecordError("a record has a bad start or end time")
    if t1 > now + CLOCK_SKEW_S:                         # (the start is never after the end, so this covers both)
        raise RunRecordError("a record is future-dated (the clock moved back, or the file was written elsewhere)")
    try:
        _norm_counts(rec["counts"])
        ids, _more = _norm_rules(rec["rule_ids"])
        _norm_hash(rec["digest_hash"])
    except RunRecordError as e:
        raise RunRecordError(f"a record is malformed: {e}") from None
    if ids != rec["rule_ids"]:
        raise RunRecordError("a record's rule ids are not in the written form")
    if type(rec["rule_ids_more"]) is not int or not 0 <= rec["rule_ids_more"] <= MAX_COUNT:
        raise RunRecordError("a record's rule_ids_more is not a count")
    return rec


def _scan(rfd: int, archive: str, now: float) -> list:
    """Every record, oldest first, as (name, record, size). Raises `RunRecordError` on anything that cannot be trusted."""
    out = []
    for name in sorted(os.listdir(rfd)):
        if name in _IGNORED or _TMP_RE.fullmatch(name) or _LOCK_TMP_RE.fullmatch(name):
            continue
        if not _NAME_RE.fullmatch(name):
            shown = name if _SAFE_NAME.fullmatch(name) else "(a name with unusual characters)"
            raise RunRecordError(f"runs/ holds an unexpected file: {shown}")
        rec, size = _read_one(rfd, name)
        out.append((name, _check(rec, name, archive, now), size))
    for (_, a, _s), (_, b, _s2) in zip(out, out[1:]):
        if b["seq"] != a["seq"] + 1:
            raise RunRecordError("the records are out of sequence (one is missing or repeated)")
    return out


def read_records(folder: str, archive: str, *, now: Optional[float] = None) -> list:
    """The whole history, oldest first. [] when the agent never ran. Raises `RunRecordError` rather than return a history
    that cannot be trusted. Read-only: creates and changes nothing."""
    _norm_archive(archive)
    now = time.time() if now is None else now
    ffd = _open_folder(folder)
    try:
        rfd = _open_runs(ffd, create=False)
        if rfd is None:
            return []
        try:
            with _guard(rfd, shared=True):
                return [r for _, r, _s in _scan(rfd, archive, now)]
        finally:
            os.close(rfd)
    finally:
        os.close(ffd)


def summary(folder: str, archive: str, *, now: Optional[float] = None) -> dict:
    """What `arann status` shows: how many records, the last one, when a run last went well, the failure streak."""
    recs = read_records(folder, archive, now=now)
    streak = 0
    for r in reversed(recs):
        if r["status"] != "failed":
            break
        streak += 1
    ok_runs = [r for r in recs if r["status"] == "ok"]
    return {"archive": archive, "count": len(recs), "last": recs[-1] if recs else None,
            "last_ok": ok_runs[-1]["ended"] if ok_runs else None, "consecutive_failures": streak,
            "ok": not recs or recs[-1]["status"] == "ok"}


# ── writing ──────────────────────────────────────────────────────────────────────────────────────────────────

def write_record(folder: str, archive: str, *, run_id: str, started: float, ended: float, status: str, counts: dict,
                 rule_ids: Any, digest_hash: Optional[str], now: Optional[float] = None) -> dict:
    """Append one record (see the module doc). Returns it. Raises `RunRecordError` and writes nothing when an input is
    out of shape, or when the existing history cannot be trusted."""
    _norm_archive(archive)
    run_id = _norm_run(run_id)
    if status not in STATUSES:
        raise RunRecordError("status must be ok or failed")
    counts = _norm_counts(counts)
    ids, more = _norm_rules(rule_ids)
    digest_hash = _norm_hash(digest_hash)
    now = time.time() if now is None else now
    for t in (started, ended):
        if not (isinstance(t, (int, float)) and not isinstance(t, bool) and t == t and 0 <= t < 253402300800):
            raise RunRecordError("started and ended must be times")
    if int(ended) < int(started):
        raise RunRecordError("a run cannot end before it started")
    if ended > now + CLOCK_SKEW_S:
        raise RunRecordError("the record would be future-dated")
    ffd = _open_folder(folder)
    try:
        rfd = _open_runs(ffd, create=True)
        try:
            with _guard(rfd):
                existing = _scan(rfd, archive, now)
                if any(e[1]["run"] == run_id for e in existing):
                    raise RunRecordError("that run already has a record")
                seq = existing[-1][1]["seq"] + 1 if existing else 1
                rec = {"schema": SCHEMA, "archive": archive, "run": run_id, "seq": seq, "status": status,
                       "started": _fmt(started), "ended": _fmt(ended), "counts": counts, "rule_ids": ids,
                       "rule_ids_more": more, "digest_hash": digest_hash}
                data = (json.dumps(rec, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")
                if len(data) > MAX_RECORD_BYTES:
                    raise RunRecordError("the record is too large")
                name = f"{seq:010d}-{run_id}.json"
                _put(rfd, name, data)
                _prune(rfd, existing + [(name, rec, len(data))])
            return rec
        finally:
            os.close(rfd)
    finally:
        os.close(ffd)


def _put(rfd: int, name: str, data: bytes) -> None:
    for stale in os.listdir(rfd):                         # a crashed writer's temp (we hold the guard, so none is in use)
        if _TMP_RE.fullmatch(stale):
            with contextlib.suppress(OSError):
                os.unlink(stale, dir_fd=rfd)
    tmp = f".rec-{secrets.token_hex(8)}.tmp"
    placed = False
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=rfd)
        try:
            os.fchmod(fd, 0o600)
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view):]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, name, src_dir_fd=rfd, dst_dir_fd=rfd)
        placed = True
        os.fsync(rfd)
    except OSError:
        if not placed:
            with contextlib.suppress(OSError):
                os.unlink(tmp, dir_fd=rfd)
        raise RunRecordError("the record could not be written") from None


def _prune(rfd: int, entries: list) -> None:
    """Drop the OLDEST past the caps. The newest record always stays."""
    total = sum(e[2] for e in entries)
    dropped = False
    while len(entries) > 1 and (len(entries) > MAX_RECORDS or total > MAX_TOTAL_BYTES):
        name, _rec, size = entries.pop(0)
        os.unlink(name, dir_fd=rfd)
        total -= size
        dropped = True
    if dropped:
        os.fsync(rfd)


# ── a run ────────────────────────────────────────────────────────────────────────────────────────────────────

class Run:
    """What the body of `recorded_run` holds. `note` keeps the counts so far (a crash records them); `finish` says the run
    went to the end and what it did."""

    def __init__(self, run_id: str, started: float):
        self.run_id = run_id
        self.started = started
        self.counts = {k: 0 for k in COUNT_FIELDS}
        self.rule_ids: Any = []
        self.digest_hash: Optional[str] = None
        self.finished = False

    def note(self, counts: dict) -> None:
        self.counts = _norm_counts(counts)

    def finish(self, *, counts: dict, rule_ids: Any, digest_hash: Optional[str]) -> None:
        if self.finished:
            raise RunRecordError("finish was already called for this run")
        c, r, h = _norm_counts(counts), _unique_rules(rule_ids), _norm_hash(digest_hash)
        self.counts, self.rule_ids, self.digest_hash, self.finished = c, r, h, True


@contextlib.contextmanager
def recorded_run(folder: str, archive: str, *, clock: Callable[[], float] = time.time) -> Iterator[Run]:
    """The SA3 `begin` (environment check, run lock), a check that the history is sound, the body, and the record.
    Raises `RunSkipped` while another run is live, `tenantenv.EnvCheckError` / `custodian_task.TaskError` on a refused
    environment, `RunRecordError` on an untrustworthy history. In those cases nothing is written."""
    folder = _task._named_folder(folder, archive)
    t0 = clock()
    rid = _task.begin(folder, archive, now=t0)
    if rid is None:
        raise RunSkipped("another run is live; this one is skipped")
    try:
        read_records(folder, archive, now=clock())
        run = Run(rid, t0)
        try:
            yield run
        except BaseException:
            with contextlib.suppress(RunRecordError, OSError):        # a failed record write must not hide the crash
                _write_for(folder, archive, run, "failed", clock)
            raise
        _write_for(folder, archive, run, "ok" if run.finished else "failed", clock)
    finally:
        _task.release(folder, rid)


def _write_for(folder: str, archive: str, run: Run, status: str, clock: Callable[[], float]) -> dict:
    end = clock()
    fields = dict(run_id=run.run_id, started=run.started, ended=max(end, run.started), now=end)
    try:
        return write_record(folder, archive, status=status, counts=run.counts, rule_ids=run.rule_ids,
                            digest_hash=run.digest_hash, **fields)
    except RunRecordError:
        # a field set straight on the Run (not through note/finish) is out of shape: still leave a record that says
        # the run failed, with the fields that cannot be trusted cleaned. If the history itself is the problem this raises too.
        return write_record(folder, archive, status="failed", counts={k: 0 for k in COUNT_FIELDS}, rule_ids=[],
                            digest_hash=None, **fields)


# ── the command line ─────────────────────────────────────────────────────────────────────────────────────────

def _wall() -> float:
    return time.time()


def render_summary(s: dict) -> str:
    last = s["last"]
    if last is None:
        return f"{s['archive']}: the custodian agent has not run yet"
    c = last["counts"]
    return (f"{s['archive']}: last run {last['ended']} {last['status']} (seen {c['seen']}, matched {c['matched']}, "
            f"left for a human {c['left_for_human']}, failed {c['failed']}); last ok {s['last_ok'] or 'never'}; "
            f"{s['consecutive_failures']} failed in a row; {s['count']} records")


def main(argv: Optional[list] = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="python -m arann.custodian_runs")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("status", help="the run history of one archive")
    r = sub.add_parser("record", help="write the record of the run that holds the lock (call before `end`)")
    for p in (s, r):
        p.add_argument("folder")
        p.add_argument("--archive", required=True)
    s.add_argument("--now", type=float, help=argparse.SUPPRESS)         # (a read-only test hook; `record` has no clock flag)
    s.add_argument("--json", action="store_true")
    r.add_argument("--run", required=True)
    r.add_argument("--status", choices=STATUSES, required=True)
    r.add_argument("--seen", type=int, required=True)
    r.add_argument("--matched", type=int, required=True)
    r.add_argument("--left", type=int, required=True)
    r.add_argument("--failed", type=int, required=True)
    r.add_argument("--rule", action="append", default=[], help="a matched rule's uuid (repeatable)")
    r.add_argument("--digest-hash")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "status":
            sm = summary(a.folder, a.archive, now=a.now)
            print(json.dumps(sm, indent=2) if a.json else render_summary(sm))
            return 0 if sm["ok"] else 3
        folder = _task._named_folder(a.folder, a.archive)
        lock = _task._read_lock(os.path.join(folder, _task.LOCK_REL))
        if lock is None or lock["run"] != a.run:
            raise RunRecordError("that run does not hold the run lock")
        now = _wall()
        rec = write_record(folder, a.archive, run_id=a.run, started=float(lock["at"]), ended=max(now, float(lock["at"])),
                           status=a.status, counts={"seen": a.seen, "matched": a.matched, "left_for_human": a.left,
                                                    "failed": a.failed},
                           rule_ids=a.rule, digest_hash=a.digest_hash, now=now)
        print(f"recorded run {rec['run']} (#{rec['seq']}, {rec['status']})")
        return 0
    except (RunRecordError, _task.TaskError) as e:
        print(f"REFUSED: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
