"""The place's logo (docs/residents-build-plan.md R5c): what the custodian may give, and what the hands keep.

The custodian gives the residents portal ONE logo (an organisation's or a domain's). It is the only tenant colour
on the page, so it is held to a narrow wall:

- **PNG, JPEG or WebP only**, decided by SNIFFING THE BYTES (the magic numbers), never a declared type. SVG is
  refused outright: it is a document that can carry script. So is every other format Pillow could open (GIF, BMP,
  TIFF, ICO, PSD …): the decoder is opened with exactly the one format the bytes announce.
- **At most `MAX_BYTES` (512 KB) in, at most `MAX_SIDE` (2048 px) on either side.** The size is read from the
  header BEFORE any pixel is decoded, and so is the pixel count (`MAX_PIXELS`), so a decompression bomb (a tiny file
  declaring a huge canvas) is refused without being expanded; Pillow's own `DecompressionBombError` (raised at open
  past twice its limit) is a second guard.
- **Decoded, then RE-ENCODED** — PNG when the image has any transparency, WebP otherwise — with nothing carried
  over: no EXIF (and so no GPS), no XMP, no ICC profile, no text chunks, no comments, only the first frame of an
  animation. An EXIF orientation is applied to the pixels first, so a phone's photo stands the right way up.

`normalise(data) -> (bytes, content_type)` raises `LogoRefused(status, reason)`. The wall itself (sniff, header-first
size check, orientation, pixels only) is `content.residents_images`, shared with the pictures on a job's thread
(R5d); Pillow is imported on first use, so `content` itself does not need it (the concierge's image installs it).
"""
from __future__ import annotations

import io

from . import residents_images as ri

MAX_BYTES = 512 * 1024
MAX_SIDE = 2048
#: the pixel budget, checked explicitly from the header before any decode (thread-safe, unlike a warnings filter)
MAX_PIXELS = MAX_SIDE * MAX_SIDE
#: what a re-encoded logo may weigh: a heavily compressed JPEG can come back larger as a lossless PNG
MAX_OUT_BYTES = 1024 * 1024
TYPES = ("image/png", "image/jpeg", "image/webp")


class LogoRefused(ri.ImageRefused):
    """A logo the wall refuses (`status`, `reason`) — the shared image wall's refusal (`content.residents_images`)."""


def sniff(data: bytes) -> str:
    """The format the bytes announce — "PNG", "JPEG" or "WEBP" — or "" for anything else (SVG, HEIC included)."""
    got = ri.sniff(data)
    return got if got in ("PNG", "JPEG", "WEBP") else ""


def content_type_of(data: bytes) -> str:
    """The content type of bytes the hands KEPT (always one of `TYPES`), or "" when they are not one of them."""
    return {"PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp"}.get(sniff(data), "")


def normalise(data: bytes) -> tuple:
    """`(re-encoded bytes, content type)` for a logo the wall lets in, or LogoRefused: 413 too large, 415 not a PNG,
    JPEG or WebP (an SVG or a non-image), 422 too many pixels or not decodable."""
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise LogoRefused(422, "the body is the logo's image bytes")
    data = bytes(data)
    if len(data) > MAX_BYTES:
        raise LogoRefused(413, f"a logo is at most {MAX_BYTES // 1024} KB")
    fmt = sniff(data)
    if not fmt:
        raise LogoRefused(415, "a logo is a PNG, JPEG or WebP image (never SVG)")
    with ri.decoding(LogoRefused):                                            # the process's decode slots, shared with pictures
        try:
            im = ri.open_oriented(data, fmt, max_side=MAX_SIDE, max_pixels=MAX_PIXELS,
                                  too_large=f"a logo is at most {MAX_SIDE} px on either side, and no more pixels "
                                            "than that in all (this one is {w}×{h})",
                                  unreadable="that image cannot be read")
        except ri.ImageRefused as e:
            raise LogoRefused(e.status, e.reason) from None
        clean, alpha = ri.pixels_only(im)                          # pixels only: no info, no profile, no frames
        del im
        out = io.BytesIO()
        if alpha:
            clean.save(out, format="PNG", optimize=True)
            ctype = "image/png"
        else:
            clean.save(out, format="WEBP", quality=90, method=4)
            ctype = "image/webp"
    got = out.getvalue()
    if len(got) > MAX_OUT_BYTES:
        raise LogoRefused(413, "that logo is too large once re-encoded; a smaller or simpler image will do")
    return got, ctype
