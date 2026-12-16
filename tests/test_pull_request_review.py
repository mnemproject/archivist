"""The PR review thread, and the guard that makes an approval mean something — docs/kilai-pr-design.md
§3.2 + §5.1, PR C.

THE PROPERTY THAT MATTERS: **an approval authorizes one tip, not a branch.** A contributor can push again
after a reviewer approves; the branch head moves and the approval now describes bytes nobody is proposing.
Git's `--force-with-lease` is the same discipline, and kilai already applies it to ref advances. Without
it "approved" is a claim about a moving target — and §8.2's two-key auto-merge would be one key and a
stale note.

Every expectation is hard-coded, never derived from the module under test.

WHAT EACH PROPERTY IS PINNED BY, AND THE MUTATION THAT PROVES IT:

  1. THE THREAD IS THE LEAF   `test_reviews_accumulate_on_the_same_numbered_leaf`
                              mutation: make `append_pr_review` overwrite `params["reviews"]` with a
                              single-entry list -> RED. The trail is append-only at one path.
  2. TIP IS REQUIRED          `test_a_review_must_name_the_commit_it_reviewed`
                              mutation: drop the `reviewed_commit_kuri` check -> RED.
  3. VERDICT VOCAB CLOSED     `test_the_verdict_vocabulary_is_closed_at_the_write_path`
                              mutation: drop the `PR_REVIEW_VERDICTS` check -> RED. `params` is
                              free-form, so nothing else stops a typo becoming a verdict.
  4. THE STALE GUARD          `test_an_approval_does_not_carry_to_a_tip_it_never_read`
                              mutation: match on branch name, or return the newest approve regardless
                              of kuri -> RED. THE ONE THAT MATTERS.
  5. NOT-APPROVE NEVER GRANTS `test_request_changes_and_comment_never_authorize`
                              mutation: treat any review of the tip as approval -> RED.
  6. STALE IS DISTINGUISHABLE `test_a_superseded_approval_is_reported_as_stale_not_as_absent`
                              mutation: return [] from `stale_approvals` -> RED. "Nobody reviewed this"
                              and "this was reviewed, then it changed" need different words.

Point 4 is written with a POSITIVE CONTROL first — the approval must be shown to authorize its OWN tip
before it is shown not to authorize another. A guard test that only asserts None can pass because the
lookup is broken for every input, which is the vacuous-pass shape mnem-build-loop §4c warns about.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))

from _metarium_fake import MetariumFake  # noqa: E402

from bootstrap.plan import default_config  # noqa: E402
from bootstrap.stack import build_stack  # noqa: E402
from content.archiver import Archiver  # noqa: E402
from content.crypto import generate_key  # noqa: E402
from physical.inventory import PrincipalBook  # noqa: E402
from physical.requests import (PR_REVIEW_VERDICTS, approving_review_for,  # noqa: E402
                               build_request, stale_approvals)

T1, T2, T3 = "2026-08-22T10:00:00Z", "2026-08-22T11:00:00Z", "2026-08-22T12:00:00Z"
KEY = generate_key()
REQ_CH = 4
REPO_BOOK, REQ_BOOK = "REPOBK", "REQBK"
CONTRIB, REVIEWER = "5Contributor", "5Reviewer"
TIP_A = "blake3://" + "aa" * 32
TIP_B = "blake3://" + "bb" * 32


def _reqbook(tmp_path):
    chain = MetariumFake()
    chain.actants[REQ_CH], chain.arikuris[REQ_CH], chain.locked_by[REQ_CH] = {"mer", "con"}, set(), None
    cfg = default_config("local", storage_dir=str(tmp_path / "store"),
                         index_db_path=str(tmp_path / "i.db"), inventory_channel_id=REQ_CH)
    stack = build_stack(cfg, chain_client=chain, content_key=KEY)
    rb = PrincipalBook(Archiver(stack.make_store(REQ_BOOK), stack.mnembook), channel_id=REQ_CH,
                       book_uuid=REQ_BOOK, key=KEY, repository=stack.repository)
    rb.define_request_type(signer="mer", committed_at=T1)
    return rb


def _file_pr(rb, tip=TIP_A):
    pr = build_request("pull_request", REPO_BOOK, CONTRIB, created_at=T1,
                       params={"lane": "branch", "branch": "feat", "to_commit_kuri": tip})
    rb.file_request(pr, signer="con", committed_at=T1)
    return 1


# =====================================================================================================
# 1 + 2 + 3 — the thread, and the two walls at the write path
# =====================================================================================================

def test_reviews_accumulate_on_the_same_numbered_leaf(tmp_path):
    """Three reviews, one leaf, in order — the version trail at one path IS the thread. The record's
    identity (number, path, requester, created_at) must not move as it accumulates."""
    rb = _reqbook(tmp_path)
    n = _file_pr(rb)
    rb.append_pr_review(REPO_BOOK, n, reviewer=REVIEWER, verdict="comment",
                        reviewed_commit_kuri=TIP_A, body="looks close", signer="mer", committed_at=T2)
    rb.append_pr_review(REPO_BOOK, n, reviewer=REVIEWER, verdict="request_changes",
                        reviewed_commit_kuri=TIP_A, body="needs a test", signer="mer", committed_at=T2)
    rb.append_pr_review(REPO_BOOK, n, reviewer=REVIEWER, verdict="approve",
                        reviewed_commit_kuri=TIP_A, body="suite green", signer="mer",
                        committed_at=T3, new_status="in_progress")

    pr = rb.read_pull_request(REPO_BOOK, n)
    assert [r["verdict"] for r in pr["params"]["reviews"]] == ["comment", "request_changes", "approve"]
    assert [r["reviewer"] for r in pr["params"]["reviews"]] == [REVIEWER] * 3
    assert pr["params"]["review_state"] == "approved"
    assert pr["status"] == "in_progress"                 # the one advance that asked for it
    # identity preserved across every re-file — the proposal is still the same proposal
    assert pr["params"]["pr_number"] == 1 and pr["requester"] == CONTRIB
    assert pr["created_at"] == T1 and pr["params"]["to_commit_kuri"] == TIP_A
    assert len(rb.list_pull_requests(target_book=REPO_BOOK)) == 1        # one leaf, not three


def test_a_review_must_name_the_commit_it_reviewed(tmp_path):
    """No `reviewed_commit_kuri` ⇒ refused. A review that cannot say which tip it read cannot be checked
    for staleness, so it would silently become a permanent approval of whatever comes next."""
    rb = _reqbook(tmp_path)
    n = _file_pr(rb)
    for bad in ("", "   ", None):
        with pytest.raises(ValueError, match="authorizes ONE tip"):
            rb.append_pr_review(REPO_BOOK, n, reviewer=REVIEWER, verdict="approve",
                                reviewed_commit_kuri=bad, signer="mer", committed_at=T2)
    assert rb.read_pull_request(REPO_BOOK, n)["params"].get("reviews") is None   # nothing was written


def test_the_verdict_vocabulary_is_closed_at_the_write_path(tmp_path):
    """`params` is free-form and `x:enum` is an unenforced hint, so this check is the only thing between
    a typo and a verdict no reader knows how to interpret."""
    rb = _reqbook(tmp_path)
    n = _file_pr(rb)
    assert PR_REVIEW_VERDICTS == ("approve", "request_changes", "comment")   # hard-coded
    for bad in ("approved", "lgtm", "APPROVE", "reject"):
        with pytest.raises(ValueError, match="not in"):
            rb.append_pr_review(REPO_BOOK, n, reviewer=REVIEWER, verdict=bad,
                                reviewed_commit_kuri=TIP_A, signer="mer", committed_at=T2)


# =====================================================================================================
# 4 + 5 + 6 — THE GUARD
# =====================================================================================================

def test_an_approval_does_not_carry_to_a_tip_it_never_read(tmp_path):
    """THE PIN. An approval of TIP_A must authorize TIP_A and must NOT authorize TIP_B — the contributor
    pushing again is the ordinary case, not an attack, and it is exactly when a merger is most likely to
    trust a green PR that no longer describes what they would land.

    Positive control FIRST, so this cannot pass because the lookup is broken for every input."""
    rb = _reqbook(tmp_path)
    n = _file_pr(rb, tip=TIP_A)
    rb.append_pr_review(REPO_BOOK, n, reviewer=REVIEWER, verdict="approve",
                        reviewed_commit_kuri=TIP_A, signer="mer", committed_at=T2)
    pr = rb.read_pull_request(REPO_BOOK, n)

    got = approving_review_for(pr, TIP_A)               # the CONTROL: it really does authorize its own tip
    assert got is not None and got["reviewer"] == REVIEWER
    assert approving_review_for(pr, TIP_B) is None      # ...and not the one it never read
    assert approving_review_for(pr, "") is None         # no tip at all is not a match either


def test_a_re_approval_after_a_new_push_authorizes_the_new_tip_only(tmp_path):
    """The normal lifecycle: approve TIP_A, contributor pushes TIP_B, reviewer re-approves TIP_B. The
    newest matching approval wins, and the superseded one does not resurrect."""
    rb = _reqbook(tmp_path)
    n = _file_pr(rb, tip=TIP_A)
    rb.append_pr_review(REPO_BOOK, n, reviewer=REVIEWER, verdict="approve",
                        reviewed_commit_kuri=TIP_A, signer="mer", committed_at=T2)
    rb.append_pr_review(REPO_BOOK, n, reviewer=REVIEWER, verdict="approve",
                        reviewed_commit_kuri=TIP_B, signer="mer", committed_at=T3)
    pr = rb.read_pull_request(REPO_BOOK, n)

    assert approving_review_for(pr, TIP_B)["at"] == T3
    assert approving_review_for(pr, TIP_A) is not None   # still true of the tip it named
    assert approving_review_for(pr, "blake3://" + "cc" * 32) is None


def test_request_changes_and_comment_never_authorize(tmp_path):
    """A non-approve verdict never grants, however precisely it names the tip. Pinned because the guard's
    cheapest wrong implementation is "is there a review of this kuri"."""
    rb = _reqbook(tmp_path)
    n = _file_pr(rb)
    rb.append_pr_review(REPO_BOOK, n, reviewer=REVIEWER, verdict="request_changes",
                        reviewed_commit_kuri=TIP_A, signer="mer", committed_at=T2)
    rb.append_pr_review(REPO_BOOK, n, reviewer=REVIEWER, verdict="comment",
                        reviewed_commit_kuri=TIP_A, signer="mer", committed_at=T2)
    pr = rb.read_pull_request(REPO_BOOK, n)

    assert pr["params"]["reviews"], "control: the reviews really are on the record"
    assert approving_review_for(pr, TIP_A) is None
    assert pr["params"]["review_state"] == "changes_requested"   # a comment does not clear it


def test_a_superseded_approval_is_reported_as_stale_not_as_absent(tmp_path):
    """"Nobody reviewed this" and "this was reviewed, and then the proposal changed" are different
    situations needing different words — a merger who is told only "not approved" about a PR carrying
    three approvals will look for the bug in the tool."""
    rb = _reqbook(tmp_path)
    n = _file_pr(rb, tip=TIP_A)
    rb.append_pr_review(REPO_BOOK, n, reviewer=REVIEWER, verdict="approve",
                        reviewed_commit_kuri=TIP_A, signer="mer", committed_at=T2)
    pr = rb.read_pull_request(REPO_BOOK, n)

    stale = stale_approvals(pr, TIP_B)
    assert len(stale) == 1 and stale[0]["reviewed_commit_kuri"] == TIP_A
    assert stale_approvals(pr, TIP_A) == []              # not stale against the tip it named
    # a PR with no reviews at all reports NEITHER an approval nor staleness — the third state
    n2_pr = build_request("pull_request", REPO_BOOK, CONTRIB, created_at=T2,
                          params={"branch": "other", "to_commit_kuri": TIP_B})
    rb.file_request(n2_pr, signer="con", committed_at=T2)
    fresh = rb.read_pull_request(REPO_BOOK, 2)
    assert approving_review_for(fresh, TIP_B) is None and stale_approvals(fresh, TIP_B) == []


def test_the_guard_is_pure_and_tolerates_a_malformed_record():
    """PURE — no book, no I/O. And a record missing `params`/`reviews`, or carrying a non-list, must not
    raise: these functions sit in front of a merge decision, and an exception there reads as a tooling
    fault rather than as "this is not approved"."""
    for pr in ({}, {"params": {}}, {"params": {"reviews": []}}, {"params": {"reviews": None}}):
        assert approving_review_for(pr, TIP_A) is None
        assert stale_approvals(pr, TIP_A) == []
    # a review entry missing its kuri is not an approval of anything
    assert approving_review_for({"params": {"reviews": [{"verdict": "approve"}]}}, TIP_A) is None


# =====================================================================================================
# the MERGE wall — which tip a merge would land, and when it is refused
# =====================================================================================================

def _cli():
    """These tests pass `reviewers=None` — "any approver" — EXPLICITLY, because that argument is now
    required: it is a security wall and every default is wrong for someone. These cases are about which
    TIP and which VERDICT, so identity is deliberately opened; the identity wall has its own tests in
    tests/test_pr_merge_surface.py.

    The wall now lives in `bootstrap.pr_surface`, not in the CLI. It moved because the three worst
    bugs of this surface's first version all hid in `ops/kilai.py`'s `pragma: no cover` region — the
    decisions belong somewhere a test can reach."""
    from bootstrap import pr_surface
    return pr_surface


def _pr(reviews=(), *, proposed=TIP_A, status="pending", requester=CONTRIB):
    return {"kind": "pull_request", "target": REPO_BOOK, "status": status, "requester": requester,
            "params": {"branch": "feat", "to_commit_kuri": proposed, "reviews": list(reviews)}}


def _approve(tip, who=REVIEWER):
    return {"reviewer": who, "at": T2, "verdict": "approve", "reviewed_commit_kuri": tip}


def test_the_merge_wall_checks_the_LIVE_head_not_the_recorded_tip():
    """THE PIN, and the subtle one. An approval of the tip the PR was FILED with must not authorize a
    merge after the contributor pushed again — because a branch-lane merge lands the branch's LIVE head,
    not the kuri the record remembers. Checking the recorded tip would make the guard agree with itself
    and wave through the unreviewed delta.

    Positive control first: the same approval DOES authorize the merge while the head has not moved."""
    cli = _cli()
    pr = _pr([_approve(TIP_A)], proposed=TIP_A)

    tip, reason = cli.mergeable_tip(pr, TIP_A, reviewers=None)            # CONTROL — head unmoved, approval covers it
    assert tip == TIP_A and reason is None

    tip, reason = cli.mergeable_tip(pr, TIP_B, reviewers=None)            # the contributor pushed; approval is stale
    assert tip == TIP_B, "the tip to land is the LIVE head, not the recorded proposal"
    assert reason and "DIFFERENT commit" in reason and "re-review" in reason


def test_the_wall_distinguishes_never_reviewed_from_reviewed_then_changed():
    """Two refusals with different words, because they are different situations and a merger told only
    'not approved' about a PR carrying approvals will go looking for a bug in the tool."""
    cli = _cli()
    _t, reason_never = cli.mergeable_tip(_pr([]), TIP_A, reviewers=None)
    _t, reason_stale = cli.mergeable_tip(_pr([_approve(TIP_A)]), TIP_B, reviewers=None)
    # the THIRD vocabulary: approvals exist but from nobody recognised. All three refusals sit together
    # here so a future edit cannot collapse two of them into one message without this going red.
    identity_pr = _pr([_approve(TIP_A, who="5Stranger")])
    _t, reason_identity = cli.mergeable_tip(identity_pr, TIP_A, reviewers={"5Reviewer"})
    assert "no approving review" in reason_never
    assert "DIFFERENT commit" in reason_stale
    assert "recognised reviewer" in reason_identity
    assert len({reason_never, reason_stale, reason_identity}) == 3


def test_a_bundle_lane_pr_with_no_live_branch_falls_back_to_the_recorded_tip():
    """A bundle/contended PR names a tip with no branch of its own on the target, so there the record's
    `to_commit_kuri` IS what a merge lands and a missing head is not a staleness signal."""
    cli = _cli()
    tip, reason = cli.mergeable_tip(_pr([_approve(TIP_A)], proposed=TIP_A), None, reviewers=None)
    assert tip == TIP_A and reason is None


def test_the_wall_refuses_a_terminal_pr_and_an_empty_one():
    """Already-merged and nothing-to-merge both refuse. Pinned so a re-run of `pr merge` cannot land a
    second flip, and so a malformed record stops rather than resolving to None."""
    cli = _cli()
    for st in ("done", "rejected", "closed"):
        _t, reason = cli.mergeable_tip(_pr([_approve(TIP_A)], status=st), TIP_A, reviewers=None)
        assert reason and f"already {st}" in reason
    tip, reason = cli.mergeable_tip(_pr([], proposed=None), None, reviewers=None)
    assert tip is None and "nothing to merge" in reason


def test_a_non_approve_verdict_never_satisfies_the_merge_wall():
    """The wall reads `approving_review_for`, so this is the same property as the guard's — asserted at
    the wall too, because that is where a merge actually gets authorized."""
    cli = _cli()
    for verdict in ("request_changes", "comment"):
        rev = {**_approve(TIP_A), "verdict": verdict}
        _t, reason = cli.mergeable_tip(_pr([rev]), TIP_A, reviewers=None)
        assert reason and "no approving review" in reason
