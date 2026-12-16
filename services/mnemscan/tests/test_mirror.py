"""The signature mirror (mnemdrive security S3): restore, update, check, publish — and a bad run publishes nothing."""
from __future__ import annotations

import json
import os
import shutil
import subprocess

import pytest

from mnemscan import mirror as mr

HDR = b"ClamAV-VDB:26 Nov 2026 04-00 +0000:27470:...".ljust(512, b" ")


def _db(body: bytes) -> bytes:
    return HDR + body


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
    assert {"state.json", "config.json"} <= set(seen["_state"]) and "unrelated.txt" not in seen["_state"]
    assert out["uploaded"] == ["daily.cvd"]
    assert fb.objects["database/daily.cvd"] == _db(b"daily 27471")
    assert fb.puts == ["database/daily.cvd", "state/config.json", "state/state.json"]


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
def test_E_A_FAILED_UPDATE_PUBLISHES_NOTHING(exc):
    fb = FakeBucket()

    def update(home):
        raise exc
    with pytest.raises(mr.MirrorError):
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
