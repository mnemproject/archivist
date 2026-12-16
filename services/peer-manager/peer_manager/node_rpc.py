"""Loopback JSON-RPC client for the gateway node's reserved-peer methods.

Talks JSON-RPC 2.0 to the node's **loopback** RPC (never `--rpc-external`). Faithful to the
substrate System RPC (verified against `client/rpc-api/src/system/mod.rs`):

  - system_addReservedPeer(peer: String)      -- `peer` is a FULL p2p multiaddr with PeerId,
                                                 e.g. /ip4/198.51.100.19/tcp/30333/p2p/<PeerId>
  - system_removeReservedPeer(peer_id: String)-- `peer_id` is ONLY the PeerId
  - system_reservedPeers() -> [String]        -- the current reserved set (getter)

There is no `setReservedPeers` RPC, so a full-set "replay" is done by reconciling
(`reserved_peers()` → add missing / remove stale). The transport is injectable so this is
unit-tested without a node; the default is a stdlib urllib HTTP POST (no third-party deps).
"""
from __future__ import annotations

import json
import urllib.request
from typing import Any, Callable, Optional

Transport = Callable[[dict], dict]


class JsonRpcError(RuntimeError):
    """A JSON-RPC error object returned by the node."""

    def __init__(self, error: Any):
        self.error = error
        super().__init__(f"JSON-RPC error: {error}")


class LoopbackRpc:
    def __init__(
        self,
        url: str = "http://127.0.0.1:9944",
        transport: Optional[Transport] = None,
        timeout: float = 10.0,
    ) -> None:
        self._url = url
        self._timeout = timeout
        self._transport = transport or self._http_transport
        self._id = 0

    def _http_transport(self, payload: dict) -> dict:
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            self._url, data=data, headers={"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(req, timeout=self._timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _call(self, method: str, params: list) -> Any:
        self._id += 1
        payload = {"jsonrpc": "2.0", "id": self._id, "method": method, "params": params}
        resp = self._transport(payload)
        if resp.get("error") is not None:
            raise JsonRpcError(resp["error"])
        return resp.get("result")

    def add_reserved_peer(self, multiaddr: str) -> None:
        """Add a reserved peer. `multiaddr` must be a full p2p multiaddr with PeerId."""
        self._call("system_addReservedPeer", [multiaddr])

    def remove_reserved_peer(self, peer_id: str) -> None:
        """Remove a reserved peer by PeerId only (not a multiaddr)."""
        self._call("system_removeReservedPeer", [peer_id])

    def reserved_peers(self) -> list[str]:
        """Return the node's current reserved peers."""
        return self._call("system_reservedPeers", []) or []
