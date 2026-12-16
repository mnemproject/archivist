"""A status advance never overwrites a decision that landed while it was anchoring.

`update_request_status` reads the leaf, builds the next version from it, and `file_request` anchors it on a
pinned CAS base. On a stale base it used to refresh and RE-FILE THE SAME yObj, built from the leaf as it was
before — so a custodian's decision anchored in that window (say `rejected`) was silently replaced by the loop's
`in_progress`. Now the advance is pinned to the root it READ the leaf at; a retry rebuilds from the refreshed leaf;
and when the leaf's status changed meanwhile it raises `RequestChangedConcurrently` and writes nothing, so the
other writer's decision stands. A retry where only something else moved still lands."""
import pytest

from _invkit import ChainedMnembook, make_book

from physical.inventory import RequestChangedConcurrently
from physical.requests import build_request

NOW = "2026-12-08T10:00:00Z"
LATER = "2026-12-08T10:05:00Z"


class _RacingChain(ChainedMnembook):
    """Fires a ONE-SHOT hook the instant a filer takes the commit lock: a competing write lands inside the
    other filer's read → anchor window."""

    def __init__(self) -> None:
        super().__init__()
        self.on_lock = None

    def request_commit_lock(self, channel_id, *, signer):
        hook, self.on_lock = self.on_lock, None
        if hook:
            hook()
        super().request_commit_lock(channel_id, signer=signer)


def _books(tmp_path, chain):
    content = tmp_path / "content"
    loop = make_book(content, mnembook=chain, book_uuid="REQBK", channel_id=4)
    loop.define_request_type(signer="cust", committed_at=NOW)
    req = build_request("update_whoami", "abcdefgh", "5Asha", created_at=NOW, uuid="req-1",
                        params={"proposal_sha256": "c" * 64})
    loop.file_request(req, signer="cust", committed_at=NOW)
    console = make_book(content, mnembook=chain, book_uuid="REQBK", channel_id=4)   # the custodian's own writer
    return loop, console, req


def _leaf(book, req):
    book.refresh()
    return book.get_request(req["uuid"], created_at=req["created_at"])


def test_a_decision_landing_mid_advance_survives(tmp_path):
    chain = _RacingChain()
    loop, console, req = _books(tmp_path, chain)
    # the moment the loop takes the lock to anchor `in_progress`, the custodian's `rejected` lands first
    chain.on_lock = lambda: console.update_request_status(req["uuid"], "rejected", created_at=req["created_at"],
                                                          signer="cust", committed_at=LATER,
                                                          result={"reason": "declined by hand"})
    with pytest.raises(RequestChangedConcurrently, match="'pending' to 'rejected'"):
        loop.update_request_status(req["uuid"], "in_progress", created_at=req["created_at"], signer="cust",
                                   committed_at=LATER, result={"phase": "applying"})
    leaf = _leaf(loop, req)
    assert leaf["status"] == "rejected" and leaf["result"] == {"reason": "declined by hand"}


def test_a_retry_where_only_another_leaf_moved_still_lands_and_keeps_both(tmp_path):
    chain = _RacingChain()
    loop, console, req = _books(tmp_path, chain)
    other = build_request("grant_read", "BOOK", "5Bo", created_at=NOW, uuid="req-2")
    chain.on_lock = lambda: console.file_request(other, signer="cust", committed_at=LATER)
    loop.update_request_status(req["uuid"], "in_progress", created_at=req["created_at"], signer="cust",
                               committed_at=LATER, result={"phase": "applying"})
    assert _leaf(loop, req)["status"] == "in_progress"
    assert loop.get_request("req-2", created_at=NOW)["status"] == "pending"             # the racer's write stands


def test_a_retry_rebuilds_from_the_refreshed_leaf_same_status(tmp_path):
    """Another writer re-filed the SAME leaf without changing its status (a note on a pending leaf): the advance
    lands, built from the leaf as it is now, so the note is kept rather than wiped."""
    chain = _RacingChain()
    loop, console, req = _books(tmp_path, chain)
    chain.on_lock = lambda: console.update_request_status(req["uuid"], "pending", created_at=req["created_at"],
                                                          signer="cust", committed_at=LATER,
                                                          result={"note": "seen by the custodian"})
    loop.update_request_status(req["uuid"], "in_progress", created_at=req["created_at"], signer="cust",
                               committed_at=LATER, result={"phase": "applying"})
    leaf = _leaf(loop, req)
    assert leaf["status"] == "in_progress"
    assert leaf["result"] == {"note": "seen by the custodian", "phase": "applying"}


def test_a_stale_long_lived_reader_reads_the_live_leaf_before_deciding(tmp_path):
    """The loop's book was loaded earlier; the custodian decided since. The advance reads at the LIVE root, so it
    builds from `rejected` (and an advance from there is the caller's to make), never from the stale `pending`."""
    chain = ChainedMnembook()
    loop, console, req = _books(tmp_path, chain)
    loop._ensure_current()
    console.update_request_status(req["uuid"], "rejected", created_at=req["created_at"], signer="cust",
                                  committed_at=LATER, result={"reason": "no"})
    loop.update_request_status(req["uuid"], "rejected", created_at=req["created_at"], signer="cust",
                               committed_at=LATER, result={"seen": True})
    leaf = _leaf(loop, req)
    assert leaf["status"] == "rejected" and leaf["result"] == {"reason": "no", "seen": True}


def test_a_plain_advance_is_unchanged(tmp_path):
    loop, _, req = _books(tmp_path, ChainedMnembook())
    for status in ("in_progress", "done"):
        loop.update_request_status(req["uuid"], status, created_at=req["created_at"], signer="cust",
                                   committed_at=LATER, result={status: True})
    leaf = _leaf(loop, req)
    assert leaf["status"] == "done" and leaf["result"] == {"in_progress": True, "done": True}


# ---- (a) `expect_status`: the status the CALLER decided on ------------------------------------------------------

def test_expect_status_refuses_a_decision_that_landed_since_the_caller_read(tmp_path):
    """The caller read `pending` (its own copy), the custodian rejected, THEN the caller calls. The advance reads
    the live leaf, finds `rejected`, and refuses: the custodian's decision is not built over."""
    chain = ChainedMnembook()
    loop, console, req = _books(tmp_path, chain)
    seen = _leaf(loop, req)["status"]                               # the caller's read
    console.update_request_status(req["uuid"], "rejected", created_at=req["created_at"], signer="cust",
                                  committed_at=LATER, result={"reason": "declined by hand"})
    with pytest.raises(RequestChangedConcurrently, match="'rejected', not the 'pending'"):
        loop.update_request_status(req["uuid"], "in_progress", created_at=req["created_at"], signer="cust",
                                   committed_at=LATER, expect_status=seen)
    leaf = _leaf(console, req)
    assert leaf["status"] == "rejected" and leaf["result"] == {"reason": "declined by hand"}


def test_expect_status_matching_advances_and_unset_keeps_the_legacy_behaviour(tmp_path):
    loop, console, req = _books(tmp_path, ChainedMnembook())
    loop.update_request_status(req["uuid"], "in_progress", created_at=req["created_at"], signer="cust",
                               committed_at=LATER, expect_status="pending")
    assert _leaf(loop, req)["status"] == "in_progress"
    # no expect_status: builds from whatever is live, as before
    console.update_request_status(req["uuid"], "done", created_at=req["created_at"], signer="cust",
                                  committed_at=LATER, expect_status="in_progress")
    assert _leaf(loop, req)["status"] == "done"


def test_a_decision_between_the_read_and_the_call_on_a_long_lived_reader_is_not_overwritten(tmp_path):
    """The loop's book object is stale (loaded before the decision); `expect_status` is checked against the LIVE
    leaf, not the stale tree."""
    chain = ChainedMnembook()
    loop, console, req = _books(tmp_path, chain)
    loop._ensure_current()
    console.update_request_status(req["uuid"], "rejected", created_at=req["created_at"], signer="cust",
                                  committed_at=LATER)
    with pytest.raises(RequestChangedConcurrently):
        loop.update_request_status(req["uuid"], "done", created_at=req["created_at"], signer="cust",
                                   committed_at=LATER, expect_status="pending")
    assert _leaf(loop, req)["status"] == "rejected"


# ---- (b) a pull request's status advance pins its first attempt, like the others ---------------------------------

def _pr(target="BOOKA"):
    return build_request("pull_request", target, "5Asha", created_at=NOW,
                         params={"branch": "feat-x", "to_commit": "blake3://" + "a" * 64})


def _pr_books(tmp_path, chain):
    content = tmp_path / "content"
    loop = make_book(content, mnembook=chain, book_uuid="REQBK", channel_id=4)
    loop.define_request_type(signer="cust", committed_at=NOW)
    loop.file_request(_pr(), signer="cust", committed_at=NOW)
    console = make_book(content, mnembook=chain, book_uuid="REQBK", channel_id=4)
    return loop, console


def test_a_pr_decision_landing_between_the_read_and_the_write_is_not_overwritten(tmp_path):
    """The window the pin closes: the advance has read the leaf, and the decision lands before `file_request` takes
    its base. Unpinned, the first attempt took the (post-decision) live root as its base and anchored over it."""
    chain = ChainedMnembook()
    loop, console = _pr_books(tmp_path, chain)
    real = loop.file_request

    def decided_first(*a, **kw):
        loop.file_request = real
        console.update_pull_request_status("BOOKA", 1, "rejected", signer="cust", committed_at=LATER,
                                          result={"reason": "no"})
        return real(*a, **kw)
    loop.file_request = decided_first
    with pytest.raises(RequestChangedConcurrently, match="'pending' to 'rejected'"):
        loop.update_pull_request_status("BOOKA", 1, "in_progress", signer="cust", committed_at=LATER)
    loop.refresh()
    rec = loop.read_pull_request("BOOKA", 1)
    assert rec["status"] == "rejected" and rec["result"] == {"reason": "no"}


def test_a_pr_expect_status_refuses_and_a_plain_advance_still_lands(tmp_path):
    loop, console = _pr_books(tmp_path, ChainedMnembook())
    console.update_pull_request_status("BOOKA", 1, "rejected", signer="cust", committed_at=LATER)
    with pytest.raises(RequestChangedConcurrently):
        loop.update_pull_request_status("BOOKA", 1, "in_progress", signer="cust", committed_at=LATER,
                                        expect_status="pending")
    other, _ = _pr_books(tmp_path / "other", ChainedMnembook())
    other.update_pull_request_status("BOOKA", 1, "in_progress", signer="cust", committed_at=LATER,
                                     expect_status="pending")
    other.update_pull_request_status("BOOKA", 1, "done", signer="cust", committed_at=LATER,
                                     result={"merged": True}, expect_status="in_progress")
    assert other.read_pull_request("BOOKA", 1)["status"] == "done"


# ---- (c) `file_answer`: the custodian's answer gets the same gate and rebase -------------------------------------

def _answer(text):
    from physical.requests import respond_to_request
    return lambda base: respond_to_request(base, text, at=LATER, status="closed")


def test_an_answer_built_over_a_decision_that_landed_since_the_read_is_refused(tmp_path):
    chain = ChainedMnembook()
    loop, console, req = _books(tmp_path, chain)
    copy = _leaf(loop, req)                                          # the console's copy: `pending`
    console.update_request_status(req["uuid"], "rejected", created_at=req["created_at"], signer="cust",
                                  committed_at=LATER, result={"reason": "declined by hand"})
    with pytest.raises(RequestChangedConcurrently, match="'rejected', not the 'pending'"):
        loop.file_answer(copy, _answer("all fine"), signer="cust", committed_at=LATER,
                         expect_status=copy["status"])
    leaf = _leaf(loop, req)
    assert leaf["status"] == "rejected" and "response" not in leaf


def test_an_answer_whose_leaf_is_decided_mid_anchor_is_refused_not_overwritten(tmp_path):
    chain = _RacingChain()
    loop, console, req = _books(tmp_path, chain)
    copy = _leaf(loop, req)
    chain.on_lock = lambda: console.update_request_status(req["uuid"], "rejected", created_at=req["created_at"],
                                                          signer="cust", committed_at=LATER,
                                                          result={"reason": "declined by hand"})
    with pytest.raises(RequestChangedConcurrently, match="'pending' to 'rejected'"):
        loop.file_answer(copy, _answer("all fine"), signer="cust", committed_at=LATER,
                         expect_status=copy["status"])
    assert _leaf(loop, req)["status"] == "rejected"


def test_an_answer_builds_from_the_live_leaf_and_keeps_a_note_that_landed(tmp_path):
    """A note filed on the SAME status since the read is kept, not wiped by an answer built from the stale copy."""
    chain = ChainedMnembook()
    loop, console, req = _books(tmp_path, chain)
    copy = _leaf(loop, req)
    console.update_request_status(req["uuid"], "pending", created_at=req["created_at"], signer="cust",
                                  committed_at=LATER, result={"note": "seen"})
    loop.file_answer(copy, _answer("done and dusted"), signer="cust", committed_at=LATER,
                     expect_status=copy["status"])
    leaf = _leaf(loop, req)
    assert leaf["status"] == "closed" and leaf["response"] == "done and dusted"
    assert leaf["result"] == {"note": "seen"}


def test_an_answer_for_a_leaf_not_in_the_book_is_filed_as_given(tmp_path):
    loop, _, _ = _books(tmp_path, ChainedMnembook())
    fresh = build_request("message", "abcdefgh", "5Asha", created_at=NOW, uuid="req-9", params={"body": "hi"})
    loop.file_answer(fresh, _answer("hello"), signer="cust", committed_at=LATER, expect_status="pending")
    assert loop.get_request("req-9", created_at=NOW)["response"] == "hello"
