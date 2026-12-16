"""The custodian's standing rule for the automated top-up lane (`physical.top_up`): author, read and withdraw it.

ONE rule covers every seated machine (`principal = "seated"`): it funds a machine that asks (`top_up`) up to a
level it caps, sending only the shortfall, within a cool-down, a per-period limit per machine and a total budget.
It is filed into the policy book the request processor reads (`AUTOAPPROVER_POLICY_BOOK_UUID` / `_CHANNEL`), which
must be a book apart from the request book (the processor refuses a money rule read from the request book), signed
by the custodian. The rule's uuid is fixed by (kind, principal), so setting it again REPLACES the one rule rather
than adding a second; the budget counts every payment ever made under that uuid (the custodian's payment ledger),
so replacing the rule does not reset what it has spent.

The lane also needs the processor's `TOP_UP_LEDGER_PATH` and `AUTOAPPROVER_TOP_UP_FLOOR`; without them every
top_up waits for the custodian.

`set_top_up_rule` is a DRY RUN unless `apply=True`: it returns the exact rule it would file, for the custodian to
read first. Nothing here sends money; the processor does, request by request, under this rule.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional

from ..registry import tool

PLANCKS_PER_MAI = 10**12


def _whole(name: str, v: Any, *, minimum: int = 1) -> Optional[int]:
    if v is None or v == "":
        return None
    if isinstance(v, bool) or isinstance(v, float):
        raise ValueError(f"{name} is a whole number, got {v!r}")
    try:
        n = int(str(v).strip())
    except (TypeError, ValueError):
        raise ValueError(f"{name} is a whole number, got {v!r}") from None
    if n < minimum:
        raise ValueError(f"{name} is at least {minimum}, got {n}")
    return n


def build_top_up_rule(*, fund_to: Any, cooldown_hours: Any = None, period_days: Any = None,
                      max_period_amount: Any = None, budget: Any = None, valid_until: Optional[str] = None,
                      created_at: Optional[str] = None) -> dict:
    """The `decision_policy` yObj for the one `seated` top_up rule. Amounts are plancks (10**12 a MAI)."""
    from physical.policy import SEATED_PRINCIPAL, build_policy  # noqa: PLC0415
    cap = _whole("fund_to", fund_to)
    if cap is None:
        raise ValueError("fund_to is required: the highest level, in plancks, the rule funds a machine to")
    leash: dict = {}
    for name, value in (("cooldown_hours", cooldown_hours), ("period_days", period_days),
                        ("max_period_amount", max_period_amount), ("max_cumulative_amount", budget)):
        n = _whole(name, value)
        if n is not None:
            leash[name] = n
    if "max_cumulative_amount" not in leash:
        raise ValueError("budget is required: the most, in plancks, the rule may send in all (every machine)")
    if "cooldown_hours" not in leash and "max_period_amount" not in leash:
        raise ValueError("set cooldown_hours or max_period_amount (or both): a rule must limit each machine on its "
                         "own, or one machine could spend the whole budget")
    if "period_days" in leash and "max_period_amount" not in leash:
        raise ValueError("period_days needs max_period_amount (what one machine may be sent in that window)")
    if valid_until:
        leash["valid_until"] = str(valid_until)
    return build_policy("top_up", SEATED_PRINCIPAL, effect="allow",
                        created_at=created_at or datetime.now(timezone.utc).date().isoformat(),
                        scope={"max_amount": cap}, leash=leash or None,
                        label=f"allow top_up for every seated machine, up to {cap / PLANCKS_PER_MAI:g} MAI")


def _policy_book(ctx: Any, book: str, channel: int) -> Any:
    from content.archiver import Archiver  # noqa: PLC0415
    from physical.inventory import PrincipalBook  # noqa: PLC0415
    raw = getattr(ctx.stack, "raw", None)
    raw = raw() if callable(raw) else (raw or ctx.stack)
    pb = PrincipalBook(Archiver(raw.book_store(book), raw.mnembook), channel_id=int(channel), book_uuid=book,
                       key=raw.key_for(book))
    for reload in (getattr(pb, "resume", None), getattr(pb, "refresh", None)):
        if reload is not None:
            reload()
    return pb


@tool("set_top_up_rule")
def set_top_up_rule(ctx: Any, *, policy_book: str, policy_channel: int, fund_to: Any = None,
                    cooldown_hours: Any = None, period_days: Any = None, max_period_amount: Any = None,
                    budget: Any = None, valid_until: Optional[str] = None, apply: bool = False) -> dict:
    """Author (or replace) the one top-up rule. A dry run unless `apply` is true."""
    rule = build_top_up_rule(fund_to=fund_to, cooldown_hours=cooldown_hours, period_days=period_days,
                             max_period_amount=max_period_amount, budget=budget, valid_until=valid_until)
    if not apply:
        return {"applied": False, "rule": rule}
    pb = _policy_book(ctx, policy_book, policy_channel)
    kuri, path = pb.file_policy(rule, signer=ctx.signer, committed_at=datetime.now(timezone.utc).isoformat())
    return {"applied": True, "rule": rule, "kuri": kuri, "path": path}


@tool("top_up_rules")
def top_up_rules(ctx: Any, *, policy_book: str, policy_channel: int) -> dict:
    """The top_up rules in the policy book (any status), as filed."""
    pb = _policy_book(ctx, policy_book, policy_channel)
    return {"rules": [r for r in pb.list_policies() if r.get("kind") == "top_up"]}


@tool("revoke_top_up_rule")
def revoke_top_up_rule(ctx: Any, *, policy_book: str, policy_channel: int, uuid: str) -> dict:
    """Withdraw a top_up rule: every later top_up then waits for the custodian."""
    pb = _policy_book(ctx, policy_book, policy_channel)
    rule = next((r for r in pb.list_policies() if r.get("uuid") == uuid), None)
    if rule is None or rule.get("kind") != "top_up":
        raise ValueError(f"no top_up rule {uuid!r} in that policy book")
    kuri, path = pb.revoke_policy(uuid, signer=ctx.signer, committed_at=datetime.now(timezone.utc).isoformat())
    return {"revoked": uuid, "kuri": kuri, "path": path}
