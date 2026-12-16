"""The timeline inbox spool — publish-first submit/status, and the drain worker that turns spooled
envelopes into real timeline posts (one bad post settles to failed/ and never blocks the queue)."""
import os

import pytest

from content import timeline, timeline_inbox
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


def _book(tmp_path):
    b = TreeBook(Archiver(ContentStore(LocalDirBackend(tmp_path / "store")), FakeMnembook()),
                 channel_id=7, book_uuid="TLBK")
    key = generate_key()
    timeline.start_timeline(b, yff_id=1, default_policy="MP-1", key=key, signer="s")
    return b, key


def test_submit_is_crash_safe_and_status_answers(tmp_path):
    spool = timeline_inbox.Spool(str(tmp_path / "spool"))
    t = spool.submit({"posted_at": "2026-07-01T10:00:00Z"},
                     [{"data": tiny_png(), "mime_type": "image/png"}], now=1_780_000_000)
    assert spool.status(t) == {"ticket": t, "status": "pending"}
    assert spool.status("nope") == {"ticket": "nope", "status": "unknown"}
    # bytes-then-envelope: no stray temp envelope survives a completed submit
    pend = os.path.join(spool.root, "pending")
    assert not any(n.startswith(".") for s in os.listdir(pend) for n in os.listdir(os.path.join(pend, s)))
    with pytest.raises(ValueError):
        spool.submit({}, [])


def test_drain_files_posts_and_isolates_failures(tmp_path):
    spool = timeline_inbox.Spool(str(tmp_path / "spool"))
    book, key = _book(tmp_path)
    ok = spool.submit({"posted_at": "2026-07-01T10:00:00Z", "caption": "good"},
                      [{"data": tiny_png(4, 2), "mime_type": "image/png", "alt": "a"}], now=1_780_000_000)
    bad = spool.submit({"posted_at": "2026-07-01T11:00:00Z"},
                       [{"data": b"not an image", "mime_type": "image/png"}], now=1_780_000_100)
    ok2 = spool.submit({"posted_at": "2026-07-02T10:00:00Z", "caption": "also good"},
                       [{"data": tiny_png(4, 2), "mime_type": "image/png"}], now=1_780_000_200)

    results = timeline_inbox.process_pending(spool, book, key=key, signer="s")
    by = {r["ticket"]: r for r in results}
    assert by[ok]["status"] == "done" and by[ok]["path"].endswith("/post.yobj")
    assert by[bad]["status"] == "failed" and "Error" in by[bad]["error"]
    assert by[ok2]["status"] == "done"                       # the bad one didn't block the queue

    # the spool answers the device's poll from the settled records
    assert spool.status(ok)["status"] == "done"
    assert spool.status(bad)["status"] == "failed"
    assert spool.pending() == []                             # drained

    # ...and the posts are REALLY on the timeline (publish happened)
    posts = timeline.read_timeline(book, key=key)
    assert [p.get("caption") for p in posts] == ["also good", "good"]

    # failed bytes are KEPT for retry; done bytes are cleaned up
    pend_dirs = [d for s in os.listdir(os.path.join(spool.root, "pending"))
                 for d in os.listdir(os.path.join(spool.root, "pending", s))]
    assert any(d == f"{bad}.d" for d in pend_dirs)
    assert not any(d == f"{ok}.d" for d in pend_dirs)


def test_drain_respects_limit_and_is_resumable(tmp_path):
    spool = timeline_inbox.Spool(str(tmp_path / "spool"))
    book, key = _book(tmp_path)
    t1 = spool.submit({"posted_at": "2026-07-01T10:00:00Z"},
                      [{"data": tiny_png(4, 2), "mime_type": "image/png"}], now=1_780_000_000)
    t2 = spool.submit({"posted_at": "2026-07-01T11:00:00Z"},
                      [{"data": tiny_png(4, 2), "mime_type": "image/png"}], now=1_780_000_100)
    first = timeline_inbox.process_pending(spool, book, key=key, signer="s", limit=1)
    assert [r["ticket"] for r in first] == [t1]              # oldest first
    assert spool.status(t2)["status"] == "pending"
    second = timeline_inbox.process_pending(spool, book, key=key, signer="s")
    assert [r["ticket"] for r in second] == [t2]
