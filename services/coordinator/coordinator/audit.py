"""Tamper-evident grant audit log (§6: record grants on the admin channel).

An append-only, hash-chained record of every grant the coordinator handles. Each entry's hash
covers the previous entry's hash, so any edit, removal, or reordering breaks the chain — detectable
by `verify_chain()`. Stdlib only (hashlib + json); serialises to JSONL for persistence. Timestamps
are caller-supplied (no wall-clock here) so the log stays deterministic in tests.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from typing import Optional

GENESIS_PREV = "0" * 64

_PAYLOAD_FIELDS = ("seq", "at", "target_address", "target_set", "requester",
                   "decision", "success", "block_hash")


def _entry_hash(prev_hash: str, payload: dict) -> str:
    blob = prev_hash + json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class GrantRecord:
    seq: int
    at: str
    target_address: str
    target_set: str
    requester: str
    decision: str
    success: Optional[bool]
    block_hash: Optional[str]
    prev_hash: str
    entry_hash: str

    def _payload(self) -> dict:
        return {k: getattr(self, k) for k in _PAYLOAD_FIELDS}


class GrantLog:
    def __init__(self) -> None:
        self._entries: list[GrantRecord] = []

    def record(self, *, target_address: str, target_set: str, requester: str, decision: str,
               success: Optional[bool] = None, block_hash: Optional[str] = None,
               at: str = "") -> GrantRecord:
        prev = self._entries[-1].entry_hash if self._entries else GENESIS_PREV
        payload = {
            "seq": len(self._entries), "at": at, "target_address": target_address,
            "target_set": target_set, "requester": requester, "decision": decision,
            "success": success, "block_hash": block_hash,
        }
        rec = GrantRecord(prev_hash=prev, entry_hash=_entry_hash(prev, payload), **payload)
        self._entries.append(rec)
        return rec

    def entries(self) -> list[GrantRecord]:
        return list(self._entries)

    def __len__(self) -> int:
        return len(self._entries)

    def verify_chain(self) -> bool:
        """True iff every entry's prev_hash links and its entry_hash matches its payload."""
        prev = GENESIS_PREV
        for e in self._entries:
            if e.prev_hash != prev or e.entry_hash != _entry_hash(prev, e._payload()):
                return False
            prev = e.entry_hash
        return True

    def to_jsonl(self) -> str:
        return "\n".join(json.dumps(asdict(e), sort_keys=True) for e in self._entries)

    @classmethod
    def from_jsonl(cls, text: str) -> "GrantLog":
        log = cls()
        for line in text.splitlines():
            if line.strip():
                log._entries.append(GrantRecord(**json.loads(line)))
        return log
