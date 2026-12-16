"""IX2 — the RECENT query: a book's leaves under a prefix, newest changed first
(docs/oar-store-lane-and-timeline-plan.md, IX2; the feed layout of plan #770, `/archive/<type>/<actant>/`).

Every backend — memory, sqlite, and Datastore over its fake — answers the same pages from the same rule
(`index.repository`'s IX2 block). The fake models what decides the Datastore design: list-property
equality, an order property the entity lacks (absent from the index), `exclude_from_indexes`, and the
COMPOSITE-INDEX REQUIREMENT, read from the same deploy/index.yaml `gcloud datastore indexes create` reads.
"""
from __future__ import annotations

import os

import pytest

from index import datastore_indexes
from index.datastore_repository import (_PATH_KIND, _PATH_UNINDEXED, DatastoreRepository,
                                        InMemoryDatastore)
from index.repository import (MAX_RECENT_LIMIT, MEMORY_CURSOR_TAG, RECENT_FIELDS, SQLITE_CURSOR_TAG,
                              BadRecentQuery, InMemoryRepository, SqliteRepository, canonical_instant,
                              decode_recent_cursor, encode_recent_cursor, prefix_levels)

BOOK = "11111111-2222-3333-4444-555555555555"
OTHER = "99999999-2222-3333-4444-555555555555"
LIST = "/ytypes/list/"
BASE = "/ytypes/base/"
NOTE = "/.ytypes/note/"
JOURNAL = "/.ytypes/journal_entry/"
LINK = "/.ytypes/link/"
FILE = "/ytypes/file/"
RES = "/.ytypes/resource/"

T10 = "2026-09-28T10:00:00Z"     # the three-way tie
T11 = "2026-09-28T11:00:00Z"
T09 = "2026-09-27T09:00:00Z"
T26 = "2026-09-26T08:00:00Z"
TNEW = "2026-09-29T00:00:00Z"    # the folders' stamp: newer than every leaf, and never listed

# path -> (ytypes chain, changed_at or None)
LEAVES = {
    "/archive/journal/vig/2026-09/28/c.yobj": ([JOURNAL, NOTE, BASE], T10),
    "/archive/journal/vig/2026-09/28/a.yobj": ([JOURNAL, NOTE, BASE], T10),
    "/archive/journal/vig/2026-09/28/b.yobj": ([JOURNAL, NOTE, BASE], T10),
    "/archive/journal/vig/2026-09/28/nostamp.yobj": ([JOURNAL, NOTE, BASE], None),
    "/archive/journal/ana/2026-09/27/d.yobj": ([JOURNAL, NOTE, BASE], T09),
    "/archive/uploads/vig/2026-09/28/e.jpg": ([FILE], T11),
    "/archive/urls/ana/2026-09/26/f.yobj": ([LINK, BASE], T26),
    "/archive/resources/reading/ab/cd/g.yobj": ([RES, BASE], T26),
    "/archive/resources/technical/h.yobj": ([RES, BASE], T09),
    "/archive/resources/ab/cd/i.yobj": ([RES, BASE], T26),
    "/archive/resources/2026-09/j.yobj": ([RES, BASE], T26),
    "/actants/vig.yobj": ([BASE], TNEW),                          # outside the feed parent
}


def _k(path: str) -> str:
    import hashlib
    return "blake3://" + hashlib.sha256(path.encode()).hexdigest()


def _folders(paths) -> set:
    out = set()
    for p in paths:
        parts = p.strip("/").split("/")
        for i in range(1, len(parts)):
            out.add("/" + "/".join(parts[:i]))
    return out


def build(repo, book: str = BOOK) -> None:
    """Project the book, then state every row's facts the way the backfill does (`put_row_facts`) — the
    folders stamped NEWEST, so a query that let a folder through would show it first."""
    folders = _folders(LEAVES)
    paths = {**{p: _k(p) for p in LEAVES}, **{f: _k(f) for f in folders}}
    repo.put_book(book, root_kuri=_k("/"), paths=paths,
                  ytypes={**{p: c[0] for p, (c, _t) in LEAVES.items()}, **{f: LIST for f in folders}},
                  sizes={p: len(p) for p in LEAVES},
                  ancestry={p: c for p, (c, _t) in LEAVES.items()})
    facts = {p: {"kuri": _k(p), "ytypes": c, "changed_at": t, "changed_commit": "blake3://c-" + t,
                 "created_at": t, "created_commit": "blake3://c-" + t}
             for p, (c, t) in LEAVES.items() if t}
    facts.update({f: {"kuri": _k(f), "ytypes": [LIST], "changed_at": TNEW, "changed_commit": "blake3://cf",
                      "created_at": T26, "created_commit": "blake3://cf"} for f in folders})
    repo.put_row_facts(book, facts)


def _memory(_tmp):
    return InMemoryRepository()


def _sqlite(tmp):
    return SqliteRepository(str(tmp / "index.db"))


def _datastore(_tmp):
    return DatastoreRepository(InMemoryDatastore())


BACKENDS = [_memory, _sqlite, _datastore]


@pytest.fixture(params=BACKENDS, ids=["memory", "sqlite", "datastore"])
def repo(request, tmp_path):
    r = request.param(tmp_path)
    build(r)
    return r


def expected(prefix: str, *, ytype=None, before=None, since=None) -> list[str]:
    """The oracle: every stamped leaf under `prefix`, `(changed_at DESC, path ASC)`. `before`/`since` are
    the inclusive upper/lower bounds on `changed_at` — a leaf is kept when `since <= changed_at <= before`."""
    levels = prefix_levels(prefix)
    got = []
    for p, (chain, t) in LEAVES.items():
        segs = p.strip("/").split("/")
        if not t or any(segs[i] != levels[f] for i, f in enumerate(("level1", "level2", "level3"))
                        if f in levels):
            continue
        if (ytype and ytype not in chain) or (before and t > before) or (since and t < since):
            continue
        got.append((t, p))
    got.sort(key=lambda x: x[1])
    got.sort(key=lambda x: x[0], reverse=True)
    return [p for _t, p in got]


def _bounded(n: int = 100):
    """A pager's loop, BOUNDED: a cursor that never exhausts (a keyset that stops advancing) fails the
    test instead of hanging it."""
    yield from range(n)
    raise AssertionError(f"the pager did not exhaust in {n} pages")


def pages(repo, prefix, *, limit, ytype=None, before=None, since=None, book=BOOK) -> list[list[str]]:
    levels, out, cursor = prefix_levels(prefix), [], None
    for _ in range(100):
        rows, cursor = repo.recent(book, levels=levels, ytype=ytype, before=before, since=since,
                                   cursor=cursor, limit=limit)
        out.append([r["path"] for r in rows])
        if cursor is None:
            return out
    raise AssertionError("never exhausted")


# ---- order, the tie-break, the cursor ------------------------------------------------------------------

def test_all_is_every_stamped_leaf_under_archive_newest_changed_first_path_breaking_the_tie(repo):
    rows, cursor = repo.recent(BOOK, levels=prefix_levels("/archive/"), limit=50)
    assert [r["path"] for r in rows] == [
        "/archive/uploads/vig/2026-09/28/e.jpg",                  # T11
        "/archive/journal/vig/2026-09/28/a.yobj",                 # T10 — the tie, by path
        "/archive/journal/vig/2026-09/28/b.yobj",
        "/archive/journal/vig/2026-09/28/c.yobj",
        "/archive/journal/ana/2026-09/27/d.yobj",                 # T09
        "/archive/resources/technical/h.yobj",
        "/archive/resources/2026-09/j.yobj",                      # T26, by path
        "/archive/resources/ab/cd/i.yobj",
        "/archive/resources/reading/ab/cd/g.yobj",
        "/archive/urls/ana/2026-09/26/f.yobj",
    ] == expected("/archive/")
    assert cursor is None
    # folders are stamped newest and are never listed; neither is the unstamped leaf, nor /actants
    assert all(r["size"] is not None for r in rows)


@pytest.mark.parametrize("limit", [1, 2, 3, 4, 5, 7, 10, 11])
def test_paging_neither_repeats_nor_skips_a_row_even_when_a_page_ends_inside_a_one_second_tie(repo, limit):
    got = pages(repo, "/archive/", limit=limit)
    flat = [p for page in got for p in page]
    assert flat == expected("/archive/")                       # exact order, no repeat, no skip
    assert all(0 < len(page) <= limit for page in got)


def test_the_boundary_really_falls_inside_the_tie(repo):
    """limit=2 ends page 1 at `a` — the first of three rows stamped T10 — so page 2 must start at `b`,
    which only the tie-break component of the cursor can say. The cursor is opaque and backend-owned;
    what the test pins is that resuming from it lands exactly on `b`, not what the token contains."""
    rows, cursor = repo.recent(BOOK, levels=prefix_levels("/archive/"), limit=2)
    assert [r["path"] for r in rows] == ["/archive/uploads/vig/2026-09/28/e.jpg",       # T11
                                         "/archive/journal/vig/2026-09/28/a.yobj"]       # T10, first tie
    assert cursor is not None
    rows, _ = repo.recent(BOOK, levels=prefix_levels("/archive/"), cursor=cursor, limit=2)
    assert [r["path"] for r in rows] == ["/archive/journal/vig/2026-09/28/b.yobj",
                                         "/archive/journal/vig/2026-09/28/c.yobj"]


def test_a_row_carries_the_whole_projection(repo):
    rows, _ = repo.recent(BOOK, levels=prefix_levels("/archive/journal/vig/"), limit=1)
    assert rows == [{
        "path": "/archive/journal/vig/2026-09/28/a.yobj", "kuri": _k("/archive/journal/vig/2026-09/28/a.yobj"),
        "ytype": JOURNAL, "ytypes": [JOURNAL, NOTE, BASE], "size": len("/archive/journal/vig/2026-09/28/a.yobj"),
        "level1": "archive", "level2": "journal", "level3": "vig",
        "created_commit": "blake3://c-" + T10, "created_at": T10,
        "changed_commit": "blake3://c-" + T10, "changed_at": T10}]
    assert tuple(rows[0]) == RECENT_FIELDS


# ---- before ------------------------------------------------------------------------------------------

def test_before_is_inclusive(repo):
    rows, _ = repo.recent(BOOK, levels=prefix_levels("/archive/"), before=T10, limit=50)
    paths = [r["path"] for r in rows]
    assert paths == expected("/archive/", before=T10)
    assert paths[:3] == ["/archive/journal/vig/2026-09/28/a.yobj", "/archive/journal/vig/2026-09/28/b.yobj",
                         "/archive/journal/vig/2026-09/28/c.yobj"]      # T10 itself is kept
    assert "/archive/uploads/vig/2026-09/28/e.jpg" not in paths          # T11 is not


@pytest.mark.parametrize("limit", [1, 2, 3])
def test_before_and_the_cursor_page_together(repo, limit):
    flat = [p for page in pages(repo, "/archive/", limit=limit, before=T10) for p in page]
    assert flat == expected("/archive/", before=T10)


def test_a_cursor_past_before_still_honours_before(repo):
    """A cursor minted without `before`, replayed with an earlier `before`: the bound still holds. (The
    keyset backends carry the position in the token; the Datastore fake models the same logical resume
    position — the one shape where the fake is more lenient than a live Datastore, which ties a native
    cursor to a fixed query. OAR never varies `before` within a pagination session, so this is a
    fake-only exercise of the rule, documented in the PR.)"""
    _first, cursor = repo.recent(BOOK, levels=prefix_levels("/archive/"), limit=1)   # page 1 = e.jpg @ T11
    rows, _ = repo.recent(BOOK, levels=prefix_levels("/archive/"), before=T09, cursor=cursor, limit=50)
    assert [r["path"] for r in rows] == expected("/archive/", before=T09)


# ---- since (the LOWER bound) + the span --------------------------------------------------------------

def test_since_is_inclusive(repo):
    rows, _ = repo.recent(BOOK, levels=prefix_levels("/archive/"), since=T09, limit=50)
    paths = [r["path"] for r in rows]
    assert paths == expected("/archive/", since=T09)
    assert "/archive/journal/ana/2026-09/27/d.yobj" in paths     # T09 itself is kept
    assert "/archive/resources/technical/h.yobj" in paths        # T09
    assert "/archive/urls/ana/2026-09/26/f.yobj" not in paths     # T26 is below the floor


@pytest.mark.parametrize("limit", [1, 2, 3])
def test_since_and_the_cursor_page_together(repo, limit):
    flat = [p for page in pages(repo, "/archive/", limit=limit, since=T09) for p in page]
    assert flat == expected("/archive/", since=T09)


def test_since_and_before_are_a_week_span(repo):
    """The operator's ask: `since <= changed_at <= before` — that week's records only. T09..T10 keeps the
    T09 and T10 rows and drops both the older T26 rows and the newer T11 row."""
    rows, _ = repo.recent(BOOK, levels=prefix_levels("/archive/"), since=T09, before=T10, limit=50)
    paths = [r["path"] for r in rows]
    assert paths == expected("/archive/", since=T09, before=T10)
    assert paths == [
        "/archive/journal/vig/2026-09/28/a.yobj",                # T10
        "/archive/journal/vig/2026-09/28/b.yobj",
        "/archive/journal/vig/2026-09/28/c.yobj",
        "/archive/journal/ana/2026-09/27/d.yobj",                # T09
        "/archive/resources/technical/h.yobj",
    ]
    assert "/archive/uploads/vig/2026-09/28/e.jpg" not in paths   # T11, above the span
    assert "/archive/urls/ana/2026-09/26/f.yobj" not in paths     # T26, below the span


@pytest.mark.parametrize("limit", [1, 2, 3])
def test_a_same_second_tie_inside_a_span_pages_across_a_boundary_with_no_repeat_or_skip(repo, limit):
    """The three T10 rows are a same-second tie; a span whose bounds are BOTH T10 keeps exactly them, and a
    page ending inside that tie must neither repeat nor skip — the tie-break in the cursor carries across."""
    flat = [p for page in pages(repo, "/archive/", limit=limit, since=T10, before=T10) for p in page]
    assert flat == expected("/archive/", since=T10, before=T10)
    assert flat == ["/archive/journal/vig/2026-09/28/a.yobj",
                    "/archive/journal/vig/2026-09/28/b.yobj",
                    "/archive/journal/vig/2026-09/28/c.yobj"]


def test_an_empty_span_is_an_empty_page_not_an_error(repo):
    """`before < since` (an inverted span) and a gap that straddles no row both return an empty page — the
    same-property range simply matches nothing, never a 400. The operator's bug in miniature: a future or
    empty week must show NOTHING, not the cumulative 'up to' set."""
    assert repo.recent(BOOK, levels=prefix_levels("/archive/"), since=T10, before=T09, limit=50) == ([], None)
    # a gap between two stamps: 2026-09-28T09:00:00Z .. 2026-09-28T09:30:00Z holds no leaf (T09 is the 27th)
    gap_lo, gap_hi = "2026-09-28T09:00:00Z", "2026-09-28T09:30:00Z"
    assert repo.recent(BOOK, levels=prefix_levels("/archive/"), since=gap_lo, before=gap_hi, limit=50) == \
        ([], None)


def test_a_future_span_shows_no_past_rows(repo):
    """THE operator's bug (2026-09-29): clicking a later week must show ONLY that week's records. A span
    entirely in the future of every leaf returns nothing — a `since` above the newest leaf drops them all,
    never falling back to the cumulative set."""
    future = "2026-10-18T00:00:00Z"                              # week 5 in the brief: 18–24 Oct
    future_end = "2026-10-24T23:59:59Z"
    assert repo.recent(BOOK, levels=prefix_levels("/archive/"), since=future, before=future_end,
                       limit=50) == ([], None)
    # and `since` alone, above every leaf, is empty too
    assert repo.recent(BOOK, levels=prefix_levels("/archive/"), since=future, limit=50) == ([], None)


def test_the_fake_datastore_applies_since_as_a_second_bound_on_the_same_property():
    """The Datastore fake must apply `since` as `changed_at >= since` on EVERY page, alongside `before` —
    the single-property range. Without it a future-week span would leak the cumulative set (the bug)."""
    client = InMemoryDatastore()
    repo = DatastoreRepository(client)
    build(repo)
    rows, _ = repo.recent(BOOK, levels=prefix_levels("/archive/"), since=T09, before=T10, limit=50)
    assert [r["path"] for r in rows] == expected("/archive/", since=T09, before=T10)


# ---- prefix, ytype, empty ------------------------------------------------------------------------------

@pytest.mark.parametrize("prefix", ["/archive/", "archive", "/archive/journal/", "/archive/journal/vig/",
                                    "/archive/journal/vig", "/archive/resources/", "/archive/uploads/vig/",
                                    "/actants/"])
def test_a_prefix_of_one_to_three_levels(repo, prefix):
    assert [p for page in pages(repo, prefix, limit=3) for p in page] == expected(prefix)


def test_levels_are_equalities_not_string_prefixes(repo):
    """`/archive/journal/v` is not a prefix of `vig` here: a level is a whole segment."""
    assert repo.recent(BOOK, levels=prefix_levels("/archive/journal/v/"), limit=10) == ([], None)


@pytest.mark.parametrize("bad", [None, "", "/", "//", "/archive/journal/vig/2026-09/"])
def test_no_prefix_and_a_four_level_prefix_are_refused(bad):
    with pytest.raises(BadRecentQuery):
        prefix_levels(bad)


def test_ytype_matches_the_type_and_every_descendant(repo):
    for ytype in (JOURNAL, NOTE, BASE, LINK, FILE, RES):
        got = [p for page in pages(repo, "/archive/", limit=4, ytype=ytype) for p in page]
        assert got == expected("/archive/", ytype=ytype), ytype
    base = [p for page in pages(repo, "/archive/", limit=50, ytype=BASE) for p in page]
    assert "/archive/journal/vig/2026-09/28/a.yobj" in base and "/archive/urls/ana/2026-09/26/f.yobj" in base
    assert "/archive/uploads/vig/2026-09/28/e.jpg" not in base           # FILE has no BASE ancestor here


def test_ytype_with_every_prefix_depth(repo):
    for prefix in ("/archive/", "/archive/journal/", "/archive/journal/vig/"):
        got = [p for page in pages(repo, prefix, limit=2, ytype=NOTE) for p in page]
        assert got == expected(prefix, ytype=NOTE)


def test_the_list_type_never_lists_a_folder(repo):
    assert repo.recent(BOOK, levels=prefix_levels("/archive/"), ytype=LIST, limit=50) == ([], None)


@pytest.mark.parametrize("prefix, ytype", [("/nothing/", None), ("/archive/nothing/", None),
                                           ("/archive/journal/nobody/", None), ("/archive/", "/.ytypes/nope/")])
def test_a_prefix_or_type_the_book_lacks_is_an_empty_page(repo, prefix, ytype):
    assert repo.recent(BOOK, levels=prefix_levels(prefix), ytype=ytype, limit=10) == ([], None)


def test_an_unknown_book_is_an_empty_page(repo):
    assert repo.recent(OTHER, levels=prefix_levels("/archive/"), limit=10) == ([], None)


def test_the_limit_is_capped_and_floored(repo):
    rows, _ = repo.recent(BOOK, levels=prefix_levels("/archive/"), limit=0)
    assert len(rows) == 1
    rows, _ = repo.recent(BOOK, levels=prefix_levels("/archive/"), limit=MAX_RECENT_LIMIT + 10)
    assert len(rows) == len(expected("/archive/"))


def test_two_books_do_not_mix(tmp_path):
    for make in BACKENDS:
        d = tmp_path / ("b-" + make.__name__)
        d.mkdir()
        r = make(d)
        build(r, BOOK)
        r.put_book(OTHER, root_kuri=_k("/o"), paths={"/archive/journal/x/o.yobj": _k("o")})
        r.put_row_facts(OTHER, {"/archive/journal/x/o.yobj": {"kuri": _k("o"), "changed_at": TNEW}})
        assert [x["path"] for x in r.recent(OTHER, levels=prefix_levels("/archive/"), limit=50)[0]] == \
            ["/archive/journal/x/o.yobj"]
        assert "/archive/journal/x/o.yobj" not in \
            [x["path"] for x in r.recent(BOOK, levels=prefix_levels("/archive/"), limit=50)[0]]


# ---- parity -------------------------------------------------------------------------------------------

QUERIES = [dict(prefix=p, ytype=t, before=b, since=s, limit=n)
           for p in ("/archive/", "/archive/journal/", "/archive/journal/vig/", "/archive/resources/")
           for t in (None, NOTE, BASE)
           for b in (None, T10, T09)
           for s in (None, T09, T10, T26)
           for n in (1, 2, 5)]


def test_the_three_backends_answer_every_page_identically(tmp_path):
    """The cursor is now backend-owned and opaque, so tokens DIFFER across backends — parity is over the
    ROW SEQUENCES and the page boundaries (each backend feeds its OWN cursor back), not the token bytes.
    The tie-break, `before`, `ytype` and exhaustion must still land every page identically."""
    repos = []
    for make in BACKENDS:
        d = tmp_path / make.__name__
        d.mkdir()
        r = make(d)
        build(r)
        repos.append(r)
    for q in QUERIES:
        answers = []
        for r in repos:
            levels, cursor, seen = prefix_levels(q["prefix"]), None, []
            for _page in _bounded():
                rows, cursor = r.recent(BOOK, levels=levels, ytype=q["ytype"], before=q["before"],
                                        since=q["since"], cursor=cursor, limit=q["limit"])
                seen.append((rows, cursor is None))          # the rows + whether this was the last page
                if cursor is None:
                    break
            answers.append(seen)
        assert answers[0] == answers[1] == answers[2], q


# ---- one query per page -----------------------------------------------------------------------------

class CountingDatastore(InMemoryDatastore):
    """Counts every READ the repository makes of the store."""

    def __init__(self):
        super().__init__()
        self.calls: list = []

    def fetch(self, *a, **k):
        self.calls.append("fetch")
        return super().fetch(*a, **k)

    def query(self, *a, **k):
        self.calls.append("query")
        return super().query(*a, **k)

    def query_page(self, *a, **k):
        self.calls.append("query_page")
        return super().query_page(*a, **k)

    def query_cursor(self, *a, **k):
        self.calls.append("query_cursor")
        return super().query_cursor(*a, **k)


@pytest.mark.parametrize("q", [dict(prefix="/archive/"), dict(prefix="/archive/journal/vig/", ytype=NOTE),
                               dict(prefix="/archive/", before=T10), dict(prefix="/archive/journal/")])
def test_exactly_one_query_per_page_on_datastore(q):
    client = CountingDatastore()
    repo = DatastoreRepository(client)
    build(repo)
    levels, cursor, n = prefix_levels(q["prefix"]), None, 0
    for _page in _bounded():
        client.calls.clear()
        _rows, cursor = repo.recent(BOOK, levels=levels, ytype=q.get("ytype"), before=q.get("before"),
                                    cursor=cursor, limit=2)
        assert client.calls == ["query_cursor"], client.calls
        n += 1
        if cursor is None:
            break
    assert n > 1                                              # it really paged


def test_exactly_one_statement_per_page_on_sqlite(tmp_path):
    repo = SqliteRepository(str(tmp_path / "i.db"))
    build(repo)
    for q in (dict(prefix="/archive/"), dict(prefix="/archive/journal/vig/", ytype=NOTE),
              dict(prefix="/archive/", before=T10)):
        levels, cursor = prefix_levels(q["prefix"]), None
        for _page in _bounded():
            stmts: list = []
            repo._conn.set_trace_callback(stmts.append)
            _rows, cursor = repo.recent(BOOK, levels=levels, ytype=q.get("ytype"), before=q.get("before"),
                                        cursor=cursor, limit=2)
            repo._conn.set_trace_callback(None)
            assert len(stmts) == 1 and stmts[0].lstrip().upper().startswith("SELECT"), stmts
            if cursor is None:
                break


def test_sqlite_walks_an_index_not_the_table(tmp_path):
    repo = SqliteRepository(str(tmp_path / "i.db"))
    plan = repo._conn.execute(
        "EXPLAIN QUERY PLAN SELECT path FROM paths WHERE book_uuid = ? AND is_folder = 0 AND"
        " changed_at IS NOT NULL AND level1 = ? ORDER BY changed_at DESC, path ASC LIMIT 3",
        (BOOK, "archive")).fetchall()
    assert "USING INDEX" in " ".join(str(r) for r in plan) and "TEMP B-TREE" not in " ".join(
        str(r) for r in plan), plan


# ---- the composite-index requirement, as Datastore enforces it ------------------------------------------

def _declared():
    return datastore_indexes.load_declared()


def test_the_fake_refuses_a_recent_page_whose_index_is_not_declared():
    repo = DatastoreRepository(InMemoryDatastore(indexes=[]))   # nothing declared
    with pytest.raises(datastore_indexes.MissingCompositeIndex, match="recommended index"):
        repo.recent(BOOK, levels=prefix_levels("/archive/"), limit=10)


def test_the_fake_refuses_a_shape_nobody_declared():
    client = InMemoryDatastore()
    with pytest.raises(datastore_indexes.MissingCompositeIndex):   # level2 without level1
        client.query_cursor(_PATH_KIND, equals={"is_folder": False, "level2": "journal"},
                            order=(("changed_at", True), ("path", False)), limit=5, ancestor=("B", BOOK))
    with pytest.raises(datastore_indexes.MissingCompositeIndex):   # the ASC direction is another index
        client.query_cursor(_PATH_KIND, equals={"is_folder": False, "level1": "archive"},
                            order=(("changed_at", False), ("path", False)), limit=5, ancestor=("B", BOOK))
    with pytest.raises(datastore_indexes.MissingCompositeIndex):   # ancestor-less is another index
        client.query_cursor(_PATH_KIND, equals={"is_folder": False, "level1": "archive"},
                            order=(("changed_at", True), ("path", False)), limit=5)
    with pytest.raises(datastore_indexes.MissingCompositeIndex):   # the whole book: no index, by design
        client.query_cursor(_PATH_KIND, equals={"is_folder": False},
                            order=(("changed_at", True), ("path", False)), limit=5, ancestor=("B", BOOK))


def test_built_in_shapes_need_no_composite():
    assert not datastore_indexes.needs_composite(ancestor=True, equals=["a", "b"], orders=())
    assert not datastore_indexes.needs_composite(ancestor=False, equals=[], orders=(("path", True),))
    assert datastore_indexes.needs_composite(ancestor=True, equals=[], orders=(("path", False),))
    assert datastore_indexes.needs_composite(ancestor=False, equals=["a"], orders=(("path", False),))


def test_every_declared_index_is_used_and_every_query_shape_has_one():
    """Drive every query the Datastore repository makes, through a fake that refuses an undeclared
    shape: nothing is refused (every shape has an index), and every declared index served something
    (none is dead weight — each costs an index write per row)."""
    client = InMemoryDatastore()
    repo = DatastoreRepository(client)
    build(repo)
    repo.children(BOOK, "/archive")
    repo.entries_by_ytype(BOOK, JOURNAL, descending=True)
    repo.entries_by_ytype(BOOK, JOURNAL, descending=False)
    repo.put_public_post(book_uuid=BOOK, path="/archive/journal/ana/2026-09/27/d.yobj",
                         kuri=_k("/archive/journal/ana/2026-09/27/d.yobj"), posted_at=T09)
    repo.public_feed()
    repo.public_feed(book_uuid=BOOK)
    for prefix in ("/archive/", "/archive/journal/", "/archive/journal/vig/"):
        for ytype in (None, NOTE):
            # a first page (no cursor), a bounded page, and a RESUMED page (a real cursor from page 1)
            _r, cur = repo.recent(BOOK, levels=prefix_levels(prefix), ytype=ytype, limit=2)
            for before, cursor in ((None, None), (T10, None), (None, cur)):
                repo.recent(BOOK, levels=prefix_levels(prefix), ytype=ytype, before=before, cursor=cursor,
                            limit=2)
    declared = set(_declared())
    assert client.used_indexes == declared, sorted(declared - client.used_indexes, key=str)


def test_the_parser_reads_index_yaml_exactly_as_yaml_does():
    yaml = pytest.importorskip("yaml")
    with open(datastore_indexes.DEFAULT_INDEX_YAML) as fh:
        raw = yaml.safe_load(fh)["indexes"]
    assert [(i["kind"], bool(i.get("ancestor")),
             tuple((p["name"], p.get("direction", "asc")) for p in i["properties"])) for i in raw] == \
        [(i.kind, i.ancestor, i.properties) for i in _declared()]


def test_the_recent_indexes_are_the_six_feed_shapes():
    recent = {i.properties for i in _declared() if ("changed_at", "desc") in i.properties}
    assert recent == {
        (("is_folder", "asc"), *((f"level{i}", "asc") for i in range(1, d + 1)),
         *((("ytypes", "asc"),) if typed else ()), ("changed_at", "desc"), ("path", "asc"))
        for d in (1, 2, 3) for typed in (False, True)}
    assert all(i.ancestor for i in _declared() if i.properties in recent)


# ---- the fake models Datastore faithfully where the design depends on it ------------------------------

def test_a_row_written_before_is_folder_was_indexed_is_absent_until_reindexed():
    """IX2 moved `is_folder` into the index. A row written before keeps it UNINDEXED — invisible to the
    `is_folder == false` filter, exactly as in Datastore — until `reindex_paths` gives it the current set."""
    client = InMemoryDatastore()
    repo = DatastoreRepository(client)
    build(repo)
    old = frozenset(_PATH_UNINDEXED) | {"is_folder"}
    for key in list(client._unindexed):
        client._unindexed[key] = old                           # as the pre-IX2 writer left every row
    assert repo.recent(BOOK, levels=prefix_levels("/archive/"), limit=50) == ([], None)
    n = repo.reindex_paths(BOOK, dry_run=True)
    assert n == len(client.names(_PATH_KIND, ancestor=("ArchivistBook", BOOK)))
    assert repo.recent(BOOK, levels=prefix_levels("/archive/"), limit=50) == ([], None)   # dry run
    assert repo.reindex_paths(BOOK) == n
    assert [r["path"] for r in repo.recent(BOOK, levels=prefix_levels("/archive/"), limit=50)[0]] == \
        expected("/archive/")
    assert repo.reindex_paths(BOOK) == 0                        # idempotent
    # values are untouched by a reindex
    assert repo.book_facts(BOOK) == DatastoreRepository(_rebuilt()).book_facts(BOOK)


def _rebuilt():
    c = InMemoryDatastore()
    build(DatastoreRepository(c))
    return c


def test_the_fake_drops_absent_property_exclusions_on_upsert():
    """Datastore stores an `exclude_from_indexes` name ONLY for a property the entity carries and drops the
    rest on put. The fake must too: a stored exclusion set is always a SUBSET of the entity's keys. Without
    this the fake converged where real Datastore did not (the divergence that hid the reindex bug)."""
    client = InMemoryDatastore(indexes=None)
    anc = ("ArchivistBook", BOOK)
    # `posted_at`/`size` are named in `_PATH_UNINDEXED` but this row carries neither — Datastore would not
    # store either name, so the fake must not either.
    client.upsert(_PATH_KIND, "/f", {"path": "/f", "is_folder": True, "kuri": _k("/f")},
                  ancestor=anc, exclude_from_indexes=_PATH_UNINDEXED)
    assert client._unindexed[(anc, _PATH_KIND, "/f")] == frozenset({"kuri"})
    assert client._unindexed[(anc, _PATH_KIND, "/f")] <= client._e[(anc, _PATH_KIND, "/f")].keys()


def test_reindex_over_mixed_rows_converges_and_never_re_churns():
    """The live ch21 bug: `reindex_all` compared the FULL exclusion target against a row's STORED set, but a
    folder row (no `size`) or a feed-less row (no `posted_at`) never carries that absent name, so every such
    row looked to differ forever — `--reindex --apply` re-wrote all 318 rows on every run and never reported
    done. The differs test must compare only over the properties a row HAS: a first apply rewrites the
    mis-indexed rows, a second apply writes 0."""
    client = InMemoryDatastore()
    repo = DatastoreRepository(client)
    build(repo)
    anc = ("ArchivistBook", BOOK)
    rows = {key: p for key, p in client._e.items() if key[1] == _PATH_KIND and key[0] == anc}

    # the fixture is genuinely MIXED — the shape the bug needed
    assert any("size" not in p for p in rows.values())           # folder rows carry no size
    assert all("posted_at" not in p for p in rows.values())      # posted_at is public-feed only, absent here
    # INVARIANT after a normal projection: a stored exclusion never names a property the row lacks
    for key, p in rows.items():
        assert client._unindexed[key] <= p.keys()
        assert "posted_at" not in client._unindexed[key]         # named in _PATH_UNINDEXED, absent from the row

    # simulate the pre-IX2 writer: `is_folder` EXCLUDED on every row (subset-correct, as Datastore stored it)
    legacy = set(_PATH_UNINDEXED) | {"is_folder"}
    for key, p in rows.items():
        client._unindexed[key] = frozenset(legacy & p.keys())

    n1 = repo.reindex_paths(BOOK)
    assert n1 == len(rows)                                        # every row was mis-indexed (is_folder)
    assert repo.reindex_paths(BOOK) == 0                          # CONVERGED — a second apply writes nothing
    assert repo.reindex_paths(BOOK, dry_run=True) == 0
    # and the invariant still holds after the rewrite
    for key, p in rows.items():
        assert client._unindexed[key] <= p.keys()


def test_the_fake_drops_a_row_that_lacks_an_order_property():
    client = InMemoryDatastore(indexes=None)
    anc = ("ArchivistBook", BOOK)
    client.upsert(_PATH_KIND, "/a", {"path": "/a", "is_folder": False, "level1": "x"}, ancestor=anc)
    client.upsert(_PATH_KIND, "/b", {"path": "/b", "is_folder": False, "level1": "x", "changed_at": T10},
                  ancestor=anc)
    rows, nxt = client.query_cursor(_PATH_KIND, equals={"is_folder": False, "level1": "x"},
                                    order=(("changed_at", True), ("path", False)), limit=5, ancestor=anc)
    assert [r["path"] for r in rows] == ["/b"] and nxt is None


# ---- the single-row lookup -----------------------------------------------------------------------------

def test_leaf_row_is_the_recent_row_of_one_leaf(repo):
    p = "/archive/journal/vig/2026-09/28/b.yobj"
    rows, _ = repo.recent(BOOK, levels=prefix_levels("/archive/journal/vig/"), limit=50)
    assert repo.leaf_row(BOOK, p) == next(r for r in rows if r["path"] == p)
    assert repo.leaf_row(BOOK, p.lstrip("/")) == repo.leaf_row(BOOK, p)      # normalized


def test_leaf_row_answers_none_for_a_folder_or_an_absent_path(repo):
    assert repo.leaf_row(BOOK, "/archive/journal/vig") is None
    assert repo.leaf_row(BOOK, "/archive/journal/vig/2026-09/28/zzz.yobj") is None
    assert repo.leaf_row(OTHER, "/archive/journal/vig/2026-09/28/a.yobj") is None


def test_leaf_row_returns_an_unstamped_leaf_with_its_stamps_unknown(repo):
    row = repo.leaf_row(BOOK, "/archive/journal/vig/2026-09/28/nostamp.yobj")
    assert row["changed_at"] is None and row["created_at"] is None and row["ytypes"] == [JOURNAL, NOTE, BASE]


# ---- the wire forms -----------------------------------------------------------------------------------

@pytest.mark.parametrize("pos", [(T10, "/archive/a.yobj"), (T10, "/a|b/ü ñ.yobj"), (T10, "/x=y&z")])
def test_the_cursor_round_trips_and_is_url_safe(pos):
    token = encode_recent_cursor(pos, tag=MEMORY_CURSOR_TAG)
    assert decode_recent_cursor(token, tag=MEMORY_CURSOR_TAG) == pos
    assert all(c.isalnum() or c in "-_" for c in token)


@pytest.mark.parametrize("bad", ["x", "!!!", encode_recent_cursor(("", "/a"), tag=MEMORY_CURSOR_TAG),
                                 "WyJhIl0", "eyJhIjogMX0"])
def test_an_unreadable_cursor_is_refused(bad):
    with pytest.raises(BadRecentQuery):
        decode_recent_cursor(bad, tag=MEMORY_CURSOR_TAG)


def test_a_cursor_is_bound_to_its_minting_backend():
    """IX2b — each backend TAGS the opaque token it mints, so a cursor fed to a different backend is a
    clean `BadRecentQuery` (→ 400 at the route), never a silent mis-resume. A stale IX2 app-minted token
    (an untagged `(changed_at, path)` base64) is refused by all three."""
    mem = encode_recent_cursor((T10, "/a"), tag=MEMORY_CURSOR_TAG)
    sql = encode_recent_cursor((T10, "/a"), tag=SQLITE_CURSOR_TAG)
    assert decode_recent_cursor(mem, tag=MEMORY_CURSOR_TAG) == (T10, "/a")   # its own: fine
    assert decode_recent_cursor(sql, tag=SQLITE_CURSOR_TAG) == (T10, "/a")
    assert mem != sql                                                        # the tag makes them differ
    for tag in (MEMORY_CURSOR_TAG, SQLITE_CURSOR_TAG):                       # cross-fed: refused
        other = sql if tag == MEMORY_CURSOR_TAG else mem
        with pytest.raises(BadRecentQuery):
            decode_recent_cursor(other, tag=tag)
    # the Datastore backend refuses a keyset backend's token, and vice versa
    from index.datastore_repository import _decode_ds_cursor, _encode_ds_cursor
    ds = _encode_ds_cursor(b"\x01\x02native")
    assert _decode_ds_cursor(ds) == b"\x01\x02native"
    with pytest.raises(BadRecentQuery):
        _decode_ds_cursor(mem)                                              # a mem cursor is not a ds one
    with pytest.raises(BadRecentQuery):
        decode_recent_cursor(ds, tag=MEMORY_CURSOR_TAG)                     # a ds cursor is not a mem one
    # an untagged stale IX2 token: base64url of a bare JSON pair, minted by no current backend
    import base64 as _b64
    stale = _b64.urlsafe_b64encode(b'["' + T10.encode() + b'","/a"]').rstrip(b"=").decode()
    for tag in (MEMORY_CURSOR_TAG, SQLITE_CURSOR_TAG):
        with pytest.raises(BadRecentQuery):
            decode_recent_cursor(stale, tag=tag)
    with pytest.raises(BadRecentQuery):
        _decode_ds_cursor(stale)


def test_datastore_resumes_exactly_via_the_native_next_page_token():
    """IX2b — the Datastore backend pages on native cursors: `recent` mints an opaque `next_cursor` and
    `fetch(start_cursor=)` resumes EXACTLY after the last row of the previous page — no repeat, no skip —
    across a same-second tie, the same guarantee the keyset backends give."""
    repo = DatastoreRepository(InMemoryDatastore())
    build(repo)
    seen, cursor = [], None
    for _page in _bounded():
        rows, cursor = repo.recent(BOOK, levels=prefix_levels("/archive/"), cursor=cursor, limit=2)
        assert isinstance(cursor, (str, type(None)))          # opaque token on the wire, or exhausted
        seen += [r["path"] for r in rows]
        if cursor is None:
            break
    assert seen == expected("/archive/")                      # every row once, in order


@pytest.mark.parametrize("value, ok", [
    ("2026-09-28T10:00:00Z", True), ("2026-09-28T10:00:00+00:00", False), ("2026-09-28T18:00:00+08:00", False),
    ("2026-09-28T10:00:00.5Z", False), ("2026-09-28", False), ("2026-09-28 10:00:00Z", False),
    ("2026-02-30T10:00:00Z", False), ("2026-09-28T25:00:00Z", False), ("", False), ("now", False)])
def test_before_is_exactly_a_stamps_spelling(value, ok):
    assert (canonical_instant(value) == value) is ok
    assert ok or canonical_instant(value) is None


# ---- a real tree through the real refresh ------------------------------------------------------------

def test_a_real_tree_refreshed_commit_by_commit_lists_its_leaves_and_a_refiled_record_rises(tmp_path):
    """Real IX1a entries (`content.cascade` with `ytypes`), real commits, the real refresh: leaves only,
    ancestry matches, and a record re-filed by a later commit moves to the top."""
    from content.cascade import Leaf, cascade
    from content.commit import build_commit
    from content.index_refresh import commit_stamp, refresh_tree
    from content.store import ContentStore, LocalDirBackend
    from content.tree import canonical_json

    store = ContentStore(LocalDirBackend(tmp_path / "store"))
    chain = [JOURNAL, NOTE, BASE]
    head, prev_root = None, None

    def commit(files, at, seq):
        nonlocal head, prev_root
        leaves = [Leaf(path=p, kuri=store.put(d), ytype=chain[0], size=len(d), ytypes=chain)
                  for p, d in sorted(files.items())]
        root = cascade(leaves, store).root_kuri
        c = build_commit(seq=seq, from_root=prev_root, to_root=root, previous_commit_kuri=head,
                         documents=[], changed=[], committed_at=at, book=BOOK)
        head = store.put(canonical_json(c).encode("utf-8"))
        prev_root = root
        return root, commit_stamp(head, c)

    for make in BACKENDS:
        d = tmp_path / ("r-" + make.__name__)
        d.mkdir()
        repo = make(d)
        head, prev_root = None, None
        files = {"/archive/journal/vig/2026-09/28/a.yobj": b"a1", "/archive/journal/vig/2026-09/28/b.yobj": b"b1"}
        root, stamp = commit(files, "2026-09-28T10:00:00Z", 0)
        refresh_tree(store, repo, BOOK, root, commit=stamp)
        files = {**files, "/archive/journal/ana/2026-09/28/c.yobj": b"c1"}
        root, stamp = commit(files, "2026-09-28T11:00:00Z", 1)
        refresh_tree(store, repo, BOOK, root, commit=stamp)
        files = {**files, "/archive/journal/vig/2026-09/28/a.yobj": b"a2"}       # re-filed
        root, stamp = commit(files, "2026-09-28T12:00:00Z", 2)
        refresh_tree(store, repo, BOOK, root, commit=stamp)
        rows, _ = repo.recent(BOOK, levels=prefix_levels("/archive/"), ytype=NOTE, limit=50)
        assert [(r["path"], r["changed_at"]) for r in rows] == [
            ("/archive/journal/vig/2026-09/28/a.yobj", "2026-09-28T12:00:00Z"),
            ("/archive/journal/ana/2026-09/28/c.yobj", "2026-09-28T11:00:00Z"),
            ("/archive/journal/vig/2026-09/28/b.yobj", "2026-09-28T10:00:00Z")], make.__name__
        assert rows[0]["created_at"] == "2026-09-28T10:00:00Z"                  # created_* kept
        assert repo.recent(BOOK, levels=prefix_levels("/archive/"), limit=50)[0] == rows   # leaves only


# ---- the real adapter's query, built against a stand-in of the library -------------------------------

class _F:
    """A stand-in `google.cloud.datastore.query` filter: records its structure."""

    def __init__(self, *a, **_k):
        self.a = a

    def shape(self):
        return (type(self).__name__, *[[x.shape() for x in v] if isinstance(v, list) else v for v in self.a])


class _PropertyFilter(_F):
    pass


class _And(_F):
    pass


class _Or(_F):
    pass


class _Iter(list):
    """What `Query.fetch` returns: an iterable of the page's entities that also carries the native
    `next_page_token` (Datastore sets it when there are MORE_RESULTS_AFTER_LIMIT)."""
    next_page_token = None


class _Query:
    def __init__(self, rows):
        self.filters, self.order, self.rows = [], None, rows
        self.limit = self.start_cursor = None

    def add_filter(self, *a, filter=None):
        self.filters.append(filter.shape() if filter is not None else a)

    def fetch(self, limit=None, start_cursor=None):
        self.limit, self.start_cursor = limit, start_cursor
        it = _Iter(dict(r) for r in self.rows[:limit])
        it.next_page_token = b"NEXT" if len(self.rows) > (limit or 0) else None   # more rows → a token
        return it


class _Ds:
    def __init__(self, rows):
        self.q, self.rows = None, rows

    def key(self, *a):
        return a

    def query(self, kind, ancestor=None):
        self.q = _Query(self.rows)
        self.q.kind, self.q.ancestor = kind, ancestor
        return self.q


@pytest.fixture
def adapter(monkeypatch):
    import sys
    import types

    from index.datastore_repository import GoogleDatastoreClient

    mod = types.ModuleType("google.cloud.datastore.query")
    mod.PropertyFilter, mod.And, mod.Or = _PropertyFilter, _And, _Or
    for name in ("google", "google.cloud", "google.cloud.datastore"):
        monkeypatch.setitem(sys.modules, name, sys.modules.get(name) or types.ModuleType(name))
    monkeypatch.setitem(sys.modules, "google.cloud.datastore.query", mod)
    client = GoogleDatastoreClient.__new__(GoogleDatastoreClient)      # skip the lazy google import
    client._ds = _Ds([{"path": f"/p{i}"} for i in range(5)])
    return client


def test_the_adapter_pages_with_a_native_cursor_and_issues_no_disjunction(adapter):
    """IX2b — the real adapter's `/recent` page is a plain filtered+ordered scan resumed from
    `start_cursor`: NO `Or`/`And` and NO multi-property inequality (the removed-OR assertion), so it
    needs only the single-property-range support every Datastore database has."""
    rows, nxt = adapter.query_cursor(_PATH_KIND, equals={"is_folder": False, "level1": "archive"},
                                     order=(("changed_at", True), ("path", False)), limit=2,
                                     start_cursor=b"PREV", ancestor=("ArchivistBook", BOOK))
    q = adapter._ds.q
    assert q.ancestor == ("ArchivistBook", BOOK) and q.kind == _PATH_KIND
    assert q.filters == [("is_folder", "=", False), ("level1", "=", "archive")]   # equalities ONLY
    assert not any("_Or" in str(f) or "_And" in str(f) for f in q.filters)        # no disjunction at all
    assert q.order == ["-changed_at", "path"]
    assert q.limit == 2 and q.start_cursor == b"PREV"        # the native cursor, not a +1 sentinel
    assert [r["path"] for r in rows] == ["/p0", "/p1"] and nxt == b"NEXT"     # more rows → a resume token


def test_the_adapter_sends_before_as_one_inclusive_range_and_no_or(adapter):
    adapter.query_cursor(_PATH_KIND, equals={"is_folder": False, "level1": "archive"},
                         order=(("changed_at", True), ("path", False)), limit=10, before=T10,
                         ancestor=("ArchivistBook", BOOK))
    q = adapter._ds.q
    assert q.filters == [("is_folder", "=", False), ("level1", "=", "archive"),
                         ("_PropertyFilter", "changed_at", "<=", T10)]           # ONE range, no OR
    assert not any("_Or" in str(f) or "_And" in str(f) for f in q.filters)
    assert q.order == ["-changed_at", "path"] and q.limit == 10


def test_the_adapter_sends_since_and_before_as_one_range_on_one_property_and_no_or(adapter):
    """A span is two inequalities on the SAME property (`changed_at`) — a single-property range, which
    every Datastore database supports natively; no `Or`, no multi-property inequality."""
    adapter.query_cursor(_PATH_KIND, equals={"is_folder": False, "level1": "archive"},
                         order=(("changed_at", True), ("path", False)), limit=10, before=T10, since=T09,
                         ancestor=("ArchivistBook", BOOK))
    q = adapter._ds.q
    assert q.filters == [("is_folder", "=", False), ("level1", "=", "archive"),
                         ("_PropertyFilter", "changed_at", "<=", T10),
                         ("_PropertyFilter", "changed_at", ">=", T09)]     # ONE range on ONE property
    assert not any("_Or" in str(f) or "_And" in str(f) for f in q.filters)
    assert q.order == ["-changed_at", "path"] and q.limit == 10


def test_the_adapter_sends_since_alone_as_a_lower_range(adapter):
    adapter.query_cursor(_PATH_KIND, equals={"is_folder": False, "level1": "archive"},
                         order=(("changed_at", True), ("path", False)), limit=10, since=T09,
                         ancestor=("ArchivistBook", BOOK))
    q = adapter._ds.q
    assert q.filters == [("is_folder", "=", False), ("level1", "=", "archive"),
                         ("_PropertyFilter", "changed_at", ">=", T09)]
    assert not any("_Or" in str(f) or "_And" in str(f) for f in q.filters)


def test_the_adapter_reports_exhaustion_when_the_native_token_is_empty(adapter):
    """A page that finished within `limit` returns no `next_page_token`; the adapter maps that to None
    (exhaustion), so the pager stops rather than looping on an empty page."""
    adapter._ds.rows = [{"path": "/only"}]                   # one row, limit 5 → no more
    rows, nxt = adapter.query_cursor(_PATH_KIND, equals={"is_folder": False, "level1": "archive"},
                                     order=(("changed_at", True), ("path", False)), limit=5,
                                     ancestor=("ArchivistBook", BOOK))
    assert [r["path"] for r in rows] == ["/only"] and nxt is None
