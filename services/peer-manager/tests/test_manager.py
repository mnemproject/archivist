import pytest

from peer_manager.admission import AdmissionRequest, Decision, GrantBasis
from peer_manager.manager import PeerManager

MA = "/ip4/10.0.0.5/tcp/30333/p2p/12D3A"  # a sample full multiaddr


class FakeOracle:
    def __init__(self, scribes):
        self._scribes = set(scribes)

    def is_scribe(self, address):
        return address in self._scribes


class FakeRPC:
    """Records the reserved-peer calls the manager makes to the node (new Protocol:
    add takes a full multiaddr, remove takes a PeerId, reserved_peers is a getter)."""

    def __init__(self, current=()):
        self.added = []     # multiaddrs
        self.removed = []   # peer ids
        self._current = list(current)

    def add_reserved_peer(self, multiaddr):
        self.added.append(multiaddr)

    def remove_reserved_peer(self, peer_id):
        self.removed.append(peer_id)

    def reserved_peers(self):
        return list(self._current)


def mgr(scribes=()):
    rpc = FakeRPC()
    return PeerManager(FakeOracle(scribes), rpc), rpc


def req(peer_id="12D3A", address="5Scribe", multiaddr=MA):
    return AdmissionRequest(peer_id=peer_id, address=address, multiaddr=multiaddr)


def test_scribe_request_auto_grants_and_enforces_with_multiaddr():
    m, rpc = mgr(scribes={"5Scribe"})
    out = m.request(req())
    assert out.decision is Decision.AUTO_APPROVE
    assert m.store.is_granted("12D3A")
    assert m.store.get("12D3A").multiaddr == MA
    assert rpc.added == [MA]  # added by multiaddr, not peer id
    assert m.pending() == []


def test_newcomer_request_queues_without_enforcing():
    m, rpc = mgr(scribes=set())
    out = m.request(req(peer_id="12D3B", address="5New"))
    assert out.decision is Decision.QUEUE_FOR_HUMAN
    assert not m.store.is_granted("12D3B")
    assert rpc.added == []
    assert [p.peer_id for p in m.pending()] == ["12D3B"]
    assert m.pending()[0].multiaddr == MA  # carried for later approval


def test_approve_pending_grants_with_carried_multiaddr():
    m, rpc = mgr(scribes=set())
    m.request(req(peer_id="12D3B", address="5New"))
    entry = m.approve_pending("12D3B", approved_by="alice")
    assert entry.basis is GrantBasis.NEWCOMER
    assert entry.granted_by == "human:alice"
    assert entry.multiaddr == MA
    assert rpc.added == [MA]
    assert m.pending() == []


def test_approve_pending_unknown_raises():
    m, _ = mgr()
    with pytest.raises(KeyError):
        m.approve_pending("nope", approved_by="alice")


def test_grant_oob_first_contact():
    m, rpc = mgr()
    entry = m.grant_oob("12D3C", "5New", "/ip4/1.2.3.4/tcp/30333/p2p/12D3C", operator="op1")
    assert entry.basis is GrantBasis.OOB
    assert entry.granted_by == "oob:op1"
    assert rpc.added == ["/ip4/1.2.3.4/tcp/30333/p2p/12D3C"]


def test_revoke_removes_from_store_and_node_by_peer_id():
    m, rpc = mgr(scribes={"5Scribe"})
    m.request(req())
    assert m.revoke("12D3A") is True
    assert not m.store.is_granted("12D3A")
    assert rpc.removed == ["12D3A"]  # removed by PeerId, not multiaddr


def test_revoke_absent_is_noop():
    m, rpc = mgr()
    assert m.revoke("ghost") is False
    assert rpc.removed == []


def test_malformed_request_rejected_no_side_effects():
    m, rpc = mgr(scribes={"5Scribe"})
    out = m.request(req(peer_id=""))
    assert out.decision is Decision.REJECT
    assert len(m.store) == 0
    assert m.pending() == []
    assert rpc.added == []


def test_replay_readds_every_allowlisted_peer():
    m, rpc = mgr(scribes={"5S1", "5S2"})
    m.request(req(peer_id="12D3C", address="5S1", multiaddr="/ip4/1.1.1.1/tcp/30333/p2p/12D3C"))
    m.request(req(peer_id="12D3A", address="5S2", multiaddr="/ip4/2.2.2.2/tcp/30333/p2p/12D3A"))
    m.grant_oob("12D3B", "5New", "/ip4/3.3.3.3/tcp/30333/p2p/12D3B", operator="op")
    rpc.added.clear()
    m.replay()
    # additive: re-adds every entry's multiaddr (store iterates sorted by peer id)
    assert rpc.added == [
        "/ip4/2.2.2.2/tcp/30333/p2p/12D3A",
        "/ip4/3.3.3.3/tcp/30333/p2p/12D3B",
        "/ip4/1.1.1.1/tcp/30333/p2p/12D3C",
    ]


def test_real_loopback_rpc_client_backs_the_manager():
    """The A3 LoopbackRpc satisfies ReservedPeerRPC and the manager drives it correctly."""
    from peer_manager.node_rpc import LoopbackRpc

    sent = []

    def transport(payload):
        sent.append(payload)
        return {"jsonrpc": "2.0", "id": payload["id"], "result": None}

    m = PeerManager(FakeOracle({"5Scribe"}), LoopbackRpc(transport=transport))
    m.request(req())  # scribe -> auto-approve -> system_addReservedPeer(multiaddr)
    assert (("system_addReservedPeer", [MA])
            in [(p["method"], p["params"]) for p in sent])
