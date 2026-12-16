"""The scanner's HTTP surface: private, one caller (the tenant's drive), no keys.

    GET  /health          clamd answers, and how old its signatures are. 503 if clamd is down. The drive
                          calls this when an upload STARTS, so a cold instance loads its signatures while
                          the bytes are still arriving.
    POST /scan            {"object": "<draft object name>"[, "structural": false]} → the report (`scan.scan`).
                          `structural: false` skips the container check — for a SLICE of a file the drive
                          wrote out for a re-scan, which is no container on its own. A report with
                          `error` set is still a 200: it is an answer ("this could not be scanned"), and the
                          drive holds the upload on it. 404 = no such object, 400 = a name that is not one.
                          Any other status is a failure the drive treats as `error` (held), never as clean.

Who may call is Cloud Run's business (ingress internal, the drive's service account as the only invoker).
The bucket is fixed by the deployment, never named by the caller. The scanner reads that one bucket.
Nothing is logged about the object but its size and the outcome.
"""
from __future__ import annotations

import logging
import re
from typing import Callable, Optional

from .clamd import ClamdError
from .scan import MAX_DB_AGE, NoSuchObject, Source, scan, utcnow

log = logging.getLogger("mnemscan")

_NAME_RE = re.compile(r"^[A-Za-z0-9._\-/]{1,1024}$")


def valid_object_name(name) -> bool:
    if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
        return False
    parts = name.split("/")
    return not name.startswith("/") and all(p not in ("", ".", "..") for p in parts)


def create_app(*, source: Source, clamd, structural: Optional[Callable[[str], str]] = None,
               now: Callable = utcnow, **limits):
    from fastapi import FastAPI, HTTPException
    from fastapi.responses import JSONResponse

    app = FastAPI(title="mnemscan", docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/health")
    def health():
        if not clamd.ping():
            return JSONResponse({"ok": False, "detail": "clamd is not answering"}, status_code=503)
        try:
            info = clamd.version()
        except ClamdError as e:
            return JSONResponse({"ok": False, "detail": str(e)}, status_code=503)
        age = now() - info.db_time
        return {"ok": True, "engine": info.as_record(), "db_age_hours": int(age.total_seconds() // 3600),
                "stale": age > limits.get("max_db_age", MAX_DB_AGE)}

    @app.post("/scan")
    def scan_object(body: dict):
        name = (body or {}).get("object")
        if not valid_object_name(name):
            raise HTTPException(400, "object is a draft object name")
        want_structure = (body or {}).get("structural", True)
        if not isinstance(want_structure, bool):
            raise HTTPException(400, "structural is true or false")
        try:
            report = scan(name, source=source, clamd=clamd, now=now(),
                          structural=structural if want_structure else None, **limits)
        except NoSuchObject as e:
            raise HTTPException(404, str(e)) from None
        log.info("mnemscan: %d bytes, %s", report["size"],
                 "error" if report["error"] else f"{len(report['findings'])} finding(s)")
        return report

    return app
