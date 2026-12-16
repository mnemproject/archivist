"""The auto-approver's decision core — PURE, import-light (no substrate), unit-tested offline.

This is the request-loop's judge step, made standing: given a pending `request` yObj, the operator's
active `decision_policy` rules, the requester's co-controlled ids, `today`, and the set of AUTO-
supported kinds, it returns one of three outcomes:

  - REJECT — a `reject` rule matched (cite its uuid). A standing "never" outranks everything.
  - AUTO   — an `allow` rule matched AND the kind is delegable AND the kind is AUTO-supported by this
             service (cite the rule uuid). This is the operator's signature-in-advance being honored.
  - ROUTE  — everything else: a policy miss (no standing rule → a human/intelligence must decide), a
             non-delegable kind, or an allow-matched-but-unsupported kind. Routes to intelligence.

It REUSES `physical.policy.match_policy` verbatim — the allowlist IS the set of active allow-rules;
matching (leash expiry, reject-beats-allow, the non-delegable wall, scope caps) is not reimplemented.
`physical.policy` imports only `physical.requests` + stdlib, so this module stays substrate-free and
the unit tests run without a node. Defense-in-depth: even if a rule somehow matched a non-delegable
kind, we assert `match_policy`'s wall and force ROUTE.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Optional

from physical.policy import match_policy, non_delegable_reason


class Outcome(str, Enum):
    AUTO = "auto"      # a matching allow-rule + delegable + AUTO-supported → fulfil autonomously
    ROUTE = "route"    # miss / non-delegable / unsupported → route to intelligence (or leave pending)
    REJECT = "reject"  # a matching reject-rule → auto-reject, citing it


@dataclass(frozen=True)
class Decision:
    outcome: Outcome
    kind: str
    rule_uuid: Optional[str]   # the cited decision_policy rule (AUTO/REJECT); None on ROUTE
    reason: str


def decide(request: dict, policies: list[dict], *, today: str,
           supported_kinds: frozenset, requester_ids: Optional[set] = None) -> Decision:
    """Decide a single pending request. PURE: no I/O, no clock (`today` is the caller's).

    `policies` = the operator's ACTIVE `decision_policy` rules (the allowlist). `supported_kinds` =
    the kinds THIS service knows how to execute autonomously (execute.py's registry). `requester_ids`
    = the requester address plus its principal's co-controlled ids (a multi-key principal shouldn't
    re-prompt per key); defaults to just the request's `requester` inside `match_policy`.
    """
    kind = request.get("kind", "")

    # Non-delegable requests ALWAYS route — never AUTO — even if a corrupted rule reached the book. This
    # covers both walls: the kind-level `NON_DELEGABLE_KINDS` tuple, and the params-level table (a
    # `deploy_service` carrying `platform="app_engine"`, whose KIND is delegable). Without the params arm the
    # request would still route — match_policy returns None — but under the misleading reason "no rule
    # matched", so the operator could not tell a missing rule from a wall. match_policy's wall already refuses
    # these; assert that and short-circuit (defense in depth).
    wall = non_delegable_reason(request)
    if wall is not None:
        assert match_policy(policies, request, today=today, requester_ids=requester_ids) is None, (
            f"non-delegable request (kind={kind!r}) matched a policy — match_policy's wall was breached")
        return Decision(Outcome.ROUTE, kind, None, wall)

    rule = match_policy(policies, request, today=today, requester_ids=requester_ids)
    if rule is None:
        return Decision(Outcome.ROUTE, kind, None,
                        "no standing decision_policy rule matched — route for a human/intelligence")

    effect = rule.get("effect")
    rule_uuid = str(rule.get("uuid")) if rule.get("uuid") is not None else None
    if effect == "reject":
        return Decision(Outcome.REJECT, kind, rule_uuid,
                        f"reject rule {rule_uuid} matched — auto-reject")

    # An allow rule matched. It is AUTO only if this service can actually execute the kind; otherwise
    # a standing approval exists but no autonomous execution path — route it (a human/intelligence
    # runs the fulfilment) rather than silently doing nothing.
    if kind not in supported_kinds:
        return Decision(Outcome.ROUTE, kind, rule_uuid,
                        f"allow rule {rule_uuid} matched but kind {kind!r} is not auto-supported — route")

    return Decision(Outcome.AUTO, kind, rule_uuid,
                    f"allow rule {rule_uuid} matched, delegable + supported — auto-fulfil")
