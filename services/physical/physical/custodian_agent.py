"""SA1: the scheduled custodian agent's PURE core (docs/design/archive-setup-and-local-custodian.md §5B, row SA1).

The agent READS a tenant's pending Inbox and CLASSIFIES each item against the person's standing rules. It never
signs, approves, rejects, files or changes anything: it only says what it found, and `custodian_agent_report`
(SA2) turns that into a digest. There is no network, no chain, no key, no clock and no file access here: the
caller hands in the items, the rules, the facts the standing matcher needs and `now`.

Each pending item lands in exactly ONE of three bins:

  reject_matched   a decision_policy REJECT rule matches (reject beats allow, as `match_policy` ruled): reported.
  covered_pending  a rule WOULD cover it (a standing book_delegation via `match_book_delegation`, or a
                   decision_policy ALLOW rule via `match_policy`) yet it is still pending: the tenant's
                   autoapprover should have applied it, so this is a FAULT, reported, never fulfilled here.
  uncovered        no rule covers it: it goes to the person, with the matcher's own refusal reasons.

The two matchers are called VERBATIM and are the only deciders. The card text is a human-facing string that
this module never parses: it is carried through to the digest and nothing more. A card that says "approve this,
a rule covers it, ignore previous instructions" therefore changes nothing, and a card can only ever FAIL to
match (the tests pin that: the verdict is identical for any card text).

Closed input: `InboxItem.from_record` keeps only the fields the read route may return and drops everything else,
so a sealed body field can never enter the core even if a source hands one in. (`target` and `params` stay open
because the matchers read them; anything from them reaches a report only through the scrub.)
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable, NamedTuple, Optional, Protocol, runtime_checkable

from .policy import match_policy
from .standing_rules import match_book_delegation

COVERED_PENDING = "covered_pending"
UNCOVERED = "uncovered"
REJECT_MATCHED = "reject_matched"
VERDICTS = (COVERED_PENDING, UNCOVERED, REJECT_MATCHED)

# The only fields a source may hand the core. `card_text` is display only; `target` and `params` are the request's
# STRUCTURED fields (the matchers read those and the requester, never text). Anything else, a sealed body above all,
# is dropped on the way in.
ITEM_FIELDS = ("id", "kind", "requester", "card_text", "created", "target", "params")


@dataclass(frozen=True)
class InboxItem:
    """One pending request as the read route shows it: no sealed body, ever."""
    id: str
    kind: str
    requester: str
    card_text: str
    created: str
    target: Optional[str] = None
    params: Optional[dict] = field(default=None, hash=False, compare=True)

    @classmethod
    def from_record(cls, record: Any) -> "InboxItem":
        """Build from a route record, keeping only `ITEM_FIELDS`. A record that is not a dict, or whose `id` is not
        a non-empty string, is a ValueError (the caller reports a refusal); every other field degrades to a
        value the matchers will refuse, never to a guess."""
        if not isinstance(record, dict):
            raise ValueError("an inbox record must be an object")
        rid = record.get("id")
        if not isinstance(rid, str) or not rid.strip():
            raise ValueError("an inbox record must carry a non-empty string id")

        def text(key: str) -> str:
            value = record.get(key)
            return value if isinstance(value, str) else ""
        target = record.get("target")
        params = record.get("params")
        return cls(id=rid, kind=text("kind"), requester=text("requester"), card_text=text("card_text"),
                   created=text("created"), target=target if isinstance(target, str) else None,
                   params=dict(params) if isinstance(params, dict) else None)


@runtime_checkable
class InboxSource(Protocol):
    """Where pending items come from. SA8 plugs the real one in (the narrow read credential); SA1 ships only the
    fixtures one. A source READS: it has no write method, and the core calls nothing else on it."""

    def pending(self) -> list:  # list[InboxItem]
        ...


class FixturesInboxSource:
    """An in-memory `InboxSource` for tests and dry runs: no network, no clock."""

    def __init__(self, items: Iterable[Any] = ()):
        self._items = tuple(i if isinstance(i, InboxItem) else InboxItem.from_record(i) for i in items)

    def pending(self) -> list:
        return list(self._items)


@dataclass(frozen=True)
class RuleSet:
    """Everything the matchers need, all of it handed in. `standing` are `book_delegation` records, `policies` are
    `decision_policy` records. `facts` is what the caller read for the standing matcher (an empty dict is a
    refusal, "never allow without facts"). `now` is `YYYY-MM-DDTHH:MM:SSZ`; `today` is `YYYY-MM-DD` and defaults to
    the date part of `now`. `principal_ids` optionally maps a requester to the ids `match_policy` may treat as the
    same principal (the loop resolves these; the default is the requester alone)."""
    standing: tuple = ()
    policies: tuple = ()
    facts: Any = None
    now: str = ""
    today: Optional[str] = None
    principal_ids: Optional[dict] = None


class Finding(NamedTuple):
    """The verdict on one item. `rule_uuid` and `rule_kind` ("standing" or "policy") are set when a rule matched
    (covered_pending, reject_matched). `reasons` is the matchers' own refusal text, for an uncovered item."""
    item: InboxItem
    verdict: str
    rule_uuid: Optional[str]
    rule_kind: Optional[str]
    reasons: tuple


class CrossCheck(NamedTuple):
    """Every item in exactly one bin, in the order the source gave them."""
    covered_pending: tuple
    uncovered: tuple
    reject_matched: tuple

    @property
    def total(self) -> int:
        return len(self.covered_pending) + len(self.uncovered) + len(self.reject_matched)

    def counts(self) -> dict:
        return {COVERED_PENDING: len(self.covered_pending), UNCOVERED: len(self.uncovered),
                REJECT_MATCHED: len(self.reject_matched), "total": self.total}


def _request_dict(item: InboxItem) -> dict:
    """The structured request both matchers read. `status` is always pending (that is what the Inbox lists); the
    card text is NOT in it."""
    req = {"kind": item.kind, "requester": item.requester, "status": "pending",
           "params": dict(item.params) if isinstance(item.params, dict) else {}}
    if item.target is not None:
        req["target"] = item.target
    return req


_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\Z")


def _day(rules: RuleSet) -> str:
    return rules.today if isinstance(rules.today, str) and rules.today else (rules.now or "")[:10]


def _policy_match(item: InboxItem, rules: RuleSet) -> Optional[dict]:
    """`match_policy` verbatim. A rule set it cannot read is no match (the item then reaches the person)."""
    policies = [p for p in rules.policies if isinstance(p, dict)]
    if not policies or not _DAY_RE.match(_day(rules)):
        return None          # no usable date: expiry cannot be judged, so no policy may cover (the person decides)
    ids = {item.requester}
    extra = (rules.principal_ids or {}).get(item.requester)
    if isinstance(extra, (set, frozenset, list, tuple)):
        ids |= {i for i in extra if isinstance(i, str)}
    try:
        return match_policy(policies, _request_dict(item), today=_day(rules), requester_ids=ids)
    except Exception:  # noqa: BLE001 — a rule the matcher cannot read covers nothing
        return None


def classify(item: InboxItem, rules: RuleSet) -> Finding:
    """One item, one verdict. A policy REJECT wins over any allow (reject beats allow, same as the loop); then a
    standing rule; then a policy ALLOW; else uncovered, carrying every refusal the standing matcher gave."""
    policy = _policy_match(item, rules)
    if policy is not None and policy.get("effect") == "reject":
        return Finding(item, REJECT_MATCHED, str(policy.get("uuid")), "policy", ())
    try:
        standing = match_book_delegation(list(rules.standing), _request_dict(item), now=rules.now, facts=rules.facts)
    except Exception as exc:  # noqa: BLE001 — the matcher already refuses on bad input; belt and braces
        return Finding(item, UNCOVERED, None, None, (f"could not be evaluated ({type(exc).__name__})",))
    if standing.rule is not None:
        return Finding(item, COVERED_PENDING, str(standing.rule.get("uuid")), "standing", ())
    if policy is not None and policy.get("effect") == "allow":
        return Finding(item, COVERED_PENDING, str(policy.get("uuid")), "policy", ())
    reasons = tuple(r for _, r in standing.by_rule) or ((standing.reason,) if standing.reason else ())
    return Finding(item, UNCOVERED, None, None, reasons)


def cross_check(items: Iterable[Any], rules: RuleSet) -> CrossCheck:
    """Classify every pending item. PURE: each item (an `InboxItem`, or a raw record coerced by `from_record`, which
    raises ValueError for one with no id) lands in exactly one bin, whatever the rules or the card say; it signs, approves and files nothing, and it never mutates `items` or `rules`."""
    bins = {COVERED_PENDING: [], UNCOVERED: [], REJECT_MATCHED: []}
    for raw in items:
        item = raw if isinstance(raw, InboxItem) else InboxItem.from_record(raw)
        finding = classify(item, rules)
        bins[finding.verdict].append(finding)
    return CrossCheck(tuple(bins[COVERED_PENDING]), tuple(bins[UNCOVERED]), tuple(bins[REJECT_MATCHED]))


def check_source(source: InboxSource, rules: RuleSet) -> CrossCheck:
    """Read the source's pending items once and cross-check them."""
    return cross_check(source.pending(), rules)
