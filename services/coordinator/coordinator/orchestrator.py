"""The permissions coordinator: orchestrates verify -> decide -> grant + the human queue (§6).

Ties together the pieces built in G1–G4:
  - proofs (G4): target key-control (challenge-response) + control-key consent
  - membership + referral (G3): on-chain set membership, referral authority
  - decision (G1): auto / human / reject
  - chain submit (G2): sign + submit the grant via the delegated-admin key

Flow: `issue_challenge(target)` -> the target signs it; the requester files `handle(request, proofs)`
-> the coordinator gathers the four `Verification` booleans, `decide()`s, and on AUTO_APPROVE submits
the grant; on NEEDS_HUMAN queues it; on REJECT returns the reason. `approve_pending(target)` is the
human path. All collaborators are duck-typed so this is unit-tested with fakes (no node).
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Optional, Protocol

from .audit import GrantLog
from .chain import ChainGrantSubmitter, GrantResult
from .decision import AccessRequest, GrantDecision, GrantTarget, Outcome, Verification, decide
from .proof import ChallengeStore, SignatureVerifier, verify_consent
from .verify import ReferralPolicy, SetMembershipOracle


class ConsentAuthorizer(Protocol):
    """The registry side of principal-consent (§6): is `control_key_address` a CONTROL key of the
    principal that owns `target_address`? Satisfied by principal_registry.PrincipalRegistry."""

    def authorizes_grant(self, control_key_address: str, target_address: str) -> bool: ...


@dataclass(frozen=True)
class GrantProofs:
    """Signatures accompanying a request (the coordinator verifies them)."""
    challenge: str            # the nonce the coordinator issued to the target
    target_signature: str     # target's signature over `challenge` (proves key-control)
    control_key_address: str  # the principal's control-key address
    control_signature: str    # control key's signature over the canonical grant_message (consent)


@dataclass(frozen=True)
class HandleResult:
    outcome: Outcome
    grant: Optional[GrantResult]  # set only when AUTO_APPROVE (or after human approval)


class Coordinator:
    def __init__(
        self,
        *,
        challenges: ChallengeStore,
        set_oracle: SetMembershipOracle,
        referral_policy: ReferralPolicy,
        consent_verifier: SignatureVerifier,
        submitter: ChainGrantSubmitter,
        consent_authorizer: Optional[ConsentAuthorizer] = None,
        log: Optional[GrantLog] = None,
    ) -> None:
        self._challenges = challenges
        self._set_oracle = set_oracle
        self._referral = referral_policy
        self._consent_verifier = consent_verifier
        self._authorizer = consent_authorizer
        self._submitter = submitter
        self._log = log
        self._pending: dict[str, AccessRequest] = {}  # keyed on target_address

    def _record(self, request: AccessRequest, decision: str,
                grant: Optional[GrantResult], at: str) -> None:
        if self._log is None:
            return
        self._log.record(
            target_address=request.target_address, target_set=request.target_set.value,
            requester=request.requester, decision=decision,
            success=(grant.success if grant else None),
            block_hash=(grant.block_hash if grant else None), at=at)

    def issue_challenge(self, target_address: str) -> str:
        """Issue a key-control challenge for the target to sign."""
        return self._challenges.issue(target_address, target_address)

    def _verify(self, request: AccessRequest, proofs: GrantProofs) -> Verification:
        key_ok = self._challenges.verify(
            request.target_address, request.target_address, proofs.challenge, proofs.target_signature)
        # principal-consent = the control key's signature verifies AND (if a registry is wired) the
        # signer is actually a control key of the target's principal (§6 key-control != consent).
        consent_ok = verify_consent(
            request.target_address, request.target_set,
            proofs.control_key_address, proofs.control_signature, self._consent_verifier)
        if consent_ok and self._authorizer is not None:
            consent_ok = self._authorizer.authorizes_grant(
                proofs.control_key_address, request.target_address)
        in_set = self._set_oracle.is_in_set(request.target_set, request.target_address)
        ref_ok = (self._referral.is_authorized_referrer(request.referral)
                  if request.referral is not None else False)
        return Verification(key_control_proven=key_ok, principal_consent=consent_ok,
                            already_in_set=in_set, referral_valid=ref_ok)

    def handle(self, request: AccessRequest, proofs: GrantProofs, at: str = "") -> HandleResult:
        outcome = decide(request, self._verify(request, proofs))
        grant: Optional[GrantResult] = None
        if outcome.decision is GrantDecision.AUTO_APPROVE:
            grant = self._submitter.grant(request.target_address, request.target_set)
        elif outcome.decision is GrantDecision.NEEDS_HUMAN:
            self._pending[request.target_address] = request
        self._record(request, outcome.decision.value, grant, at)
        return HandleResult(outcome, grant)

    def approve_pending(self, target_address: str, at: str = "") -> GrantResult:
        """Human approval of a queued grant -> submit it (the coordinator request-API path)."""
        request = self._pending.pop(target_address, None)
        if request is None:
            raise KeyError(f"no pending grant for {target_address}")
        grant = self._submitter.grant(request.target_address, request.target_set)
        self._record(request, "human_approved", grant, at)
        return grant

    def reject_pending(self, target_address: str) -> bool:
        return self._pending.pop(target_address, None) is not None

    def pending(self) -> list[AccessRequest]:
        return [self._pending[t] for t in sorted(self._pending)]

    def pending_to_json(self) -> str:
        """Snapshot the human-approval queue for persistence (survives restarts)."""
        return json.dumps([{"target_address": r.target_address, "target_set": r.target_set.value,
                            "requester": r.requester, "referral": r.referral}
                           for r in self.pending()], sort_keys=True)

    def restore_pending(self, text: str) -> int:
        """Restore queued grants from a `pending_to_json` snapshot. Returns the queue size."""
        for d in json.loads(text):
            req = AccessRequest(target_address=d["target_address"],
                                target_set=GrantTarget(d["target_set"]),
                                requester=d["requester"], referral=d.get("referral"))
            self._pending[req.target_address] = req
        return len(self._pending)
