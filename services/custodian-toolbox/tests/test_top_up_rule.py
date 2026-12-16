"""The custodian's top-up rule tools: author (dry run, then apply), read, withdraw — over a REAL PrincipalBook (the
physical test kit), and the rule they file is the one the request processor's matcher honours."""
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_SERVICES = Path(__file__).resolve().parents[2]
for _p in (_SERVICES / "physical" / "tests", _SERVICES / "index"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))
from _invkit import ChainedMnembook, make_book  # noqa: E402

from custodian_toolbox import dispatch  # noqa: E402
from custodian_toolbox.tools import top_up as T  # noqa: E402
from physical.policy import SEATED_PRINCIPAL, match_policy  # noqa: E402
from physical.requests import build_request  # noqa: E402

M = 10**12
WHERE = {"policy_book": "INV", "policy_channel": 1}


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    book = make_book(tmp_path / "content", mnembook=ChainedMnembook())
    monkeypatch.setattr(T, "_policy_book", lambda ctx, b, ch: book)
    return SimpleNamespace(stack=None, signer="custodian")


def test_dry_run_files_nothing_and_shows_the_rule(ctx):
    out = dispatch("set_top_up_rule", ctx, {**WHERE, "fund_to": 5 * M, "cooldown_hours": 24, "period_days": 30,
                                            "max_period_amount": 20 * M, "budget": 500 * M})
    assert out["applied"] is False
    r = out["rule"]
    assert (r["kind"], r["principal"], r["effect"]) == ("top_up", SEATED_PRINCIPAL, "allow")
    assert r["scope"] == {"max_amount": 5 * M}
    assert r["leash"] == {"cooldown_hours": 24, "period_days": 30, "max_period_amount": 20 * M,
                          "max_cumulative_amount": 500 * M}
    assert dispatch("top_up_rules", ctx, WHERE)["rules"] == []


def test_apply_files_one_rule_that_the_matcher_honours_and_setting_again_replaces_it(ctx):
    dispatch("set_top_up_rule", ctx, {**WHERE, "fund_to": 5 * M, "budget": 100 * M, "cooldown_hours": 24, "apply": True})
    dispatch("set_top_up_rule", ctx, {**WHERE, "fund_to": 8 * M, "budget": 100 * M, "cooldown_hours": 24, "apply": True})
    rules = dispatch("top_up_rules", ctx, WHERE)["rules"]
    assert len(rules) == 1 and rules[0]["scope"] == {"max_amount": 8 * M}
    ask = build_request("top_up", "5M", "5M", created_at="2026-12-07", amount=8 * M, params={"balance_seen": 0})
    assert match_policy(rules, ask, today="2026-12-07", requester_ids={"5M", SEATED_PRINCIPAL}) == rules[0]
    dispatch("revoke_top_up_rule", ctx, {**WHERE, "uuid": rules[0]["uuid"]})
    revoked = dispatch("top_up_rules", ctx, WHERE)["rules"]
    assert revoked[0]["status"] == "revoked"
    assert match_policy(revoked, ask, today="2026-12-07", requester_ids={"5M", SEATED_PRINCIPAL}) is None


@pytest.mark.parametrize("params, why", [
    ({}, "fund_to is required"),
    ({"fund_to": 0}, "at least 1"),
    ({"fund_to": 1.5}, "whole number"),
    ({"fund_to": M}, "budget is required"),
    ({"fund_to": M, "budget": M}, "cooldown_hours or max_period_amount"),
    ({"fund_to": M, "budget": M, "cooldown_hours": 1, "period_days": 7}, "needs max_period_amount"),
])
def test_bad_rules_are_refused(ctx, params, why):
    with pytest.raises(ValueError, match=why):
        dispatch("set_top_up_rule", ctx, {**WHERE, **params})


def test_revoking_something_that_is_not_a_top_up_rule_is_refused(ctx):
    with pytest.raises(ValueError, match="no top_up rule"):
        dispatch("revoke_top_up_rule", ctx, {**WHERE, "uuid": "nope"})
