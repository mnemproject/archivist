"""The live scanner: the draft bucket over google-cloud-storage, ffprobe over the object's URL, clamd on
localhost (started by `mnemscan.boot`).

Env:
  MNEMSCAN_DRAFT_BUCKET   the tenant's draft bucket (the scanner's SA holds objectViewer on it, and nothing else)
  MNEMSCAN_CLAMD          host:port of clamd (default 127.0.0.1:3310)
  MNEMSCAN_FFPROBE        path to ffprobe (default `ffprobe`; empty turns the structural check off)
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from typing import Callable
from urllib.parse import quote

from .app import create_app
from .clamd import Clamd
from .scan import Source, SourceError, StructuralFinding

FFPROBE_TIMEOUT = 120
_URL_RE = re.compile(r"https?://\S*?(?=:\s|:$|\s|$)")


def gcs_source(bucket_name: str, *, client=None) -> Source:
    from google.cloud import storage
    bucket = (client or storage.Client()).bucket(bucket_name)

    def stat(name: str):
        blob = bucket.get_blob(name)
        return None if blob is None else (int(blob.size), int(blob.generation))

    def fetch(name: str, generation: int, start: int, end: int) -> bytes:
        if end <= start:
            return b""
        try:
            return bucket.blob(name, generation=generation).download_as_bytes(start=start, end=end - 1,
                                                                             checksum=None)
        except Exception as e:  # noqa: BLE001 — any read failure is "could not be scanned", never "clean"
            raise SourceError(f"the object could not be read ({type(e).__name__})") from None
    return Source(stat=stat, fetch=fetch)


def _token() -> str:
    import google.auth
    import google.auth.transport.requests
    creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/devstorage.read_only"])
    creds.refresh(google.auth.transport.requests.Request())
    return creds.token


def ffprobe_check(bucket_name: str, *, ffprobe: str = "ffprobe", token: Callable[[], str] = _token,
                  run=subprocess.run) -> Callable[[str], str]:
    """ffprobe reads the container over HTTPS with range requests (the moov atom of camera MP4s sits at the
    END, so a pipe would not do), pinned to the generation being scanned. An HTTP or auth failure is a scan
    ERROR (SourceError), never a finding; only a container ffprobe reached and could not parse is a
    `structural` finding. The token is short-lived and read-only; the URL is scrubbed from what is reported."""

    def check(name: str, generation: int) -> str:
        url = f"https://storage.googleapis.com/{bucket_name}/{quote(name, safe='/')}?generation={int(generation)}"
        # https only (no file:, no nested HLS/concat opens that would carry the header elsewhere)
        cmd = [ffprobe, "-v", "error", "-protocol_whitelist", "https,tls,tcp",
               "-headers", f"Authorization: Bearer {token()}\r\n",
               "-show_entries", "format=format_name", "-of", "json", url]
        try:
            p = run(cmd, capture_output=True, text=True, timeout=FFPROBE_TIMEOUT)
        except subprocess.TimeoutExpired:
            raise SourceError("the structural check timed out") from None
        err = (p.stderr or "").strip().splitlines()
        first = err[0] if err else ""
        if p.returncode != 0:
            if any(s in first for s in ("HTTP error", "Server returned", "Connection", "Failed to resolve")):
                raise SourceError("the structural check could not read the object")
            said = _URL_RE.sub("<object>", first)       # any URL, with or without its query
            raise StructuralFinding(f"ffprobe: {said[:160] or 'unreadable container'}")
        try:
            fmt = json.loads(p.stdout or "{}").get("format", {}).get("format_name", "")
        except ValueError:
            fmt = ""
        return f"ffprobe: ok ({fmt})" if fmt else "ffprobe: ok"
    return check


def live_app():
    bucket = os.environ["MNEMSCAN_DRAFT_BUCKET"].strip()
    host, _, port = (os.environ.get("MNEMSCAN_CLAMD") or "127.0.0.1:3310").rpartition(":")
    ffprobe = os.environ.get("MNEMSCAN_FFPROBE", "ffprobe").strip()
    return create_app(source=gcs_source(bucket), clamd=Clamd(host or "127.0.0.1", int(port)),
                      structural=ffprobe_check(bucket, ffprobe=ffprobe) if ffprobe else None)
