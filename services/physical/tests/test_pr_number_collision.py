"""pull_request number allocation is collision-safe. A pr_number is `max existing + 1` off the tree, so
a filer whose view is STALE (a long-lived process past its once-per-session _ensure_current, while
another filer advanced the queue) would otherwise assign a number already taken and SILENTLY OVERWRITE
the earlier PR. file_request refreshes to the live chain root before allocating a fresh number (and
compare-after-writes), so the stale filer reassigns instead of clobbering."""
from _invkit import ChainedMnembook, make_book

from physical.requests import build_request

NOW = "2026-07-07T15:00:00Z"
REPO = "aaaa1111-repo-book"


def _pr(requester, branch):
    return build_request("pull_request", REPO, requester, created_at=NOW,
                         params={"branch": branch, "to_commit_kuri": "blake3://" + branch[0] * 64})


class _RacingChain(ChainedMnembook):
    """A ChainedMnembook that fires a ONE-SHOT hook the instant a filer grabs the commit lock — used to
    land a COMPETING write inside another filer's derive→anchor window (the interleaving the pinned CAS
    base must survive). Cleared before firing, so the competitor's own lock acquire doesn't re-enter."""

    def __init__(self) -> None:
        super().__init__()
        self.on_lock = None

    def request_commit_lock(self, channel_id, *, signer):
        hook, self.on_lock = self.on_lock, None
        if hook:
            hook()
        super().request_commit_lock(channel_id, signer=signer)


def test_a_stale_filer_reassigns_instead_of_overwriting(tmp_path):
    shared = ChainedMnembook()
    content = tmp_path / "content"
    p1 = make_book(content, mnembook=shared, book_uuid="REQBK", channel_id=4)
    p1.define_request_type(signer="cust", committed_at=NOW)

    # a SECOND, long-lived filer that has already run _ensure_current (so it won't re-freshen on its own)
    p2 = make_book(content, mnembook=shared, book_uuid="REQBK", channel_id=4)
    p2._ensure_current()                                    # p2's view is now pinned (queue empty)

    # p1 files PR #1 and anchors — the chain (and the queue) advances under p2
    _k, path1 = p1.file_request(_pr("5A", "feat-a"), signer="cust", committed_at=NOW)
    assert path1.endswith(f"/requests/{REPO}/pull-requests/1.yobj")

    # p2 — stale — files its PR. The fix refreshes to the live root, sees #1, and takes #2 (no overwrite).
    _k, path2 = p2.file_request(_pr("5B", "feat-b"), signer="cust", committed_at=NOW)
    assert path2.endswith(f"/requests/{REPO}/pull-requests/2.yobj")

    # BOTH PRs survive, distinct numbers + requesters — nothing was clobbered
    prs = p2.list_pull_requests(target_book=REPO)
    assert {r["params"]["pr_number"] for r in prs} == {1, 2}
    assert {r["requester"] for r in prs} == {"5A", "5B"}


def test_two_filers_both_past_refresh_the_loser_rebases_not_clobbers(tmp_path):
    """THE dangerous race the compare-after-write missed: two filers BOTH past their refresh, both saw
    the same empty queue, both derive #1. p2 pins its CAS base, then — the instant it takes the commit
    lock — a competitor p1 lands its OWN #1 under p2, so p2's base is now stale. The fix makes p2 rebase
    (re-read the live root, see #1, re-derive) and land #2. WITHOUT the rebase-on-halt (the old code):
    on a real chain the unpinned anchor reads the live root at CAS time and SILENTLY CLOBBERS p1's #1;
    against this faithful CAS double it instead crashes on the stale base — either way p2 never correctly
    takes #2. (Verified: this test fails on the pre-fix inventory.py, passes here.)"""
    shared = _RacingChain()
    content = tmp_path / "content"
    p1 = make_book(content, mnembook=shared, book_uuid="REQBK", channel_id=4)
    p1.define_request_type(signer="cust", committed_at=NOW)
    p2 = make_book(content, mnembook=shared, book_uuid="REQBK", channel_id=4)
    p2._ensure_current()                                     # p2 long-lived; won't auto-refresh on its own

    # p2 files #1 off the empty queue; the moment it grabs the lock (base already pinned), p1 lands its #1
    shared.on_lock = lambda: p1.file_request(_pr("5A", "feat-a"), signer="cust", committed_at=NOW)
    _k, path2 = p2.file_request(_pr("5B", "feat-b"), signer="cust", committed_at=NOW)

    assert path2.endswith(f"/requests/{REPO}/pull-requests/2.yobj")   # p2 rebased to #2, did not clobber
    prs = p2.list_pull_requests(target_book=REPO)
    assert {r["params"]["pr_number"] for r in prs} == {1, 2}          # BOTH survive
    assert {r["requester"] for r in prs} == {"5A", "5B"}


def test_sequential_numbering_is_unchanged(tmp_path):
    """No regression: a single filer numbers PRs 1, 2, 3."""
    inv = make_book(tmp_path / "content", mnembook=ChainedMnembook(), book_uuid="REQBK", channel_id=4)
    inv.define_request_type(signer="cust", committed_at=NOW)
    paths = [inv.file_request(_pr(f"5R{i}", f"b{i}"), signer="cust", committed_at=NOW)[1]
             for i in range(3)]
    assert [p.rsplit("/", 1)[1] for p in paths] == ["1.yobj", "2.yobj", "3.yobj"]


def test_a_status_advance_reuses_its_number_never_reallocates(tmp_path):
    """A re-file carrying pr_number (a status advance) supersedes the SAME numbered leaf — the
    collision-safe path only runs for a FRESH allocation."""
    inv = make_book(tmp_path / "content", mnembook=ChainedMnembook(), book_uuid="REQBK", channel_id=4)
    inv.define_request_type(signer="cust", committed_at=NOW)
    inv.file_request(_pr("5A", "feat-a"), signer="cust", committed_at=NOW)      # #1
    _k, path = inv.update_pull_request_status(REPO, 1, "done", signer="cust", committed_at=NOW)
    assert path.endswith("/pull-requests/1.yobj")                              # same leaf, not #2
    (rec,) = inv.list_pull_requests(target_book=REPO)
    assert rec["status"] == "done" and rec["params"]["pr_number"] == 1
