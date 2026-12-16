"""The operator's rule for deleting a chain's data (2026-12-03): a verified backup is "a complete tap within 1000
blocks of finalized". `arann delete` enforces it itself, so a terminal or an agent gets the same refusal as the
console (docs/chain-console-plan.md F2.2d).

Strictly, a backup is verified when, on this machine's tapping shelf ($MNEM_SHELF_DIR, default ~/mnem-shelf),
a COMPLETE tap of this chain (its series' chain code maps to this chain's genesis in chains.json):
  - ends at or below the chain's LIVE finalized height (a tap past it is of another history, e.g. before
    `arann chain reset`),
  - ends no more than MAX_LAG blocks below it, and
  - records a block hash (`blocks.to_hash`) equal to the live chain's hash at that height.
The shelf is read here directly (stdlib JSON), the way physical/tap_frontier.py folds it; nothing is written.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Callable, Optional

MAX_LAG = 1000
_HASH = re.compile(r"^0x[0-9a-fA-F]{64}$")
SERIES_SUBDIR = ("staged", "storage", "series")
TAPS_SUBDIR = ("staged", "storage", "taps")


def shelf_dir(env: Optional[dict] = None) -> Path:
    env = os.environ if env is None else env
    return Path(env.get("MNEM_SHELF_DIR") or Path.home() / "mnem-shelf").expanduser()


def _json(p: Path):
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return None


def newest_tap(shelf: Path, genesis: str) -> Optional[dict]:
    """The highest complete tap of this chain on the shelf: {"to_height", "to_hash", "tap_id"}, or None."""
    genesis = genesis.lower()
    codes = _json(shelf / "chains.json") or {}
    mine = {c for c, info in codes.items()
            if isinstance(info, dict) and str(info.get("genesis") or "").lower() == genesis}
    if not mine:
        return None
    best: Optional[dict] = None
    sdir = shelf.joinpath(*SERIES_SUBDIR)
    for sf in sorted(sdir.glob("*.yobj")) if sdir.is_dir() else ():
        s = _json(sf)
        if not isinstance(s, dict) or s.get("chain_code") not in mine or not s.get("series_id"):
            continue
        tdir = shelf.joinpath(*TAPS_SUBDIR, str(s["series_id"]))
        for tf in sorted(tdir.glob("*.yobj")) if tdir.is_dir() else ():
            t = _json(tf)
            if not isinstance(t, dict) or t.get("status") != "complete" or not isinstance(t.get("blocks"), dict):
                continue
            h = t["blocks"].get("to_height")
            if not isinstance(h, int) or isinstance(h, bool):
                continue
            if best is None or h >= best["to_height"]:
                to_hash = t["blocks"].get("to_hash")
                best = {"to_height": h, "tap_id": t.get("tap_id"),
                        "to_hash": to_hash.lower() if isinstance(to_hash, str) and _HASH.match(to_hash) else None}
    return best


def verified(*, genesis: Optional[str], finalized: Optional[int], hash_at: Callable[[int], str],
             shelf: Path) -> tuple[bool, str]:
    """(ok, why) under the rule above. `hash_at(height)` reads the live chain."""
    if not genesis:
        return False, "this deployment's genesis is not recorded, so its backups cannot be looked up"
    if finalized is None:
        return False, "the chain's finalized height cannot be read; start it so the backup can be checked"
    tap = newest_tap(shelf, genesis)
    if tap is None:
        return False, f"no complete tap of this chain is on the shelf ({shelf})"
    best = tap["to_height"]
    if best > finalized:
        return False, f"the newest complete tap ends at block {best:,}, past this chain's finalized {finalized:,}"
    lag = finalized - best
    if lag > MAX_LAG:
        return False, (f"the newest complete tap ends at block {best:,}, {lag:,} behind finalized {finalized:,} "
                       f"(it must be within {MAX_LAG:,})")
    if not tap["to_hash"]:
        return False, f"the tap ending at block {best:,} records no block hash, so it cannot be matched to this chain"
    try:
        got = (hash_at(best) or "").lower()
    except Exception as e:  # noqa: BLE001 — any failure to read the hash fails closed
        return False, f"block {best:,}'s hash could not be read from the chain ({type(e).__name__})"
    if got != tap["to_hash"]:
        return False, f"the tap's block {best:,} is not this chain's block {best:,} (hash differs)"
    return True, f"a complete tap ends at block {best:,} (hash matches), {lag:,} behind finalized {finalized:,}"
