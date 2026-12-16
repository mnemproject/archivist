"""C6: end-to-end — an index channel of shortcuts serving a content channel; offline -> SourceOffline.

Wires the real ContentServer (per-book store factory + TreeIndex) across two channels and exercises the
two serving surfaces: objects/<path> returns the leaf yObj (the client reads its source.ypath), then
files/<...> returns the bytes from the content channel. Shelving the content channel leaves the catalog
browseable but byte reads return SourceOffline (the deep-archive read result), naming the content book.
"""
import json

import pytest

from content.archiver import Archiver
from content.crypto import generate_key
from content.files import files_path, parse_ypath
from content.index_channel import build_index
from content.leaf import is_shortcut
from content import navigate
from content.serving import ContentServer, SourceOffline
from content.store import ContentStore, LocalDirBackend
from content.treebook import TreeBook, TreeIndex


class FakeMnembook:
    def __init__(self): self.filed = []
    def add_arikuri(self, kuri, channel_id, *, signer): self.filed.append((kuri, channel_id, signer))
    def list_arikuris(self, channel_id): return sorted(k for k, c, _ in self.filed if c == channel_id)


def _book(tmp_path, name, book_uuid, channel_id):
    return TreeBook(Archiver(ContentStore(LocalDirBackend(tmp_path / name)), FakeMnembook()),
                    channel_id=channel_id, book_uuid=book_uuid)


def _setup(tmp_path):
    content = _book(tmp_path, "content", "CONTENT", 1)
    key = generate_key()
    content.ingest("/2019/wedding/ceremony.mp4", b"the ceremony video", key=key, signer="s",
                   mime_type="application/octet-stream")
    index = _book(tmp_path, "index", "CATALOG", 2)
    build_index(content, index)
    return content, index, key


def test_is_shortcut_detects_cross_channel_leaves(tmp_path):
    content, index, _key = _setup(tmp_path)
    idx_leaf = json.loads(index.store.get(index.resolve("/2019/wedding/ceremony.mp4")))
    con_leaf = json.loads(content.store.get(content.resolve("/2019/wedding/ceremony.mp4")))
    assert is_shortcut(idx_leaf, "CATALOG") is True     # in the index, ypath names CONTENT -> shortcut
    assert is_shortcut(con_leaf, "CONTENT") is False    # in its home channel -> native


def test_serve_index_objects_then_content_files(tmp_path):
    content, index, _key = _setup(tmp_path)
    books = {"CONTENT": content, "CATALOG": index}
    stores = {"CONTENT": content.store, "CATALOG": index.store}
    server = ContentServer(lambda b: stores[b], TreeIndex(books))

    # objects/ on the index returns the leaf yObj (JSON); the client reads source.ypath
    leaf_bytes = server.serve("CATALOG", "2019/wedding/ceremony.mp4")
    leaf = json.loads(leaf_bytes)
    target_book, content_kuri = parse_ypath(leaf["source"]["ypath"])
    assert target_book == "CONTENT"

    # files/ on the named content book returns the bytes (verbatim serve-by-kuri)
    served = server.serve(target_book, files_path(content_kuri))
    assert served == content.store.get(content_kuri)    # the sealed bytes, from the content channel


def test_content_channel_shelved_catalog_browses_bytes_offline(tmp_path):
    content, index, _key = _setup(tmp_path)
    # the catalog (index store) stays online; the content channel's store is shelved (empty stand-in)
    empty = ContentStore(LocalDirBackend(tmp_path / "shelved"))
    stores = {"CONTENT": empty, "CATALOG": index.store}
    server = ContentServer(lambda b: stores[b], TreeIndex({"CONTENT": content, "CATALOG": index}))

    # browsing the catalog still works (structure is in the always-online index)
    listing = navigate.list_folder(index.store, index.root_kuri, "/2019/wedding")
    assert [c.label for c in listing] == ["/2019/wedding/ceremony.mp4"]

    # but the bytes are offline -> SourceOffline naming the content book
    leaf = json.loads(server.serve("CATALOG", "2019/wedding/ceremony.mp4"))
    _book_uuid, content_kuri = parse_ypath(leaf["source"]["ypath"])
    with pytest.raises(SourceOffline) as exc:
        server.serve("CONTENT", files_path(content_kuri))
    assert exc.value.kuri == content_kuri
