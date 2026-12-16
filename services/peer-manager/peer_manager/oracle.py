"""Chain-backed ScribeOracle: is an address in the on-chain ScribeSetMap?

The peer-manager auto-approves a peer iff its address is a scribe (arch §5). This reads
`Metarium.ScribeSetMap(address)` — a `StorageMap<AccountId, bool, ValueQuery>`, so an absent
key decodes to the default `False`.

The oracle is **duck-typed** over a client exposing `query(module, storage, params) -> result`
(the `substrate-interface` API), so unit tests inject a fake — no library, no node. `connect()`
builds a real client lazily (live-only). The peer-manager co-locates on the gateway and reads
its own node over loopback; the gateway node is trusted infra, so a loopback query is fine.
"""
from __future__ import annotations

from typing import Any, Protocol


class ScribeQuery(Protocol):
    def query(self, module: str, storage_function: str, params: list) -> Any: ...


class ChainScribeOracle:
    """Implements admission.ScribeOracle by querying the chain."""

    MODULE = "Metarium"
    STORAGE = "ScribeSetMap"

    def __init__(self, client: ScribeQuery):
        self._client = client

    def is_scribe(self, address: str) -> bool:
        result = self._client.query(self.MODULE, self.STORAGE, [address])
        value = getattr(result, "value", result)
        return bool(value) if value is not None else False  # ValueQuery default = False


def connect(url: str = "ws://127.0.0.1:9944") -> ChainScribeOracle:
    """Build a live oracle against a node's loopback RPC. Lazy import so the heavy
    `substrate-interface` dep is only required when actually connecting (live test)."""
    from mnembook.client import dial_substrate  # noqa: PLC0415 (intentionally lazy)

    # Dial through the stale-socket armor, never a bare SubstrateInterface: the oracle this returns is
    # held for the process lifetime by `peer_manager.api:live_app`, and one idle-dropped websocket would
    # wedge every later scribe read permanently (see `mnembook.client.dial_substrate`).
    return ChainScribeOracle(dial_substrate(url))
