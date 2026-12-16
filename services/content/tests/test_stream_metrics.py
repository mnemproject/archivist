"""content.stream_metrics — rolling the stream_session ledger into a durable metrics yObj."""
from content import stream, stream_metrics as sm
from content.archiver import Archiver
from content.crypto import generate_key
from content.store import ContentStore, LocalDirBackend
from content.treebook import TreeBook


class _FakeMnembook:
    def __init__(self):
        self.filed = []

    def add_arikuri(self, kuri, channel_id, *, signer):
        self.filed.append((kuri, channel_id, signer))

    def list_arikuris(self, channel_id):
        return sorted(k for k, c, _ in self.filed if c == channel_id)


def _book(tmp_path):
    return TreeBook(Archiver(ContentStore(LocalDirBackend(tmp_path)), _FakeMnembook()), channel_id=5)


def test_build_stream_metrics_is_pure():
    sessions = [
        {"status": "ended", "started_at": "2026-07-05T20:00:00Z", "duration_seconds": 300.0, "segment_count": 5},
        {"status": "ended", "started_at": "2026-07-05T18:00:00Z", "duration_seconds": 100.0, "segment_count": 2},
        {"status": "live", "started_at": "2026-07-05T21:00:00Z"},
    ]
    m = sm.build_stream_metrics("all", "2026-07-05T22:00:00Z", sessions)
    assert m["session_count"] == 3 and m["ended_count"] == 2 and m["live_count"] == 1
    assert m["total_duration_seconds"] == 400.0 and m["avg_duration_seconds"] == 200.0
    assert m["total_segments"] == 7
    assert m["first_session_at"] == "2026-07-05T18:00:00Z"      # sorted, not filing order
    assert m["last_session_at"] == "2026-07-05T21:00:00Z"


def test_build_metrics_handles_no_sessions():
    m = sm.build_stream_metrics("all", "2026-07-05T22:00:00Z", [])
    assert m["session_count"] == 0 and m["avg_duration_seconds"] == 0.0
    assert "first_session_at" not in m


def test_rollup_reads_the_ledger_and_files(tmp_path):
    b = _book(tmp_path); key = generate_key()
    stream.set_card(b, stream_id="s1", title="build", key=key, signer="op")
    o1 = stream.open_session(b, started_at="2026-07-05T20:00:00Z", key=key, signer="op")
    stream.finalize_session(b, o1["session_id"],
                            segments=[{"seq": 1, "duration": 4.0, "kuri": "blake3://x", "path": "seg.ts"}],
                            ended_at="2026-07-05T20:05:00Z", key=key, signer="op")
    stream.open_session(b, started_at="2026-07-05T21:00:00Z", key=key, signer="op")  # a still-live one

    m = sm.rollup_metrics(b, period="all", computed_at="2026-07-05T22:00:00Z", key=key, signer="op")
    assert m["session_count"] == 2 and m["ended_count"] == 1 and m["live_count"] == 1
    assert m["total_duration_seconds"] == 300.0   # the ended session ran 5 minutes
    assert m["total_segments"] == 1
    # persisted + superseded in place; a re-roll reads the same leaf
    assert sm.read_metrics(b, "all", key=key)["session_count"] == 2
    assert sm.read_metrics(b, "never-rolled", key=key) is None
