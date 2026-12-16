"""The loopback-RPC enforcer interface: applies the allow-list to the gateway node.

The real implementation (`node_rpc.LoopbackRpc`) calls `system_addReservedPeer` (full
multiaddr) / `system_removeReservedPeer` (PeerId) / `system_reservedPeers` (getter) on the
node's **loopback** RPC (unsafe methods, allowed over loopback under `--rpc-methods=auto`;
never `--rpc-external`). There is no `setReservedPeers`, so the manager's boot `replay()` is
additive (re-add every allow-listed peer). This Protocol lets the manager be unit-tested with
a fake; `LoopbackRpc` already satisfies it.
"""
from __future__ import annotations

from typing import Protocol


class ReservedPeerRPC(Protocol):
    def add_reserved_peer(self, multiaddr: str) -> None: ...

    def remove_reserved_peer(self, peer_id: str) -> None: ...

    def reserved_peers(self) -> list[str]: ...
