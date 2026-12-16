"""Reader for `data/chain_wait.json` (CW1 of docs/design/chain-action-wait-times.md): the shared, per-kind wait
figures, and the rule that measured seconds replace the constant once there are enough of them (CW5).

No sentence is built here: the copy is the person's decision (design Q1). This only answers "how long, in seconds".
"""
from __future__ import annotations

import json
import pathlib
from functools import lru_cache
from typing import Optional

MIN_MEASURED_SAMPLES = 20               # design section 4: measured once there are 20 or more


@lru_cache(maxsize=1)
def table() -> dict:
    raw = json.loads((pathlib.Path(__file__).parent / "data" / "chain_wait.json").read_text(encoding="utf-8"))
    return {k: v for k, v in raw.items() if not k.startswith("_")}


def usual_and_worst(kind: str, *, measured: Optional[dict] = None) -> Optional[dict]:
    """`{usual: [lo, hi], worst, source}` for a wait kind, or None for a kind with no figure (`human-sign`, unknown).
    `measured` is one `timing.summary()` row (`{count, p50, p95}`): at `MIN_MEASURED_SAMPLES` or more it wins."""
    row = table().get(kind)
    if not row:
        return None
    if measured and int(measured.get("count", 0)) >= MIN_MEASURED_SAMPLES and measured.get("p95"):
        return {"usual": [round(measured["p50"]), round(measured["p95"])],
                "worst": row.get("worst"), "source": "measured"}
    if "usual" not in row:
        return {"usual": None, "worst": row.get("worst"), "per_item": row.get("per_item"), "source": "constant"}
    return {"usual": list(row["usual"]), "worst": row.get("worst"), "source": "constant"}
