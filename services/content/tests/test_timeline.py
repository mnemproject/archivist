"""Timeline mode over a real TreeBook — start a timeline (YFF + MP chosen up front), publish posts
(policy applied at ingest: kept tags on the post, cleaned bytes sealed), read the timeline back in
posted_at order. Uses real ffmpeg/ffprobe (the suite's existing media dependency)."""
import pytest

from content import metadata_policy as mp
from content import timeline, yff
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


def _book(tmp_path, channel_id=7):
    return TreeBook(Archiver(ContentStore(LocalDirBackend(tmp_path)), FakeMnembook()),
                    channel_id=channel_id, book_uuid="TLBK")


def _png_with_tags(**tags) -> bytes:
    """A tiny PNG carrying embedded metadata as real tEXt chunks (ffprobe surfaces them as FRAME
    tags — where still-image metadata lives) — the dirty input the MP policies must clean."""
    import struct
    import zlib

    def chunk(typ: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + typ + data
                + struct.pack(">I", zlib.crc32(typ + data) & 0xFFFFFFFF))

    png = tiny_png(4, 2)
    iend = png.rindex(b"IEND") - 4
    text = b"".join(chunk(b"tEXt", k.encode() + b"\x00" + str(v).encode()) for k, v in tags.items())
    return png[:iend] + text + png[iend:]


DIRTY_TAGS = {"Make": "Applish", "Model": "photon 15", "GPSLatitude": "1.3521",
              "GPSLongitude": "103.8198", "Software": "shotwell 0.30",
              "creation_time": "2026-06-01T08:30:00Z"}


# --- YFF registry ----------------------------------------------------------------------


def test_yff_shards_by_style():
    from datetime import datetime, timezone
    when = datetime(2026, 7, 3, 12, 0, tzinfo=timezone.utc)
    assert yff.shard(1, when=when, ident="p1").startswith("W") and yff.shard(1, when=when, ident="p1").endswith("/p1")
    assert yff.shard(2, when=when, ident="p1") == "2026-07/p1"
    assert yff.shard(3, when=when, ident="p1") == "2026-07/03/p1"
    aa, bb, ident = yff.shard(4, when=when, ident="p1").split("/")
    assert len(aa) == 2 and len(bb) == 2 and ident == "p1"
    assert yff.week_number(0) == 0 and yff.week_number(7 * 86400) == 1


def test_yff_flat_is_a_registered_antipattern():
    with pytest.raises(yff.UnknownYff):
        yff.shard(0, when=0, ident="p1")                          # refused by default
    assert yff.shard(0, when=0, ident="p1", allow_anti_pattern=True) == "p1"
    with pytest.raises(yff.UnknownYff):
        yff.get(9)                                                # closed vocabulary


def test_yff_choose_by_expected_frequency():
    assert yff.choose(10) == 1        # the "weekly 10 or less" starting case
    assert yff.choose(1) == 2
    assert yff.choose(200) == 3


# --- MP policies ------------------------------------------------------------------------


def test_policy_apply_and_recheck():
    tags = {"Make": "Applish", "GPSLatitude": "1.3", "creation_time": "2026-06-01T08:30:00Z",
            "Software": "shotwell", "BodySerialNumber": "XYZ", "Weird": "unclassifiable"}
    kept1 = mp.apply("MP-1", tags)                                # personal: datetime + camera
    assert set(kept1) == {"Make", "creation_time"}
    assert mp.apply("MP-2", tags) == tags                          # archive keeps everything
    kept3 = mp.apply("MP-3", tags)                                 # everything but location
    assert "GPSLatitude" not in kept3 and "Software" in kept3 and "Weird" in kept3
    assert mp.apply("MP-4", tags) == {}
    mp.assert_compliant("MP-1", kept1)                             # the filing-time re-check
    with pytest.raises(mp.PolicyViolation):
        mp.assert_compliant("MP-1", {"GPSLatitude": "1.3"})        # a leaked stripped namespace
    with pytest.raises(mp.UnknownPolicy):
        mp.get("MP-9")


def test_clean_bytes_really_strips():
    from content import media_meta
    dirty = _png_with_tags(**DIRTY_TAGS)
    assert mp.collect_tags(media_meta.extract(dirty, "image/png"))  # tags went in
    clean = mp.clean_bytes(dirty, "image/png")
    left = mp.collect_tags(media_meta.extract(clean, "image/png"))
    assert not left                                                 # ...and are really gone
    assert media_meta.extract(clean, "image/png")["dimensions"] == {"width": 4, "height": 2}


# --- the timeline over a TreeBook --------------------------------------------------------


def test_start_timeline_guards_registries(tmp_path):
    b, key = _book(tmp_path), generate_key()
    with pytest.raises(yff.UnknownYff):
        timeline.start_timeline(b, yff_id=0, key=key, signer="s")   # flat refused: a timeline grows
    with pytest.raises(yff.UnknownYff):
        timeline.start_timeline(b, yff_id=9, key=key, signer="s")
    with pytest.raises(mp.UnknownPolicy):
        timeline.start_timeline(b, yff_id=1, default_policy="MP-9", key=key, signer="s")
    m = timeline.start_timeline(b, yff_id=1, default_policy="MP-1",
                                expected_frequency="weekly-10-or-less", key=key, signer="s")
    assert m["yff"] == 1 and m["format_epochs"][0]["yff"] == 1
    with pytest.raises(ValueError):
        timeline.start_timeline(b, yff_id=1, key=key, signer="s")   # already started


def test_post_applies_policy_and_shards(tmp_path):
    b, key = _book(tmp_path), generate_key()
    timeline.start_timeline(b, yff_id=1, default_policy="MP-1", key=key, signer="s")
    dirty = _png_with_tags(**DIRTY_TAGS)
    out = timeline.post(b, [{"data": dirty, "mime_type": "image/png", "label": "beach", "alt": "a beach"}],
                        posted_at="2026-07-01T10:00:00Z", caption="first post", key=key, signer="s")
    # sharded per YFF-1: /posts/W<week>/<post-id>/post.yobj, sortable post-id
    assert out["path"].startswith("/posts/W") and out["path"].endswith("/post.yobj")
    post = out["post"]
    assert post["posted_at"] == "2026-07-01T10:00:00Z" and post["policy"] == "MP-1"
    item = post["items"][0]
    assert item["aspect_ratio"] == {"width": 4, "height": 2} and item["alt"] == "a beach"
    # kept metadata: camera+datetime stay, GPS/software really gone from the yObj...
    assert item["kept_metadata"].get("Make") == "Applish"
    assert not any(k.lower().startswith("gps") for k in item["kept_metadata"])
    # ...and from the sealed bytes (MP-1 strips, so the stored image carries NO embedded metadata)
    from content import media_meta
    stored = b.retrieve(item["path"], key=key)
    assert not mp.collect_tags(media_meta.extract(stored, "image/png"))


def test_archive_policy_keeps_bytes_verbatim(tmp_path):
    b, key = _book(tmp_path), generate_key()
    timeline.start_timeline(b, yff_id=1, default_policy="MP-2", key=key, signer="s")
    dirty = _png_with_tags(**DIRTY_TAGS)
    out = timeline.post(b, [{"data": dirty, "mime_type": "image/png"}],
                        posted_at="2026-07-01T10:00:00Z", key=key, signer="s")
    item = out["post"]["items"][0]
    assert item["kept_metadata"].get("GPSLatitude") == "1.3521"     # archive keeps everything
    assert b.retrieve(item["path"], key=key) == dirty               # bytes sealed verbatim


def test_posted_at_defaults_to_capture_time_and_is_required_otherwise(tmp_path):
    b, key = _book(tmp_path), generate_key()
    timeline.start_timeline(b, yff_id=1, key=key, signer="s")
    dirty = _png_with_tags(**DIRTY_TAGS)                            # asserts creation_time
    out = timeline.post(b, [{"data": dirty, "mime_type": "image/png"}], key=key, signer="s")
    assert out["post"]["posted_at"] == "2026-06-01T08:30:00Z"       # the photo's own capture time
    with pytest.raises(ValueError):                                 # bare photo, no time anywhere
        timeline.post(b, [{"data": tiny_png(), "mime_type": "image/png"}], key=key, signer="s")


def test_read_timeline_orders_by_posted_at_and_multi_photo(tmp_path):
    b, key = _book(tmp_path), generate_key()
    timeline.start_timeline(b, yff_id=1, key=key, signer="s")
    png = tiny_png(4, 2)
    timeline.post(b, [{"data": png, "mime_type": "image/png"}],
                  posted_at="2026-07-02T09:00:00Z", caption="second", key=key, signer="s")
    timeline.post(b, [{"data": png, "mime_type": "image/png"}, {"data": png, "mime_type": "image/png"}],
                  posted_at="2026-06-20T09:00:00Z", caption="first, two photos", key=key, signer="s")
    posts = timeline.read_timeline(b, key=key)
    assert [p["caption"] for p in posts] == ["second", "first, two photos"]
    assert len(posts[1]["items"]) == 2
    assert [p["caption"] for p in timeline.read_timeline(b, key=key, newest_first=False)] \
        == ["first, two photos", "second"]


def test_switch_format_routes_new_posts_without_retrofit(tmp_path):
    b, key = _book(tmp_path), generate_key()
    timeline.start_timeline(b, yff_id=1, key=key, signer="s")
    png = tiny_png(4, 2)
    old = timeline.post(b, [{"data": png, "mime_type": "image/png"}],
                        posted_at="2026-01-05T09:00:00Z", key=key, signer="s")
    timeline.switch_format(b, yff_id=3, effective_from="2026-06-01T00:00:00Z", key=key, signer="s")
    new = timeline.post(b, [{"data": png, "mime_type": "image/png"}],
                        posted_at="2026-07-02T09:00:00Z", key=key, signer="s")
    backdated = timeline.post(b, [{"data": png, "mime_type": "image/png"}],
                              posted_at="2026-02-01T09:00:00Z", key=key, signer="s")
    assert old["path"].startswith("/posts/W")                       # old shard untouched
    assert new["path"].startswith("/posts/2026-07/02/")             # new epoch → YFF-3 daily
    assert backdated["path"].startswith("/posts/W")                 # routed by posted_at, not now
    assert len(timeline.read_timeline(b, key=key)) == 3


def _leaf_meta_json(book, leaf_path) -> str:
    import json
    leaf = json.loads(book.store.get(book.resolve(leaf_path)).decode("utf-8"))
    return json.dumps(leaf.get("extracted_metadata", {}))


def test_verbatim_meta_hint_carries_probe_stripping_does_not_leak(tmp_path):
    """The #11 verbatim (MP-2) fast-path hands the leaf builder the probe of the ORIGINAL bytes (which
    ARE the filed bytes) instead of re-probing. It must carry the SAME metadata a probe of the filed
    bytes would; a STRIPPING policy must NOT reuse that pre-strip probe (which still holds GPS)."""
    key = generate_key()
    dirty = _png_with_tags(**DIRTY_TAGS)

    # MP-2 verbatim: kept metadata + the stored leaf's extracted_metadata carry the location (the hint is
    # the real probe of the filed verbatim bytes — nothing invented, nothing lost).
    b2 = _book(tmp_path / "tl2")
    timeline.start_timeline(b2, yff_id=2, default_policy="MP-2", key=key, signer="s")
    out2 = timeline.post(b2, [{"data": dirty, "mime_type": "image/png", "label": "p"}],
                         posted_at="2026-06-15T10:00:00Z", key=key, signer="s")
    assert "GPSLatitude" in out2["post"]["items"][0]["kept_metadata"]     # MP-2 keeps everything
    assert "103.8198" in _leaf_meta_json(b2, out2["post"]["items"][0]["path"])  # GPS in the stored leaf

    # MP-1 stripping: NO hint passed → the leaf is built from a re-probe of the CLEANED bytes, so the
    # stripped GPS must appear in NEITHER the kept metadata NOR the stored leaf's extracted_metadata.
    b1 = _book(tmp_path / "tl1")
    timeline.start_timeline(b1, yff_id=2, default_policy="MP-1", key=key, signer="s")
    out1 = timeline.post(b1, [{"data": dirty, "mime_type": "image/png", "label": "p"}],
                         posted_at="2026-06-15T10:00:00Z", key=key, signer="s")
    assert "GPSLatitude" not in out1["post"]["items"][0]["kept_metadata"]  # GPS stripped from the post
    assert "103.8198" not in _leaf_meta_json(b1, out1["post"]["items"][0]["path"])  # ...and not leaked into the leaf
