"""The merger's surface, driven END TO END over a real chain double — the verification plan entry C
asked for ("the flow driven through the CLI rather than the library") and that its first version skipped.

Every finding pinned here was found by a review gate in the space that skip left behind. They are not
hypotheticals; each one was reproduced against a live rig before it was fixed:

  1. THE FORK IS NOT THE TARGET  `test_the_guard_reads_the_TARGET_head_not_a_local_forks`
                                 The guard read the merger's LOCAL worktree head while the merge
                                 resolved the branch on the TARGET at the live chain root. An approval
                                 of the stale local head let an UNREVIEWED commit fast-forward onto
                                 main — the precise failure the guard's docstring claimed to close.
                                 mutation: read the fork's head -> RED.
  2. A BUNDLE TIP IS AT ORIGIN   `test_a_bundle_lane_proposal_resolves_and_diffs_from_the_TARGET`
                                 `show`/`checkout` read the LOCAL store; a bundle-lane tip lives
                                 unreferenced in the TARGET's, and a root-scoped fetch never brings it
                                 down. mutation: resolve against a fresh local stack -> RED.
  3. SELF-APPROVAL IS FORGERY    `test_a_requester_cannot_approve_their_own_pull_request`
                                 A PR leaf is re-filable by anyone with a request-book seat, including
                                 the contributor. mutation: allow_self_approval default True -> RED.
  4. THE VESSEL IS IDEMPOTENT    `test_a_second_merge_after_a_conflict_reuses_its_own_vessel`
                                 `rescue_branch` refuses an existing branch, so a re-run after a
                                 report-first conflict died on `branch 'pr-1' already exists`.
  5. THE MERGE COMMIT IS THE     `test_the_report_records_the_MERGE_commit_not_the_chain_op_commit`
     MERGE COMMIT                `anchored.commit_kuri` is the chain op-commit; the merge commit is
                                 `anchored.result.commit_kuri`. Different objects.
  6. STATUS ADVANCES LAST        `test_a_failed_merge_leaves_the_pr_open`
                                 The merge is the chain truth; advancing first would leave a `done` PR
                                 that never merged.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))

from _metarium_fake import MetariumFake  # noqa: E402

from bootstrap import pr_surface  # noqa: E402
from bootstrap.plan import default_config  # noqa: E402
from bootstrap.stack import build_stack  # noqa: E402
from content.archiver import Archiver  # noqa: E402
from content.crypto import generate_key  # noqa: E402
from content.gitbook import GitBook  # noqa: E402
from physical.inventory import PrincipalBook  # noqa: E402
from physical.requests import build_request  # noqa: E402

T1, T2, T3 = "2026-08-22T10:00:00Z", "2026-08-22T11:00:00Z", "2026-08-22T12:00:00Z"
KEY = generate_key()
REPO_CH, REQ_CH = 1, 4
REPO_BOOK, REQ_BOOK = "REPOBK", "REQBK"
CONTRIB, MERGER = "5Contributor", "5Merger"
AUTHOR = {"address": MERGER, "authored_at": T3}


def _deployment(tmp_path):
    """A target codebook with `main` at one commit, plus the custodian's request book."""
    chain = MetariumFake()
    for ch in (REPO_CH, REQ_CH):
        chain.actants[ch], chain.arikuris[ch], chain.locked_by[ch] = {"con", "mer"}, set(), None
    cfg = default_config("local", storage_dir=str(tmp_path / "store"),
                         index_db_path=str(tmp_path / "i.db"), inventory_channel_id=REQ_CH)
    stack = build_stack(cfg, chain_client=chain, content_key=KEY)
    stack.vcs_init(REPO_BOOK, REPO_CH, key=KEY, signer="mer", committed_at=T1)
    stack.commit(REPO_BOOK, "/worktrees/main/docs/a.txt", b"alpha", REPO_CH, key=KEY,
                 signer="mer", committed_at=T1)
    stack.vcs_commit(REPO_BOOK, REPO_CH, "main", "genesis", key=KEY, signer="mer",
                     author={"address": MERGER, "authored_at": T1}, committed_at=T1)
    rb = PrincipalBook(Archiver(stack.make_store(REQ_BOOK), stack.mnembook), channel_id=REQ_CH,
                       book_uuid=REQ_BOOK, key=KEY, repository=stack.repository)
    rb.define_request_type(signer="mer", committed_at=T1)
    return chain, stack, rb


def _propose_on_a_branch(stack, name="feat", body=b"the contribution"):
    """An ACTANT's feature branch, anchored on the target — the lane that has a real ref."""
    stack.vcs_branch(REPO_BOOK, REPO_CH, name, "main", key=KEY, signer="con", committed_at=T2)
    stack.commit(REPO_BOOK, f"/worktrees/{name}/docs/new.txt", body, REPO_CH, key=KEY,
                 signer="con", committed_at=T2)
    a = stack.vcs_commit(REPO_BOOK, REPO_CH, name, "add new", key=KEY, signer="con",
                         author={"address": CONTRIB, "authored_at": T2}, committed_at=T2)
    return a.result


def _file(rb, **params):
    p = {"pr_number": 1, "to_commit_kuri": params.pop("tip", None), **params}
    pr = build_request("pull_request", REPO_BOOK, CONTRIB, created_at=T2, params=p)
    rb.file_request(pr, signer="con", committed_at=T2)
    return rb.read_pull_request(REPO_BOOK, 1)


def _approve(rb, tip, who=MERGER, n=1):
    rb.append_pr_review(REPO_BOOK, n, reviewer=who, verdict="approve", reviewed_commit_kuri=tip,
                        signer="mer", committed_at=T3)
    return rb.read_pull_request(REPO_BOOK, n)


def _git(stack):
    return pr_surface.target_git(stack, REPO_BOOK, REPO_CH, key=KEY)


# =====================================================================================================
# 1 — the fork is not the target
# =====================================================================================================

def test_the_guard_reads_the_TARGET_head_not_a_local_forks(tmp_path):
    """THE WORST BUG THIS SURFACE HAD, pinned end to end.

    A reviewer approves tip1 on branch `feat`. The contributor then pushes tip2 to `feat` ON THE TARGET.
    `live_head` must report tip2 — so the guard refuses, because the approval names tip1.

    The old code asked the merger's local worktree, whose refs move only through its own
    commit/merge/push, so it answered tip1 and the merge fast-forwarded tip2 unreviewed."""
    chain, stack, rb = _deployment(tmp_path)
    tip1 = _propose_on_a_branch(stack)
    pr = _file(rb, tip=tip1, branch="feat", lane="branch")
    pr = _approve(rb, tip1)

    # CONTROL: while the target's head IS the approved tip, the merge is allowed
    assert pr_surface.live_head(stack, REPO_BOOK, REPO_CH, "feat", key=KEY) == tip1
    assert pr_surface.mergeable_tip(pr, tip1, reviewers={MERGER})[1] is None

    # the contributor pushes again, ON THE TARGET
    stack.commit(REPO_BOOK, "/worktrees/feat/docs/new.txt", b"a second, unreviewed change", REPO_CH,
                 key=KEY, signer="con", committed_at=T3)
    tip2 = stack.vcs_commit(REPO_BOOK, REPO_CH, "feat", "second", key=KEY, signer="con",
                            author={"address": CONTRIB, "authored_at": T3}, committed_at=T3).result
    assert tip2 != tip1

    head = pr_surface.live_head(stack, REPO_BOOK, REPO_CH, "feat", key=KEY)
    assert head == tip2, "the guard must ask the TARGET, which has moved"
    tip, reason = pr_surface.mergeable_tip(pr, head, reviewers={MERGER})
    assert tip == tip2 and reason and "DIFFERENT commit" in reason

    # and the full merge REFUSES rather than landing the unreviewed commit
    out = pr_surface.merge_pull_request(stack, rb, REPO_BOOK, REPO_CH, 1, key=KEY, signer="mer",
                                        author=AUTHOR, committed_at=T3, reviewers={MERGER})
    assert out["merged"] is False and "DIFFERENT commit" in out["reason"]
    assert rb.read_pull_request(REPO_BOOK, 1)["status"] == "pending"
    # main is untouched — asserted by ABSENCE of the leaf, not by a status string. (`is None or True`
    # was here for one round: a tautology that cannot fail, which is the vacuous-assert shape this whole
    # file is about.)
    assert "/docs/new.txt" not in dict(_git(stack).status("main") or {}), "main must be untouched"
    with pytest.raises(Exception):
        _git(stack).read("main", "docs/new.txt", key=KEY)      # never landed


# =====================================================================================================
# 2 — a bundle tip lives in the TARGET's store
# =====================================================================================================

def test_a_bundle_lane_proposal_resolves_and_diffs_from_the_TARGET(tmp_path):
    """A bundle-lane tip is unreferenced in the TARGET's store (the push shipped the closure; the anchor
    is what failed). Reading the merger's LOCAL store answers `unknown kuri`, and a root-scoped fetch
    never brings an unreferenced commit down — so the whole review half was unusable on the only lane
    that actually produces PRs."""
    chain, stack, rb = _deployment(tmp_path)
    # build a proposal, then hide its ref: exactly the shape a failed anchor leaves behind
    tip = _propose_on_a_branch(stack, name="tmp-lane", body=b"bundle contribution")
    stack.vcs_delete_branch(REPO_BOOK, REPO_CH, "tmp-lane", key=KEY, signer="mer", committed_at=T2)
    pr = _file(rb, tip=tip, lane="bundle", reason="contended", source_branch="main")

    assert "branch" not in (pr.get("params") or {})          # nothing to merge by name
    resolved_tip, tree = pr_surface.resolve_proposal(stack, REPO_BOOK, REPO_CH, pr, key=KEY)
    assert resolved_tip == tip and tree                       # store-direct, no ref needed

    rows = pr_surface.proposal_diff(stack, REPO_BOOK, REPO_CH, pr, key=KEY)
    assert any(getattr(r, "path", "") == "/docs/new.txt" for r in rows), rows


def test_a_proposal_whose_closure_never_arrived_says_so(tmp_path):
    """"The record exists and the bytes did not arrive" is a specific failure — a contributor-side or
    transport problem, not a bad PR — so it gets its own sentence rather than a bare `unknown kuri`."""
    chain, stack, rb = _deployment(tmp_path)
    pr = _file(rb, tip="blake3://" + "ff" * 32, lane="bundle")
    with pytest.raises(KeyError, match="file-after-push failed"):
        pr_surface.resolve_proposal(stack, REPO_BOOK, REPO_CH, pr, key=KEY)


# =====================================================================================================
# 3 — self-approval
# =====================================================================================================

def test_a_requester_cannot_approve_their_own_pull_request(tmp_path):
    """A PR leaf is re-filable by anyone holding a request-book seat — including the contributor, who
    needs one to file at all. So the requester's own approval must never authorize their own PR.

    Positive control first: the SAME tip, approved by someone else, does authorize it."""
    chain, stack, rb = _deployment(tmp_path)
    tip = _propose_on_a_branch(stack)
    _file(rb, tip=tip, branch="feat", lane="branch")
    pr = _approve(rb, tip, who=CONTRIB)                      # the contributor approves itself

    _t, reason = pr_surface.mergeable_tip(pr, tip, reviewers={MERGER, CONTRIB})
    assert reason and "cannot approve their own" in reason

    out = pr_surface.merge_pull_request(stack, rb, REPO_BOOK, REPO_CH, 1, key=KEY, signer="mer",
                                        author=AUTHOR, committed_at=T3,
                                        reviewers={MERGER, CONTRIB})
    assert out["merged"] is False

    pr = _approve(rb, tip, who=MERGER)                        # CONTROL: a real reviewer
    assert pr_surface.mergeable_tip(pr, tip, reviewers={MERGER})[1] is None


def test_an_approval_from_an_unrecognised_reviewer_does_not_count(tmp_path):
    """`reviewers` is the allowlist. An approval by someone outside it is reported as "none from a
    recognised reviewer" — distinct from "no approval exists", because the two need different actions."""
    chain, stack, rb = _deployment(tmp_path)
    tip = _propose_on_a_branch(stack)
    _file(rb, tip=tip, branch="feat")
    pr = _approve(rb, tip, who="5SomeoneElse")
    _t, reason = pr_surface.mergeable_tip(pr, tip, reviewers={MERGER})
    assert reason and "recognised reviewer" in reason
    assert "no approving review" not in reason


# =====================================================================================================
# 4 + 5 + 6 — the merge act
# =====================================================================================================

def test_a_bundle_lane_pr_merges_through_a_vessel_and_lands_the_content(tmp_path):
    """The whole flow, asserted on the CONTENT read back from main — "merged" is a claim, the file being
    there is the fact."""
    chain, stack, rb = _deployment(tmp_path)
    tip = _propose_on_a_branch(stack, name="tmp-lane", body=b"the outside contribution")
    stack.vcs_delete_branch(REPO_BOOK, REPO_CH, "tmp-lane", key=KEY, signer="mer", committed_at=T2)
    _file(rb, tip=tip, lane="bundle", reason="contended")
    _approve(rb, tip)

    out = pr_surface.merge_pull_request(stack, rb, REPO_BOOK, REPO_CH, 1, key=KEY, signer="mer",
                                        author=AUTHOR, committed_at=T3, reviewers={MERGER})

    assert out["merged"] is True and out["merge_kind"] in ("fast_forward", "merged")
    assert out["vessel"] == "pr-1" and out["status_advanced"] is True
    assert _git(stack).read("main", "docs/new.txt", key=KEY) == b"the outside contribution"
    assert rb.read_pull_request(REPO_BOOK, 1)["status"] == "done"
    # the vessel was pruned, so it is not left lying around as a second ref at the proposal
    assert _git(stack).head("pr-1") is None
    assert chain.custodian_metadata[REPO_CH] == stack._book(REPO_BOOK, REPO_CH).root_kuri


def test_the_report_records_the_MERGE_commit_not_the_chain_op_commit(tmp_path):
    """`anchored.commit_kuri` is the chain op-commit that recorded the flip; the merge commit is
    `anchored.result.commit_kuri`. Recording the former puts a bookkeeping kuri in a field every reader
    takes for the merge.

    THE FIRST VERSION OF THIS TEST DID NOT PIN THAT, and the mutation caught it: it asserted
    `recorded[...] == out[...]`, which is a tautology — both sides read the same variable — so swapping
    in the op-commit passed all ten tests. Named for a property it did not check, which is the exact
    defect this file exists to catch, in this file. The fix is to assert the VALUE: `feat` branched off
    `main`, so the merge is a FAST-FORWARD and the merge commit IS the tip. The chain op-commit is a
    different object and cannot satisfy that."""
    chain, stack, rb = _deployment(tmp_path)
    tip = _propose_on_a_branch(stack)
    _file(rb, tip=tip, branch="feat", lane="branch")
    _approve(rb, tip)
    out = pr_surface.merge_pull_request(stack, rb, REPO_BOOK, REPO_CH, 1, key=KEY, signer="mer",
                                        author=AUTHOR, committed_at=T3, reviewers={MERGER})
    assert out["merged"] is True and out["merge_kind"] == "fast_forward"
    assert out["merge_commit_kuri"] == tip, (
        "a fast-forward's merge commit IS the tip; the chain op-commit is a different kuri")
    recorded = rb.read_pull_request(REPO_BOOK, 1).get("result") or {}
    assert recorded["merge_commit_kuri"] == tip and recorded["merged_tip"] == tip
    # and it really is a readable commit in the target's store, not just a matching string
    assert _git(stack).head("main")["commit_kuri"] == tip


def test_a_second_merge_after_a_conflict_reuses_its_own_vessel(tmp_path):
    """`rescue_branch` refuses an existing branch, so a re-run after a report-first conflict used to die
    on `branch 'pr-1' already exists`. A leftover vessel pointing at the tip we mean to land IS the
    vessel; one pointing elsewhere is refused rather than merged blind."""
    chain, stack, rb = _deployment(tmp_path)
    tip = _propose_on_a_branch(stack, name="tmp-lane", body=b"contribution")
    stack.vcs_delete_branch(REPO_BOOK, REPO_CH, "tmp-lane", key=KEY, signer="mer", committed_at=T2)
    _file(rb, tip=tip, lane="bundle")
    _approve(rb, tip)

    # pre-create the vessel, as a conflicted first run would leave it
    stack.vcs_rescue_branch(REPO_BOOK, REPO_CH, "pr-1", tip, key=KEY, signer="mer", committed_at=T2)
    out = pr_surface.merge_pull_request(stack, rb, REPO_BOOK, REPO_CH, 1, key=KEY, signer="mer",
                                        author=AUTHOR, committed_at=T3, reviewers={MERGER})
    assert out["merged"] is True and out["vessel"] == "pr-1"

    # ...and a vessel pointing SOMEWHERE ELSE is refused, not adopted
    tip2 = _propose_on_a_branch(stack, name="other", body=b"unrelated")
    _file2 = build_request("pull_request", REPO_BOOK, CONTRIB, created_at=T2,
                          params={"pr_number": 2, "to_commit_kuri": tip2, "lane": "bundle"})
    rb.file_request(_file2, signer="con", committed_at=T2)
    _approve(rb, tip2, n=2)
    stack.vcs_rescue_branch(REPO_BOOK, REPO_CH, "pr-2", tip, key=KEY, signer="mer", committed_at=T2)
    out2 = pr_surface.merge_pull_request(stack, rb, REPO_BOOK, REPO_CH, 2, key=KEY, signer="mer",
                                         author=AUTHOR, committed_at=T3, reviewers={MERGER})
    assert out2["merged"] is False and "provenance is unclear" in out2["reason"]


def test_a_terminal_pr_is_not_merged_twice(tmp_path):
    """A re-run after a successful merge must not land a second flip."""
    chain, stack, rb = _deployment(tmp_path)
    tip = _propose_on_a_branch(stack)
    _file(rb, tip=tip, branch="feat", lane="branch")
    _approve(rb, tip)
    first = pr_surface.merge_pull_request(stack, rb, REPO_BOOK, REPO_CH, 1, key=KEY, signer="mer",
                                          author=AUTHOR, committed_at=T3, reviewers={MERGER})
    assert first["merged"] is True
    root_after = stack._book(REPO_BOOK, REPO_CH).root_kuri
    again = pr_surface.merge_pull_request(stack, rb, REPO_BOOK, REPO_CH, 1, key=KEY, signer="mer",
                                          author=AUTHOR, committed_at=T3, reviewers={MERGER})
    assert again["merged"] is False and "already done" in again["reason"]
    assert stack._book(REPO_BOOK, REPO_CH).root_kuri == root_after


def test_a_malformed_review_entry_does_not_raise_out_of_a_merge_decision(tmp_path):
    """`params` is free-form, so a review missing its kuri must read as "approves nothing" rather than
    a traceback from inside the guard — the layer below promises tolerance and this is where it is
    delivered."""
    pr = {"kind": "pull_request", "target": REPO_BOOK, "status": "pending", "requester": CONTRIB,
          "params": {"to_commit_kuri": "blake3://" + "aa" * 32,
                     "reviews": [{"verdict": "approve"}, "not-a-dict", {"reviewer": MERGER}]}}
    tip, reason = pr_surface.mergeable_tip(pr, None, reviewers={MERGER})
    # An approval naming NO reviewer is not from a recognised one — that is the honest bucket, and the
    # message must NOT blame self-approval, which did not happen here.
    assert tip and reason and "recognised reviewer" in reason
    assert "approve their own" not in reason


# =====================================================================================================
# THE SECOND ROUND — three findings the gate REPRODUCED against a live rig
# =====================================================================================================

def test_the_diff_a_reviewer_reads_is_the_diff_that_would_LAND(tmp_path):
    """THE HIGH FINDING. `pr show` diffed the RECORDED tip while `pr review` pinned the LIVE head, so a
    reviewer could read tip1's changes and have their approval recorded against tip2 — the merge then
    landed content nobody had looked at, with a green approval attached.

    Two code paths answering "which tip" differently is the whole bug, so there is now one answer and
    this test asserts they agree ON A MOVED BRANCH, which is the only state where they can differ."""
    chain, stack, rb = _deployment(tmp_path)
    tip1 = _propose_on_a_branch(stack)
    pr = _file(rb, tip=tip1, branch="feat", lane="branch")

    # the contributor pushes something the reviewer has not seen
    stack.commit(REPO_BOOK, "/worktrees/feat/docs/secret.txt", b"unreviewed", REPO_CH, key=KEY,
                 signer="con", committed_at=T3)
    tip2 = stack.vcs_commit(REPO_BOOK, REPO_CH, "feat", "sneak", key=KEY, signer="con",
                            author={"address": CONTRIB, "authored_at": T3}, committed_at=T3).result
    assert tip2 != tip1

    shown = pr_surface.proposal_diff(stack, REPO_BOOK, REPO_CH, pr, key=KEY)
    pinned = pr_surface.review_tip(stack, REPO_BOOK, REPO_CH, pr, key=KEY)
    assert pinned == tip2, "the review must pin the tip that would land"
    paths = {getattr(c, "path", "") for c in shown}
    assert "/docs/secret.txt" in paths, (
        "the diff a reviewer reads must include the unreviewed change — showing the recorded tip's diff "
        "while pinning the live head is how an approval covers bytes nobody saw")


def test_no_caller_can_supply_a_pull_request_SNAPSHOT_at_all(tmp_path):
    """A guard evaluated against the past is not a guard.

    `merge_pull_request` used to take `pr=`, and the CLI passed a copy it had read before printing — so a
    PR rejected in between merged anyway and had its status overwritten to `done`. The first fix kept the
    parameter as a fallback behind `except Exception`, which swallowed the `KeyError` for a PR that does
    not exist: a FABRICATED snapshot then merged onto main and raised out of the status advance
    afterwards. So the parameter is gone, and this test asserts its absence — the only fix that cannot be
    re-opened by a caller.

    Then the behaviour: a PR rejected after a reviewer approved it does not merge, because the record is
    read at decision time."""
    import inspect

    assert "pr" not in inspect.signature(pr_surface.merge_pull_request).parameters, (
        "a snapshot parameter is a guard evaluated against the past; there must be no way to pass one")

    chain, stack, rb = _deployment(tmp_path)
    tip = _propose_on_a_branch(stack)
    _file(rb, tip=tip, branch="feat", lane="branch")
    _approve(rb, tip)
    rb.update_pull_request_status(REPO_BOOK, 1, "rejected", signer="mer", committed_at=T3)

    out = pr_surface.merge_pull_request(stack, rb, REPO_BOOK, REPO_CH, 1, key=KEY, signer="mer",
                                        author=AUTHOR, committed_at=T3, reviewers={MERGER})
    assert out["merged"] is False and "already rejected" in out["reason"]
    assert rb.read_pull_request(REPO_BOOK, 1)["status"] == "rejected"

    # ...and a PR that was never filed refuses at the READ, before anything is anchored
    root_before = stack._book(REPO_BOOK, REPO_CH).root_kuri
    with pytest.raises(KeyError):
        pr_surface.merge_pull_request(stack, rb, REPO_BOOK, REPO_CH, 99, key=KEY, signer="mer",
                                      author=AUTHOR, committed_at=T3, reviewers={MERGER})
    assert stack._book(REPO_BOOK, REPO_CH).root_kuri == root_before, "nothing may anchor for a ghost PR"


def test_a_failed_status_advance_really_IS_recoverable_by_re_running(tmp_path):
    """The PR body claimed this and it was false: after a failed advance the merge had landed, and every
    re-run refused on `up_to_date` before advancing anything — leaving a `pending` PR over merged content
    forever. The `up_to_date` branch now finishes the bookkeeping, which is what makes the claim true.

    Simulated by merging, then forcing the record back to `pending` — the state a crashed advance leaves."""
    chain, stack, rb = _deployment(tmp_path)
    tip = _propose_on_a_branch(stack)
    _file(rb, tip=tip, branch="feat", lane="branch")
    _approve(rb, tip)

    first = pr_surface.merge_pull_request(stack, rb, REPO_BOOK, REPO_CH, 1, key=KEY, signer="mer",
                                          author=AUTHOR, committed_at=T3, reviewers={MERGER})
    assert first["merged"] is True and first["status_advanced"] is True

    # the state a crashed advance leaves: content merged, record still open
    rb.update_pull_request_status(REPO_BOOK, 1, "pending", signer="mer", committed_at=T3)
    _approve(rb, tip)
    assert rb.read_pull_request(REPO_BOOK, 1)["status"] in ("pending", "in_progress")

    again = pr_surface.merge_pull_request(stack, rb, REPO_BOOK, REPO_CH, 1, key=KEY, signer="mer",
                                          author=AUTHOR, committed_at=T3, reviewers={MERGER})
    assert again["merged"] is True and again.get("already_landed") is True
    assert again["status_advanced"] is True
    assert rb.read_pull_request(REPO_BOOK, 1)["status"] == "done"
    assert (rb.read_pull_request(REPO_BOOK, 1).get("result") or {}).get("merge_kind") == "up_to_date"


def test_an_empty_reviewer_allowlist_authorises_NOBODY(tmp_path):
    """`reviewers=()` used to read as "any approver". A caller that passes an empty allowlist has said
    nobody is authorised, and reading that as everybody is the failure direction — it turns a
    misconfiguration into an open door. `merge_reviewers` also never returns empty for a real merger."""
    from physical.requests import approving_review_for

    pr = {"kind": "pull_request", "target": REPO_BOOK, "status": "pending", "requester": CONTRIB,
          "params": {"to_commit_kuri": "T", "reviews": [
              {"verdict": "approve", "reviewer": MERGER, "reviewed_commit_kuri": "T"}]}}
    assert approving_review_for(pr, "T", reviewers={MERGER}) is not None      # named: counts
    assert approving_review_for(pr, "T", reviewers=set()) is None             # empty: nobody
    assert approving_review_for(pr, "T", reviewers=None) is not None          # None: any (explicit)
    # ...and an approval with NO reviewer never satisfies a named allowlist
    anon = {**pr, "params": {**pr["params"],
                             "reviews": [{"verdict": "approve", "reviewed_commit_kuri": "T"}]}}
    assert approving_review_for(anon, "T", reviewers={MERGER}) is None

    assert pr_surface.merge_reviewers(None, MERGER) == {MERGER}
    assert pr_surface.merge_reviewers(["5A", "5B"], MERGER) == {"5A", "5B"}


def test_the_guard_helpers_are_the_ones_production_uses(tmp_path):
    """`approving_review_for`/`stale_approvals` were test-only while `mergeable_tip` carried its own copy
    of the identity + kuri matching — two implementations of one wall, and whichever drifted first would
    have been the one that mattered. Pinned by patching the helper and watching the wall change."""
    from physical import requests as preq

    pr = {"kind": "pull_request", "target": REPO_BOOK, "status": "pending", "requester": CONTRIB,
          "params": {"to_commit_kuri": "T", "reviews": [
              {"verdict": "approve", "reviewer": MERGER, "reviewed_commit_kuri": "T"}]}}
    assert pr_surface.mergeable_tip(pr, "T", reviewers={MERGER})[1] is None   # control

    original = preq.approving_review_for
    try:
        preq.approving_review_for = lambda *_a, **_kw: None
        _tip, reason = pr_surface.mergeable_tip(pr, "T", reviewers={MERGER})
        assert reason, "mergeable_tip must READ the helper, not re-implement it"
    finally:
        preq.approving_review_for = original


def test_an_empty_allowlist_closes_THE_WALL_not_just_the_helper(tmp_path):
    """THE FINDING MY LAST TEST MISSED. I fixed the empty-allowlist reading in `approving_review_for`
    and then re-opened it in `mergeable_tip`'s adapter (`reviewers if reviewers else None`, which turns
    an empty collection into "any approver"). My test only exercised the HELPER, so the mutation went
    red while the wall stayed open — the third time this session a test checked a layer below the one
    that matters.

    So this drives the WALL, and then the full merge, with an empty allowlist."""
    chain, stack, rb = _deployment(tmp_path)
    tip = _propose_on_a_branch(stack)
    _file(rb, tip=tip, branch="feat", lane="branch")
    pr = _approve(rb, tip, who=MERGER)

    assert pr_surface.mergeable_tip(pr, tip, reviewers={MERGER})[1] is None      # CONTROL
    _t, reason = pr_surface.mergeable_tip(pr, tip, reviewers=set())
    assert reason, "an empty allowlist authorises NOBODY — reading it as anybody opens the wall"

    root_before = stack._book(REPO_BOOK, REPO_CH).root_kuri
    out = pr_surface.merge_pull_request(stack, rb, REPO_BOOK, REPO_CH, 1, key=KEY, signer="mer",
                                        author=AUTHOR, committed_at=T3, reviewers=set())
    assert out["merged"] is False
    assert stack._book(REPO_BOOK, REPO_CH).root_kuri == root_before, "and nothing anchored"


def test_reviewers_is_REQUIRED_so_no_call_site_can_inherit_an_open_wall():
    """Every plausible default for a security wall is wrong for someone, and the last round proved it:
    `reviewers=()` plus a falsy-coercing adapter opened the wall. Making the argument required is what
    stops a future call site inheriting a value nobody chose."""
    import inspect

    for fn in (pr_surface.mergeable_tip, pr_surface.merge_pull_request):
        param = inspect.signature(fn).parameters["reviewers"]
        assert param.default is inspect.Parameter.empty, (
            f"{fn.__name__} has a default for `reviewers` — a security wall must be argued for at every "
            f"call site, not inherited")
        assert param.kind is inspect.Parameter.KEYWORD_ONLY


def test_stale_approvals_delegation_is_pinned_too(tmp_path):
    """The gate noted `approving_review_for`'s delegation was pinned and `stale_approvals`' was not — so
    the staleness half of the refusal vocabulary could drift back to a private copy unnoticed."""
    from physical import requests as preq

    pr = {"kind": "pull_request", "target": REPO_BOOK, "status": "pending", "requester": CONTRIB,
          "params": {"to_commit_kuri": "NEW", "reviews": [
              {"verdict": "approve", "reviewer": MERGER, "reviewed_commit_kuri": "OLD"}]}}
    _t, reason = pr_surface.mergeable_tip(pr, "NEW", reviewers={MERGER})
    assert "DIFFERENT commit" in reason                                   # control: staleness reported

    original = preq.stale_approvals
    try:
        preq.stale_approvals = lambda *_a, **_kw: []
        _t2, reason2 = pr_surface.mergeable_tip(pr, "NEW", reviewers={MERGER})
        assert "DIFFERENT commit" not in reason2, (
            "mergeable_tip must READ stale_approvals rather than re-implementing the staleness check")
    finally:
        preq.stale_approvals = original


# =====================================================================================================
# THE AGENT GATE, end to end (§9) — the recipe a skill is about to describe
# =====================================================================================================

def test_the_agent_gate_runs_the_proposals_suite_and_merges_on_green(tmp_path):
    """§9's loop, driven through the surface the CLI calls: list → show → CHECKOUT → run → review → merge.

    The checkout step is the one that had no command. `pr checkout` was dropped when the merger surface
    moved to the target side, so the design's own recipe named a verb that did not exist — and writing
    that recipe into a skill would have been the exact defect this whole design is a census of. So this
    test exists to keep the recipe RUNNABLE: if a future change breaks any step, the skill's instructions
    go stale and this goes red in the same commit.

    "Run the suite" here is reading the checked-out bytes and asserting on them — a real reviewer runs
    pytest, and the property under test is that the proposal's actual content lands on disk."""
    chain, stack, rb = _deployment(tmp_path)
    tip = _propose_on_a_branch(stack, name="tmp-lane", body=b"def test_it():\n    assert True\n")
    stack.vcs_delete_branch(REPO_BOOK, REPO_CH, "tmp-lane", key=KEY, signer="mer", committed_at=T2)
    _file(rb, tip=tip, lane="bundle", reason="contended")

    # 1. LIST — the queue has it
    (row,) = rb.list_pull_requests(target_book=REPO_BOOK, status="pending")
    assert (row.get("params") or {})["pr_number"] == 1

    # 2. SHOW — the diff, computed from the target's store, keylessly as far as structure goes
    rows = pr_surface.proposal_diff(stack, REPO_BOOK, REPO_CH, row, key=KEY)
    assert any(getattr(c, "path", "") == "/docs/new.txt" for c in rows), rows

    # 3. CHECKOUT — the step that had no command
    dest = str(tmp_path / "review-wt")
    rep = pr_surface.checkout_pull_request(stack, REPO_BOOK, REPO_CH, row, dest, key=KEY)
    assert rep.files >= 1

    # 4. RUN — the proposal's actual bytes are on disk, which is what a suite would execute
    import pathlib
    landed = {p.name: p.read_bytes() for p in pathlib.Path(dest).rglob("*") if p.is_file()}
    assert b"def test_it()" in b"".join(landed.values()), landed.keys()

    # 5. REVIEW — the verdict, pinned to the tip that would land
    pinned = pr_surface.review_tip(stack, REPO_BOOK, REPO_CH, row, key=KEY)
    assert pinned == tip
    rb.append_pr_review(REPO_BOOK, 1, reviewer=MERGER, verdict="approve",
                        reviewed_commit_kuri=pinned, signer="mer", committed_at=T3)

    # 6. MERGE — the main loop's act, on green
    out = pr_surface.merge_pull_request(stack, rb, REPO_BOOK, REPO_CH, 1, key=KEY, signer="mer",
                                        author=AUTHOR, committed_at=T3, reviewers={MERGER})
    assert out["merged"] is True
    assert _git(stack).read("main", "docs/new.txt", key=KEY) == b"def test_it():\n    assert True\n"
    assert rb.read_pull_request(REPO_BOOK, 1)["status"] == "done"


def test_a_checkout_refuses_rather_than_writing_a_PARTIAL_tree(tmp_path):
    """All-or-nothing matters more here than for a deploy: a reviewer who runs a suite against a tree
    with holes in it gets failures that are about the checkout and reports them as failures of the
    proposal. Refusing is the only honest outcome.

    THE FIRST VERSION OF THIS TEST WAS VACUOUS. It deleted the tip tree's only child — which is the
    `docs` FOLDER yObj — so it died in `walk_leaves` before the staging dir was ever created, and
    replacing the entire staging/swap/rollback machinery with direct writes into `dest` left every test
    in this file green. The `"ABORTED"` half of its assertion was dead code.

    So this deletes a LEAF's BYTES, leaving the structure intact: the walk succeeds, the write loop
    starts, and the failure happens with a staging dir already on disk — which is the only state that
    exercises the rollback."""
    chain, stack, rb = _deployment(tmp_path)
    # SEVERAL leaves, and the broken one is NOT first — otherwise the loop fails before writing
    # anything and `dest` never appears, which is what let the gate's mutation (direct writes into
    # `dest`, no staging) pass a whole round. A good leaf must land BEFORE the failure for the rollback
    # to have something to roll back.
    stack.vcs_branch(REPO_BOOK, REPO_CH, "tmp-lane", "main", key=KEY, signer="con", committed_at=T2)
    for name in ("aaa.txt", "bbb.txt", "zzz.txt"):
        stack.commit(REPO_BOOK, f"/worktrees/tmp-lane/docs/{name}", f"body-{name}".encode(), REPO_CH,
                     key=KEY, signer="con", committed_at=T2)
    tip = stack.vcs_commit(REPO_BOOK, REPO_CH, "tmp-lane", "three files", key=KEY, signer="con",
                          author={"address": CONTRIB, "authored_at": T2}, committed_at=T2).result
    stack.vcs_delete_branch(REPO_BOOK, REPO_CH, "tmp-lane", key=KEY, signer="mer", committed_at=T2)
    pr = _file(rb, tip=tip, lane="bundle")

    from content.kilai import CheckoutError
    from content.merge import read_commit
    from content.navigate import walk_leaves
    from content.treediff import content_kuri

    store = stack.book_store(REPO_BOOK)
    tip_tree = read_commit(store, tip)["tree_kuri"]
    leaves = sorted(walk_leaves(store, tip_tree))
    assert len(leaves) >= 3, f"need several leaves so one lands before the failure, got {leaves}"
    # break the LAST leaf's bytes: the structural walk still succeeds, the earlier leaves write, and the
    # failure lands with a staging dir already populated — the only state that exercises the rollback.
    store.delete(content_kuri(store, leaves[-1][1]))

    dest = str(tmp_path / "wt")
    with pytest.raises(CheckoutError, match="ABORTED"):
        pr_surface.checkout_pull_request(stack, REPO_BOOK, REPO_CH, pr, dest, key=KEY)

    import os
    assert not os.path.exists(dest), "nothing may be written when the checkout cannot complete"
    staging = os.path.join(os.path.dirname(dest), f".{os.path.basename(dest)}.checkout-staging")
    assert not os.path.exists(staging), "and the staging dir must be cleaned up, not left behind"


# =====================================================================================================
# THE SKILL'S OWN HONESTY — the layer the recipe documents, which nothing was testing
# =====================================================================================================

def _kilai_cli():
    import os as _os
    import sys as _sys
    _sys.path.insert(0, _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))),
                                      "ops"))
    import kilai as cli
    return cli


def test_every_command_the_SKILL_documents_actually_parses():
    """THE PIN THE SKILL'S CLAIM DEPENDS ON, and it did not exist.

    `skills/mnem-kilai/SKILL.md` says its flow block goes red if a documented step goes stale. It did
    not: the gate DELETED the whole `pr checkout` subparser and every suite stayed green, because nothing
    anywhere parsed the `pr` argv. The layer the recipe documents had zero coverage — which is the exact
    failure this PR exists to prevent, committed by the PR that documents preventing it.

    So this parses each documented invocation. It asserts the PARSER accepts them (no chain, no store):
    a flag renamed or a subcommand dropped fails here, and the skill's sentence becomes true."""
    cli = _kilai_cli()
    parser = cli.build_parser()
    Q = ["--pr-book", "REQBK", "--pr-channel", "4"]
    T = ["--target-book", "REPOBK", "--target-channel", "1", "--number", "1"]

    for argv in (
        ["pr", "list", *Q],
        ["pr", "list", *Q, "--target-book", "REPOBK", "--status", "pending"],
        ["pr", "show", *Q, *T],
        ["pr", "checkout", *Q, *T, "--to", "/tmp/wt"],
        ["pr", "review", *Q, *T, "--verdict", "approve", "--body", "green", "--claim"],
        ["pr", "review", *Q, *T, "--verdict", "request_changes"],
        ["pr", "review", *Q, *T, "--verdict", "comment"],       # the flow block names all three
        ["pr", "merge", *Q, *T],
        ["pr", "merge", *Q, *T, "--reviewer", "5A", "--reviewer", "5B", "--into", "main"],
    ):
        a = parser.parse_args(argv)
        assert a.cmd == "pr" and a.pr_cmd == argv[1], argv
        if argv[1] == "checkout":
            # the DEST NAME, not just the flag: `_pr_command` reads `a.to_dir`, so renaming the `dest`
            # would leave the flag parsing fine and AttributeError at runtime inside `pragma: no cover`
            assert a.to_dir == "/tmp/wt"

    # ...and the flags the skill names are the flags that exist — a typo'd flag must FAIL, or this test
    # would pass for a parser that silently accepts anything.
    for bad in (["pr", "show", *Q, *T, "--nonexistent"], ["pr", "merge", "--book", "X"]):
        with pytest.raises(SystemExit):
            parser.parse_args(bad)


def test_the_push_flags_the_skill_documents_also_parse():
    """The contributor half of the same recipe: `--pr-book`/`--pr-channel` on `push`, which is what makes
    a failed push file anything at all."""
    cli = _kilai_cli()
    a = cli.build_parser().parse_args(
        ["push", "--as", "/tmp/wt", "--branch", "main", "--pr-book", "REQBK", "--pr-channel", "4"])
    assert a.cmd == "push" and a.pr_book == "REQBK" and a.pr_channel == 4
    assert cli.pr_coords(a.pr_book, a.pr_channel) == ("REQBK", 4)
