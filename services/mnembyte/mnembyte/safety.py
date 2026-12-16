"""The drive's side of the threat scan (mnemdrive security S4; docs/mnemdrive-security-scan-plan.md).

The drive asks the tenant's scanner (`services/mnemscan`) about a draft BEFORE it seals it, and turns the
scanner's report into a verdict with `content.threat_scan.classify`. The policy lives in one place, not in the
scanner. Then:

    clean, partial      → sealed as before, with a `threat_scan` record in the SAME commit as the file
    suspicious, infected → HELD: the draft moves to `held/<object>` in the draft bucket, a held `threat_scan`
                          record is filed (no kuri: nothing entered the book), and the sender is told only
                          that it was held
    error               → nothing is sealed or filed; the upload stays resumable ("press Resume saving")

FAIL CLOSED. A scanner that cannot be reached, times out, answers anything but a 200 report (a 404 means the
draft is gone, which the caller already handles), or reports a generation other than the one the drive saw:
each of these is `error`, never clean.

Without a scanner (`MNEMBYTE_SCAN_URL` unset) the drive does exactly what it did before.
"""
from __future__ import annotations

import json
import logging
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Optional

from content import threat_scan as ts

log = logging.getLogger("mnembyte.safety")

HELD_PREFIX = "held/"
SCAN_TIMEOUT = 900.0
WARM_TIMEOUT = 120.0


class ScanUnavailable(RuntimeError):
    """The scan could not be had: say `error`, keep the draft, let the sender resume."""


@dataclass(frozen=True)
class Judgement:
    verdict: str
    report: dict
    detail: Optional[str] = None

    @property
    def admits(self) -> bool:
        return ts.admits(self.verdict)


NOT_SCANNED = "the safety check could not run"
CHANGED = "the file changed while it was being checked"
UNREADABLE = "the safety check answered something the drive does not read"
MAX_DB_AGE = 3 * 86400


def judge(report: dict, *, generation: Optional[int], size: int, now: int) -> Judgement:
    """The scanner's report → a verdict. A report that is malformed, about another generation or size, from
    signatures older than three days, or that would not make a valid record, is ERROR, judged BEFORE any
    byte is sealed. The uploader only ever reads `detail`, a fixed phrase; the scanner's own words are
    logged, never shown (they can name the engine)."""
    try:
        if not isinstance(report, dict):
            raise ValueError("not a report")
        if report.get("error"):
            log.warning("mnembyte: the scanner could not scan: %s", str(report["error"])[:300])
            return Judgement(ts.ERROR, report, NOT_SCANNED)
        cov = report["coverage"]                     # the shape first: garbage is garbage, not "a changed file"
        verdict = ts.classify(report["findings"], whole=bool(cov["whole"]))
        if not isinstance(report.get("engine"), dict) or not isinstance(cov.get("whole"), bool):
            raise ValueError("no engine, or no coverage")
        if (generation is not None and report.get("generation") != generation) or report.get("size") != size:
            return Judgement(ts.ERROR, report, CHANGED)
        db_time = datetime.strptime(report["engine"]["db_time"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        if now - db_time.timestamp() > MAX_DB_AGE:
            log.warning("mnembyte: the scanner's signatures are from %s", report["engine"]["db_time"])
            return Judgement(ts.ERROR, report, NOT_SCANNED)
        j = Judgement(verdict, report)
        # a dry run of the record this would file: a report that cannot make one never reaches a seal
        build_record(judgement=j, book_uuid="dry-run", dest="/dry/run.yobj", size=size, now=now,
                     kuri="blake3:dryrun00" if j.admits else None,
                     sha256=("0" * 64) if j.admits else None,
                     held_object=None if j.admits else "held/dry-run")
        return j
    except (KeyError, TypeError, ValueError, ts.ScanError) as e:
        log.warning("mnembyte: unreadable scan report (%s: %s)", type(e).__name__, e)
        return Judgement(ts.ERROR, report if isinstance(report, dict) else {}, UNREADABLE)


def held_name(obj: str) -> str:
    return HELD_PREFIX + obj


def file_path(dest: str) -> str:
    """The file's path as a scan record names it: the record path without its `.yobj`."""
    return dest[:-5] if dest.endswith(".yobj") else dest


class HttpScanner:
    """The tenant's scanner over HTTP. `token(audience)` gives an ID token for Cloud Run's IAM (the drive's
    service account is the scanner's only invoker); None sends no Authorization (tests, a local scanner)."""

    def __init__(self, url: str, *, token: Optional[Callable[[str], str]] = None,
                 opener: Callable = urllib.request.urlopen, timeout: float = SCAN_TIMEOUT):
        self.url = url.rstrip("/")
        self.token, self.opener, self.timeout = token, opener, float(timeout)

    def _headers(self) -> dict:
        h = {"Content-Type": "application/json"}
        if self.token is not None:
            h["Authorization"] = f"Bearer {self.token(self.url)}"
        return h

    def scan(self, obj: str, *, structural: bool = True) -> dict:
        body = {"object": obj} if structural else {"object": obj, "structural": False}
        req = urllib.request.Request(f"{self.url}/scan", data=json.dumps(body).encode("utf-8"),
                                     headers=self._headers(), method="POST")
        try:
            with self.opener(req, timeout=self.timeout) as resp:
                if resp.status != 200:
                    raise ScanUnavailable(f"the scanner answered {resp.status}")
                return json.loads(resp.read().decode("utf-8"))
        except ScanUnavailable:
            raise
        except urllib.error.HTTPError as e:
            raise ScanUnavailable(f"the scanner answered {e.code}") from None
        except Exception as e:  # noqa: BLE001 — unreachable, timed out, unreadable: all are "not scanned"
            raise ScanUnavailable(f"the scanner could not be reached ({type(e).__name__})") from None

    def warm(self) -> None:
        """Wake a cold scanner while the bytes are still arriving (it loads its signatures in 30–60 s).
        Fire and forget: nothing waits on it, and a failure costs only the wait it would have saved."""
        def ping() -> None:
            try:
                req = urllib.request.Request(f"{self.url}/health", headers=self._headers())
                with self.opener(req, timeout=WARM_TIMEOUT):
                    pass
            except Exception:  # noqa: BLE001
                log.info("mnembyte: the scanner warm-up did not answer", exc_info=True)
        threading.Thread(target=ping, daemon=True, name="mnembyte-scan-warm").start()


def cloud_run_token(audience: str) -> str:  # pragma: no cover — live wiring
    import google.auth.transport.requests
    from google.oauth2 import id_token
    return id_token.fetch_id_token(google.auth.transport.requests.Request(), audience)


def build_record(*, judgement: Judgement, book_uuid: str, dest: str, size: int, now: int,
                 kuri: Optional[str] = None, sha256: Optional[str] = None,
                 allowed: Optional[list] = None, held_object: Optional[str] = None) -> dict:
    """The `threat_scan` record for one judged upload (admitted: with kuri + the sealed sha256; held: neither
    required)."""
    r = judgement.report
    return ts.build_threat_scan(
        book_uuid=book_uuid, path=file_path(dest), sha256=sha256 or r.get("sha256"), size=int(size),
        engine=r["engine"], coverage=r["coverage"], verdict=judgement.verdict, findings=r.get("findings") or [],
        trigger=ts.UPLOAD, now=now, kuri=kuri,
        allowed_category=",".join(allowed) if allowed else None, held_object=held_object)


_HELD_VIEW = ("path", "size", "verdict", "findings", "coverage", "disposition", "scanned_at", "held_object",
              "allowed_category", "decided_by", "decided_at", "kuri", "sha256")


def held_view(record: dict, *, job: Optional[dict] = None) -> dict:
    """What a WRITER of the book sees of a held (or just decided) file: the record's own fields (they may read the
    record anyway), the engine's database version, and a release under way. Never shown to an uploader."""
    out = {k: record[k] for k in _HELD_VIEW if k in record}
    eng = record.get("engine") or {}
    out["engine"] = {k: eng[k] for k in ("name", "version", "db_version", "db_time") if k in eng}
    if job and job.get("state") in ("ingesting", "failed"):
        out["release"] = {k: job[k] for k in ("state", "phase", "sealed", "detail") if k in job}
    return out
