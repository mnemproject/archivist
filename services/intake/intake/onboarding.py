"""Custodian-side onboarding triage — the PURE core the intelligence loop runs over pulled deposits.

The loop's job per cycle: pull /pending, VERIFY each packet's self-signature on the trusted side (the
intake's word is never load-bearing), then present the verified ones to the operator for the admit
decision. Admitting a new principal is inherently a human/intelligence call — there is no decision_policy
for onboarding — so this module never auto-admits; it partitions and shapes, the operator decides, and the
live seating (sudo scribe-add + the custodian creating the principal book + the bootstrap seal) is the
gated act elsewhere.

Pure + import-light (joinpackets only) so the loop's unit tests run offline.
"""
from __future__ import annotations

from typing import Callable

from content.joinpackets import build_join_response, verify_join_request


def triage(pending: list, *, verify: Callable[[str, bytes, str], bool]) -> dict:
    """Partition pulled Packet 1s by self-signature validity. `verified` are safe to present to the
    operator (the depositor provably controls the keypair); `unverified` failed the signature check —
    a tampered or forged packet — and should be rejected, not acted on."""
    verified, unverified = [], []
    for req in pending:
        (verified if verify_join_request(req, verify=verify) else unverified).append(req)
    return {"verified": verified, "unverified": unverified}


def rejection_response(req: dict, reason: str, *, now: str, needs_info: bool = False) -> dict:
    """A join_response declining (or asking for more from) a packet — for an unverified deposit, or an
    operator decline. `needs_info` leaves the request pending so the joiner can re-deposit; otherwise it
    is a hard reject."""
    return build_join_response(req["uuid"], req["deployment"],
                               status="needs_info" if needs_info else "rejected",
                               created_at=now, reason=reason)


def acceptance_response(req: dict, *, rpc: str, genesis: str, media: str, channels: list,
                        principal_channel: int, keyring: list, first_acts: list, now: str,
                        relay_url: str = "", content_index: str = "") -> dict:
    """The join_response for an ADMITTED joiner — the hosted endpoints, the granted channels, their
    principal-book channel, the first-acts checklist, and the sealed `keyring` (Packet 2). Built ONLY
    after the live seating + seal have actually happened (the caller passes their results in); this
    module shapes the answer, it never seats or seals.

    `relay_url` (public keyless chain-relay = the operator's write/anchor path) and `content_index`
    (reads) round out the reachability set: the operator's own /whoami.yobj is SEALED, so Packet 2 is
    where they learn the endpoints on join. Optional (omitted when empty) for backward-compat."""
    return build_join_response(req["uuid"], req["deployment"], status="accepted", created_at=now,
                               rpc=rpc, genesis=genesis, media=media, channels=channels,
                               principal_channel=principal_channel, keyring=keyring,
                               first_acts=first_acts,
                               relay_url=relay_url or None, content_index=content_index or None)
