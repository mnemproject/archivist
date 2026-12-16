from fastapi.testclient import TestClient

from coordinator.api import create_app
from coordinator.audit import GrantLog
from coordinator.chain import ChainGrantSubmitter, GrantResult
from coordinator.decision import GrantTarget
from coordinator.orchestrator import Coordinator
from coordinator.proof import ChallengeStore, grant_message


class FakeVerifier:
    def verify(self, address, message, signature):
        return signature == f"sig:{address}:{message}"


class FakeOracle:
    def __init__(self, scribes=()):
        self._s = set(scribes)

    def is_in_set(self, target_set, address):
        return address in self._s


class FakeReferral:
    def __init__(self, ok=()):
        self._ok = set(ok)

    def is_authorized_referrer(self, referrer):
        return referrer in self._ok


class FakeSubmitter(ChainGrantSubmitter):
    def __init__(self):
        self.grants = []

    def grant(self, target_address, target_set):
        self.grants.append((target_address, target_set))
        return GrantResult(success=True, block_hash="0xblk", error=None)


def client(scribes=(), referrers=()):
    nonces = iter([f"n{i}" for i in range(1, 99)])
    coord = Coordinator(
        challenges=ChallengeStore(FakeVerifier(), nonce_factory=lambda: next(nonces)),
        set_oracle=FakeOracle(scribes),
        referral_policy=FakeReferral(referrers),
        consent_verifier=FakeVerifier(),
        submitter=FakeSubmitter(),
        log=GrantLog(),
    )
    return TestClient(create_app(coord)), coord


def _request(c, target="5T", target_set="scribe", referral="5Ref", good_sig=True):
    ch = c.post("/challenge", json={"target_address": target}).json()["challenge"]
    gm = grant_message(target, GrantTarget(target_set))
    return c.post("/request", json={
        "target_address": target, "target_set": target_set, "requester": "5Req", "referral": referral,
        "challenge": ch, "target_signature": f"sig:{target}:{ch}" if good_sig else "bad",
        "control_key_address": "5Ctl", "control_signature": f"sig:5Ctl:{gm}",
    })


def test_referred_request_auto_grants():
    c, _ = client(referrers={"5Ref"})
    r = _request(c)
    assert r.status_code == 200
    assert r.json()["decision"] == "auto_approve"
    assert r.json()["grant"]["success"] is True


def test_newcomer_queues_then_approve_submits():
    c, _ = client()
    assert _request(c, referral=None).json()["decision"] == "needs_human"
    assert [p["target_address"] for p in c.get("/pending").json()] == ["5T"]
    a = c.post("/pending/5T/approve", json={})
    assert a.status_code == 200 and a.json()["success"] is True
    assert c.get("/pending").json() == []


def test_bad_target_signature_rejected():
    c, _ = client(referrers={"5Ref"})
    assert _request(c, good_sig=False).json()["decision"] == "reject"


def test_approve_unknown_is_404():
    c, _ = client()
    assert c.post("/pending/ghost/approve", json={}).status_code == 404


def test_reject_pending():
    c, _ = client()
    _request(c, referral=None)  # queues
    assert c.post("/pending/5T/reject").json()["rejected"] is True
    assert c.get("/pending").json() == []


def test_custodian_target_auto_grants():
    c, _ = client(referrers={"5Ref"})
    assert _request(c, target_set="custodian").json()["decision"] == "auto_approve"


def test_invalid_target_set_is_422():
    c, _ = client(referrers={"5Ref"})
    ch = c.post("/challenge", json={"target_address": "5T"}).json()["challenge"]
    r = c.post("/request", json={
        "target_address": "5T", "target_set": "banana", "requester": "5Req", "referral": "5Ref",
        "challenge": ch, "target_signature": "x", "control_key_address": "5Ctl", "control_signature": "y"})
    assert r.status_code == 422  # pydantic rejects the bad enum


def test_healthz():
    c, _ = client()
    h = c.get("/healthz").json()
    assert h["status"] == "ok" and h["pending"] == 0
