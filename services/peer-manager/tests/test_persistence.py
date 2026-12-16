from peer_manager.admission import GrantBasis
from peer_manager.allowlist import ReservedPeerStore
from peer_manager.manager import PeerManager
from peer_manager.admission import AdmissionRequest


class FakeOracle:
    def __init__(self, scribes):
        self._s = set(scribes)

    def is_scribe(self, address):
        return address in self._s


class FakeRPC:
    def __init__(self):
        self.added = []

    def add_reserved_peer(self, multiaddr):
        self.added.append(multiaddr)

    def remove_reserved_peer(self, peer_id):
        pass

    def reserved_peers(self):
        return []


def test_store_json_roundtrip_preserves_entries():
    s = ReservedPeerStore()
    s.grant("12D3A", "5Scribe", GrantBasis.SCRIBE, granted_by="peer-manager:auto",
            multiaddr="/ip4/10.0.0.1/tcp/30333/p2p/12D3A", reason="auto", at="t1")
    s.grant("12D3B", "5New", GrantBasis.OOB, granted_by="oob:op",
            multiaddr="/ip4/10.0.0.2/tcp/30333/p2p/12D3B")
    restored = ReservedPeerStore.from_json(s.to_json())
    assert restored.peer_ids() == ["12D3A", "12D3B"]
    e = restored.get("12D3A")
    assert e.basis is GrantBasis.SCRIBE
    assert e.multiaddr == "/ip4/10.0.0.1/tcp/30333/p2p/12D3A"
    assert e.granted_by == "peer-manager:auto"
    assert e.granted_at == "t1"


def test_empty_store_roundtrip():
    assert ReservedPeerStore.from_json(ReservedPeerStore().to_json()).peer_ids() == []


def test_restored_store_replays_to_node_on_boot():
    # Simulate restart: persist, then restore into a fresh manager and replay to the node.
    s = ReservedPeerStore()
    s.grant("12D3A", "5S", GrantBasis.SCRIBE, granted_by="x", multiaddr="/ip4/1.1.1.1/tcp/30333/p2p/12D3A")
    snapshot = s.to_json()

    rpc = FakeRPC()
    mgr = PeerManager(FakeOracle({"5S"}), rpc, store=ReservedPeerStore.from_json(snapshot))
    mgr.replay()
    assert rpc.added == ["/ip4/1.1.1.1/tcp/30333/p2p/12D3A"]  # re-pushed the restored entry


def test_roundtrip_is_stable():
    s = ReservedPeerStore()
    s.grant("12D3C", "5a", GrantBasis.NEWCOMER, granted_by="human:alice", multiaddr="/p2p/12D3C")
    once = s.to_json()
    twice = ReservedPeerStore.from_json(once).to_json()
    assert once == twice


MA = "/ip4/2.2.2.2/tcp/30333/p2p/12D3B"


def test_pending_queue_survives_restart():
    m = PeerManager(FakeOracle(set()), FakeRPC())  # no scribes -> newcomer queues
    m.request(AdmissionRequest(peer_id="12D3B", address="5New", multiaddr=MA))
    fresh = PeerManager(FakeOracle(set()), FakeRPC())  # "restart"
    assert fresh.restore_pending(m.pending_to_json()) == 1
    p = fresh.pending()
    assert [x.peer_id for x in p] == ["12D3B"]
    assert p[0].multiaddr == MA


def test_restored_pending_can_be_approved():
    m = PeerManager(FakeOracle(set()), FakeRPC())
    m.request(AdmissionRequest(peer_id="12D3B", address="5New", multiaddr=MA))
    fresh_rpc = FakeRPC()
    fresh = PeerManager(FakeOracle(set()), fresh_rpc)
    fresh.restore_pending(m.pending_to_json())
    entry = fresh.approve_pending("12D3B", approved_by="alice")  # human approves the restored newcomer
    assert entry.granted_by == "human:alice"
    assert fresh_rpc.added == [MA]  # enforced with the restored multiaddr
    assert fresh.pending() == []


def test_empty_pending_roundtrip():
    m = PeerManager(FakeOracle(set()), FakeRPC())
    assert m.restore_pending(m.pending_to_json()) == 0
