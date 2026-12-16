"""The gateway's reserved-peer allow-list — the source of truth for admitted peers.

The peer-manager keeps this set and pushes it to the gateway node via loopback RPC
(`setReservedPeers` on boot; `addReservedPeer`/`removeReservedPeer` live). Reserved peers
aren't file-reloadable, so this in-memory store (later: persisted) is replayed to the node.
RPC enforcement and persistence are separate slices; this is the store + grant metadata.
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from typing import Optional

from .admission import GrantBasis


@dataclass(frozen=True)
class ReservedPeer:
    peer_id: str
    address: str
    basis: GrantBasis
    granted_by: str
    multiaddr: str = ""               # full p2p multiaddr for system_addReservedPeer
    reason: str = ""
    granted_at: Optional[str] = None  # caller-supplied timestamp; kept deterministic


class ReservedPeerStore:
    """An idempotent set of admitted peers, keyed on PeerId."""

    def __init__(self) -> None:
        self._peers: dict[str, ReservedPeer] = {}

    def grant(
        self,
        peer_id: str,
        address: str,
        basis: GrantBasis | str,
        granted_by: str,
        multiaddr: str = "",
        reason: str = "",
        at: Optional[str] = None,
    ) -> ReservedPeer:
        if not peer_id or not peer_id.strip():
            raise ValueError("peer_id required")
        entry = ReservedPeer(
            peer_id=peer_id,
            address=address,
            basis=GrantBasis(basis),
            granted_by=granted_by,
            multiaddr=multiaddr,
            reason=reason,
            granted_at=at,
        )
        self._peers[peer_id] = entry  # idempotent: re-granting updates the entry
        return entry

    def revoke(self, peer_id: str) -> bool:
        """Remove a peer. Returns True if it was present (revocation is then replayed
        to the node via removeReservedPeer)."""
        return self._peers.pop(peer_id, None) is not None

    def is_granted(self, peer_id: str) -> bool:
        return peer_id in self._peers

    def get(self, peer_id: str) -> Optional[ReservedPeer]:
        return self._peers.get(peer_id)

    def peer_ids(self) -> list[str]:
        """The exact PeerId set to push via setReservedPeers (sorted for determinism)."""
        return sorted(self._peers)

    def entries(self) -> list[ReservedPeer]:
        return [self._peers[p] for p in sorted(self._peers)]

    def __len__(self) -> int:
        return len(self._peers)

    def __contains__(self, peer_id: object) -> bool:
        return peer_id in self._peers

    def to_json(self) -> str:
        """Serialise the allow-list for persistence (survives restarts; replay() re-pushes it)."""
        return json.dumps([{**asdict(e), "basis": e.basis.value} for e in self.entries()],
                          sort_keys=True)

    @classmethod
    def from_json(cls, text: str) -> "ReservedPeerStore":
        store = cls()
        for d in json.loads(text):
            store.grant(d["peer_id"], d["address"], d["basis"], granted_by=d["granted_by"],
                        multiaddr=d.get("multiaddr", ""), reason=d.get("reason", ""),
                        at=d.get("granted_at"))
        return store
