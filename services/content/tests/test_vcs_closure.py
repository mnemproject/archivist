"""kilai: the vcs_closure rule (spec §10) — vcs_commit.tree_kuri crosses the Merkle boundary as a
string (the source.ypath trap class), so EVERY closure computation must follow it: replication,
streaming sync, GC reachability, and fixity all carry branch/historical snapshot trees, keylessly.
The trap these tests close: without the rule, a 'complete' replica silently drops every vtree —
history reads work at the source and break on the copy."""
import pytest

from content.archiver import Archiver
from content.crypto import generate_key
from content.fixity import book_manifest, heal, scan
from content.gitbook import GitBook
from content.merge import read_commit
from content.navigate import children
from content.push import sweep_orphans
from content.replicate import replicate, sync_tree, tree_closure
from content.store import ContentError, ContentStore, LocalDirBackend
from content.treebook import TreeBook

T0 = "2026-07-04T00:00:00Z"
AUTHOR = {"address": "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY", "authored_at": T0}


class _FakeMnembook:
    def add_arikuri(self, kuri, channel_id, *, signer):
        pass


@pytest.fixture()
def key():
    return generate_key()


@pytest.fixture()
def repo(tmp_path, key):
    """A kilai repo with HISTORY: /a.txt v1 is committed then overwritten, so v1's sealed bytes and
    vtree are reachable ONLY via the first commit's tree_kuri — the exact shape the rule protects."""
    book = TreeBook(Archiver(ContentStore(LocalDirBackend(tmp_path / "src")), _FakeMnembook()),
                    channel_id=7, book_uuid="RB")
    g = GitBook(book, key=key)
    g.init(key=key, signer="s")
    book.file("/worktrees/main/a.txt", b"version one", key=key, signer="s")
    c1 = g.commit("main", "c1", author=AUTHOR, committed_at=T0)
    book.file("/worktrees/main/a.txt", b"version two", key=key, signer="s")
    g.commit("main", "c2", author=AUTHOR, committed_at=T0)
    return g, c1


def test_tree_closure_follows_commit_tree_kuris(repo):
    g, c1 = repo
    closure = tree_closure(g.store, g.book.root_kuri)
    old = read_commit(g.store, c1)
    assert old["tree_kuri"] in closure                       # the historical vtree root...
    (old_leaf,) = [c.kuri for c in children(g.store, old["tree_kuri"])]
    assert old_leaf in closure                               # ...and the superseded sealed bytes


def test_replica_can_read_history(repo, key, tmp_path):
    """THE assurance: replicate → load the root on the copy → read content that exists only in a
    historical snapshot. Fails without the §10 rule (the vtree never crossed)."""
    g, c1 = repo
    dest = ContentStore(LocalDirBackend(tmp_path / "dest"))
    report = replicate(g.store, dest, root_kuri=g.book.root_kuri)
    assert report.complete

    mirror = TreeBook(Archiver(dest, _FakeMnembook()), channel_id=7, book_uuid="RB")
    mirror.load(g.book.root_kuri)
    g2 = GitBook(mirror, key=key)
    assert g2.read("main", "/a.txt", key=key) == b"version two"
    assert g2.read(c1, "/a.txt", key=key) == b"version one"  # history intact on the replica


def test_sync_tree_ports_vtrees_and_resumes(repo, key, tmp_path):
    g, c1 = repo
    dest = ContentStore(LocalDirBackend(tmp_path / "dest"))
    sync_tree(g.store, dest, g.book.root_kuri)
    assert dest.has(read_commit(g.store, c1)["tree_kuri"])   # the historical snapshot crossed

    again = sync_tree(g.store, dest, g.book.root_kuri)       # re-run: pure prune (the resume)
    assert again.copied == 0 and again.pruned >= 1

    mirror = TreeBook(Archiver(dest, _FakeMnembook()), channel_id=7, book_uuid="RB")
    mirror.load(g.book.root_kuri)
    assert GitBook(mirror, key=key).read(c1, "/a.txt", key=key) == b"version one"


def test_sweep_orphans_protects_vtrees(repo):
    """GC reachability rides the same closure: a historical vtree node is REACHABLE (via the filed
    commit's tree_kuri), so it is never swept — /repo/commits/ append-only means nothing a commit
    reaches is ever an orphan."""
    g, c1 = repo
    old_tree = read_commit(g.store, c1)["tree_kuri"]
    survivors = sweep_orphans(g.store, [g.book.root_kuri], candidates=[old_tree])
    assert survivors == [] and g.store.has(old_tree)


def test_fixity_detects_and_heals_a_rotted_vtree(repo, key, tmp_path):
    g, c1 = repo
    dest = ContentStore(LocalDirBackend(tmp_path / "dest"))
    replicate(g.store, dest, root_kuri=g.book.root_kuri)

    old_tree = read_commit(g.store, c1)["tree_kuri"]
    dest.delete(old_tree)                                    # rot: the historical vtree root is gone
    expected = book_manifest(g.store, root_kuri=g.book.root_kuri)
    assert old_tree in expected                              # the manifest KNOWS about it (the rule)
    assert scan(dest, expected) == {old_tree}                # ...so the sweep finds the rot

    report = heal(dest, [g.store], root_kuri=g.book.root_kuri)
    assert report.healthy and old_tree in report.repaired
    mirror = TreeBook(Archiver(dest, _FakeMnembook()), channel_id=7, book_uuid="RB")
    mirror.load(g.book.root_kuri)
    assert GitBook(mirror, key=key).read(c1, "/a.txt", key=key) == b"version one"


def test_non_kilai_books_are_unaffected(tmp_path, key):
    """The rule is a no-op for ordinary books: no vcs_commit leaves ⇒ the closure is exactly the
    tree walk it always was."""
    book = TreeBook(Archiver(ContentStore(LocalDirBackend(tmp_path / "src")), _FakeMnembook()),
                    channel_id=7, book_uuid="B")
    book.file("/docs/a.txt", b"plain", key=key, signer="s")
    dest = ContentStore(LocalDirBackend(tmp_path / "dest"))
    assert replicate(book.store, dest, root_kuri=book.root_kuri).complete
    with pytest.raises(ContentError):
        tree_closure(book.store, "blake3://" + "00" * 32)    # unknown root still raises