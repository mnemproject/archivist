"""Slice I-3: the index read Resolver over the Repository — resolve (path→kuri), root_kuri, and list
(direct children, folder/leaf). Run against both Repository impls."""
import pytest

from index.repository import InMemoryRepository, SqliteRepository
from index.resolver import Resolver

BOOK = "BK"
ROOT = "blake3://" + "ab" * 32
# a small tree projection (folders + leaves), as TreeBook's write-through would persist it
PATHS = {
    "/": ROOT,
    "/photos": "blake3://" + "a1" * 32,
    "/photos/sub": "blake3://" + "a2" * 32,
    "/photos/a.jpg": "blake3://" + "11" * 32,
    "/photos/b.jpg": "blake3://" + "22" * 32,
    "/photos/sub/c.txt": "blake3://" + "33" * 32,
    "/notes.txt": "blake3://" + "44" * 32,
}


@pytest.fixture(params=["mem", "sqlite"])
def resolver(request, tmp_path):
    repo = InMemoryRepository() if request.param == "mem" else SqliteRepository(str(tmp_path / "i.db"))
    repo.put_book(BOOK, root_kuri=ROOT, paths=PATHS)
    return Resolver(repo)


def test_resolve_path_to_kuri(resolver):
    assert resolver.resolve(BOOK, "/photos/a.jpg") == PATHS["/photos/a.jpg"]
    assert resolver.resolve(BOOK, "/photos") == PATHS["/photos"]      # a folder resolves too
    assert resolver.resolve(BOOK, "/") == ROOT


def test_resolve_unknown_is_none(resolver):
    assert resolver.resolve(BOOK, "/missing") is None
    assert resolver.resolve("OTHER", "/photos/a.jpg") is None


def test_root_kuri(resolver):
    assert resolver.root_kuri(BOOK) == ROOT
    assert resolver.root_kuri("OTHER") is None


def test_list_root_direct_children(resolver):
    got = [(e.path, e.is_folder) for e in resolver.list(BOOK, "/")]
    assert got == [("/notes.txt", False), ("/photos", True)]          # one level, folder flag correct


def test_list_subfolder(resolver):
    got = [(e.path, e.is_folder) for e in resolver.list(BOOK, "/photos")]
    assert got == [("/photos/a.jpg", False), ("/photos/b.jpg", False), ("/photos/sub", True)]
    assert resolver.list(BOOK, "/photos")[0].kuri == PATHS["/photos/a.jpg"]


def test_list_unknown_book_is_empty(resolver):
    assert resolver.list("OTHER", "/") == []


def test_children_matches_list_but_bounded(resolver):
    # children() is the paginated read surface; a full page equals list()
    entries, cursor = resolver.children(BOOK, "/photos")
    assert [(e.path, e.is_folder) for e in entries] == [(e.path, e.is_folder) for e in resolver.list(BOOK, "/photos")]
    assert cursor is None


def test_children_paginates_with_a_cursor(resolver):
    p1, c1 = resolver.children(BOOK, "/photos", limit=2)
    assert [e.path for e in p1] == ["/photos/a.jpg", "/photos/b.jpg"] and c1 == "/photos/b.jpg"
    p2, c2 = resolver.children(BOOK, "/photos", limit=2, after=c1)
    assert [e.path for e in p2] == ["/photos/sub"] and c2 is None      # exhausted → no cursor
