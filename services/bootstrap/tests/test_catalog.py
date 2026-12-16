"""F2: the catalog index — Tier 0 (chain) + Tier 1 (fetch+decrypt, cached by metadata-kuri,
refresh-on-change). A book whose metadata is offline still lists (Tier 0) without a name."""
from bootstrap.catalog import Catalog


def make(*, books, meta_kuris, metadata, on_load=None):
    """A catalog over fakes. `books`={channel: role}, `meta_kuris`={channel: kuri}, `metadata`={kuri: dict}."""
    book_uuid_of = lambda c: f"book-{c}"
    def load_metadata(book_uuid, kuri):
        if on_load:
            on_load(book_uuid, kuri)
        if kuri not in metadata:
            raise KeyError("offline")
        return metadata[kuri]
    return Catalog(list_books=lambda a: list(books.items()),
                   book_uuid_of=book_uuid_of,
                   metadata_kuri_of=lambda c: meta_kuris.get(c),
                   load_metadata=load_metadata)


def test_refresh_builds_tier0_and_loads_tier1():
    c = make(books={1: "actant", 2: "listener"}, meta_kuris={1: "k1", 2: "k2"},
             metadata={"k1": {"name": "Photos"}, "k2": {"name": "Taxes"}})
    rows = c.refresh("5Alice")
    assert {r.book_uuid for r in rows} == {"book-1", "book-2"}
    assert c.get("book-1").name == "Photos" and c.get("book-2").role == "listener"
    assert c.tier1_loads == 2


def test_unchanged_metadata_kuri_is_not_reloaded():
    c = make(books={1: "actant"}, meta_kuris={1: "k1"}, metadata={"k1": {"name": "Photos"}})
    c.refresh("5Alice")
    c.refresh("5Alice")                       # same kuri → Tier-1 cache hit, no re-fetch
    assert c.tier1_loads == 1
    assert c.get("book-1").name == "Photos"


def test_changed_metadata_kuri_reloads_and_updates():
    meta_kuris = {1: "k1"}
    metadata = {"k1": {"name": "Photos"}, "k2": {"name": "Photos (renamed)"}}
    c = make(books={1: "actant"}, meta_kuris=meta_kuris, metadata=metadata)
    c.refresh("5Alice")
    meta_kuris[1] = "k2"                       # the book's descriptive metadata changed → new kuri
    c.refresh("5Alice")
    assert c.tier1_loads == 2 and c.get("book-1").name == "Photos (renamed)"


def test_book_without_metadata_shows_the_uuid():
    c = make(books={1: "actant"}, meta_kuris={1: None}, metadata={})
    c.refresh("5Alice")
    e = c.get("book-1")
    assert e.metadata is None and e.name == "book-1" and not e.metadata_offline


def test_offline_metadata_still_lists_the_book_without_a_name():
    # the metadata kuri is set (indexed) but unfetchable (source offline) → listed, no name, flagged
    c = make(books={1: "listener"}, meta_kuris={1: "k-cold"}, metadata={})  # k-cold not loadable
    c.refresh("5Alice")
    e = c.get("book-1")
    assert e.metadata_offline and e.metadata is None and e.name == "book-1"


def test_removed_book_is_pruned_on_refresh():
    books = {1: "actant", 2: "listener"}
    c = make(books=books, meta_kuris={1: "k1", 2: "k2"},
             metadata={"k1": {"name": "A"}, "k2": {"name": "B"}})
    c.refresh("5Alice")
    del books[2]                               # the user is removed from book-2
    rows = c.refresh("5Alice")
    assert {r.book_uuid for r in rows} == {"book-1"} and c.get("book-2") is None
