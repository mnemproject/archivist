"""`chain_health` — one verdict for "is this chain up?", shared by every surface that asks.

`ops/infra-probe.py` (the custodian's supervision probe) and the Archivist chain console
(`physical.console`) both judge a chain from the same three readings: the peer count and `isSyncing`
from `system_health`, and whether the best block advanced since an earlier reading. The rule lived
inline in infra-probe's `check_chain`; it moved here when the console needed it, and both call
`verdict()`, so a chain can't be "up" on one screen and "down" on the other.

Pure: no I/O.
"""
from __future__ import annotations

from typing import Optional

from .service_health import DEGRADED, DOWN, UNKNOWN, UP  # the one status vocabulary

__all__ = ["verdict", "UP", "DEGRADED", "DOWN", "UNKNOWN"]


def verdict(*, peers: int, syncing: bool, head: Optional[int],
            prev_head: Optional[int] = None, solo: bool = False) -> tuple[str, str]:
    """(status, detail) for one reading of a node.

    advancing (or no earlier reading) + peers >= 1 → up
    isSyncing                                      → degraded
    0 peers, or head <= the earlier head           → down

    `prev_head` is an EARLIER reading of the same endpoint, taken long enough ago that a healthy chain
    must have produced a block since (the caller's job: infra-probe keeps it in its --state file; the
    console keeps a sample at least 30 s old). Without one, advance can't be judged and isn't held
    against the chain.

    `solo`: a node on THIS machine (a loopback endpoint), where a single-validator chain (an arann chain)
    has no peers by design. Then 0 peers is not held against it; a stuck head still is."""
    peers = int(peers or 0)
    if peers < 1 and not solo:
        return DOWN, f"0 peers (head {head})"
    if peers < 1:
        if prev_head is not None and head is not None and head <= prev_head:
            return DOWN, f"head stuck at {head} (was {prev_head}; single node)"
        return UP, f"head {head}" + (" advancing" if prev_head is not None else "") + " (single node, no peers)"
    if syncing:
        return DEGRADED, f"syncing (head {head}, {peers} peers)"
    if prev_head is not None and head is not None and head <= prev_head:
        return DOWN, f"head stuck at {head} (was {prev_head})"
    if prev_head is None:
        return UP, f"head {head} ({peers} peers)"
    return UP, f"head {head} advancing ({peers} peers)"
