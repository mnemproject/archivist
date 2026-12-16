"""FastAPI request API for the peer-manager (arch §5/§6).

Assembles the building blocks into a running service:
  POST /challenge                 -> issue a single-use nonce for (peer_id, address)
  POST /request                   -> verify challenge+signature, then decide (scribe -> auto,
                                     newcomer -> queue); 403 if key-control isn't proven
  GET  /pending                   -> queued newcomers awaiting human approval
  POST /pending/{peer_id}/approve -> human approval (coordinator path) -> grant
  POST /oob                       -> operator out-of-band first-contact grant
  POST /revoke/{peer_id}          -> remove from allow-list + node
  GET  /reserved                  -> current allow-list
  POST /replay                    -> re-push the allow-list to the node (boot)
  GET  /healthz                   -> liveness + counts

`create_app(manager, challenges)` is a factory so tests inject fakes. Kept out of the package
`__init__` so the core stays import-free of FastAPI.
"""
from __future__ import annotations

from typing import Optional

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from .admission import AdmissionRequest
from .challenge import ChallengeStore
from .manager import PeerManager
from .ratelimit import RateLimiter


class ChallengeReq(BaseModel):
    peer_id: str
    address: str


class AdmitReq(BaseModel):
    peer_id: str
    address: str
    multiaddr: str
    challenge: str
    signature: str


class ApproveReq(BaseModel):
    approved_by: str


class OobReq(BaseModel):
    peer_id: str
    address: str
    multiaddr: str
    operator: str


def create_app(manager: PeerManager, challenges: ChallengeStore,
               limiter: Optional[RateLimiter] = None) -> FastAPI:
    app = FastAPI(title="mnem peer-manager")

    @app.post("/challenge")
    def issue_challenge(body: ChallengeReq):
        return {"challenge": challenges.issue(body.peer_id, body.address)}

    @app.post("/request")
    def request_admission(body: AdmitReq):
        # Slot-limit the intake first (§5): cheap reject before any verification work.
        if limiter is not None and not limiter.allow(body.peer_id):
            raise HTTPException(status_code=429, detail="intake rate limit exceeded")
        # Prove key-control first — even queuing requires it (anti-spoof, anti-spam).
        if not challenges.verify(body.peer_id, body.address, body.challenge, body.signature):
            raise HTTPException(status_code=403, detail="challenge/signature verification failed")
        outcome = manager.request(AdmissionRequest(body.peer_id, body.address, body.multiaddr))
        return {
            "decision": outcome.decision.value,
            "basis": outcome.basis.value if outcome.basis else None,
            "reason": outcome.reason,
        }

    @app.get("/pending")
    def list_pending():
        return [
            {"peer_id": p.peer_id, "address": p.address, "multiaddr": p.multiaddr, "reason": p.reason}
            for p in manager.pending()
        ]

    @app.post("/pending/{peer_id}/approve")
    def approve(peer_id: str, body: ApproveReq):
        try:
            entry = manager.approve_pending(peer_id, approved_by=body.approved_by)
        except KeyError:
            raise HTTPException(status_code=404, detail="no pending request for peer_id")
        return {"peer_id": entry.peer_id, "basis": entry.basis.value, "granted_by": entry.granted_by}

    @app.post("/oob")
    def oob_grant(body: OobReq):
        entry = manager.grant_oob(body.peer_id, body.address, body.multiaddr, operator=body.operator)
        return {"peer_id": entry.peer_id, "basis": entry.basis.value, "granted_by": entry.granted_by}

    @app.post("/revoke/{peer_id}")
    def revoke(peer_id: str):
        return {"removed": manager.revoke(peer_id)}

    @app.get("/reserved")
    def reserved():
        return [
            {"peer_id": e.peer_id, "address": e.address, "basis": e.basis.value,
             "multiaddr": e.multiaddr, "granted_by": e.granted_by}
            for e in manager.store.entries()
        ]

    @app.post("/replay")
    def replay():
        manager.replay()
        return {"replayed": len(manager.store)}

    @app.get("/healthz")
    def healthz():
        return {"status": "ok", "reserved": len(manager.store), "pending": len(manager.pending())}

    return app


def live_app(ws_url: str = "ws://127.0.0.1:9944",
             http_url: str = "http://127.0.0.1:9944",
             ttl_seconds: float = 300.0):
    """Wire the real components against a node's loopback RPC (live-only — needs the
    `.[live]` extra + a running node). Serve with e.g.:
        uvicorn --factory 'peer_manager.api:live_app'
    """
    from .challenge import ChallengeStore, substrate_signature_verifier
    from .node_rpc import LoopbackRpc
    from .oracle import connect

    manager = PeerManager(connect(ws_url), LoopbackRpc(url=http_url))
    challenges = ChallengeStore(substrate_signature_verifier(), ttl_seconds=ttl_seconds)
    return create_app(manager, challenges)
