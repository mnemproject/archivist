"""Per-tool timing (CW5 of docs/design/chain-action-wait-times.md): how long each tool takes, per kind, per chain,
warm or cold, so the words a person reads ("usually 20-60 s") come from measured seconds once there are enough.

Recorded where every tool runs, `registry.dispatch`. In memory (bounded), and appended to a JSONL file when
`MNEM_TOOL_TIMING_FILE` names one. Only the kind, the deployment's name, the seconds and two flags are kept:
never params, results, addresses or keys. `cold` means the first call after the process was idle longer than
`COLD_IDLE_SECONDS` (a waking instance), or the first call of the process.
"""
from __future__ import annotations

import json
import os
import threading
import time
from collections import deque
from typing import Any, Callable, Optional

COLD_IDLE_SECONDS = 300.0
KEEP_PER_KEY = 500                      # newest samples kept per (kind, chain, cold)
_lock = threading.Lock()
_samples: dict[tuple, deque] = {}
_last_end: Optional[float] = None
_clock: Callable[[], float] = time.monotonic    # tests replace it


def reset() -> None:
    global _last_end
    with _lock:
        _samples.clear()
        _last_end = None


def chain_of(params: Any) -> str:
    dep = (params or {}).get("deployment") if isinstance(params, dict) else None
    name = dep.get("deployment_name") if isinstance(dep, dict) else None
    return str(name) if name else ""


def begin() -> tuple[float, bool]:
    """(start, cold) — call before the tool runs."""
    now = _clock()
    with _lock:
        cold = _last_end is None or (now - _last_end) > COLD_IDLE_SECONDS
    return now, cold


def record(kind: str, params: Any, start: float, cold: bool, ok: bool) -> None:
    global _last_end
    end = _clock()
    seconds = max(0.0, end - start)
    chain = chain_of(params)
    with _lock:
        _last_end = end
        _samples.setdefault((kind, chain, bool(cold)), deque(maxlen=KEEP_PER_KEY)).append((seconds, bool(ok)))
    path = os.environ.get("MNEM_TOOL_TIMING_FILE", "").strip()
    if path:
        try:
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"at": round(time.time()), "kind": kind, "chain": chain,
                                     "cold": bool(cold), "ok": bool(ok), "seconds": round(seconds, 3)}) + "\n")
        except OSError:
            pass                        # a measurement never costs a tool


def _pct(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    i = max(0, min(len(sorted_vals) - 1, int(round(q * (len(sorted_vals) - 1)))))
    return sorted_vals[i]


def summary() -> list[dict]:
    """One row per (kind, chain, cold): `{kind, chain, cold, count, failed, p50, p95, max}` (seconds), ok calls
    only for the percentiles (a fast refusal is not how long the work takes), every call for `count`."""
    with _lock:
        items = [(k, list(v)) for k, v in _samples.items()]
    rows = []
    for (kind, chain, cold), vals in sorted(items):
        ok = sorted(s for s, good in vals if good)
        rows.append({"kind": kind, "chain": chain, "cold": cold, "count": len(vals),
                     "failed": sum(1 for _s, good in vals if not good),
                     "p50": round(_pct(ok, 0.5), 3), "p95": round(_pct(ok, 0.95), 3),
                     "max": round(ok[-1], 3) if ok else 0.0})
    return rows
