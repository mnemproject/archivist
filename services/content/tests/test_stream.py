"""stream — the live sibling of publisher/timeline: a stream is a book, each session an honest
ledger yObj. Segments are content-addressed kuris (not stored here); the session record is filed
live and finalized at stop, date-sharded (YFF-3), and validates against its book-local schema."""
import pytest

from content import publisher, stream
from content.archiver import Archiver
from content.crypto import generate_key
from content.store import ContentStore, LocalDirBackend
from content.treebook import TreeBook


class FakeMnembook:
    def add_arikuri(self, kuri, channel_id, *, signer):
        pass

    def list_arikuris(self, channel_id):
        return []


def _stream_book(tmp_path):
    book = TreeBook(Archiver(ContentStore(LocalDirBackend(tmp_path)), FakeMnembook()),
                    channel_id=21, book_uuid="STREAM")
    key = generate_key()
    stream.set_card(book, stream_id="kuri-sessions", title="kuri sessions",
                    niche="coding", tagline="watch me build mnem", key=key, signer="s")
    return book, key


def _segs(n):
    return [{"seq": i, "duration": 4.0, "kuri": f"blake3://{i:064x}",
             "path": f"seg-{i:05d}.ts"} for i in range(n)]


def test_ep3_is_a_registered_egress_policy():
    assert "EP-3" in publisher.EGRESS_POLICIES
    assert stream.LIVE_STREAM_POLICY == "EP-3"


def test_card_is_a_singleton_and_readable(tmp_path):
    book, key = _stream_book(tmp_path)
    card = stream.read_card(book, key=key)
    assert card["stream_id"] == "kuri-sessions" and card["niche"] == "coding"
    # re-set overwrites the singleton, does not append
    stream.set_card(book, stream_id="kuri-sessions", title="kuri sessions v2", key=key, signer="s")
    assert stream.read_card(book, key=key)["title"] == "kuri sessions v2"


def test_open_files_a_live_ledger_then_finalize_seals_segments(tmp_path):
    book, key = _stream_book(tmp_path)
    opened = stream.open_session(book, started_at="2026-07-05T09:00:00Z", title="build the ingest",
                                 resolution={"width": 1920, "height": 1080}, bitrate_kbps=2500,
                                 key=key, signer="s")
    sid = opened["session_id"]
    # honest ledger exists from go-live — even before any stop
    live = stream.get_session(book, sid, key=key)
    assert live["status"] == "live" and live["policy"] == "EP-3" and live["stream_format"] == "hls"
    assert "segments" not in live and live["stream_id"] == "kuri-sessions"

    fin = stream.finalize_session(book, sid, segments=_segs(3),
                                  ended_at="2026-07-05T09:10:00Z", key=key, signer="s")
    ended = stream.get_session(book, sid, key=key)
    assert ended["status"] == "ended" and ended["segment_count"] == 3
    assert [s["seq"] for s in ended["segments"]] == [0, 1, 2]
    assert ended["duration_seconds"] == 600.0                         # 10 minutes
    assert ended["resolution"]["width"] == 1920 and ended["bitrate_kbps"] == 2500
    assert fin["session"]["ended_at"] == "2026-07-05T09:10:00Z"


def test_session_is_date_sharded_yff3(tmp_path):
    book, key = _stream_book(tmp_path)
    opened = stream.open_session(book, started_at="2026-07-05T09:00:00Z", key=key, signer="s")
    assert opened["path"].startswith("/streams/2026-07/05/")
    assert opened["path"].endswith("/stream_session.yobj")
    # the shard is a pure function of the id — finalize needs only the id
    assert stream._session_path(opened["session_id"]) == opened["path"]


def test_read_sessions_orders_by_started_at(tmp_path):
    book, key = _stream_book(tmp_path)
    a = stream.open_session(book, started_at="2026-07-04T20:00:00Z", key=key, signer="s")
    b = stream.open_session(book, started_at="2026-07-05T08:00:00Z", key=key, signer="s")
    sessions = stream.read_sessions(book, key=key)
    assert [s["name"] for s in sessions] == [b["session_id"], a["session_id"]]   # newest first
    oldest = stream.read_sessions(book, key=key, newest_first=False)
    assert oldest[0]["name"] == a["session_id"]


def test_finalize_unknown_session_raises(tmp_path):
    book, key = _stream_book(tmp_path)
    with pytest.raises(ValueError):
        stream.finalize_session(book, "20260101T000000Z-deadbeef", segments=_segs(1),
                                key=key, signer="s")


def test_malformed_custom_session_id_refused(tmp_path):
    book, key = _stream_book(tmp_path)
    # an arbitrary id would slice into a garbage/empty shard path — refuse it up front
    # (an empty/None session_id is not a "custom id" — it means auto-generate, tested elsewhere)
    for bad in ("my-stream", "live", "2026-07-05", "20260705T090000Z-nothex!"):
        with pytest.raises(ValueError):
            stream.open_session(book, started_at="2026-07-05T09:00:00Z", session_id=bad,
                                key=key, signer="s")


def test_finalize_is_not_repeatable_once_ended(tmp_path):
    book, key = _stream_book(tmp_path)
    opened = stream.open_session(book, started_at="2026-07-05T09:00:00Z", key=key, signer="s")
    sid = opened["session_id"]
    stream.finalize_session(book, sid, segments=_segs(3), ended_at="2026-07-05T09:10:00Z",
                            key=key, signer="s")
    # the ended record is immutable posterity — a stale re-run must not rewrite it (shorter/newer)
    with pytest.raises(ValueError):
        stream.finalize_session(book, sid, segments=_segs(1), ended_at="2026-07-05T09:20:00Z",
                                key=key, signer="s")
    assert stream.get_session(book, sid, key=key)["segment_count"] == 3   # unchanged


def test_open_without_card_raises(tmp_path):
    book = TreeBook(Archiver(ContentStore(LocalDirBackend(tmp_path)), FakeMnembook()),
                    channel_id=22, book_uuid="NOCARD")
    key = generate_key()
    with pytest.raises(ValueError):
        stream.open_session(book, started_at="2026-07-05T09:00:00Z", key=key, signer="s")


def test_bad_policy_refused(tmp_path):
    book, key = _stream_book(tmp_path)
    with pytest.raises(ValueError):
        stream.open_session(book, started_at="2026-07-05T09:00:00Z", policy="EP-9",
                            key=key, signer="s")


def test_viewer_page_is_self_contained_and_embeds_the_url():
    html = stream.viewer_page("https://stream.example/BK/stream/s1/live.m3u8", title="kuri <sessions>")
    assert html.startswith("<!doctype html>")
    assert "https://stream.example/BK/stream/s1/live.m3u8" in html
    assert "application/vnd.apple.mpegurl" in html          # native HLS branch
    assert "hls.js" in html                                 # fallback branch
    assert "kuri &lt;sessions&gt;" in html and "<sessions>" not in html   # title escaped
