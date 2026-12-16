"""The THREAT SCAN — what a scanner found in one file that came into a book (mnemdrive security, S1).

docs/mnemdrive-security-scan-plan.md is the plan of record. This module is its pure half: the book-local
`threat_scan` type, the one place a verdict is derived from findings, the verdict → disposition policy, and
the custodian's two decisions on a held file (release, discard). No I/O, no clock of its own — the scanner
(`services/mnemscan`, S2) produces findings, and the drive (S4) files the record.

ONE RECORD PER FILE, AT A FIXED PATH. A file at `/a/b.mp4` has its scan at `/.scans/a/b.mp4.yobj`, beside
the drive's `/.links/`. Its uuid is derived from (book, file path), so a re-scan is a new VERSION of the same
record and the book's own history keeps every earlier verdict. There is no `supersedes` field to keep in step.

THE VERDICT IS DERIVED, NEVER CHOSEN. `classify(findings, whole=…)` is the rule, and `build_threat_scan`
refuses a verdict that disagrees with it:

    any `signature` finding               → infected
    else any `heuristic`/`structural`     → suspicious     (macros, PDF JavaScript, encrypted archive, …)
    else the whole file was read          → clean
    else                                  → partial        (over the scanner's size limit: slices only)
    the scan could not run                → error          (stated by the caller; findings may be empty)

A scanner's "the limits were exceeded" alert is NOT a finding: it means `whole=False` (→ partial), and S2
maps it so.

THE DISPOSITION FOLLOWS FROM THE VERDICT. clean and partial → `admitted` (the file is in the book, and this
record is staged in the SAME commit). suspicious, infected and error → `held` (nothing enters the book, and
the draft waits in quarantine). A held file then becomes `released` (the custodian let it in: the record now
names the kuri and who decided) or `discarded`. Those two are the only moves, and only out of `held`.

WHAT THE UPLOADER MAY LEARN is `uploader_message`: held or not. Never the signature's name, never the
engine. The custodian reads the record.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Iterable, Optional
from uuid import UUID, uuid5

from .schema import validate_yobj_strict, ytype_name

THREAT_SCAN_YTYPE = "/ytypes/threat_scan/"
SCANS_FOLDER = ".scans"

CLEAN, PARTIAL, SUSPICIOUS, INFECTED, ERROR = "clean", "partial", "suspicious", "infected", "error"
VERDICTS = (CLEAN, PARTIAL, SUSPICIOUS, INFECTED, ERROR)

ADMITTED, HELD, RELEASED, DISCARDED = "admitted", "held", "released", "discarded"
#: a file ALREADY in the book that a later scan (re-scan, or a scan someone asked for) found something in. It stays
#: where it is — nothing is removed automatically; the custodian decides (the operator, 2026-11-27)
FLAGGED = "flagged"
DISPOSITIONS = (ADMITTED, HELD, RELEASED, DISCARDED, FLAGGED)

SIGNATURE, HEURISTIC, STRUCTURAL = "signature", "heuristic", "structural"
FINDING_KINDS = (SIGNATURE, HEURISTIC, STRUCTURAL)

UPLOAD, RESCAN, MANUAL = "upload", "rescan", "manual"
TRIGGERS = (UPLOAD, RESCAN, MANUAL)

#: The policy, in one table: what each verdict does to the file.
DISPOSITION_OF = {CLEAN: ADMITTED, PARTIAL: ADMITTED, SUSPICIOUS: HELD, INFECTED: HELD, ERROR: HELD}

HELD_MESSAGE = "This file was held for a safety check; the archive's keeper has been told."

MAX_FINDINGS = 50
_NAME_MAX = 200
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_KURI_RE = re.compile(r"^[A-Za-z0-9:/._-]{8,200}$")
_ADDRESS_RE = re.compile(r"^[A-Za-z0-9]{2,128}$")          # an ss58 address is base58: letters and digits only
_SCAN_UUID_NAMESPACE = UUID("6c1d7f2e-93a4-4b8e-a5d0-2f7e9b1c4a63")


class ScanError(ValueError):
    """A scan record that cannot be built, or a move a record does not allow."""


# ---- the book-local type --------------------------------------------------------------------------------

def _s(desc: str) -> dict:
    return {"type": "string", "description": desc}


def _int(desc: str) -> dict:
    return {"type": "integer", "minimum": 0, "description": desc}


# $version history:
#   1.0.0  S1: the record (engine, coverage, verdict, findings, disposition).
#   1.1.0  S4: optional `held_object`, the quarantined draft of a held file. MINOR and additive, and it MUST
#          be a bump: the drive re-stages a book's /.ytypes/threat_scan.ytype only when $version differs, and
#          a book still holding 1.0.0 (no `held_object`) would refuse every new held record.
#   1.2.0  S6a: `disposition` gained `flagged` (a real, enforced `enum`, built from DISPOSITIONS). It went in at 1.1.0
#          with no bump, so a book that had staged 1.1.0 before then refuses every `flagged` record; the bump makes
#          `ensure_types` re-stage the definition. MINOR: a wider vocabulary, nothing removed.
THREAT_SCAN_LOCAL_TYPE: dict = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json",
    "$version": "1.2.0",
    "$role": "type-definition",
    "name": "threat_scan",
    "label": "Threat scan",
    "description": ("What a scanner found in one file of this book: the engine and its signature database, how "
                    "much of the file it read, the verdict derived from its findings, and what was done with the "
                    "file (admitted, held, released by the custodian, discarded). One record per file at "
                    "/.scans/<file path>.yobj; a re-scan is a new version of it. Book-local for now; a YIP "
                    "once a few tenants have used it."),
    "kind": "concrete",
    "final": False,
    "singleton": False,
    "inherits_from": ["/ytypes/base/"],
    "definition": {"predicateGroups": {}},
    "schema": {
        "type": "object",
        "properties": {
            "book_uuid": _s("the book the file is in (or was sent to, while held)"),
            "path": _s("the file's path in the book"),
            "kuri": _s("the file's kuri — absent while the file is held or after it was discarded"),
            "sha256": _s("hex SHA-256 of the whole file — always on a file in the book; a held file too large to "
                         "scan whole may have none (nothing read it whole)"),
            "size": _int("the file's size in bytes"),
            "engine": {
                "type": "object",
                "properties": {
                    "name": _s("the engine, e.g. clamav"),
                    "version": _s("the engine's version"),
                    "db_version": _s("the signature database's version"),
                    "db_time": _s("ISO 8601 — when that database was built"),
                    "heuristics": {"type": "array", "items": {"type": "string"},
                                   "description": "the alerts that were on (macros, pdf-js, encrypted, …)"},
                },
                "required": ["name", "version", "db_version", "db_time"],
                "additionalProperties": False,
            },
            "coverage": {
                "type": "object",
                "properties": {
                    "whole": {"type": "boolean", "description": "every byte of the file was scanned"},
                    "scanned_bytes": _int("bytes the engine read"),
                    "slices": {"type": "array",
                               "items": {"type": "array", "items": {"type": "integer", "minimum": 0},
                                         "minItems": 2, "maxItems": 2},
                               "description": "the [start, end) byte ranges read, when not whole"},
                    "structural": _s("the structural check's outcome, e.g. 'ffprobe: ok'"),
                },
                "required": ["whole", "scanned_bytes"],
                "additionalProperties": False,
            },
            "verdict": {"type": "string", "enum": list(VERDICTS)},
            "findings": {
                "type": "array",
                "items": {"type": "object",
                          "properties": {"name": _s("the signature or alert name"),
                                         "kind": {"type": "string", "enum": list(FINDING_KINDS)}},
                          "required": ["name", "kind"], "additionalProperties": False},
            },
            "trigger": {"type": "string", "enum": list(TRIGGERS)},
            "disposition": {"type": "string", "enum": list(DISPOSITIONS)},
            "allowed_category": _s("the file-type category the upload link allowed, when one did"),
            "detail": _s("for an error verdict: what stopped the scan, in a line"),
            "held_object": _s("while held: the draft-bucket object that keeps the quarantined bytes"),
            "scanned_at": _s("ISO 8601"),
            "decided_by": _s("the chain address of the custodian who released or discarded a held file"),
            "decided_at": _s("ISO 8601"),
        },
        "required": ["book_uuid", "path", "size", "engine", "coverage", "verdict", "findings",
                     "trigger", "disposition", "scanned_at"],
    },
}

LOCAL_TYPES: tuple = (THREAT_SCAN_LOCAL_TYPE,)


def resolver(fallback=None):
    """Local-first type loading for `validate_yobj(load=…)`: this module's own docs, then `fallback`."""
    from .schema import _load as _load_global
    own = {d["name"]: d for d in LOCAL_TYPES}

    def load(name: str) -> dict:
        doc = own.get(ytype_name(name))
        if doc is not None:
            return doc
        return fallback(name) if fallback is not None else _load_global(ytype_name(name))
    return load


# ---- paths ----------------------------------------------------------------------------------------------

def _file_path(path: str) -> str:
    p = str(path or "")
    parts = [s for s in p.split("/") if s]
    if not p.startswith("/") or not parts or any(s in (".", "..") for s in parts) or \
            any(ord(c) < 32 for c in p):
        raise ScanError("a scanned file's path is absolute, with no empty, '.' or '..' segments")
    if parts[0] == SCANS_FOLDER:
        raise ScanError("a scan record is not itself scanned")
    if p.endswith("/"):
        raise ScanError("a scan is of a file, not a folder")
    return "/" + "/".join(parts)


def scan_path(path: str) -> str:
    """Where the scan of the file at `path` lives: `/a/b.mp4` → `/.scans/a/b.mp4.yobj`."""
    return f"/{SCANS_FOLDER}{_file_path(path)}.yobj"


# ---- the rule -------------------------------------------------------------------------------------------

def _findings(findings: Iterable[dict]) -> list:
    out = []
    for f in findings or ():
        if not isinstance(f, dict) or set(f) != {"name", "kind"}:
            raise ScanError("a finding is {name, kind}")
        name, kind = f["name"], f["kind"]
        if kind not in FINDING_KINDS:
            raise ScanError(f"a finding's kind is one of {FINDING_KINDS}, not {kind!r}")
        if not isinstance(name, str) or not name.strip() or len(name) > _NAME_MAX or \
                any(ord(c) < 32 for c in name):
            raise ScanError("a finding's name is one line of text")
        out.append({"name": name.strip(), "kind": kind})
    if len(out) > MAX_FINDINGS:
        raise ScanError(f"at most {MAX_FINDINGS} findings")
    return out


def classify(findings: Iterable[dict], *, whole: bool) -> str:
    """THE rule: the verdict a scan's findings and coverage come to (never `error`, which the caller states
    when the scan could not run)."""
    kinds = {f["kind"] for f in _findings(findings)}
    if SIGNATURE in kinds:
        return INFECTED
    if kinds & {HEURISTIC, STRUCTURAL}:
        return SUSPICIOUS
    return CLEAN if whole else PARTIAL


def disposition_for(verdict: str) -> str:
    if verdict not in DISPOSITION_OF:
        raise ScanError(f"a verdict is one of {VERDICTS}, not {verdict!r}")
    return DISPOSITION_OF[verdict]


def admits(verdict: str) -> bool:
    """True iff a file with this verdict may be sealed into the book without a custodian's release."""
    return disposition_for(verdict) == ADMITTED


# ---- the record -----------------------------------------------------------------------------------------

def _iso(unix: int) -> str:
    return datetime.fromtimestamp(int(unix), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _check_iso(value: str, field: str) -> str:
    try:
        datetime.strptime(str(value), "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        raise ScanError(f"{field} is ISO 8601 UTC (YYYY-MM-DDTHH:MM:SSZ)") from None
    return str(value)


def _kuri(kuri) -> str:
    if not isinstance(kuri, str) or not _KURI_RE.match(kuri):
        raise ScanError("a kuri is a short id of letters, digits and :/._-")
    return kuri


def _engine(engine: dict) -> dict:
    if not isinstance(engine, dict):
        raise ScanError("engine is {name, version, db_version, db_time[, heuristics]}")
    allowed = {"name", "version", "db_version", "db_time", "heuristics"}
    if set(engine) - allowed or not {"name", "version", "db_version", "db_time"} <= set(engine):
        raise ScanError("engine is {name, version, db_version, db_time[, heuristics]}")
    out = {}
    for k in ("name", "version", "db_version"):
        v = engine[k]
        if not isinstance(v, str) or not v.strip() or len(v) > _NAME_MAX:
            raise ScanError(f"engine.{k} is a short string")
        out[k] = v.strip()
    out["db_time"] = _check_iso(engine["db_time"], "engine.db_time")
    if "heuristics" in engine:
        h = engine["heuristics"]
        if not isinstance(h, list) or not all(isinstance(x, str) and x and len(x) <= _NAME_MAX for x in h):
            raise ScanError("engine.heuristics is a list of names")
        out["heuristics"] = list(h)
    return out


def _coverage(coverage: dict, size: int) -> dict:
    if not isinstance(coverage, dict) or set(coverage) - {"whole", "scanned_bytes", "slices", "structural"} \
            or not {"whole", "scanned_bytes"} <= set(coverage):
        raise ScanError("coverage is {whole, scanned_bytes[, slices, structural]}")
    whole, read = coverage["whole"], coverage["scanned_bytes"]
    if not isinstance(whole, bool):
        raise ScanError("coverage.whole is true or false")
    if isinstance(read, bool) or not isinstance(read, int) or not 0 <= read <= size:
        raise ScanError("coverage.scanned_bytes is between 0 and the file's size")
    if whole and read != size:
        raise ScanError("a whole scan read every byte of the file")
    out: dict = {"whole": whole, "scanned_bytes": read}
    if "slices" in coverage:
        if whole:
            raise ScanError("a whole scan has no slices")
        slices, total, last = coverage["slices"], 0, 0
        if not isinstance(slices, list) or not slices:
            raise ScanError("coverage.slices is a non-empty list of [start, end)")
        for s in slices:
            if not (isinstance(s, (list, tuple)) and len(s) == 2 and
                    all(isinstance(x, int) and not isinstance(x, bool) for x in s)):
                raise ScanError("a slice is [start, end)")
            start, end = s
            if not last <= start < end <= size:
                raise ScanError("slices are in order, do not overlap, and lie inside the file")
            total, last = total + (end - start), end
        if total != read:
            raise ScanError("the slices add up to scanned_bytes")
        out["slices"] = [[int(a), int(b)] for a, b in slices]
    if "structural" in coverage:
        st = coverage["structural"]
        if not isinstance(st, str) or not st.strip() or len(st) > _NAME_MAX:
            raise ScanError("coverage.structural is one line")
        out["structural"] = st.strip()
    return out


def build_threat_scan(*, book_uuid: str, path: str, sha256: Optional[str], size: int, engine: dict, coverage: dict,
                      verdict: str, findings: Iterable[dict] = (), trigger: str = UPLOAD, now: int,
                      kuri: Optional[str] = None, allowed_category: Optional[str] = None,
                      detail: Optional[str] = None, held_object: Optional[str] = None,
                      in_book: bool = False) -> dict:
    """A validated `threat_scan` record. The verdict must be the one `classify` derives (or `error`); the
    disposition follows from it. An admitted file names its kuri (the record is staged in the same commit
    as the file); a held one does not (nothing entered the book).

    `in_book=True` is a LATER scan of a file already in the book (trigger rescan or manual): clean or partial
    keeps it `admitted`, a finding makes it `flagged` — never held, never moved. It names its kuri and sha256 (the
    file's, unchanged), and an `error` is not a record at all (nothing was learned)."""
    path = _file_path(path)
    if sha256 is not None and (not isinstance(sha256, str) or not _SHA256_RE.match(sha256)):
        raise ScanError("sha256 is 64 lowercase hex characters")
    if isinstance(size, bool) or not isinstance(size, int) or size < 0:
        raise ScanError("size is a whole number of bytes")
    if trigger not in TRIGGERS:
        raise ScanError(f"trigger is one of {TRIGGERS}, not {trigger!r}")
    fs = _findings(findings)
    cov = _coverage(coverage, size)
    if verdict == ERROR:
        if not (detail or "").strip():
            raise ScanError("an error verdict says what stopped the scan (detail)")
    elif verdict != classify(fs, whole=cov["whole"]):
        raise ScanError(f"these findings and this coverage come to {classify(fs, whole=cov['whole'])!r}, "
                        f"not {verdict!r}")
    disposition = disposition_for(verdict)
    if in_book:
        if trigger == UPLOAD:
            raise ScanError("a later scan of a file in the book is a rescan or a manual scan")
        if verdict == ERROR:
            raise ScanError("a scan that could not run is not recorded against a file in the book")
        if kuri is None or sha256 is None:
            raise ScanError("a file in the book names its kuri and sha256")
        disposition = ADMITTED if admits(verdict) else FLAGGED
    elif trigger != UPLOAD and verdict != ERROR:
        raise ScanError("a rescan or manual scan is of a file in the book (in_book=True)")
    if disposition in (ADMITTED, FLAGGED) and kuri is None:
        raise ScanError("an admitted file names its kuri")
    if disposition == HELD and kuri is not None:
        raise ScanError("a held file is not in the book, so it has no kuri")
    if held_object is not None and (disposition != HELD or not isinstance(held_object, str) or
                                    not _KURI_RE.match(held_object)):
        raise ScanError("held_object names the quarantined draft of a held file")
    if disposition in (ADMITTED, FLAGGED) and sha256 is None:
        raise ScanError("a file in the book names its sha256 (the seal reads every byte)")
    rec: dict = {
        "ytype": THREAT_SCAN_YTYPE, "ytype_label": "Threat scan", "name": path.rsplit("/", 1)[-1],
        "label": f"scan — {path}", "description": f"{verdict}: {path}",
        "uuid": str(uuid5(_SCAN_UUID_NAMESPACE, f"{book_uuid}|{path}")), "graph": [],
        "book_uuid": str(book_uuid), "path": path, "size": int(size),
        "engine": _engine(engine), "coverage": cov, "verdict": verdict, "findings": fs,
        "trigger": trigger, "disposition": disposition, "scanned_at": _iso(now),
    }
    if sha256 is not None:
        rec["sha256"] = sha256
    if kuri is not None:
        rec["kuri"] = _kuri(kuri)
    if held_object is not None:
        rec["held_object"] = held_object
    if allowed_category:
        rec["allowed_category"] = str(allowed_category)[:_NAME_MAX]
    if detail:
        rec["detail"] = " ".join(str(detail).split())[:500]
    validate_yobj_strict(rec, load=resolver())
    return rec


def rescanned(previous: dict, *, engine: dict, coverage: dict, verdict: str, findings: Iterable[dict] = (),
              trigger: str = RESCAN, now: int) -> dict:
    """The next version of a file's record after a later scan: the file's own facts (path, size, kuri, sha256, the
    link's category) carried from `previous`; the scan's own facts new. Only for a file in the book that was
    admitted or flagged (a released file was an override; a held or discarded one is not in the book)."""
    if not previous or previous.get("ytype") != THREAT_SCAN_YTYPE:
        raise ScanError("not a threat_scan record")
    if previous.get("disposition") not in (ADMITTED, FLAGGED):
        raise ScanError(f"only a file admitted or flagged is scanned again (this one is {previous.get('disposition')!r})")
    if verdict == ERROR:
        raise ScanError("a scan that could not run is not recorded against a file in the book")
    return build_threat_scan(
        book_uuid=previous["book_uuid"], path=previous["path"], sha256=previous.get("sha256"),
        size=int(previous["size"]), engine=engine, coverage=coverage, verdict=verdict, findings=findings,
        trigger=trigger, now=now, kuri=previous.get("kuri"), allowed_category=previous.get("allowed_category"),
        in_book=True)


def _decide(record: dict, *, now: int, decided_by: str) -> dict:
    if not record or record.get("ytype") != THREAT_SCAN_YTYPE:
        raise ScanError("not a threat_scan record")
    if record.get("disposition") != HELD:
        raise ScanError(f"only a held file can be released or discarded (this one is {record.get('disposition')!r})")
    if not isinstance(decided_by, str) or not _ADDRESS_RE.match(decided_by):
        raise ScanError("decided_by is the custodian's chain address")
    out = dict(record)
    out["decided_by"], out["decided_at"] = decided_by, _iso(now)
    return out


def release(record: dict, *, now: int, decided_by: str, kuri: str, sha256: str) -> dict:
    """The custodian let a held file in: it is sealed, and this record (same commit) names its kuri and who
    decided. The verdict stays what the scanner said — the override is the disposition, not the finding."""
    out = _decide(record, now=now, decided_by=decided_by)
    if not isinstance(sha256, str) or not _SHA256_RE.match(sha256) or \
            (out.get("sha256") not in (None, sha256)):
        raise ScanError("a released file names the sha256 it was sealed with, the one that was scanned")
    out["disposition"], out["kuri"], out["sha256"] = RELEASED, _kuri(kuri), sha256
    out["description"] = f"{out['verdict']}, released by the custodian: {out['path']}"
    validate_yobj_strict(out, load=resolver())
    return out


def discard(record: dict, *, now: int, decided_by: str) -> dict:
    """The custodian refused a held file. Its bytes are dropped; this record stays in the book as the
    evidence that something was sent and refused."""
    out = _decide(record, now=now, decided_by=decided_by)
    out["disposition"] = DISCARDED
    out["description"] = f"{out['verdict']}, discarded by the custodian: {out['path']}"
    validate_yobj_strict(out, load=resolver())
    return out


def uploader_message(record_or_verdict) -> Optional[str]:
    """What the person who sent the file is told: the held message, or None (the usual 'saved'). Never the
    finding's name or the engine."""
    verdict = record_or_verdict.get("verdict") if isinstance(record_or_verdict, dict) else record_or_verdict
    return None if admits(verdict) else HELD_MESSAGE
