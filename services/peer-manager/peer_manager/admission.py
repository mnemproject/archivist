"""Light-client peer admission decisions.

Per the access-layer design (chain-first archiving architecture §5): the peer-manager
admits libp2p peers to the gateway's reserved-peer list. The decision keys on the
requester's substrate address:

  - address ∈ the on-chain ScribeSetMap  -> auto-approve            (basis=scribe)
  - not a scribe                         -> queue for human approval (basis=newcomer)
  - first contact                        -> out-of-band peer-id handshake, granted
                                            manually by an operator before first sync
                                            (basis=oob)

The manager only edits a node's reserved list (network config), never a chain key, so a
compromise admits revocable reconnaissance peers — never writes or content (§5, low blast
radius). Decision is pure; enforcement (loopback RPC) and persistence are separate concerns.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Optional, Protocol


class GrantBasis(str, Enum):
    SCRIBE = "scribe"      # auto-approved: address is in the on-chain scribe set
    NEWCOMER = "newcomer"  # needs human approval via the coordinator request API
    OOB = "oob"            # out-of-band first contact, granted by an operator


class Decision(str, Enum):
    AUTO_APPROVE = "auto_approve"
    QUEUE_FOR_HUMAN = "queue_for_human"
    REJECT = "reject"


@dataclass(frozen=True)
class AdmissionRequest:
    peer_id: str          # libp2p PeerId the connection is keyed on
    address: str          # claimed substrate SS58 address of the requester
    multiaddr: str = ""   # full p2p multiaddr used to add the peer to the reserved set


@dataclass(frozen=True)
class AdmissionOutcome:
    decision: Decision
    basis: Optional[GrantBasis]
    reason: str


class ScribeOracle(Protocol):
    """Answers whether an address is in the on-chain ScribeSetMap (verified on-chain)."""

    def is_scribe(self, address: str) -> bool: ...


def decide(request: AdmissionRequest, oracle: ScribeOracle) -> AdmissionOutcome:
    """Decide admission for a peer request. Pure: no I/O, no side effects.

    Note: this assumes the requester has already proven control of `address`
    (challenge-sign). Signature verification is a separate slice.
    """
    if not request.peer_id or not request.peer_id.strip():
        return AdmissionOutcome(Decision.REJECT, None, "empty peer_id")
    if not request.address or not request.address.strip():
        return AdmissionOutcome(Decision.REJECT, None, "empty address")
    if oracle.is_scribe(request.address):
        return AdmissionOutcome(
            Decision.AUTO_APPROVE, GrantBasis.SCRIBE,
            "address is in the on-chain scribe set",
        )
    return AdmissionOutcome(
        Decision.QUEUE_FOR_HUMAN, GrantBasis.NEWCOMER,
        "address is not a scribe; needs human approval",
    )
