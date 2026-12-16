"""kilai slice 7, the per-branch index projection (spec §13 item 8): every branch's vtree projects
into the SAME lookup-path repository under `<book>@<branch>` via the existing `put_book` — a
rebuildable cache derived in the projection refresh path (`TreeBook._write_through`), so a writer's
cascade and a follower's `load()` of a synced root both produce it from the tree alone."""
import pytest

from content.archiver import Archiver
from content.crypto import generate_key
from content.gitbook import GitBook
from content.kilai_types import branch_projection_key
from content.store import ContentStore, LocalDirBackend
from content.treebook import TreeBook

T0 = "2026-07-04T00:00:00Z"
T1 = "2026-07-04T01:00:00Z"
AUTHOR = {"address": "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY", "authored_at": T0}


class _FakeMnembook:
    def add_arikuri(self, kuri, channel_id, *, signer):
        pass


class _FakeRepository:
    """The index `Repository` surface (duck-typed — the index service is a separate package):
    put_book / root_kuri / kuri_for / paths / remove_book, plus a put counter per key."""

    def __init__(self):
        self.books = {}
        self.put_counts = {}

    def put_book(self, book_uuid, *, root_kuri, paths, ytypes=None, sizes=None):
        self.books[book_uuid] = {"root": root_kuri, "paths": dict(paths)}
        self.put_counts[book_uuid] = self.put_counts.get(book_uuid, 0) + 1

    def root_kuri(self, book_uuid):
        return self.books[book_uuid]["root"] if book_uuid in self.books else None

    def kuri_for(self, book_uuid, path):
        return self.books.get(book_uuid, {"paths": {}})["paths"].get(path)

    def paths(self, book_uuid):
        return sorted(self.books.get(book_uuid, {"paths": {}})["paths"])

    def remove_book(self, book_uuid):
        self.books.pop(book_uuid, None)


@pytest.fixture()
def key():
    return generate_key()


@pytest.fixture()
def rig(tmp_path, key):
    repo = _FakeRepository()
    book = TreeBook(Archiver(ContentStore(LocalDirBackend(tmp_path)), _FakeMnembook()),
                    channel_id=7, book_uuid="RB", repository=repo)
    g = GitBook(book, key=key)
    g.init(key=key, signer="s")
    return g, repo


def _write(g, branch, rel, data, key):
    g.book.file(f"/worktrees/{branch}{rel}", data, key=key, signer="s")


def test_commit_projects_the_branch_vtree_under_book_at_branch(rig, key):
    g, repo = rig
    _write(g, "main", "/docs/a.txt", b"alpha", key)
    g.commit("main", "c1", author=AUTHOR, committed_at=T0)
    k = branch_projection_key("RB", "main")
    assert repo.root_kuri(k) == g.resolve_tree("main")               # root = the tip's tree_kuri
    # branch-RELATIVE paths, leaf kuris shared with the worktree (zero content copied)
    assert repo.kuri_for(k, "/docs/a.txt") == g.book.resolve("/worktrees/main/docs/a.txt")
    assert "/docs" in repo.paths(k) and "/" in repo.paths(k)         # folders project too


def test_branch_create_advance_and_delete_manage_their_keys(rig, key):
    g, repo = rig
    _write(g, "main", "/docs/a.txt", b"alpha", key)
    g.commit("main", "c1", author=AUTHOR, committed_at=T0)
    g.branch("draft", "main")
    k_main, k_draft = branch_projection_key("RB", "main"), branch_projection_key("RB", "draft")
    assert repo.root_kuri(k_draft) == repo.root_kuri(k_main)         # same tip ⇒ same vtree root

    _write(g, "draft", "/docs/a.txt", b"beta", key)
    g.commit("draft", "c2", author=AUTHOR, committed_at=T1)
    assert repo.root_kuri(k_draft) != repo.root_kuri(k_main)         # draft advanced alone
    assert repo.kuri_for(k_main, "/docs/a.txt") == g.book.resolve("/worktrees/main/docs/a.txt")
    assert repo.kuri_for(k_draft, "/docs/a.txt") == g.book.resolve("/worktrees/draft/docs/a.txt")

    g.delete_branch("draft")
    assert repo.root_kuri(k_draft) is None                           # the key retires with the ref
    assert repo.root_kuri(k_main) is not None


def test_unmoved_tips_are_not_rewalked(rig, key):
    """The projection refreshes on every cascade but re-WALKS a branch only when its tip's tree
    moved — an uncommitted worktree edit doesn't churn `<book>@<branch>`."""
    g, repo = rig
    _write(g, "main", "/docs/a.txt", b"alpha", key)
    g.commit("main", "c1", author=AUTHOR, committed_at=T0)
    k = branch_projection_key("RB", "main")
    puts = repo.put_counts[k]
    _write(g, "main", "/docs/b.txt", b"uncommitted", key)            # cascades; the ref stays put
    assert repo.put_counts[k] == puts
    assert repo.kuri_for(k, "/docs/b.txt") is None                   # not in the committed vtree
    g.commit("main", "c2", author=AUTHOR, committed_at=T1)
    assert repo.put_counts[k] == puts + 1
    assert repo.kuri_for(k, "/docs/b.txt") is not None


def test_follower_rebuilds_branch_projections_from_a_synced_root_alone(rig, key):
    """The rebuildable-cache contract: a fresh TreeBook + empty repository, given only the anchored
    root over the same store, reproduces every `<book>@<branch>` projection via `load()`."""
    g, repo = rig
    _write(g, "main", "/docs/a.txt", b"alpha", key)
    g.commit("main", "c1", author=AUTHOR, committed_at=T0)
    g.branch("draft", "main")
    _write(g, "draft", "/docs/a.txt", b"beta", key)
    g.commit("draft", "c2", author=AUTHOR, committed_at=T1)

    follower_repo = _FakeRepository()
    follower = TreeBook(g.book.archiver, channel_id=7, book_uuid="RB", repository=follower_repo)
    follower.load(g.book.root_kuri)

    for branch in ("main", "draft"):
        k = branch_projection_key("RB", branch)
        assert follower_repo.root_kuri(k) == repo.root_kuri(k)
        assert follower_repo.books[k]["paths"] == repo.books[k]["paths"]


def test_non_repo_books_project_nothing_extra(tmp_path, key):
    repo = _FakeRepository()
    book = TreeBook(Archiver(ContentStore(LocalDirBackend(tmp_path)), _FakeMnembook()),
                    channel_id=7, book_uuid="PLAIN", repository=repo)
    book.file("/docs/a.txt", b"alpha", key=key, signer="s")
    assert list(repo.books) == ["PLAIN"]                             # just the main projection
