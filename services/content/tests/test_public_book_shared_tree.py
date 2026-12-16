"""A PUBLIC book publishes its WHOLE tree — folder yObjs included — into the shared namespace.

Leaves could already go there (`file(public=True, shared=True)`). Folder yObjs could not: `cascade` put them
wherever the book's own store pointed, which is that book's private namespace. The tree was therefore
published from the bytes up to one level below the point that matters, and the one thing the design rests on
did not work: `TreeBook.mount_folder` requires the mounted folder to be readable FROM THE MOUNTING BOOK'S
STORE, so a feed grafting a member's root hit a loud refusal on every publish. Publishing the leaves without
the folders that reach them publishes nothing.

So the setting belongs to the BOOK — a book is public or it is not — and it applies to both halves of every
write. What is bought is that attaching any subtree of a public book to any other book is free: every store
falls back to the one shared namespace, so a feed, a repost or a follow book mounts a kuri and resolves
straight through to the bytes.

The first test here is the end-to-end one that did not work. The rest pin the edges, and the private-book
tests pin the half a refactor drops: a default `TreeBook` must still seal and write per-book, exactly as
before, folder yObjs included.
"""
from __future__ import annotations

import pytest

from content.archiver import Archiver
from content.cascade import Leaf, cascade
from content.crypto import DecryptionError
from content.navigate import NotInTree
from content.store import ContentStore
from content.treebook import TreeBook

KEY = b"k" * 32
OTHER_KEY = b"z" * 32


class MemBackend:
    def __init__(self):
        self.blobs: dict[str, bytes] = {}

    def write(self, key: str, data: bytes) -> None:
        self.blobs[key] = bytes(data)

    def read(self, key: str) -> bytes:
        return self.blobs[key]

    def exists(self, key: str) -> bool:
        return key in self.blobs

    def delete(self, key: str) -> None:
        self.blobs.pop(key, None)


class FakeMnembook:
    def add_arikuri(self, kuri, channel_id, *, signer): pass

    def list_arikuris(self, channel_id): return []


@pytest.fixture
def shared():
    """ONE deployment-wide public namespace, shared by every book in these tests."""
    return MemBackend()


def _book(shared_backend, *, channel_id: int, uuid: str, public: bool):
    """A book with its OWN per-book namespace and the deployment's shared one. Returns (book, own).

    A PRIVATE book is built with NO `shared=` argument at all — the constructor's own default — because a
    private-books-unchanged test that spells `shared=False` cannot see the failure it exists to catch: a
    public default in the constructor would sail past it."""
    own = MemBackend()
    store = ContentStore(own, shared=shared_backend)
    archiver = Archiver(store, FakeMnembook())
    if not public:
        return TreeBook(archiver, channel_id=channel_id, book_uuid=uuid), own
    return TreeBook(archiver, channel_id=channel_id, book_uuid=uuid, shared=True), own


# ---- THE ONE THAT DID NOT WORK -----------------------------------------------------------------------

def test_a_FEED_can_mount_a_PUBLIC_BOOKS_ROOT_and_read_a_leaf_through_the_mount(shared):
    """Two books, two per-book stores, one shared namespace — end to end.

    The member's book is public, so its leaves AND its folder yObjs are in the shared namespace. The feed is
    an ordinary private book with a store of its own that has never seen a byte the member wrote. It grafts
    the member's root by kuri and resolves through it to the bytes.

    Before the folder yObjs moved, `mount_folder` refused here: the member's root yObj was in the member's
    private namespace, so `navigate.read_folder(feed.store, root)` could not read it — the precondition
    firing correctly on a tree that genuinely was unreachable."""
    member, member_own = _book(shared, channel_id=7, uuid="a" * 32, public=True)
    member.file("/reel/frame.html", b"<html>the stick</html>", key=KEY, signer=None, file_arikuri=False)
    member.file("/reel/notes.txt", b"shot on a tuesday", key=KEY, signer=None, file_arikuri=False)

    feed, feed_own = _book(shared, channel_id=9, uuid="f" * 32, public=False)
    feed.file("/index.txt", b"the feed", key=OTHER_KEY, signer=None, file_arikuri=False)

    feed.mount_folder("/members/alice", member.root_kuri)        # O(1): one entry, nothing copied

    leaf = feed.resolve("/members/alice/reel/frame.html")
    assert bytes(feed.store.get(leaf)) == b"<html>the stick</html>"
    # the mounted folder keeps its ORIGIN labels (a graft is not a re-hash) — resolution goes by name
    assert sorted(c.label for c in feed.list("/members/alice/reel")) == ["/reel/frame.html",
                                                                        "/reel/notes.txt"]

    # nothing of the member's was copied into the feed's namespace — the graft is by reference
    assert leaf not in feed_own.blobs
    assert leaf in shared.blobs
    # ...and the member's own namespace holds nothing at all: a public book writes its whole tree shared
    assert member_own.blobs == {}


# ---- what a public book writes, and where ------------------------------------------------------------

def test_a_public_books_FOLDER_yObjs_are_in_the_shared_namespace(shared):
    """The gap this closes, asserted at the folder level rather than through the mount."""
    book, own = _book(shared, channel_id=7, uuid="a" * 32, public=True)
    book.file("/reel/frame.html", b"<html>the stick</html>", key=KEY, signer=None, file_arikuri=False)

    folders = book.folder_kuris
    assert set(folders) == {"/", "/reel"}
    for kuri in folders.values():
        assert kuri in shared.blobs
        assert kuri not in own.blobs


def test_the_ROOT_KURI_is_the_SAME_whichever_namespace_the_folders_went_to(shared):
    """A kuri is the content address of the bytes, and where a blob is stored is not part of the bytes. So
    publishing a book does not fork its identity: the same leaves produce the same root, and a root anchored
    on-chain means the same tree either way."""
    pub, _ = _book(shared, channel_id=7, uuid="a" * 32, public=True)
    pub.file("/reel/frame.html", b"the stick", key=KEY, signer=None, file_arikuri=False)

    priv_store = ContentStore(MemBackend(), shared=shared)
    same = cascade([Leaf(path=p, kuri=k, ytype="/ytypes/document/", size=len(b"the stick"))
                    for p, k in pub.leaf_map().items()], priv_store)

    assert same.root_kuri == pub.root_kuri


def test_a_public_book_STAGES_ITS_MOUNT_RECORD_and_its_SHORTCUT_yObjs_shared_too(shared):
    """Every structural yObj, not just the folders. The mount record is a LEAF of the book (`MOUNTS_PATH`),
    and `graft_shortcuts` writes leaf yObjs directly — either left per-book would be one unreadable node in
    an otherwise reachable tree, which is worse than failing outright because nothing reports it."""
    origin, _ = _book(shared, channel_id=1, uuid="0" * 32, public=True)
    origin.file("/x.txt", b"x", key=KEY, signer=None, file_arikuri=False)

    book, own = _book(shared, channel_id=7, uuid="a" * 32, public=True)
    book.graft_shortcuts([("/cards/one.yobj", {"ytype": "/ytypes/document/", "title": "one"}, 3)])
    book.mount_folder("/grafted", origin.root_kuri)

    assert own.blobs == {}                                       # nothing at all landed per-book
    for path in ("/cards/one.yobj", TreeBook.MOUNTS_PATH):
        assert book.resolve(path) in shared.blobs

    reopened, _ = _book(shared, channel_id=7, uuid="a" * 32, public=True)
    reopened.load(book.root_kuri)                                # the mount record reads back
    assert set(reopened.mounts) == {"/grafted"}


def test_a_public_book_reads_its_own_leaf_back_WITHOUT_a_usable_key(shared):
    """`Archiver.retrieve` unseals, and a public book's bytes were never sealed. Handing plaintext to
    `unseal` fails with a `DecryptionError` naming the channel context — an error about a key or channel
    mismatch, raised for a book that has no key at all. `retrieve` takes the raw path instead, and the key
    it is handed is simply unused: a public book works because the key is UNNEEDED, never because a lookup
    was made lenient."""
    book, _ = _book(shared, channel_id=7, uuid="a" * 32, public=True)
    book.file("/reel/frame.html", b"<html>the stick</html>", key=KEY, signer=None, file_arikuri=False)

    assert book.retrieve("/reel/frame.html", key=OTHER_KEY) == b"<html>the stick</html>"
    assert book.read_subtree("/reel", key=OTHER_KEY) == [("/reel/frame.html", b"<html>the stick</html>")]


def test_a_call_site_that_says_public_False_on_a_PUBLIC_BOOK_still_publishes(shared):
    """The book-level setting is applied by OR, never as a default. A caller that simply forgets — or one
    written later that did not know the book had a setting — must not be able to drop a sealed, per-book
    blob into a tree the world is reading, because that leaf is then the one node in an otherwise reachable
    publication that nobody outside the book can open."""
    book, own = _book(shared, channel_id=7, uuid="a" * 32, public=True)
    kuri = book.file("/a.txt", b"forgot the flag", key=KEY, signer=None, file_arikuri=False,
                     public=False, shared=False)
    kuris = book.file_many([{"path": "/b.txt", "data": b"forgot it again", "public": False}], key=KEY)

    assert own.blobs == {}
    assert shared.blobs[kuri] == b"forgot the flag"
    assert shared.blobs[kuris[0]] == b"forgot it again"


def test_a_public_books_INGESTED_leaf_publishes_its_bytes_AND_its_leaf_yObj(shared):
    """`ingest` files a `document` yObj whose `source.ypath` names the sealed bytes — two writes, and both
    have to move. A published leaf yObj pointing at bytes in a private namespace resolves and 404s."""
    book, own = _book(shared, channel_id=7, uuid="a" * 32, public=True)
    content_kuri = book.ingest("/docs/note.txt", b"a note", key=KEY, signer=None,
                               mime_type="text/plain", file_arikuri=False)

    assert own.blobs == {}
    assert shared.blobs[content_kuri] == b"a note"               # plaintext, in the shared namespace
    assert book.resolve("/docs/note.txt") in shared.blobs        # ...and so is the leaf yObj
    assert book.retrieve("/docs/note.txt", key=OTHER_KEY) == b"a note"


# ---- the private book, byte-for-byte unchanged -------------------------------------------------------

def test_the_DEFAULT_book_seals_and_writes_PER_BOOK_folder_yObjs_included(shared):
    """The half a refactor drops. A `TreeBook` with no `shared=` is the overwhelmingly common case and must
    be untouched: leaves sealed, folder yObjs in the book's own namespace, NOTHING in the deployment-wide
    one. This fails the moment a public default leaks into the private path."""
    book, own = _book(shared, channel_id=7, uuid="a" * 32, public=False)
    leaf = book.file("/notes/private.txt", b"a private draft", key=KEY, signer=None, file_arikuri=False)

    assert shared.blobs == {}                                    # nothing published, at all
    assert set(own.blobs) == set(book.folder_kuris.values()) | {leaf}
    assert own.blobs[leaf] != b"a private draft"                 # sealed
    assert book.retrieve("/notes/private.txt", key=KEY) == b"a private draft"
    with pytest.raises(DecryptionError):                         # ...and still only with the right key
        book.retrieve("/notes/private.txt", key=OTHER_KEY)


def test_a_default_books_INGEST_and_GRAFT_and_MOUNT_RECORD_stay_per_book(shared):
    """The same guarantee across every write path that puts a structural yObj straight to the store, since
    each was routed through one helper and a helper is exactly where a default leaks."""
    book, own = _book(shared, channel_id=1, uuid="a" * 32, public=False)
    book.ingest("/docs/note.txt", b"a note", key=KEY, signer=None, mime_type="text/plain",
                file_arikuri=False)
    book.graft_shortcuts([("/cards/one.yobj", {"ytype": "/ytypes/document/", "title": "one"}, 3)])
    book.mount_folder("/grafted", book.folder_kuris["/docs"])    # its own subtree — readable per-book

    assert shared.blobs == {}
    for path in ("/docs/note.txt", "/cards/one.yobj", TreeBook.MOUNTS_PATH):
        assert book.resolve(path) in own.blobs


def test_file_many_still_refuses_shared_WITHOUT_public_on_a_private_book(shared):
    """The per-call invariant is unchanged where it still applies: on a private book `shared` without
    `public` publishes nothing and only widens what is reachable, so it is still refused."""
    book, _ = _book(shared, channel_id=7, uuid="a" * 32, public=False)
    with pytest.raises(ValueError, match="requires public=True"):
        book.file_many([{"path": "/y", "data": b"data", "shared": True}], key=KEY)


# ---- the cascade's own flag ---------------------------------------------------------------------------

def test_cascade_DEFAULTS_to_the_books_own_namespace(shared):
    """Every existing caller passes nothing, and must keep getting exactly what it got."""
    own = MemBackend()
    store = ContentStore(own, shared=shared)
    leaf = store.put(b"bytes")

    result = cascade([Leaf(path="/a/b.txt", kuri=leaf, size=5)], store)

    assert shared.blobs == {}
    assert set(result.folder_kuris.values()) <= set(own.blobs)


def test_cascade_shared_True_writes_the_folder_yObjs_to_the_shared_namespace(shared):
    own = MemBackend()
    store = ContentStore(own, shared=shared)
    leaf = store.put(b"bytes", shared=True)

    result = cascade([Leaf(path="/a/b.txt", kuri=leaf, size=5)], store, shared=True)

    assert own.blobs == {}
    for kuri in result.folder_kuris.values():
        assert kuri in shared.blobs


def test_cascade_delta_carries_the_same_flag(shared):
    """The O(commit) twin. A public book whose deltas wrote per-book would republish a tree whose touched
    folders are the unreadable ones — the same failure, arriving one commit later."""
    from content.cascade import cascade_delta

    own = MemBackend()
    store = ContentStore(own, shared=shared)
    first = store.put(b"one", shared=True)
    base = cascade([Leaf(path="/a/b.txt", kuri=first, size=3)], store, shared=True)
    own.blobs.clear()                                            # only the DELTA's writes from here on

    second = store.put(b"two", shared=True)
    result = cascade_delta(base.root_kuri, store, changed=[Leaf(path="/a/c.txt", kuri=second, size=3)],
                           shared=True)

    assert own.blobs == {}
    assert result.root_kuri != base.root_kuri
    for kuri in result.folder_kuris.values():
        assert kuri in shared.blobs


def test_a_public_book_with_NO_shared_namespace_REFUSES_rather_than_writing_per_book(shared):
    """The remote-actant store has no shared namespace. A public book on one must fail at the write, not
    quietly produce a private tree that every reader believes is published."""
    from content.store import ContentError

    store = ContentStore(MemBackend())                           # no shared=
    book = TreeBook(Archiver(store, FakeMnembook()), channel_id=7, book_uuid="a" * 32, shared=True)
    with pytest.raises(ContentError, match="no shared namespace"):
        book.file("/a.txt", b"bytes", key=KEY, signer=None, file_arikuri=False)
    with pytest.raises(NotInTree):                               # ...and nothing was recorded as a root
        book.resolve("/a.txt")


# ---- the optimization that decided about the wrong namespace -----------------------------------------

def test_a_book_PUBLISHED_AFTER_it_had_folders_re_puts_the_UNTOUCHED_ones_shared(shared):
    """`prev` skips the `put` for a folder whose yObj still hashes the same, because its bytes are already
    store-resident. That reasoning holds only while "the store" means ONE place.

    A book re-opened as PUBLIC carries folder kuris from when it was private — they live in its OWN
    namespace. A later write touches one branch and leaves the rest UNCHANGED, so `prev` skips exactly
    those, deciding "already stored" about the wrong namespace. The untouched folders stay where no other
    reader can see them: the tree resolves for its own book, resolves for a mount at the ROOT, and 404s one
    level down for everyone else. Every kuri involved is valid, which is why inspection does not catch it.

    THE UNTOUCHED BRANCH IS THE WHOLE TEST. A version of this that rewrote every folder passed with the fix
    reverted, because changed folders were never candidates for the skip in the first place."""
    private, own = _book(shared, channel_id=7, uuid="c" * 32, public=False)
    private.file("/timeline/2026/post.txt", b"written while private", key=KEY, signer=None,
                 file_arikuri=False)
    private.file("/profile/bio.txt", b"a bio", key=KEY, signer=None, file_arikuri=False)
    assert own.blobs, "the private book wrote to its own namespace"

    # what `load()` hands a book re-opened after publication: the same leaves, the same folder kuris
    published, pub_own = _book(shared, channel_id=7, uuid="c" * 32, public=True)
    published._leaves = dict(private._leaves)
    published._folder_kuris = dict(private._folder_kuris)

    # touch ONE branch; `/timeline/2026/` is untouched and hashes the same, so `prev` would skip it
    published.file("/profile/bio.txt", b"a longer bio", key=KEY, signer=None, file_arikuri=False)

    untouched = published._folder_kuris["/timeline/2026"]
    assert untouched in shared.blobs, (
        "the UNTOUCHED folder was skipped and left in the per-book namespace — a mount of this book's "
        "root resolves, and every read below /timeline/2026 404s for anyone but this book")
    for path, kuri in published._folder_kuris.items():
        assert kuri in shared.blobs, f"folder {path} is not readable from the shared namespace"


def test_retrieve_leaf_reads_a_PUBLIC_books_leaf_RAW(shared):
    """A public book's bytes were never sealed: `retrieve_leaf` must fetch them raw exactly as `retrieve`
    does, or a reader going by kuri gets a DecryptionError for a book that has no key at all."""
    member, _ = _book(shared, channel_id=7, uuid="a" * 32, public=True)
    member.file("/reel/notes.txt", b"shot on a tuesday", key=KEY, signer=None, file_arikuri=False)
    leaf = member.resolve("/reel/notes.txt")
    reader = TreeBook(Archiver(ContentStore(MemBackend(), shared=shared), FakeMnembook()),
                      channel_id=7, book_uuid="a" * 32, shared=True)
    assert reader.retrieve_leaf(leaf, key=KEY) == b"shot on a tuesday" == member.retrieve("/reel/notes.txt", key=KEY)
