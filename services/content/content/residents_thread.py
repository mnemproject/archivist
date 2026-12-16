"""A job's thread — text replies and pictures from the residents on the job (docs/residents-build-plan.md R5d).

A resident on a job (an assignee or a reviewer) writes a reply: TEXT (at most `TEXT_CHARS` characters, kept and
shown as text, never as HTML) and/or up to `MAX_PICTURES` pictures from a phone camera. The concierge's hands file it
in the job's COMMON book (the set's work book, which the concierge operates), append only (YFF-3: a date bucket is
the leaf's immediate parent, and a reply is never rewritten):

    /jobs/<YYYY-MM>/<job_id>/thread/<YYYY-MM>/<DD>/<reply_id>.yobj    one reply (`thread_reply`, book-local)
    /jobs/<YYYY-MM>/<job_id>/thread/files/<cid>                      a picture, or a thumbnail, named by its CID

ONE factory (`build_reply`) writes the record, re-checked on read by `from_reply_record` (the factory re-run, digest
equality — as `content.residents_jobs`), and the strict gate (`validate_yobj_strict`) runs on every build. The
author is NEVER taken from a body: the hands decide it from the portal's bearer and the resident id the portal names
(R5b's `_job_of` + `_attest`), and the record keeps the portal's attestation (`by: {resident, at, email, session}`).

PICTURES (`normalise_picture`): JPEG, PNG, WebP — and HEIC when `pillow-heif` is installed — decided by SNIFFING
the bytes (`content.residents_images`), at most `MAX_PICTURE_BYTES` each and `MAX_PICTURE_PIXELS` decoded; oriented
by their EXIF, then RE-ENCODED from the pixels alone (JPEG, or WebP when there is transparency), at most
`PICTURE_SIDE` px on the longest side, with a `THUMB_SIDE` thumbnail beside it. Nothing of the original file
survives: no EXIF (a phone photo carries its GPS), no XMP, no ICC profile, no comment.
"""
from __future__ import annotations

import io
import re
from dataclasses import dataclass
from typing import Any, Optional
from uuid import UUID, uuid5

from . import project_folder as pf
from . import residents_images as ri
from . import residents_jobs as rj
from .custodian_memory import parse_instant
from .schema import validate_yobj_strict

REPLY_YTYPE = "/ytypes/thread_reply/"
THREAD_FOLDER = "thread"
FILES_FOLDER = "files"

TEXT_CHARS = 4000
MAX_PICTURES = 10
#: one picture as the phone sends it
MAX_PICTURE_BYTES = 15 * 1024 * 1024
#: the canvas a picture may declare (a 48 MP phone photo fits), checked from the header before any decode
MAX_PICTURE_PIXELS = 50_000_000
MAX_PICTURE_SIDE_IN = 12_000
#: a WebP decodes at full canvas whatever is asked (Pillow's loader builds full-size buffers; no draft mode), so its
#: canvas is capped lower: measured peak growth at 12 MP is ~160–255 MiB (lossy/lossless, RGB/RGBA), at 16 MP up
#: to ~290 MiB and at 20 MP ~340 MiB. Phones send JPEG or HEIC; a WebP this large is sent as a JPEG instead.
MAX_WEBP_PIXELS = 12_000_000
#: what the hands keep: the longest side of the picture, and of its thumbnail
PICTURE_SIDE = 2560
THUMB_SIDE = 400
PICTURE_QUALITY = 85
THUMB_QUALITY = 80
#: a kept (re-encoded) picture never weighs more than this
MAX_PICTURE_OUT_BYTES = 8 * 1024 * 1024
#: all the pictures of ONE reply together, as the phone sends them. A reply is one request through the portal and
#: one to the hands, both on Cloud Run, whose HTTP/1 request limit is 32 MiB; the hands' leg carries the pictures in
#: base64 (4/3), so 22 MiB of pictures is ~29.4 MiB on the wire. A larger selection is sent as two replies.
MAX_REPLY_PICTURE_BYTES = 22 * 1024 * 1024
#: the hands' JSON request for one reply (base64 pictures + text + attribution), refused before parsing past this
MAX_REPLY_JSON_BYTES = MAX_REPLY_PICTURE_BYTES * 4 // 3 + 64 * 1024
#: replies a job's thread holds; a page of the thread, at most
MAX_REPLIES = 2000
PAGE_DEFAULT = 20
PAGE_MAX = 50
#: how long a read waits, in steps, for a reply the hands KNOW they wrote to show in the book's live tree (the
#: anchoring lag): retried, never read as absence; still not there, the reply is answered as `pending`
READ_RETRY_DELAYS: tuple = (0.05, 0.15, 0.4)
#: a reply whose place was taken (`writing`) but which never showed in the book after this long failed: the thread
#: says "not sent", and it no longer counts toward MAX_REPLIES (a retry with its reply_id still finishes it)
WRITING_STALE_SECONDS = 600

PICTURE_TYPES: tuple = ("image/jpeg", "image/webp")
AUTHOR_ROLES: tuple = ("assignee", "reviewer")
#: a job's thread takes replies in any state that has its book, except a closed job
CLOSED: tuple = ("withdrawn", "accepted")

_UUID_NS = UUID("5d2b8f61-3e4a-4c7b-9a1d-8e6f2c0b7a35")
_CID = re.compile(r"b[a-z2-7]{20,200}")
_CTRL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")

_s, _obj = pf._s, pf._obj
_INT = {"type": "integer", "minimum": 0}
_IMAGE = {"cid": _s("the CIDv1 the hands computed from the kept bytes (its file's name)", 200),
          "content_type": {"type": "string", "x:enum": list(PICTURE_TYPES), "description": "what the hands kept"},
          "width": _INT, "height": _INT, "bytes": _INT}

REPLY_LOCAL_TYPE: dict = pf._doc(
    "thread_reply", "Thread reply",
    "One reply on a job's thread: a resident's text (kept and shown as text, never HTML) and the pictures they "
    "added, each re-encoded by the concierge's hands with every bit of metadata stripped and named by its CID. "
    "Filed by the concierge in the job's common book, append only; attributed to the resident by the portal's "
    "session. Book-local.",
    {"reply_id": _s("uuid — the reply, and its file's name", 36),
     "job_id": _s("the job", 36),
     "text": _s("what the resident wrote, as plain text", TEXT_CHARS),
     "pictures": {"type": "array", "maxItems": MAX_PICTURES, "items": _obj(
         {**_IMAGE, "thumb": _obj(dict(_IMAGE), ["cid", "content_type", "width", "height", "bytes"])},
         ["cid", "content_type", "width", "height", "bytes", "thumb"])},
     "role": {"type": "string", "x:enum": list(AUTHOR_ROLES), "description": "the part the author plays on the job"},
     "created_at": _s("ISO 8601"),
     "by": rj._BY},
    ["reply_id", "job_id", "text", "pictures", "role", "created_at", "by"])

LOCAL_TYPES: tuple = (REPLY_LOCAL_TYPE,)


def resolver(fallback=None):
    from .schema import _load as _load_global, ytype_name
    own = {d["name"]: d for d in LOCAL_TYPES}

    def load(name: str) -> dict:
        doc = own.get(ytype_name(name))
        if doc is not None:
            return doc
        return fallback(name) if fallback is not None else _load_global(ytype_name(name))
    return load


# ---- walls --------------------------------------------------------------------------------------------------------

def check_reply_id(v: Any) -> str:
    return pf.canonical_uuid(v, "reply_id")


def check_cid(v: Any) -> str:
    if not isinstance(v, str) or not _CID.fullmatch(v):
        raise ValueError("a picture is named by its CIDv1")
    return v


def check_text(v: Any) -> str:
    """A reply's text: plain text of at most TEXT_CHARS characters (lines and tabs allowed; no other control
    character, no lone surrogate), stripped. "" when there is none. It is kept as text and only ever SHOWN as text."""
    if v is None:
        return ""
    if not isinstance(v, str):
        raise ValueError("text is text")
    t = v.replace("\r\n", "\n").replace("\r", "\n").strip()
    if len(t) > TEXT_CHARS:
        raise ValueError(f"a reply is at most {TEXT_CHARS} characters (this one is {len(t)})")
    if _CTRL.search(t):
        raise ValueError("a reply may not hold control characters")
    try:
        t.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("text is UTF-8 text") from None
    return t


def _image(v: Any, what: str) -> dict:
    pf.known_keys(v, ("cid", "content_type", "width", "height", "bytes"), what)
    if v.get("content_type") not in PICTURE_TYPES:
        raise ValueError(f"{what}'s content_type is one of {list(PICTURE_TYPES)}")
    return {"cid": check_cid(v.get("cid")), "content_type": v["content_type"],
            "width": pf.integer(v.get("width"), f"{what}.width", lo=1, hi=PICTURE_SIDE),
            "height": pf.integer(v.get("height"), f"{what}.height", lo=1, hi=PICTURE_SIDE),
            "bytes": pf.integer(v.get("bytes"), f"{what}.bytes", lo=1, hi=MAX_PICTURE_OUT_BYTES)}


def _pictures(v: Any) -> list:
    if v is None:
        return []
    if not isinstance(v, list):
        raise ValueError("pictures is a list")
    if len(v) > MAX_PICTURES:
        raise ValueError(f"a reply carries at most {MAX_PICTURES} pictures")
    out, seen = [], set()
    for p in v:
        pf.known_keys(p, ("cid", "content_type", "width", "height", "bytes", "thumb"), "a picture")
        row = _image({k: p.get(k) for k in ("cid", "content_type", "width", "height", "bytes")}, "a picture")
        row["thumb"] = _image(p.get("thumb"), "a picture's thumb")
        if row["cid"] in seen:
            raise ValueError("a reply repeats a picture")
        seen.add(row["cid"])
        out.append(row)
    return out


def _validated(rec: dict) -> dict:
    validate_yobj_strict(rec, load=resolver(), stamp=False)
    return rec


# ---- the record ---------------------------------------------------------------------------------------------------

def build_reply(*, reply_id: str, job_id: str, by: str, role: str, at: str, text: Any = "", pictures: Any = None,
                attest: Optional[dict] = None) -> dict:
    """The ONE factory for a thread reply. `by` is the author the hands decided (never a body's), `role` the part
    they play on the job, `attest` the portal's `{email, session}`. A reply holds text, pictures, or both."""
    rid = check_reply_id(reply_id)
    jid = rj.check_job_id(job_id)
    if by == rj.SYSTEM:
        raise ValueError("a reply is a resident's")
    if role not in AUTHOR_ROLES:
        raise ValueError(f"role is one of {list(AUTHOR_ROLES)}")
    t, pics = check_text(text), _pictures(pictures)
    if not t and not pics:
        raise ValueError("a reply says something: text, a picture, or both")
    at = pf.instant(at, "created_at")
    rec = {"ytype": REPLY_YTYPE, "ytype_label": "Thread reply", "ytype_version": REPLY_LOCAL_TYPE["$version"],
           "name": rid, "label": "a reply", "description": f"a reply on job {jid}'s thread",
           "uuid": str(uuid5(_UUID_NS, f"reply:{jid}:{rid}")), "graph": [],
           "reply_id": rid, "job_id": jid, "text": t, "pictures": pics, "role": role, "created_at": at,
           "by": rj._by(by, at, attest)}
    return _validated(rec)


def from_reply_record(rec: Any) -> dict:
    """A stored reply, re-checked: the factory re-run over its fields must give the same record (digest)."""
    if not isinstance(rec, dict) or rec.get("ytype") != REPLY_YTYPE:
        raise ValueError("not a thread reply")
    try:
        by = rec.get("by") or {}
        rebuilt = build_reply(reply_id=rec.get("reply_id"), job_id=rec.get("job_id"), by=by.get("resident"),
                              role=rec.get("role"), at=rec.get("created_at"), text=rec.get("text"),
                              pictures=rec.get("pictures"), attest=rj._attest_of(by))
    except ValueError:
        raise
    except Exception as e:  # noqa: BLE001
        raise ValueError(f"the reply has a malformed field ({type(e).__name__})") from e
    if by.get("at") != rec.get("created_at") or rj.digest(rebuilt) != rj.digest(rec):
        raise ValueError("the reply carries fields or values the factory would not have written")
    return rebuilt


def public_reply(rec: dict) -> dict:
    """What a member of the job is shown: the reply without the portal's attestation (the session tag and the
    author's address stay in the book)."""
    return {"reply_id": rec["reply_id"], "job_id": rec["job_id"], "text": rec["text"], "role": rec["role"],
            "created_at": rec["created_at"], "author": rec["by"]["resident"],
            "pictures": [{k: p[k] for k in ("cid", "content_type", "width", "height", "bytes", "thumb")}
                         for p in rec["pictures"]]}


# ---- paths --------------------------------------------------------------------------------------------------------

def thread_folder(job: dict) -> str:
    return f"{rj.job_folder(job)}/{THREAD_FOLDER}"


def reply_path(job: dict, created_at: str, reply_id: str) -> str:
    """`/jobs/<YYYY-MM>/<job_id>/thread/<YYYY-MM>/<DD>/<reply_id>.yobj` — the day bucket is the leaf's parent."""
    when = parse_instant(pf.instant(created_at, "created_at"))
    return f"{thread_folder(job)}/{when:%Y-%m}/{when:%d}/{check_reply_id(reply_id)}.yobj"


def file_path(job: dict, cid: str) -> str:
    """`/jobs/<YYYY-MM>/<job_id>/thread/files/<cid>` — a kept picture or thumbnail, named by its own CID."""
    return f"{thread_folder(job)}/{FILES_FOLDER}/{check_cid(cid)}"


# ---- pictures -----------------------------------------------------------------------------------------------------

class PictureRefused(ri.ImageRefused):
    """A picture the wall refuses: 413 too large, 415 not a picture this place takes, 422 unreadable."""


@dataclass(frozen=True)
class Kept:
    data: bytes
    content_type: str
    width: int
    height: int


@dataclass(frozen=True)
class Picture:
    full: Kept
    thumb: Kept


def _encode(im, alpha: bool, quality: int) -> Kept:
    out = io.BytesIO()
    if alpha:
        im.save(out, format="WEBP", quality=quality, method=4)
        ctype = "image/webp"
    else:
        im.save(out, format="JPEG", quality=quality, optimize=True)
        ctype = "image/jpeg"
    return Kept(out.getvalue(), ctype, im.size[0], im.size[1])


def normalise_picture(data: Any) -> Picture:
    """The picture the hands keep, and its thumbnail, from the bytes a phone sent — or PictureRefused."""
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise PictureRefused(422, "a picture is an image's bytes")
    data = bytes(data)
    if len(data) > MAX_PICTURE_BYTES:
        raise PictureRefused(413, f"a picture is at most {MAX_PICTURE_BYTES // (1024 * 1024)} MB")
    fmt = ri.sniff(data)
    if not fmt:
        raise PictureRefused(415, "a picture is a JPEG, PNG, WebP or HEIC image")
    if fmt == "HEIF" and not ri.heif_available():
        raise PictureRefused(415, "HEIC pictures cannot be read here yet; choose JPEG in the camera's settings, or "
                                  "share the photo as a JPEG")
    from PIL import Image
    with ri.decoding(PictureRefused):                                        # at most DECODE_SLOTS canvases in this process
        try:
            webp = fmt == "WEBP"
            im = ri.open_oriented(data, fmt, max_side=MAX_PICTURE_SIDE_IN,
                                  max_pixels=MAX_WEBP_PIXELS if webp else MAX_PICTURE_PIXELS,
                                  too_large=(f"a WebP picture is at most {MAX_WEBP_PIXELS // 1_000_000} MP "
                                             "(this one is {w}×{h}); send it as a JPEG") if webp else
                                  "that picture declares more pixels than this place takes ({w}×{h})",
                                  unreadable="that picture cannot be read", fit=PICTURE_SIDE)
        except ri.ImageRefused as e:
            raise PictureRefused(e.status, e.reason) from None
        clean, alpha = ri.pixels_only(im)                      # pixels only: no EXIF/GPS, XMP, ICC, text, frames
        del im
        full = _encode(clean, alpha, PICTURE_QUALITY)
        if len(full.data) > MAX_PICTURE_OUT_BYTES:
            raise PictureRefused(413, "that picture is too large once re-encoded")
        clean.thumbnail((THUMB_SIDE, THUMB_SIDE), Image.Resampling.LANCZOS)
        return Picture(full, _encode(clean, alpha, THUMB_QUALITY))
