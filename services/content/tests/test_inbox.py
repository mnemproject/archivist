"""The generic ingest spool — default filer files items at their OWN paths (any book, no timeline
required), envelopes dispatch by filer (closed vocab checked at DRAIN), one bad envelope never
blocks the queue, and pre-generalization timeline envelopes still drain."""
import json
import os

import pytest

from content import inbox, timeline
from content.archiver import Archiver
from content.crypto import generate_key
from content.store import ContentStore, LocalDirBackend
from content.treebook import TreeBook

from _pngfix import tiny_png


class FakeMnembook:
    def __init__(self):
        self.filed = []

    def add_arikuri(self, kuri, channel_id, *, signer):
        self.filed.append((kuri, channel_id, signer))

    def list_arikuris(self, channel_id):
        return sorted(k for k, c, _ in self.filed if c == channel_id)


def _book(tmp_path, *, with_timeline=False, book_uuid="GBK", store="store", channel_id=7):
    b = TreeBook(Archiver(ContentStore(LocalDirBackend(tmp_path / store)), FakeMnembook()),
                 channel_id=channel_id, book_uuid=book_uuid)
    key = generate_key()
    if with_timeline:
        timeline.start_timeline(b, yff_id=1, default_policy="MP-1", key=key, signer="s")
    return b, key


def test_default_filer_files_items_at_their_paths(tmp_path):
    """A PLAIN book (no timeline manifest) takes generic uploads — the whole point."""
    spool = inbox.Spool(str(tmp_path / "spool"))
    book, key = _book(tmp_path)
    t = spool.submit([{"data": tiny_png(4, 2), "mime_type": "image/png", "path": "/field/a.png"},
                      {"data": b"plain notes", "mime_type": "text/plain", "path": "/field/notes.txt"}],
                     filer="default", now=1_780_000_000)
    results = inbox.process_pending(spool, book, key=key, signer="s")
    assert [r["status"] for r in results] == ["done"]
    assert results[0]["paths"] == ["/field/a.png", "/field/notes.txt"]
    assert spool.status(t)["status"] == "done" and spool.status(t)["root_kuri"] == book.root_kuri
    assert {p for p, _ in book.walk()} >= {"/field/a.png", "/field/notes.txt"}


def test_default_filer_requires_a_path_and_fails_settle_keeps_bytes(tmp_path):
    spool = inbox.Spool(str(tmp_path / "spool"))
    book, key = _book(tmp_path)
    t = spool.submit([{"data": b"x", "mime_type": "text/plain"}], filer="default", now=1_780_000_000)
    (r,) = inbox.process_pending(spool, book, key=key, signer="s")
    assert r["status"] == "failed" and "path" in r["error"]
    # bytes kept for retry
    fails = os.path.join(spool.root, "pending")
    assert any(n.endswith(".d") for s in os.listdir(fails) for n in os.listdir(os.path.join(fails, s)))


def test_unknown_filer_settles_failed_and_never_blocks(tmp_path):
    """The x:enum wall: the filer vocabulary is enforced at DRAIN time, per envelope."""
    spool = inbox.Spool(str(tmp_path / "spool"))
    book, key = _book(tmp_path)
    bad = spool.submit([{"data": b"x", "mime_type": "text/plain", "path": "/a.txt"}],
                       filer="mystery", now=1_780_000_000)
    good = spool.submit([{"data": b"y", "mime_type": "text/plain", "path": "/b.txt"}],
                        filer="default", now=1_780_000_100)
    by = {r["ticket"]: r for r in inbox.process_pending(spool, book, key=key, signer="s")}
    assert by[bad]["status"] == "failed" and "unknown filer" in by[bad]["error"]
    assert by[good]["status"] == "done"


def test_mixed_spool_dispatches_per_envelope(tmp_path):
    """default + timeline envelopes drain from ONE spool into ONE book, each via its filer."""
    spool = inbox.Spool(str(tmp_path / "spool"))
    book, key = _book(tmp_path, with_timeline=True)
    g = spool.submit([{"data": b"doc", "mime_type": "text/plain", "path": "/docs/d.txt"}],
                     filer="default", now=1_780_000_000)
    p = spool.submit([{"data": tiny_png(4, 2), "mime_type": "image/png", "alt": "a"}],
                     filer="timeline", params={"posted_at": "2026-07-01T10:00:00Z", "caption": "hi"},
                     now=1_780_000_100)
    by = {r["ticket"]: r for r in inbox.process_pending(spool, book, key=key, signer="s")}
    assert by[g]["status"] == "done" and by[g]["path"] == "/docs/d.txt"
    assert by[p]["status"] == "done" and by[p]["path"].endswith("/post.yobj")
    assert by[p]["posted_at"] == "2026-07-01T10:00:00Z"


def test_pre_generalization_timeline_envelope_still_drains(tmp_path):
    """A live spool written by the OLD timeline_inbox ({post, photos}) drains across the upgrade."""
    spool = inbox.Spool(str(tmp_path / "spool"))
    book, key = _book(tmp_path, with_timeline=True)
    # hand-write an old-shape envelope the way the old submit did
    shard = os.path.join(spool.root, "pending", "W2943")
    d = os.path.join(shard, "oldticket.d")
    os.makedirs(d)
    with open(os.path.join(d, "0.bin"), "wb") as fh:
        fh.write(tiny_png(4, 2))
    env = {"ticket": "oldticket", "post": {"posted_at": "2026-07-01T10:00:00Z"},
           "photos": [{"file": os.path.join(d, "0.bin"), "mime_type": "image/png"}]}
    with open(os.path.join(shard, "oldticket.json"), "w") as fh:
        json.dump(env, fh)
    (r,) = inbox.process_pending(spool, book, key=key, signer="s")
    assert r["status"] == "done" and r["path"].endswith("/post.yobj")


def test_spool_is_relocatable_refs_are_relative(tmp_path):
    """A spool mirrored/moved to another machine (the remote-drain flow) must drain from its NEW
    location — refs are relative to the spool root, never absolute paths of the writing host."""
    import shutil
    spool = inbox.Spool(str(tmp_path / "spool"))
    book, key = _book(tmp_path)
    t = spool.submit([{"data": b"remote bytes", "mime_type": "text/plain", "path": "/r.txt"}],
                     filer="default", now=1_780_000_000)
    shutil.move(str(tmp_path / "spool"), str(tmp_path / "mirrored-spool"))   # "rsync to the custodian"
    moved = inbox.Spool(str(tmp_path / "mirrored-spool"))
    (r,) = inbox.process_pending(moved, book, key=key, signer="s")
    assert r["ticket"] == t and r["status"] == "done" and r["path"] == "/r.txt"


def test_book_scoped_drain_files_each_books_envelopes_into_its_own_book(tmp_path):
    """ONE deployment spool, TWO books that both accept ingress: draining book A must file ONLY A's
    envelopes (B's stay pending for B's own drain), and vice-versa — no cross-book misfiling."""
    spool = inbox.Spool(str(tmp_path / "spool"))
    book_a, key_a = _book(tmp_path, book_uuid="BOOK_A", store="store_a")
    book_b, key_b = _book(tmp_path, book_uuid="BOOK_B", store="store_b")
    ta = spool.submit([{"data": b"a", "mime_type": "text/plain", "path": "/a/doc.txt"}],
                      filer="default", book_uuid="BOOK_A", now=1_780_000_000)
    tb = spool.submit([{"data": b"b", "mime_type": "text/plain", "path": "/b/doc.txt"}],
                      filer="default", book_uuid="BOOK_B", now=1_780_000_100)

    # Drain A scoped to BOOK_A: only A's envelope files; B's is left PENDING (skipped, not misfiled).
    ra = inbox.process_pending(spool, book_a, key=key_a, signer="s", book_uuid="BOOK_A")
    assert [r["ticket"] for r in ra] == [ta] and ra[0]["status"] == "done"
    assert {p for p, _ in book_a.walk()} == {"/a/doc.txt"}     # B's path did NOT land in A
    assert spool.status(ta)["status"] == "done"
    assert spool.status(tb)["status"] == "pending"

    # Drain B scoped to BOOK_B: now B's envelope files into B.
    rb = inbox.process_pending(spool, book_b, key=key_b, signer="s", book_uuid="BOOK_B")
    assert [r["ticket"] for r in rb] == [tb] and rb[0]["status"] == "done"
    assert {p for p, _ in book_b.walk()} == {"/b/doc.txt"}
    assert spool.status(tb)["status"] == "done"


def test_untagged_envelope_drains_under_any_book_scope(tmp_path):
    """Backward-compat: a pre-tagging envelope (no book_uuid) is drained by whatever book runs — a
    scoped drain treats a missing tag as 'any', so live spools written before tagging still drain."""
    spool = inbox.Spool(str(tmp_path / "spool"))
    book, key = _book(tmp_path, book_uuid="BOOK_A")
    t = spool.submit([{"data": b"legacy", "mime_type": "text/plain", "path": "/legacy.txt"}],
                     filer="default", now=1_780_000_000)   # NO book_uuid tag
    (r,) = inbox.process_pending(spool, book, key=key, signer="s", book_uuid="BOOK_A")
    assert r["ticket"] == t and r["status"] == "done" and r["path"] == "/legacy.txt"


def test_unscoped_drain_files_every_book(tmp_path):
    """`book_uuid=None` (the `--all` / legacy shape) drains every envelope regardless of its tag."""
    spool = inbox.Spool(str(tmp_path / "spool"))
    book, key = _book(tmp_path, book_uuid="BOOK_A")
    ta = spool.submit([{"data": b"a", "mime_type": "text/plain", "path": "/a.txt"}],
                      filer="default", book_uuid="BOOK_A", now=1_780_000_000)
    tb = spool.submit([{"data": b"b", "mime_type": "text/plain", "path": "/b.txt"}],
                      filer="default", book_uuid="BOOK_B", now=1_780_000_100)
    done = {r["ticket"] for r in inbox.process_pending(spool, book, key=key, signer="s")
            if r["status"] == "done"}
    assert done == {ta, tb}   # no scope → both file (into `book`, since that's what we handed it)


def test_submit_validates_items(tmp_path):
    spool = inbox.Spool(str(tmp_path / "spool"))
    with pytest.raises(ValueError):
        spool.submit([])
    with pytest.raises(ValueError):
        spool.submit([{"data": b"x"}])          # no mime_type
    with pytest.raises(ValueError):
        spool.submit([{"mime_type": "text/plain"}])   # no data
