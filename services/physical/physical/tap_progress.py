"""Live progress of a running tap, for `ops/tap-tui.py` (and anyone else who wants to watch).

The tapper writes ONE JSON file per tap, `<shelf>/progress/<tap id>.json`, atomically (temp + rename),
at most every `interval` seconds and on every phase change. The TUI only ever READS it, plus the tap's
own journal on the disk; nothing it does can disturb the tap. A failing writer never fails the tap
(the engine swallows observer errors, and this module swallows its own).

Totals come from a SURVEY before the copy: each changed book's own GCS prefix is listed with sizes
and checked against the series index, so `total.objects` / `total.bytes` are what the mirror will copy.
The tree walk can add a few yObjs on top (other books' shared media), so `done` may pass `total`
slightly; the TUI caps the bar at 100% until the phase says done.
"""
from __future__ import annotations

import json
import os
import socket
import tempfile
import time
from collections import deque
from datetime import datetime, timezone
from typing import Callable, Iterable, Optional

from content import tap_engine as te

from . import shelf as sh

PROGRESS_DIR = "progress"
LOG_LINES = 40


def progress_dir(root: Optional[str] = None) -> str:
    return os.path.join(root or sh.shelf_dir(), PROGRESS_DIR)


def progress_path(tap_id: str, root: Optional[str] = None) -> str:
    return os.path.join(progress_dir(root), f"{tap_id}.json")


def latest_progress(root: Optional[str] = None) -> Optional[str]:
    d = progress_dir(root)
    try:
        files = [os.path.join(d, f) for f in os.listdir(d) if f.endswith(".json")]
    except FileNotFoundError:
        return None
    return max(files, key=os.path.getmtime) if files else None


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def survey(channels: Iterable, index: te.SeriesIndex,
           sizes: Callable[[str], Iterable[tuple[str, int]]]) -> dict:
    """What the mirror will copy: for each channel, the blobs in its own namespace that the series lacks.
    `sizes(namespace)` yields (object key, size) for the namespace `<bucket>/<prefix>`. Returns
    {"objects", "bytes", "channels": [{"channel", "objects", "bytes"}]}."""
    out = {"objects": 0, "bytes": 0, "channels": []}
    for ch in channels:
        ns = ch.source.own_ns
        bucket, _, prefix = ns.partition("/")
        n = b = 0
        for key, size in sizes(ns):
            for kuri in te.kuris_under([key], prefix):
                if not index.has(ns, kuri):
                    n += 1
                    b += int(size or 0)
        out["channels"].append({"channel": ch.channel, "objects": n, "bytes": b})
        out["objects"] += n
        out["bytes"] += b
    return out


class ProgressWriter:
    """Collects the engine's events and the tapper's phases into the progress file."""

    def __init__(self, tap_id: str, *, series_id: str, mount: str, volume_id: str, chain: str,
                 plan: dict, root: Optional[str] = None, interval: float = 0.5):
        self.path = progress_path(tap_id, root)
        self.interval, self._last = interval, 0.0
        self._log: deque = deque(maxlen=LOG_LINES)
        self.doc = {
            "tap_id": tap_id, "series_id": series_id, "volume_id": volume_id, "mount": mount,
            "chain": chain, "host": socket.gethostname(), "pid": os.getpid(),
            "status": "running", "phase": "plan", "started_at": _now(), "updated_at": _now(),
            "plan": plan, "total": {"objects": 0, "bytes": 0},
            "done": {"objects": 0, "bytes": 0, "written": 0, "reused": 0},
            "walked": 0,                                  # yObjs read back to verify a tree (no copy)
            "channel": None, "checkpoints": 0, "skipped": 0, "error": None, "log": [],
        }
        self.log(f"tap {tap_id} on {volume_id}: {len(plan.get('channels') or [])} channel(s) to tap")
        self.flush(force=True)

    # the tapper
    def phase(self, phase: str, note: str = "") -> None:
        self.doc["phase"] = phase
        self.log(f"phase {phase}" + (f": {note}" if note else ""))
        self.flush(force=True)

    def totals(self, s: dict) -> None:
        self.doc["total"] = {"objects": s["objects"], "bytes": s["bytes"]}
        self.doc["survey"] = s["channels"]
        self.log(f"survey: {s['objects']} object(s), {s['bytes']} bytes to copy")
        self.flush(force=True)

    def finish(self, status: str, error: Optional[str] = None) -> None:
        self.doc["status"], self.doc["error"] = status, error
        self.doc["phase"] = "done" if status == "complete" else self.doc["phase"]
        self.log(f"{status}" + (f": {error}" if error else ""))
        self.flush(force=True)

    def log(self, line: str) -> None:
        self._log.append(f"{time.strftime('%H:%M:%S')} {line}")
        self.doc["log"] = list(self._log)

    # the engine's observer
    def __call__(self, event: str, info: dict) -> None:
        d = self.doc
        if event == "put":
            d["done"]["objects"] += 1
            d["done"]["bytes"] += int(info.get("bytes") or 0)
            d["done"]["reused" if info.get("reused") else "written"] += 1
        elif event == "channel":
            d["channel"] = info
            self.log(f"channel ch{info.get('channel')} ({info.get('index')}/{info.get('count')})")
            self.flush(force=True)
            return
        elif event == "visit":
            d["walked"] = d.get("walked", 0) + 1
        elif event == "checkpoint":
            d["checkpoints"] += 1
        elif event == "skip":
            d["skipped"] += 1
            self.log(f"skipped {str(info.get('kuri'))[:22]}…")
        elif event == "phase":
            self.phase(str(info.get("phase")))
            return
        self.flush()

    def flush(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last < self.interval:
            return
        self._last = now
        self.doc["updated_at"] = _now()
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(self.path), prefix=".prog-")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self.doc, f)
            os.replace(tmp, self.path)
        except Exception:  # noqa: BLE001 — progress is best effort; it never stops a tap
            pass
