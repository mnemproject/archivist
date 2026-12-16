"""The peer-manager: orchestrates admission decisions, the allow-list, the human-approval
queue, and enforcement on the gateway node (arch §5).

Flow per request:
  - scribe   -> auto-approve: grant in the store + add to the node's reserved peers
  - newcomer -> queue for human approval (the coordinator request-API path)
  - oob      -> operator grants first-contact peers out-of-band before first sync
  - malformed-> reject (nothing stored or queued)

The manager holds no chain key; it only edits the node's reserved list, so its blast radius
is revocable reconnaissance peers — never writes or content.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Optional

from .admission import (
    AdmissionOutcome,
    AdmissionRequest,
    Decision,
    GrantBasis,
    ScribeOracle,
    decide,
)
from .allowlist import ReservedPeer, ReservedPeerStore
from .rpc import ReservedPeerRPC


@dataclass(frozen=True)
class PendingRequest:
    peer_id: str
    address: str
    reason: str
    multiaddr: str = ""


class PeerManager:
    def __init__(
        self,
        oracle: ScribeOracle,
        rpc: ReservedPeerRPC,
        store: Optional[ReservedPeerStore] = None,
    ) -> None:
        self._oracle = oracle
        self._rpc = rpc
        self._store = store or ReservedPeerStore()
        self._pending: dict[str, PendingRequest] = {}

    @property
    def store(self) -> ReservedPeerStore:
        return self._store

    def request(self, req: AdmissionRequest, at: Optional[str] = None) -> AdmissionOutcome:
        """Handle an admission request: auto-approve scribes (grant + enforce), queue
        newcomers for human approval, ignore malformed (reject)."""
        outcome = decide(req, self._oracle)
        if outcome.decision is Decision.AUTO_APPROVE:
            self._grant(req.peer_id, req.address, outcome.basis, req.multiaddr,
                        granted_by="peer-manager:auto", reason=outcome.reason, at=at)
        elif outcome.decision is Decision.QUEUE_FOR_HUMAN:
            self._pending[req.peer_id] = PendingRequest(
                req.peer_id, req.address, outcome.reason, req.multiaddr)
        return outcome

    def approve_pending(self, peer_id: str, approved_by: str, at: Optional[str] = None) -> ReservedPeer:
        """Human approval of a queued newcomer (the coordinator request-API path)."""
        pending = self._pending.pop(peer_id, None)
        if pending is None:
            raise KeyError(f"no pending request for {peer_id}")
        return self._grant(peer_id, pending.address, GrantBasis.NEWCOMER, pending.multiaddr,
                           granted_by=f"human:{approved_by}", reason="approved from queue", at=at)

    def grant_oob(self, peer_id: str, address: str, multiaddr: str, operator: str,
                  at: Optional[str] = None) -> ReservedPeer:
        """Out-of-band first-contact grant by an operator (mandatory before first sync)."""
        return self._grant(peer_id, address, GrantBasis.OOB, multiaddr,
                           granted_by=f"oob:{operator}", reason="out-of-band first contact", at=at)

    def revoke(self, peer_id: str) -> bool:
        """Remove a peer from the allow-list and from the node's reserved peers."""
        removed = self._store.revoke(peer_id)
        if removed:
            self._rpc.remove_reserved_peer(peer_id)
        self._pending.pop(peer_id, None)
        return removed

    def pending(self) -> list[PendingRequest]:
        return [self._pending[p] for p in sorted(self._pending)]

    def pending_to_json(self) -> str:
        """Snapshot the human-approval queue for persistence (survives restarts)."""
        return json.dumps([{"peer_id": p.peer_id, "address": p.address,
                            "reason": p.reason, "multiaddr": p.multiaddr}
                           for p in self.pending()], sort_keys=True)

    def restore_pending(self, text: str) -> int:
        """Restore queued newcomer requests from a `pending_to_json` snapshot. Returns the queue size."""
        for d in json.loads(text):
            self._pending[d["peer_id"]] = PendingRequest(
                peer_id=d["peer_id"], address=d["address"],
                reason=d.get("reason", ""), multiaddr=d.get("multiaddr", ""))
        return len(self._pending)

    def replay(self) -> None:
        """Re-add every allow-listed peer to the node (boot: reserved peers aren't
        file-reloadable, and there is no setReservedPeers RPC — so replay is additive)."""
        for entry in self._store.entries():
            self._rpc.add_reserved_peer(entry.multiaddr)

    def _grant(self, peer_id, address, basis, multiaddr, granted_by, reason, at) -> ReservedPeer:
        entry = self._store.grant(
            peer_id, address, basis, granted_by=granted_by,
            multiaddr=multiaddr, reason=reason, at=at,
        )
        self._rpc.add_reserved_peer(multiaddr)  # add takes a full multiaddr
        self._pending.pop(peer_id, None)  # a grant supersedes any queued request
        return entry
