"""The `release` record — a kuri-pinned, publisher-signed snapshot filed in the project's primary book
(docs/naming-and-taxonomy.md §2/§7). Builder shape + closed outcome vocab, and the define/file/list
round-trip through a real TreeBook."""
import pytest

from content import release
from content.archiver import Archiver
from content.crypto import generate_key
from content.store import ContentStore, LocalDirBackend
from content.treebook import TreeBook


class FakeMnembook:
    def __init__(self):
        self.filed = []

    def add_arikuri(self, kuri, channel_id, *, signer):
        self.filed.append((kuri, channel_id, signer))

    def list_arikuris(self, channel_id):
        return sorted(k for k, c, _ in self.filed if c == channel_id)


def _book(tmp_path):
    return TreeBook(Archiver(ContentStore(LocalDirBackend(tmp_path)), FakeMnembook()),
                    channel_id=9, book_uuid="PROJECT"), generate_key()


def test_build_release_shape_and_deterministic_uuid():
    r = release.build_release("1.2.0", "kuri:abc", signature="sig", publisher="5Op",
                              outcome={"mode": "acquire", "genre": "film"}, notes="first cut",
                              terms={"license": "CC-BY"})
    assert r["ytype"] == release.RELEASE_YTYPE and r["version"] == "1.2.0" and r["kuri"] == "kuri:abc"
    assert r["outcome"] == {"mode": "acquire", "genre": "film"} and r["terms"] == {"license": "CC-BY"}
    assert r["signature"] == "sig" and r["publisher"] == "5Op"
    # re-cutting the same version supersedes (same uuid); a different version is distinct
    assert release.build_release("1.2.0", "kuri:xyz")["uuid"] == r["uuid"]
    assert release.build_release("1.3.0", "kuri:abc")["uuid"] != r["uuid"]


def test_build_release_requires_version_and_kuri_and_guards_mode():
    with pytest.raises(ValueError, match="version"):
        release.build_release("", "kuri:abc")
    with pytest.raises(ValueError, match="kuri"):
        release.build_release("1.0.0", "")
    with pytest.raises(ValueError, match="outcome.mode"):
        release.build_release("1.0.0", "kuri:abc", outcome={"mode": "sell"})
    # a minimal release (no outcome) is legal; genre is open metadata
    assert "outcome" not in release.build_release("1.0.0", "kuri:abc")


def test_release_file_list_get_round_trip_and_wall(tmp_path):
    book, key = _book(tmp_path)
    release.file_release(book, release.build_release("1.0.0", "kuri:v1", outcome={"mode": "install"}),
                         key=key, signer="s")
    release.file_release(book, release.build_release("2.0.0", "kuri:v2", outcome={"mode": "install"}),
                         key=key, signer="s")
    versions = [r["version"] for r in release.list_releases(book, key=key)]
    assert versions == ["1.0.0", "2.0.0"]
    assert release.get_release(book, "2.0.0", key=key)["kuri"] == "kuri:v2"
    # tamper the outcome mode after build — the file-time wall catches it
    bad = release.build_release("3.0.0", "kuri:v3", outcome={"mode": "install"})
    bad["outcome"]["mode"] = "totally-real"
    with pytest.raises(ValueError):
        release.file_release(book, bad, key=key, signer="s")
