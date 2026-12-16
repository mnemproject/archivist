"""I-2 (cross-service): TreeBook (content) writes its tree projection through the real index Repository,
and the Repository is a faithful path→kuri mirror of the tree — `repo.kuri_for == TreeBook.resolve` for
the root, every folder, and every leaf. Run against both Repository impls."""
import pytest

from content.archiver import Archiver
from content.crypto import generate_key
from content.store import ContentStore, LocalDirBackend
from content.treebook import TreeBook
from index.repository import InMemoryRepository, SqliteRepository


class FakeMnembook:
    def __init__(self):
        self.filed = []

    def add_arikuri(self, kuri, channel_id, *, signer):
        self.filed.append((kuri, channel_id, signer))

    def list_arikuris(self, channel_id):
        return sorted(k for k, c, _ in self.filed if c == channel_id)


@pytest.fixture(params=["mem", "sqlite"])
def repo(request, tmp_path):
    return InMemoryRepository() if request.param == "mem" else SqliteRepository(str(tmp_path / "i.db"))


def _book(tmp_path, repo):
    archiver = Archiver(ContentStore(LocalDirBackend(tmp_path / "store")), FakeMnembook())
    return TreeBook(archiver, channel_id=7, book_uuid="BK", repository=repo)


def test_repository_mirrors_the_tree(tmp_path, repo):
    b = _book(tmp_path, repo)
    key = generate_key()
    for p in ["/photos/a.jpg", "/photos/b.jpg", "/notes.txt"]:
        b.file(p, p.encode(), key=key, signer="s")
    assert repo.root_kuri("BK") == b.root_kuri
    # root + every folder + every leaf resolves identically through the persistent index and the tree
    for p in ["/", "/photos", "/photos/a.jpg", "/photos/b.jpg", "/notes.txt"]:
        assert repo.kuri_for("BK", p) == b.resolve(p)


def test_refile_updates_the_repository(tmp_path, repo):
    b = _book(tmp_path, repo)
    key = generate_key()
    b.file("/a.txt", b"first", key=key, signer="s")
    r1 = repo.root_kuri("BK")
    b.file("/a.txt", b"second", key=key, signer="s")          # same path, new content
    assert repo.root_kuri("BK") != r1                         # root moved
    assert repo.kuri_for("BK", "/a.txt") == b.resolve("/a.txt")
    assert b.retrieve("/a.txt", key=key) == b"second"
