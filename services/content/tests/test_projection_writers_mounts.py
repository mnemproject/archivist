"""The WHOLE-BOOK projection writers must stop at a graft, exactly where the anchor-side refresh stops.

Three code paths compute a book's whole projection and `put_book` it into the MASTER index — the
custodian's post-anchor immediacy push (`custodian_toolbox.livestack.push_projection`, at onboarding), the
post-push sync after a landed kilai push (`ops/kilai.py::_sync_projection`), and the break-glass backfill
(`ops/sync-index-projection.py`). All three did it by `dict(book.walk())`, i.e. `navigate.walk_leaf_entries`,
and that walker is not a projection:

  * it takes NO prune, so it descends into grafted subtrees and yields the MOUNTED book's ORIGIN paths —
    which this book does not own, which the master index then answers, and which therefore never surface
    the content anyone asked for;
  * it yields LEAVES ONLY, so every folder path — including `/` → root_kuri — is missing;
  * `(path, kuri)` drops the ytype and size the folder entry already stated, and `put_book` is a wholesale
    REPLACE, so pushing paths alone BLANKS the facts the anchor-side refresh wrote.

Measured on a grafted book, `TreeBook.walk()` gave `['/.mounts.json', '/a.txt', '/reel/app.js',
'/reel/frame.html']` where the projection is `['/', '/.mounts.json', '/a.txt', '/feed', '/feed/reel-1']`.

So the writers converge on ONE answer — `index_refresh.full_projection_entries`, the same walk
`refresh_tree`'s wholesale rebuild uses — and these tests pin that agreement against `refresh_tree`
itself (not against a restatement of it) over every mount shape: net-new, over an owned folder, un-mount,
remount, and a write beside a mount.
"""
from __future__ import annotations

from typing import Any

import pytest

from _mount_shapes import mounted_tree, origin_subtree, tree

from content.index_refresh import full_projection, full_projection_entries, refresh_tree
from content.kilai import KilaiLocal
from content.kilai_types import KilaiOrigin
from content.store import ContentStore, LocalDirBackend

BOOK = "b" * 32
CID = 4


@pytest.fixture()
def store(tmp_path):
    return ContentStore(LocalDirBackend(tmp_path))


class _CapturingRepo:
    """A repository that records what a writer PUT — paths and both carried facts. Deliberately not a
    real index: what is under test is the projection a writer hands over, before any index semantics."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def root_kuri(self, book_uuid: str):
        return self.calls[-1][0] if self.calls else None

    def put_book(self, book_uuid: str, *, root_kuri: str, paths: Any,
                 ytypes: Any = None, sizes: Any = None) -> None:
        self.calls.append((root_kuri, dict(paths), dict(ytypes or {}), dict(sizes or {})))

    @property
    def last(self) -> tuple:
        return self.calls[-1][1:]


def _agreed(store, root: str) -> tuple:
    """THE agreed projection for `root`: whatever the anchor-side refresh writes wholesale. Taken from
    `refresh_tree` rather than restated here, so this suite cannot drift into a third answer."""
    repo = _CapturingRepo()
    refresh_tree(store, repo, BOOK, root, from_root=None)
    return repo.last


def _kilai(store) -> KilaiLocal:
    """A worktree whose local store is `store`. `shallow=True` because a full clone builds a `TreeBook`
    (an O(#folders) walk) and the projection is a pure function of the store plus a root — which is also
    why the shallow worktree, whose `book` is None, must be able to compute one at all."""

    class _Stack:
        def book_store(self, book_uuid: str):
            return store

    return KilaiLocal(origin=KilaiOrigin(BOOK, CID), local_stack=_Stack(), origin_stack=_Stack(),
                      key=b"k" * 32, shallow=True)


# ---- the shapes ---------------------------------------------------------------------------------------

def _shapes(store) -> dict:
    """Every mount shape a live book goes through, as `{name: root_kuri}`. `sub`/`moved` are subtrees built
    as their own trees (so their yObjs name `/frame.html`), and the OWNED shape holds the same file at the
    same path WITHOUT a graft — the two are what a mount replaces and is replaced by."""
    sub = origin_subtree(store)
    moved = origin_subtree(store, {"/frame.html": b"<html>revised</html>"})
    return {
        "no mounts": mounted_tree(store, {"/a.txt": b"one"}, {}),
        "net-new mount": mounted_tree(store, {"/a.txt": b"one"}, {"/feed/reel-1": sub}),
        "owned folder (pre-mount)": mounted_tree(
            store, {"/a.txt": b"one", "/feed/reel-1/frame.html": b"<html>owned</html>"}, {}),
        "remount (subtree moved)": mounted_tree(store, {"/a.txt": b"one"}, {"/feed/reel-1": moved}),
        "a write beside a mount": mounted_tree(
            store, {"/a.txt": b"one", "/feed/note.txt": b"beside"}, {"/feed/reel-1": sub}),
        "two mounts": mounted_tree(store, {"/a.txt": b"one"},
                                   {"/feed/reel-1": sub, "/feed/reel-2": moved}),
        "un-mount (owned again)": tree(store, {"/a.txt": b"one",
                                               "/feed/reel-1/frame.html": b"<html>owned</html>"}),
    }


SHAPES = ("no mounts", "net-new mount", "owned folder (pre-mount)", "remount (subtree moved)",
          "a write beside a mount", "two mounts", "un-mount (owned again)")


@pytest.mark.parametrize("shape", SHAPES)
def test_the_kilai_post_push_sync_projects_what_the_anchor_side_refresh_projects(store, shape):
    """`ops/kilai.py::_sync_projection` runs after EVERY landed kilai push and writes the master index.
    Paths AND facts, because `put_book` replaces the row: a writer that agreed on paths and sent no ytype
    would still blank the index's answer to "which of this book's entries are posts"."""
    root = _shapes(store)[shape]
    assert _kilai(store).projection(root) == _agreed(store, root)


def test_the_graft_is_projected_as_its_own_path_and_nothing_below(store):
    """The agreed answer for a mount, stated positively: the mount's own path → the mounted folder kuri
    (that entry is in THIS book's folder yObj, and `navigate.resolve` answers it), and nothing under it."""
    sub = origin_subtree(store)
    root = mounted_tree(store, {"/a.txt": b"one"}, {"/feed/reel-1": sub})
    paths, ytypes, sizes = _kilai(store).projection(root)

    assert paths["/feed/reel-1"] == sub                      # the mount's own path, at the mounted kuri
    assert not any(p.startswith("/feed/reel-1/") for p in paths)
    assert "/frame.html" not in paths and "/scripts" not in paths   # least of all its ORIGIN paths
    # the folders the leaf walk dropped entirely, root included
    assert paths["/"] == root and "/feed" in paths
    # and the carried facts: a folder takes the list ytype and NO size; a leaf carries both
    assert ytypes["/feed/reel-1"] == "/ytypes/list/" and "/feed/reel-1" not in sizes
    assert sizes["/a.txt"] == 3 and ytypes["/a.txt"]


def test_a_shallow_worktree_can_compute_a_projection_at_all(store):
    """A shallow worktree holds NO local `TreeBook` (`kl.book is None`) — that is the whole point of it.
    The old `dict(kl.book.walk())` therefore raised `AttributeError` on every shallow push, which the
    caller's broad `except` turned into a WARNING while the master index silently kept lagging. A
    projection needs only the store and a root, so it works here."""
    kl = _kilai(store)
    assert kl.book is None
    root = mounted_tree(store, {"/a.txt": b"one"}, {})
    assert kl.projection(root)[0] == full_projection(store, root)


def test_the_LEAF_walk_is_not_a_projection_which_is_why_the_writers_left_it(store):
    """The limit of `walk_leaf_entries`, pinned so nobody routes a projection back through it.

    It is the right walker for its own callers — a git tree, a merge, a leaf-for-leaf reconstruction — and
    it takes no prune and yields no folders, so it can never answer the projection question. Both gaps are
    asserted, because fixing only the mount half would still leave every folder path missing."""
    sub = origin_subtree(store)
    root = mounted_tree(store, {"/a.txt": b"one"}, {"/feed/reel-1": sub})

    from content.navigate import walk_leaves
    leaf_walk = dict(walk_leaves(store, root))
    projection = full_projection(store, root)

    assert "/frame.html" in leaf_walk, "the leaf walk descends INTO the graft (origin paths)"
    assert "/" not in leaf_walk and "/feed" not in leaf_walk, "and yields no folder at all"
    assert leaf_walk != projection
    assert set(projection) - set(leaf_walk) == {"/", "/feed", "/feed/reel-1"}
    assert set(leaf_walk) - set(projection) == {"/frame.html", "/scripts/app.js"}


def test_the_facts_are_not_optional_decoration(store):
    """Why the writers send `ytypes`/`sizes` and not just `paths`: `put_book` is a wholesale REPLACE, so a
    facts-less push is not a smaller write — it is an erasure of what the anchor-side refresh wrote."""
    root = tree(store, {"/a.txt": b"one", "/d/b.txt": b"two"})
    repo = _CapturingRepo()
    refresh_tree(store, repo, BOOK, root, from_root=None)         # the facts land
    _paths, ytypes, sizes = repo.last
    assert ytypes and sizes

    paths, w_ytypes, w_sizes = full_projection_entries(store, root)
    assert (w_ytypes, w_sizes) == (ytypes, sizes)
    assert set(paths) == set(_paths)
