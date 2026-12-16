"""The pull_request governance flow END-TO-END (slice C over slices A + Phase 0) — the actant
contributor lane, over the faithful chain double:

  contributor: commits on a FEATURE BRANCH of the repo book (the root flips to carry the branch
  ref + commits, MAIN untouched) and files `pull_request` #1 in the request book's per-book queue;
  merger: reads the queue, REVIEWS (`GitBook.diff main..feat` — Merkle-pruned, keyless), MERGES
  (`Stack.vcs_merge` — ONE anchored flip, the pinned-base discipline), advances the PR to `done`
  with the merge outcome.

Asserts the whole contract: MAIN's ref + the chain root advance to the merged state, the
contributor's content is readable from main, the PR's audit trail carries the merge result — and
`pull_request` is NEVER auto-approvable (not in the auto-approver's SUPPORTED_KINDS), the
always-human-gated wall."""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))

from _metarium_fake import MetariumFake  # noqa: E402

from bootstrap.plan import default_config  # noqa: E402
from bootstrap.stack import build_stack  # noqa: E402
from content.crypto import generate_key  # noqa: E402
from content.gitbook import GitBook  # noqa: E402
from physical.requests import build_request  # noqa: E402

T1, T2, T3 = "2026-07-06T10:00:00Z", "2026-07-06T11:00:00Z", "2026-07-06T12:00:00Z"
AUTHOR_C = {"address": "5ContributorAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA", "authored_at": T2}
AUTHOR_M = {"address": "5MergerAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA", "authored_at": T3}
KEY = generate_key()
REPO_CH, REQ_CH = 1, 4
REPO_BOOK = "REPOBK"


def _rig(tmp_path):
    """One deployment: a kilai repo book (ch1) + the custodian's request book (ch4), one chain."""
    chain = MetariumFake()
    for ch in (REPO_CH, REQ_CH):
        chain.actants[ch], chain.arikuris[ch], chain.locked_by[ch] = {"con", "mer"}, set(), None
    cfg = default_config("local", storage_dir=str(tmp_path / "store"),
                         index_db_path=str(tmp_path / "i.db"), inventory_channel_id=REQ_CH)
    stack = build_stack(cfg, chain_client=chain, content_key=KEY)

    stack.vcs_init(REPO_BOOK, REPO_CH, key=KEY, signer="mer", committed_at=T1)
    stack.commit(REPO_BOOK, "/worktrees/main/docs/a.txt", b"alpha", REPO_CH, key=KEY,
                 signer="mer", committed_at=T1)
    stack.vcs_commit(REPO_BOOK, REPO_CH, "main", "c1", key=KEY, signer="mer", author=AUTHOR_M,
                     committed_at=T1)

    from content.archiver import Archiver
    from physical.inventory import PrincipalBook
    reqbook = PrincipalBook(Archiver(stack.make_store("REQBK"), stack.mnembook),
                            channel_id=REQ_CH, book_uuid="REQBK", key=KEY,
                            repository=stack.repository)
    reqbook.define_request_type(signer="mer", committed_at=T1)
    return stack, chain, reqbook


def test_feature_branch_pr_reviewed_merged_and_done_end_to_end(tmp_path):
    stack, chain, reqbook = _rig(tmp_path)

    # ── the CONTRIBUTOR: a feature branch carrying the proposal — MAIN untouched ────────────────
    stack.vcs_branch(REPO_BOOK, REPO_CH, "feat-notes", "main", key=KEY, signer="con",
                     committed_at=T2)
    stack.commit(REPO_BOOK, "/worktrees/feat-notes/docs/notes.md", b"the proposed notes",
                 REPO_CH, key=KEY, signer="con", committed_at=T2)
    vc = stack.vcs_commit(REPO_BOOK, REPO_CH, "feat-notes", "add notes", key=KEY, signer="con",
                          author=AUTHOR_C, committed_at=T2)
    assert vc.commit_kuri is not None                            # the branch flip anchored
    repo_book = stack._book(REPO_BOOK, REPO_CH)
    git = GitBook(repo_book, key=KEY)
    main_before = git.head("main")["commit_kuri"]
    feat_head = git.head("feat-notes")["commit_kuri"]
    assert main_before != feat_head                              # the branch flipped; MAIN did not move

    # …and files PR #1 in the request book's per-book queue
    pr = build_request("pull_request", REPO_BOOK, AUTHOR_C["address"], created_at=T2,
                       params={"branch": "feat-notes", "to_commit_kuri": feat_head})
    _kuri, path = reqbook.file_request(pr, signer="con", committed_at=T2)
    assert path == f"/requests/{REPO_BOOK}/pull-requests/1.yobj"

    # ── the MERGER: read the queue → review the diff → merge → advance the PR ───────────────────
    (pending,) = reqbook.list_pull_requests(target_book=REPO_BOOK, status="pending")
    assert pending["params"]["pr_number"] == 1
    reqbook.update_pull_request_status(REPO_BOOK, 1, "in_progress", signer="mer", committed_at=T3)

    changes = git.diff("main", pending["params"]["branch"])       # the REVIEW — keyless, Merkle-pruned
    assert [(c.change, c.path) for c in changes] == [("added", "/docs/notes.md")]

    out = stack.vcs_merge(REPO_BOOK, REPO_CH, pending["params"]["branch"], "main", key=KEY,
                          signer="mer", author=AUTHOR_M, committed_at=T3)
    assert out.commit_kuri is not None                            # the merge flip anchored
    assert out.result.kind in ("fast_forward", "merged")

    reqbook.update_pull_request_status(
        REPO_BOOK, 1, "done", signer="mer", committed_at=T3,
        result={"merged_into": "main", "merge_kind": out.result.kind,
                "merge_commit_kuri": out.result.commit_kuri or feat_head})

    # ── the contract ─────────────────────────────────────────────────────────────────────────────
    main_after = git.head("main")["commit_kuri"]
    assert main_after != main_before                              # MAIN advanced to the merged state
    assert git.read("main", "docs/notes.md", key=KEY) == b"the proposed notes"
    assert chain.custodian_metadata[REPO_CH] == repo_book.root_kuri   # the chain root moved WITH it
    (done,) = reqbook.list_pull_requests(target_book=REPO_BOOK)
    assert done["status"] == "done" and done["result"]["merged_into"] == "main"
    # the request book's own root is anchored too (the PR audit trail is chain-reachable)
    assert chain.custodian_metadata[REQ_CH] == reqbook.root_kuri


def test_pull_request_is_never_on_the_auto_approver_allowlist():
    """The always-human-gated wall: a merge is an operator's judgement — no decision_policy rule can
    auto-sign it, because the executor simply cannot execute the kind."""
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                    "services", "autoapprover"))
    from autoapprover.execute import FULLY_AUTONOMOUS_KINDS, SUPPORTED_KINDS
    assert "pull_request" not in SUPPORTED_KINDS
    assert "pull_request" not in FULLY_AUTONOMOUS_KINDS
