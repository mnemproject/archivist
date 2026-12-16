"""pull_request — the per-book numbered PR queue in the request book (slice C of the treebook
design). ADDITIVE: every existing kind, its date-sharded layout, and the loop's cursor semantics
stay exactly as they were; a `pull_request` is ONE MORE kind, filed at
`requests/<target-book>/pull-requests/<N>.yobj` and read via the dedicated `list_pull_requests`
lane. Always human-gated at fulfilment (never on the auto-approver allowlist)."""
import pytest

from _invkit import ChainedMnembook, make_book

from physical.requests import (REQUEST_KINDS, build_request, next_pr_number, pr_prefix,
                               pr_shard_path, shard_path)

NOW = "2026-07-06T12:00:00Z"
SS58 = "5Contributor"
BOOK_A, BOOK_B = "aaaa1111-repo-book", "bbbb2222-repo-book"


def _request_book(tmp_path):
    inv = make_book(tmp_path / "content", mnembook=ChainedMnembook(), book_uuid="REQBK", channel_id=4)
    inv.define_request_type(signer="custodian", committed_at=NOW)
    return inv


def _pr(target, *, branch="feat-x", to_commit="blake3://" + "a" * 64, requester=SS58, **params):
    return build_request("pull_request", target, requester, created_at=NOW,
                         params={"branch": branch, "to_commit_kuri": to_commit, **params})


def test_pull_request_files_into_the_target_books_numbered_queue(tmp_path):
    inv = _request_book(tmp_path)
    kuri, path = inv.file_request(_pr(BOOK_A), signer="custodian", committed_at=NOW)
    assert path == f"/requests/{BOOK_A}/pull-requests/1.yobj"      # PR #1 — the numbered queue
    assert kuri.startswith("blake3://")

    (rec,) = inv.list_pull_requests(target_book=BOOK_A)
    assert rec["kind"] == "pull_request" and rec["status"] == "pending"
    assert rec["params"]["pr_number"] == 1                         # the number is ON the record
    assert rec["params"]["branch"] == "feat-x"                     # the proposed change set survives


def test_numbering_is_per_target_book_and_monotonic(tmp_path):
    inv = _request_book(tmp_path)
    _k, p1 = inv.file_request(_pr(BOOK_A, branch="one"), signer="c", committed_at=NOW)
    _k, p2 = inv.file_request(_pr(BOOK_A, branch="two", to_commit="blake3://" + "b" * 64),
                              signer="c", committed_at=NOW)
    _k, p3 = inv.file_request(_pr(BOOK_B, branch="other"), signer="c", committed_at=NOW)
    assert p1.endswith(f"{BOOK_A}/pull-requests/1.yobj")
    assert p2.endswith(f"{BOOK_A}/pull-requests/2.yobj")           # A's queue advances…
    assert p3.endswith(f"{BOOK_B}/pull-requests/1.yobj")           # …B's starts at 1 (per-book)
    assert next_pr_number(inv._tree, BOOK_A) == 3

    both = inv.list_pull_requests()
    assert [(r["target"], r["params"]["pr_number"]) for r in both] == \
        [(BOOK_A, 1), (BOOK_A, 2), (BOOK_B, 1)]                    # number-ordered per book


def test_existing_kinds_and_the_dated_cursor_lane_stay_untouched(tmp_path):
    """The regression wall: a create_book request files at its date shard and the loop's cursor feed
    (`list_requests`) sees it — and NEVER a pull_request (whose path carries no (date, uuid) cursor
    key; it would reappear on every page). The PR lane is `list_pull_requests`, and only that."""
    inv = _request_book(tmp_path)
    ask = build_request("create_book", "field-notes", SS58, created_at=NOW,
                        params={"project_id": "loops"})
    _kuri, path = inv.file_request(ask, signer="c", committed_at=NOW)
    assert path == shard_path(NOW, ask["uuid"])                    # the date shard, exactly as before
    inv.file_request(_pr(BOOK_A), signer="c", committed_at=NOW)

    feed = inv.list_requests()
    assert [r["kind"] for r in feed] == ["create_book"]            # the cursor lane: no PRs, no noise
    feed_after = inv.list_requests(after=ask["uuid"], after_date=NOW)
    assert feed_after == []                                        # cursor semantics intact

    prs = inv.list_pull_requests()
    assert [r["kind"] for r in prs] == ["pull_request"]            # the PR lane: only PRs
    # and the ordinary status advance still works for the existing kind
    inv.update_request_status(ask["uuid"], "in_progress", created_at=NOW, signer="c",
                              committed_at=NOW)
    assert inv.list_requests()[0]["status"] == "in_progress"


def test_status_advance_refiles_the_same_numbered_leaf_with_the_merge_result(tmp_path):
    """The merger's act: review → merge → `done` with the merge outcome in `result`. The advance
    re-files PR #N at ITS OWN leaf (the review trail lives at one path); the number never moves."""
    inv = _request_book(tmp_path)
    inv.file_request(_pr(BOOK_A), signer="c", committed_at=NOW)

    _kuri, path = inv.update_pull_request_status(BOOK_A, 1, "in_progress",
                                                 signer="c", committed_at=NOW)
    assert path == pr_shard_path(BOOK_A, 1)                        # the SAME numbered leaf
    merge_result = {"merge_commit_kuri": "blake3://" + "c" * 64, "merged_into": "main"}
    inv.update_pull_request_status(BOOK_A, 1, "done", signer="c", committed_at=NOW,
                                   result=merge_result)

    (rec,) = inv.list_pull_requests(target_book=BOOK_A)
    assert rec["status"] == "done" and rec["result"] == merge_result
    assert rec["params"]["pr_number"] == 1                         # identity preserved across advances
    assert rec["params"]["branch"] == "feat-x"                     # the proposed change set preserved
    assert next_pr_number(inv._tree, BOOK_A) == 2                  # the queue advances past a merged PR
    with pytest.raises(KeyError, match="no pull request #7"):
        inv.update_pull_request_status(BOOK_A, 7, "done", signer="c", committed_at=NOW)


def test_pull_request_is_a_closed_vocab_member_and_builder_validates(tmp_path):
    assert "pull_request" in REQUEST_KINDS
    with pytest.raises(ValueError, match="target_book"):
        pr_prefix("")
    with pytest.raises(ValueError, match="pr number"):
        pr_shard_path(BOOK_A, 0)
    # a pull_request with different params (branches) coexists; identical re-asks supersede
    a = _pr(BOOK_A, branch="one")
    b = _pr(BOOK_A, branch="two")
    assert a["uuid"] != b["uuid"]
    assert _pr(BOOK_A, branch="one")["uuid"] == a["uuid"]


# ---- the PR leaf's TIMELINE has a subject, because `file_request` writes one -------------------------


class _Signer:
    """`.ss58_address` + `.sign`, signing DIFFERENTLY each call — the real sr25519 does (five distinct
    signatures over identical bytes, measured), and a deterministic double would hide the one cost this
    whole change carries."""

    ss58_address = "5Hb5XFssPqSFBJJQbbPNRxYnsb7jwKDjAeP33fkmqMhymARm"

    def __init__(self):
        self.n = 0

    def sign(self, message: bytes) -> bytes:
        self.n += 1
        return b"\xcd" * 63 + bytes([self.n])


def test_filing_a_request_gives_its_commit_a_SIGNER_AND_A_SUBJECT(tmp_path):
    """THE HALF THAT WAS DECLARED AND NEVER CALLED. `Databook.anchor` gained a `summary=` parameter and
    NOTHING passed it — none of the thirteen `self.anchor(...)` sites — so `path_history` reported
    `title: None` for every row while the parameter sat there looking like the fix. A timeline with no
    "what" is barely better than one with no "who", and a parameter with no caller is the exact shape
    this branch's review has been about.

    `file_request` is where every request write funnels — the ingress filer, the status advances, the
    `respond_to_request` re-file — so one call site covers them all.

    Mutations: drop `summary=` at the call site -> RED. Drop `signer=`/`summary=` from
    `Databook.anchor`'s `build_commit` -> RED.
    """
    from content.commit import path_history

    signer = _Signer()
    inv = make_book(tmp_path / "content", mnembook=ChainedMnembook(), book_uuid="REQBK", channel_id=4)
    inv.define_request_type(signer=signer, committed_at=NOW)
    _kuri, path = inv.file_request(_pr(BOOK_A), signer=signer, committed_at=NOW)

    head = inv.archiver.mnembook.channel_commit_head(4)
    out = path_history(inv.archiver.store, head, path)
    assert out["versions"], f"no recorded version for {path}"
    v = out["versions"][0]
    assert v["signer"] == _Signer.ss58_address, "the filing commit is unattributed"
    assert v["title"], "the filing commit has no subject, so the timeline row is blank"
    # DETERMINISTIC, and named as the property that keeps this free: the summary rides inside the signed
    # commit, so a title derived from anything volatile (a clock, a uuid) would add body drift on top of
    # the signature drift that is already unavoidable.
    assert "pull_request" in v["title"] and BOOK_A in v["title"], v["title"]

    inv2 = make_book(tmp_path / "content2", mnembook=ChainedMnembook(), book_uuid="REQBK", channel_id=4)
    inv2.define_request_type(signer=_Signer(), committed_at=NOW)
    _k2, _p2 = inv2.file_request(_pr(BOOK_A), signer=_Signer(), committed_at=NOW)
    head2 = inv2.archiver.mnembook.channel_commit_head(4)
    t2 = path_history(inv2.archiver.store, head2, path)["versions"][0]["title"]
    assert t2 == v["title"], "the title is not deterministic across two identical filings"
