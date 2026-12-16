"""The `top_up` kind (the automated top-up lane): its closed shape, the `seated` rule that covers it, and the pure
planner (`physical.top_up.plan_top_up`) that decides what is sent or why a human decides it instead."""
from datetime import datetime, timedelta, timezone

import pytest

from physical.policy import (DECISION_POLICY_LOCAL_TYPE, NON_DELEGABLE_KINDS, SEATED_PRINCIPAL, build_policy,
                             match_policy)
from physical.requests import REQUEST_KINDS, REQUEST_LOCAL_TYPE, build_request
from physical.top_up import paid_rows, plan_top_up

M = 10**12
ME = "5Machine"
OTHER = "5Other"
NOW = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)


def _ask(amount=5 * M, seen=1 * M, requester=ME, **kw):
    params = {"balance_seen": seen, **kw}
    return build_request("top_up", requester, requester, created_at="2026-12-07", amount=amount, params=params)


def _rule(cap=5 * M, uuid="rule-1", **leash):
    leash.setdefault("max_cumulative_amount", 1000 * M)
    if "cooldown_hours" not in leash and "max_period_amount" not in leash:
        leash["max_period_amount"] = 1000 * M
    leash = {k: v for k, v in leash.items() if v is not None}
    return build_policy("top_up", SEATED_PRINCIPAL, effect="allow", created_at="2026-12-01",
                        scope={"max_amount": cap}, leash=leash or None, uuid=uuid)


def _paid(sent, hours_ago, requester=ME, rule="rule-1", status="paid"):
    """One row of the custodian's ledger (`autoapprover.top_up_ledger`)."""
    return {"requester": requester, "sent": sent, "paid_at": NOW - timedelta(hours=hours_ago), "rule": rule,
            "status": status}


def plan(ask, rule, *, balance, history=(), purse=10**6 * M, floor=0):
    return plan_top_up(ask, rule, balance=balance, paid=history, now=NOW, purse=purse, floor=floor)


# ---- the kind ---------------------------------------------------------------------------------------------------

def test_top_up_is_a_delegable_kind_in_both_vocabularies():
    assert "top_up" in REQUEST_KINDS and "top_up" not in NON_DELEGABLE_KINDS
    assert "top_up" in REQUEST_LOCAL_TYPE["schema"]["properties"]["kind"]["x:enum"]
    assert "top_up" in DECISION_POLICY_LOCAL_TYPE["schema"]["properties"]["kind"]["x:enum"]
    leash = DECISION_POLICY_LOCAL_TYPE["schema"]["properties"]["leash"]["properties"]
    assert {"period_days", "max_period_amount", "cooldown_hours"} <= set(leash)


def test_a_well_formed_top_up_builds():
    r = _ask(reason="the room's balance watch")
    assert r["kind"] == "top_up" and r["target"] == ME and r["amount"] == 5 * M
    assert r["params"] == {"balance_seen": 1 * M, "reason": "the room's balance watch"}


@pytest.mark.parametrize("change, said", [
    (dict(target=OTHER), "only for its own balance"),
    (dict(amount=None), "positive whole number"),
    (dict(amount=0), "positive whole number"),
    (dict(params={"balance_seen": 1}), None),
    (dict(params={"balance_seen": 1, "fund_to": 9}), "unknown field"),
    (dict(params={"balance_seen": -1}), "balance_seen"),
    (dict(params={"balance_seen": True}), "balance_seen"),
    (dict(params={"balance_seen": 5 * M}), "above the balance"),
    (dict(params={"balance_seen": 1, "reason": "x" * 501}), "reason"),
    (dict(params=None), "params is an object"),
])
def test_the_closed_shape(change, said):
    base = dict(kind="top_up", target=ME, requester=ME, created_at="2026-12-07", amount=5 * M,
                params={"balance_seen": 1})
    base.update(change)
    kind, target, requester = base.pop("kind"), base.pop("target"), base.pop("requester")
    if said is None:
        build_request(kind, target, requester, **base)
        return
    with pytest.raises(ValueError, match=said):
        build_request(kind, target, requester, **base)


def test_the_seated_principal_may_cover_top_up_and_still_no_other_money_kind():
    rule = _rule()
    assert match_policy([rule], _ask(), today="2026-12-07", requester_ids={ME, SEATED_PRINCIPAL}) == rule
    # without the processor's `seated` token the rule does not match
    assert match_policy([rule], _ask(), today="2026-12-07", requester_ids={ME}) is None
    with pytest.raises(ValueError, match="seated"):
        build_policy("grant_balance", SEATED_PRINCIPAL, effect="allow", created_at="2026-12-01")


def test_a_level_above_the_rules_cap_is_not_matched():
    assert match_policy([_rule(cap=5 * M)], _ask(amount=6 * M), today="2026-12-07",
                        requester_ids={ME, SEATED_PRINCIPAL}) is None


# ---- the planner ------------------------------------------------------------------------------------------------

def test_sends_only_the_shortfall_to_the_level():
    p = plan(_ask(amount=5 * M), _rule(), balance=1 * M)
    assert p.route is None and p.send == 4 * M and p.level == 5 * M


def test_the_rule_cap_wins_over_a_higher_ask():
    p = plan(_ask(amount=9 * M, seen=0), _rule(cap=5 * M), balance=2 * M)
    assert p.send == 3 * M and p.level == 5 * M


def test_already_funded_sends_nothing():
    """A duplicate ask, or one the chain has already answered, pays nothing."""
    p = plan(_ask(), _rule(), balance=7 * M)
    assert p.route is None and p.send == 0


def test_a_rule_without_a_cap_routes():
    rule = build_policy("top_up", SEATED_PRINCIPAL, effect="allow", created_at="2026-12-01", uuid="r")
    assert "max_amount" in plan(_ask(), rule, balance=0).route


def test_cooldown_routes_until_it_has_passed():
    rule = _rule(cooldown_hours=24)
    assert "cool-down" in plan(_ask(), rule, balance=0, history=[_paid(M, 3)]).route
    assert plan(_ask(), rule, balance=0, history=[_paid(M, 25)]).route is None
    # another machine's payment does not hold this one back
    assert plan(_ask(), rule, balance=0, history=[_paid(M, 3, requester=OTHER)]).route is None


def test_per_period_limit():
    rule = _rule(period_days=30, max_period_amount=10 * M)
    hist = [_paid(4 * M, 24 * 5), _paid(3 * M, 24 * 20), _paid(9 * M, 24 * 40)]   # 7 M inside the window
    assert plan(_ask(), rule, balance=2 * M, history=hist).route is None   # 7 + 3 = 10
    p = plan(_ask(), rule, balance=1 * M, history=hist)                   # 7 + 4 = 11
    assert "per-period" in p.route and p.send == 0


def test_budget_counts_every_requester_under_the_rule():
    rule = _rule(max_cumulative_amount=10 * M)
    hist = [_paid(4 * M, 100, requester=OTHER), _paid(4 * M, 200), _paid(9 * M, 1, rule="another-rule")]
    assert plan(_ask(), rule, balance=3 * M, history=hist).route is None     # 8 + 2
    assert "budget" in plan(_ask(), rule, balance=2 * M, history=hist).route  # 8 + 3


def test_max_uses():
    rule = _rule(max_uses=2)
    hist = [_paid(M, 100, requester=OTHER), _paid(M, 200)]
    assert "limit (2)" in plan(_ask(), rule, balance=0, history=hist).route


def test_only_rows_with_a_positive_sent_and_a_time_count():
    rows = paid_rows([
        _paid(M, 1),
        {**_paid(M, 4), "sent": 0},
        {**_paid(M, 5), "paid_at": None},
        {**_paid(M, 6), "paid_at": (NOW - timedelta(hours=6)).isoformat()},       # an ISO string reads too
    ])
    assert [r["sent"] for r in rows] == [M, M]


def test_a_rule_without_a_budget_routes():
    assert "budget" in plan(_ask(), _rule(max_cumulative_amount=None), balance=0).route


def test_a_rule_that_limits_no_machine_on_its_own_routes():
    rule = _rule(max_period_amount=None, cooldown_hours=None)
    assert "limits no machine" in plan(_ask(), rule, balance=0).route


def test_the_custodian_floor():
    assert "floor" in plan(_ask(), _rule(), balance=M, floor=None).route              # no floor set: route
    assert "floor" in plan(_ask(), _rule(), balance=M, purse=None, floor=0).route    # purse unread: route
    assert plan(_ask(), _rule(), balance=M, purse=14 * M, floor=10 * M).route is None  # 14 - 4 = 10
    assert "floor" in plan(_ask(), _rule(), balance=M, purse=13 * M, floor=10 * M).route
    # a payment reserved and not yet settled is already out of the purse
    held = [_paid(2 * M, 1, requester=OTHER, status="reserved")]
    assert "floor" in plan(_ask(), _rule(), balance=M, history=held, purse=15 * M, floor=10 * M).route


def test_unreadable_balance_and_foreign_target_route():
    assert plan(_ask(), _rule(), balance=None).route
    ask = dict(_ask(), target=OTHER)
    assert "own address" in plan(ask, _rule(), balance=0).route
