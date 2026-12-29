"""The signature mirror (mnemdrive security S3): restore, update, check, publish — and a bad run publishes nothing."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from datetime import datetime, timedelta, timezone

import pytest

from mnemscan import mirror as mr

def _db(body: bytes, when: str = "26 Nov 2026 04-00 +0000") -> bytes:
    """A database as ClamAV ships one: a 512-byte header that names the MD5 of what follows it."""
    return f"ClamAV-VDB:{when}:27470:100:90:{hashlib.md5(body).hexdigest()}:sig:builder:1".encode().ljust(512, b" ") + body


class FakeBucket:
    def __init__(self, objects=None):
        self.objects = dict(objects or {})
        self.puts = []

    def bucket(self) -> mr.Bucket:
        def get(name, path):
            with open(path, "wb") as f:
                f.write(self.objects[name])

        def put(path, name):
            with open(path, "rb") as f:
                self.objects[name] = f.read()
            self.puts.append(name)
        return mr.Bucket(names=lambda prefix: sorted(n for n in self.objects if n.startswith(prefix)),
                         get=get, put=put)


def _writer(files: dict, state: dict = None, seen: dict = None):
    """A stand-in for `cvd update`: records what it found in its home, then writes `files`."""
    def update(home):
        db = os.path.join(home, ".cvdupdate", "database")
        if seen is not None:
            seen.update({f: open(os.path.join(db, f), "rb").read() for f in os.listdir(db)})
            seen["_state"] = os.listdir(os.path.join(home, ".cvdupdate"))
        for name, data in files.items():
            with open(os.path.join(db, name), "wb") as f:
                f.write(data)
        st = dict(state or {"dbs": {"daily.cvd": {"local version": 27470}}})
        with open(os.path.join(home, ".cvdupdate", "state.json"), "w") as f:
            json.dump(st, f)
    return update


FULL = {"main.cvd": _db(b"main"), "daily.cvd": _db(b"daily 27470"), "bytecode.cvd": _db(b"bc")}


def test_A_FIRST_RUN_PUBLISHES_FILES_THEN_STATE():
    fb = FakeBucket()
    out = mr.run(fb.bucket(), update=_writer(FULL))
    assert out["uploaded"] == ["bytecode.cvd", "daily.cvd", "main.cvd"]
    assert fb.puts == ["database/bytecode.cvd", "database/daily.cvd", "database/main.cvd", "state/state.json"]


def test_B_A_LATER_RUN_RESTORES_WHAT_THE_BUCKET_HAS_AND_UPLOADS_ONLY_CHANGES():
    fb = FakeBucket({**{f"database/{k}": v for k, v in FULL.items()},
                     "state/state.json": b'{"old": true}', "state/config.json": b"{}",
                     "state/unrelated.txt": b"x", "database/notes.txt": b"x"})
    seen = {}
    out = mr.run(fb.bucket(), update=_writer({"daily.cvd": _db(b"daily 27471")}, seen=seen))
    assert set(seen) - {"_state"} == set(FULL)                 # cvdupdate saw what it already had
    assert "state.json" in seen["_state"] and "unrelated.txt" not in seen["_state"]
    assert "config.json" not in seen["_state"]                 # it names the folders of the run that wrote it
    assert out["uploaded"] == ["daily.cvd"]
    assert fb.objects["database/daily.cvd"] == _db(b"daily 27471")
    assert fb.puts == ["database/daily.cvd", "state/state.json"]


def test_C_CLD_COUNTS_FOR_ITS_STEM():
    fb = FakeBucket()
    files = {"main.cvd": FULL["main.cvd"], "daily.cld": _db(b"daily as cld"), "bytecode.cvd": FULL["bytecode.cvd"]}
    assert mr.run(fb.bucket(), update=_writer(files))["published"] == ["bytecode.cvd", "daily.cld", "main.cvd"]


@pytest.mark.parametrize("files,why", [
    ({"main.cvd": FULL["main.cvd"], "daily.cvd": FULL["daily.cvd"]}, "no bytecode"),
    ({**FULL, "daily.cvd": b""}, "empty"),
    ({**FULL, "daily.cvd": b"<html>rate limited</html>" * 10}, "not a ClamAV database"),
])
def test_D_A_SHORT_OR_MALFORMED_SET_PUBLISHES_NOTHING(files, why):
    fb = FakeBucket({"database/daily.cvd": FULL["daily.cvd"]})
    with pytest.raises(mr.MirrorError, match=why):
        mr.run(fb.bucket(), update=_writer(files))
    assert fb.puts == [] and fb.objects == {"database/daily.cvd": FULL["daily.cvd"]}


@pytest.mark.parametrize("exc", [subprocess.CalledProcessError(1, ["cvd"]), subprocess.TimeoutExpired(["cvd"], 1)])
def test_E_A_FAILED_UPDATE_WITH_NOTHING_TO_SHOW_PUBLISHES_NOTHING(exc):
    fb = FakeBucket()

    def update(home):
        raise exc
    with pytest.raises(mr.MirrorError, match="cvd update"):
        mr.run(fb.bucket(), update=update)
    assert fb.puts == []


def test_F_NOTHING_CHANGED_UPLOADS_ONLY_STATE():
    fb = FakeBucket({f"database/{k}": v for k, v in FULL.items()})
    out = mr.run(fb.bucket(), update=_writer({}))
    assert out["uploaded"] == [] and fb.puts == ["state/state.json"]


def test_G_THE_REAL_UPDATE_POINTS_HOME_AT_THE_SCRATCH_DIR(monkeypatch):
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: calls.append((cmd, kw["env"]["HOME"], kw["check"])))
    mr.cvd_update("/scratch/home")
    assert calls == [(["cvd", "update"], "/scratch/home", True)]


def test_H_SCRATCH_IS_REMOVED(tmp_path):
    fb = FakeBucket()
    mr.run(fb.bucket(), update=_writer(FULL), scratch=str(tmp_path))
    assert list(tmp_path.iterdir()) == []


def test_I_MAIN_REFUSES_WITHOUT_A_BUCKET(monkeypatch):
    monkeypatch.delenv("MNEMSCAN_DB_BUCKET", raising=False)
    with pytest.raises(SystemExit, match="MNEMSCAN_DB_BUCKET"):
        mr.main()


def test_J_EVERY_RUN_PUBLISHES_ITS_OWN_DOWNLOAD(tmp_path):
    """The real cvdupdate writes config.json with absolute paths, and obeys the one it finds. one deployment's mirror stayed at
    its first version for 26 days (27 Nov to 23 Dec 2026) because that file went through the bucket."""
    def like_cvdupdate(files):
        def update(home):
            root = os.path.join(home, ".cvdupdate")
            cfg = os.path.join(root, "config.json")
            if not os.path.exists(cfg):
                with open(cfg, "w") as f:
                    json.dump({"db directory": os.path.join(root, "database"),
                               "state file": os.path.join(root, "state.json")}, f)
            with open(cfg) as f:
                c = json.load(f)
            os.makedirs(c["db directory"], exist_ok=True)
            for name, data in files.items():
                with open(os.path.join(c["db directory"], name), "wb") as f:
                    f.write(data)
            with open(c["state file"], "w") as f:
                json.dump({"dbs": {}}, f)
        return update

    fb = FakeBucket()
    mr.run(fb.bucket(), update=like_cvdupdate(FULL), scratch=str(tmp_path))
    newer = dict(FULL, **{"daily.cvd": _db(b"daily 28220")})
    out = mr.run(fb.bucket(), update=like_cvdupdate(newer), scratch=str(tmp_path))
    assert out["uploaded"] == ["daily.cvd"] and fb.objects["database/daily.cvd"] == newer["daily.cvd"]
    # a bucket an older mirror already left a config.json in heals on its next run
    fb.objects["state/config.json"] = json.dumps({"db directory": str(tmp_path / "gone" / "database"),
                                                  "state file": str(tmp_path / "gone" / "state.json")}).encode()
    newest = dict(FULL, **{"daily.cvd": _db(b"daily 28221")})
    assert mr.run(fb.bucket(), update=like_cvdupdate(newest), scratch=str(tmp_path))["uploaded"] == ["daily.cvd"]


BUILT = datetime(2026, 11, 26, 4, 0, tzinfo=timezone.utc)                     # what `_db` says


@pytest.fixture(autouse=True)
def _today(monkeypatch):
    """`run` reads the clock once, for the age of the list. `_db`'s list is an hour old unless a test says otherwise."""
    monkeypatch.setitem(mr.run.__kwdefaults__, "now", lambda: BUILT + timedelta(hours=1))


def test_K_A_LIST_THAT_STAYS_OLD_FAILS_THE_RUN():
    """The outage of 27 Nov 2026: the update "worked", nothing new arrived, and the job said success for 26 days."""
    fb = FakeBucket({f"database/{k}": v for k, v in FULL.items()})
    with pytest.raises(mr.MirrorError, match=r"built 2026-11-26 04:00 UTC, more than 2 days ago"):
        mr.run(fb.bucket(), update=_writer({}), now=lambda: BUILT + timedelta(days=2, seconds=1))
    assert mr.run(fb.bucket(), update=_writer({}), now=lambda: BUILT + timedelta(days=2))["uploaded"] == []


def test_L_A_LATE_LIST_IS_STILL_PUBLISHED():
    fb = FakeBucket()
    with pytest.raises(mr.MirrorError):
        mr.run(fb.bucket(), update=_writer(FULL), now=lambda: BUILT + timedelta(days=2, hours=5))
    assert set(fb.objects) == {"database/main.cvd", "database/daily.cvd", "database/bytecode.cvd", "state/state.json"}


def test_M_ONLY_THE_DAILY_LIST_HAS_TO_BE_NEW():
    """main and bytecode are months old by design."""
    old = "16 Sep 2021 08-32 -0400"
    fb = FakeBucket()
    mr.run(fb.bucket(), update=_writer({**FULL, "main.cvd": _db(b"main", old), "bytecode.cvd": _db(b"bc", old)}))


def test_N_THE_NEWEST_DAILY_COUNTS_AND_ITS_OWN_TIME_ZONE():
    old = "01 Nov 2026 04-00 +0000"
    here = "26 Nov 2026 01-26 -0500"   # 06:26 UTC
    fb = FakeBucket()
    mr.run(fb.bucket(), update=_writer({**FULL, "daily.cvd": _db(b"x", old), "daily.cld": _db(b"y", here)}),
           now=lambda: BUILT + timedelta(days=2, hours=2))


def test_O_A_LIST_WITHOUT_A_DATE_FAILS_THE_RUN():
    fb = FakeBucket()
    with pytest.raises(mr.MirrorError, match="does not say when"):
        mr.run(fb.bucket(), update=_writer({**FULL, "daily.cvd": _db(b"daily", "sometime")}))


def test_P_THE_JOB_EXITS_NOT_ZERO(monkeypatch):
    monkeypatch.setenv("MNEMSCAN_DB_BUCKET", "b")
    monkeypatch.setattr(mr, "gcs_bucket", lambda name: None)

    def stale(bucket):
        raise mr.MirrorError("old")
    monkeypatch.setattr(mr, "run", stale)
    with pytest.raises(SystemExit) as e:
        mr.main()
    assert e.value.code == "mnemscan mirror: FAILED: old"           # a string: Python exits 1 with it


def test_Q_THE_JOB_FAILS_BEFORE_THE_SCANNER_REFUSES():
    from mnemscan import scan
    assert mr.MAX_DAILY_AGE < scan.MAX_DB_AGE


def test_R_ONE_DATABASE_THAT_FAILS_KEEPS_THE_OTHERS_AND_FAILS_THE_RUN():
    """`cvd update` exits 1 when only bytecode was refused (429); the daily list it did fetch must not be thrown away."""
    fb = FakeBucket({f"database/{k}": v for k, v in FULL.items()})

    def update(home):
        _writer({"daily.cvd": _db(b"daily 27471")})(home)
        raise subprocess.CalledProcessError(1, ["cvd"])
    with pytest.raises(mr.MirrorError, match=r"exit 1\); what did arrive is published"):
        mr.run(fb.bucket(), update=update)
    assert fb.puts == ["database/daily.cvd", "state/state.json"] and fb.objects["database/daily.cvd"] == _db(b"daily 27471")


def test_S_A_NEW_BYTECODE_DOES_NOT_HIDE_AN_OLD_DAILY():
    new = "28 Nov 2026 04-00 +0000"
    with pytest.raises(mr.MirrorError, match="built 2026-11-26"):
        mr.run(FakeBucket().bucket(), update=_writer({**FULL, "bytecode.cvd": _db(b"bc", new), "main.cvd": _db(b"m", new)}),
               now=lambda: BUILT + timedelta(days=2, hours=1))


def _cut_short(files, state=None, code=1):
    """cvdupdate opens the live file, writes, and dies half way (disk full, out of memory): exit 1 or a signal."""
    def update(home):
        _writer(files)(home)
        if state is not None:
            with open(os.path.join(home, ".cvdupdate", "state.json"), "w") as f:
                f.write(state)
        raise subprocess.CalledProcessError(code, ["cvd"])
    return update


@pytest.mark.parametrize("code", [1, -9])
def test_T_HALF_A_DOWNLOAD_NEVER_REPLACES_A_GOOD_LIST(code):
    good = {f"database/{k}": v for k, v in FULL.items()}
    fb = FakeBucket(good)
    with pytest.raises(mr.MirrorError, match=r"cvd update failed .*daily.cvd is not whole"):
        mr.run(fb.bucket(), update=_cut_short({"daily.cvd": _db(b"daily 27471, all of it")[:-5]}, code=code))
    assert fb.puts == [] and fb.objects == good


def test_U_A_BROKEN_FILE_IN_THE_BUCKET_IS_FETCHED_AGAIN_FROM_NOTHING():
    fb = FakeBucket({**{f"database/{k}": v for k, v in FULL.items()}, "database/bytecode.cvd": FULL["bytecode.cvd"][:-1],
                     "state/state.json": b'{"dbs": {}}'})
    seen = {}
    out = mr.run(fb.bucket(), update=_writer({"bytecode.cvd": FULL["bytecode.cvd"]}, seen=seen))
    assert "bytecode.cvd" not in seen and "state.json" not in seen["_state"]      # its state would call it up to date
    assert out["uploaded"] == ["bytecode.cvd"] and fb.objects["database/bytecode.cvd"] == FULL["bytecode.cvd"]


def test_V_A_HALF_WRITTEN_STATE_IS_NEITHER_SAVED_NOR_USED():
    fb = FakeBucket({**{f"database/{k}": v for k, v in FULL.items()}, "state/state.json": b'{"dbs": {"da'})
    seen = {}
    with pytest.raises(mr.MirrorError, match="what did arrive is published"):
        mr.run(fb.bucket(), update=_cut_short({"daily.cvd": _db(b"daily 27471")}, state='{"dbs": {"da'))
    assert fb.puts == ["database/daily.cvd"]
    mr.run(fb.bucket(), update=_writer({}, seen=seen))
    assert "state.json" not in seen["_state"] and json.loads(fb.objects["state/state.json"])["dbs"]


def test_W_A_RUN_PAST_ITS_TIME_PUBLISHES_NOTHING():
    fb = FakeBucket({f"database/{k}": v for k, v in FULL.items()})

    def update(home):
        _writer({"daily.cvd": _db(b"daily 27471")})(home)
        raise subprocess.TimeoutExpired(["cvd"], 1)
    with pytest.raises(mr.MirrorError, match="past its time"):
        mr.run(fb.bucket(), update=update)
    assert fb.puts == []
