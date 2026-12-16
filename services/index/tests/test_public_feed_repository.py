"""The public feed on the Repository — run against all three impls, because the Protocol having three
impls is what keeps the store swappable, and a feed only one of them can serve is not a feed.

The feed is a FACET of the path projection, not a projection of its own: a public post is a projected path
carrying feed facts. So every test here projects the path first, and the ones about that coupling — no
listing without a path row, a path rewrite clearing the stamp — are the load-bearing ones.
"""
from __future__ import annotations

import pytest

from index.repository import (MAX_FEED_LIMIT, InMemoryRepository, Repository, SqliteRepository,
                              feed_cursor)

A, B = "bk-alice", "bk-bob"


@pytest.fixture(params=["mem", "sqlite", "datastore"])
def repo(request, tmp_path):
    if request.param == "mem":
        return InMemoryRepository()
    if request.param == "datastore":
        from index.datastore_repository import DatastoreRepository, InMemoryDatastore
        return DatastoreRepository(InMemoryDatastore())
    return SqliteRepository(str(tmp_path / "index.db"))


ROOT = "blake3://" + "cd" * 32
KURI = "blake3://" + "ab" * 32


def _project(repo, book, *paths):
    """Put the path rows the feed stamps hang off — what a refresh does before the derivation runs."""
    repo.refresh_paths(book, root_kuri=ROOT, upserts={p: KURI for p in paths}, removals=[])


def _put(repo, book, path, posted_at, *, project=True):
    if project:
        _project(repo, book, path)
    repo.put_public_post(book_uuid=book, path=path, kuri=KURI, posted_at=posted_at)


def _seed(repo):
    _put(repo, A, "/p/a1.yobj", "2026-01-01T00:00:00Z")
    _put(repo, B, "/p/b1.yobj", "2026-02-01T00:00:00Z")
    _put(repo, A, "/p/a2.yobj", "2026-03-01T00:00:00Z")


def _paths(rows):
    return [r["path"] for r in rows]


def test_the_feed_spans_books(repo):
    """The whole point. Every other read on this Repository is scoped to one book, and on Datastore that
    used to be structural (an ancestor query cannot leave its group). This one omits the scope."""
    _seed(repo)
    rows, _ = repo.public_feed()
    assert {r["book_uuid"] for r in rows} == {A, B}


def test_the_feed_is_newest_posted_at_first(repo):
    _seed(repo)
    rows, _ = repo.public_feed()
    assert _paths(rows) == ["/p/a2.yobj", "/p/b1.yobj", "/p/a1.yobj"]
    assert [r["posted_at"] for r in rows] == sorted((r["posted_at"] for r in rows), reverse=True)


def test_insertion_order_does_not_decide_the_order(repo):
    """A feed that served rows in the order they were projected would pass the test above by accident.
    Insert newest FIRST and oldest LAST; the answer must not move."""
    _put(repo, A, "/p/new.yobj", "2026-09-09T00:00:00Z")
    _put(repo, B, "/p/old.yobj", "2020-01-01T00:00:00Z")
    assert _paths(repo.public_feed()[0]) == ["/p/new.yobj", "/p/old.yobj"]


def test_the_page_is_bounded_and_the_cursor_walks_the_rest(repo):
    _seed(repo)
    first, cursor = repo.public_feed(limit=2)
    assert _paths(first) == ["/p/a2.yobj", "/p/b1.yobj"]
    assert cursor == first[-1]["cursor"]
    second, done = repo.public_feed(limit=2, after=cursor)
    assert _paths(second) == ["/p/a1.yobj"]
    assert done is None


def test_the_cursor_separates_rows_asserting_the_same_instant(repo):
    """Two members posting in the same second share a `posted_at`. A keyset on `posted_at` alone would
    drop or repeat one of them at the page boundary; paging one at a time must yield each exactly once."""
    same = "2026-04-04T04:04:04Z"
    _put(repo, A, "/p/a.yobj", same)
    _put(repo, B, "/p/b.yobj", same)
    _put(repo, A, "/p/c.yobj", same)
    seen, cursor = [], None
    for _ in range(3):
        page, cursor = repo.public_feed(limit=1, after=cursor)
        seen += [(r["book_uuid"], r["path"]) for r in page]
    assert sorted(seen) == [(A, "/p/a.yobj"), (A, "/p/c.yobj"), (B, "/p/b.yobj")]
    assert cursor is None


def test_the_limit_is_capped(repo):
    """A caller asking for more than the ceiling gets the ceiling. This needs MORE rows than the cap to
    mean anything: seeded with fewer, the assertion passes with no cap at all — which is exactly what the
    first version of this test did."""
    over = MAX_FEED_LIMIT + 5
    _project(repo, A, *(f"/p/{i:05d}.yobj" for i in range(over)))
    for i in range(over):
        repo.put_public_post(book_uuid=A, path=f"/p/{i:05d}.yobj", kuri=KURI,
                             posted_at=f"2026-01-01T00:00:{i % 60:02d}Z")
    rows, cursor = repo.public_feed(limit=MAX_FEED_LIMIT * 10)
    assert len(rows) == MAX_FEED_LIMIT         # the ceiling, NOT the 505 rows that exist
    assert cursor is not None                  # …and it says there is more, so nothing is lost
    assert len(repo.public_feed(limit=MAX_FEED_LIMIT + 1)[0]) == MAX_FEED_LIMIT
    assert len(repo.public_feed(limit=7)[0]) == 7          # a limit under the cap is still honoured


def test_a_book_scope_narrows_the_same_page(repo):
    _seed(repo)
    assert _paths(repo.public_feed(book_uuid=A)[0]) == ["/p/a2.yobj", "/p/a1.yobj"]
    assert _paths(repo.public_feed(book_uuid=B)[0]) == ["/p/b1.yobj"]
    assert repo.public_feed(book_uuid="nobody") == ([], None)


def test_an_upsert_replaces_the_row_rather_than_duplicating_it(repo):
    """The row identity is derived from `(book_uuid, path)`, so re-projecting the same post — which every
    wholesale rebuild does — updates in place. Without that a rebuild grows the feed each time."""
    _put(repo, A, "/p/a.yobj", "2026-01-01T00:00:00Z")
    _put(repo, A, "/p/a.yobj", "2026-06-06T00:00:00Z")
    rows, _ = repo.public_feed()
    assert len(rows) == 1 and rows[0]["posted_at"] == "2026-06-06T00:00:00Z"


def test_remove_public_post_drops_exactly_one_row(repo):
    _seed(repo)
    repo.remove_public_post(A, "/p/a1.yobj")
    assert _paths(repo.public_feed()[0]) == ["/p/a2.yobj", "/p/b1.yobj"]
    repo.remove_public_post(A, "/p/never-there.yobj")            # a no-op, not an error
    assert len(repo.public_feed()[0]) == 2


def test_remove_book_takes_its_listings_with_it(repo):
    """A book de-projected from the path store must stop being listed — a surviving feed row would point
    at a kuri the index no longer resolves."""
    _seed(repo)
    repo.remove_book(A)
    assert _paths(repo.public_feed()[0]) == ["/p/b1.yobj"]


def test_paths_are_normalized_the_way_every_other_surface_normalizes_them(repo):
    _project(repo, A, "/p/a.yobj")
    repo.put_public_post(book_uuid=A, path="p/a.yobj", kuri=KURI, posted_at="2026-01-01T00:00:00Z")
    assert _paths(repo.public_feed()[0]) == ["/p/a.yobj"]
    repo.remove_public_post(A, "/p/a.yobj/")
    assert repo.public_feed() == ([], None)


def test_the_row_carries_what_a_reader_needs_to_fetch_the_post(repo):
    repo.refresh_paths(A, root_kuri=ROOT, upserts={"/p/a.yobj": "blake3://beef"}, removals=[])
    repo.put_public_post(book_uuid=A, path="/p/a.yobj", kuri="blake3://beef",
                         posted_at="2026-01-01T00:00:00Z")
    row = repo.public_feed()[0][0]
    assert row["book_uuid"] == A and row["path"] == "/p/a.yobj" and row["kuri"] == "blake3://beef"


# ---- the feed is a FACET of the path projection --------------------------------------------------

def test_there_is_no_listing_without_the_path_it_lists(repo):
    """A stamp for a path the projection does not hold is a no-op, not an orphan row. A feed entry whose
    path the index cannot resolve is a link to nothing."""
    _put(repo, A, "/p/ghost.yobj", "2026-01-01T00:00:00Z", project=False)
    assert repo.public_feed() == ([], None)


def test_re_projecting_a_path_clears_its_feed_stamp(repo):
    """A path write REPLACES the row. A re-filed leaf is not public until the anchored bytes are read
    again and prove it, so the stale stamp must not ride along on new bytes — the same rule
    `refresh_paths` already applies to a stale `ytype`."""
    _put(repo, A, "/p/a.yobj", "2026-01-01T00:00:00Z")
    assert len(repo.public_feed()[0]) == 1
    repo.refresh_paths(A, root_kuri=ROOT, upserts={"/p/a.yobj": "blake3://newbytes"}, removals=[])
    assert repo.public_feed() == ([], None)


def test_put_book_clears_every_feed_stamp_in_the_book(repo):
    """The wholesale twin: `put_book` replaces a book's projection, so it replaces its listings too."""
    _put(repo, A, "/p/a.yobj", "2026-01-01T00:00:00Z")
    repo.put_book(A, root_kuri=ROOT, paths={"/p/a.yobj": KURI})
    assert repo.public_feed() == ([], None)


def test_removing_the_path_removes_the_listing(repo):
    _put(repo, A, "/p/a.yobj", "2026-01-01T00:00:00Z")
    _put(repo, A, "/p/b.yobj", "2026-02-01T00:00:00Z")
    repo.refresh_paths(A, root_kuri=ROOT, upserts={}, removals=["/p/b.yobj"])
    assert _paths(repo.public_feed()[0]) == ["/p/a.yobj"]


def test_the_stamp_does_not_disturb_the_path_row(repo):
    """Stamping a path public must not cost it its kuri, its folderhood, or its ytype — the feed facet
    rides ON the row, it does not replace it."""
    repo.refresh_paths(A, root_kuri=ROOT, upserts={"/p/a.yobj": KURI, "/p/a.yobj/x": "k2"}, removals=[],
                       ytypes={"/p/a.yobj": "/ytypes/timeline_post/"}, sizes={"/p/a.yobj": 42})
    repo.put_public_post(book_uuid=A, path="/p/a.yobj", kuri=KURI, posted_at="2026-01-01T00:00:00Z")
    assert repo.kuri_for(A, "/p/a.yobj") == KURI
    entry = repo.children(A, "/p")[0][0]
    assert (entry["ytype"], entry["size"], entry["is_folder"]) == ("/ytypes/timeline_post/", 42, True)


def test_a_public_post_is_still_an_ordinary_path_to_every_other_read(repo):
    _put(repo, A, "/p/a.yobj", "2026-01-01T00:00:00Z")
    assert repo.paths(A) == ["/p/a.yobj"]
    assert [e["path"] for e in repo.children(A, "/p")[0]] == ["/p/a.yobj"]


def test_the_feed_survives_a_restart_sqlite(tmp_path):
    db = str(tmp_path / "feed.db")
    _put(SqliteRepository(db), A, "/p/a.yobj", "2026-01-01T00:00:00Z")
    assert _paths(SqliteRepository(db).public_feed()[0]) == ["/p/a.yobj"]


def test_every_impl_still_satisfies_the_protocol(repo):
    assert isinstance(repo, Repository)


# ---- the Datastore shape: an ancestor is a key PREFIX, and the index budget ------------------------

def test_a_query_without_an_ancestor_spans_every_book():
    """The fact the whole design rests on. Path entities live under their book's ancestor key, and an
    ancestor-scoped query cannot leave that group — but a query that supplies NO ancestor matches every
    prefix and sees them all. Nothing had to be re-keyed for the feed to span books."""
    from index.datastore_repository import _BOOK_KIND, _PATH_KIND, DatastoreRepository, InMemoryDatastore

    client = InMemoryDatastore()
    repo = DatastoreRepository(client)
    repo.put_book(A, root_kuri=ROOT, paths={"/a.yobj": KURI})
    repo.put_book(B, root_kuri=ROOT, paths={"/a.yobj": KURI})
    # scoped to one book's group: one row. Unscoped: every book's rows, ancestored or not.
    assert len(client.query(_PATH_KIND, equals={}, ancestor=(_BOOK_KIND, A))) == 1
    assert {r["book_uuid"] for r in client.query(_PATH_KIND, equals={}, ancestor=None)} == {A, B}


def test_the_path_row_carries_its_own_book():
    """It deliberately did not, because the ancestor key carried it. An unscoped query declines to
    constrain that prefix, so without this column its rows could not say which book they came from — the
    single missing fact behind the whole feed."""
    from index.datastore_repository import _BOOK_KIND, _PATH_KIND, DatastoreRepository, InMemoryDatastore

    client = InMemoryDatastore()
    DatastoreRepository(client).put_book(A, root_kuri=ROOT, paths={"/a.yobj": KURI})
    assert client.fetch(_PATH_KIND, "/a.yobj", ancestor=(_BOOK_KIND, A))["book_uuid"] == A


def test_the_ancestor_still_keys_the_path_entities():
    """Nothing was re-keyed: the entity name is still the bare path, and the ancestor is what makes
    `/a.yobj` a different entity in each book. A key lookup without the ancestor finds nothing."""
    from index.datastore_repository import _BOOK_KIND, _PATH_KIND, DatastoreRepository, InMemoryDatastore

    client = InMemoryDatastore()
    repo = DatastoreRepository(client)
    repo.put_book(A, root_kuri=ROOT, paths={"/a.yobj": "blake3://alice"})
    repo.put_book(B, root_kuri=ROOT, paths={"/a.yobj": "blake3://bob"})
    assert repo.kuri_for(A, "/a.yobj") == "blake3://alice"
    assert repo.kuri_for(B, "/a.yobj") == "blake3://bob"
    assert client.fetch(_PATH_KIND, "/a.yobj", ancestor=None) is None
    assert client.fetch(_PATH_KIND, "/a.yobj", ancestor=(_BOOK_KIND, B))["kuri"] == "blake3://bob"


def test_one_books_rebuild_does_not_touch_another_books_paths():
    """`put_book` clears the book's paths through an ancestor-scoped delete. It stays ancestor-scoped."""
    from index.datastore_repository import DatastoreRepository, InMemoryDatastore

    repo = DatastoreRepository(InMemoryDatastore())
    repo.put_book(A, root_kuri=ROOT, paths={"/a.yobj": KURI, "/old.yobj": KURI})
    repo.put_book(B, root_kuri=ROOT, paths={"/b.yobj": KURI})
    repo.put_book(A, root_kuri=ROOT, paths={"/a.yobj": KURI})       # A's rebuild
    assert repo.paths(A) == ["/a.yobj"]
    assert repo.paths(B) == ["/b.yobj"]                             # untouched


def test_the_indexed_properties_are_exactly_the_ones_the_queries_need():
    """Datastore indexes every property unless told otherwise, and `ArchivistPath` has a row for every
    path of every book. The fake honours `exclude_from_indexes` the way Datastore does (an unindexed
    property is invisible to a query), so both halves are observable: every shipped query answers, and a
    query on an excluded property finds nothing — which is what the deployed index would do."""
    from index.datastore_repository import _PATH_KIND, DatastoreRepository, InMemoryDatastore

    client = InMemoryDatastore()
    repo = DatastoreRepository(client)
    repo.put_book(A, root_kuri=ROOT, paths={"/p/a.yobj": KURI, "/p": KURI},
                  ytypes={"/p/a.yobj": "/ytypes/timeline_post/"}, sizes={"/p/a.yobj": 42})
    repo.put_public_post(book_uuid=A, path="/p/a.yobj", kuri=KURI, posted_at="2026-01-01T00:00:00Z")

    assert [e["path"] for e in repo.children(A, "/p")[0]] == ["/p/a.yobj"]         # parent + path
    assert [e["path"] for e in repo.entries_by_ytype(A, "/ytypes/timeline_post/")[0]] == ["/p/a.yobj"]
    assert _paths(repo.public_feed()[0]) == ["/p/a.yobj"]                          # visibility + cursor
    assert _paths(repo.public_feed(book_uuid=A)[0]) == ["/p/a.yobj"]               # + book_uuid
    for unindexed in ("kuri", "size", "posted_at"):
        assert client.query(_PATH_KIND, equals={unindexed: "anything"}) == []
        assert client.query_page(_PATH_KIND, equals={}, limit=10, order=unindexed) == ([], False)
    # `is_folder` WAS excluded and is indexed since IX2 (`recent` pages leaves only): the query sees it
    assert [e["path"] for e in client.query(_PATH_KIND, equals={"is_folder": False})] == ["/p/a.yobj"]
    # …and unindexed is not unstored — the payload still comes back on every read
    assert repo.kuri_for(A, "/p/a.yobj") == KURI
    entry = repo.children(A, "/p")[0][0]
    assert (entry["size"], entry["is_folder"]) == (42, False)
    assert repo.public_feed()[0][0]["posted_at"] == "2026-01-01T00:00:00Z"


def test_an_absent_fact_is_an_absent_property_not_a_stored_null():
    """A null is an index entry too. Most rows carry no ytype and are not public posts, so those
    properties must be ABSENT from the entity rather than present-and-None."""
    from index.datastore_repository import _BOOK_KIND, _PATH_KIND, DatastoreRepository, InMemoryDatastore

    client = InMemoryDatastore()
    DatastoreRepository(client).put_book(A, root_kuri=ROOT, paths={"/plain.txt": KURI})
    entity = client.fetch(_PATH_KIND, "/plain.txt", ancestor=(_BOOK_KIND, A))
    # `level1` is the one IX1b fact this row HAS (its first segment); an empty level2/3, an empty
    # ancestry and unknown commits are all absent, for the same reason
    assert set(entity) == {"book_uuid", "path", "kuri", "parent", "is_folder", "level1"}


class _FakeQuery:
    def __init__(self, n):
        self._n = n

    def add_filter(self, *a):
        pass

    def keys_only(self):
        # THE REAL CONTRACT: `google.cloud.datastore.Query.keys_only()` mutates in place and returns
        # None. This fake returned `self`, which is KINDER than production — and it CERTIFIED the
        # chained `.keys_only().fetch()` in `delete_where`, which crashed every ACL snapshot apply on
        # the mnembyte tenant (2026-08-31) and fail-closed the whole operator R3 lane. A double must
        # never be more forgiving than the thing it stands in for.
        return None

    def fetch(self, **kw):
        return [type("E", (), {"key": i})() for i in range(self._n)]


class _FakeDatastore:
    """The slice of `google.cloud.datastore.Client` that `GoogleDatastoreClient.delete_where` touches."""

    def __init__(self, n):
        self._n = n
        self.batches: list[int] = []

    def query(self, **kw):
        return _FakeQuery(self._n)

    def delete_multi(self, keys):
        self.batches.append(len(keys))


def test_a_large_books_path_delete_is_chunked():
    """`put_book` clears a book's paths in one `delete_where`, and Datastore caps a commit at 500
    entities — an unchunked delete of a 100k-path book is a hard failure, not slowness."""
    from index.datastore_repository import _DELETE_CHUNK, GoogleDatastoreClient

    client = GoogleDatastoreClient.__new__(GoogleDatastoreClient)   # skip the lazy google import
    client._ds = _FakeDatastore(1200)
    client.delete_where("AnyKind", equals={})
    assert max(client._ds.batches) <= _DELETE_CHUNK          # never over the per-commit cap
    assert len(client._ds.batches) > 1                       # …so a big delete really is several commits
    assert sum(client._ds.batches) == 1200                   # and every key is still deleted


def test_the_deployed_composites_match_the_queries_this_code_makes():
    """ANCESTOR and DIRECTION are both part of a Datastore index: an `ancestor: yes` index does not serve
    an ancestor-less query, and an `asc` index does not serve a `desc` sort. Both fail at runtime, where
    nothing in this process can see them. Pin the declarations against the queries actually issued — and
    pin that the three pre-existing ancestor indexes were NOT redefined."""
    import os

    import yaml

    from index.datastore_repository import _PATH_KIND

    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "deploy", "index.yaml")
    with open(path) as fh:
        declared = yaml.safe_load(fh)["indexes"]
    assert {i["kind"] for i in declared} == {_PATH_KIND}
    shapes = {(bool(i.get("ancestor")),
               tuple((p["name"], p.get("direction", "asc")) for p in i["properties"]))
              for i in declared}
    assert shapes == {
        (True, (("parent", "asc"), ("path", "asc"))),                   # children() — unchanged
        (True, (("ytype", "asc"), ("path", "asc"))),                    # entries_by_ytype(asc) — unchanged
        (True, (("ytype", "asc"), ("path", "desc"))),                   # entries_by_ytype(desc) — unchanged
        (False, (("visibility", "asc"), ("feed_cursor", "desc"))),      # the CROSS-BOOK feed
        (False, (("book_uuid", "asc"), ("visibility", "asc"), ("feed_cursor", "desc"))),  # one book's
        # IX2 recent(): leaves under a prefix of 1–3 levels, ± a type, newest changed first
        *{(True, (("is_folder", "asc"), *(("level%d" % i, "asc") for i in range(1, d + 1)),
                  *((("ytypes", "asc"),) if typed else ()), ("changed_at", "desc"), ("path", "asc")))
          for d in (1, 2, 3) for typed in (False, True)},
    }


def test_the_sort_key_leads_with_posted_at(repo):
    """`feed_cursor` is the sort key AND the client-visible cursor; ordering by it IS ordering by
    `posted_at`, so its leading component must be exactly that."""
    assert feed_cursor("2026-01-01T00:00:00Z", A, "/p/a.yobj").startswith("2026-01-01T00:00:00Z")
    assert (feed_cursor("2026-01-01T00:00:00Z", "zzz", "/z")
            < feed_cursor("2026-01-02T00:00:00Z", "aaa", "/a"))


def test_a_cursor_over_the_indexed_value_ceiling_is_not_stamped(repo):
    """Datastore refuses an indexed value over 1500 bytes, and `feed_cursor` is indexed. `posted_at` is
    bounded by validation upstream and a book uuid by its shape, but a PATH is neither — one long enough
    to be a legal key name can still push the cursor over. All three impls must agree the row is simply
    not listed, or the store stops being swappable at exactly the input that breaks one of them."""
    long_path = "/p/" + "d/" * 800 + "a.yobj"       # ~1.6 kB: a legal key name, an illegal index value
    _project(repo, A, long_path, "/p/short.yobj")
    repo.put_public_post(book_uuid=A, path=long_path, kuri=KURI, posted_at="2026-06-01T00:00:00Z")
    repo.put_public_post(book_uuid=A, path="/p/short.yobj", kuri=KURI, posted_at="2026-01-01T00:00:00Z")
    assert _paths(repo.public_feed()[0]) == ["/p/short.yobj"]        # the long one is not listed
    assert repo.kuri_for(A, long_path) == KURI                       # …but is still resolvable by path


def test_every_stamped_cursor_fits_the_indexed_value_ceiling(repo):
    from index.repository import MAX_FEED_CURSOR_BYTES

    _project(repo, A, "/p/a.yobj")
    repo.put_public_post(book_uuid=A, path="/p/a.yobj", kuri=KURI, posted_at="2026-01-01T00:00:00Z")
    for row in repo.public_feed()[0]:
        assert len(row["cursor"].encode("utf-8")) <= MAX_FEED_CURSOR_BYTES


def test_a_path_may_contain_the_separator_and_still_not_collide(repo):
    """The path is the key's REMAINDER, so it may contain anything. (This test was once named for the
    claim that a validated timestamp cannot contain the separator — which is false; see
    `test_the_sort_key_refuses_a_separator_it_cannot_disambiguate` for where uniqueness is really made.)"""
    _project(repo, A, "/p/a|b.yobj", "/p/c.yobj")
    repo.put_public_post(book_uuid=A, path="/p/a|b.yobj", kuri=KURI, posted_at="2026-01-01T00:00:00Z")
    repo.put_public_post(book_uuid=A, path="/p/c.yobj", kuri=KURI, posted_at="2026-01-01T00:00:00Z")
    rows = repo.public_feed()[0]
    assert len({r["cursor"] for r in rows}) == 2                     # two rows, two distinct keys
    seen, cursor = [], None
    for _ in range(2):
        page, cursor = repo.public_feed(limit=1, after=cursor)
        seen += _paths(page)
    assert sorted(seen) == ["/p/a|b.yobj", "/p/c.yobj"]              # …and paging yields each exactly once


def test_the_sort_key_refuses_a_separator_it_cannot_disambiguate():
    """`feed_cursor` owns its own uniqueness. It needs the first two separators unambiguous, so a `|` in
    `posted_at` or `book_uuid` yields no key — and the path, being the remainder, may contain any."""
    from index.repository import feed_cursor

    assert feed_cursor("2026-01-01|00:00:00", A, "/p/a.yobj") is None
    assert feed_cursor("2026-01-01T00:00:00Z", "bk|alice", "/p/a.yobj") is None
    assert feed_cursor("2026-01-01T00:00:00Z", A, "/p/a|b.yobj") is not None


def test_a_separator_bearing_timestamp_cannot_collide_two_rows(repo):
    """The concrete hazard the check closes. `datetime.fromisoformat` accepts ANY date/time separator, so
    a member CAN author a validated `posted_at` containing `|` — the invariant this key was once
    documented as borrowing from that validation never existed. Two rows must still never share a key."""
    _project(repo, A, "/p/x.yobj", "/p/00:00:00|" + A + "|/p/x.yobj")
    repo.put_public_post(book_uuid=A, path="/p/x.yobj", kuri=KURI, posted_at="2026-01-01|00:00:00")
    repo.put_public_post(book_uuid=A, path="/p/00:00:00|" + A + "|/p/x.yobj", kuri=KURI,
                         posted_at="2026-01-01")
    rows = repo.public_feed()[0]
    assert len({r["cursor"] for r in rows}) == len(rows)      # no two rows share a keyset value
    assert "/p/x.yobj" not in _paths(rows)                    # the separator-bearing one is not listed
