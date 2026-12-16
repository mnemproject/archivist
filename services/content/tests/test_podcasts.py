"""podcasts (PLAT-3) — the audio source (episodes as sealed audio leaves), the deterministic RSS 2.0
feed emitter (escaped, enclosures at already-pinned bytes), the redaction-gated broadcast egress
(publishes through the publisher, ledgers the CID), and the canvas listing site.

Uses real ffmpeg/ffprobe (the suite's existing media dependency) — a hand-built tiny WAV gives a
deterministic duration."""
import struct
from xml.etree import ElementTree as ET

import pytest

from content import canvas, inbox, podcasts, publisher
from content.archiver import Archiver
from content.crypto import generate_key
from content.store import ContentStore, LocalDirBackend
from content.treebook import TreeBook


class FakeMnembook:
    def add_arikuri(self, kuri, channel_id, *, signer):
        pass

    def list_arikuris(self, channel_id):
        return []


def _book(tmp_path):
    return TreeBook(Archiver(ContentStore(LocalDirBackend(tmp_path)), FakeMnembook()),
                    channel_id=15, book_uuid="PODCAST"), generate_key()


def tiny_wav(seconds: float = 1.0, rate: int = 8000) -> bytes:
    """A guaranteed-valid tiny PCM WAV — ffprobe reads its duration (like `_pngfix.tiny_png` for
    images). Pure stdlib; 8-bit unsigned mono silence."""
    n = int(seconds * rate)
    data = b"\x80" * n
    fmt = struct.pack("<HHIIHH", 1, 1, rate, rate, 1, 8)          # PCM mono @rate, 8-bit
    body = (b"WAVE" + b"fmt " + struct.pack("<I", len(fmt)) + fmt
            + b"data" + struct.pack("<I", len(data)) + data)
    return b"RIFF" + struct.pack("<I", len(body)) + body


def _started_show(tmp_path):
    book, key = _book(tmp_path)
    podcasts.start_show(book, title="Cave Signals <live>", description="talks from the Fuji cave",
                        link="https://podcasts.mnem.com/cave", author="the archivist",
                        category="Technology", key=key, signer="s")
    return book, key


# --- the audio source ---------------------------------------------------------------------------

def test_add_episode_files_a_sealed_audio_leaf_with_duration(tmp_path):
    book, key = _started_show(tmp_path)
    out = podcasts.add_episode(book, tiny_wav(2.0), mime_type="audio/wav",
                               title="Episode 1: the crack-pop",
                               published_at="2026-07-04T22:00:00Z", description="the first talk",
                               key=key, signer="s")
    ep = out["episode"]
    assert ep["published_at"] == "2026-07-04T22:00:00Z"
    assert ep["audio"]["mime_type"] == "audio/wav" and ep["audio"]["size_bytes"] == len(tiny_wav(2.0))
    assert abs(ep["audio"]["duration"] - 2.0) < 0.05                 # ffprobe read the WAV
    # the bytes are a real audio leaf (retrieve returns the audio, not the yObj)
    assert book.retrieve(ep["audio"]["path"], key=key) == tiny_wav(2.0)
    assert podcasts.read_episodes(book, key=key)[0]["guid"] == ep["guid"]

    with pytest.raises(ValueError):                                 # a show must exist first
        bare, k2 = _book(tmp_path / "bare")
        podcasts.add_episode(bare, tiny_wav(), mime_type="audio/wav", title="x",
                             published_at="2026-07-04T22:00:00Z", key=k2, signer="s")


def test_podcast_filer_drains_an_envelope_into_the_show(tmp_path):
    book, key = _started_show(tmp_path)
    spool = inbox.Spool(str(tmp_path / "spool"))
    spool.submit([{"data": tiny_wav(1.0), "mime_type": "audio/wav"}], filer="podcast",
                 params={"title": "From the phone", "published_at": "2026-07-05T09:00:00Z"})
    [rec] = inbox.process_pending(spool, book, key=key, signer="s")
    assert rec["status"] == "done" and rec["published_at"] == "2026-07-05T09:00:00Z"
    assert podcasts.read_episodes(book, key=key)[0]["title"] == "From the phone"

    # the closed-vocab wall: an envelope missing the required params fails (bytes kept), never blocks
    spool.submit([{"data": tiny_wav(1.0), "mime_type": "audio/wav"}], filer="podcast",
                 params={"title": "no date"})
    [bad] = inbox.process_pending(spool, book, key=key, signer="s")
    assert bad["status"] == "failed" and "published_at" in bad["error"]

    # one episode = one audio item; a multi-item envelope is rejected, not silently truncated
    spool.submit([{"data": tiny_wav(1.0), "mime_type": "audio/wav"},
                  {"data": tiny_wav(1.0), "mime_type": "audio/wav"}], filer="podcast",
                 params={"title": "two takes", "published_at": "2026-07-05T10:00:00Z"})
    [multi] = inbox.process_pending(spool, book, key=key, signer="s")
    assert multi["status"] == "failed" and "one audio item" in multi["error"]


# --- the feed (pure, deterministic, escaped) ----------------------------------------------------

def test_rss_feed_is_deterministic_valid_and_escaped():
    show = {"title": "Cave Signals <live>", "link": "https://podcasts.mnem.com/cave",
            "description": "talks & chatter", "author": "the archivist", "explicit": False}
    episodes = [
        {"title": "Ep <2> & more", "description": "second", "guid": "g2",
         "published_at": "2026-07-05T09:00:00Z", "audio": {"duration": 1.0},
         "enclosure": {"url": "https://gw.example/ipfs/bafyB/audio.wav", "length": 8044,
                       "type": "audio/wav"}},
        {"title": "Ep 1", "description": "first", "guid": "g1",
         "published_at": "2026-07-04T22:00:00Z", "audio": {"duration": 2.0},
         "enclosure": {"url": "https://gw.example/ipfs/bafyA/audio.wav", "length": 16044,
                       "type": "audio/wav"}},
    ]
    xml = podcasts.rss_feed(show, episodes, self_link="https://podcasts.mnem.com/cave/feed.xml")
    assert xml == podcasts.rss_feed(show, episodes,
                                    self_link="https://podcasts.mnem.com/cave/feed.xml")  # deterministic

    root = ET.fromstring(xml)                                       # well-formed XML
    assert root.tag == "rss" and root.get("version") == "2.0"
    channel = root.find("channel")
    assert channel.findtext("title") == "Cave Signals <live>"       # ET un-escapes → the escaping was real
    assert channel.findtext("link") == "https://podcasts.mnem.com/cave"
    items = channel.findall("item")
    assert [it.findtext("title") for it in items] == ["Ep <2> & more", "Ep 1"]  # newest first
    enc = items[0].find("enclosure")
    assert enc.get("url") == "https://gw.example/ipfs/bafyB/audio.wav"
    assert enc.get("length") == "8044" and enc.get("type") == "audio/wav"
    itunes = "{%s}" % podcasts.ITUNES_NS
    assert items[1].findtext(itunes + "duration") == "2"            # itunes:duration in seconds

    # the literal string is escaped (not just ET-decoded) — no raw < in a title
    assert "Cave Signals &lt;live&gt;" in xml and "Ep &lt;2&gt; &amp; more" in xml
    assert "]]>" not in xml                                         # plain escaping, no CDATA hacks
    assert channel.findtext(itunes + "explicit") == "false"         # Apple vocab: true/false, not yes/no

    with pytest.raises(ValueError):                                 # nothing enclosable → not a feed
        podcasts.rss_feed(show, [{"title": "unbroadcast", "published_at": "2026-07-04T22:00:00Z"}])


def test_rss_feed_strips_xml_illegal_control_chars():
    # `html.escape` alone leaves C0 control chars in — they are illegal in XML 1.0 and would make the
    # whole feed unparseable. A title from scraped/pasted metadata can carry a stray \x07/\x00.
    show = {"title": "Bell\x07 & null\x00", "link": "https://x/y", "description": "d\x0b"}
    ep = {"title": "T\x00itle", "description": "ok", "guid": "g1",
          "published_at": "2026-07-04T22:00:00Z", "audio": {"duration": 1.0},
          "enclosure": {"url": "https://x/ipfs/c/a.wav", "length": 1, "type": "audio/wav"}}
    xml = podcasts.rss_feed(show, [ep])
    root = ET.fromstring(xml)                                       # would raise if control chars leaked
    assert root.find("channel").findtext("title") == "Bell & null"
    assert "\x07" not in xml and "\x00" not in xml and "\x0b" not in xml


# --- the broadcast act (redaction-gated egress via the publisher) -------------------------------

def test_broadcast_requires_redaction_and_ledgers_the_cid(tmp_path):
    book, key = _started_show(tmp_path)
    out = podcasts.add_episode(book, tiny_wav(1.0), mime_type="audio/wav", title="Ep 1",
                               published_at="2026-07-04T22:00:00Z", key=key, signer="s")

    with pytest.raises(ValueError):                                 # the gate: no redaction, no egress
        podcasts.broadcast(book, out["path"], redaction="   ", published_at="2026-07-05T00:00:00Z",
                           gateway="https://gw.example", key=key, signer="s",
                           pinner=lambda m, f: "cid")

    pub = podcasts.broadcast(book, out["path"],
                             redaction="a guest's surname removed; the rest as recorded",
                             published_at="2026-07-05T00:00:00Z", gateway="https://gw.example/",
                             key=key, signer="s", pinner=lambda m, f: "bafypodcast1")
    assert pub["cid"] == "bafypodcast1" and pub["name"].startswith("episode-")

    # the episode now carries the enclosure at the pinned bytes + the redaction note
    ep = podcasts.read_episodes(book, key=key, broadcast_only=True)[0]
    assert ep["cid"] == "bafypodcast1"
    assert ep["enclosure"]["url"] == "https://gw.example/ipfs/bafypodcast1/audio.wav"
    assert ep["enclosure"]["type"] == "audio/wav" and ep["enclosure"]["length"] == ep["audio"]["size_bytes"]
    assert ep["redaction"].startswith("a guest's surname")

    # the ledger records the act; the feed can now enclose it
    ledger = publisher.list_publications(book, key=key)
    assert len(ledger) == 1 and ledger[0]["prefix"].startswith("/episodes/2026-07/")
    assert ledger[0]["prefix"].endswith("/audio.wav")              # only the immutable audio is published
    feed = podcasts.feed_xml(book, key=key)
    assert "https://gw.example/ipfs/bafypodcast1/audio.wav" in feed


def test_broadcast_is_idempotent_on_the_cid(tmp_path):
    # only the immutable audio leaf is published, so re-broadcasting (e.g. after a redaction edit)
    # gives the SAME CID from a content-addressed pinner — no orphaned enclosure URL.
    book, key = _started_show(tmp_path)
    out = podcasts.add_episode(book, tiny_wav(1.0), mime_type="audio/wav", title="Ep 1",
                               published_at="2026-07-04T22:00:00Z", key=key, signer="s")
    seen = {}

    def content_pinner(manifest, files):        # a CID that depends only on the bundle bytes
        return "bafy" + manifest["bundle_root"][-12:]

    p1 = podcasts.broadcast(book, out["path"], redaction="first pass",
                            published_at="2026-07-05T00:00:00Z", gateway="https://gw",
                            key=key, signer="s", pinner=content_pinner)
    p2 = podcasts.broadcast(book, out["path"], redaction="tightened the redaction",
                            published_at="2026-07-06T00:00:00Z", gateway="https://gw",
                            key=key, signer="s", pinner=content_pinner)
    assert p1["cid"] == p2["cid"]                                  # audio bytes unchanged → same CID

    with pytest.raises(ValueError, match="not a podcast episode"):  # guard: a valid non-episode yObj
        podcasts.broadcast(book, podcasts.MANIFEST_PATH, redaction="x",
                           published_at="2026-07-05T00:00:00Z", gateway="https://gw",
                           key=key, signer="s", pinner=content_pinner)


def test_broadcast_rejects_a_short_published_at(tmp_path):
    book, key = _started_show(tmp_path)
    out = podcasts.add_episode(book, tiny_wav(1.0), mime_type="audio/wav", title="Ep 1",
                               published_at="2026-07-04T22:00:00Z", key=key, signer="s")
    with pytest.raises(ValueError, match="full ISO"):
        podcasts.broadcast(book, out["path"], redaction="none needed", published_at="2026-07",
                           gateway="https://gw.example", key=key, signer="s",
                           pinner=lambda m, f: "cid")


# --- the listing site ---------------------------------------------------------------------------

def test_sync_site_lists_broadcast_episodes_and_escapes(tmp_path):
    book, key = _started_show(tmp_path)
    out = podcasts.add_episode(book, tiny_wav(1.0), mime_type="audio/wav", title="Ep <one>",
                               published_at="2026-07-04T22:00:00Z", key=key, signer="s")
    # before broadcast: the site renders but lists nothing (no public bytes to play)
    podcasts.sync_site(book, key=key, signer="s", feed_url="https://podcasts.mnem.com/cave/feed.xml")
    page = canvas.render_page(book, "home", key=key)
    assert "No episodes broadcast yet" in page

    podcasts.broadcast(book, out["path"], redaction="none needed",
                       published_at="2026-07-05T00:00:00Z", gateway="https://gw.example",
                       key=key, signer="s", pinner=lambda m, f: "bafypodcast1")
    podcasts.sync_site(book, key=key, signer="s", feed_url="https://podcasts.mnem.com/cave/feed.xml")
    page = canvas.render_page(book, "home", key=key)
    assert "Ep &lt;one&gt;" in page                                 # the title is escaped
    assert '<audio controls preload="none" src="https://gw.example/ipfs/bafypodcast1/audio.wav">' in page
    assert 'href="https://podcasts.mnem.com/cave/feed.xml"' in page  # the subscribe link
