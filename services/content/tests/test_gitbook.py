"""kilai porcelain: the git verbs over a TreeBook — init/commit/branch/merge/tag/diff/log/read,
every write a cleartext structural leaf in the book's own anchored tree, so the WHOLE repo (refs,
DAG, worktrees) reconstructs from any root kuri alone."""
import pytest

from content.archiver import Archiver
from content.cascade import DEFAULT_LEAF_YTYPE, Leaf
from content.crypto import generate_key
from content.gitbook import (CoherenceError, GitBook, GitBookError, NonFastForward,
                             validate_coherence)
from content.navigate import NotInTree, walk_leaf_entries
from content.kilai_types import build_vcs_commit, commit_path, head_path
from content.store import ContentStore, LocalDirBackend
from content.treebook import TreeBook

T0 = "2026-07-04T00:00:00Z"
T1 = "2026-07-04T02:00:00Z"
AUTHOR = {"address": "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY", "authored_at": T0}


class _FakeMnembook:
    def add_arikuri(self, kuri, channel_id, *, signer):
        pass


@pytest.fixture()
def key():
    return generate_key()


@pytest.fixture()
def repo(tmp_path, key):
    """An initialized kilai repo book, plus its GitBook."""
    book = TreeBook(Archiver(ContentStore(LocalDirBackend(tmp_path)), _FakeMnembook()),
                    channel_id=7, book_uuid="RB")
    g = GitBook(book, key=key)
    g.init(key=key, signer="s")
    return g


def _write(g, branch, rel, data, key):
    g.book.file(f"/worktrees/{branch}{rel}", data, key=key, signer="s")


def test_init_is_idempotent_and_main_is_unborn(repo, key):
    meta = repo.init(key=key, signer="s")                   # second init: same repo, no error
    assert meta["default_branch"] == "main" and meta["protocol_version"] == "1.0.0"
    assert repo.head("main") is None                        # no pointerless refs
    with pytest.raises(GitBookError):
        repo.commit("main", "empty", author=AUTHOR, committed_at=T0)   # nothing to snapshot


def test_commit_builds_the_dag_and_refuses_empty(repo, key):
    _write(repo, "main", "/a.txt", b"one", key)
    c1 = repo.commit("main", "c1", author=AUTHOR, committed_at=T0)
    assert repo.head("main")["commit_kuri"] == c1
    assert repo.book.resolve(commit_path(c1)) == c1         # the oid IS the filed leaf's kuri

    with pytest.raises(GitBookError):                       # unchanged tree ⇒ refuse
        repo.commit("main", "again", author=AUTHOR, committed_at=T0)

    _write(repo, "main", "/a.txt", b"two", key)
    c2 = repo.commit("main", "c2", author=AUTHOR, committed_at="2026-07-04T01:00:00Z")
    log = list(repo.log("main"))
    assert [k for k, _ in log] == [c2, c1]
    assert log[0][1]["parents"] == [c1] and log[0][1]["generation"] == 2
    assert log[1][1]["parents"] == [] and log[1][1]["generation"] == 1


def test_branch_materializes_and_shares_content(repo, key):
    _write(repo, "main", "/docs/a.txt", b"alpha", key)
    c1 = repo.commit("main", "c1", author=AUTHOR, committed_at=T0)
    assert repo.branch("draft", "main") == c1
    # the SAME leaf kuri serves both worktrees — zero content copied
    assert repo.book.resolve("/worktrees/draft/docs/a.txt") == repo.book.resolve("/worktrees/main/docs/a.txt")
    assert repo.read("draft", "/docs/a.txt", key=key) == b"alpha"
    with pytest.raises(GitBookError):
        repo.branch("draft", "main")                        # already exists
    with pytest.raises(GitBookError):
        repo.branch("orphan", "nowhere")                    # no pointerless refs


def test_fast_forward_merge_is_pure_pointer_and_worktree_motion(repo, key):
    _write(repo, "main", "/a.txt", b"base", key)
    repo.commit("main", "c1", author=AUTHOR, committed_at=T0)
    repo.branch("draft", "main")
    _write(repo, "draft", "/b.txt", b"branch work", key)
    c2 = repo.commit("draft", "c2", author=AUTHOR, committed_at=T0)

    out = repo.merge("draft", "main", author=AUTHOR, committed_at=T0)
    assert out.kind == "fast_forward" and out.commit_kuri == c2
    assert repo.head("main")["commit_kuri"] == c2           # no new commit minted
    assert repo.read("main", "/b.txt", key=key) == b"branch work"

    assert repo.merge("draft", "main", author=AUTHOR, committed_at=T0).kind == "up_to_date"


def test_three_way_merge_records_two_parents(repo, key):
    _write(repo, "main", "/a.txt", b"base", key)
    c1 = repo.commit("main", "c1", author=AUTHOR, committed_at=T0)
    repo.branch("draft", "main")
    _write(repo, "main", "/x.txt", b"on main", key)
    cm = repo.commit("main", "cm", author=AUTHOR, committed_at=T0)
    _write(repo, "draft", "/y.txt", b"on draft", key)
    cd = repo.commit("draft", "cd", author=AUTHOR, committed_at=T0)

    out = repo.merge("draft", "main", author=AUTHOR, committed_at="2026-07-04T02:00:00Z")
    assert out.kind == "merged" and not out.base_ambiguous
    merge_commit = dict(repo.log("main"))[out.commit_kuri]
    assert merge_commit["parents"] == [cm, cd]              # first parent = the branch merged into
    assert merge_commit["merge"] == {"base_kuri": c1, "strategy": "three-way"}
    assert repo.read("main", "/x.txt", key=key) == b"on main"
    assert repo.read("main", "/y.txt", key=key) == b"on draft"
    # full-DAG log sees both sides; first-parent log skips draft's commit
    assert set(dict(repo.log("main"))) == {out.commit_kuri, cm, cd, c1}
    assert [k for k, _ in repo.log("main", first_parent=True)] == [out.commit_kuri, cm, c1]


def test_conflicting_merge_is_report_first(repo, key):
    _write(repo, "main", "/a.txt", b"base", key)
    repo.commit("main", "c1", author=AUTHOR, committed_at=T0)
    repo.branch("draft", "main")
    _write(repo, "main", "/a.txt", b"ours", key)
    cm = repo.commit("main", "cm", author=AUTHOR, committed_at=T0)
    _write(repo, "draft", "/a.txt", b"theirs", key)
    repo.commit("draft", "cd", author=AUTHOR, committed_at=T0)

    root_before = repo.book.root_kuri
    out = repo.merge("draft", "main", author=AUTHOR, committed_at=T0)
    assert out.kind == "conflicts"
    (c,) = out.conflicts
    assert c.path == "/a.txt" and c.base_kuri and c.ours_kuri and c.theirs_kuri
    assert repo.book.root_kuri == root_before               # NOTHING was written
    assert repo.head("main")["commit_kuri"] == cm


def test_non_fast_forward_ref_move_is_refused(repo, key):
    _write(repo, "main", "/a.txt", b"base", key)
    repo.commit("main", "c1", author=AUTHOR, committed_at=T0)
    repo.branch("draft", "main")
    _write(repo, "main", "/a.txt", b"ours", key)
    repo.commit("main", "cm", author=AUTHOR, committed_at=T0)
    _write(repo, "draft", "/a.txt", b"theirs", key)
    cd = repo.commit("draft", "cd", author=AUTHOR, committed_at=T0)
    with pytest.raises(NonFastForward):                     # cd is not a descendant of main's head
        repo._guard_advance("main", cd)


def test_tag_is_immutable_and_resolvable(repo, key):
    _write(repo, "main", "/a.txt", b"v1 content", key)
    c1 = repo.commit("main", "c1", author=AUTHOR, committed_at=T0)
    repo.tag("v1.0.0", "main", tagger={"address": AUTHOR["address"], "tagged_at": T0},
             message="first release")
    _write(repo, "main", "/a.txt", b"v2 content", key)
    repo.commit("main", "c2", author=AUTHOR, committed_at=T0)

    assert repo.resolve_tree("tags/v1.0.0") == repo.resolve_tree(c1)   # the tag pins the snapshot
    assert repo.read("tags/v1.0.0", "/a.txt", key=key) == b"v1 content"
    with pytest.raises(GitBookError):
        repo.tag("v1.0.0", "main")


def test_delete_branch_prunes_ref_and_worktree_but_never_history(repo, key):
    _write(repo, "main", "/a.txt", b"base", key)
    repo.commit("main", "c1", author=AUTHOR, committed_at=T0)
    repo.branch("draft", "main")
    _write(repo, "draft", "/b.txt", b"work", key)
    cd = repo.commit("draft", "cd", author=AUTHOR, committed_at=T0)
    repo.merge("draft", "main", author=AUTHOR, committed_at=T0)

    repo.delete_branch("draft")
    assert repo.head("draft") is None
    with pytest.raises(NotInTree):
        repo.book.resolve("/worktrees/draft/b.txt")
    assert repo.book.resolve(commit_path(cd)) == cd         # commits stay filed forever
    with pytest.raises(GitBookError):
        repo.delete_branch("main")                          # protected


def test_status_and_diff(repo, key):
    _write(repo, "main", "/a.txt", b"one", key)
    repo.commit("main", "c1", author=AUTHOR, committed_at=T0)
    assert repo.status("main") == []                        # clean after commit
    _write(repo, "main", "/a.txt", b"two!", key)
    (only,) = repo.status("main")
    assert (only.path, only.change) == ("/a.txt", "modified")
    repo.commit("main", "c2", author=AUTHOR, committed_at=T0)

    repo.branch("draft", "main")
    _write(repo, "draft", "/new.txt", b"n", key)
    repo.commit("draft", "cd", author=AUTHOR, committed_at=T0)
    (only,) = repo.diff("main", "draft")
    assert (only.path, only.change) == ("/new.txt", "added")


def test_whole_repo_reconstructs_from_the_root_kuri_alone(repo, key, tmp_path):
    """The chain-anchor property: TreeBook.load(root) rebuilds refs, DAG, and worktrees — a
    follower that synced the root has the entire repository."""
    _write(repo, "main", "/a.txt", b"alpha", key)
    c1 = repo.commit("main", "c1", author=AUTHOR, committed_at=T0)
    repo.branch("draft", "main")
    _write(repo, "draft", "/b.txt", b"beta", key)
    repo.commit("draft", "cd", author=AUTHOR, committed_at=T0)
    repo.merge("draft", "main", author=AUTHOR, committed_at=T0)
    root = repo.book.root_kuri

    fresh = TreeBook(repo.book.archiver, channel_id=7, book_uuid="RB")   # same store, blank state
    fresh.load(root)
    g2 = GitBook(fresh, key=key)
    assert g2.head("main")["commit_kuri"] == repo.head("main")["commit_kuri"]
    assert dict(g2.log("main")).keys() == dict(repo.log("main")).keys()
    assert g2.read("main", "/b.txt", key=key) == b"beta"
    assert g2.read(c1, "/a.txt", key=key) == b"alpha"       # historical read by commit oid


# --- deferred merges (vcs_merge_state) ---------------------------------------------------


def _diverge(repo, key):
    """main and draft diverged with conflicts on /a /b /c and delete-vs-modify on /d.
    Returns (ours_head, theirs_head)."""
    for rel in ("/a.txt", "/b.txt", "/c.txt", "/d.txt"):
        _write(repo, "main", rel, b"base " + rel.encode(), key)
    repo.commit("main", "base", author=AUTHOR, committed_at=T0)
    repo.branch("draft", "main")
    for rel in ("/a.txt", "/b.txt", "/c.txt", "/d.txt"):
        _write(repo, "main", rel, b"ours " + rel.encode(), key)
    ours = repo.commit("main", "ours", author=AUTHOR, committed_at=T0)
    for rel in ("/a.txt", "/b.txt", "/c.txt"):
        _write(repo, "draft", rel, b"theirs " + rel.encode(), key)
    repo.book.unfile("/worktrees/draft/d.txt")
    theirs = repo.commit("draft", "theirs", author=AUTHOR, committed_at=T0)
    return ours, theirs


def test_deferred_merge_files_a_sharded_open_state(repo, key):
    ours, theirs = _diverge(repo, key)
    out = repo.merge("draft", "main", author=AUTHOR, committed_at=T0, defer=True)
    assert out.kind == "conflicts" and len(out.conflicts) == 4
    path = out.merge_state_path
    uuid_hex = path.rsplit("/", 1)[-1][: -len(".yobj")]
    assert path == f"/repo/merges/{uuid_hex[:2]}/{uuid_hex}.yobj"   # aa = first 2 hex, sharded
    state = repo.merge_state(path)
    assert state["status"] == "open" and state["ours_ref"] == "heads/main"
    assert (state["ours_commit_kuri"], state["theirs_commit_kuri"]) == (ours, theirs)
    assert {c["path"] for c in state["conflicts"]} == {"/a.txt", "/b.txt", "/c.txt", "/d.txt"}
    d = next(c for c in state["conflicts"] if c["path"] == "/d.txt")
    assert "theirs_kuri" not in d and d["ours_kuri"]        # absent side OMITTED, never null
    assert repo.head("main")["commit_kuri"] == ours          # the ref did NOT move


def test_resolve_merge_validates_choices_and_finish_requires_all(repo, key):
    _diverge(repo, key)
    out = repo.merge("draft", "main", author=AUTHOR, committed_at=T0, defer=True)
    with pytest.raises(GitBookError):
        repo.resolve_merge(out.merge_state_path, {"/nope.txt": "ours"})   # no such conflict
    with pytest.raises(GitBookError):
        repo.resolve_merge(out.merge_state_path, {"/a.txt": "keep"})      # no such choice
    with pytest.raises(GitBookError):
        repo.resolve_merge(out.merge_state_path, {"/a.txt": {"choice": "manual"}})  # kuri required
    with pytest.raises(GitBookError):                                     # only manual takes a kuri
        repo.resolve_merge(out.merge_state_path, {"/a.txt": {"choice": "ours", "kuri": "blake3://" + "ab" * 32}})
    state = repo.resolve_merge(out.merge_state_path, {"/a.txt": "ours"})  # partial is fine
    (a,) = [c for c in state["conflicts"] if c["path"] == "/a.txt"]
    assert a["resolution"] == {"choice": "ours"}
    with pytest.raises(GitBookError):                                     # three still unresolved
        repo.finish_merge(out.merge_state_path, author=AUTHOR, committed_at=T1)


def test_deferred_merge_is_finishable_by_a_different_actant_after_reload(repo, key):
    """THE deferral property (spec §4.5): the state survives reload-from-root — a fresh TreeBook
    on the anchored root alone can resolve every triple and finish the merge."""
    ours, theirs = _diverge(repo, key)
    out = repo.merge("draft", "main", author=AUTHOR, committed_at=T0, defer=True)

    fresh = TreeBook(repo.book.archiver, channel_id=7, book_uuid="RB")   # the other actant
    fresh.load(repo.book.root_kuri)
    g2 = GitBook(fresh, key=key)
    manual = fresh.archiver.archive(b"hand-merged c", 7, key=key)        # sealed resolved bytes
    g2.resolve_merge(out.merge_state_path,
                     {"/a.txt": "ours", "/b.txt": "theirs", "/d.txt": "delete"})
    g2.resolve_merge(out.merge_state_path,
                     {"/c.txt": {"choice": "manual", "kuri": manual, "size": len(b"hand-merged c")}})
    done = g2.finish_merge(out.merge_state_path, author=AUTHOR, committed_at=T1)

    assert done.kind == "merged" and done.merge_state_path == out.merge_state_path
    merge_commit = dict(g2.log("main"))[done.commit_kuri]
    assert merge_commit["parents"] == [ours, theirs]         # first parent = the branch merged into
    assert merge_commit["merge"]["strategy"] == "manual"
    assert g2.read("main", "/a.txt", key=key) == b"ours /a.txt"
    assert g2.read("main", "/b.txt", key=key) == b"theirs /b.txt"
    assert g2.read("main", "/c.txt", key=key) == b"hand-merged c"
    with pytest.raises(NotInTree):
        g2.read("main", "/d.txt", key=key)                   # the delete choice
    assert fresh.retrieve("/worktrees/main/c.txt", key=key) == b"hand-merged c"  # worktree synced
    assert g2.merge_state(out.merge_state_path)["status"] == "resolved"
    with pytest.raises(GitBookError):                        # finishing twice is refused
        g2.finish_merge(out.merge_state_path, author=AUTHOR, committed_at=T1)


def test_finish_merge_refuses_a_moved_head_and_abandon_closes_the_state(repo, key):
    _diverge(repo, key)
    out = repo.merge("draft", "main", author=AUTHOR, committed_at=T0, defer=True)
    repo.resolve_merge(out.merge_state_path, {"/a.txt": "ours", "/b.txt": "ours",
                                              "/c.txt": "ours", "/d.txt": "delete"})
    _write(repo, "main", "/e.txt", b"more", key)
    repo.commit("main", "moved on", author=AUTHOR, committed_at=T1)
    with pytest.raises(GitBookError):                        # ours_commit_kuri is stale now
        repo.finish_merge(out.merge_state_path, author=AUTHOR, committed_at=T1)
    assert repo.abandon_merge(out.merge_state_path)["status"] == "abandoned"
    with pytest.raises(GitBookError):                        # closed states take no more writes
        repo.resolve_merge(out.merge_state_path, {"/a.txt": "theirs"})


# --- the coherence validator (spec §3) ---------------------------------------------------


def test_validate_coherence_passes_porcelain_flips_and_flags_forged_ones(repo, key):
    _write(repo, "main", "/a.txt", b"one", key)
    c1 = repo.commit("main", "c1", author=AUTHOR, committed_at=T0)
    root1 = repo.book.root_kuri
    _write(repo, "main", "/a.txt", b"two", key)
    c2 = repo.commit("main", "c2", author=AUTHOR, committed_at=T1)
    root2 = repo.book.root_kuri
    store = repo.book.store
    assert validate_coherence(store, root1, root2) == []     # a porcelain flip is coherent
    assert validate_coherence(store, None, root2) == []      # ... and auditable from scratch

    # forged: the ref points at c2 but its commit leaf is gone (a hand-rolled apply_leaves)
    bad = repo.book.apply_leaves(remove=[commit_path(c2)])
    (violation,) = validate_coherence(store, root1, bad)
    assert head_path("main") in violation and "not filed" in violation
    assert validate_coherence(store, None, bad)              # the from-scratch audit agrees
    assert c1  # (c1 stays filed forever — only the forged removal of c2 violates)


def test_validate_coherence_flags_an_unresolvable_tree_and_gitbook_self_checks(repo, key):
    _write(repo, "main", "/a.txt", b"one", key)
    repo.commit("main", "c1", author=AUTHOR, committed_at=T0)
    root1 = repo.book.root_kuri
    ghost = build_vcs_commit("RB", load=repo._load, tree_kuri="blake3://" + "0" * 64,
                             parents=[], generation=1, author=AUTHOR, message="ghost",
                             committed_at=T0)                # valid yObj, tree never stored
    kuri, size = repo._graft(ghost)
    bad = repo.book.apply_leaves(add=[(commit_path(kuri), kuri, "/ytypes/vcs_commit/", size),
                                      repo._ref_leaf("main", kuri, ghost["tree_kuri"], T0)])
    (violation,) = validate_coherence(repo.book.store, root1, bad)
    assert "no resolvable tree_kuri" in violation
    # the porcelain's own funnel refuses an advance to a commit that was never filed
    ghost2 = build_vcs_commit("RB", load=repo._load, tree_kuri="blake3://" + "0" * 64,
                              parents=[], generation=1, author=AUTHOR, message="ghost2",
                              committed_at=T0)
    kuri2, _ = repo._graft(ghost2)                           # grafted, but NOT filed
    with pytest.raises(CoherenceError):
        repo._apply(add=[repo._ref_leaf("main", kuri2, ghost2["tree_kuri"], T0)])


# --- the materialize flag (spec §6) ------------------------------------------------------


@pytest.fixture()
def lean_repo(tmp_path, key):
    """A repo whose materialize list is EXPLICIT and empty: only the default branch projects."""
    book = TreeBook(Archiver(ContentStore(LocalDirBackend(tmp_path)), _FakeMnembook()),
                    channel_id=7, book_uuid="RB")
    g = GitBook(book, key=key)
    g.init(key=key, signer="s", materialize=())
    return g


def test_non_materialized_branch_is_the_ref_leaf_alone(lean_repo, key):
    g = lean_repo
    _write(g, "main", "/a.txt", b"alpha", key)               # default branch: always materialized
    c1 = g.commit("main", "c1", author=AUTHOR, committed_at=T0)
    assert g.branch("draft", "main") == c1
    assert not g.is_materialized("draft")
    with pytest.raises(NotInTree):
        g.book.resolve("/worktrees/draft/a.txt")             # NO projection was written
    assert g.read("draft", "/a.txt", key=key) == b"alpha"    # reads go ref → tree → navigate
    with pytest.raises(GitBookError):
        g.status("draft")                                    # no worktree to diff
    with pytest.raises(GitBookError):                        # nothing to snapshot — clear error
        g.commit("draft", "no worktree", author=AUTHOR, committed_at=T0)


def test_commit_on_a_non_materialized_branch_takes_an_explicit_leaf_set(lean_repo, key):
    g = lean_repo
    _write(g, "main", "/a.txt", b"alpha", key)
    c1 = g.commit("main", "c1", author=AUTHOR, committed_at=T0)
    g.branch("draft", "main")
    leaves = [Leaf(path=p, kuri=k, ytype=t, size=s)
              for p, k, t, s in walk_leaf_entries(g.store, g.resolve_tree("draft"))]
    new = g.book.archiver.archive(b"beta", 7, key=key)
    leaves.append(Leaf(path="/b.txt", kuri=new, ytype=DEFAULT_LEAF_YTYPE, size=len(b"beta")))
    c2 = g.commit("draft", "c2", author=AUTHOR, committed_at=T1, leaves=leaves)
    assert dict(g.log("draft"))[c2]["parents"] == [c1]
    assert g.read("draft", "/b.txt", key=key) == b"beta"
    with pytest.raises(NotInTree):
        g.book.resolve("/worktrees/draft/b.txt")             # still no projection
    with pytest.raises(GitBookError):                        # worktree is the truth on main
        g.commit("main", "x", author=AUTHOR, committed_at=T1, leaves=leaves)
    # merging the non-materialized branch back is pure pointer motion into main's worktree
    out = g.merge("draft", "main", author=AUTHOR, committed_at=T1)
    assert out.kind == "fast_forward"
    assert g.book.retrieve("/worktrees/main/b.txt", key=key) == b"beta"


def test_materialize_and_dematerialize_after_the_fact(lean_repo, key):
    g = lean_repo
    _write(g, "main", "/docs/a.txt", b"alpha", key)
    g.commit("main", "c1", author=AUTHOR, committed_at=T0)
    g.branch("draft", "main")
    with pytest.raises(GitBookError):
        g.materialize("main")                                # the default is always materialized
    g.materialize("draft")                                   # ONE apply_leaves: meta + grafts
    assert g.repo_meta()["materialize"] == ["draft"]
    # the SAME leaf kuri serves both worktrees — zero content copied
    assert g.book.resolve("/worktrees/draft/docs/a.txt") == g.book.resolve("/worktrees/main/docs/a.txt")

    _write(g, "draft", "/docs/b.txt", b"work", key)
    with pytest.raises(GitBookError):                        # uncommitted changes would drop out
        g.dematerialize("draft")
    g.commit("draft", "cd", author=AUTHOR, committed_at=T1)
    g.dematerialize("draft")
    assert g.repo_meta()["materialize"] == []
    with pytest.raises(NotInTree):
        g.book.resolve("/worktrees/draft/docs/b.txt")        # the projection is retired...
    assert g.read("draft", "/docs/b.txt", key=key) == b"work"   # ...the branch reads on
    with pytest.raises(GitBookError):
        g.dematerialize("main")


def test_dematerializing_a_v1_repo_makes_the_list_explicit(repo, key):
    """`materialize` absent = every branch projects (v1). The first dematerialize writes the
    explicit list — the surviving branches — so the allowlist is authoritative from then on."""
    _write(repo, "main", "/a.txt", b"one", key)
    repo.commit("main", "c1", author=AUTHOR, committed_at=T0)
    repo.branch("d1", "main")
    repo.branch("d2", "main")
    assert "materialize" not in repo.repo_meta() and repo.is_materialized("d2")
    repo.dematerialize("d2")
    assert repo.repo_meta()["materialize"] == ["d1", "main"]
    assert repo.is_materialized("d1") and not repo.is_materialized("d2")
    with pytest.raises(NotInTree):
        repo.book.resolve("/worktrees/d2/a.txt")
    assert repo.read("d2", "/a.txt", key=key) == b"one"

def test_init_with_file_arikuri_false_touches_no_chain(tmp_path, key):
    """The anchored-init shape (spec §8): the bootstrap wrapper anchors the flip itself, so the
    content phase must be chain-free — file_arikuri=False defers every .ytype placement."""
    class _RecordingMnembook:
        def __init__(self):
            self.arikuris = []

        def add_arikuri(self, kuri, channel_id, *, signer):
            self.arikuris.append(kuri)

    chain = _RecordingMnembook()
    book = TreeBook(Archiver(ContentStore(LocalDirBackend(tmp_path)), chain),
                    channel_id=7, book_uuid="RB")
    g = GitBook(book, key=key)
    g.init(key=key, signer=None, file_arikuri=False)
    assert chain.arikuris == []                              # nothing filed on-chain
    assert g.repo_meta()["default_branch"] == "main"         # ...but the repo is fully initialized


def test_rescue_branch_grafts_the_stranded_segment_and_merges_home(repo, key):
    """B#3b: a local head built past the anchored root becomes a rescue branch on the anchored
    tree — the unfiled ancestor commit leaves graft in the same flip (coherence invariant), no
    worktree materializes, and an ordinary merge lands it back into main."""
    _write(repo, "main", "/a.txt", b"one", key)
    c1 = repo.commit("main", "c1", author=AUTHOR, committed_at=T0)
    anchored_root = repo.book.root_kuri                      # "the chain's" state
    _write(repo, "main", "/b.txt", b"two", key)
    c2 = repo.commit("main", "c2", author=AUTHOR, committed_at="2026-07-04T01:00:00Z")
    _write(repo, "main", "/c.txt", b"three", key)
    c3 = repo.commit("main", "c3", author=AUTHOR, committed_at="2026-07-04T02:00:00Z")

    repo.book.load(anchored_root)                            # drop back to the anchored tree
    assert repo.head("main")["commit_kuri"] == c1
    assert not repo.book.has_path(commit_path(c3))           # the segment is store-only, unfiled

    assert repo.rescue_branch("rescue-op-1", c3, updated_at=T0) == c3
    assert repo.head("rescue-op-1")["commit_kuri"] == c3
    assert repo.book.resolve(commit_path(c3)) == c3          # stranded leaves are FILED again
    assert repo.book.resolve(commit_path(c2)) == c2
    assert not any(p.startswith("/worktrees/rescue-op-1/") for p, _ in repo.book.walk())

    out = repo.merge("rescue-op-1", "main", author=AUTHOR, committed_at=T0)
    assert out.kind == "fast_forward" and out.commit_kuri == c3   # main was an ancestor → FF home
    assert repo.read("main", "/c.txt", key=key) == b"three"

    with pytest.raises(GitBookError):                        # a rescue branch is still a branch
        repo.rescue_branch("rescue-op-1", c2)
