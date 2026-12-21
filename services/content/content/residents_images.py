"""Images the residents portal takes in — the place's logo (R5c) and the pictures on a job's thread (R5d).

One discipline for both, written once:

- **Sniffed from the BYTES** (the magic numbers), never from a declared type or a file name; the decoder is then
  opened with EXACTLY the one format the bytes announce, so a file that claims to be a JPEG cannot reach the GIF,
  TIFF, PSD … decoders Pillow also carries. SVG (a document that can carry script) is never an image here.
- **Sized from the header before any pixel is decoded** — the sides AND the pixel count, an explicit check (not a
  warnings filter, which is not thread-safe) — so a decompression bomb (a tiny file declaring a huge canvas) is
  refused without being expanded; Pillow's own `DecompressionBombError` is a second guard.
- **Oriented, then reduced to its pixels**: an EXIF orientation is applied to the pixels first (a phone's photo
  stands the right way up), and the pixels are pasted into a FRESH image that carries nothing else — no EXIF (and
  so no GPS), no XMP, no ICC profile, no text chunk, no comment, no later frame. The caller re-encodes that.

HEIC/HEIF (an iPhone's camera) is read only when a HEIF decoder is installed (`heif_available()`: `pi-heif`, the
decode-only LGPL build of `pillow-heif` that the concierge's image installs, or `pillow-heif` itself); without one a
HEIC is refused with a clear reason, never guessed at. Pillow is imported on first use, so `content` itself does
not need it (the concierge's image installs it).
"""
from __future__ import annotations

import io
import threading
from typing import Optional

#: HEIF major brands that are an image (HEIC from a phone camera, and its sequence/variant brands)
_HEIF_BRANDS = frozenset({b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis"})
#: the generic HEIF brands: an image only when a compatible brand says HEVC (an AVIF says `avif` instead)
_HEIF_GENERIC = frozenset({b"mif1", b"msf1"})

_heif_lock = threading.Lock()
_heif_state: dict = {}


class ImageRefused(ValueError):
    """`status` is the HTTP answer the caller gives: 413 too large, 415 not an image this wall takes, 422 too many
    pixels or not decodable."""

    def __init__(self, status: int, reason: str):
        super().__init__(reason)
        self.status, self.reason = status, reason


def sniff(data: bytes) -> str:
    """The format the bytes announce — "PNG", "JPEG", "WEBP" or "HEIF" — or "" for anything else (SVG included)."""
    data = bytes(data[:64])
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "PNG"
    if data[:3] == b"\xff\xd8\xff":
        return "JPEG"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "WEBP"
    if len(data) >= 12 and data[4:8] == b"ftyp":
        major = data[8:12]
        if major in _HEIF_BRANDS:
            return "HEIF"
        if major in _HEIF_GENERIC:
            box = int.from_bytes(data[0:4], "big")
            compat = data[16:min(max(box, 16), len(data))]
            if any(compat[i:i + 4] in _HEIF_BRANDS for i in range(0, len(compat) - 3, 4)):
                return "HEIF"
    return ""


def heif_available() -> bool:
    """Whether HEIC/HEIF can be decoded here: `pi-heif` or `pillow-heif` installed (its opener registered, once)."""
    with _heif_lock:
        if "ok" not in _heif_state:
            _heif_state["ok"] = False
            for mod in ("pi_heif", "pillow_heif"):        # pi-heif: the decode-only, LGPL build the image installs
                try:
                    lib = __import__(mod)
                    lib.register_heif_opener()
                    _heif_state["ok"], _heif_state["lib"] = True, lib
                    break
                except Exception:  # noqa: BLE001 — not installed, or its native library will not load
                    continue
        return bool(_heif_state["ok"])


#: images decoded at once in this process. A decode holds its canvas (up to ~200 MiB for a 50 MP picture with alpha)
#: until it is reduced; the hands run as ONE instance (2 GiB), so a burst of uploads queues here instead of
#: stacking canvases until the instance is killed — which would take every hands route down with it.
DECODE_SLOTS = 2
#: how long a decode waits for a slot before the request is told to try again (503)
DECODE_WAIT_SECONDS = 15.0
_decode_slots = threading.BoundedSemaphore(DECODE_SLOTS)


class decoding:
    """`with decoding(Refusal):` — hold one of the process's DECODE_SLOTS while an image is decoded and re-encoded;
    `Refusal(503, …)` (the caller's ImageRefused kind) when none frees up within DECODE_WAIT_SECONDS."""

    def __init__(self, refusal=None):
        self.refusal = refusal or ImageRefused

    def __enter__(self):
        if not _decode_slots.acquire(timeout=DECODE_WAIT_SECONDS):
            raise self.refusal(503, "pictures are being processed for others just now; try again in a minute")
        return self

    def __exit__(self, *exc):
        _decode_slots.release()
        return False


def _header(data: bytes, fmt: str):
    """The image object for `fmt` with only its HEADER read — through the format's own factory, so Pillow's
    open-time bomb check (which refuses before the size can be read) does not run first: the explicit check below
    then refuses with the canvas's real dimensions, and Pillow's check runs after it as the second guard."""
    from PIL import Image
    Image.preinit()
    if fmt not in Image.OPEN:
        Image.init()
    factory, accept = Image.OPEN[fmt]
    fp = io.BytesIO(data)
    if accept and not accept(data[:64]):
        raise ValueError("the bytes are not that format")
    return factory(fp, "")


def open_oriented(data: bytes, fmt: str, *, max_side: int, max_pixels: int, too_large: str, unreadable: str,
                  fit: Optional[int] = None):
    """The decoded image, REDUCED and oriented, for bytes `sniff` called `fmt` — the decoder opened with that ONE
    format, the canvas checked from the header (sides, pixel count; `too_large` gets the real `{w}`/`{h}`) BEFORE any
    pixel is decoded. `fit`: the longest side wanted. A JPEG is then decoded in draft mode (scaled by a power of two
    while it decodes, never at full canvas); any other format is reduced IN PLACE right after the decode, before the
    orientation and before `pixels_only` copy it — so the full canvas is held once, briefly, and every later copy is
    of the reduced image. ImageRefused(422, …) otherwise."""
    from PIL import Image, ImageOps
    try:
        im = _header(data, fmt)                                    # reads the header only
        w, h = im.size
        if w < 1 or h < 1 or w > max_side or h > max_side or w * h > max_pixels:
            raise ImageRefused(422, too_large.format(w=w, h=h))
        check = getattr(Image, "_decompression_bomb_check", None)
        if check is not None:
            check(im.size)                                         # Pillow's own guard, second
        if fmt == "HEIF" and fit:
            return _heif_reduced(data, fit, (w, h))
        im.seek(0)
        if fit and fmt == "JPEG":
            im.draft("RGB", (fit, fit))
        im.load()                                                  # the pixels, now that the canvas is known small
        if fmt == "WEBP":
            _drop_webp_decoder(im)                                 # its own canvases go BEFORE the reduce copies
        if fit and max(im.size) >= 2 * fit:
            small = _reduce_in_strips(im, max(im.size) // fit)    # never a second full-canvas buffer
            im.close()                                             # … and the canvas is let go NOW,
            give_back()                                            # back to the system, not kept by malloc
            im = small
        if fit and max(im.size) > fit:
            im.thumbnail((fit, fit), Image.Resampling.LANCZOS)     # in place, on an image at most 2× the fit
        return ImageOps.exif_transpose(im)                         # stand it up; the EXIF goes with pixels_only
    except ImageRefused:
        raise
    except Image.DecompressionBombError:
        raise ImageRefused(422, too_large.format(w=w, h=h)) from None
    except Exception:  # noqa: BLE001 — truncated, corrupt, or a decoder's complaint: one answer
        raise ImageRefused(422, unreadable) from None


def _drop_webp_decoder(im) -> None:
    """Let go of what Pillow's WebP reader still holds once the pixels are loaded. Since Pillow 11 every WebP is read
    through libwebp's animation decoder, which keeps its own canvas AND the previous frame (two full canvases), and the
    reader keeps the decoded frame's bytes as its file (a third): with the loaded image, a 12 MP RGBA WebP is four
    canvases (~185 MiB) at once, and they stayed alive under the reduce and re-encode that follow, which pushed the
    peak past `PEAK_BOUND_MIB` (residents_thread tests). A loaded still image needs none of them (one frame: `sniff`
    and the header check take only the first). Best effort: on a Pillow without these attributes nothing changes,
    and the memory-bound test says so."""
    if getattr(im, "_decoder", None) is not None:
        im._decoder = None
    if isinstance(getattr(im, "fp", None), io.BytesIO):
        im.fp = None                                               # the decoded frame's bytes (the reader's BytesIO)
    give_back()


_libc: dict = {}


def give_back() -> None:
    """Return freed heap to the system now. The C allocator keeps a freed canvas (a 50 MP picture is ~200 MiB) for
    reuse, so the encode that follows would sit ON TOP of it and the process's resident peak would hold both: glibc's
    `malloc_trim(0)` (Linux, the hands' image) or `malloc_zone_pressure_relief` (macOS) releases it. Best effort."""
    try:
        if "fn" not in _libc:
            import ctypes
            import sys
            lib = ctypes.CDLL(None)
            if sys.platform == "darwin":
                fn = lib.malloc_zone_pressure_relief
                fn.argtypes, fn.restype = [ctypes.c_void_p, ctypes.c_size_t], ctypes.c_size_t
                _libc["fn"] = lambda: fn(None, 0)
            else:
                fn = lib.malloc_trim
                fn.argtypes, fn.restype = [ctypes.c_size_t], ctypes.c_int
                _libc["fn"] = lambda: fn(0)
        _libc["fn"]()
    except Exception:  # noqa: BLE001 — another libc (musl), or none: memory is simply freed later
        _libc["fn"] = lambda: None


#: rows of the SOURCE a strip covers, per unit of the reduction factor (a strip is factor × this rows tall)
STRIP_ROWS = 8


def _reduce_in_strips(im, factor: int):
    """`im` reduced by an integer `factor` (a box average, `Image.reduce`), a horizontal strip at a time, into a new
    RGB or RGBA image that keeps `im.info` (its EXIF orientation is applied after). Resizing the whole canvas at once
    would copy it — Pillow premultiplies an RGBA image into a second full-size buffer — so a 50 MP PNG would need its
    canvas twice; strip by strip, only one strip is ever copied. Strips are whole multiples of `factor` rows, so the
    box average has no seams."""
    from PIL import Image
    mode = "RGBA" if has_alpha(im) else "RGB"
    w, h = im.size
    out = Image.new(mode, (-(-w // factor), -(-h // factor)))
    step = factor * STRIP_ROWS
    for top in range(0, h, step):
        strip = im.crop((0, top, w, min(top + step, h)))
        if strip.mode != mode:
            strip = strip.convert(mode)
        out.paste(strip.reduce(factor), (0, top // factor))
        del strip
    out.info = dict(im.info)
    return out


def _heif_reduced(data: bytes, fit: int, declared: tuple):
    """A HEIC decoded by libheif and reduced STRAIGHT FROM ITS BUFFER: the plugin's `load()` would copy the whole
    decoded canvas into Pillow (a 48 MP photo: libheif's ~140 MiB plus Pillow's ~190 MiB). Here Pillow only ever
    holds one strip and the reduced image. libheif has already applied the file's rotation and mirroring (`irot` /
    `imir`) — which is why the plugin resets the EXIF orientation to 1 — so no EXIF orientation is applied again."""
    from PIL import Image
    heif_available()
    hf = _heif_state["lib"].open_heif(io.BytesIO(data), convert_hdr_to_8bit=True)
    frame = hf[hf.primary_index]
    mode = frame.mode if frame.mode in ("RGB", "RGBA") else None
    if mode is None:
        raise ValueError(f"a HEIC in {frame.mode} is not a photo this place reads")
    # The cap was checked against the size the file DECLARES for its primary image (`ispe`, as libheif reports it);
    # pi-heif exposes no coded size to check before decoding. So the decode is bounded by that cap, by libheif's own
    # security limits (left ON), and by the decode slots; and what came OUT is checked before Pillow touches it: a
    # decoded image larger than declared, or a buffer that does not hold it, is refused.
    w, h = frame.size
    buf, stride = memoryview(frame.data), frame.stride
    if (w, h) != tuple(declared) or stride < w * len(mode) or len(buf) < stride * h:
        raise ValueError("the HEIC decoded to another size than it declares")
    factor = max(1, max(w, h) // fit)
    out = Image.new(mode, (-(-w // factor), -(-h // factor)))
    step = factor * STRIP_ROWS
    for top in range(0, h, step):
        rows = min(step, h - top)
        strip = Image.frombuffer(mode, (w, rows), buf[top * stride:(top + rows) * stride], "raw", mode, stride, 1)
        out.paste(strip.reduce(factor) if factor > 1 else strip, (0, top // factor))
        del strip
    del buf, frame, hf
    give_back()
    if max(out.size) > fit:
        out.thumbnail((fit, fit), Image.Resampling.LANCZOS)
    return out


def has_alpha(im) -> bool:
    return im.mode in ("RGBA", "LA", "PA") or (im.mode == "P" and "transparency" in im.info) \
        or (im.mode in ("RGB", "L") and "transparency" in im.info)


def pixels_only(im):
    """`(fresh image, alpha)`: the pixels of `im` pasted into a NEW image (RGBA when it has any transparency, else
    RGB) — no info, no EXIF, no XMP, no ICC profile, no text, no frames."""
    from PIL import Image
    alpha = has_alpha(im)
    mode = "RGBA" if alpha else "RGB"
    clean = Image.new(mode, im.size)
    clean.paste(im.convert(mode))
    return clean, alpha
