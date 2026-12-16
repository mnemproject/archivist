"""index_refresh — O(delta) incremental projection refresh; the property that pins it: applying the delta
to the from-projection reproduces the to-projection EXACTLY (== a wholesale rebuild)."""
from __future__ import annotations

import random

import pytest

from _mount_shapes import mounted_tree as _mounted_tree, origin_subtree as _origin_subtree, tree as _tree

from content.cascade import Leaf, Mount, cascade, cascade_delta
from content.index_refresh import (RefreshIntegrityError, full_projection, full_projection_entries,
                                   project_delta, refresh_tree, supports_delta)
from content.navigate import MOUNTS_PATH
from content.store import ContentError, ContentStore, LocalDirBackend
from content.tree import canonical_json


@pytest.fixture()
def store(tmp_path):
    return ContentStore(LocalDirBackend(tmp_path))




def _apply(base_proj: dict, upserts: dict, removals: list) -> dict:
    """Apply a delta to a projection the way a Repository must: removals FIRST, then upserts."""
    out = dict(base_proj)
    for p in removals:
        out.pop(p, None)
    out.update(upserts)
    return out


# ---- the headline property: delta applied to from == to, for ANY two trees ----------------------------

def _assert_delta_reproduces(store, files_from: dict, files_to: dict):
    from_root, to_root = _tree(store, files_from), _tree(store, files_to)
    up, rm = project_delta(store, from_root, to_root)
    got = _apply(full_projection(store, from_root), up, rm)
    assert got == full_projection(store, to_root)


def test_identical_trees_empty_delta(store):
    root = _tree(store, {"/a.txt": b"one", "/docs/b.txt": b"two"})
    assert project_delta(store, root, root) == ({}, [])


def test_add_leaf(store):
    _assert_delta_reproduces(store, {"/a.txt": b"one"}, {"/a.txt": b"one", "/docs/b.txt": b"two"})


def test_modify_leaf(store):
    _assert_delta_reproduces(store, {"/a.txt": b"one", "/docs/b.txt": b"two"},
                             {"/a.txt": b"one!!", "/docs/b.txt": b"two"})


def test_remove_leaf_and_its_now_empty_folder(store):
    _assert_delta_reproduces(store, {"/a.txt": b"one", "/docs/b.txt": b"two"}, {"/a.txt": b"one"})


def test_folder_leaf_swap_same_path(store):
    # /x is a folder in `from`, a leaf in `to` — the swap path is in BOTH removals and upserts
    from_root = _tree(store, {"/x/a.txt": b"1"})
    to_root = _tree(store, {"/x": b"leafbytes"})
    up, rm = project_delta(store, from_root, to_root)
    assert "/x" in up and "/x" in rm                     # the swap: removed then re-added
    got = _apply(full_projection(store, from_root), up, rm)
    assert got == full_projection(store, to_root)
    assert got["/x"] == up["/x"]                          # ends on the NEW (leaf) kuri, not deleted


def test_changed_leaf_moves_every_ancestor_folder(store):
    from_root = _tree(store, {"/a/b/c/d.txt": b"one", "/other.txt": b"x"})
    to_root = _tree(store, {"/a/b/c/d.txt": b"one CHANGED", "/other.txt": b"x"})
    up, rm = project_delta(store, from_root, to_root)
    assert rm == []
    # the changed leaf + root + every ancestor folder are upserts; the untouched sibling is NOT
    assert set(up) == {"/", "/a", "/a/b", "/a/b/c", "/a/b/c/d.txt"}
    assert "/other.txt" not in up


def test_from_empty_tree(store):
    _assert_delta_reproduces(store, {}, {"/a.txt": b"one", "/d/b.txt": b"two"})


def test_to_empty_tree(store):
    _assert_delta_reproduces(store, {"/a.txt": b"one", "/d/b.txt": b"two"}, {})


def test_random_property(store):
    rng = random.Random(20260708)   # seeded → deterministic CI
    names = [f"/{d}/f{n}.txt" for d in ("a", "b", "c", "a/x", "b/y") for n in range(4)] + \
            [f"/top{n}.txt" for n in range(4)]
    for _ in range(60):
        fa = {p: bytes([rng.randint(0, 255)]) * rng.randint(1, 6)
              for p in rng.sample(names, rng.randint(0, len(names)))}
        fb = {p: bytes([rng.randint(0, 255)]) * rng.randint(1, 6)
              for p in rng.sample(names, rng.randint(0, len(names)))}
        _assert_delta_reproduces(store, fa, fb)


# ---- Merkle pruning: a one-file change must not read the whole book ----------------------------------

class _CountingStore:
    def __init__(self, inner):
        self.inner, self.gets = inner, 0

    def get(self, kuri):
        self.gets += 1
        return self.inner.get(kuri)

    def put(self, data):
        return self.inner.put(data)


def test_prunes_unchanged_subtrees(store):
    files = {f"/dir{d}/f{n}.txt": bytes([d, n]) for d in range(8) for n in range(8)}  # 64 leaves, 8 folders
    from_root = _tree(store, files)
    changed = dict(files)
    changed["/dir3/f3.txt"] = b"CHANGED"
    to_root = _tree(store, changed)
    counting = _CountingStore(store)
    up, rm = project_delta(counting, from_root, to_root)
    assert rm == [] and set(up) == {"/", "/dir3", "/dir3/f3.txt"}
    # root + the one changed folder on each side (4), plus one mount-set probe per root (2) — nowhere
    # near the 8 folders * 2 trees a full walk would read
    assert counting.gets == 6, counting.gets


# ---- refresh_tree: incremental == wholesale, cold-start, idempotence, fallback -----------------------

class _FakeRepo:
    """A faithful stand-in for index.Repository (that package isn't importable from the content venv).
    Mirrors put_book (wholesale) + refresh_paths (removals-first-then-upserts) semantics exactly, so the
    incremental-vs-wholesale equivalence proven here is the same one the real repos must uphold."""

    def __init__(self):
        self.books = {}   # book -> {"root": kuri, "paths": {path: kuri}, "facts": {path: (ytype, size)}}

    @staticmethod
    def _facts(paths, ytypes, sizes):
        return {p: ((ytypes or {}).get(p), (sizes or {}).get(p)) for p in paths}

    def put_book(self, book, *, root_kuri, paths, ytypes=None, sizes=None):
        self.books[book] = {"root": root_kuri, "paths": dict(paths),
                            "facts": self._facts(paths, ytypes, sizes)}

    def refresh_paths(self, book, *, root_kuri, upserts, removals, ytypes=None, sizes=None):
        b = self.books.setdefault(book, {"root": root_kuri, "paths": {}, "facts": {}})
        b["root"] = root_kuri
        for p in removals:
            b["paths"].pop(p, None)
            b["facts"].pop(p, None)
        b["facts"].update(self._facts(upserts, ytypes, sizes))   # an upsert REPLACES a path's facts
        for p, k in upserts.items():
            b["paths"][p] = k

    def facts(self, book):
        return dict(self.books.get(book, {}).get("facts", {}))

    def root_kuri(self, book):
        return self.books[book]["root"] if book in self.books else None

    def kuri_for(self, book, path):
        return self.books.get(book, {}).get("paths", {}).get(path)

    def paths(self, book):
        return sorted(self.books.get(book, {}).get("paths", {}))


def _repo():
    return _FakeRepo()


def _repo_state(repo, book, root):
    return (repo.root_kuri(book), {p: repo.kuri_for(book, p) for p in repo.paths(book)})


def test_refresh_tree_equals_wholesale_over_a_sequence(store):
    seq = [
        {"/a.txt": b"1"},
        {"/a.txt": b"1", "/docs/b.txt": b"2"},
        {"/a.txt": b"1 changed", "/docs/b.txt": b"2", "/docs/c.txt": b"3"},
        {"/a.txt": b"1 changed", "/docs/c.txt": b"3"},          # remove b.txt (and touch /docs)
        {"/a.txt": b"1 changed", "/docs/c.txt": b"3", "/e/f/g.txt": b"deep"},
    ]
    inc, whole = _repo(), _repo()
    for files in seq:
        root = _tree(store, files)
        refresh_tree(store, inc, "BK", root)                    # incremental (diff from its current root)
        whole.put_book("BK", root_kuri=root, paths=full_projection(store, root))
        assert _repo_state(inc, "BK", root) == _repo_state(whole, "BK", root)


def test_refresh_tree_cold_start_is_full_rebuild(store):
    repo = _repo()
    root = _tree(store, {"/a.txt": b"1", "/d/b.txt": b"2"})
    n = refresh_tree(store, repo, "BK", root)                   # repo has no root for BK → wholesale
    assert repo.root_kuri("BK") == root
    assert n == len(full_projection(store, root))
    assert repo.kuri_for("BK", "/d/b.txt") is not None


def test_refresh_tree_idempotent(store):
    repo = _repo()
    root = _tree(store, {"/a.txt": b"1"})
    refresh_tree(store, repo, "BK", root)
    assert refresh_tree(store, repo, "BK", root) == 0           # already at root → no-op


def test_refresh_tree_falls_back_when_base_unreadable(store):
    repo = _repo()
    to_root = _tree(store, {"/a.txt": b"1", "/d/b.txt": b"2"})
    # the repo claims a base root whose tree the store does NOT hold → the diff can't read it → wholesale
    repo.put_book("BK", root_kuri="blake3://deadbeef", paths={"/": "blake3://deadbeef"})
    n = refresh_tree(store, repo, "BK", to_root)
    assert repo.root_kuri("BK") == to_root
    assert _repo_state(repo, "BK", to_root) == (to_root, full_projection(store, to_root))
    assert n == len(full_projection(store, to_root))


# ---- the carried facts: ytype + size, from the parent folder, keylessly -------------------------------

LIST_YTYPE = "/ytypes/list/"


def _typed_tree(store, files: dict) -> str:
    """Cascade {path: (bytes, ytype)} so the tree carries more than one leaf ytype."""
    leaves = [Leaf(path=p, kuri=store.put(data), ytype=ytype, size=len(data))
              for p, (data, ytype) in sorted(files.items())]
    return cascade(leaves, store).root_kuri


def test_wholesale_carries_ytype_and_size(store):
    repo = _repo()
    root = _typed_tree(store, {"/2026/W30/a.yobj": (b"post", "/ytypes/post/"),
                               "/2026/W30/n.yobj": (b"a note", "/ytypes/note/")})
    refresh_tree(store, repo, "BK", root)                        # cold index → the wholesale path
    facts = repo.facts("BK")
    assert facts["/2026/W30/a.yobj"] == ("/ytypes/post/", 4)
    assert facts["/2026/W30/n.yobj"] == ("/ytypes/note/", 6)
    assert facts["/2026/W30"] == (LIST_YTYPE, None)              # folders: the list ytype, no size
    assert facts["/"] == (LIST_YTYPE, None)


def test_delta_carries_the_same_facts_as_a_wholesale_rebuild(store):
    """The equivalence the whole module rests on, extended to the carried facts: whichever path the
    refresh takes, the projection is the same function of the tree."""
    seq = [
        {"/2026/W30/a.yobj": (b"one", "/ytypes/post/")},
        {"/2026/W30/a.yobj": (b"one", "/ytypes/post/"),
         "/2026/W31/b.yobj": (b"second", "/ytypes/post/")},
        {"/2026/W30/a.yobj": (b"one edited", "/ytypes/post/"),
         "/2026/W31/b.yobj": (b"second", "/ytypes/post/"),
         "/2026/W31/n.yobj": (b"note", "/ytypes/note/")},
        {"/2026/W31/n.yobj": (b"note", "/ytypes/note/")},        # drop a whole week's subtree
    ]
    inc, whole = _repo(), _repo()
    for files in seq:
        root = _typed_tree(store, files)
        refresh_tree(store, inc, "BK", root)                     # O(delta)
        refresh_tree(store, whole, "BK", root, from_root=None)   # forced wholesale
        assert inc.facts("BK") == whole.facts("BK")


def test_the_facts_walk_never_opens_a_leaf(store):
    """`ytype`/`size` come off the PARENT folder's items — so the refresh stays keyless. A store that
    raises on any leaf read still projects them."""
    from content.navigate import walk_tree_entries

    root = _typed_tree(store, {"/2026/W30/a.yobj": (b"post", "/ytypes/post/")})
    leaf_kuris = {k for kind, _p, k, _t, _s in walk_tree_entries(store, root) if kind == "leaf"}

    class _NoLeafReads:
        """The store, with every leaf read a failure — a sealed book's leaves are unreadable anyway."""

        def __init__(self, inner):
            self._inner = inner

        def get(self, kuri):
            assert kuri not in leaf_kuris, f"the projection walk opened a leaf: {kuri}"
            return self._inner.get(kuri)

        def __getattr__(self, name):
            return getattr(self._inner, name)

    repo = _repo()
    refresh_tree(_NoLeafReads(store), repo, "BK", root)
    assert repo.facts("BK")["/2026/W30/a.yobj"] == ("/ytypes/post/", 4)


# ---- verify_leaves: the integrity contract (missing content ALARMS, never projects) -------------------

def test_verify_leaves_flags_missing_leaf_and_leaves_projection_at_base(store):
    repo = _repo()
    base = _tree(store, {"/a.txt": b"1"})
    refresh_tree(store, repo, "BK", base)
    to_root = _tree(store, {"/a.txt": b"1", "/docs/b.txt": b"2"})
    lost = store.put(b"2")                                # the new leaf's kuri…
    store.delete(lost)                                    # …stranded: folders anchored, leaf bytes gone
    with pytest.raises(RefreshIntegrityError) as ei:
        refresh_tree(store, repo, "BK", to_root, verify_leaves=True)
    assert ei.value.kind == "missing_leaf"
    assert ei.value.missing == [lost]
    assert ei.value.root_kuri == to_root
    # raised BEFORE the repo was touched: the projection stays at its last good root, so the index
    # never serves the dangling path, and the next refresh re-diffs from the same base (re-detects).
    assert repo.root_kuri("BK") == base
    assert repo.kuri_for("BK", "/docs/b.txt") is None
    # the bytes come back (re-upload / restore) → the SAME refresh now lands cleanly
    store.put(b"2")
    n = refresh_tree(store, repo, "BK", to_root, verify_leaves=True)
    assert n > 0 and repo.root_kuri("BK") == to_root
    assert _repo_state(repo, "BK", to_root) == (to_root, full_projection(store, to_root))


def test_verify_leaves_without_flag_projects_cleanly(store):
    # pins the pre-existing blind spot the flag exists for: an absent LEAF blob is invisible to the
    # walk (folders are read to recurse; leaf bytes never are), so without verify_leaves it projects.
    repo = _repo()
    to_root = _tree(store, {"/a.txt": b"1"})
    lost = store.put(b"1")
    store.delete(lost)
    refresh_tree(store, repo, "BK", to_root)              # no verify → no error
    assert repo.kuri_for("BK", "/a.txt") == lost          # projected — would 404 at read time


def test_verify_leaves_on_cold_wholesale_rebuild(store):
    repo = _repo()
    to_root = _tree(store, {"/x/y.txt": b"payload"})
    lost = store.put(b"payload")
    store.delete(lost)
    with pytest.raises(RefreshIntegrityError) as ei:      # cold index → the wholesale path verifies too
        refresh_tree(store, repo, "BK", to_root, verify_leaves=True)
    assert ei.value.kind == "missing_leaf" and ei.value.missing == [lost]
    assert repo.root_kuri("BK") is None                   # nothing projected


def test_unreadable_target_tree_is_classified(store):
    repo = _repo()
    base = _tree(store, {"/a.txt": b"1"})
    refresh_tree(store, repo, "BK", base)
    to_root = _tree(store, {"/a.txt": b"1", "/d/b.txt": b"2"})
    folder_kuri = full_projection(store, to_root)["/d"]   # resolve BEFORE breaking the tree
    store.delete(folder_kuri)                             # a FOLDER blob gone: the walk itself dies
    with pytest.raises(RefreshIntegrityError) as ei:
        refresh_tree(store, repo, "BK", to_root, verify_leaves=True)
    assert ei.value.kind == "unreadable_tree" and ei.value.missing == []
    assert ei.value.root_kuri == to_root
    assert repo.root_kuri("BK") == base                   # projection untouched


def test_refresh_integrity_error_is_a_content_error():
    # callers that pre-date the classification catch ContentError — the subclass keeps them working
    assert issubclass(RefreshIntegrityError, ContentError)


# ---- GRAFTS: the delta must stop exactly where the full walk stops ------------------------------------
#
# A mounted subtree is another book's, attached by kuri. Its yObjs record their ORIGIN paths, so a walker
# that descends into one produces paths that do not exist in the mounting book at all. `walk_tree_entries`
# discovers the mount set from the tree and stops (`navigate.mounted_paths`); the delta walk has to stop in
# the same places or the two disagree — and the delta's disagreement is the dangerous one, because it is
# written into the index silently and every path it invents RESOLVES.
#
# What the projection holds for a graft at `/m`: the mount's OWN path, mapped to the mounted folder kuri
# (that entry is in this book's own folder yObj, and `navigate.resolve(root, "/m")` returns exactly it) —
# and NOTHING below it, ever.

# the grafted shapes themselves live in tests/_mount_shapes.py — shared with the projection-writer
# suite, so the two cannot disagree about what "a book with a mount" is.


def _assert_grafted_delta_reproduces(store, frm: tuple, to: tuple) -> tuple:
    """The headline property over trees that carry grafts: `(files, mounts)` → `(files, mounts)`."""
    from_root, to_root = _mounted_tree(store, *frm), _mounted_tree(store, *to)
    up, rm = project_delta(store, from_root, to_root)
    got = _apply(full_projection(store, from_root), up, rm)
    assert got == full_projection(store, to_root)
    # and the same equivalence through the real entry point, facts included
    inc, whole = _repo(), _repo()
    refresh_tree(store, inc, "BK", from_root)
    refresh_tree(store, inc, "BK", to_root)                        # O(delta)
    refresh_tree(store, whole, "BK", to_root, from_root=None)      # forced wholesale
    assert _repo_state(inc, "BK", to_root) == _repo_state(whole, "BK", to_root)
    assert inc.facts("BK") == whole.facts("BK")
    return from_root, to_root


def test_delta_stops_at_a_NET_NEW_mount(store):
    """The live defect: grafting a subtree made the delta walk into it and write the ORIGIN paths — so the
    book's index gained `/frame.html`, a path the book does not own, and reading it SUCCEEDED."""
    sub = _origin_subtree(store)
    _, to_root = _assert_grafted_delta_reproduces(
        store, ({"/a.txt": b"one"}, {}), ({"/a.txt": b"one"}, {"/feed/reel-1": sub}))

    up, _rm = project_delta(store, _mounted_tree(store, {"/a.txt": b"one"}, {}), to_root)
    assert "/feed/reel-1" in up                                  # the graft's own path IS projected
    assert not any(p.startswith("/feed/reel-1/") for p in up)    # nothing under it ever is
    assert "/frame.html" not in up and "/scripts" not in up      # least of all its origin paths


def test_delta_over_a_mount_that_REPLACES_an_owned_folder(store):
    """Mounting over a folder the book owned: every owned path below it must LEAVE the projection, and
    the mount path itself stays — now pointing at the grafted kuri."""
    sub = _origin_subtree(store)
    from_root, to_root = _assert_grafted_delta_reproduces(
        store, ({"/feed/reel-1/old.txt": b"owned", "/a.txt": b"one"}, {}),
        ({"/a.txt": b"one"}, {"/feed/reel-1": sub}))
    up, rm = project_delta(store, from_root, to_root)
    assert "/feed/reel-1/old.txt" in rm
    assert up["/feed/reel-1"] == sub


def test_delta_over_an_UNMOUNT(store):
    """The other direction: a graft replaced by content the book owns for real. The subtree was never in
    the projection, so it all has to arrive as upserts."""
    sub = _origin_subtree(store)
    from_root, to_root = _assert_grafted_delta_reproduces(
        store, ({"/a.txt": b"one"}, {"/feed/reel-1": sub}),
        ({"/a.txt": b"one", "/feed/reel-1/now-mine.txt": b"ingested"}, {}))
    up, rm = project_delta(store, from_root, to_root)
    assert up["/feed/reel-1/now-mine.txt"]
    assert not any(q.startswith("/frame") or q.startswith("/scripts") for q in list(up) + rm)


def test_delta_over_a_REMOUNT_of_the_same_path(store):
    """A re-publish: the same path, a different subtree. One upsert, and still nothing below it."""
    first, second = _origin_subtree(store), _origin_subtree(store, {"/frame.html": b"<html>edit</html>"})
    from_root, to_root = _assert_grafted_delta_reproduces(
        store, ({"/a.txt": b"one"}, {"/feed/reel-1": first}),
        ({"/a.txt": b"one"}, {"/feed/reel-1": second}))
    up, rm = project_delta(store, from_root, to_root)
    assert up["/feed/reel-1"] == second and rm == []


def test_delta_over_a_DROPPED_mount(store):
    """The graft removed outright — its path leaves the projection, and nothing under it was ever there
    to remove."""
    sub = _origin_subtree(store)
    from_root, to_root = _assert_grafted_delta_reproduces(
        store, ({"/a.txt": b"one"}, {"/feed/reel-1": sub}), ({"/a.txt": b"one"}, {}))
    _up, rm = project_delta(store, from_root, to_root)
    assert "/feed/reel-1" in rm
    assert not any(p.startswith("/feed/reel-1/") for p in rm)
    assert "/frame.html" not in rm and "/scripts/app.js" not in rm   # nor the graft's origin paths


def test_a_write_BESIDE_a_mount_moves_the_parent_but_never_enters_the_graft(store):
    """The ordinary case in a live feed: a book keeps writing while grafts hang in it. The mount's parent
    folder re-lists (its kuri moved), and the walk still stops at the mount."""
    sub = _origin_subtree(store)
    from_root, to_root = _assert_grafted_delta_reproduces(
        store, ({"/a.txt": b"one"}, {"/feed/reel-1": sub}),
        ({"/a.txt": b"one", "/feed/note.txt": b"beside it"}, {"/feed/reel-1": sub}))
    up, rm = project_delta(store, from_root, to_root)
    assert rm == [] and up["/feed/note.txt"]
    assert "/feed" in up                                        # the parent moved
    assert not any(p.startswith("/feed/reel-1/") for p in up)


def test_the_delta_never_READS_the_grafted_subtree(store):
    """The economy of a graft is that nothing under it is read — a delta that walks in pays O(subtree) on
    every anchor, which for a public feed is every post ever published."""
    big = _tree(store, {f"/post/{n}/body.txt": bytes([n]) for n in range(12)})
    from_root = _mounted_tree(store, {"/a.txt": b"one"}, {})
    to_root = _mounted_tree(store, {"/a.txt": b"one"}, {"/feed/reel-1": big})
    counting = _CountingStore(store)
    up, _rm = project_delta(counting, from_root, to_root)
    assert "/feed/reel-1" in up
    assert counting.gets <= 8, counting.gets                    # the two roots, /feed, the mounts leaf


def test_a_leaf_BENEATH_a_mount_is_refused_by_the_FULL_cascade(store):
    """The book does not own the inside of a mount, so `cascade` refuses a leaf placed there — the
    TreeBook write path cannot produce one."""
    sub = _origin_subtree(store)
    with pytest.raises(ValueError, match="INSIDE a mounted subtree"):
        _mounted_tree(store, {"/feed/reel-1/mine.txt": b"not mine to place"}, {"/feed/reel-1": sub})


def test_but_cascade_delta_DOES_build_a_write_beneath_an_existing_mount(store):
    """And the refusal does NOT hold on the incremental path, so the projection must survive it.

    `cascade_delta` checks changed/removed paths against the mounts in ITS OWN changeset, never against
    the mount set already recorded in the tree. Its callers pass no mounts, so a write beneath an existing
    graft — the live shape is `DeltaAnchorView.apply_delta` off the session committer — builds a root
    instead of raising. Pre-existing, and a question about the TREE rather than this module.

    What this pins is that it does not break the invariant: both walks stop at the RECORDED mount, so the
    delta still reproduces the full projection exactly, and the smuggled path appears in neither."""
    sub = _origin_subtree(store)
    root = _mounted_tree(store, {"/a.txt": b"one"}, {"/feed/reel-1": sub})
    to_root = cascade_delta(root, store,
                            changed=[Leaf(path="/feed/reel-1/sneaked.txt",
                                          kuri=store.put(b"sneak"), size=5)]).root_kuri
    assert to_root != root                                   # built, not refused

    up, rm = project_delta(store, root, to_root)
    assert _apply(full_projection(store, root), up, rm) == full_projection(store, to_root)
    assert "/feed/reel-1/sneaked.txt" not in full_projection(store, to_root)


def test_refresh_tree_equals_wholesale_over_a_SEQUENCE_of_grafts(store):
    """The sequence the live watcher sees: publish, publish beside it, re-publish, retract. Every step
    incremental, compared against a forced wholesale rebuild of the same root."""
    a, b = _origin_subtree(store), _origin_subtree(store, {"/frame.html": b"<html>b</html>"})
    seq = [
        ({"/a.txt": b"1"}, {}),
        ({"/a.txt": b"1"}, {"/feed/r1": a}),
        ({"/a.txt": b"1", "/feed/note.txt": b"n"}, {"/feed/r1": a}),
        ({"/a.txt": b"1", "/feed/note.txt": b"n"}, {"/feed/r1": a, "/feed/r2": b}),
        ({"/a.txt": b"1", "/feed/note.txt": b"n"}, {"/feed/r1": b, "/feed/r2": b}),
        ({"/a.txt": b"1", "/feed/note.txt": b"n"}, {"/feed/r2": b}),
        ({"/a.txt": b"1", "/feed/note.txt": b"n"}, {}),
    ]
    inc, whole = _repo(), _repo()
    for files, mounts in seq:
        root = _mounted_tree(store, files, mounts)
        refresh_tree(store, inc, "BK", root)                     # O(delta)
        refresh_tree(store, whole, "BK", root, from_root=None)   # forced wholesale
        assert _repo_state(inc, "BK", root) == _repo_state(whole, "BK", root)
        assert inc.facts("BK") == whole.facts("BK")
        assert not any(p.startswith("/frame") for p in inc.paths("BK"))


def test_a_mount_set_that_cannot_be_READ_is_never_taken_for_no_mounts(store):
    """An absent `MOUNTS_PATH` leaf means a book with no grafts. An UNREADABLE one means nothing of the
    sort, and must not be answered as though it did — that answer sends the walk into the grafts and
    writes another book's paths into this one's index. It is a data-loss-class failure, so it alarms."""
    repo = _repo()
    sub = _origin_subtree(store)
    base = _mounted_tree(store, {"/a.txt": b"one"}, {})
    refresh_tree(store, repo, "BK", base)
    to_root = _mounted_tree(store, {"/a.txt": b"two"}, {"/feed/reel-1": sub})
    store.delete(full_projection(store, to_root)[MOUNTS_PATH])   # the record of where to stop, gone
    with pytest.raises(RefreshIntegrityError) as ei:
        refresh_tree(store, repo, "BK", to_root)
    assert ei.value.kind == "unreadable_tree"
    assert repo.root_kuri("BK") == base                          # the projection stays at its last good root


def test_a_mount_set_that_is_present_but_UNREADABLE_is_never_taken_for_no_mounts(store):
    """The other half of the same rule, and the half that was failing OPEN.

    A DELETED mounts blob raised from the store and alarmed (above). A blob that IS there and is not a
    mounts document — bytes that hash to their own kuri, so nothing upstream objects: a leaf filed at that
    path by some other writer, a SEALED record where a plaintext one was expected — was swallowed by
    `navigate.mounted_paths`, which answered `set()`. That empty prune sent the walk into every graft and
    wrote the mounted books' ORIGIN paths into this book's projection. Silently, and every invented path
    resolves.

    It also put the estate at odds with itself: `TreeBook._load_mounts` never guarded `json.loads`, so the
    WRITE side raised on the exact bytes the READ side called "no grafts". Both fail closed now, so an
    unreadable record has one meaning."""
    from content.navigate import mounted_paths
    from content.treebook import TreeBook

    repo = _repo()
    sub = _origin_subtree(store)
    base = _mounted_tree(store, {"/a.txt": b"one"}, {})
    refresh_tree(store, repo, "BK", base)

    junk = b"\x00\x01not a mounts document"                    # e.g. a sealed leaf at that path
    to_root = cascade([Leaf(path="/a.txt", kuri=store.put(b"two"), size=3),
                       Leaf(path=MOUNTS_PATH, kuri=store.put(junk), size=len(junk))],
                      store, mounts=[Mount(path="/feed/reel-1", kuri=sub)]).root_kuri

    with pytest.raises(ContentError):
        mounted_paths(store, to_root)
    with pytest.raises(RefreshIntegrityError) as ei:
        refresh_tree(store, repo, "BK", to_root)
    assert ei.value.kind == "unreadable_tree"
    assert repo.root_kuri("BK") == base                          # left at its last good root, as ever

    # and the tree's own writer says the same thing about the same bytes, which it always did
    class _Bare:                                                 # the two attributes `_load_mounts` reads
        store = None
        MOUNTS_PATH = TreeBook.MOUNTS_PATH

    bare = _Bare()
    bare.store = store
    # Name the exception. `pytest.raises(Exception)` would also pass on an AttributeError from the stub
    # itself, which would prove nothing about the mount set — the same weak-assertion shape as asserting
    # that unpadding throws when the property is that the plaintext is not recovered.
    with pytest.raises((ContentError, ValueError, UnicodeDecodeError)):
        TreeBook._load_mounts(bare, to_root)


def test_a_folder_whose_MOUNT_STATUS_flips_without_its_kuri_moving(store):
    """The exception the headline invariant would otherwise have, asserted rather than assumed.

    A grafted folder is deliberately byte-identical to an owned one in its parent's entry, so a folder can
    keep its EXACT kuri while changing from owned to grafted — only the tree's mount record moved. The
    Merkle prune runs on kuris, so it would skip precisely the node whose projection changed completely:
    everything below it leaves the projection (or, in the other direction, arrives in it).

    No writer produces this pair today — `cascade` refuses a leaf inside a graft and `cascade_delta`'s
    callers pass no mounts — so it is currently unreachable. That is an accident of who calls what, not
    an invariant, and the invariant is what this module rests on."""
    owned = _mounted_tree(store, {"/a.txt": b"one", "/m/x.txt": b"mine"}, {})
    same_kuri = full_projection(store, owned)["/m"]          # the identical folder, now grafted in
    grafted = _mounted_tree(store, {"/a.txt": b"one"}, {"/m": same_kuri})

    up, rm = project_delta(store, owned, grafted)
    assert up["/m"] == same_kuri and "/m/x.txt" in rm        # owned → grafted: the inside leaves
    assert _apply(full_projection(store, owned), up, rm) == full_projection(store, grafted)

    up, rm = project_delta(store, grafted, owned)            # and grafted → owned: the inside arrives
    assert up["/m/x.txt"]
    assert _apply(full_projection(store, grafted), up, rm) == full_projection(store, owned)


# ---- supports_delta: the capability is asked for, and confirmed ------------------------------------

class _WholesaleOnlyMirror:
    """Shaped like `index_sync.RemoteIndexRepository`: it DECLARES no incremental support, and its
    `refresh_paths` exists and raises — there is no delta endpoint over HTTP."""

    supports_incremental_refresh = False

    def __init__(self):
        self.held = _FakeRepo()
        self.refusals = 0

    def put_book(self, book, *, root_kuri, paths, ytypes=None, sizes=None):
        self.held.put_book(book, root_kuri=root_kuri, paths=paths, ytypes=ytypes, sizes=sizes)

    def refresh_paths(self, *_a, **_k):
        self.refusals += 1
        raise NotImplementedError("no incremental-refresh endpoint")

    def remove_book(self, book):
        self.held.books.pop(book, None)


def test_refresh_tree_through_a_tee_keeps_a_wholesale_only_mirror_current(store):
    """`refresh_tree` is the CHAIN WATCHER's refresh, and the watcher's repository can be a tee over a
    push mirror exactly as the write-through's can. A `hasattr(repository, "refresh_paths")` check passes
    on the tee — it can ROUTE a delta — while the mirror behind it raises; the tee logs mirror failures
    by design, so the refresh returns success and the master index freezes at whatever it last received.

    Same defect, same fix, and it needs its own test: the write-through's tee test passes with this call
    site still on `hasattr`, so fixing one and testing the other proves nothing about this one."""
    from content.index_sync import TeeRepository

    r1 = _tree(store, {"/a.txt": b"a", "/docs/b.txt": b"b"})
    r2 = _tree(store, {"/a.txt": b"a", "/docs/b.txt": b"b", "/docs/c.txt": b"c"})

    local, mirror = _FakeRepo(), _WholesaleOnlyMirror()
    tee = TeeRepository(local, [mirror])
    refresh_tree(store, tee, "BK", r1)                      # cold: wholesale on both
    assert mirror.held.root_kuri("BK") == r1

    refresh_tree(store, tee, "BK", r2)
    assert mirror.refusals == 0, "the tee must not be asked for a delta it cannot fan out"
    assert mirror.held.root_kuri("BK") == local.root_kuri("BK") == r2
    assert mirror.held.paths("BK") == local.paths("BK"), "the mirror must not freeze behind the local"
    assert "/docs/c.txt" in mirror.held.paths("BK")


def test_refresh_tree_still_takes_the_delta_when_every_backend_can(store):
    """The converse, so the capability check is not a blanket retreat to wholesale."""
    from content.index_sync import TeeRepository

    r1 = _tree(store, {"/a.txt": b"a", "/docs/b.txt": b"b"})
    r2 = _tree(store, {"/a.txt": b"a", "/docs/b.txt": b"b", "/docs/c.txt": b"c"})
    local, mirror = _FakeRepo(), _FakeRepo()
    tee = TeeRepository(local, [mirror])
    refresh_tree(store, tee, "BK", r1)
    stats = {}
    refresh_tree(store, tee, "BK", r2, stats=stats)
    assert stats["path"] == "delta"
    assert mirror.paths("BK") == local.paths("BK") == sorted(full_projection(store, r2))


def test_a_declaration_of_support_does_not_conjure_the_method(store):
    """A repository can declare support it does not implement. Callers guard themselves against
    `NotImplementedError` — the refusal a declaration might honestly be wrong about — not against a
    missing attribute, so trusting the flag turns a mistaken declaration into an `AttributeError` on the
    write path. Fail CLOSED: an unbacked declaration reads as no support, i.e. the wholesale write, which
    every repository can do."""

    class _Liar:
        supports_incremental_refresh = True

        def __init__(self):
            self.inner = _FakeRepo()

        def put_book(self, *a, **k):
            self.inner.put_book(*a, **k)

        def root_kuri(self, book):
            return self.inner.root_kuri(book)

    assert supports_delta(_Liar()) is False
    r1 = _tree(store, {"/a.txt": b"a"})
    r2 = _tree(store, {"/a.txt": b"a", "/b.txt": b"b"})
    liar = _Liar()
    refresh_tree(store, liar, "BK", r1)
    refresh_tree(store, liar, "BK", r2)                     # must not raise AttributeError
    assert liar.inner.paths("BK") == sorted(full_projection(store, r2))


def test_a_declaration_of_no_support_wins_over_a_present_method():
    """And the flag is not merely advisory: a backend that HAS `refresh_paths` and declares False is
    wholesale — that is the `RemoteIndexRepository` case."""
    assert supports_delta(_WholesaleOnlyMirror()) is False
    assert supports_delta(_FakeRepo()) is True              # no declaration → the duck-check stands
