"""ops/stream.py — the pure wire helpers (playlist authoring, segment scan, duration parse, ffmpeg
command, URLs) plus the book-side commands (provision/status/sessions/url) over a fake-chain stack.
The ffmpeg + live-network `go-live` loop is integration-only (exercised on a real deployment)."""
import importlib.util
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                "services", "content", "tests"))

from bootstrap.plan import default_config  # noqa: E402
from bootstrap.stack import build_stack  # noqa: E402
from _metarium_fake import MetariumFake  # noqa: E402

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load_ops_stream():
    spec = importlib.util.spec_from_file_location("ops_stream", os.path.join(_REPO, "ops", "stream.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _stack_book(tmp_path, book_uuid="STRM", channel=9):
    chain = MetariumFake()
    cfg = default_config("local", storage_dir=str(tmp_path / "c"), index_db_path=str(tmp_path / "i.db"),
                         inventory_channel_id=channel, inventory_book_uuid=book_uuid)
    stack = build_stack(cfg, chain_client=chain, content_key=b"k" * 32)
    chain.actants[channel], chain.arikuris[channel], chain.locked_by[channel] = {"owner"}, set(), None
    return stack._book(book_uuid, channel), stack.key_for(book_uuid)


class _Args:
    def __init__(self, **kw):
        self.__dict__.update(kw)


# --- pure helpers ----------------------------------------------------------------------------------

def test_hls_playlist_event_and_endlist():
    ops = _load_ops_stream()
    segs = [{"seq": 0, "duration": 4.0}, {"seq": 1, "duration": 3.5}]
    live = ops.hls_playlist(segs)
    assert "#EXT-X-PLAYLIST-TYPE:EVENT" in live
    assert "#EXTINF:4.000," in live and "seg-00000.ts" in live and "seg-00001.ts" in live
    assert "#EXT-X-ENDLIST" not in live                       # still live
    vod = ops.hls_playlist(segs, ended=True)
    assert vod.strip().endswith("#EXT-X-ENDLIST")             # stopped → VOD


def test_hls_playlist_carries_the_ext_x_key_for_a_private_stream():
    ops = _load_ops_stream()
    segs = [{"seq": 0, "duration": 4.0}]
    key_line = '#EXT-X-KEY:METHOD=AES-128,URI="mnem-key://sid"'
    pl = ops.hls_playlist(segs, key_line=key_line)
    assert key_line in pl
    # the KEY line precedes the segments it applies to
    assert pl.index(key_line) < pl.index("seg-00000.ts")
    # a public stream (no key_line) carries no #EXT-X-KEY
    assert "#EXT-X-KEY" not in ops.hls_playlist(segs)


def test_hls_targetduration_covers_the_longest_segment():
    ops = _load_ops_stream()
    # keyframe alignment can nudge a segment over 4.0s — TARGETDURATION must round UP to cover it
    over = ops.hls_playlist([{"seq": 0, "duration": 4.08}, {"seq": 1, "duration": 4.0}])
    assert "#EXT-X-TARGETDURATION:5" in over
    # never below the nominal target even if every segment is short
    short = ops.hls_playlist([{"seq": 0, "duration": 1.2}], target_duration=4)
    assert "#EXT-X-TARGETDURATION:4" in short


def test_segment_files_are_sequence_ordered(tmp_path):
    ops = _load_ops_stream()
    for n in ("seg-00002.ts", "seg-00000.ts", "seg-00010.ts", "local.m3u8", "notes.txt"):
        (tmp_path / n).write_bytes(b"x")
    got = [seq for seq, _p in ops.segment_files(str(tmp_path))]
    assert got == [0, 2, 10]                                  # numeric order, only seg-*.ts


def test_parse_local_durations(tmp_path):
    ops = _load_ops_stream()
    m3u8 = tmp_path / "local.m3u8"
    m3u8.write_text("#EXTM3U\n#EXTINF:4.000,\nseg-00000.ts\n#EXTINF:2.250,\nseg-00001.ts\n")
    assert ops.parse_local_durations(str(m3u8)) == {0: 4.0, 1: 2.25}
    assert ops.parse_local_durations(str(tmp_path / "nope.m3u8")) == {}   # missing → empty


def test_ffmpeg_command_shape():
    ops = _load_ops_stream()
    cmd = ops.ffmpeg_command("/tmp/s", capture_device=1, fps=10, width=1920, bitrate_kbps=2500)
    assert cmd[0] == "ffmpeg" and "avfoundation" in cmd and "1:none" in cmd
    assert "scale=1920:-2" in cmd and "-an" in cmd            # coding-legibility scale, no audio
    assert cmd[-1].endswith("local.m3u8")


def test_viewer_url():
    ops = _load_ops_stream()
    assert ops.viewer_url("https://stream.example", "BK", "20260705T090000Z-abcd1234") == \
        "https://stream.example/BK/stream/20260705T090000Z-abcd1234/live.m3u8"


# --- book-side commands over the fake stack --------------------------------------------------------

def test_provision_anchors_the_card_on_chain(tmp_path):
    """Regression: `provision` (WITH a stack) must ANCHOR — advance channel_custodian_metadata to the
    book root — so the card is REACHABLE from the chain, not stranded off-chain (the live ch9 'root None'
    bug a filed-but-unanchored card caused). A cold reader loaded at the chain root then reads the card,
    which is exactly what a later `go-live` on ANOTHER machine relies on to open a session."""
    ops = _load_ops_stream()
    from content import stream
    chain = MetariumFake()
    cfg = default_config("local", storage_dir=str(tmp_path / "c"), index_db_path=str(tmp_path / "i.db"),
                         inventory_channel_id=9, inventory_book_uuid="STRM")
    stack = build_stack(cfg, chain_client=chain, content_key=b"k" * 32)
    chain.actants[9], chain.arikuris[9], chain.locked_by[9] = {"owner"}, set(), None
    book, key = stack._book("STRM", 9), stack.key_for("STRM")
    assert not stack.mnembook.channel_custodian_metadata(9)          # nothing anchored yet

    assert ops.cmd_provision(book, key, "owner",
                             _Args(stream_id="s1", title="t", description=None, niche=None,
                                   tagline=None), stack=stack) == 0
    root = stack.mnembook.channel_custodian_metadata(9)
    assert root and root == book.root_kuri                           # card reachable from the live root

    fresh = stack._book("STRM", 9)                                   # a cold reader (another machine)
    fresh.load(root)
    assert stream.read_card(fresh, key=key)["stream_id"] == "s1"


def test_provision_then_sessions_status_url(tmp_path, capsys, monkeypatch):
    ops = _load_ops_stream()
    from content import stream
    book, key = _stack_book(tmp_path)

    assert ops.cmd_provision(book, key, "owner",
                             _Args(stream_id="kuri-sessions", title="kuri sessions",
                                   description=None, niche="coding", tagline="build in public")) == 0
    assert stream.read_card(book, key=key)["niche"] == "coding"

    # a couple of sessions filed directly through the content layer (go-live's book side)
    a = stream.open_session(book, started_at="2026-07-04T20:00:00Z", key=key, signer="owner")
    stream.finalize_session(book, a["session_id"], segments=[{"seq": 0, "duration": 4.0,
                            "kuri": "blake3://" + "0" * 64, "path": "seg-00000.ts"}],
                            ended_at="2026-07-04T20:05:00Z", key=key, signer="owner")
    b = stream.open_session(book, started_at="2026-07-05T09:00:00Z", key=key, signer="owner")

    capsys.readouterr()
    assert ops.cmd_sessions(book, key, "owner", _Args(limit=None)) == 0
    listing = capsys.readouterr().out
    assert a["session_id"] in listing and b["session_id"] in listing

    assert ops.cmd_status(book, key, "owner", _Args()) == 0
    assert b["session_id"] in capsys.readouterr().out        # latest is the still-live one

    monkeypatch.setenv("MNEM_VIEWER_BASE", "https://stream.example")
    assert ops.cmd_url(book, key, "owner", _Args(session=None)) == 0
    assert capsys.readouterr().out.strip() == \
        f"https://stream.example/{book.book_uuid}/stream/{b['session_id']}/live.m3u8"
