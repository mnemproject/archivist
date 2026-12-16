"""W4 (arch §5) — the backup advisory.

Replication is advisory, never a gate (the operator chose: 1 = at risk, 2 = good, 3 = best, optional). So
the archivist *reports* how many copies of a book's current root exist across its hosts and *recommends*
raising it — it never blocks a write. A host that holds the current `root_kuri` has (via `sync_tree`, which
is all-or-nothing under a root) a complete copy, so root-presence is the copy signal. The probe is injected
(`has_copy(host, root_kuri)` — real: a HEAD on the serve-by-kuri URL / a `/status`), keeping this decoupled.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


@dataclass
class BackupStatus:
    book_uuid: str
    copies: int            # hosts holding the current root + the local copy
    level: str             # "at risk" | "good" | "best"
    hosts_with: list
    hosts_without: list
    recommendation: str

    @property
    def at_risk(self) -> bool:
        return self.level == "at risk"


def _advise(copies: int) -> tuple[str, str]:
    if copies <= 0:
        return "at risk", "No reachable copy of the current version — back it up now (2 = good, 3 = best)."
    if copies == 1:
        return "at risk", "Only 1 copy — add at least one more host (2 = good, 3 = best)."
    if copies == 2:
        return "good", "2 copies (good). A 3rd is best for long-term durability."
    return "best", f"{copies} copies (best)."


def replication_status(book_uuid: str, root_kuri: str, hosts, *,
                       has_copy: Callable[[Any, str], bool], local_has: bool = False) -> BackupStatus:
    """Count how many of `hosts` hold `root_kuri` (a complete copy), plus this node's own (`local_has`),
    and turn it into a level + a recommendation. Purely advisory — the caller surfaces it, never enforces."""
    with_, without = [], []
    for h in hosts:
        (with_ if has_copy(h, root_kuri) else without).append(h)
    copies = len(with_) + (1 if local_has else 0)
    level, recommendation = _advise(copies)
    return BackupStatus(book_uuid=book_uuid, copies=copies, level=level,
                        hosts_with=with_, hosts_without=without, recommendation=recommendation)
