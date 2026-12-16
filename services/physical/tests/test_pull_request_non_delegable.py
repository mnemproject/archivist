"""`pull_request` is NON-DELEGABLE — no standing rule can auto-merge a proposal (docs/kilai-pr-design.md §8).

READ THIS BEFORE EDITING. Every expectation is HARD-CODED, never read from the module under test — a test
that derives its expected value from the code it guards moves in lockstep with a regression and can never go
red (the rule `tests/test_book_local_type_golden.py` states for the golden snapshot, and
`test_connect_book.py` restates for this wall). So `assert "pull_request" in NON_DELEGABLE_KINDS` is the pin;
`assert kind in NON_DELEGABLE_KINDS` for a `kind` sourced from the module would not be.

WHY THIS KIND IS WALLED, since it fails the usual test. A pull_request is not destructive and not
blast-radius-asymmetric — a merge makes new history, and kilai forbids rewriting the old (an unmerged tip
stays filed forever, and every prior anchored root still holds the old refs). It is walled for `discover`'s
reason instead: a standing rule over it would be MEANINGLESS. A decision_policy rule expresses WHO and HOW
MUCH; a merge decision turns on IS THIS DIFF RIGHT, which no rule can say. "Always allow pull_request from
X" can only mean "merge whatever X proposes, sight unseen" — consent to an unbounded sequence of acts whose
content does not exist yet — and the leash cannot help, because `max_uses` bounds how many merges fire, not
what any of them contains.

THE STATE THIS CLOSED, which is the sharper half. `pull_request` was in `REQUEST_KINDS` and in NEITHER wall,
so it sat in decision_policy's derived `kind` x:enum and `build_policy` authored a rule for it happily —
while the autoapprover's executor cannot execute the kind at all (`SUPPORTED_KINDS`). The rule validated,
filed, and then silently never fired. That is the exact state `_refuse_non_delegable_scope` calls out ("a
rule the operator believes is live but that can never fire is worse than an error"), reached from the
AUTHORING side, which no executor guards. Note the asymmetry with `connect_book`: there, membership in the
tuple was the wall and the `SUPPORTED_KINDS` omission was a weaker second line. Here the omission was not
load-bearing at all — it was the thing that made the rule silent instead of dangerous.

WHAT EACH PROPERTY IS PINNED BY, AND THE MUTATION THAT PROVES IT (each verified red by hand):

  1. WALLED AT THE KIND   `test_pull_request_is_explicitly_in_the_non_delegable_list`
                          mutation: delete "pull_request" from `physical.policy.NON_DELEGABLE_KINDS` -> RED.
  2. PREDICATE AGREES     `test_pull_request_is_non_delegable_through_the_single_predicate`
                          mutation: make `is_non_delegable` consult only `NON_DELEGABLE_PARAMS` -> RED.
                          Tuple membership is only a wall if the predicate every caller reads honours it.
  3. UNAUTHORABLE         `test_no_standing_rule_can_be_authored_for_a_pull_request`
                          mutation: drop the `NON_DELEGABLE_KINDS` check in `build_policy` -> RED.
  4. UNMATCHABLE          `test_a_hand_built_pull_request_rule_never_matches`
                          mutation: drop the kind check in `match_policy` -> RED. Defence in depth: the
                          policy area is just yObjs and `x:enum` is an unenforced hint, so a rule dict can
                          reach the book without passing `build_policy`.
  5. OUT OF THE VOCAB     `test_the_authorable_kind_vocabulary_no_longer_offers_pull_request`
                          mutation: revert the tuple -> RED. This is the OFFER, distinct from the four walls
                          above: a console reading the type doc must not present the checkbox at all.

The `$version` bump is pinned in `tests/test_book_local_type_golden.py` (the row moved 1.1.0 -> 1.2.0 and
dropped the member). It is asserted there rather than here because that guard is the one that can see a
vocabulary change at an unmoved version, and duplicating it here would be a second copy to drift.

The autoapprover half — absence from `SUPPORTED_KINDS` — is NOT asserted here: `autoapprover` is not on the
physical test venv's path, so the `importorskip` idiom would SKIP, and a skipped assertion is an unpinned
property that merely looks pinned (test_connect_book.py's note, same trap). It is pinned for real, where
both packages import, at
`tests/test_pull_request_governance.py::test_pull_request_is_never_on_the_auto_approver_allowlist`.
"""
import pytest

# NO sys.path inserts. The conftest + pyproject `pythonpath=["."]` already resolve `physical.*`, and the
# first draft's inserts put `services/physical/physical/` itself on the path — which SHADOWS the top-level
# `requests` library process-wide, so any later `import requests` in this venv (e.g. `autoapprover.api`
# lazily does) resolves to `physical/requests.py` and dies on its relative imports. `test_connect_book.py`,
# this file's cited model, has none either.
from physical.policy import (NON_DELEGABLE_KINDS, DECISION_POLICY_LOCAL_TYPE, build_policy,  # noqa: E402
                             is_non_delegable, match_policy, non_delegable_reason)
from physical.requests import REQUEST_KINDS  # noqa: E402

REPO_BOOK = "5b12f7ba-0000-0000-0000-000000000017"
TIP = "blake3://" + "ab" * 32


def _request(**over):
    """A pull_request as the contributor files it: the target is the CODE BOOK, and `params` names the
    proposal tip the merger would advance `main` to."""
    req = {"kind": "pull_request", "target": REPO_BOOK, "requester": "5Contributor",
           "status": "pending", "created_at": "2026-08-22T10:00:00Z",
           "params": {"pr_number": 1, "lane": "branch", "branch": "feat-notes", "to_commit_kuri": TIP}}
    req.update(over)
    return req


# =====================================================================================================
# 1 + 2 — the wall, and the predicate that has to agree with it
# =====================================================================================================

def test_pull_request_is_explicitly_in_the_non_delegable_list():
    """THE PIN. Mutation: remove "pull_request" from `physical.policy.NON_DELEGABLE_KINDS` -> RED."""
    assert "pull_request" in NON_DELEGABLE_KINDS
    # ...and it is a real request kind. A wall around a kind that does not exist protects nothing — and
    # this kind must stay FILEABLE: the wall is on delegating the merge, never on proposing the change.
    assert "pull_request" in REQUEST_KINDS


def test_pull_request_is_non_delegable_through_the_single_predicate():
    """`is_non_delegable` is the ONE predicate every caller consults — `match_policy`, `build_policy` and
    the autoapprover's ROUTE reason all read it rather than the tuple. So the membership above is only a
    wall if the predicate agrees; assert it there too, or a refactor of `is_non_delegable` could quietly
    stop honouring the kind-level tuple with every membership test still green."""
    assert is_non_delegable(_request()) is True
    # walled however it is parameterized: no lane, branch, or tip makes a merge delegable
    assert is_non_delegable(_request(params={"lane": "bundle", "to_commit_kuri": TIP})) is True
    assert is_non_delegable(_request(params={})) is True
    # the operator-facing reason names the wall, so nobody is invited to author a rule that cannot fire
    reason = non_delegable_reason(_request())
    assert reason is not None and "non-delegable" in reason and "pull_request" in reason
    # ...and it is a KIND-level wall, not a params-level one. Unlike `deploy_service`, which is asymmetric
    # only on `platform="app_engine"`, there is no axis on which a standing merge rule becomes meaningful.
    from physical.policy import NON_DELEGABLE_PARAMS
    assert "pull_request" not in NON_DELEGABLE_PARAMS


# =====================================================================================================
# 3 + 4 — the wall is CONSULTED at both the authoring and the matching end
# =====================================================================================================

def test_no_standing_rule_can_be_authored_for_a_pull_request():
    """`build_policy` refuses outright. This is the half that was missing: before this change the call
    below SUCCEEDED and returned a filed-shaped rule that the executor could never act on."""
    with pytest.raises(ValueError, match="non-delegable"):
        build_policy("pull_request", "5Contributor", effect="allow", created_at="2026-08-22")


def test_a_book_scoped_auto_merge_rule_is_refused_too():
    """The shape an operator would actually reach for — "auto-merge PRs on THIS book" — is refused by the
    same wall. Pinned separately because a scoped rule is the plausible one: an unscoped "always allow
    pull_request" looks reckless on its face, while naming one book reads like prudence and is not."""
    with pytest.raises(ValueError, match="non-delegable"):
        build_policy("pull_request", "5Contributor", effect="allow", created_at="2026-08-22",
                     scope={"books": [REPO_BOOK]}, leash={"max_uses": 5})


def test_a_hand_built_pull_request_rule_never_matches():
    """Defence in depth. The policy area is just yObjs and `x:enum` is an unenforced hint, so a rule dict
    can reach the book without passing `build_policy` — a rule filed BEFORE this change is exactly such a
    dict, already sitting in some operator's book. `match_policy` must refuse it, or the loop's judge step
    would treat a pre-existing rule as consent to merge."""
    smuggled = {"uuid": "u1", "kind": "pull_request", "principal": "5Contributor",
                "effect": "allow", "status": "active", "uses": 0, "cumulative_amount": 0,
                "created_at": "2026-08-01"}
    assert match_policy([smuggled], _request(), today="2026-08-22") is None


def test_a_reject_rule_is_refused_as_well_so_the_wall_is_not_one_sided():
    """`effect="reject"` is walled too, and deliberately. A standing auto-REJECT would let an operator
    silently drop every proposal from a contributor without a human ever reading one — the mirror of
    sight-unseen merging, and the same absence of judgement. The wall is on delegating the DECISION, not
    on its direction."""
    with pytest.raises(ValueError, match="non-delegable"):
        build_policy("pull_request", "5Contributor", effect="reject", created_at="2026-08-22")


# =====================================================================================================
# 5 — the OFFER: a console must not present a checkbox whose meaning the machinery cannot honour
# =====================================================================================================

def test_the_authorable_kind_vocabulary_no_longer_offers_pull_request():
    """`NON_DELEGABLE_KINDS` does real work beyond the four walls above: it is what SUBTRACTS a kind from
    decision_policy's `kind` x:enum, keeping it out of the rule-authoring UI entirely. Hard-coded on both
    sides — the members that must be absent, and a delegable control that must still be present, so a
    mutation emptying the enum cannot pass as success."""
    vocab = DECISION_POLICY_LOCAL_TYPE["schema"]["properties"]["kind"]["x:enum"]
    assert "pull_request" not in vocab
    assert "connect_book" not in vocab and "discover" not in vocab      # the peers, still excluded
    assert "grant_balance" in vocab and "link_domain" in vocab          # the control: delegable kinds remain


def test_the_type_docs_prose_names_the_wall():
    """The human-readable answer to "which kinds can never be delegated" is read by operators and consoles
    that will not cross-check the tuple, so a stale list is the worse failure (the `discover` precedent
    says editing this prose is correct and needs no bump of its own — here the bump is owed anyway, for the
    vocabulary change)."""
    assert "pull_request" in DECISION_POLICY_LOCAL_TYPE["description"]
