"""D: fixity sweep + self-heal — detect rot (missing/corrupt) and repair from a healthy replica."""
import json

from content.archiver import Archiver
from content.cascade import Leaf, cascade
from content.crypto import generate_key
from content.files import parse_ypath
from content.fixity import book_manifest, heal, scan
from content.replicate import copy_missing, sync_tree, tree_closure
from content.store import ContentStore, LocalDirBackend, kuri_parts
from content.treebook import TreeBook


class _FakeMnembook:
    def __init__(self): self.filed = []
    def add_arikuri(self, kuri, channel_id, *, signer): self.filed.append((kuri, channel_id, signer))
    def list_arikuris(self, channel_id): return sorted(k for k, c, _ in self.filed if c == channel_id)


def _store(p):
    return ContentStore(LocalDirBackend(p))


def _book_with_leaves(store):
    """A tiny tree: two leaf blobs under folders, rolled to a root. Returns (root_kuri, [leaf_kuris])."""
    a = store.put(b"sealed blob A")
    b = store.put(b"sealed blob B")
    root = cascade([Leaf("/x/a.dat", a, size=1), Leaf("/y/b.dat", b, size=1)], store).root_kuri
    return root, [a, b]


def _corrupt_on_disk(store, kuri):
    """Overwrite a blob's bytes with garbage so it no longer hashes to its kuri (simulated bit-rot)."""
    schema, digest = kuri_parts(kuri)
    p = store.backend.root / schema / digest[:2] / digest[2:4] / digest
    p.write_bytes(b"rotted garbage")


def test_scan_clean_book_finds_nothing(tmp_path):
    store = _store(tmp_path / "s")
    root, _ = _book_with_leaves(store)
    assert scan(store, book_manifest(store, root_kuri=root)) == set()


def test_heal_repairs_a_corrupt_blob_from_a_replica(tmp_path):
    primary = _store(tmp_path / "primary")
    root, [a, _b] = _book_with_leaves(primary)
    replica = _store(tmp_path / "replica")
    sync_tree(primary, replica, root)                 # a full healthy replica
    expected = book_manifest(replica, root_kuri=root)  # manifest from the intact source

    _corrupt_on_disk(primary, a)
    assert a in scan(primary, expected)               # detected as rot

    report = heal(primary, [replica], root_kuri=root)
    assert report.healthy and report.repaired == [a]
    assert scan(primary, expected) == set()           # clean again
    assert primary.get(a) == b"sealed blob A"          # the real bytes are back


def test_heal_restores_a_missing_blob(tmp_path):
    primary = _store(tmp_path / "primary")
    root, [a, _b] = _book_with_leaves(primary)
    replica = _store(tmp_path / "replica")
    sync_tree(primary, replica, root)

    primary.delete(a)                                  # blob lost entirely
    report = heal(primary, [replica], root_kuri=root)
    assert report.healthy and report.repaired == [a]


def test_unrepairable_when_no_replica_has_it(tmp_path):
    primary = _store(tmp_path / "primary")
    root, [a, _b] = _book_with_leaves(primary)
    empty_replica = _store(tmp_path / "empty")

    _corrupt_on_disk(primary, a)
    report = heal(primary, [empty_replica], root_kuri=root)
    assert not report.healthy
    assert report.unrepairable == [a] and report.corrupt == [a]


def test_content_aware_manifest_covers_ingest_source_bytes(tmp_path):
    """The key fix: in the ingest model the leaf->sealed-bytes link is source.ypath (a string), NOT a
    Merkle child, so the bytes are OUTSIDE the tree closure. A content-aware manifest (home_book_uuid)
    must pull them in, or fixity/replication would call a book 'complete' while missing the media."""
    content = TreeBook(Archiver(ContentStore(LocalDirBackend(tmp_path / "c")), _FakeMnembook()),
                       channel_id=1, book_uuid="CONTENT")
    key = generate_key()
    content.ingest("/a.mp4", b"video bytes", key=key, signer="s", mime_type="application/octet-stream")
    root = content.root_kuri
    _b, content_kuri = parse_ypath(json.loads(content.store.get(content.resolve("/a.mp4")))["source"]["ypath"])

    assert content_kuri not in book_manifest(content.store, root_kuri=root)                       # structure-only MISSES it
    assert content_kuri in book_manifest(content.store, root_kuri=root, home_book_uuid="CONTENT")  # content-aware HAS it


def test_heal_restores_corrupt_ingest_content_bytes(tmp_path):
    content = TreeBook(Archiver(ContentStore(LocalDirBackend(tmp_path / "c")), _FakeMnembook()),
                       channel_id=1, book_uuid="CONTENT")
    key = generate_key()
    content.ingest("/a.mp4", b"video bytes", key=key, signer="s", mime_type="application/octet-stream")
    root = content.root_kuri
    _b, content_kuri = parse_ypath(json.loads(content.store.get(content.resolve("/a.mp4")))["source"]["ypath"])

    # a COMPLETE replica = content-aware copy (structure + the ypath-linked sealed bytes)
    replica = ContentStore(LocalDirBackend(tmp_path / "r"))
    copy_missing(content.store, replica, book_manifest(content.store, root_kuri=root, home_book_uuid="CONTENT"))

    _corrupt_on_disk(content.store, content_kuri)        # rot the sealed media
    report = heal(content.store, [replica], root_kuri=root, home_book_uuid="CONTENT")
    assert report.healthy and content_kuri in report.repaired
    assert content.retrieve("/a.mp4", key=key) == b"video bytes"   # the media is recovered + unseals


def test_closure_is_the_manifest(tmp_path):
    # sanity: the manifest the sweep checks is the full root closure (folders + leaves)
    store = _store(tmp_path / "s")
    root, leaves = _book_with_leaves(store)
    closure = tree_closure(store, root)
    assert set(leaves) <= closure and root in closure
