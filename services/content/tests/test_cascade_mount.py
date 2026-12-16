"""Grafting a subtree by kuri — `cascade(mounts=…)` and `TreeBook.mount_folder`.

A folder yObj embeds its children's kuris, so a folder's kuri is its whole subtree. That makes attaching a
subtree to another tree an O(1) act: one child entry carrying that kuri. These tests pin the properties the
publish-by-graft design rests on:

  * a mounted subtree is INDISTINGUISHABLE from an owned one, so a reader needs to know nothing about it;
  * grafting stores NO leaf bytes — that is the whole economy of it;
  * a graft is idempotent and replaceable, because a redelivered publish task must not duplicate a post;
  * the tree resolves THROUGH the mount, so the grafted bytes are actually reachable and not just named.
"""
from __future__ import annotations

import json

import pytest

from content import navigate
from content.archiver import Archiver
from content.cascade import Leaf, Mount, cascade
from content.store import ContentStore
from content.tree import canonical_json
from content.treebook import TreeBook


class MemBackend:
    def __init__(self):
        self.blobs: dict[str, bytes] = {}
        self.puts = 0

    def write(self, key: str, data: bytes) -> None:
        self.puts += 1
        self.blobs[key] = bytes(data)

    def read(self, key: str) -> bytes:
        return self.blobs[key]

    def exists(self, key: str) -> bool:
        return key in self.blobs

    def delete(self, key: str) -> None:
        self.blobs.pop(key, None)


@pytest.fixture
def store():
    return ContentStore(MemBackend())


class FakeMnembook:
    def add_arikuri(self, kuri, channel_id, *, signer): pass

    def list_arikuris(self, channel_id): return []


def _subtree_alt(store) -> str:
    """A DIFFERENT subtree, so a replace is observably a replace."""
    leaves = [Leaf(path="/frame.html", kuri=store.put(b"<html>another</html>"), size=19)]
    return cascade(leaves, store).root_kuri


def _subtree(store) -> str:
    """A standalone subtree — a reel: frame.html + a script — returning its root kuri."""
    leaves = [Leaf(path="/frame.html", kuri=store.put(b"<html>the stick</html>"), size=22),
              Leaf(path="/scripts/app.js", kuri=store.put(b"draw()"), size=6)]
    return cascade(leaves, store).root_kuri


# ---- the property the design rests on ------------------------------------------------------------

def test_a_mounted_subtree_KEEPS_ITS_ORIGIN_PATHS_and_that_is_visible(store):
    """The limit of the graft, pinned so nobody later assumes the stronger thing.

    A folder yObj records its own `label` and its children's absolute `yobj` paths, so a subtree's kuri is
    a function of WHERE IT WAS BUILT. Grafting it elsewhere therefore does NOT reproduce the tree you would
    get by owning those files at the new location — the mounted folder still describes its origin.

    This is a true statement about the record (these bytes came from there) and it costs nothing that
    matters: resolution walks by child NAME, so reads are unaffected. Rewriting the labels would mean
    re-hashing the whole subtree, which is exactly the O(files) cost the graft exists to avoid."""
    owned = cascade([Leaf(path="/feed/reel-1/frame.html", kuri=store.put(b"<html>the stick</html>"), size=22),
                     Leaf(path="/feed/reel-1/scripts/app.js", kuri=store.put(b"draw()"), size=6)], store)

    sub_root = _subtree(store)
    grafted = cascade([], store, mounts=[Mount(path="/feed/reel-1", kuri=sub_root)])

    assert grafted.root_kuri != owned.root_kuri
    # what matters instead: the SAME leaf bytes are reachable at the same path through either tree
    for root in (owned.root_kuri, grafted.root_kuri):
        leaf = navigate.resolve(store, root, "/feed/reel-1/frame.html")
        assert bytes(store.get(leaf)) == b"<html>the stick</html>"


def test_grafting_stores_NO_leaf_bytes(store):
    """The economy of the whole thing: publishing a reel writes folder yObjs, never its content.

    If this ever regresses to copying, publishing silently goes back to costing O(files) — and the number
    that would have caught it is this one."""
    sub_root = _subtree(store)
    before = store.backend.puts

    cascade([], store, mounts=[Mount(path="/feed/reel-1", kuri=sub_root)])

    # only the folder yObjs on the path to the mount ("/feed" and "/") — no reel byte is re-written
    assert store.backend.puts - before == 2


def test_the_mounted_subtree_RESOLVES_through_the_graft(store):
    """Naming a subtree is not reaching it. The point of the mount is that a walk from the containing
    tree's root arrives at the grafted leaf's bytes, with no lookup table and no knowledge of the graft."""
    sub_root = _subtree(store)
    root = cascade([], store, mounts=[Mount(path="/feed/reel-1", kuri=sub_root)]).root_kuri

    leaf_kuri = navigate.resolve(store, root, "/feed/reel-1/frame.html")
    assert bytes(store.get(leaf_kuri)) == b"<html>the stick</html>"
    # and the walk sees an ordinary folder
    kids = list(navigate.children(store, navigate.resolve(store, root, "/feed")))
    assert [c.is_folder for c in kids] == [True] and len(kids) == 1


def test_a_graft_costs_the_same_however_big_the_subtree_is(store):
    """Two subtrees, one with 2 files and one with 40. Both graft in the same number of writes, because
    the cascade never looks inside either. This is the claim `publish-by-graft.md` makes."""
    small = _subtree(store)
    big = cascade([Leaf(path=f"/f{i}.bin", kuri=store.put(f"scene {i}".encode()), size=7)
                   for i in range(40)], store).root_kuri

    n_small = store.backend.puts
    cascade([], store, mounts=[Mount(path="/feed/a", kuri=small)])
    small_cost = store.backend.puts - n_small

    n_big = store.backend.puts
    cascade([], store, mounts=[Mount(path="/feed/b", kuri=big)])
    assert store.backend.puts - n_big == small_cost


# ---- the errors that must not be silent ----------------------------------------------------------

def test_a_mount_and_a_leaf_at_one_path_is_refused(store):
    """A name is a file or a folder, never both. Letting one win would make the root depend on iteration
    order — irreproducible, and the failure would appear as a kuri mismatch far from here."""
    sub_root = _subtree(store)
    with pytest.raises(ValueError, match="same path"):
        cascade([Leaf(path="/feed/reel-1", kuri=store.put(b"x"), size=1)], store,
                mounts=[Mount(path="/feed/reel-1", kuri=sub_root)])


def test_a_leaf_INSIDE_a_mounted_subtree_is_refused(store):
    """This tree does not own the inside of a mount, so a leaf placed there could never appear: the
    mount's kuri stands for its whole content. Refusing beats accepting a write that vanishes."""
    sub_root = _subtree(store)
    with pytest.raises(ValueError, match="INSIDE a mounted subtree"):
        cascade([Leaf(path="/feed/reel-1/extra.txt", kuri=store.put(b"x"), size=1)], store,
                mounts=[Mount(path="/feed/reel-1", kuri=sub_root)])


def test_mounting_at_the_root_is_refused(store):
    sub_root = _subtree(store)
    with pytest.raises(ValueError, match="cannot mount at"):
        cascade([], store, mounts=[Mount(path="/", kuri=sub_root)])


# ---- TreeBook.mount_folder -----------------------------------------------------------------------

def _book(store) -> TreeBook:
    return TreeBook(Archiver(store, FakeMnembook()), channel_id=1, book_uuid="feed-book")


def test_mount_folder_grafts_and_survives_LATER_WRITES(store):
    """The one that would have been found in production, late. A cascade rebuilds the tree from what it is
    given, so a mount left out of the next write disappears — and the resulting root is perfectly valid,
    so nothing raises, nothing logs, and the post is simply gone from the feed."""
    sub_root = _subtree(store)
    book = _book(store)
    book.mount_folder("/2026/W2954/reel-1", sub_root)

    book.file("/2026/W2954/note.txt", b"a later write", key=b"k" * 32, signer=None, file_arikuri=False)

    assert navigate.resolve(store, book.root_kuri, "/2026/W2954/reel-1/frame.html")
    assert set(book.mounts) == {"/2026/W2954/reel-1"}


def test_mount_folder_ACCOUNTS_the_graft_so_the_book_can_state_its_own_size(store):
    """A grafting book must be able to say how big it is — the thing the byte total still cannot do.

    `apply_mounts` already reads the graft's root to check this store can reach it; that same read carries
    the subtree's `leaf_count`, so accounting costs no extra get. Pinned through the ROOT's number rather
    than through the mount entry, because the point is that the total ABOVE the graft includes what is
    under it: revert the `leaf_count=` on the `Mount` and this root reads unknown instead."""
    sub_root = _subtree(store)
    sub_leaves = navigate.read_folder(store, sub_root)["leaf_count"]
    assert sub_leaves > 1, "the fixture subtree is too small to distinguish a total from a child count"

    book = _book(store)
    book.file("/note.txt", b"owned", key=b"k" * 32, signer=None, file_arikuri=False)
    owned = navigate.read_folder(store, book.root_kuri)["leaf_count"]

    book.mount_folder("/reel-1", sub_root)
    root = navigate.read_folder(store, book.root_kuri)
    # +1 for the MOUNTS_PATH record leaf the graft itself writes, which is an owned leaf like any other
    assert root["leaf_count"] == owned + sub_leaves + 1, (
        f"root says {root.get('leaf_count')}; owned={owned} graft={sub_leaves}")
    assert book.mounts["/reel-1"].leaf_count == sub_leaves

    # …and the number survives a reload, because it is recorded next to the kuri rather than re-read
    reloaded = _book(store)
    reloaded.load(book.root_kuri)
    assert reloaded.mounts["/reel-1"].leaf_count == sub_leaves
    assert reloaded._recascade().root_kuri == book.root_kuri, "a reload re-derived a different tree"


def test_an_UNCOUNTED_graft_makes_the_book_size_unknown_not_wrong(store):
    """The safe direction, asserted. A graft whose root predates `/ytypes/list/` 2.1.0 carries no count,
    and every folder above it must then read UNKNOWN — never a total that silently omits the subtree."""
    sub_root = _subtree(store)
    stripped = json.loads(bytes(store.get(sub_root)).decode("utf-8"))
    del stripped["leaf_count"]                      # a 2.0.0-era subtree root
    bare_root = store.put(canonical_json(stripped).encode("utf-8"))

    book = _book(store)
    book.file("/note.txt", b"owned", key=b"k" * 32, signer=None, file_arikuri=False)
    assert "leaf_count" in navigate.read_folder(store, book.root_kuri), "the book started unaccounted"

    book.mount_folder("/reel-1", bare_root)
    root = navigate.read_folder(store, book.root_kuri)
    assert "leaf_count" not in root, f"the root claims {root.get('leaf_count')} over an uncounted graft"
    assert book.mounts["/reel-1"].leaf_count is None


def test_re_grafting_the_same_subtree_is_a_no_op_root(store):
    """Cloud Tasks delivers at least once, so a redelivered publish must not duplicate a post or move the
    feed's root. Same path + same kuri ⇒ same tree."""
    sub_root = _subtree(store)
    book = _book(store)
    first = book.mount_folder("/feed/reel-1", sub_root)
    assert book.mount_folder("/feed/reel-1", sub_root) == first


def test_re_grafting_a_MOVED_subtree_replaces_it(store):
    """A member edits a reel: its subtree cascades to a new kuri, and the feed must point at the new one
    rather than accumulate both."""
    sub_root = _subtree(store)
    book = _book(store)
    book.mount_folder("/feed/reel-1", sub_root)

    moved = cascade([Leaf(path="/frame.html", kuri=store.put(b"<html>revised</html>"), size=20)],
                    store).root_kuri
    book.mount_folder("/feed/reel-1", moved)

    assert book.mounts["/feed/reel-1"].kuri == moved
    leaf = navigate.resolve(store, book.root_kuri, "/feed/reel-1/frame.html")
    assert bytes(store.get(leaf)) == b"<html>revised</html>"


def test_mount_folder_refuses_a_path_that_is_already_a_leaf(store):
    book = _book(store)
    book.file("/feed/reel-1", b"a file", key=b"k" * 32, signer=None, file_arikuri=False)
    with pytest.raises(ValueError, match="never both"):
        book.mount_folder("/feed/reel-1", _subtree(store))


# ---- the round trip: a mount must survive being loaded from its root ------------------------------

def test_a_LOADED_book_keeps_its_mounts_and_does_not_walk_into_them(store):
    """The bug that would have shipped. `load()` rebuilds the leaf set by walking the tree, and a mounted
    folder looks exactly like an owned one from its parent's entry — so the walk descends in, records the
    subtree's ORIGIN paths as this book's leaves, and the next write re-files another book's files under
    paths that never existed here. mnembyte calls `load()` on every request.

    So the mount set is part of the book (`MOUNTS_PATH`), read before the walk, and the walk stops there."""
    sub_root = _subtree(store)
    book = _book(store)
    book.mount_folder("/2026/W2954/reel-1", sub_root)
    root = book.root_kuri

    fresh = _book(store)                       # a different process, holding nothing
    fresh.load(root)

    assert {p: m.kuri for p, m in fresh.mounts.items()} == {"/2026/W2954/reel-1": sub_root}
    # the subtree's origin paths did NOT become this book's leaves
    assert "/frame.html" not in fresh.leaf_map()
    assert not any(p.startswith("/2026/W2954/reel-1/") for p in fresh.leaf_map())
    # and the mounted folder is not claimed as a folder this book rebuilds
    assert "/2026/W2954/reel-1" not in fresh.folder_kuris


def test_a_loaded_book_REPRODUCES_ITS_ROOT_on_the_next_cascade(store):
    """The load/cascade round trip. If a mount were lost or converted on load, the next write would move
    the root for no reason — and the mounted post would silently vanish from the feed while every kuri
    stayed valid, so nothing would raise and nothing would log.

    The re-write is an idempotent RE-GRAFT rather than a re-`file()`: sealing is nonce-randomised, so
    re-filing identical bytes mints a different leaf kuri and would move the root for a reason that has
    nothing to do with mounts."""
    sub_root = _subtree(store)
    book = _book(store)
    book.mount_folder("/feed/reel-1", sub_root)
    book.file("/feed/note.txt", b"hello", key=b"k" * 32, signer=None, file_arikuri=False)
    expected = book.root_kuri

    fresh = _book(store)
    fresh.load(expected)
    fresh.mount_folder("/feed/reel-1", sub_root)          # the same graft: nothing about the tree changes

    assert fresh.root_kuri == expected
    assert navigate.resolve(store, fresh.root_kuri, "/feed/reel-1/frame.html")


def test_a_book_with_NO_mounts_still_loads_exactly_as_before(store):
    """Every book that predates grafting has no `MOUNTS_PATH`, and an absent one must read as "no mounts"
    rather than as an error — this path is on every load in the estate."""
    book = _book(store)
    book.file("/a/b.txt", b"x", key=b"k" * 32, signer=None, file_arikuri=False)
    root = book.root_kuri

    fresh = _book(store)
    fresh.load(root)
    assert fresh.mounts == {} and fresh.leaf_map() == {"/a/b.txt": book.leaf_map()["/a/b.txt"]}
    assert fresh.root_kuri == root


# ---- the store boundary: mount what this book can READ ------------------------------------------

def test_mounting_a_kuri_THIS_STORE_CANNOT_READ_is_refused(store):
    """The failure that nearly shipped, now loud instead of silent.

    A kuri is a global content address; a store is not a global namespace. The estate namespaces sealed
    bytes per book (`<prefix><book_uuid>/`), so a kuri written by another book into its own namespace
    names bytes this one cannot fetch. Unchecked, that mount is the worst kind of wrong — the tree
    resolves, every kuri is valid, and every read 404s, which is the exact bug the graft replaces.

    The first attempt recorded the ORIGIN BOOK on the mount instead. That made the fact recordable without
    making it usable: every reader takes one store, and a mount's indirection is at a FOLDER, so the whole
    subtree below would have to switch stores mid-walk — which nothing does. Written, read back, consumed
    by nothing. A precondition is the honest shape."""
    elsewhere = ContentStore(MemBackend())
    foreign_root = cascade([Leaf(path="/frame.html", kuri=elsewhere.put(b"<html>x</html>"), size=13)],
                           elsewhere).root_kuri

    book = _book(store)
    with pytest.raises(Exception):
        book.mount_folder("/feed/reel-1", foreign_root)
    assert book.mounts == {} and book.root_kuri is None


def test_a_readable_kuri_mounts_normally(store):
    """The precondition must not refuse the case it exists to allow: same store, mount succeeds."""
    book = _book(store)
    book.mount_folder("/feed/reel-1", _subtree(store))
    assert set(book.mounts) == {"/feed/reel-1"}


# ---- the walkers must stop at a mount too, or the book's index disagrees with itself -------------

def test_EVERY_walker_stops_at_a_mount(store):
    """The finding that would have taken a book's index out of service.

    `load()` was taught to prune, and `walk_tree_entries` was not — and it is the one
    `content/index_refresh.py` and `content/checkpoint.py` use. So the anchor-side projection would walk
    INTO a mounted subtree and write its ORIGIN paths into the book's index as though the content hung
    there, while `TreeBook._write_through` projects from `folder_kuris`, which excludes mounts. Two
    projections of one book, disagreeing, with every kuri valid.

    The fix is that a walker DISCOVERS the mounts from the tree (`navigate.mounted_paths`) rather than
    being told about them, so no caller has to know grafting exists. This asserts it for both walkers at
    once — they must return the same paths, because a book with two answers has none."""
    from content import index_refresh

    sub_root = _subtree(store)
    book = _book(store)
    book.mount_folder("/2026/W2954/reel-1", sub_root)
    book.file("/2026/W2954/note.txt", b"owned", key=b"k" * 32, signer=None, file_arikuri=False)

    walked = {p for _k, p, _ku, _y, _s in navigate.walk_tree_entries(store, book.root_kuri)}
    batched = {p for _k, p, _ku, _y, _s in navigate.tree_entries(store, book.root_kuri)}
    assert walked == batched, "the two walkers disagree about the same tree"

    # the mounted FOLDER is present; nothing under it is, and its origin paths never appear
    assert "/2026/W2954/reel-1" in walked
    assert not any(p.startswith("/2026/W2954/reel-1/") for p in walked)
    assert "/frame.html" not in walked and "/scripts" not in walked

    # and the projection the index writes says the same thing
    projection = index_refresh.full_projection(store, book.root_kuri)
    assert "/frame.html" not in projection
    assert "/2026/W2954/note.txt" in projection


def test_a_caller_can_still_walk_everything_explicitly(store):
    """Discovery is the default, never a cage: an explicit empty `prune` walks the whole tree, which is
    what a tool auditing what a mount actually contains needs."""
    sub_root = _subtree(store)
    book = _book(store)
    book.mount_folder("/feed/reel-1", sub_root)

    everything = {p for _k, p, _ku, _y, _s in
                  navigate.walk_tree_entries(store, book.root_kuri, prune=set())}
    assert "/frame.html" in everything, "an explicit empty prune must descend into mounts"


# ---- the batch form: one cascade, one anchor, however many mounts ------------------------------------

def _counting_book(store, own):
    """A book whose store counts puts, so a test can assert the ECONOMY and not just the result."""
    return TreeBook(Archiver(store, FakeMnembook()), channel_id=7, book_uuid="f" * 32)


def test_MANY_mounts_cost_ONE_cascade(store):
    """The reason `apply_mounts` exists, pinned ABSOLUTELY rather than comparatively.

    A publisher mounting N members one call at a time pays N cascades and N ANCHORS — at a ~6s block that
    is ~6N seconds of waiting to move one root. Batched, N mounts are ONE cascade and ONE anchor, so 5
    publishes and 200 publishes cost the same and the sweep size stops being a tuning problem.

    THE FIRST VERSION OF THIS TEST WAS WORTHLESS: it asserted `batched < one_at_a_time` puts, and a
    mutation that cascaded per mount slowed BOTH sides, so the comparison still held and the test passed.
    A relative assertion cannot catch a regression that moves both ends. This one counts cascades and
    demands exactly one, for any N."""
    subs = [_subtree(store) for _ in range(5)]
    book = _counting_book(store, None)
    book.file("/seed.txt", b"seed", key=b"k" * 32, signer=None, file_arikuri=False, public=True)

    calls = {"n": 0}
    real = book._recascade

    def counting():
        calls["n"] += 1
        return real()

    book._recascade = counting
    book.apply_mounts(add=[(f"/m/{i:02x}/{i}", k) for i, k in enumerate(subs)])
    assert calls["n"] == 1, f"5 mounts took {calls['n']} cascades — the batch is cascading per mount"

    calls["n"] = 0
    book.apply_mounts(add=[(f"/m/{i:02x}/x{i}", k) for i, k in enumerate(subs[:2])])
    assert calls["n"] == 1, "the cascade count must not grow with the batch — it is ONE, for any N"

    # and the result is the same tree a one-at-a-time publisher would have built
    serial = _counting_book(store, None)
    serial.file("/seed.txt", b"seed", key=b"k" * 32, signer=None, file_arikuri=False, public=True)
    for i, k in enumerate(subs):
        serial.mount_folder(f"/m/{i:02x}/{i}", k)
    for i, k in enumerate(subs[:2]):
        serial.mount_folder(f"/m/{i:02x}/x{i}", k)
    assert serial.root_kuri == book.root_kuri, "batching must not change the tree it produces"


def test_the_batch_is_ALL_OR_NOTHING(store):
    """A batch that validated as it applied could refuse halfway and leave the book holding some of the
    mounts it was asked for — a partial publish nobody asked for and nothing reports."""
    good = _subtree(store)
    book = _counting_book(store, None)
    root_before = book.file("/seed.txt", b"seed", key=b"k" * 32, signer=None, file_arikuri=False, public=True) and book.root_kuri

    with pytest.raises(ValueError, match="cannot mount at"):
        book.apply_mounts(add=[("/ok", good), ("/", good)])      # the SECOND entry is the bad one

    assert book.root_kuri == root_before, "a refused batch must leave the tree untouched"
    assert "/ok" not in book._mounts, "the good half of a refused batch was applied anyway"


def test_an_UNREADABLE_kuri_in_the_batch_refuses_the_WHOLE_batch(store):
    good = _subtree(store)
    book = _counting_book(store, None)
    root_before = book.file("/seed.txt", b"seed", key=b"k" * 32, signer=None, file_arikuri=False, public=True) and book.root_kuri
    absent = "blake3://" + "0" * 64

    with pytest.raises(Exception):
        book.apply_mounts(add=[("/ok", good), ("/nope", absent)])

    assert book.root_kuri == root_before
    assert "/ok" not in book._mounts


def test_remove_UNLINKS_a_mount_without_touching_the_bytes(store):
    """Retraction is un-linking: the subtree's bytes stay, every prior anchored root still reaches them,
    and only reachability from THIS tree goes."""
    sub = _subtree(store)
    book = _counting_book(store, None)
    book.apply_mounts(add=[("/m/aa/1", sub)])
    leaf = navigate.resolve(store, book.root_kuri, "/m/aa/1/frame.html")
    assert bytes(store.get(leaf)) == b"<html>the stick</html>"

    book.apply_mounts(remove=["/m/aa/1"])

    assert "/m/aa/1" not in book._mounts
    with pytest.raises(Exception):
        navigate.resolve(store, book.root_kuri, "/m/aa/1/frame.html")
    assert bytes(store.get(leaf)) == b"<html>the stick</html>", "un-linking must not remove the bytes"


def test_remove_then_add_of_one_path_is_a_REPLACE(store):
    a, b = _subtree(store), _subtree_alt(store)
    book = _counting_book(store, None)
    book.apply_mounts(add=[("/m/aa/1", a)])
    book.apply_mounts(remove=["/m/aa/1"], add=[("/m/aa/1", b)])
    assert book._mounts["/m/aa/1"].kuri == b


# ---- cascade_delta(mounts=): a graft rides the O(commit) path --------------------------------------
#
# A publish that cannot enter the delta path forces a full cascade over the whole book — the one cost
# grafting exists to avoid. These pin that a graft rides the delta, that it rides to the SAME root a full
# cascade would derive, and that the mount/leaf refusals hold identically on both sides.

from content.cascade import cascade_delta                          # noqa: E402


def _base(store):
    """A book with a couple of unrelated subtrees, so "carried verbatim" has something to carry."""
    return cascade([Leaf(path="/docs/a.txt", kuri=store.put(b"aaa"), size=3),
                    Leaf(path="/docs/deep/b.txt", kuri=store.put(b"bb"), size=2),
                    Leaf(path="/notes/c.txt", kuri=store.put(b"c"), size=1)], store)


def test_cascade_delta_mount_derives_THE_SAME_ROOT_as_a_full_cascade(store):
    """The correctness contract. If the two cascades disagree by one field of the mount's child entry,
    the same book anchored through the two paths lands on two different roots — and the failure surfaces
    as a CAS mismatch nowhere near here."""
    sub = _subtree(store)
    leaves = [Leaf(path="/docs/a.txt", kuri=store.put(b"aaa"), size=3),
              Leaf(path="/docs/deep/b.txt", kuri=store.put(b"bb"), size=2),
              Leaf(path="/notes/c.txt", kuri=store.put(b"c"), size=1)]
    base = cascade(leaves, store)
    mounts = [Mount(path="/feed/reel-1", kuri=sub)]

    full = cascade(leaves, store, mounts=mounts)
    delta = cascade_delta(base.root_kuri, store, mounts=mounts)

    assert delta.root_kuri == full.root_kuri


def test_cascade_delta_mounts_MANY_derive_the_same_root_as_a_full_cascade(store):
    """Several grafts in one delta, given in a scrambled order, across shards — still the oracle's root."""
    subs = [_subtree(store), _subtree_alt(store), _subtree(store)]
    leaves = [Leaf(path="/docs/a.txt", kuri=store.put(b"aaa"), size=3)]
    base = cascade(leaves, store)
    mounts = [Mount(path="/m/f2/two", kuri=subs[1]),
              Mount(path="/m/aa/one", kuri=subs[0]),
              Mount(path="/other/three", kuri=subs[2])]

    full = cascade(leaves, store, mounts=mounts)
    delta = cascade_delta(base.root_kuri, store, mounts=list(reversed(mounts)))

    assert delta.root_kuri == full.root_kuri


def test_cascade_delta_mount_and_leaf_changes_TOGETHER_match_the_full_cascade(store):
    """A session window is mixed. The graft and the leaf writes must roll up together to one root, and it
    must be the one a full cascade over the resulting leaf+mount set derives."""
    sub = _subtree(store)
    a2 = store.put(b"AAAA")
    final_leaves = [Leaf(path="/docs/a.txt", kuri=a2, size=4),
                    Leaf(path="/notes/c.txt", kuri=store.put(b"c"), size=1)]
    base = cascade([Leaf(path="/docs/a.txt", kuri=store.put(b"aaa"), size=3),
                    Leaf(path="/docs/deep/b.txt", kuri=store.put(b"bb"), size=2),
                    Leaf(path="/notes/c.txt", kuri=store.put(b"c"), size=1)], store)
    mounts = [Mount(path="/feed/reel-1", kuri=sub)]

    full = cascade(final_leaves, store, mounts=mounts)
    delta = cascade_delta(base.root_kuri, store,
                          changed=[Leaf(path="/docs/a.txt", kuri=a2, size=4)],
                          removed=["/docs/deep/b.txt"], mounts=mounts)

    assert delta.root_kuri == full.root_kuri


def test_cascade_delta_mount_READS_ONLY_THE_MOUNTS_OWN_PATH(store):
    """The whole reason a graft must ride the delta: the read cost is the mount's OWN DEPTH, not the
    book's size. Pinned ABSOLUTELY — exactly 3 folder reads for a graft 3 deep into a 60-file, 60-shard
    book, one per folder along its path — because "fewer reads than a full cascade" would still pass if
    both sides regressed together."""
    leaves = [Leaf(path=f"/archive/{i:02x}/f{i}.bin", kuri=store.put(f"x{i}".encode()), size=2)
              for i in range(60)]
    base = cascade(leaves, store)
    sub = _subtree(store)
    mounts = [Mount(path="/archive/0a/reel-1", kuri=sub)]      # into an EXISTING shard: /, /archive, /archive/0a
    oracle = cascade(leaves, store, mounts=mounts).root_kuri

    reads = {"n": 0}
    real_get = store.get

    def counting(kuri):
        reads["n"] += 1
        return real_get(kuri)

    store.get = counting
    try:
        delta = cascade_delta(base.root_kuri, store, mounts=mounts)
    finally:
        store.get = real_get

    assert reads["n"] == 3, f"a depth-3 graft read {reads['n']} folder yObjs — it is walking the book"
    assert delta.root_kuri == oracle


def test_cascade_delta_mount_CARRIES_untouched_siblings_verbatim(store):
    """Nothing outside the mount's own path may be rebuilt, or the graft is quietly rewriting the book —
    and the grafted bytes must actually be reachable through the new root, not merely named by it."""
    base = _base(store)
    sub = _subtree(store)
    delta = cascade_delta(base.root_kuri, store, mounts=[Mount(path="/feed/reel-1", kuri=sub)])

    assert "/docs" not in delta.folder_kuris, "an untouched folder was rebuilt"
    assert navigate.resolve(store, delta.root_kuri, "/docs") == base.folder_kuris["/docs"]
    assert navigate.resolve(store, delta.root_kuri, "/notes") == base.folder_kuris["/notes"]
    assert bytes(store.get(navigate.resolve(store, delta.root_kuri, "/feed/reel-1/frame.html"))) \
        == b"<html>the stick</html>"


def test_cascade_delta_REMOUNT_at_an_existing_mount_path_replaces_it(store):
    """A redelivered publish task must not duplicate a post, and a moved subtree must land."""
    base = _base(store)
    a, b = _subtree(store), _subtree_alt(store)
    first = cascade_delta(base.root_kuri, store, mounts=[Mount(path="/feed/reel-1", kuri=a)])

    same = cascade_delta(first.root_kuri, store, mounts=[Mount(path="/feed/reel-1", kuri=a)])
    assert same.root_kuri == first.root_kuri, "re-grafting an unmoved subtree must not move the root"

    moved = cascade_delta(first.root_kuri, store, mounts=[Mount(path="/feed/reel-1", kuri=b)])
    assert navigate.resolve(store, moved.root_kuri, "/feed/reel-1") == b


def test_cascade_delta_mount_over_a_FILE_is_refused_unless_the_file_is_removed(store):
    """A path is a file or a folder, never both — but retiring the file in the SAME changeset frees the
    path, the mount-flavoured twin of the remove-then-place a plain delta already allows."""
    base = cascade([Leaf(path="/feed/reel-1", kuri=store.put(b"x"), size=1)], store)
    sub = _subtree(store)

    with pytest.raises(ValueError, match="same path"):
        cascade_delta(base.root_kuri, store, mounts=[Mount(path="/feed/reel-1", kuri=sub)])

    freed = cascade_delta(base.root_kuri, store, removed=["/feed/reel-1"],
                          mounts=[Mount(path="/feed/reel-1", kuri=sub)])
    assert freed.root_kuri == cascade([], store, mounts=[Mount(path="/feed/reel-1", kuri=sub)]).root_kuri


def test_cascade_delta_a_changed_leaf_AT_a_mount_path_is_refused(store):
    """The same refusal the full cascade makes, so the two paths cannot disagree about what is legal."""
    base = _base(store)
    sub = _subtree(store)
    with pytest.raises(ValueError, match="same path"):
        cascade_delta(base.root_kuri, store,
                      changed=[Leaf(path="/feed/reel-1", kuri=store.put(b"x"), size=1)],
                      mounts=[Mount(path="/feed/reel-1", kuri=sub)])


def test_cascade_delta_a_leaf_INSIDE_a_mounted_subtree_is_refused(store):
    """This tree does not own the inside of a mount, so a leaf written there would simply vanish."""
    base = _base(store)
    sub = _subtree(store)
    with pytest.raises(ValueError, match="INSIDE a mounted subtree"):
        cascade_delta(base.root_kuri, store,
                      changed=[Leaf(path="/feed/reel-1/extra.txt", kuri=store.put(b"x"), size=1)],
                      mounts=[Mount(path="/feed/reel-1", kuri=sub)])


def test_cascade_delta_mounting_at_the_root_is_refused(store):
    base = _base(store)
    with pytest.raises(ValueError, match="cannot mount at"):
        cascade_delta(base.root_kuri, store, mounts=[Mount(path="/", kuri=_subtree(store))])


def test_cascade_delta_duplicate_mounts_at_one_path_LAST_WINS(store):
    """Path-keyed, like duplicate `changed` leaves — so a batch built by appending is deterministic."""
    base = _base(store)
    a, b = _subtree(store), _subtree_alt(store)
    delta = cascade_delta(base.root_kuri, store,
                          mounts=[Mount(path="/feed/x", kuri=a), Mount(path="/feed/x", kuri=b)])
    assert navigate.resolve(store, delta.root_kuri, "/feed/x") == b


def test_cascade_delta_a_mount_contributes_NO_size(store):
    """A mount carries no size and the delta must not invent one: a book that grafts cannot state a total
    for bytes it deliberately never walked, and a fabricated number would be worse than the absence."""
    base = _base(store)
    delta = cascade_delta(base.root_kuri, store, mounts=[Mount(path="/feed/x", kuri=_subtree(store))])
    assert delta.size_delta == 0


def test_the_WRITER_and_the_WALKERS_project_a_mount_identically(store):
    """One book, one projection. The writer projects from the cascade's `folder_kuris`; the anchor-side
    refresh (`index_refresh`) projects by walking the tree. They must produce the same path set for a book
    that carries a graft, or the index flips between two answers depending on which of them touched it last
    — the writer erasing the mount path on every `put_book`, the watcher re-adding it on every anchor.

    The agreed answer: the mount's OWN path is projected (its entry is in this book's own folder yObj and
    `navigate.resolve` answers it), and nothing below it is."""
    from content import index_refresh

    class _Repo:
        def __init__(self):
            self.paths, self.root = {}, None

        def put_book(self, book, *, root_kuri, paths, ytypes=None, sizes=None):
            self.paths, self.root, self.ytypes = dict(paths), root_kuri, dict(ytypes or {})

        def remove_book(self, book): pass

        def root_kuri(self, book): return self.root

    repo = _Repo()
    book = TreeBook(Archiver(store, FakeMnembook()), channel_id=1, book_uuid="feed-book", repository=repo)
    book.mount_folder("/2026/W2954/reel-1", _subtree(store))
    book.file("/2026/W2954/note.txt", b"owned", key=b"k" * 32, signer=None, file_arikuri=False)

    assert repo.paths == index_refresh.full_projection(store, book.root_kuri)
    assert repo.paths["/2026/W2954/reel-1"] and repo.ytypes["/2026/W2954/reel-1"] == navigate.LIST_YTYPE
    assert "/frame.html" not in repo.paths

    # and a FOLLOWER that only load()s the synced root reaches the same projection
    follower = _Repo()
    TreeBook(Archiver(store, FakeMnembook()), channel_id=1, book_uuid="feed-book",
             repository=follower).load(book.root_kuri)
    assert follower.paths == repo.paths


def test_RE_MOUNTING_over_an_existing_graft_carries_the_new_count(store):
    """`cascade_delta`'s re-mount branch — the one that replaces a folder entry already there.

    The gate instrumented it and found the whole content suite executes it ZERO times, and that mutating
    its count to `None` left 2456 tests green. A wrong value there silently zeroes a grafting book's
    total, so it gets a test now rather than an argument.

    Re-mounting is the ordinary shape, not an exotic one: `mount_folder` is idempotent under a redelivered
    task, and a graft whose subtree has MOVED re-mounts at the same path with a different kuri."""
    base = _base(store)
    first, second = _subtree(store), _subtree_alt(store)

    r1 = cascade_delta(base.root_kuri, store, mounts=[Mount(path="/feed/reel", kuri=first, leaf_count=2)])
    got1 = next(c for c in navigate.children(store, navigate.resolve(store, r1.root_kuri, "/feed"))
                if c.label == "/feed/reel")
    assert got1.leaf_count == 2, got1.leaf_count

    # re-mount the SAME path over the existing entry, with a different subtree and a different count
    r2 = cascade_delta(r1.root_kuri, store, mounts=[Mount(path="/feed/reel", kuri=second, leaf_count=1)])
    got2 = next(c for c in navigate.children(store, navigate.resolve(store, r2.root_kuri, "/feed"))
                if c.label == "/feed/reel")
    assert got2.kuri == second, "the re-mount did not replace the grafted kuri"
    assert got2.leaf_count == 1, (
        f"the re-mount carried {got2.leaf_count} — the OLD count survived, so the book's total is stale")

    # …and the folders above it moved with it: a stale count upstream is the failure this guards
    assert navigate.read_folder(store, r2.root_kuri).get("leaf_count") \
        != navigate.read_folder(store, r1.root_kuri).get("leaf_count")


def test_an_UNACCOUNTED_graft_stays_unknown_ACROSS_A_RELOAD(store, tmp_path):
    """The 2x2 cell nothing covered: unaccounted graft AND a reload.

    `_record_mounts` writes `mount_leaves` only for grafts whose count is known, and `_load_mounts` reads
    a missing entry back as None. That `else None` is the ONE token keeping an unaccounted graft unknown
    on reload — turn it into `else 0` and the whole content suite stays green, while two things break at
    once:

      · the book claims a confident total that OMITS the entire grafted subtree, and
      · a pure RELOAD re-derives a DIFFERENT root, so loading a book changes it.

    The existing tests cover accounted+reload and unaccounted+no-reload. This is the corner where the
    persistence format has to carry "unknown" rather than a number, and it is the corner a pre-2.1.0
    subtree grafted into a live book actually lands in."""
    import json
    from content.tree import canonical_json

    # a pre-2.1.0 subtree: strip its root's count so the graft is genuinely unaccounted
    sub = _subtree(store)
    stripped = json.loads(bytes(store.get(sub)).decode("utf-8"))
    sub_leaves = stripped.pop("leaf_count")
    assert sub_leaves > 1, "the fixture subtree is too small to be worth omitting"
    legacy_sub = store.put(canonical_json(stripped).encode("utf-8"))

    book = _book(store)
    book.file("/note.txt", b"owned", key=b"k" * 32, signer=None, file_arikuri=False)
    book.mount_folder("/reel-1", legacy_sub)
    root_before = book.root_kuri
    assert "leaf_count" not in navigate.read_folder(store, root_before), "the graft was not unaccounted"

    # RELOAD from the anchored root — the mount set comes back off the MOUNTS_PATH record, not from memory
    reloaded = _book(store)
    reloaded.load(root_before)
    assert reloaded.mounts["/reel-1"].leaf_count is None, (
        f"the reloaded mount says {reloaded.mounts['/reel-1'].leaf_count} — the record turned an unknown "
        f"into a number")

    # …and re-cascading from that reloaded state must reproduce the SAME root and the SAME unknown
    again = reloaded._recascade().root_kuri
    assert again == root_before, "a pure reload re-derived a different tree"
    assert "leaf_count" not in navigate.read_folder(store, again), (
        "after a reload the book claims a total that omits the whole grafted subtree")


def test_the_MOUNTS_record_OMITS_an_unknown_count_rather_than_writing_null(store):
    """The on-disk format, pinned — because in a content-addressed book the bytes ARE the identity.

    `_record_mounts` filters `leaf_count is not None` before writing `mount_leaves`. Dropping that filter
    is semantically inert on read (`_load_mounts` maps a non-int back to None either way) and every test
    stays green — but it writes `{"/reel-1": null}` instead of omitting the key, which is DIFFERENT BYTES,
    therefore a different leaf kuri, therefore a different root for the same tree.

    That is the one thing a content-addressed store cannot be relaxed about: two implementations that
    "mean the same" must not derive different roots, or a re-cascade looks like a change and two writers
    agreeing on the facts disagree on the anchor."""
    import json

    sub = _subtree(store)
    stripped = json.loads(bytes(store.get(sub)).decode("utf-8"))
    stripped.pop("leaf_count")
    legacy = store.put(canonical_json(stripped).encode("utf-8"))

    book = _book(store)
    book.file("/note.txt", b"owned", key=b"k" * 32, signer=None, file_arikuri=False)
    book.mount_folder("/legacy", legacy)          # unaccounted
    book.mount_folder("/modern", sub)             # accounted

    rec = json.loads(bytes(store.get(
        navigate.resolve(store, book.root_kuri, navigate.MOUNTS_PATH))).decode("utf-8"))
    leaves = rec.get("mount_leaves") or {}
    assert "/modern" in leaves, "an accounted graft must record its count"
    assert "/legacy" not in leaves, (
        f"an unknown count was WRITTEN rather than omitted ({leaves.get('/legacy')!r}) — different bytes "
        f"for the same tree means a different root")
    # …and unknown still survives the round trip, so omission is not silently losing it
    reloaded = _book(store)
    reloaded.load(book.root_kuri)
    assert reloaded.mounts["/legacy"].leaf_count is None
    assert isinstance(reloaded.mounts["/modern"].leaf_count, int)
