"""The signature MIRROR: a Cloud Run job (same image as the scanner) that keeps ClamAV's databases in a bucket
in the tenant's own project. Scanners load from that bucket at start and every 6 h (`mnemscan.boot`), so
ClamAV's CDN sees one tenant job every few hours, not every scanner instance. ClamAV rate-limits many pullers,
and recommends cvdupdate for exactly this.

ONE RUN, run by Cloud Scheduler every 4 h:

  1. RESTORE: the bucket's `database/*` and `state/*` → a scratch cvdupdate home. cvdupdate then sees what it
     already has and fetches only what is newer: daily updates arrive as small diffs, not the whole database.
  2. UPDATE: `cvd update`, with HOME pointed at the scratch home.
  3. CHECK: main, daily and bytecode are each present as .cvd or .cld, non-empty, and carry a ClamAV-VDB
     header. A run that leaves the set short or malformed uploads NOTHING and fails. Yesterday's good
     mirror stays, and the scanner refuses signatures more than three days old anyway. (clamd verifies each
     database's own digital signature when it loads it. This check only stops a broken run from replacing
     a good mirror.)
  4. PUBLISH: changed database files first, then cvdupdate's state. A run cut short between the two leaves
     state that is OLDER than the files, so the next run fetches again. It never skips an update.

Env: MNEMSCAN_DB_BUCKET (the mirror bucket; the job's SA holds objectAdmin on it, and nothing else).
"""
from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from typing import Callable

DB_PREFIX = "database/"
STATE_PREFIX = "state/"
PUBLISHED = (".cvd", ".cld")
REQUIRED = ("main", "daily", "bytecode")
STATE_FILES = ("config.json", "state.json")
VDB_HEADER = b"ClamAV-VDB:"
UPDATE_TIMEOUT = 1800


class MirrorError(RuntimeError):
    pass


@dataclass
class Bucket:
    """The mirror bucket. `names(prefix)` lists object names; `get(name, path)` and `put(path, name)` copy."""
    names: Callable[[str], list]
    get: Callable[[str, str], None]
    put: Callable[[str, str], None]


def gcs_bucket(name: str, *, client=None) -> Bucket:
    from google.cloud import storage
    b = (client or storage.Client()).bucket(name)
    return Bucket(names=lambda prefix: [x.name for x in b.list_blobs(prefix=prefix)],
                  get=lambda obj, path: b.blob(obj).download_to_filename(path),
                  put=lambda path, obj: b.blob(obj).upload_from_filename(path))


def cvd_update(home: str) -> None:
    env = dict(os.environ, HOME=home)
    subprocess.run(["cvd", "update"], env=env, check=True, timeout=UPDATE_TIMEOUT)


def _md5(path: str) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _base(name: str) -> str:
    return name.rsplit("/", 1)[-1]


def check_database(db: str) -> list:
    """The files to publish, in order (sorted), or MirrorError if the set is short or malformed."""
    files = sorted(f for f in os.listdir(db) if f.endswith(PUBLISHED))
    for stem in REQUIRED:
        if not any(f.rsplit(".", 1)[0] == stem for f in files):
            raise MirrorError(f"the update left no {stem}.cvd / {stem}.cld")
    for f in files:
        path = os.path.join(db, f)
        if os.path.getsize(path) <= len(VDB_HEADER):
            raise MirrorError(f"{f} is empty")
        with open(path, "rb") as fh:
            if not fh.read(len(VDB_HEADER)) == VDB_HEADER:
                raise MirrorError(f"{f} is not a ClamAV database")
    return files


def run(bucket: Bucket, *, update: Callable[[str], None] = cvd_update, scratch: str = None) -> dict:
    with tempfile.TemporaryDirectory(dir=scratch) as home:
        root = os.path.join(home, ".cvdupdate")
        db = os.path.join(root, "database")
        os.makedirs(db)
        for name in bucket.names(DB_PREFIX):
            base = _base(name)
            if base and base.endswith(PUBLISHED):
                bucket.get(name, os.path.join(db, base))
        for name in bucket.names(STATE_PREFIX):
            if _base(name) in STATE_FILES:
                bucket.get(name, os.path.join(root, _base(name)))
        before = {f: _md5(os.path.join(db, f)) for f in os.listdir(db)}

        try:
            update(home)
        except subprocess.CalledProcessError as e:
            raise MirrorError(f"cvd update failed (exit {e.returncode})") from None
        except subprocess.TimeoutExpired:
            raise MirrorError("cvd update ran past its time") from None

        files = check_database(db)
        uploaded = []
        for f in files:
            if before.get(f) != _md5(os.path.join(db, f)):
                bucket.put(os.path.join(db, f), DB_PREFIX + f)
                uploaded.append(f)
        for s in STATE_FILES:                              # after the files: stale state only means refetching
            path = os.path.join(root, s)
            if os.path.exists(path):
                bucket.put(path, STATE_PREFIX + s)
        return {"published": files, "uploaded": uploaded}


def main() -> None:
    bucket = (os.environ.get("MNEMSCAN_DB_BUCKET") or "").strip()
    if not bucket:
        sys.exit("mnemscan mirror: MNEMSCAN_DB_BUCKET is not set")
    try:
        out = run(gcs_bucket(bucket))
    except MirrorError as e:
        sys.exit(f"mnemscan mirror: {e} (the mirror is unchanged)")
    print(f"mnemscan mirror: {len(out['published'])} database file(s), uploaded {out['uploaded'] or 'none'}")


if __name__ == "__main__":
    main()
