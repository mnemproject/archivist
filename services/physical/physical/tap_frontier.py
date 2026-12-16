"""`tap_frontier` — what a disk series holds, folded from its staged tap records.

A series' **frontier** (docs/chain-tapping-plan.md §1) is derived, never stored: the last block height
and the last root per channel across its COMPLETE taps, plus the progress notes of any PARTIAL tap.
The tapper (`physical.tapper.series_frontier`) uses it to decide what to copy next; the chain console
(`physical.console`) uses it to say how far behind the chain a backup machine is.

Pure, stdlib only (the tapper's own reader pulls in the content engine; the console reads the staged
records through its own allowlisted reader, `physical.console.sources.series_taps`).
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Iterable

# where `ops/shelf.py` stages one series' tap records, under the shelf dir. Pinned against the tapper's
# own path derivation by tests/test_console.py::test_taps_dir_matches_the_tapper.
TAPS_SUBDIR = ("staged", "storage", "taps")


@dataclass
class Frontier:
    roots: dict = field(default_factory=dict)      # channel -> last tapped root
    blocks_to: int = 0                              # last block height on the series
    blocks_to_hash: str = ""                        # that block's hash, as the tap recorded it ("" if none)
    last_seq: int = 0                               # highest COMPLETE tap seq staged
    complete: set = field(default_factory=set)      # tap ids staged complete
    progress: dict = field(default_factory=dict)    # tap id -> staged progress note of a PARTIAL tap
    last_finished_at: str = ""                      # finished_at of the newest complete tap ("" if none)


def fold(records: Iterable[dict], progress_notes: dict) -> Frontier:
    """The frontier of one series from its staged tap records and progress notes."""
    fr = Frontier()
    for rec in sorted(records, key=lambda r: r["tap_seq"]):
        if rec.get("status") != "complete":
            continue
        fr.complete.add(rec["tap_id"])
        fr.last_seq = max(fr.last_seq, rec["tap_seq"])
        for row in rec.get("channels") or ():
            fr.roots[row["channel"]] = row["to_root"]
        if rec.get("blocks") and rec["blocks"]["to_height"] >= fr.blocks_to:
            fr.blocks_to = rec["blocks"]["to_height"]
            fr.blocks_to_hash = str(rec["blocks"].get("to_hash") or "")
        fr.last_finished_at = max(fr.last_finished_at, str(rec.get("finished_at") or ""))
    fr.progress = {tid: n for tid, n in progress_notes.items() if tid not in fr.complete}
    return fr


def taps_dir(shelf: str, sid: str) -> str:
    return os.path.join(shelf, *TAPS_SUBDIR, sid)
