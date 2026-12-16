"""`pr_review` — the second key of the two-key merge, and the one write the console cannot do itself.

WHY THIS TOOL EXISTS AT ALL. A merge is an anchored chain write under the operator's approval seam and
no console holds a signer, so the console's Merge button cannot land anything — and the design does not
ask it to (§9: "the gate reviews and files a verdict; the main loop merges"). This files the verdict;
the merge stays the operator's own act through `present_decision`/`approved_set`.

WHAT WAS MISSING, STATED CORRECTLY. The first version of this claimed an approval "existed nowhere",
and that was false: `ops/kilai.py`'s `pr review` has called `append_pr_review` all along. What had no
producer was a verdict reachable from a HAND — by anything that is not an operator at a terminal
holding the signing key. Overstating it was unnecessary as well as wrong; the real gap is enough.

The tool body is a thin, deterministic mapping onto `PrincipalBook.append_pr_review`, which already
holds the hard parts (the thread as a re-file of the same numbered leaf, the required
`reviewed_commit_kuri`, the `review_state` mirror). What is tested here is the mapping's own decisions:
what it refuses, what it reads before writing, and what it reports.
"""
import pathlib as _pl
import sys as _sys

import pytest

for _sib in ("physical", "content", "index", "bootstrap"):
    _sys.path.insert(0, str(_pl.Path(__file__).resolve().parents[2] / _sib))

import custodian_toolbox.registry  # noqa: F401,E402 — import registers the @tool side effects
from custodian_toolbox import ToolContext  # noqa: E402
from custodian_toolbox.registry import TOOLS, dispatch  # noqa: E402
from custodian_toolbox.tools import governance  # noqa: E402

NOW = "2026-08-23T10:00:00Z"
CUSTODIAN = "5CustodianHandXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXX"
REVIEWER = "5Hb5XFssPqSFBJJQbbPNRxYnsb7jwKDjAeP33fkmqMhymARm"
CODEBOOK = "aaaa1111-code-book"
REQ_BOOK, REQ_CH = "REQBK", 4
TIP = "blake3://" + "5c" * 32
OLD_TIP = "blake3://" + "0a" * 32


class FakeSigner:
    ss58_address = CUSTODIAN


class FakeStack:
    def __init__(self):
        self.raw = self


class FakePullBook:
    """`PrincipalBook`'s TWO PR methods and nothing else.

    Deliberately no more than that: this file's own subject is a tool that leans on production methods,
    and a double offering something `PrincipalBook` lacks is how `vcs_pull` shipped calling a
    `read_pull_request` that existed only on an unmerged branch — every test green, every live call
    refused. Both of these exist on main.
    """

    def __init__(self, *, to_commit_kuri=TIP, status="pending", reads_raise=None,
                 requester="5ContributorWhoFiledIt"):
        self._to = to_commit_kuri
        self._status = status
        self._requester = requester
        self._reads_raise = reads_raise
        self.appended: list[dict] = []

    def read_pull_request(self, target_book, number):
        if self._reads_raise:
            raise self._reads_raise
        return {"kind": "pull_request", "target": target_book, "status": self._status,
                "requester": self._requester,
                "params": {"pr_number": number, "to_commit_kuri": self._to}}

    def append_pr_review(self, target_book, number, *, reviewer, verdict, reviewed_commit_kuri,
                         signer, committed_at, body=None, new_status=None):
        self.appended.append(
            {"target_book": target_book, "number": number, "reviewer": reviewer, "verdict": verdict,
             "reviewed_commit_kuri": reviewed_commit_kuri, "signer": signer,
             "committed_at": committed_at, "body": body, "new_status": new_status})
        return ("blake3://written", f"/requests/{target_book}/pull-requests/{number}.yobj")


def _run(monkeypatch, *, book=None, **params):
    book = book if book is not None else FakePullBook()
    monkeypatch.setattr(governance, "_live_request_book", lambda stack, uuid, channel: book)
    ctx = ToolContext(chain=None, signer=FakeSigner(), stack=FakeStack())
    body = {"request_book": REQ_BOOK, "request_channel": REQ_CH, "target_book": CODEBOOK,
            "number": 7, "verdict": "approve", "reviewed_commit_kuri": TIP,
            "reviewer": REVIEWER, "committed_at": NOW}
    body.update(params)
    return dispatch("pr_review", ctx, body), book


# =====================================================================================================

def test_the_tool_is_registered_and_it_is_the_ONLY_pr_write_in_the_registry():
    """Registered — and the read-only `vcs_` family is still read-only, which is the invariant this tool
    had to be built AROUND rather than through. `test_vcs_tools.py` pins that set by name, with a comment
    saying a merge tool there "would put the signing decision behind an HTTP call". A review is not a
    merge, but it IS a write, so it lives under its own name outside that family.

    And the absence still holds: no tool anywhere in this registry merges."""
    assert "pr_review" in TOOLS
    # THE EXACT SET, not a substring sweep. My first version banned names CONTAINING "merge" and
    # scanned `vcs_`-prefixed names for "review" — which `vcs_land` walks straight past, and which is
    # the shape `test_vcs_tools.py`'s own comment says it removed ("a guard whose evasion is a rename
    # is not a guard"). The real pin lives there as set equality over the `vcs_` family; this asserts
    # the one thing THIS file is responsible for: that adding `pr_review` did not widen it.
    from custodian_toolbox.tools import vcs  # noqa: PLC0415
    assert {t for t in TOOLS if t.startswith("vcs_")} == {
        "vcs_refs", "vcs_log", "vcs_commit", "vcs_tree", "vcs_blob",
        "vcs_diff", "vcs_pulls", "vcs_pull", "vcs_pull_history"}
    assert not hasattr(vcs, "pr_review"), "the write belongs outside the read porcelain"


def test_it_records_the_verdict_against_the_tip_the_reviewer_names(monkeypatch):
    out, book = _run(monkeypatch)
    (call,) = book.appended
    assert call["verdict"] == "approve" and call["number"] == 7
    assert call["reviewed_commit_kuri"] == TIP
    assert call["target_book"] == CODEBOOK and call["committed_at"] == NOW
    assert out["kuri"] == "blake3://written" and out["matches_proposed_tip"] is True


def test_the_REVIEWER_is_the_human_and_the_SIGNER_is_the_hand(monkeypatch):
    """THE FIELD THAT CARRIES THE MEANING. `ctx.signer` is the custodian's hand — the same hand for every
    review it will ever write — while `reviewer` is the person whose judgement is being recorded. It is
    what `approving_review_for(reviewers=...)` filters on and what `allow_self_approval=False` compares
    against, so a review naming the hand would make every review look like one reviewer and
    self-approval undetectable.

    Mutation: pass `ctx.signer.ss58_address` as the reviewer -> RED.
    """
    _out, book = _run(monkeypatch)
    (call,) = book.appended
    assert call["reviewer"] == REVIEWER
    assert call["signer"].ss58_address == CUSTODIAN
    assert call["reviewer"] != CUSTODIAN, "the review names the custodian's hand, not the human"


def test_an_empty_reviewer_is_REFUSED_not_defaulted(monkeypatch):
    """Defaulting to the signer is the tempting shortcut and the one that empties the record."""
    for bad in (None, "", "   "):
        with pytest.raises(ValueError, match="must name its reviewer"):
            _run(monkeypatch, reviewer=bad)


def test_a_review_that_cannot_say_WHICH_TIP_it_read_is_refused(monkeypatch):
    """An approval authorizes ONE tip, not a branch — the `--force-with-lease` discipline applied to a
    merge decision. A review with no kuri cannot be checked for staleness, so "approved" would be a claim
    about a moving target."""
    for bad in (None, "", "  "):
        with pytest.raises(ValueError, match="must name the commit"):
            _run(monkeypatch, reviewed_commit_kuri=bad)


def test_a_verdict_outside_the_vocabulary_is_refused(monkeypatch):
    from physical.requests import PR_REVIEW_VERDICTS

    assert "lgtm" not in PR_REVIEW_VERDICTS
    with pytest.raises(ValueError, match="not in"):
        _run(monkeypatch, verdict="lgtm")
    for good in PR_REVIEW_VERDICTS:                      # the control: every real verdict passes
        _out, book = _run(monkeypatch, verdict=good)
        assert book.appended[0]["verdict"] == good


def test_a_STALE_approval_is_RECORDED_and_REPORTED_not_refused(monkeypatch):
    """You reviewed what you saw, and erasing that would lose the audit trail — so a kuri that is no
    longer the proposed tip is still written. What the tool adds is the COMPARISON, against the tip as
    the QUEUE has it rather than as the caller believes it, because the caller's belief is exactly what a
    stale approval is made of.

    A caller that ignores `matches_proposed_tip` files a review `approving_review_for` will not honour,
    and finds out at merge time instead of at review time — the difference between a warning and a
    mystery.

    Mutation: refuse the stale kuri instead of reporting it -> RED. Read the tip from the caller's
    argument instead of from the book -> RED.
    """
    book = FakePullBook(to_commit_kuri=TIP)              # the queue proposes TIP
    out, book = _run(monkeypatch, book=book, reviewed_commit_kuri=OLD_TIP)
    assert book.appended, "a stale review must still be recorded"
    assert book.appended[0]["reviewed_commit_kuri"] == OLD_TIP
    assert out["matches_proposed_tip"] is False
    assert out["proposed_commit_kuri"] == TIP, "the comparison must use the QUEUE's tip"


def test_CLAIM_moves_the_row_and_its_absence_leaves_it_alone(monkeypatch):
    """`new_status` is separate from the verdict on purpose: recording a comment must not move the
    governance status, and moving it must not invent a review."""
    _out, book = _run(monkeypatch, claim=True)
    assert book.appended[0]["new_status"] == "in_progress"
    _out2, book2 = _run(monkeypatch, claim=False)
    assert book2.appended[0]["new_status"] is None


def test_it_never_writes_a_TERMINAL_status(monkeypatch):
    """A review is not a fulfilment. `done` would un-pin the proposal's bytes from GC protection and make
    the PR permanently unmergeable (`mergeable_tip` refuses a settled row) — the two bugs the console's
    `decide_pr` shipped for exactly this reason."""
    for claim in (True, False):
        _out, book = _run(monkeypatch, claim=claim)
        assert book.appended[0]["new_status"] in (None, "in_progress")
        assert book.appended[0]["new_status"] not in ("done", "rejected", "closed")


def test_a_nonintegral_number_is_refused_before_the_book_is_touched(monkeypatch):
    book = FakePullBook()
    with pytest.raises(ValueError, match="integer"):
        _run(monkeypatch, book=book, number="seven")
    assert book.appended == []


def test_an_unreadable_pull_request_does_not_become_a_written_review(monkeypatch):
    """The read comes FIRST, so a PR that cannot be read is not reviewed. Writing a verdict onto a leaf
    whose current state is unknown is how a review lands against a proposal nobody checked."""
    book = FakePullBook(reads_raise=KeyError("no such PR 7"))
    with pytest.raises(KeyError):
        _run(monkeypatch, book=book)
    assert book.appended == []


def test_the_REQUESTERS_OWN_APPROVAL_is_refused_at_write_time(monkeypatch):
    """`approving_review_for` already declines a self-approval at MERGE time — but that is the merger
    discovering, later, that a recorded approval was never going to count. Refusing the write says so at
    the moment someone tries, which is the difference between a rule and a footnote.

    Mutation: drop the check -> RED. Compare against `params.requester` (which does not exist) instead of
    the record's own `requester` -> RED.
    """
    book = FakePullBook(requester=REVIEWER)          # the reviewer IS the one who filed it
    with pytest.raises(ValueError, match="cannot authorize"):
        _run(monkeypatch, book=book, verdict="approve")
    assert book.appended == [], "a self-approval was written"


def test_the_requester_may_still_COMMENT_and_REQUEST_CHANGES_on_their_own_pr(monkeypatch):
    """The control, and it matters: reviewing your own proposal is normal, AUTHORIZING it is not. A guard
    that blocked all three verdicts would stop a contributor answering a reviewer on their own thread."""
    for verdict in ("comment", "request_changes"):
        book = FakePullBook(requester=REVIEWER)
        _out, book = _run(monkeypatch, book=book, verdict=verdict)
        assert book.appended[0]["verdict"] == verdict


def test_a_review_by_SOMEONE_ELSE_is_unaffected(monkeypatch):
    """The other control — the check must key on the requester, not refuse approvals generally."""
    book = FakePullBook(requester="5SomebodyElseEntirely")
    _out, book = _run(monkeypatch, book=book, verdict="approve")
    assert book.appended[0]["verdict"] == "approve"


# ---- the two the gate constructed ------------------------------------------------------------------

def test_a_SETTLED_pr_cannot_be_CLAIMED_back_open(monkeypatch):
    """THE WORST BUG IN THE FIRST VERSION. `in_progress` is BELOW a terminal status, not above it — so
    one `approve` with `claim` took a REJECTED proposal to `in_progress` with `review_state: approved`,
    and `mergeable_tip` then answered `(tip, None)`. An explicitly declined contribution became
    mergeable onto main from a single tool call.

    The docstring's "`in_progress` is the ceiling" was true about the VALUE written and false about the
    EFFECT, and the old test checked only the value — which is why it stayed green.

    Mutation: drop the settled guard -> RED.
    """
    for status in ("rejected", "done", "closed"):
        book = FakePullBook(status=status)
        with pytest.raises(ValueError, match="settled proposal"):
            _run(monkeypatch, book=book, verdict="approve", claim=True)
        assert book.appended == [], f"a {status} PR was re-opened"


def test_a_SETTLED_pr_cannot_be_APPROVED_even_without_the_claim(monkeypatch):
    """`append_pr_review` derives `review_state` from the verdict, so approving a settled row paints it
    `approved` even when the status does not move — a row that reads approved and is actually rejected."""
    book = FakePullBook(status="rejected")
    with pytest.raises(ValueError, match="settled proposal"):
        _run(monkeypatch, book=book, verdict="approve", claim=False)
    assert book.appended == []


def test_a_settled_pr_may_still_be_COMMENTED_on(monkeypatch):
    """The control. Discussion after a decision is normal and cannot re-open anything — a guard that
    blocked it would make a merged PR unanswerable."""
    book = FakePullBook(status="done")
    _out, book = _run(monkeypatch, book=book, verdict="comment", claim=False)
    assert book.appended[0]["verdict"] == "comment"
    assert book.appended[0]["new_status"] is None


def test_WHITESPACE_in_the_reviewer_is_refused_because_the_field_is_compared_for_EQUALITY(monkeypatch):
    """ONE TRAILING SPACE DEFEATED THE SELF-APPROVAL WALL. `"5Contributor "` was accepted, written
    verbatim, and honoured by `approving_review_for` — so it walked past both the write guard and the
    merger's `reviewers` allowlist, each of which compares strings for equality.

    This is not the shape validator I declined to invent: whitespace is a MANGLING, not one of the short
    identifiers a real book legitimately uses. The module already holds this rule for `owner`, with the
    same reasoning.

    Mutation: drop the whitespace guard -> RED.
    """
    book = FakePullBook(requester="5Contributor")
    for bad in ("5Contributor ", " 5Contributor", "5Con tributor", "5Contributor\n"):
        with pytest.raises(ValueError, match="whitespace"):
            _run(monkeypatch, book=book, reviewer=bad)
    assert book.appended == []


def test_whitespace_in_the_reviewed_kuri_is_refused_for_the_same_reason(monkeypatch):
    """The tip is compared for equality too — by `approving_review_for` against the proposal's kuri. A
    mangled copy makes an approval that names no tip anyone is proposing."""
    book = FakePullBook()
    with pytest.raises(ValueError, match="whitespace"):
        _run(monkeypatch, book=book, reviewed_commit_kuri=f"{TIP} ")
    assert book.appended == []


def test_a_NONINTEGRAL_number_does_not_silently_review_a_different_pr(monkeypatch):
    """`int(2.9)` is 2, so the tool filed a governance record against a DIFFERENT proposal than the
    caller named — silently. An int or a digit string, nothing else."""
    book = FakePullBook()
    for bad in (2.9, 2.0, True, None, [7]):
        with pytest.raises(ValueError, match="integer"):
            _run(monkeypatch, book=book, number=bad)
    assert book.appended == []
    _out, book2 = _run(monkeypatch, number="7")          # a digit string is still accepted
    assert book2.appended[0]["number"] == 7


def test_the_opener_gets_the_REQUEST_book_and_an_INT_channel(monkeypatch):
    """Two mutations the gate found green. Swapping the two books opens the CODEBOOK as the request book
    — with the codebook's key, on the codebook's channel — and a string channel reaches
    `PrincipalBook(channel_id=...)` unconverted."""
    seen = {}

    def _opener(stack, uuid, channel):
        seen["uuid"], seen["channel"] = uuid, channel
        return FakePullBook()

    monkeypatch.setattr(governance, "_live_request_book", _opener)
    ctx = ToolContext(chain=None, signer=FakeSigner(), stack=FakeStack())
    dispatch("pr_review", ctx, {"request_book": REQ_BOOK, "request_channel": "4",
                                "target_book": CODEBOOK, "number": 7, "verdict": "approve",
                                "reviewed_commit_kuri": TIP, "reviewer": REVIEWER})
    assert seen["uuid"] == REQ_BOOK, "the opener was handed the codebook, not the request book"
    assert seen["channel"] == 4 and isinstance(seen["channel"], int), seen["channel"]


def test_the_review_BODY_reaches_the_record(monkeypatch):
    """Dropping `body=` was green: a reviewer's prose silently discarded, which is most of what a review
    IS for a human reader."""
    _out, book = _run(monkeypatch, body="the migration is missing a down-step")
    assert book.appended[0]["body"] == "the migration is missing a down-step"


def test_a_WRONG_TYPED_reviewer_is_refused_rather_than_stringified(monkeypatch):
    """The guard FAILED OPEN for everything but `str`. `run_tool` does `fn(ctx, **params)` on a parsed
    JSON body, so `reviewer=["5Contributor"]` arrives off the wire — and was written as the literal
    `"['5Contributor']"`, which contains a space, the very thing the guard's message claims to prevent.
    On a PR whose requester is `5Contributor` the list form walked past the self-approval check.

    `number` in the same function rejects the type outright; these two did not. One posture.

    Mutation: re-gate on `isinstance(value, str) and ...` -> RED.
    """
    book = FakePullBook(requester="5Contributor")
    for bad in (["5Contributor"], {"a": "b"}, 5, True):
        with pytest.raises(ValueError, match="must be a string"):
            _run(monkeypatch, book=book, reviewer=bad)
    # `None` and `[]` reach the EMPTINESS guard first (`str(x or "")` is blank for both), which is the
    # more specific message — asserted separately rather than loosening the match above, since a test
    # that accepts either message would pass with only one guard present.
    for blank in (None, [], {}):
        with pytest.raises(ValueError, match="must name its reviewer"):
            _run(monkeypatch, book=book, reviewer=blank)
    assert book.appended == []
    for bad in (["blake3://x"], 7, True):
        with pytest.raises(ValueError, match="must be a string"):
            _run(monkeypatch, book=book, reviewed_commit_kuri=bad)
    assert book.appended == []
