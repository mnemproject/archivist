"""A contended or conflicted `kilai push` FILES a `pull_request` — docs/kilai-pr-design.md §11 PR B.

Before this, `push(on_contention="pr")` was a parameter named for an act it did not perform: the `"pr"`
branch returned the string `"contended"` and nothing filed anything, while three skills and `push`'s own
docstring (`kilai.py:601`) described the filing as automatic. So the pins here are deliberately about the
RECORD LANDING, never about the outcome string — a `kind` check would have passed the whole time.

WHAT EACH PROPERTY IS PINNED BY, AND THE MUTATION THAT PROVES IT:

  1. CONTENDED FILES     `test_a_contended_push_files_a_pull_request_naming_the_tip`
                         mutation: drop the `_file_pr` call on the contended branch -> RED.
  2. CONFLICTED FILES    `test_a_conflicted_push_files_a_pull_request_carrying_the_merge_state`
                         mutation: same on the conflicts branch -> RED.
  3. FILE-AFTER-PUSH     `test_the_conflicted_lane_syncs_the_closure_out_before_it_files`
                         mutation: delete the `_sync_out` call on the conflicts branch -> RED. THE ONE
                         THAT MATTERS: that lane returns before ever reaching the ordinary sync-out, so
                         without this the PR names a tip living only on the contributor's fork. Asserted
                         by RESOLVING the tip from ORIGIN's store, not by spying on call order — a
                         resolvable tip is the property; the sync is only how it is achieved.
  4. SUCCESS FILES NOTHING  `test_a_landed_push_files_no_pull_request`
                         mutation: file unconditionally -> RED. A fast-forward is not a proposal.
  5. NO FILER, NO CHANGE `test_without_a_filer_the_outcomes_are_exactly_as_before`
                         mutation: make `pr_filer` default to a real filer -> RED. The seam is opt-in.
  6. FILER FAILURE IS NOT PUSH FAILURE  `test_a_raising_filer_does_not_mask_the_push_outcome`
                         mutation: let the exception propagate -> RED.

The suite drives the REAL `KilaiLocal.push` over `MetariumFake` and a real request book, so the filer under
test is `physical.requests.pull_request_filer` — not a stub. A stub filer would have been the easy way to
write points 1, 2 and 4, and it would have certified a filer that never touched a book (the
fake-kinder-than-production rule in mnem-build-loop §4c). The one place a stub IS used is point 6, where the
whole property is "the filer raised".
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
from content.gitbook import resolve_tree  # noqa: E402
from content.kilai import KilaiLocal  # noqa: E402
from physical.inventory import PrincipalBook  # noqa: E402
from physical.requests import pr_number_from_path, pull_request_filer  # noqa: E402

T1, T2, T3 = "2026-08-22T10:00:00Z", "2026-08-22T11:00:00Z", "2026-08-22T12:00:00Z"
KEY = generate_key()
REPO_CH, REQ_CH = 1, 4
REPO_BOOK, REQ_BOOK = "REPOBK", "REQBK"
CONTRIB = "5ContributorAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
AUTHOR = {"address": CONTRIB, "authored_at": T2}


def _origin(tmp_path):
    """An origin deployment holding a kilai repo book with `main` at one commit, plus the custodian's
    request book on its own channel — the two books a PR handoff spans."""
    chain = MetariumFake()
    for ch in (REPO_CH, REQ_CH):
        chain.actants[ch], chain.arikuris[ch], chain.locked_by[ch] = {"con", "mer"}, set(), None
    cfg = default_config("local", storage_dir=str(tmp_path / "origin-store"),
                         index_db_path=str(tmp_path / "origin.db"), inventory_channel_id=REQ_CH)
    stack = build_stack(cfg, chain_client=chain, content_key=KEY)
    stack.vcs_init(REPO_BOOK, REPO_CH, key=KEY, signer="mer", committed_at=T1)
    stack.commit(REPO_BOOK, "/worktrees/main/docs/a.txt", b"alpha", REPO_CH, key=KEY,
                 signer="mer", committed_at=T1)
    stack.vcs_commit(REPO_BOOK, REPO_CH, "main", "genesis", key=KEY, signer="mer",
                     author={"address": "5Merger", "authored_at": T1}, committed_at=T1)

    reqbook = PrincipalBook(Archiver(stack.make_store(REQ_BOOK), stack.mnembook),
                            channel_id=REQ_CH, book_uuid=REQ_BOOK, key=KEY,
                            repository=stack.repository)
    reqbook.define_request_type(signer="mer", committed_at=T1)
    return chain, stack, reqbook


def _fork(tmp_path, origin_stack, chain):
    """A local worktree cloned off origin, with its own store + projection."""
    cfg = default_config("local", storage_dir=str(tmp_path / "fork-store"),
                         index_db_path=str(tmp_path / "fork.db"), inventory_channel_id=REQ_CH)
    local_stack = build_stack(cfg, chain_client=chain, content_key=KEY)
    return KilaiLocal.clone(origin_book_uuid=REPO_BOOK, origin_channel_id=REPO_CH,
                            origin_stack=origin_stack, local_stack=local_stack, key=KEY,
                            project_path=str(tmp_path / "clone-project.json"), signer="con")


def _filer(reqbook):
    return pull_request_filer(reqbook, requester=CONTRIB, signer="con")


def _diverge_origin(stack, text=b"the maintainer moved main"):
    """Advance ORIGIN's main so the fork's push has to reconcile."""
    stack.commit(REPO_BOOK, "/worktrees/main/docs/a.txt", text, REPO_CH, key=KEY,
                 signer="mer", committed_at=T2)
    stack.vcs_commit(REPO_BOOK, REPO_CH, "main", "maintainer edit", key=KEY, signer="mer",
                     author={"address": "5Merger", "authored_at": T2}, committed_at=T2)


# =====================================================================================================
# 1 + 2 — the record lands, and carries what a merger needs
# =====================================================================================================

def test_a_contended_push_files_a_pull_request_naming_the_tip(tmp_path):
    """Another writer holds the commit-lock through the bounded retry. The push does not land, and the
    handoff is a FILED PR pointing at the branch tip — not a status string."""
    chain, ostack, reqbook = _origin(tmp_path)
    kl = _fork(tmp_path, ostack, chain)
    kl.file("main", "docs/b.txt", b"the contribution")
    kl.commit("main", "add b", author=AUTHOR, committed_at=T2)
    tip = kl.head("main")["commit_kuri"]

    chain.locked_by[REPO_CH] = "someone-else"          # held throughout ⇒ every acquire is refused
    res = kl.push("main", signer="con", author=AUTHOR, committed_at=T2, max_retries=2,
                  contention_backoff=0, pr_filer=_filer(reqbook))

    assert res.kind == "contended" and res.pr_error is None
    assert res.pr_number == 1 and res.pr_path == f"/requests/{REPO_BOOK}/pull-requests/1.yobj"
    (pr,) = reqbook.list_pull_requests(target_book=REPO_BOOK)
    assert pr["kind"] == "pull_request" and pr["status"] == "pending"
    assert pr["requester"] == CONTRIB and pr["target"] == REPO_BOOK
    assert pr["params"]["to_commit_kuri"] == tip        # the tip a merger reviews
    assert pr["params"]["reason"] == "contended" and pr["params"]["lane"] == "bundle"
    # `source_branch`, never `branch` — see test_the_record_never_claims_a_branch_on_the_target below
    assert pr["params"]["source_branch"] == "main" and "branch" not in pr["params"]
    assert pr["params"]["to_root_kuri"] == kl.book.root_kuri   # the fork root, so the record resolves
    # ...and the merger can actually resolve that tip from ORIGIN (property 3's subject, asserted here
    # too because a contended PR is worthless if the tip is fork-local).
    assert resolve_tree(ostack.book_store(REPO_BOOK), None, tip) is not None


def test_a_conflicted_push_files_a_pull_request_carrying_the_merge_state(tmp_path):
    """Origin moved the SAME path the fork changed ⇒ a real 3-way conflict. `on_conflict="defer"` files a
    `vcs_merge_state`, and the PR must point at it — that path is how a merger (or a different actant)
    finishes the reconcile, so a PR without it names a conflict nobody can pick up."""
    chain, ostack, reqbook = _origin(tmp_path)
    kl = _fork(tmp_path, ostack, chain)
    kl.file("main", "docs/a.txt", b"the contributor's version")
    kl.commit("main", "edit a", author=AUTHOR, committed_at=T2)
    _diverge_origin(ostack)                            # same path, different bytes

    res = kl.push("main", signer="con", author=AUTHOR, committed_at=T3, on_conflict="defer",
                  pr_filer=_filer(reqbook))

    assert res.kind == "conflicts" and res.pr_error is None
    assert res.merge_state_path and res.pr_number == 1
    (pr,) = reqbook.list_pull_requests(target_book=REPO_BOOK)
    assert pr["params"]["reason"] == "conflicted" and pr["params"]["lane"] == "bundle"
    assert pr["params"]["merge_state_path"] == res.merge_state_path
    # ...and the ROOT that path is resolvable against. Without it the merger navigating origin's
    # anchored root gets NotInTree: the blob is durable, reachable only through the fork root.
    assert pr["params"]["to_root_kuri"] == kl.book.root_kuri
    assert pr["params"]["conflict_paths"] == ["/docs/a.txt"]


# =====================================================================================================
# 3 — THE INVARIANT: file-after-push, on the lane that skips the ordinary sync
# =====================================================================================================

def test_the_conflicted_lane_syncs_the_closure_out_before_it_files(tmp_path):
    """A PR names a tip by kuri, so the tip's closure must be durable in ORIGIN's store before the record
    exists — else the merger resolves an attested pointer to nothing and cannot tell that from corruption.

    The conflicts lane returns from the merge step and NEVER reaches the ordinary sync-out, so this is the
    one place the invariant can silently fail. Asserted by resolving the tip and reading its bytes back
    THROUGH ORIGIN'S OWN STORE — the property is "a merger can review this", not "a function was called"."""
    chain, ostack, reqbook = _origin(tmp_path)
    kl = _fork(tmp_path, ostack, chain)
    kl.file("main", "docs/a.txt", b"the contributor's version")
    kl.commit("main", "edit a", author=AUTHOR, committed_at=T2)
    _diverge_origin(ostack)
    tip = kl.head("main")["commit_kuri"]
    origin_store = ostack.book_store(REPO_BOOK)
    assert not origin_store.has(tip), "control: the tip must be fork-local BEFORE the push"

    res = kl.push("main", signer="con", author=AUTHOR, committed_at=T3, on_conflict="defer",
                  pr_filer=_filer(reqbook))

    (pr,) = reqbook.list_pull_requests(target_book=REPO_BOOK)
    filed_tip = pr["params"]["to_commit_kuri"]
    assert filed_tip == tip
    # the merger's side, using only origin's store: commit -> vtree -> the proposed bytes
    assert origin_store.has(filed_tip), "the PR names a tip origin cannot resolve — file-after-push broken"
    tree = resolve_tree(origin_store, None, filed_tip)
    assert tree and origin_store.has(tree)
    # and the deferred merge state is durable too, or nobody can finish the reconcile
    assert res.merge_state_path


# =====================================================================================================
# 4 + 5 + 6 — the negative properties
# =====================================================================================================

def test_a_landed_push_files_no_pull_request(tmp_path):
    """A fast-forward is not a proposal. Pinned with a positive control first (the push really landed),
    so an assertion that "no PR exists" cannot pass because nothing happened at all."""
    chain, ostack, reqbook = _origin(tmp_path)
    kl = _fork(tmp_path, ostack, chain)
    kl.file("main", "docs/b.txt", b"the contribution")
    kl.commit("main", "add b", author=AUTHOR, committed_at=T2)

    res = kl.push("main", signer="con", author=AUTHOR, committed_at=T2, pr_filer=_filer(reqbook))

    assert res.kind in ("fast_forward", "merged")                    # the control: it LANDED
    assert chain.custodian_metadata[REPO_CH] == res.origin_root
    assert res.pr_number is None and res.pr_path is None
    assert reqbook.list_pull_requests(target_book=REPO_BOOK) == []


def test_without_a_filer_the_outcomes_are_exactly_as_before(tmp_path):
    """The seam is opt-in: no filer ⇒ no record and no sync, and the outcome strings are unchanged. This is
    what makes the change safe for every existing caller (ops scripts, the mnembyte writer, tests)."""
    chain, ostack, reqbook = _origin(tmp_path)
    kl = _fork(tmp_path, ostack, chain)
    kl.file("main", "docs/b.txt", b"the contribution")
    kl.commit("main", "add b", author=AUTHOR, committed_at=T2)
    chain.locked_by[REPO_CH] = "someone-else"

    res = kl.push("main", signer="con", author=AUTHOR, committed_at=T2, max_retries=2,
                  contention_backoff=0)               # no pr_filer

    assert res.kind == "contended"
    assert res.pr_number is None and res.pr_path is None and res.pr_error is None
    assert reqbook.list_pull_requests(target_book=REPO_BOOK) == []


def test_a_raising_filer_does_not_mask_the_push_outcome(tmp_path):
    """The push already happened (or already failed) and its result is the honest report. Losing that
    because the request book was unreachable would turn a recoverable "not landed, file a PR yourself"
    into a traceback about governance plumbing — so the failure is RECORDED, not raised."""
    chain, ostack, reqbook = _origin(tmp_path)
    kl = _fork(tmp_path, ostack, chain)
    kl.file("main", "docs/b.txt", b"the contribution")
    kl.commit("main", "add b", author=AUTHOR, committed_at=T2)
    chain.locked_by[REPO_CH] = "someone-else"

    def broken(**_kw):
        raise RuntimeError("request book unreachable")

    res = kl.push("main", signer="con", author=AUTHOR, committed_at=T2, max_retries=2,
                  contention_backoff=0, pr_filer=broken)

    assert res.kind == "contended"                    # the push outcome survives
    assert res.pr_number is None and res.pr_path is None
    assert res.pr_error and "request book unreachable" in res.pr_error


# =====================================================================================================
# the path/number inverse — small, but it is what the caller reports to a human
# =====================================================================================================

def test_pr_number_comes_from_the_path_the_filing_actually_wrote():
    assert pr_number_from_path("/requests/BK/pull-requests/7.yobj") == 7
    assert pr_number_from_path("/requests/BK/pull-requests/12.yobj") == 12
    for bad in ("/requests/BK/pull-requests/main.yobj", "/requests/BK/2026-08/22/uuid.yobj"):
        with pytest.raises(ValueError, match="not a pull-request queue path"):
            pr_number_from_path(bad)


def test_two_contended_pushes_take_distinct_queue_numbers(tmp_path):
    """The queue allocates per book, so a second handoff is #2 — the property `derive_request_path`'s
    pinned-base retry loop exists to hold. Pinned here because the filer reports N from the path it was
    given, and a filer that re-derived N would report 1 twice while the leaves were 1 and 2."""
    chain, ostack, reqbook = _origin(tmp_path)
    kl = _fork(tmp_path, ostack, chain)
    chain.locked_by[REPO_CH] = "someone-else"
    filer = _filer(reqbook)
    numbers = []
    for i, body in enumerate((b"one", b"two")):
        kl.file("main", f"docs/c{i}.txt", body)
        kl.commit("main", f"add c{i}", author=AUTHOR, committed_at=T2)
        res = kl.push("main", signer="con", author=AUTHOR, committed_at=T2, max_retries=1,
                      contention_backoff=0, pr_filer=filer)
        assert res.kind == "contended" and res.pr_error is None
        numbers.append(res.pr_number)
    assert numbers == [1, 2]
    assert [p["params"]["pr_number"] for p in reqbook.list_pull_requests(target_book=REPO_BOOK)] == [1, 2]


# =====================================================================================================
# the CLI's coordinate rule — pure, so the "both halves or neither" wall is actually exercised
# =====================================================================================================

def test_the_cli_refuses_half_a_request_book_coordinate():
    """`ops/kilai.py push --pr-book X` with no `--pr-channel` (or the reverse) is REFUSED, never filled
    in from elsewhere. Filing the leaf into a channel the request book does not live on anchors it
    against the wrong ACL and seals it with a key that channel's readers do not hold — so a coordinate
    pair is one fact, and naming either half means owning both (the `file-request-kilai.resolve_target`
    rule, which this mirrors deliberately rather than re-deciding).

    Pure and unit-tested because the live `_pr_filer` sits behind a worktree-state read and an env
    mnemonic, so neither this wall nor its message was reachable from a test before the extraction."""
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "ops"))
    import kilai as kilai_cli

    assert kilai_cli.pr_coords(None, None) is None            # neither → no filer, push behaves as before
    assert kilai_cli.pr_coords("REQBK", 4) == ("REQBK", 4)    # both → the pair
    for half in (("REQBK", None), (None, 4)):
        with pytest.raises(SystemExit, match="go together"):
            kilai_cli.pr_coords(*half)


# =====================================================================================================
# THE RECORD MUST BE THE RECORD ITS CONSUMER READS — the bug the PR-602 gate caught
# =====================================================================================================

def test_the_record_never_claims_a_branch_on_the_target(tmp_path):
    """A push handoff happens precisely BECAUSE the anchor did not land, so origin holds NO ref at the
    proposed tip — not on the conflicted lane and not on the contended one. The first draft filed
    `params["branch"] = <the fork's branch>`, and the merger's documented procedure reads `branch` as a
    ref ON THE TARGET: for a `push("main")` handoff that is `diff("main", "main")` — empty — and
    `vcs_merge(main -> main)` — a no-op — after which the PR is marked `done` and the contribution is
    silently gone. A record that reads correct and whose consumer does nothing.

    So: `source_branch` (informational, the fork's name), never `branch`; and `to_commit_kuri` is the
    authoritative pointer. Mutation: rename `source_branch` back to `branch` -> RED.

    Pinned on BOTH lanes, with a positive control that origin really has no such ref — otherwise this
    could pass on a rig where the branch never existed anywhere."""
    chain, ostack, reqbook = _origin(tmp_path)
    kl = _fork(tmp_path, ostack, chain)
    kl.file("main", "docs/b.txt", b"the contribution")
    kl.commit("main", "add b", author=AUTHOR, committed_at=T2)
    tip = kl.head("main")["commit_kuri"]
    chain.locked_by[REPO_CH] = "someone-else"

    res = kl.push("main", signer="con", author=AUTHOR, committed_at=T2, max_retries=2,
                  contention_backoff=0, pr_filer=_filer(reqbook))
    assert res.kind == "contended"
    (pr,) = reqbook.list_pull_requests(target_book=REPO_BOOK)
    params = pr["params"]

    assert "branch" not in params, (
        "a push handoff must NOT name a branch on the target — the merger would merge it and no-op")
    assert params["source_branch"] == "main"          # the fork's name, informational
    assert params["lane"] == "bundle"                 # ...and the lane says so
    # THE CONTROL: origin's `main` genuinely does NOT point at our tip, which is what makes the old
    # record actively wrong rather than merely redundant.
    from content.gitbook import GitBook
    origin_git = GitBook(ostack._book(REPO_BOOK, REPO_CH), key=KEY)
    assert origin_git.head("main")["commit_kuri"] != tip
    # and what the merger SHOULD use resolves from origin
    assert ostack.book_store(REPO_BOOK).has(params["to_commit_kuri"])


def test_a_failed_closure_sync_reports_instead_of_raising(tmp_path):
    """The conflict report is the honest outcome and is already complete when the sync runs, so a store
    that refuses the transfer must not turn "conflicted, here is the merge state" into a traceback —
    which would hit the no-write-grant contributor hardest, the very persona this lane exists for. Same
    principle `_file_pr` states one line later for the filer itself."""
    chain, ostack, reqbook = _origin(tmp_path)
    kl = _fork(tmp_path, ostack, chain)
    kl.file("main", "docs/a.txt", b"the contributor's version")
    kl.commit("main", "edit a", author=AUTHOR, committed_at=T2)
    _diverge_origin(ostack)

    def boom(*_a, **_kw):
        raise PermissionError("origin store refused the write")
    kl._sync_out = boom

    res = kl.push("main", signer="con", author=AUTHOR, committed_at=T3, on_conflict="defer",
                  pr_filer=_filer(reqbook))

    assert res.kind == "conflicts"                     # the honest outcome survives
    assert res.merge_state_path                        # ...with the handoff detail intact
    assert res.pr_number is None and "refused the write" in res.pr_error
    assert reqbook.list_pull_requests(target_book=REPO_BOOK) == []   # and no unresolvable PR was filed


def test_a_large_conflict_set_reports_its_TOTAL_not_just_the_listed_slice(tmp_path):
    """`conflict_paths` is capped at 64, so the record must say how many there really were — otherwise a
    merger reads 64 as the whole conflict set and plans a reconcile for a fraction of the work.

    Pinned because the first version named the field `conflict_paths_truncated` while storing the TOTAL:
    a reader summing "64 listed + N truncated" over-counted, and a boolean-sounding name holding an
    integer is exactly the field people use without checking. Mutation: drop the total -> RED.

    Driven through `_file_pr` directly with a synthesised conflict list: making 70 real 3-way conflicts
    would test `merge_trees`, not this."""
    chain, ostack, reqbook = _origin(tmp_path)
    kl = _fork(tmp_path, ostack, chain)
    kl.file("main", "docs/b.txt", b"x")
    kl.commit("main", "c", author=AUTHOR, committed_at=T2)

    res = kl.push("main", signer="con", author=AUTHOR, committed_at=T2)   # land it, then hand-build
    res.conflicts = [type("C", (), {"path": f"/docs/f{i}.txt"})() for i in range(70)]
    res.kind = "conflicts"
    kl._file_pr(res, _filer(reqbook), branch="main", reason="conflicted",
                base_commit_kuri=None, committed_at=T3)

    (pr,) = reqbook.list_pull_requests(target_book=REPO_BOOK)
    params = pr["params"]
    assert len(params["conflict_paths"]) == 64                 # the cap
    assert params["conflict_paths_total"] == 70                # ...and the truth about the rest
    assert "conflict_paths_truncated" not in params            # the misleading name is gone


def test_a_SEATLESS_push_raises_and_files_nothing(tmp_path):
    """THE PERSONA THIS LANE DOES NOT SERVE, pinned so the skills cannot quietly re-promise it.

    A principal who is not an actant on the target channel cannot anchor at all: the chain refuses the
    call. That refusal is neither lock contention nor a stale base, so `push` re-raises it — `--pr-book`
    files nothing, and no amount of wiring on THIS path changes that, because the failure is upstream of
    the handoff. Three skills promised a PR for this case; the promise was false.

    The seatless lane needs the delegated ingress (`physical.contribution.stage_contribution`, which has
    no caller yet — PR D). This test is the wall that keeps the docs honest until then: if someone makes
    a seatless push file a PR, this test goes red and they must update the skills in the same change."""
    chain, ostack, reqbook = _origin(tmp_path)
    kl = _fork(tmp_path, ostack, chain)
    kl.file("main", "docs/b.txt", b"the outsider's contribution")
    kl.commit("main", "add b", author=AUTHOR, committed_at=T2)

    chain.actants[REPO_CH] = {"mer"}          # "con" is NOT seated: a genuine non-actant
    with pytest.raises(Exception) as caught:
        kl.push("main", signer="con", author=AUTHOR, committed_at=T2, max_retries=2,
                contention_backoff=0, pr_filer=_filer(reqbook))
    # not swallowed into a status, and not mistaken for contention
    assert "Forbidden" in str(caught.value) or "forbidden" in str(caught.value).lower()
    assert reqbook.list_pull_requests(target_book=REPO_BOOK) == []
