"""Later scans of files already in a book (mnemdrive security S6; docs/mnemdrive-security-scan-plan.md).

TWO WAYS IN, ONE PIPELINE.

  daily     the drive's re-scan (`POST /internal/rescan`, Cloud Scheduler, the drive's bearer): every file a link
            brought in during the last `WINDOW_DAYS` whose record says admitted or flagged. ClamAV's signatures
            change daily, so this is every recent file, every day.
  manual    a writer asks for one folder (`POST /signed/scan`): every file in it — older files the scanner never
            saw included — whatever its age.

For each file: decrypt it out of the book into a short-lived `rescan/` object in the tenant's OWN draft bucket
(Cloud Run takes at most 32 MiB in a request body, so the file never travels to the scanner in a request), ask the
scanner about that object, and delete it. A file larger than `WHOLE_LIMIT` is written as its head and tail
(`SLICE_BYTES` each), two objects scanned with the container check off (a slice is no container), and recorded
`whole: false` with those slices — partial, never clean.

WHAT IS WRITTEN (the operator, 2026-11-27): EVERY later scan files a new version of the file's `threat_scan` record —
ONE commit per book per run, holding all of that book's files. A finding makes the file `flagged`, and it stays
where it is; a clean scan of a flagged file makes it `admitted` again (a signature withdrawn). A scan that could
not run is no record: it is logged and counted, and the file waits for the next run.

NEVER SCANNED AGAIN: a released file (the custodian's override stands), a held or discarded one (not in the book).
A file with no scan record yet (older than the scanner) is scanned on a MANUAL ask only, and only when it can be
read whole: the record must name the file's sha256, and the scanner takes that from a whole read.
"""
from __future__ import annotations

import logging
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Iterator, Optional

from content import navigate
from content import threat_scan as ts

from . import safety

log = logging.getLogger("mnembyte.rescan")

#: the scanner's own plan (services/mnemscan/mnemscan/scan.py): a whole read up to here, head and tail beyond
WHOLE_LIMIT = 2 * 1024 ** 3 - 1024 ** 2
SLICE_BYTES = 256 * 1024 ** 2
WINDOW_DAYS = 30
RESCAN_PREFIX = "rescan/"
#: a manual ask scans at most this many files (the rest are said to be left); a commit carries at most this many
#: records (a big run is several commits, so one oversized push never loses the whole run)
MANUAL_MAX_FILES = 2000
COMMIT_RECORDS = 200


@dataclass
class Outcome:
    """What one run did to one book."""
    scanned: int = 0
    flagged: list = field(default_factory=list)          # file paths a finding flagged (new or still)
    cleared: list = field(default_factory=list)          # flagged files a later scan found clean
    skipped: list = field(default_factory=list)          # (path, why) — not scanned, and why
    failed: list = field(default_factory=list)           # (path, why) — the scan could not run
    pushed: bool = False

    def as_dict(self) -> dict:
        return {"scanned": self.scanned, "flagged": list(self.flagged), "cleared": list(self.cleared),
                "skipped": [list(x) for x in self.skipped], "failed": [list(x) for x in self.failed],
                "pushed": self.pushed}


def _ranges(src, start: int, end: int) -> Iterator[bytes]:
    yield from src.ranges(start, end)                    # one chunk at a time, each chunk read once


def _iso_unix(iso: Optional[str]) -> Optional[int]:
    try:
        return int(datetime.strptime(str(iso), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp())
    except (TypeError, ValueError):
        return None


def scan_file(book, dest: str, *, scanner, drafts, now: int, size_hint: Optional[int] = None) -> dict:
    """Scan the file at record path `dest` as it is in the book → the scanner's facts, merged:
    `{engine, coverage, findings, sha256 (whole reads only), size}`. Raises safety.ScanUnavailable when the scan
    could not stand (the caller records nothing). The `rescan/` objects are always deleted."""
    src = book.open_source(dest)
    if src is None:
        raise safety.ScanUnavailable("the file could not be read out of the book")
    size = int(src.size)
    if size_hint is not None and size != int(size_hint):
        raise safety.ScanUnavailable("the file in the book is not the size its record names")
    whole = size <= WHOLE_LIMIT
    plan = [(0, size)] if whole else [(0, SLICE_BYTES), (size - SLICE_BYTES, size)]
    tag = secrets.token_urlsafe(12)
    names = []
    try:
        reports = []
        for i, (a, b) in enumerate(plan):
            name = f"{RESCAN_PREFIX}{tag}/{i}"
            names.append(name)
            drafts.write(name, _ranges(src, a, b), size=b - a)
            rep = scanner.scan(name, structural=whole)
            j = safety.judge(rep, generation=None, size=b - a, now=now)
            if j.verdict == ts.ERROR:
                raise safety.ScanUnavailable(j.detail or safety.NOT_SCANNED)
            reports.append(rep)
    finally:
        for name in names:
            try:
                drafts.delete(name)
            except Exception:  # noqa: BLE001 — the draft bucket's rescan/ lifecycle rule (1 day, S7) removes it
                log.exception("mnembyte: could not delete %s", name)
    seen, findings = set(), []
    for rep in reports:
        for f in rep.get("findings") or []:
            if f.get("name") not in seen:
                seen.add(f.get("name"))
                findings.append({"name": f["name"], "kind": f["kind"]})
    if whole:
        coverage = {"whole": True, "scanned_bytes": size}
        if (reports[0].get("coverage") or {}).get("structural"):
            coverage["structural"] = reports[0]["coverage"]["structural"]
    else:
        coverage = {"whole": False, "scanned_bytes": 2 * SLICE_BYTES, "slices": [list(x) for x in plan]}
    return {"engine": reports[0]["engine"], "coverage": coverage, "findings": findings,
            "sha256": reports[0].get("sha256") if whole else None, "size": size}


def later_record(book, dest: str, previous: Optional[dict], *, scanner, drafts, now: int, trigger: str,
                 leaf: Optional[dict] = None) -> dict:
    """The next `threat_scan` version for the file at `dest`. With a `previous` record its file facts carry over
    (and a whole read must hash to the sha256 it names — the book's bytes are the scanned bytes). Without one
    (a file older than the scanner) the record is built fresh: whole reads only."""
    facts = scan_file(book, dest, scanner=scanner, drafts=drafts, now=now,
                      size_hint=None if previous is None else previous.get("size"))
    verdict = ts.classify(facts["findings"], whole=facts["coverage"]["whole"])
    if previous is not None:
        if facts["sha256"] is not None and previous.get("sha256") not in (None, facts["sha256"]):
            raise safety.ScanUnavailable("the file read out of the book is not the file its record names")
        return ts.rescanned(previous, engine=facts["engine"], coverage=facts["coverage"], verdict=verdict,
                            findings=facts["findings"], trigger=trigger, now=now)
    if facts["sha256"] is None:
        raise safety.ScanUnavailable("too large to scan whole, and no upload record names its sha256")
    edge = navigate.leaf_source(leaf) if leaf else None     # the leaf read BEFORE the scan (checked again after)
    if not edge:
        raise safety.ScanUnavailable("the record names no content to scan")
    return ts.build_threat_scan(
        book_uuid=book.book_uuid, path=safety.file_path(dest), sha256=facts["sha256"], size=facts["size"],
        engine=facts["engine"], coverage=facts["coverage"], verdict=verdict, findings=facts["findings"],
        trigger=trigger, now=now, kuri=edge[1], in_book=True)


def daily_candidates(book, *, now: int, window_days: int = WINDOW_DAYS) -> list:
    """`(dest, record, None)` for every file a LINK brought in during the window that is admitted or flagged. The
    window is the upload's own time — never the last scan's, which every scan renews (a file a manual scan
    recorded would otherwise join the daily run for good). Every record is read: no page limit here."""
    out = []
    for rec in book.scan_records(limit=None):
        if rec.get("disposition") not in (ts.ADMITTED, ts.FLAGGED):
            continue
        dest = rec["path"] + ".yobj"
        leaf = book.record(dest) or {}
        meta = leaf.get("extracted_metadata") if isinstance(leaf.get("extracted_metadata"), dict) else {}
        if not str(meta.get("uploaded_via") or "").startswith("mnembyte link "):
            continue
        uploaded = _iso_unix(meta.get("uploaded_at"))
        if uploaded is not None and now - uploaded <= window_days * 86400:
            out.append((dest, rec, None))
    return out


def folder_candidates(book, folder: str, *, max_files: Optional[int] = None) -> tuple:
    """`([(dest, record or None, leaf or None)], left)` for the file records at or under `folder` (a manual ask),
    at most `max_files` of them; `left` counts the rest. Every scan record of the folder is read (no page limit),
    so a file is never mistaken for one with no record. A file with no record carries its leaf as read NOW."""
    max_files = MANUAL_MAX_FILES if max_files is None else max_files
    scans = {r["path"]: r for r in book.scan_records(folder, limit=None)}
    store = book.kl._proxy_store()
    root = book.root()
    out, left = [], 0
    if not root:
        return out, left
    for path, _kuri in navigate.walk_subtree_leaves(store, root, folder.rstrip("/") or "/"):
        if not path.endswith(".yobj") or "/." in path:
            continue
        rec = scans.get(safety.file_path(path))
        if rec is not None and rec.get("disposition") not in (ts.ADMITTED, ts.FLAGGED):
            continue                                     # released stands; held/discarded are not in the book
        if len(out) >= max_files:
            left += 1
            continue
        out.append((path, rec, None if rec is not None else book.record(path)))
    return out, left


def run_book(book, candidates: list, *, scanner, drafts, now: Callable[[], int], trigger: str, lease,
             message: str) -> Outcome:
    """Scan every candidate OUTSIDE the book's lease (reads and a scanner round trip each), then file every new
    record in ONE commit under it — re-reading each record first, so a version that moved meanwhile is left alone."""
    out = Outcome()
    fresh = []
    for dest, previous, leaf in candidates:
        try:
            rec = later_record(book, dest, previous, scanner=scanner, drafts=drafts, now=now(), trigger=trigger,
                               leaf=leaf)
        except (safety.ScanUnavailable, ts.ScanError) as e:
            (out.failed if isinstance(e, safety.ScanUnavailable) else out.skipped).append((dest, str(e)))
            continue
        except Exception as e:  # noqa: BLE001 — one file never stops the run
            log.exception("mnembyte: later scan of %s failed", dest)
            out.failed.append((dest, f"the scan failed ({type(e).__name__})"))
            continue
        out.scanned += 1
        fresh.append((dest, previous, leaf, rec))
    for i in range(0, len(fresh), COMMIT_RECORDS):         # a big run is several commits, never one oversized one
        batch = fresh[i:i + COMMIT_RECORDS]
        with lease(book):
            staged = 0
            try:
                book.ensure_types(now=now())             # once per commit, not once per record
                for dest, previous, leaf, rec in batch:
                    current = book.record(ts.scan_path(rec["path"]))
                    if (current or None) != (previous or None):
                        out.skipped.append((dest, "its record changed during the scan"))
                        continue
                    if previous is None and book.record(dest) != leaf:
                        out.skipped.append((dest, "the file changed during the scan"))
                        continue
                    book.stage_scan(rec, now=now(), ensure=False)
                    staged += 1
                    if rec["disposition"] == ts.FLAGGED:
                        out.flagged.append(rec["path"])
                    elif previous is not None and previous.get("disposition") == ts.FLAGGED:
                        out.cleared.append(rec["path"])
                if staged:
                    book.push(now=now(), message=message + (f" (part {i // COMMIT_RECORDS + 1})"
                                                             if len(fresh) > COMMIT_RECORDS else ""))
                    out.pushed = True
                else:
                    book.discard()
            except BaseException:
                book.discard()
                raise
    return out
