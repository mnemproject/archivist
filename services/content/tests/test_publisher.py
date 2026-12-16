"""publisher — egress-gated, verifiable, remembered: the bundle re-hashes anywhere, EP-2 scrubs the
export (never the book), and the book ledgers every CID it ever set free."""
import json

import pytest

from content import publisher, timeline
from content.archiver import Archiver
from content.crypto import generate_key
from content.store import ContentStore, LocalDirBackend
from content.treebook import TreeBook

from _pngfix import tiny_png


class FakeMnembook:
    def add_arikuri(self, kuri, channel_id, *, signer):
        pass

    def list_arikuris(self, channel_id):
        return []


def _timeline_book(tmp_path):
    book = TreeBook(Archiver(ContentStore(LocalDirBackend(tmp_path)), FakeMnembook()),
                    channel_id=13, book_uuid="PUB")
    key = generate_key()
    timeline.start_timeline(book, yff_id=1, default_policy="MP-2", key=key, signer="s")
    timeline.post(book, [{"data": tiny_png(4, 2), "mime_type": "image/png"}],
                  posted_at="2026-07-01T10:00:00Z", caption="public someday", key=key, signer="s")
    return book, key


def test_export_is_verifiable_and_refuses_empty(tmp_path):
    book, key = _timeline_book(tmp_path)
    manifest, files = publisher.export_public_bundle(book, "/posts", key=key)
    assert publisher.verify_bundle(manifest, files)
    tampered = dict(files)
    first = next(iter(tampered))
    tampered[first] = tampered[first] + b"x"
    assert not publisher.verify_bundle(manifest, tampered)          # any byte moves, verification fails
    with pytest.raises(ValueError):
        publisher.export_public_bundle(book, "/nothing-here", key=key)
    with pytest.raises(ValueError):
        publisher.export_public_bundle(book, "/posts", key=key, policy="EP-9")   # closed vocab


def test_ep2_scrubs_the_export_never_the_book(tmp_path):
    book, key = _timeline_book(tmp_path)
    _m1, files1 = publisher.export_public_bundle(book, "/posts", key=key, policy="EP-1")
    _m2, files2 = publisher.export_public_bundle(book, "/posts", key=key, policy="EP-2")
    post1 = next(json.loads(v) for k, v in files1.items() if k.endswith("post.yobj"))
    post2 = next(json.loads(v) for k, v in files2.items() if k.endswith("post.yobj"))
    assert "kept_metadata" in post1["items"][0]                     # EP-1: as stored (MP-2 kept it)
    assert "kept_metadata" not in post2["items"][0]                 # EP-2: scrubbed from the EXPORT
    posts = timeline.read_timeline(book, key=key)
    assert "kept_metadata" in posts[0]["items"][0]                  # ...the BOOK is untouched


def test_publish_pins_and_ledgers_the_cid(tmp_path):
    book, key = _timeline_book(tmp_path)
    pinned = {}

    def pinner(manifest, files):
        assert publisher.verify_bundle(manifest, files)             # the pinner receives a whole bundle
        pinned["n"] = len(files)
        return "bafybeigdemo"

    pub = publisher.publish(book, "/posts", key=key, signer="s", published_at="2026-07-04T21:00:00Z",
                            pinner=pinner, policy="EP-2")
    assert pub["cid"] == "bafybeigdemo" and pub["entry_count"] == pinned["n"]
    ledger = publisher.list_publications(book, key=key)
    assert len(ledger) == 1 and ledger[0]["cid"] == "bafybeigdemo"
    assert ledger[0]["policy"] == "EP-2" and ledger[0]["bundle_root"].startswith("blake3://")

    def broken_pinner(manifest, files):
        return ""

    with pytest.raises(ValueError):                                 # no CID → nothing recorded
        publisher.publish(book, "/posts", key=key, signer="s", published_at="2026-07-04T22:00:00Z",
                          pinner=broken_pinner)
    assert len(publisher.list_publications(book, key=key)) == 1


def test_publish_rejects_a_short_published_at(tmp_path):
    book, key = _timeline_book(tmp_path)
    with pytest.raises(ValueError, match="full ISO"):
        publisher.publish(book, "/posts", key=key, signer="s", published_at="2026-07",
                          pinner=lambda m, f: "cid")
