"""`tool_timing`: a READ of the per-tool timing the toolbox has recorded (CW5). Writes nothing, signs nothing,
holds no key; safe for the lock-free read lane once the host lists it."""
from __future__ import annotations

from typing import Any

from .. import timing
from ..registry import tool


@tool("tool_timing")
def _tool_timing(ctx: Any, **params: Any) -> dict:
    rows = timing.summary()
    kind = params.get("kind")
    if kind:
        rows = [r for r in rows if r["kind"] == kind]
    return {"timings": rows, "cold_idle_seconds": timing.COLD_IDLE_SECONDS}
