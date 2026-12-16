"""The automated top-up lane: how much a `top_up` request is sent, or why a human decides it instead. PURE.

A machine whose balance runs low files a `top_up` (`physical.requests._validate_top_up`): target = itself,
`amount` = the level in plancks it asks to be funded TO. Under an allow `decision_policy` rule (usually the
`seated` principal, so one rule covers every seated machine) the autoapprover funds it, within the rule's limits:

    level  = min(request.amount, rule.scope.max_amount)     the rule MUST cap the level (no cap → a human decides)
    send   = max(0, level - balance on chain now)            a duplicate ask, or one already funded, sends nothing

and before anything is sent, against the custodian's own LEDGER of payments (`autoapprover.top_up_ledger`, rows of
{requester, sent, paid_at, rule, status}), never against the request book, whose leaves every seated machine can
rewrite:

    max_cumulative_amount        REQUIRED: the rule's total sent (every requester) + send > max  → a human decides
    (cooldown_hours or max_period_amount: at least one REQUIRED, so no one machine can spend the whole budget)
    cooldown_hours               the requester was last paid less than this long ago               → a human decides
    period_days/max_period_amount  the requester's total in the window + send > max                → a human decides
    max_uses                     the rule has paid this many times already                         → a human decides
    floor (the custodian's)      the custodian's balance, less every payment not yet settled, less
                                 send, would fall below the floor (or no floor is set)             → a human decides

A request over a limit is never refused here. It is routed, and the custodian decides it in the console.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Optional

KIND = "top_up"


@dataclass(frozen=True)
class TopUpPlan:
    """`route` set: a human decides, for that reason; nothing is sent. Else send `send` plancks (0: already funded)."""
    send: int = 0
    level: int = 0
    balance: int = 0
    route: Optional[str] = None
    limits: dict = field(default_factory=dict)


def _int(v: Any) -> Optional[int]:
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    return None


def _when(v: Any) -> Optional[datetime]:
    """An ISO datetime (or date) as an aware UTC datetime; None when it is not one."""
    if not isinstance(v, str) or len(v) < 10:
        return None
    try:
        d = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def paid_rows(rows: Iterable[dict]) -> list[dict]:
    """The ledger rows that count (a positive `sent`, a readable `paid_at`): {requester, sent, paid_at, rule, status}.
    `paid_at` may be a datetime (the ledger's) or an ISO string."""
    out = []
    for r in rows or ():
        if not isinstance(r, dict):
            continue
        sent = _int(r.get("sent"))
        at = r.get("paid_at") if isinstance(r.get("paid_at"), datetime) else _when(r.get("paid_at"))
        if not sent or sent <= 0 or at is None:
            continue
        if at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        out.append({"requester": r.get("requester"), "sent": sent, "paid_at": at, "rule": r.get("rule"),
                    "status": r.get("status") or "paid"})
    return out


def plan_top_up(request: dict, rule: dict, *, balance: int, paid: Iterable[dict], now: datetime,
                purse: Optional[int] = None, floor: Optional[int] = None, same_address=None) -> TopUpPlan:
    """What to send for `request` under `rule` (the allow rule that matched it), given the requester's `balance`
    read from the chain now, the custodian ledger's `paid` rows, the custodian's own balance `purse` and its
    `floor`, and the caller's clock `now` (aware). `same_address` compares two addresses (by public key in the live
    loop); it defaults to string equality."""
    same = same_address or (lambda a, b: a == b)
    requester = request.get("requester")
    asked = _int(request.get("amount"))
    if request.get("kind") != KIND or not asked or asked <= 0:
        return TopUpPlan(route="not a top_up with a positive level to fund to")
    if request.get("target") != requester:
        return TopUpPlan(route="a top_up funds only its requester's own address")
    if not isinstance(balance, int) or isinstance(balance, bool) or balance < 0:
        return TopUpPlan(route="the requester's balance could not be read")
    scope = rule.get("scope") if isinstance(rule.get("scope"), dict) else {}
    leash = rule.get("leash") if isinstance(rule.get("leash"), dict) else {}
    cap = _int(scope.get("max_amount"))
    if not cap or cap <= 0:
        return TopUpPlan(route=f"rule {rule.get('uuid')} does not cap the level (scope.max_amount): a top_up rule "
                               f"must say how high it funds")
    level = min(asked, cap)
    send = max(0, level - balance)
    limits = {"level_cap": cap}
    if send == 0:
        return TopUpPlan(send=0, level=level, balance=balance, limits=limits)

    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    rule_uuid = rule.get("uuid")
    paid = paid_rows(paid)
    mine = [p for p in paid if isinstance(p["requester"], str) and same(p["requester"], requester)]
    under_rule = [p for p in paid if rule_uuid is not None and p["rule"] == rule_uuid]

    if not (_int(leash.get("cooldown_hours")) or 0) > 0 and _int(leash.get("max_period_amount")) is None:
        return TopUpPlan(level=level, balance=balance, limits=limits,
                         route=f"rule {rule.get('uuid')} limits no machine on its own (neither cooldown_hours nor "
                               f"max_period_amount): one machine could spend the whole budget")
    cooldown = _int(leash.get("cooldown_hours"))
    if cooldown and cooldown > 0 and mine:
        last = max(p["paid_at"] for p in mine)
        limits["cooldown_hours"] = cooldown
        if now - last < timedelta(hours=cooldown):
            return TopUpPlan(level=level, balance=balance, limits=limits,
                             route=f"cool-down: {requester} was topped up at {last.isoformat()}, less than "
                                   f"{cooldown} h ago")
    days, per_period = _int(leash.get("period_days")), _int(leash.get("max_period_amount"))
    if per_period is not None and per_period >= 0:
        window = timedelta(days=days if days and days > 0 else 30)
        in_window = sum(p["sent"] for p in mine if now - p["paid_at"] < window)
        limits.update(period_days=window.days, max_period_amount=per_period, period_sent=in_window)
        if in_window + send > per_period:
            return TopUpPlan(level=level, balance=balance, limits=limits,
                             route=f"over the per-period limit: {requester} was sent {in_window} plancks in the last "
                                   f"{window.days} days; {send} more would pass {per_period}")
    budget = _int(leash.get("max_cumulative_amount"))
    if budget is None or budget < 0:
        return TopUpPlan(level=level, balance=balance, limits=limits,
                         route=f"rule {rule.get('uuid')} has no budget (leash.max_cumulative_amount): a top_up rule "
                               f"must say how much it may send in all")
    spent = sum(p["sent"] for p in under_rule)
    limits.update(budget=budget, budget_spent=spent)
    if spent + send > budget:
        return TopUpPlan(level=level, balance=balance, limits=limits,
                         route=f"over the rule's budget: {spent} of {budget} plancks already sent; {send} more would "
                               f"pass it")
    max_uses = _int(leash.get("max_uses"))
    if max_uses is not None and len(under_rule) >= max_uses:
        return TopUpPlan(level=level, balance=balance, limits=limits,
                         route=f"the rule has paid {len(under_rule)} top-ups, its limit ({max_uses})")
    if floor is None or not isinstance(purse, int) or isinstance(purse, bool):
        return TopUpPlan(level=level, balance=balance, limits=limits,
                         route="the custodian's floor (AUTOAPPROVER_TOP_UP_FLOOR) or its own balance is not known")
    unsettled = sum(p["sent"] for p in paid if p["status"] != "paid")
    limits.update(floor=floor, purse=purse, unsettled=unsettled)
    if purse - unsettled - send < floor:
        return TopUpPlan(level=level, balance=balance, limits=limits,
                         route=f"the custodian's balance ({purse}, less {unsettled} not yet settled) would fall below "
                               f"its floor ({floor}) after sending {send}")
    return TopUpPlan(send=send, level=level, balance=balance, limits=limits)


__all__ = ["KIND", "TopUpPlan", "paid_rows", "plan_top_up"]
