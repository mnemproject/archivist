"""The container's entrypoint: signatures → clamd → the API. If either process stops, the container stops,
and Cloud Run starts a fresh one. Half a scanner never answers.

Signatures: `MNEMSCAN_DB_BUCKET` set → the tenant's mirror bucket (S3 keeps it fresh with cvdupdate), copied
into the database dir. Unset → one `freshclam` run (development only: ClamAV's CDN rate-limits many instances
pulling at once, which is why production reads a mirror).

FRESH WHILE RUNNING. clamd never re-reads its database on its own here (`SelfCheck 0`). Every `REFRESH_EVERY`
the supervisor copies the mirror again and, if anything changed, asks clamd to RELOAD. So an instance that
lives for days does not end up refusing every scan as stale. A failed refresh is logged, and the next one
tries again; the scan itself still refuses signatures older than three days.
"""
from __future__ import annotations

import os
import subprocess
import sys
import time

DB_DIR = "/var/lib/clamav"
CLAMD_CONF = "/etc/clamav/clamd.conf"
READY_TIMEOUT = 300
DB_FILES = (".cvd", ".cld", ".cud")


REFRESH_EVERY = 6 * 3600


def load_signatures() -> bool:
    """Copy the signature files in; True if any of them changed."""
    bucket = (os.environ.get("MNEMSCAN_DB_BUCKET") or "").strip()
    if not bucket:
        subprocess.run(["freshclam", "--foreground", "--stdout", f"--datadir={DB_DIR}",
                        "--log=/tmp/freshclam.log"], check=True)
        return True
    from google.cloud import storage
    got, changed = 0, False
    for blob in storage.Client().list_blobs(bucket, prefix="database/"):     # mnemscan.mirror writes there
        base = blob.name.rsplit("/", 1)[-1]
        if not base.endswith(DB_FILES):
            continue
        got += 1
        dest = os.path.join(DB_DIR, base)
        if os.path.exists(dest) and blob.size is not None and os.path.getsize(dest) == blob.size and \
                os.path.getmtime(dest) >= blob.updated.timestamp():
            continue
        tmp = dest + ".part"
        blob.download_to_filename(tmp)
        os.replace(tmp, dest)                 # clamd never sees half a file
        changed = True
    if not got:
        raise RuntimeError(f"no signature files in gs://{bucket}")
    return changed


def wait_ready(clamd_proc: subprocess.Popen) -> None:
    from .clamd import Clamd
    c, deadline = Clamd(timeout=5), time.monotonic() + READY_TIMEOUT
    while time.monotonic() < deadline:
        if clamd_proc.poll() is not None:
            sys.exit("mnemscan: clamd stopped while loading its signatures")
        if c.ping():
            return
        time.sleep(1)
    sys.exit("mnemscan: clamd did not answer in time")


def refresh(clamd_client) -> None:
    try:
        if load_signatures():
            clamd_client.reload()
    except Exception as e:  # noqa: BLE001 — the next refresh tries again; stale scans are refused meanwhile
        print(f"mnemscan: signature refresh failed ({type(e).__name__}: {e})", file=sys.stderr)


def main() -> None:
    try:
        load_signatures()
    except Exception as e:  # noqa: BLE001
        sys.exit(f"mnemscan: could not load signatures ({type(e).__name__}: {e})")
    clamd = subprocess.Popen(["clamd", "--foreground", f"--config-file={CLAMD_CONF}"])
    wait_ready(clamd)
    api = subprocess.Popen(["uvicorn", "--factory", "mnemscan.deploy:live_app", "--host", "0.0.0.0",
                            "--port", os.environ.get("PORT", "8080")])
    from .clamd import Clamd
    client, next_refresh = Clamd(timeout=60), time.monotonic() + REFRESH_EVERY
    while clamd.poll() is None and api.poll() is None:
        if time.monotonic() >= next_refresh:
            refresh(client)
            next_refresh = time.monotonic() + REFRESH_EVERY
        time.sleep(1)
    for p in (clamd, api):
        if p.poll() is None:
            p.terminate()
    sys.exit("mnemscan: a process stopped; the container stops with it")


if __name__ == "__main__":
    main()
