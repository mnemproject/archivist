"""C5: index channels — leaves are shortcuts (copies of a content channel's document yObjs)."""
import json

from content.archiver import Archiver
from content.crypto import generate_key
from content.index_channel import build_index, sync_index
from content.store import ContentStore, LocalDirBackend
from content.treebook import TreeBook


class FakeMnembook:
    def __init__(self): self.filed = []
    def add_arikuri(self, kuri, channel_id, *, signer): self.filed.append((kuri, channel_id, signer))
    def list_arikuris(self, channel_id): return sorted(k for k, c, _ in self.filed if c == channel_id)


def _book(tmp_path, name, book_uuid, channel_id):
    return TreeBook(Archiver(ContentStore(LocalDirBackend(tmp_path / name)), FakeMnembook()),
                    channel_id=channel_id, book_uuid=book_uuid)


def _content(tmp_path):
    content = _book(tmp_path, "content", "CONTENT", 1)
    key = generate_key()
    content.ingest("/2019/wedding/ceremony.mp4", b"video A", key=key, signer="s", mime_type="application/octet-stream")
    content.ingest("/photos/img001.jpg", b"image B", key=key, signer="s", mime_type="application/octet-stream")
    return content


def test_index_mirrors_paths_as_shortcuts(tmp_path):
    content = _content(tmp_path)
    index = _book(tmp_path, "index", "CATALOG", 2)
    build_index(content, index)
    # same logical paths appear in the index
    assert sorted(p for p, _ in index.walk()) == sorted(p for p, _ in content.walk())
    # each index leaf yObj is a shortcut: its source.ypath still names the CONTENT book
    from content.files import parse_ypath
    leaf = json.loads(index.store.get(index.resolve("/2019/wedding/ceremony.mp4")))
    book, _kuri = parse_ypath(leaf["source"]["ypath"])
    assert book == "CONTENT"           # points back at the content channel, not the index channel


def test_one_to_one_mirror_reproduces_the_content_root_kuri(tmp_path):
    """Content-addressing: identical leaf yObjs + identical structure -> identical tree -> same root."""
    content = _content(tmp_path)
    index = _book(tmp_path, "index", "CATALOG", 2)
    index_root = build_index(content, index)
    assert index_root == content.root_kuri


def test_index_holds_no_bulk_only_the_catalog(tmp_path):
    content = _content(tmp_path)
    index = _book(tmp_path, "index", "CATALOG", 2)
    build_index(content, index)
    # the index store holds folder yObjs + shortcut (document) yObjs, but NOT the sealed bulk blobs
    from content.files import parse_ypath
    for path, _ in index.walk():
        leaf = json.loads(index.store.get(index.resolve(path)))
        _book_uuid, content_kuri = parse_ypath(leaf["source"]["ypath"])
        assert not index.store.has(content_kuri)      # the bulk lives in the content channel only
        assert content.store.has(content_kuri)


def test_rebuild_after_content_change_converges(tmp_path):
    content = _content(tmp_path)
    index = _book(tmp_path, "index", "CATALOG", 2)
    build_index(content, index)
    content.ingest("/2020/newyear.mp4", b"video C", key=generate_key(), signer="s", mime_type="application/octet-stream")
    build_index(content, index)                        # re-mirror (the sync step for a live content channel)
    assert sorted(p for p, _ in index.walk()) == sorted(p for p, _ in content.walk())


def test_sync_index_live_converges_archived_is_noop(tmp_path):
    content = _content(tmp_path)
    index = _book(tmp_path, "index", "CATALOG", 2)
    sync_index(content, index, archived=False)         # live -> mirror
    snapshot = index.root_kuri
    # content changes, but it is now ARCHIVED (frozen) -> sync is a no-op, index stays the snapshot
    content.ingest("/late.mp4", b"video D", key=generate_key(), signer="s", mime_type="application/octet-stream")
    assert sync_index(content, index, archived=True) == snapshot
    assert index.root_kuri == snapshot
    # while LIVE, sync converges to the new content
    sync_index(content, index, archived=False)
    assert sorted(p for p, _ in index.walk()) == sorted(p for p, _ in content.walk())
