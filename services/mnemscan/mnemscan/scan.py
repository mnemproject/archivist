"""What one scan reads, and what it reports.

THE PLAN. A file up to `whole_limit` (2 GiB less 1 MiB; libclamav's own limit is just under 2 GiB) is streamed
whole into clamd, and its SHA-256 is taken on the way. A larger file is read as two slices, its first and last
`slice_bytes` (256 MiB each), and reported `whole: false` with those slices. ClamAV cannot scan much past
2 GB of one file, and camera footage runs far past that. The drive takes the SHA-256 of a large file during
the seal, which reads every byte anyway. `partial` (the drive's verdict for `whole: false` with no findings)
means THIS and nothing else: the slice plan.

ONE GENERATION. The object's generation is taken once, at the start, and every read (and the structural
check) asks for exactly that generation. A draft replaced mid-scan reads short or fails, and the scan says
`error`. The report names the generation, so the drive seals only the bytes that were scanned.

A CLAMD LIMIT IS NOT "PARTIAL". When clamd stops reading inside a file (an archive with too many entries, too
deep, an inner member too large, the scan running too long) it says `Heuristics.Limits.Exceeded.*`. Whoever
sent the file controls that, so it is a HEURISTIC FINDING: the file is held as suspicious, never admitted.

THE STRUCTURAL CHECK. When the first bytes look like a media container (MP4/MOV, Matroska/WebM, RIFF,
MPEG-TS, MXF), `structural(name, generation)` runs: in production, ffprobe over the object's URL with range
reads. It returns a one-line outcome (`ffprobe: ok (mov,mp4,…)`), or raises `StructuralFinding` (a
`structural` finding). Anything else it raises (a timeout, an HTTP or auth failure) makes the scan an `error`.

THE REPORT, never a verdict. The scanner says what it read and what it found:

    {"engine": {...}, "size": n, "generation": g, "coverage": {...}, "findings": [...], "sha256": hex|None,
     "error": None}

`content.threat_scan.classify` (the drive's side) turns that into the verdict. `error` is set, and findings
are left empty, whenever the scan could not stand. The drive holds the upload on an error. The one case that is
not a report is an object that does not exist (`NoSuchObject` → 404).
"""
from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterator, Optional

from .clamd import ClamdError, kind_of

log = logging.getLogger("mnemscan")

GIB = 1024 ** 3
MIB = 1024 ** 2
WHOLE_LIMIT = 2 * GIB - MIB
SLICE_BYTES = 256 * MIB
READ_BLOCK = 16 * MIB
MAX_DB_AGE = timedelta(days=3)

#: The clamd alerts this deployment turns on (clamd.conf), recorded with every scan, so a record says what
#: kind of check it was. Only options that exist go here.
HEURISTICS = ("macros", "encrypted", "broken-executables", "exceeds-max")


class StructuralFinding(Exception):
    """The structural check read the container and it is not what it claims (truncated, malformed)."""


class SourceError(RuntimeError):
    """The object could not be read (the read failed, came back short, or the generation is gone)."""


class NoSuchObject(SourceError):
    """There is no object by that name."""


@dataclass
class Source:
    """How the scanner reads one object. `stat(name)` → (size, generation), or None when it is not there.
    `fetch(name, generation, start, end)` → exactly the bytes of [start, end) of THAT generation."""
    stat: Callable[[str], Optional[tuple]]
    fetch: Callable[[str, int, int, int], bytes]


def looks_like_media(head: bytes) -> bool:
    if len(head) >= 12 and head[4:8] == b"ftyp":                       # MP4 / MOV / 3GP / HEIF-in-ISO
        return True
    if head[:4] == b"\x1a\x45\xdf\xa3":                                # Matroska / WebM
        return True
    if head[:4] == b"RIFF" and head[8:12] in (b"AVI ", b"WAVE"):       # AVI / WAV
        return True
    if head[:4] == b"\x06\x0e\x2b\x34":                                # MXF (pro cameras)
        return True
    if len(head) > 376 and head[0] == 0x47 and head[188] == 0x47 and head[376] == 0x47:   # MPEG-TS
        return True
    return False


def plan(size: int, *, whole_limit: int = WHOLE_LIMIT, slice_bytes: int = SLICE_BYTES) -> list:
    """The [start, end) ranges a scan reads: the whole file, or its head and tail."""
    if size <= whole_limit:
        return [[0, size]]
    return [[0, slice_bytes], [size - slice_bytes, size]]


def scan(name: str, *, source: Source, clamd, now: datetime,
         structural: Optional[Callable[[str, int], str]] = None, whole_limit: int = WHOLE_LIMIT,
         slice_bytes: int = SLICE_BYTES, block: int = READ_BLOCK, max_db_age: timedelta = MAX_DB_AGE) -> dict:
    out: dict = {"engine": None, "size": 0, "generation": None,
                 "coverage": {"whole": False, "scanned_bytes": 0}, "findings": [], "sha256": None, "error": None}

    def failed(why: str) -> dict:
        out["findings"], out["sha256"] = [], None
        out["coverage"] = {"whole": False, "scanned_bytes": min(out["coverage"]["scanned_bytes"], out["size"])}
        out["error"] = why
        return out

    try:
        st = source.stat(name)
    except NoSuchObject:
        raise
    except Exception as e:  # noqa: BLE001 — cannot stat is "could not be scanned", never a 500
        return failed(f"the object could not be read ({type(e).__name__})")
    if st is None:
        raise NoSuchObject("no such object")
    size, generation = int(st[0]), int(st[1])
    out["size"], out["generation"] = size, generation

    try:
        info = clamd.version()
    except ClamdError as e:
        return failed(str(e))
    out["engine"] = info.as_record(HEURISTICS)
    age = now - info.db_time
    if age > max_db_age:
        return failed(f"the signatures are {age.days} days old (the limit is {max_db_age.days})")

    ranges = plan(size, whole_limit=whole_limit, slice_bytes=slice_bytes)
    digest = hashlib.sha256() if len(ranges) == 1 else None
    findings, seen, head = [], set(), b""

    def blocks(start: int, end: int) -> Iterator[bytes]:
        nonlocal head
        pos = start
        while pos < end:
            want = min(block, end - pos)
            got = source.fetch(name, generation, pos, pos + want)
            if len(got) != want:
                raise SourceError("the object read back short: it changed while being scanned")
            if pos == 0:
                head = got[:4096]
            if digest is not None:
                digest.update(got)
            out["coverage"]["scanned_bytes"] += want
            yield got
            pos += want

    try:
        for start, end in ranges:
            for m in clamd.instream(blocks(start, end)):
                if m not in seen:
                    seen.add(m)
                    findings.append({"name": m, "kind": kind_of(m)})
        if structural is not None and looks_like_media(head):
            try:
                out["coverage"]["structural"] = structural(name, generation)
            except StructuralFinding as e:
                findings.append({"name": str(e)[:200] or "structural: unreadable container", "kind": "structural"})
    except (ClamdError, SourceError) as e:
        return failed(str(e))
    except Exception as e:  # noqa: BLE001 — anything unexpected is "could not be scanned", never "clean"
        log.exception("mnemscan: scan failed")
        return failed(f"the scan failed ({type(e).__name__})")

    whole = len(ranges) == 1
    out["coverage"]["whole"] = whole
    if not whole:
        out["coverage"]["slices"] = ranges
    out["findings"] = findings
    out["sha256"] = digest.hexdigest() if digest is not None else None
    return out


def utcnow() -> datetime:
    return datetime.now(timezone.utc)
