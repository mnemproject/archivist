"""Grant-decision core for the permissions coordinator (arch §6).

The coordinator is a server holding a delegated-admin key (`ScribeAdmin` / `CustodianAdmin`,
built in chain slices 1–2). It receives an `AccessRequest` to add a target address to the
scribe or custodian set, verifies it, and decides: auto-grant, queue for human, or reject.
When it auto-grants it signs + submits `force_add_node_to_scribe_set` /
`force_add_node_to_custodian_set` (the chain-submit + API are later slices).

§6 makes two separations load-bearing — this decision enforces both:
  - key-control != principal-consent: holding *a* key for an address proves control
    (challenge-sign), but a principal-level grant also needs a countersignature from one of
    the principal's **control** keys. Both are required.
  - referral gate: an unreferred newcomer is never auto-granted — it queues for a human.

Decision is PURE: it consumes verification *results* (booleans gathered upstream) and the
request, and returns an outcome. The verifiers (challenge-sign, countersignature, on-chain
set membership, referral authority) are separate slices, kept duck-typed like the peer-manager.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Optional


class GrantTarget(str, Enum):
    SCRIBE = "scribe"        # -> force_add_node_to_scribe_set (ScribeAdmin)
    CUSTODIAN = "custodian"  # -> force_add_node_to_custodian_set (CustodianAdmin)


class GrantDecision(str, Enum):
    AUTO_APPROVE = "auto_approve"
    NEEDS_HUMAN = "needs_human"
    REJECT = "reject"


@dataclass(frozen=True)
class AccessRequest:
    target_address: str            # the address to admit to the set
    target_set: GrantTarget
    requester: str                 # who filed the request
    referral: Optional[str] = None  # referrer identity/address, if any


@dataclass(frozen=True)
class Verification:
    """Results of the upstream verification steps (gathered by separate verifiers)."""
    key_control_proven: bool   # target challenge-signed -> holds a key for target_address
    principal_consent: bool    # countersigned by one of the principal's CONTROL keys (§6)
    already_in_set: bool       # target already in the scribe/custodian set (on-chain)
    referral_valid: bool       # the referrer is an authorized referrer (e.g. an existing scribe)


@dataclass(frozen=True)
class Outcome:
    decision: GrantDecision
    reason: str


def decide(request: AccessRequest, v: Verification) -> Outcome:
    """Decide a grant. Pure: no I/O. Rejections short-circuit in security order."""
    if not request.target_address or not request.target_address.strip():
        return Outcome(GrantDecision.REJECT, "empty target_address")
    if not v.key_control_proven:
        return Outcome(GrantDecision.REJECT, "key control not proven (challenge-sign failed)")
    if not v.principal_consent:
        return Outcome(GrantDecision.REJECT,
                       "principal consent missing (no control-key countersignature)")
    if v.already_in_set:
        return Outcome(GrantDecision.REJECT, "target already in the set")
    if request.referral is not None and v.referral_valid:
        return Outcome(GrantDecision.AUTO_APPROVE, "verified referral; auto-grant")
    if request.referral is not None and not v.referral_valid:
        return Outcome(GrantDecision.REJECT, "referral provided but not from an authorized referrer")
    return Outcome(GrantDecision.NEEDS_HUMAN, "no referral; needs human approval")
