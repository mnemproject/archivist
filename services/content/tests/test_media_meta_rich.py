"""media_meta — the RICH extractors (the `mnem-content[media]` extra): EXIF/GPS/camera facts FLAT on a
still's record, HEIC via pillow-heif, video/audio probe flattening to the same vocabulary, and the Pillow
thumbnail fallback. Every rich field is ADDITIVE — the require-an-extractor gate is unchanged, and without
Pillow the module is exactly the ffprobe-only baseline (test_media_meta.py)."""
import io
import mimetypes

import pytest

from content import media_meta
from content.media_meta import (_dms, _exif_datetime, _flatten_probe, classify, extract, extract_exif,
                                extraction_available, make_thumbnail, pillow_available, thumbnail_available)

pillow = pytest.mark.skipif(not pillow_available(), reason="Pillow (the `media` extra) not installed")


def _heif_available() -> bool:
    try:
        import pillow_heif  # noqa: F401
        return True
    except ImportError:
        return False


def _exif_jpeg(w: int = 64, h: int = 48, *, gps: bool = True) -> bytes:
    """A JPEG the way an iPhone writes one: Make/Model/Orientation, an Exif IFD (capture time, exposure,
    f-number, ISO, focal length, lens) and a GPS IFD (DMS rationals + hemisphere refs + altitude)."""
    from PIL import Image
    from PIL.TiffImagePlugin import IFDRational as R
    img = Image.new("RGB", (w, h), (18, 122, 107))
    exif = Image.Exif()
    exif[0x010F] = "Apple"
    exif[0x0110] = "iPhone 15 Pro"
    exif[0x0112] = 1
    exif[0x0132] = "2026:09:09 08:15:30"
    ifd = exif.get_ifd(0x8769)
    ifd[0x9003] = "2026:09:09 08:15:30"
    ifd[0x829A] = R(1, 125)                         # ExposureTime 1/125
    ifd[0x829D] = R(178, 100)                       # FNumber f/1.78
    ifd[0x8827] = 64                                # ISO
    ifd[0x920A] = R(690, 100)                       # FocalLength 6.9 mm
    ifd[0xA434] = "back triple camera 6.86mm f/1.78"
    if gps:
        g = exif.get_ifd(0x8825)
        g[1] = "N"
        g[2] = (R(1, 1), R(16, 1), R(2093, 100))    # 1°16'20.93" N
        g[3] = "E"
        g[4] = (R(103, 1), R(49, 1), R(2395, 100))  # 103°49'23.95" E
        g[5] = 0                                    # above sea level
        g[6] = R(1520, 100)                         # 15.20 m
    buf = io.BytesIO()
    img.save(buf, "JPEG", exif=exif)
    return buf.getvalue()


# ------------------------------------------------------------------ pure helpers (no Pillow needed)

def test_dms_to_decimal_and_hemisphere():
    assert _dms((1, 16, 20.93), "N") == pytest.approx(1.2724806, abs=1e-6)
    assert _dms((103, 49, 23.95), "E") == pytest.approx(103.8233194, abs=1e-6)
    assert _dms((33, 52, 4.0), "S") == pytest.approx(-33.8677778, abs=1e-6)
    assert _dms((151, 12, 0), "W") < 0
    assert _dms(None, "N") is None and _dms((1, 2), "N") is None


def test_exif_datetime_to_iso():
    assert _exif_datetime("2026:09:09 08:15:30") == "2026-09-09T08:15:30"
    assert _exif_datetime("garbage") is None and _exif_datetime(None) is None
    # Pillow hands some files the timestamp as BYTES; `str(b"…")` parses as nothing, so this used to
    # silently drop `captured_at` for those files
    assert _exif_datetime(b"2026:09:09 08:15:30") == "2026-09-09T08:15:30"


def test_a_zero_denominator_rational_is_absent_never_nan():
    """A camera (or a corrupted file) can write `IFDRational(1, 0)`, which Pillow floats to `nan` WITHOUT
    raising. `nan` is truthy, so it slipped past the callers' guards, and `canonical_json` emits the
    non-standard `NaN` token into an IMMUTABLE leaf that every stricter reader then rejects for good."""
    from content.media_meta import _rat
    assert _rat(0) == 0.0 and _rat(None) is None
    assert _rat((1, 0)) is None and _rat((0, 0)) is None
    pytest.importorskip("PIL")
    from PIL.TiffImagePlugin import IFDRational as R
    assert _rat(R(1, 0)) is None                       # the case that did NOT raise
    assert _rat(R(178, 100)) == pytest.approx(1.78)
    assert _dms((R(1, 0), R(16, 1), R(2, 1)), "N") is None


@pillow
def test_a_malformed_exif_never_puts_nan_in_the_record():
    """End to end: every value `extract` returns must survive a STRICT JSON encoder, because the leaf it
    is sealed into can never be edited afterwards."""
    import io
    import json

    from PIL import Image
    from PIL.TiffImagePlugin import IFDRational as R
    img = Image.new("RGB", (8, 6))
    exif = Image.Exif()
    exif[0x010F] = "X"
    ifd = exif.get_ifd(0x8769)
    ifd[0x829A] = R(1, 0)                              # ExposureTime with a zero denominator
    ifd[0x829D] = R(1, 0)                              # FNumber likewise
    ifd[0x920A] = R(1, 0)                              # FocalLength likewise
    g = exif.get_ifd(0x8825)
    g[1], g[2] = "N", (R(1, 0), R(0, 0), R(0, 0))
    g[3], g[4] = "E", (R(1, 0), R(0, 0), R(0, 0))
    g[5], g[6] = 0, R(1, 0)
    buf = io.BytesIO()
    img.save(buf, "JPEG", exif=exif)

    m = extract_exif(buf.getvalue(), "image/jpeg")
    for absent in ("exposure", "aperture", "focal_length", "latitude", "longitude", "altitude"):
        assert absent not in m, f"{absent} survived a zero-denominator rational as {m.get(absent)!r}"
    assert m["camera_make"] == "X"                     # the readable facts still come through
    json.dumps(m, allow_nan=False)                     # the whole record, through a strict encoder
    json.dumps(extract(buf.getvalue(), "image/jpeg"), allow_nan=False)


def test_mimetypes_know_the_iphone_formats():
    """A file named IMG_0123.HEIC must classify as an image, never fall to octet-stream → document."""
    assert mimetypes.guess_type("IMG_0123.HEIC")[0] == "image/heic"
    assert mimetypes.guess_type("x.heif")[0] == "image/heif"
    assert classify(mimetypes.guess_type("IMG_0123.HEIC")[0]) == "/ytypes/image/"


def test_probe_flattening_reads_quicktime_the_way_an_iphone_writes_it():
    fmt = {"bit_rate": "12000000",
           "tags": {"creation_time": "2026-09-09T08:15:30.000000Z",
                    "com.apple.quicktime.make": "Apple", "com.apple.quicktime.model": "iPhone 15 Pro",
                    "com.apple.quicktime.location.ISO6709": "+01.2725+103.8244+015.200/"}}
    streams = [{"codec_type": "video", "codec_name": "hevc", "avg_frame_rate": "30000/1001", "bit_rate": "11500000"},
               {"codec_type": "audio", "codec_name": "aac", "sample_rate": "48000", "channels": 2}]
    out = _flatten_probe(fmt, streams)
    assert out["captured_at"] == "2026-09-09T08:15:30.000000Z"
    assert out["camera_make"] == "Apple" and out["camera_model"] == "iPhone 15 Pro"
    assert out["latitude"] == pytest.approx(1.2725) and out["longitude"] == pytest.approx(103.8244)
    assert out["altitude"] == pytest.approx(15.2)
    assert out["codec"] == "hevc" and out["frame_rate"] == pytest.approx(29.97, abs=0.001)
    assert out["sample_rate"] == 48000 and out["channels"] == 2 and out["bitrate"] == 12000000


def test_probe_flattening_audio_only_names_the_audio_codec():
    out = _flatten_probe({"tags": {}}, [{"codec_type": "audio", "codec_name": "opus", "sample_rate": "48000", "channels": "1"}])
    assert out == {"codec": "opus", "sample_rate": 48000, "channels": 1}


# ------------------------------------------------------------------ the still path (Pillow)

@pillow
def test_extract_exif_puts_the_camera_facts_flat_on_the_record():
    m = extract_exif(_exif_jpeg(), "image/jpeg")
    assert m["dimensions"] == {"width": 64, "height": 48}
    assert m["camera_make"] == "Apple" and m["camera_model"] == "iPhone 15 Pro"
    assert m["captured_at"] == "2026-09-09T08:15:30"
    assert m["lens"] == "back triple camera 6.86mm f/1.78"
    assert m["iso"] == 64 and m["focal_length"] == pytest.approx(6.9) and m["aperture"] == pytest.approx(1.78)
    assert m["exposure"] == "1/125" and m["orientation"] == 1
    assert m["latitude"] == pytest.approx(1.2724806, abs=1e-6)
    assert m["longitude"] == pytest.approx(103.8233194, abs=1e-6)
    assert m["altitude"] == pytest.approx(15.2)
    exif = m["extracted_metadata"]["exif"]
    assert exif["Make"] == "Apple" and exif["GPSInfo"]["GPSLatitudeRef"] == "N"


@pillow
def test_extract_exif_without_gps_or_exif_degrades_to_dimensions():
    m = extract_exif(_exif_jpeg(gps=False), "image/jpeg")
    assert "latitude" not in m and m["camera_make"] == "Apple"
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (8, 6)).save(buf, "PNG")
    assert extract_exif(buf.getvalue(), "image/png") == {"dimensions": {"width": 8, "height": 6}}
    assert extract_exif(b"not an image", "image/jpeg") == {}


@pillow
@pytest.mark.skipif(not media_meta.ffprobe_available(), reason="ffprobe not installed")
def test_extract_merges_the_rich_fields_beside_the_probe():
    m = extract(_exif_jpeg(), "image/jpeg")
    assert m["dimensions"] == {"width": 64, "height": 48}          # the gate, from the probe
    assert m["camera_model"] == "iPhone 15 Pro" and m["latitude"] == pytest.approx(1.27248, abs=1e-4)
    assert "format" in m["extracted_metadata"] and "exif" in m["extracted_metadata"]


@pillow
def test_a_still_ffprobe_cannot_read_rides_pillow_alone(monkeypatch):
    """The HEIC case on an older ffmpeg: the probe raises, Pillow satisfies the dimensions gate, and the
    record says so — never a thin yObj, never a spurious refusal."""
    monkeypatch.setattr(media_meta, "ffprobe_available", lambda: False)
    m = extract(_exif_jpeg(), "image/jpeg")
    assert m["dimensions"] == {"width": 64, "height": 48} and m["camera_make"] == "Apple"
    assert "probe_note" in m["extracted_metadata"]
    # but video still REQUIRES ffprobe — Pillow cannot carry it
    with pytest.raises(media_meta.MetadataExtractionError):
        extract(b"\x00\x00", "video/mp4")


@pillow
def test_pillow_thumbnail_when_ffmpeg_is_absent(monkeypatch):
    monkeypatch.setattr(media_meta, "ffmpeg_available", lambda: False)
    assert thumbnail_available() is True
    thumb = make_thumbnail(_exif_jpeg(640, 480), "image/jpeg", width=32)
    assert thumb[:2] == b"\xff\xd8"                                 # a JPEG
    from PIL import Image
    assert Image.open(io.BytesIO(thumb)).width <= 32


def test_availability_reflects_the_extractors_present(monkeypatch):
    monkeypatch.setattr(media_meta, "ffprobe_available", lambda: False)
    monkeypatch.setattr(media_meta, "ffmpeg_available", lambda: False)
    monkeypatch.setattr(media_meta, "pillow_available", lambda: False)
    assert not thumbnail_available() and not extraction_available("image/jpeg") and not extraction_available("video/mp4")
    monkeypatch.setattr(media_meta, "pillow_available", lambda: True)
    assert thumbnail_available() and extraction_available("image/jpeg")
    assert not extraction_available("video/mp4")                    # a still can ride Pillow; video cannot
    with pytest.raises(media_meta.MetadataExtractionError):
        monkeypatch.setattr(media_meta, "pillow_available", lambda: False)
        make_thumbnail(b"\x00", "image/jpeg")


@pillow
def test_the_rich_facts_reach_the_media_LEAF_not_just_the_extractor(monkeypatch):
    """The whole point of extracting them: `build_media_leaf` must carry the flat facts onto the yObj.
    They were computed and then dropped — only the raw `extracted_metadata.exif` dump survived, so nothing
    could sort a folder by capture date or find a photo by place without re-opening every blob."""
    from content.leaf import build_media_leaf
    meta = extract(_exif_jpeg(), "image/jpeg")
    leaf = build_media_leaf("BK", "blake3://" + "ab" * 32, mime_type="image/jpeg", size=1234,
                            dimensions=meta.get("dimensions"), duration=meta.get("duration"),
                            extracted_metadata=meta.get("extracted_metadata"),
                            thumbnail="/BK/files/blake3/aa/bb/" + "cd" * 32 + ".ydata",
                            rich=meta, native_path="IMG_0001.jpg")
    assert leaf["captured_at"] == "2026-09-09T08:15:30"
    assert leaf["camera_make"] == "Apple" and leaf["camera_model"] == "iPhone 15 Pro"
    assert leaf["latitude"] == pytest.approx(1.27248, abs=1e-4) and leaf["altitude"] == pytest.approx(15.2)
    assert leaf["iso"] == 64 and leaf["exposure"] == "1/125"
    assert leaf["ytype"] == "/ytypes/image/"                      # the leaf's own identity is untouched

    # a field named like the leaf's own structure can never retype it or repoint its bytes, however the
    # extractor labelled it — `rich` is derived from a FILE
    hostile = dict(meta, ytype="/ytypes/video/", source={"ypath": "/elsewhere"}, uuid="nope")
    leaf2 = build_media_leaf("BK", "blake3://" + "ab" * 32, mime_type="image/jpeg", size=1,
                             dimensions=meta.get("dimensions"), extracted_metadata=None,
                             thumbnail="/BK/files/blake3/aa/bb/" + "cd" * 32 + ".ydata", rich=hostile)
    assert leaf2["ytype"] == "/ytypes/image/" and leaf2["source"]["ypath"].startswith("/BK/files/blake3/")
    assert leaf2["uuid"] != "nope"


@pytest.mark.skipif(not _heif_available(), reason="pillow-heif not installed")
def test_heic_round_trip_dimensions_and_thumbnail():
    """An iPhone's native still: encode a HEIF, then extract + thumbnail it through the Pillow path."""
    import pillow_heif
    from PIL import Image
    pillow_heif.register_heif_opener()
    buf = io.BytesIO()
    Image.new("RGB", (96, 64), (195, 106, 58)).save(buf, "HEIF")
    heic = buf.getvalue()
    assert classify(mimetypes.guess_type("IMG_0001.HEIC")[0]) == "/ytypes/image/"
    m = extract(heic, "image/heic")
    assert m["dimensions"] == {"width": 96, "height": 64}
    thumb = make_thumbnail(heic, "image/heic", width=24)
    assert thumb[:2] == b"\xff\xd8" and Image.open(io.BytesIO(thumb)).width <= 24
