"""LIVE (A8.4): the content copy between two real GCS-API servers — two fake-gcs-server processes on
127.0.0.1:24443 and :24444, each with its own folder — through the real storage clients `store_client`
makes (one per side, each with its own endpoint; STORAGE_EMULATOR_HOST is not set).

Runs only when ARANN_FAKE_GCS_BIN names a fake-gcs-server binary (`arann fetch` puts one in
$ARANN_HOME/_arann/tools/fake-gcs-server/<version>/).
"""
import json
import os
import subprocess
import time
import urllib.request
from pathlib import Path

import pytest

BIN = os.environ.get("ARANN_FAKE_GCS_BIN", "")
pytestmark = pytest.mark.skipif(not (BIN and Path(BIN).is_file()),
                                reason="set ARANN_FAKE_GCS_BIN to a fake-gcs-server binary to run the live copy")


def _serve(root: Path, port: int) -> subprocess.Popen:
    root.mkdir(parents=True)
    p = subprocess.Popen([BIN, "-scheme", "http", "-host", "127.0.0.1", "-port", str(port), "-backend", "filesystem",
                          "-filesystem-root", str(root), "-public-host", f"127.0.0.1:{port}",
                          "-external-url", f"http://127.0.0.1:{port}", "-log-level", "warn"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/storage/v1/b?project=arann-local", timeout=1)
            return p
        except Exception:  # noqa: BLE001
            time.sleep(0.3)
    p.kill()
    pytest.fail(f"fake-gcs-server did not answer on {port}")


def test_copy_and_check_between_two_servers(tmp_path, monkeypatch):
    monkeypatch.delenv("STORAGE_EMULATOR_HOST", raising=False)
    from content.cloud_store import CloudObjectStoreBackend
    from content.store import ContentStore
    from content.tree import LIST_YTYPE

    from arann import contentsync as cs
    procs = [_serve(tmp_path / "old", 24443), _serve(tmp_path / "new", 24444)]
    try:
        old = cs.store_client("http://127.0.0.1:24443", "old-content", emulator=True)
        new = cs.store_client("http://127.0.0.1:24444", "new-content", emulator=True)
        for c in (old, new):
            c._bucket.client.create_bucket(c._bucket.name)
        book = "11111111-1111-4111-8111-111111111111"
        st = ContentStore(CloudObjectStoreBackend(old, prefix=f"{book}/"))
        blob = st.put(b"sealed" * 1000)
        root = st.put(json.dumps({"ytype": LIST_YTYPE, "items": [{"kuri": blob}]}).encode())
        log = cs.CopyLog(tmp_path / "copied.log")
        rep = cs.sync_pass(old, new, log, say=lambda s: None)
        assert rep.copied == 2
        assert cs.check_books(new, [{"book_uuid": book, "root_kuri": root}]) == {book: 2}
        assert cs.sync_pass(old, new, log, say=lambda s: None).moved == 0
    finally:
        for p in procs:
            p.terminate()
            p.wait(timeout=10)
