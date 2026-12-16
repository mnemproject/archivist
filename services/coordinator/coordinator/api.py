"""FastAPI request API for the permissions coordinator (arch §6).

Exposes the coordinator over HTTP:
  POST /challenge                       -> issue a key-control nonce for the target to sign
  POST /request                         -> verify (key-control + consent + membership + referral),
                                           decide, and auto-grant / queue / reject
  GET  /pending                         -> queued grants awaiting human approval
  POST /pending/{target}/approve        -> human approval -> sign + submit the grant
  POST /pending/{target}/reject         -> drop a queued grant
  GET  /healthz                         -> liveness + pending count

`create_app(coordinator)` is a factory so tests inject a Coordinator wired with fakes.
`live_app(...)` wires the real components (node + delegated-admin keys) — live-only.
"""
from __future__ import annotations

from typing import Optional

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from .decision import AccessRequest, GrantTarget
from .orchestrator import Coordinator, GrantProofs


class ChallengeReq(BaseModel):
    target_address: str


class GrantReq(BaseModel):
    target_address: str
    target_set: GrantTarget
    requester: str
    referral: Optional[str] = None
    challenge: str
    target_signature: str
    control_key_address: str
    control_signature: str
    at: str = ""


class ApproveReq(BaseModel):
    at: str = ""


def create_app(coordinator: Coordinator) -> FastAPI:
    app = FastAPI(title="mnem coordinator")

    @app.post("/challenge")
    def issue_challenge(body: ChallengeReq):
        return {"challenge": coordinator.issue_challenge(body.target_address)}

    @app.post("/request")
    def request_grant(body: GrantReq):
        req = AccessRequest(target_address=body.target_address, target_set=body.target_set,
                            requester=body.requester, referral=body.referral)
        proofs = GrantProofs(challenge=body.challenge, target_signature=body.target_signature,
                             control_key_address=body.control_key_address,
                             control_signature=body.control_signature)
        result = coordinator.handle(req, proofs, at=body.at)
        resp = {"decision": result.outcome.decision.value, "reason": result.outcome.reason}
        if result.grant is not None:
            resp["grant"] = {"success": result.grant.success,
                             "block_hash": result.grant.block_hash, "error": result.grant.error}
        return resp

    @app.get("/pending")
    def list_pending():
        return [{"target_address": r.target_address, "target_set": r.target_set.value,
                 "requester": r.requester, "referral": r.referral} for r in coordinator.pending()]

    @app.post("/pending/{target_address}/approve")
    def approve(target_address: str, body: ApproveReq):
        try:
            g = coordinator.approve_pending(target_address, at=body.at)
        except KeyError:
            raise HTTPException(status_code=404, detail="no pending grant for target_address")
        return {"success": g.success, "block_hash": g.block_hash, "error": g.error}

    @app.post("/pending/{target_address}/reject")
    def reject(target_address: str):
        return {"rejected": coordinator.reject_pending(target_address)}

    @app.get("/healthz")
    def healthz():
        return {"status": "ok", "pending": len(coordinator.pending())}

    return app


def live_app(ws_url: str = "ws://127.0.0.1:9944",
             scribe_admin_suri: Optional[str] = None,
             custodian_admin_suri: Optional[str] = None,
             ttl_seconds: float = 300.0):
    """Wire the real coordinator against a node (live-only — `.[live]` extra + admin keys).
    Serve with: uvicorn --factory 'coordinator.api:live_app'."""
    from .audit import GrantLog
    from .chain import connect as chain_connect
    from .proof import ChallengeStore, substrate_signature_verifier
    from .verify import ScribeReferralPolicy
    from .verify import connect as oracle_connect

    oracle = oracle_connect(ws_url)
    coord = Coordinator(
        challenges=ChallengeStore(substrate_signature_verifier(), ttl_seconds=ttl_seconds),
        set_oracle=oracle,
        referral_policy=ScribeReferralPolicy(oracle),
        consent_verifier=substrate_signature_verifier(),
        submitter=chain_connect(ws_url, scribe_admin_suri, custodian_admin_suri),
        log=GrantLog(),
    )
    return create_app(coord)
