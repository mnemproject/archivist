"""`stream_metrics` — a rollup of a stream book's sessions into one durable metrics yObj.

The design defers directory categorization/search until the numbers warrant it (docs/loops-design.md), so
capture the numbers from day one: this rolls the book's `stream_session` ledger (which already records
durations, segment counts, timings) into a `stream_metrics` yObj at `/metrics/<period>.yobj`. A nightly
job (or a review agent) re-files it; a monthly review decides whether search/categorize is worth building.

Pure aggregation over `stream.read_sessions` — no chain, no new ingest. One metrics leaf per period,
superseded in place (the version trail is the metric's history)."""
from __future__ import annotations

import json
from typing import Any, Optional
from uuid import UUID, uuid5

from . import stream

STREAM_METRICS_YTYPE = "/ytypes/stream_metrics/"
_METRICS_UUID_NS = UUID("b2c3d4e5-6f70-4a1b-8c2d-3e4f5a6b7c8d")
METRICS_PREFIX = "/metrics/"


def metrics_path(period: str) -> str:
    if not period or "/" in period:
        raise ValueError("period must be a non-empty label without '/'")
    return f"{METRICS_PREFIX}{period}.yobj"


STREAM_METRICS_LOCAL_TYPE: dict = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json",
    "$version": "1.0.0",
    "$role": "type-definition",
    "name": "stream_metrics",
    "label": "Stream Metrics",
    "description": (
        "A rollup of a stream book's sessions for one period — session/ended counts, total + average "
        "duration, total segments, first/last session times. Computed from the stream_session ledger; one "
        "leaf per period, superseded in place. Feeds the 'grow search/categorize only when the numbers "
        "warrant' review. Book-local (no YIP)."
    ),
    "kind": "concrete",
    "final": False,
    "singleton": False,
    "inherits_from": ["/ytypes/base/"],
    "definition": {"predicateGroups": {}},
    "schema": {
        "type": "object",
        "properties": {
            "period": {"type": "string", "description": "The rollup window label, e.g. 'all' or '2026-07'."},
            "computed_at": {"type": "string", "description": "ISO …Z, the caller's clock at rollup."},
            "session_count": {"type": "integer"},
            "ended_count": {"type": "integer"},
            "live_count": {"type": "integer"},
            "total_duration_seconds": {"type": "number"},
            "avg_duration_seconds": {"type": "number"},
            "total_segments": {"type": "integer"},
            "first_session_at": {"type": "string"},
            "last_session_at": {"type": "string"},
        },
        "required": ["period", "computed_at", "session_count"],
    },
}


def build_stream_metrics(period: str, computed_at: str, sessions: list) -> dict:
    """Aggregate `sessions` (as from `stream.read_sessions`) into a stream_metrics yObj. Pure — the caller
    supplies the session list + the clock, so it's deterministic + testable."""
    ended = [s for s in sessions if s.get("status") == "ended"]
    durations = [float(s.get("duration_seconds") or 0.0) for s in ended]
    total_dur = sum(durations)
    starts = sorted(s.get("started_at") for s in sessions if s.get("started_at"))
    yobj: dict = {
        "ytype": STREAM_METRICS_YTYPE, "ytype_label": "Stream Metrics",
        "name": f"metrics-{period}", "label": f"stream metrics ({period})",
        "description": f"rollup of {len(sessions)} session(s) for {period}",
        "uuid": str(uuid5(_METRICS_UUID_NS, period)),
        "graph": [],
        "period": period, "computed_at": computed_at,
        "session_count": len(sessions),
        "ended_count": len(ended),
        "live_count": sum(1 for s in sessions if s.get("status") == "live"),
        "total_duration_seconds": round(total_dur, 3),
        "avg_duration_seconds": round(total_dur / len(ended), 3) if ended else 0.0,
        "total_segments": sum(int(s.get("segment_count") or 0) for s in sessions),
    }
    if starts:
        yobj["first_session_at"] = starts[0]
        yobj["last_session_at"] = starts[-1]
    return yobj


def rollup_metrics(book: Any, *, period: str = "all", computed_at: str, key: bytes, signer: Any,
                   file_arikuri: bool = True) -> dict:
    """Read the book's sessions, aggregate them into a `stream_metrics` yObj for `period`, and file it at
    `/metrics/<period>.yobj` (superseding the prior rollup). Returns the metrics yObj."""
    from .book_local_types import book_local_resolver, define_local_type, local_type_path
    from .schema import validate_yobj
    from .navigate import NotInTree
    try:
        book.resolve(local_type_path(STREAM_METRICS_LOCAL_TYPE["name"]))
    except NotInTree:
        define_local_type(book, STREAM_METRICS_LOCAL_TYPE, key=key, signer=signer, file_arikuri=file_arikuri)
    sessions = stream.read_sessions(book, key=key)
    yobj = build_stream_metrics(period, computed_at, sessions)
    validate_yobj(yobj, strict=True, require_schema=True, load=book_local_resolver(book, key=key))
    book.file(metrics_path(period), json.dumps(yobj, sort_keys=True, separators=(",", ":")).encode(),
              key=key, signer=signer, ytype=STREAM_METRICS_YTYPE, file_arikuri=file_arikuri)
    return yobj


def read_metrics(book: Any, period: str, *, key: bytes) -> Optional[dict]:
    """Read the rollup for `period`, or None if never computed."""
    from .inspect import read_record
    from .navigate import NotInTree
    try:
        return read_record(book, metrics_path(period), key=key)
    except NotInTree:
        return None
