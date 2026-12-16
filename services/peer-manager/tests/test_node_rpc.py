import pytest

from peer_manager.node_rpc import JsonRpcError, LoopbackRpc

MULTIADDR = "/ip4/198.51.100.19/tcp/30333/p2p/12D3KooWPeerExample"
PEER_ID = "12D3KooWPeerExample"


class FakeTransport:
    """Records outgoing JSON-RPC payloads; returns canned results keyed by method."""

    def __init__(self, results=None, error=None):
        self.sent = []
        self._results = results or {}
        self._error = error

    def __call__(self, payload):
        self.sent.append(payload)
        if self._error is not None:
            return {"jsonrpc": "2.0", "id": payload["id"], "error": self._error}
        return {"jsonrpc": "2.0", "id": payload["id"], "result": self._results.get(payload["method"])}


def test_add_reserved_peer_sends_full_multiaddr():
    t = FakeTransport()
    LoopbackRpc(transport=t).add_reserved_peer(MULTIADDR)
    assert t.sent[0]["method"] == "system_addReservedPeer"
    assert t.sent[0]["params"] == [MULTIADDR]
    assert t.sent[0]["jsonrpc"] == "2.0"


def test_remove_reserved_peer_sends_peer_id_only():
    t = FakeTransport()
    LoopbackRpc(transport=t).remove_reserved_peer(PEER_ID)
    assert t.sent[0]["method"] == "system_removeReservedPeer"
    assert t.sent[0]["params"] == [PEER_ID]


def test_reserved_peers_returns_list():
    t = FakeTransport(results={"system_reservedPeers": [PEER_ID, "12D3KooWOther"]})
    out = LoopbackRpc(transport=t).reserved_peers()
    assert out == [PEER_ID, "12D3KooWOther"]
    assert t.sent[0]["method"] == "system_reservedPeers"
    assert t.sent[0]["params"] == []


def test_reserved_peers_none_result_is_empty_list():
    t = FakeTransport(results={})  # result is None
    assert LoopbackRpc(transport=t).reserved_peers() == []


def test_json_rpc_error_raised():
    t = FakeTransport(error={"code": -32601, "message": "Method not found"})
    rpc = LoopbackRpc(transport=t)
    with pytest.raises(JsonRpcError) as ei:
        rpc.reserved_peers()
    assert ei.value.error["code"] == -32601


def test_request_id_increments():
    t = FakeTransport()
    rpc = LoopbackRpc(transport=t)
    rpc.add_reserved_peer(MULTIADDR)
    rpc.remove_reserved_peer(PEER_ID)
    assert [p["id"] for p in t.sent] == [1, 2]
