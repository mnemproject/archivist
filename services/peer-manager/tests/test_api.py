from fastapi.testclient import TestClient

from peer_manager.api import create_app
from peer_manager.challenge import ChallengeStore
from peer_manager.manager import PeerManager

MA = "/ip4/10.0.0.5/tcp/30333/p2p/12D3A"


class FakeOracle:
    def __init__(self, scribes):
        self._scribes = set(scribes)

    def is_scribe(self, address):
        return address in self._scribes


class FakeRPC:
    def __init__(self):
        self.added, self.removed = [], []

    def add_reserved_peer(self, multiaddr):
        self.added.append(multiaddr)

    def remove_reserved_peer(self, peer_id):
        self.removed.append(peer_id)

    def reserved_peers(self):
        return []


class FakeVerifier:
    def verify(self, address, message, signature):
        return signature == f"sig:{address}:{message}"


def make(scribes=()):
    rpc = FakeRPC()
    mgr = PeerManager(FakeOracle(scribes), rpc)
    counter = iter(range(1, 100))
    ch = ChallengeStore(FakeVerifier(), nonce_factory=lambda: f"n{next(counter)}")
    return TestClient(create_app(mgr, ch)), mgr, rpc


def _admit(c, peer_id, address, scribe_sig=True):
    """Issue a challenge, sign it (validly unless scribe_sig=False), and request admission."""
    ch = c.post("/challenge", json={"peer_id": peer_id, "address": address}).json()["challenge"]
    sig = f"sig:{address}:{ch}" if scribe_sig else "garbage"
    return c.post("/request", json={"peer_id": peer_id, "address": address,
                                    "multiaddr": MA, "challenge": ch, "signature": sig})


def test_intake_rate_limited_429():
    from peer_manager.ratelimit import RateLimiter
    counter = iter(range(1, 99))
    mgr = PeerManager(FakeOracle({"5Scribe"}), FakeRPC())
    ch = ChallengeStore(FakeVerifier(), nonce_factory=lambda: f"n{next(counter)}")
    c = TestClient(create_app(mgr, ch, limiter=RateLimiter(capacity=1, refill_per_sec=0)))
    assert _admit(c, "12D3A", "5Scribe").status_code == 200   # first intake allowed
    assert _admit(c, "12D3A", "5Scribe").status_code == 429   # same peer -> slot-limited
    assert _admit(c, "12D3OTHER", "5Scribe").status_code == 200  # different peer -> own bucket


def test_scribe_auto_approved_and_reserved():
    c, mgr, rpc = make(scribes={"5Scribe"})
    r = _admit(c, "12D3A", "5Scribe")
    assert r.status_code == 200
    assert r.json()["decision"] == "auto_approve"
    assert r.json()["basis"] == "scribe"
    assert rpc.added == [MA]
    reserved = c.get("/reserved").json()
    assert [e["peer_id"] for e in reserved] == ["12D3A"]


def test_newcomer_queued_then_human_approved():
    c, mgr, rpc = make(scribes=set())
    r = _admit(c, "12D3B", "5New")
    assert r.json()["decision"] == "queue_for_human"
    pending = c.get("/pending").json()
    assert [p["peer_id"] for p in pending] == ["12D3B"]
    assert rpc.added == []  # not enforced until approved

    a = c.post("/pending/12D3B/approve", json={"approved_by": "alice"})
    assert a.status_code == 200
    assert a.json()["granted_by"] == "human:alice"
    assert rpc.added == [MA]
    assert c.get("/pending").json() == []


def test_invalid_signature_rejected_403():
    c, mgr, rpc = make(scribes={"5Scribe"})
    r = _admit(c, "12D3A", "5Scribe", scribe_sig=False)
    assert r.status_code == 403
    assert rpc.added == []  # never reached the manager


def test_request_without_challenge_is_403():
    c, _, _ = make(scribes={"5Scribe"})
    r = c.post("/request", json={"peer_id": "12D3A", "address": "5Scribe",
                                 "multiaddr": MA, "challenge": "nope", "signature": "x"})
    assert r.status_code == 403


def test_approve_unknown_is_404():
    c, _, _ = make()
    assert c.post("/pending/ghost/approve", json={"approved_by": "alice"}).status_code == 404


def test_oob_grant():
    c, mgr, rpc = make()
    r = c.post("/oob", json={"peer_id": "12D3C", "address": "5New", "multiaddr": MA, "operator": "op1"})
    assert r.status_code == 200
    assert r.json()["basis"] == "oob"
    assert rpc.added == [MA]


def test_revoke():
    c, mgr, rpc = make(scribes={"5Scribe"})
    _admit(c, "12D3A", "5Scribe")
    r = c.post("/revoke/12D3A")
    assert r.json()["removed"] is True
    assert rpc.removed == ["12D3A"]
    assert c.post("/revoke/12D3A").json()["removed"] is False


def test_replay_and_healthz():
    c, mgr, rpc = make(scribes={"5Scribe"})
    _admit(c, "12D3A", "5Scribe")
    rpc.added.clear()
    assert c.post("/replay").json() == {"replayed": 1}
    assert rpc.added == [MA]  # additive replay re-added the entry
    h = c.get("/healthz").json()
    assert h["status"] == "ok" and h["reserved"] == 1 and h["pending"] == 0
