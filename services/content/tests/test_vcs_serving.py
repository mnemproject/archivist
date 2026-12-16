"""kilai slice 7, the serving layer (spec §6 + §13 item 8): the vcs media route
`GET /<book>/vcs/<ref>/<path>` — a branch head, a tag, or a HISTORICAL commit kuri resolved through
the book's anchored tree and served exactly like the worktree route (stored bytes; sealed stays
sealed; same listener gate in front). The point: stable branch/snapshot permalinks."""
import pytest

from content.archiver import Archiver
from content.crypto import generate_key
from content.gitbook import GitBook, VcsIndex
from content.serving import ContentServer, NotFound, SourceOffline
from content.store import ContentStore, LocalDirBackend
from content.treebook import TreeBook, TreeIndex

T0 = "2026-07-04T00:00:00Z"
T1 = "2026-07-04T01:00:00Z"
AUTHOR = {"address": "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY", "authored_at": T0}


class _FakeMnembook:
    def add_arikuri(self, kuri, channel_id, *, signer):
        pass


@pytest.fixture()
def key():
    return generate_key()


@pytest.fixture()
def rig(tmp_path, key):
    """An initialized repo book + the ContentServer wired the two-book-serving way, plus a VcsIndex."""
    book = TreeBook(Archiver(ContentStore(LocalDirBackend(tmp_path)), _FakeMnembook()),
                    channel_id=7, book_uuid="RB")
    g = GitBook(book, key=key)
    g.init(key=key, signer="s")
    books = {"RB": book}
    server = ContentServer(lambda b: books[b].store, TreeIndex(books), vcs=VcsIndex(books))
    return g, server


def _write(g, branch, rel, data, key):
    g.book.file(f"/worktrees/{branch}{rel}", data, key=key, signer="s")


def test_vcs_permalink_round_trips_branch_tag_and_commit(rig):
    _, server = rig
    for ref in ("main", "tags/v1.0", "blake3://" + "ab" * 32):
        url = server.vcs_permalink("RB", ref, "/docs/a.txt")
        rendered = ref.split("://", 1)[1] if ref.startswith("blake3://") else ref
        assert url == f"http://localhost:8066/RB/vcs/{rendered}/docs/a.txt"
        assert server.parse_vcs_permalink(url) == ("RB", rendered, "docs/a.txt")
    with pytest.raises(NotFound):
        server.parse_vcs_permalink("http://localhost:8066/RB/objects/docs/a.txt")
    with pytest.raises(NotFound):
        server.parse_vcs_permalink("http://localhost:8066/RB/vcs/main")   # ref but no path


def test_branch_route_serves_the_same_bytes_as_the_worktree_route(rig, key):
    """The vcs route adds a RESOLVER, not a byte surface: same leaf, same stored (sealed) bytes."""
    g, server = rig
    _write(g, "main", "/docs/a.txt", b"alpha", key)
    g.commit("main", "c1", author=AUTHOR, committed_at=T0)
    via_vcs = server.serve_vcs("RB", "main", "docs/a.txt")
    via_worktree = server.serve("RB", "worktrees/main/docs/a.txt")
    assert via_vcs == via_worktree
    assert via_vcs != b"alpha"                       # sealed stays sealed — no unseal in the gateway
    assert g.read("main", "/docs/a.txt", key=key) == b"alpha"   # the read boundary unseals


def test_historical_commit_permalink_serves_the_old_snapshot_forever(rig, key):
    """THE point of the route: a commit-kuri ref (bare hex in the URL) is a stable snapshot
    permalink — the branch moves on, the URL keeps serving the old bytes."""
    g, server = rig
    _write(g, "main", "/docs/a.txt", b"version one", key)
    c1 = g.commit("main", "c1", author=AUTHOR, committed_at=T0)
    old_bytes = server.serve_vcs("RB", "main", "docs/a.txt")

    url = server.vcs_permalink("RB", c1, "docs/a.txt")           # minted while c1 was the tip
    _write(g, "main", "/docs/a.txt", b"version two", key)
    g.commit("main", "c2", author=AUTHOR, committed_at=T1)

    assert server.serve_vcs("RB", "main", "docs/a.txt") != old_bytes   # the branch moved
    book, ref, path = server.parse_vcs_permalink(url)                  # the permalink did not
    assert server.serve_vcs(book, ref, path) == old_bytes
    assert server.serve_vcs("RB", c1, "docs/a.txt") == old_bytes       # full kuri form too


def test_tag_route_serves_the_tagged_snapshot(rig, key):
    g, server = rig
    _write(g, "main", "/docs/a.txt", b"release", key)
    c1 = g.commit("main", "c1", author=AUTHOR, committed_at=T0)
    g.tag("v1.0", "main")
    pinned = server.serve_vcs("RB", "tags/v1.0", "docs/a.txt")
    _write(g, "main", "/docs/a.txt", b"post-release", key)
    g.commit("main", "c2", author=AUTHOR, committed_at=T1)
    assert server.serve_vcs("RB", "tags/v1.0", "docs/a.txt") == pinned
    assert server.serve_vcs("RB", c1, "docs/a.txt") == pinned


def test_unknown_ref_path_book_or_unwired_vcs_raise_notfound(rig, key, tmp_path):
    g, server = rig
    _write(g, "main", "/docs/a.txt", b"alpha", key)
    g.commit("main", "c1", author=AUTHOR, committed_at=T0)
    with pytest.raises(NotFound):
        server.serve_vcs("RB", "no-such-branch", "docs/a.txt")
    with pytest.raises(NotFound):
        server.serve_vcs("RB", "tags/no-such-tag", "docs/a.txt")
    with pytest.raises(NotFound):
        server.serve_vcs("RB", "main", "docs/missing.txt")
    with pytest.raises(NotFound):
        server.serve_vcs("NO-SUCH-BOOK", "main", "docs/a.txt")
    with pytest.raises(NotFound):
        server.serve_vcs("RB", "ab" * 32, "docs/a.txt")      # a commit kuri the store never held
    bare = ContentServer(g.book.store, TreeIndex({"RB": g.book}))    # no vcs resolver wired
    with pytest.raises(NotFound):
        bare.serve_vcs("RB", "main", "docs/a.txt")


def test_resolved_but_unheld_leaf_is_indexed_but_offline(rig, key, tmp_path):
    """Same deep-archive semantics as the worktree route: the ref resolves (the tree knows the
    kuri) but the bytes aren't in the serving store → SourceOffline, not a plain 404."""
    g, server = rig
    _write(g, "main", "/docs/a.txt", b"alpha", key)
    g.commit("main", "c1", author=AUTHOR, committed_at=T0)
    leaf_kuri = server.resolve_vcs("RB", "main", "docs/a.txt")
    # a gateway whose per-book store lacks the leaf bytes, resolving through the same tree
    class _TreeOnlyStore:
        def has(self, kuri): return False
        def get(self, kuri): raise AssertionError("unreached")
    shelved = ContentServer(lambda b: _TreeOnlyStore(), TreeIndex({"RB": g.book}), vcs=server.vcs)
    with pytest.raises(SourceOffline) as exc:
        shelved.serve_vcs("RB", "main", "docs/a.txt")
    assert exc.value.kuri == leaf_kuri
