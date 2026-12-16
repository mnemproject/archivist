"""A person's PHOTO and PUBLIC PROFILE in the identity directory (the organization plan, "Profiles, self-published",
2026-12-07), for the custodian console's person page and org chart.

One write, the custodian's act:
  * `directory_put_photo` — file a photo as an `/ytypes/image/` yObj in the (sealed) directory book and point the
    person's `identity.photo` at it, `updated_by` the custodian. `dry_run` writes nothing.

Three reads. They take NO SIGNER: the book is opened with a transport that has none, and nothing is anchored.
  * `directory_photo` — one person's photo, the bytes inline (a sealed book has no media URL).
  * `directory_photo_thumbs` — each person's 64 px thumbnail, for the org chart's cards (at most 200 a call).
  * `directory_public_profile` — the `public_profile` yObj a graph edge links to the person, or none.

THE PHOTO
- Accepted: image/jpeg, image/png, image/webp, at most 2 MB. The MAGIC BYTES must say the same format as
  `content_type` (`content.residents_images.sniff`); anything else is routed. The declared canvas is read from
  the header and capped (MAX_PIXELS: ~24 MP for PNG/WebP, which decode at full size) before any pixel is decoded.
- NO METADATA IS STORED. The photo is decoded and only its pixels re-encoded, orientation applied first
  (`_clean`): no EXIF/GPS, XMP, IPTC, ICC, PNG text or eXIf chunk, WebP EXIF/XMP. Without Pillow the hand
  refuses the upload (routed) rather than store an unstripped original. The stored photo is at most 2048 px.
- The bytes and the 64 px thumbnail are sealed blobs uploaded as arikuris (attested on the channel, as identity
  blobs are), only after every check has passed. The image yObj (`content.leaf.build_media_leaf`) points at them
  through `source.ypath` and `thumbnail.ypath`, both content addressed: integrity rides on those kuris.
- Where: `/media/people/<h0h1>/<h2h3>/<h4h5>/<handle>/photo-<photo_id>.yobj` — an ID shard of the opaque handle in
  pairs (32 × 32 per level), then the person's own folder, one leaf per distinct photo. `photo_id` is KEYED
  (HMAC under the directory key, as the email index is), never a plain hash: a plain hash in a cleartext path
  would link a handle to a face for anyone holding a candidate headshot. No name, no email, no plain hash in the
  path or the yObj. The reads follow `identity.photo` only into that person's own folder.

THE PUBLIC PROFILE
- Filed (a later step) at `/profiles/<h0h1>/<h2h3>/<h4h5>/<handle>.yobj` in the directory book. The path is
  where to look; what makes it the person's is a `graph` edge `rdfs:isDefinedBy` (PROFILE_SUBJECT_PREDICATE) whose
  `yobj` is the person's actant path (`/actants/…/<handle>.yobj`, which points at their identity) — `public_profile` names its subject by an edge,
  never by a field. A record there without that edge is not theirs: none.

These return personal data (a photo) to the custodian's own console session only. Nothing logs a value; an error
names its type."""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import struct
from typing import Any, Optional

from ..registry import tool
from .identity_admin import _now, _people, _raw
from .seat_records import refresh_copies

#: what a photo may be: content type → the format its magic bytes must announce
PHOTO_TYPES = {"image/jpeg": "JPEG", "image/png": "PNG", "image/webp": "WEBP"}
MAX_PHOTO_BYTES = 2 * 1024 * 1024
THUMB_SIDE = 64
MAX_THUMBS = 200
#: a photo's canvas, checked from its header before any pixel is decoded. A JPEG decodes in draft mode (scaled
#: by a power of two while it decodes), so it may declare more; a PNG or WebP decodes at full canvas first
#: (a 7700×7700 PNG under 2 MB used ~300 MB), so it is capped at about 24 MP.
MAX_SIDE = 12_000
MAX_PIXELS = {"JPEG": 60_000_000, "PNG": 24_000_000, "WEBP": 24_000_000}
#: the longest side of the STORED photo: a profile photo is re-encoded at most this large
STORE_SIDE = 2048
#: the edge that makes a public_profile a person's: profile --rdfs:isDefinedBy--> their actant (which points at
#: their identity). The closed vocabulary has no "profile of"; this is the one the filing step must write.
PROFILE_SUBJECT_PREDICATE = "rdfs:isDefinedBy"
NO_PILLOW = ("this hand can't process photos (Pillow is not installed), so it stores none rather than keep a "
             "photo's metadata; nothing was written")
IMAGE_YTYPE = "/ytypes/image/"
PUBLIC_PROFILE_YTYPE = "/ytypes/public_profile/"
#: a handle the directory does not know answers `status: "missing"` with this reason, as `directory_person`,
#: `directory_person_full` and `directory_edit_person` do (the console maps it to 404)
NO_ONE = "no one with that handle in the directory"


def _shard(handle: str) -> str:
    return f"{handle[0:2]}/{handle[2:4]}/{handle[4:6]}"


def person_media_folder(handle: str) -> str:
    """The person's own photo folder: an ID shard of the handle, then the handle."""
    return f"/media/people/{_shard(handle)}/{handle}/"


def photo_path(handle: str, photo_id: str) -> str:
    """Where a person's photo yObj is filed: their folder, one leaf per photo, named by its KEYED id
    (`photo_id`), never by a plain hash of the image — a plain hash in a cleartext path would let anyone holding
    a candidate headshot link a handle to a face."""
    return f"{person_media_folder(handle)}photo-{photo_id}.yobj"


def photo_id(key: bytes, data: bytes) -> str:
    """The photo's keyed id: HMAC-SHA256 of its stored bytes under a purpose-bound subkey of the directory key
    (as the email index keys emails), 32 hex characters. Re-uploading the same photo gives the same id."""
    import hmac  # noqa: PLC0415

    from content import directory_identity as di  # noqa: PLC0415

    return hmac.new(di._subkey(key, "photo"), data, hashlib.sha256).hexdigest()[:32]


def own_photo_path(handle: str, path: Any) -> bool:
    """`path` is a photo leaf in THIS person's own folder (what a read follows; anything else is not theirs)."""
    import re  # noqa: PLC0415

    return isinstance(path, str) and re.fullmatch(re.escape(person_media_folder(handle)) + r"photo-[0-9a-f]{32}\.yobj",
                                                  path) is not None


def public_profile_path(handle: str) -> str:
    """Where a person's public profile is filed in the directory book (one per person)."""
    return f"/profiles/{_shard(handle)}/{handle}.yobj"


# ---- the image itself -----------------------------------------------------------------------------------------

def _dimensions(data: bytes, fmt: str) -> Optional[dict]:
    """`{width, height}` from the header of a PNG, JPEG or WebP — no decoder needed. None when it cannot be read."""
    try:
        if fmt == "PNG":
            if data[12:16] != b"IHDR":
                return None
            w, h = struct.unpack(">II", data[16:24])
        elif fmt == "JPEG":
            i, w, h = 2, 0, 0
            while i + 4 <= len(data):
                if data[i] != 0xFF:
                    return None
                marker = data[i + 1]
                if marker == 0xFF:                                # fill byte
                    i += 1
                    continue
                if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                    i += 2
                    continue
                seg = struct.unpack(">H", data[i + 2:i + 4])[0]
                if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                    h, w = struct.unpack(">HH", data[i + 5:i + 9])
                    break
                if marker in (0xD9, 0xDA) or seg < 2:             # end of image / start of scan before a frame
                    return None
                i += 2 + seg
        elif fmt == "WEBP":
            chunk = data[12:16]
            if chunk == b"VP8 ":
                if data[23:26] != b"\x9d\x01\x2a":
                    return None
                w, h = (v & 0x3FFF for v in struct.unpack("<HH", data[26:30]))
            elif chunk == b"VP8L":
                if data[20] != 0x2F:
                    return None
                b = int.from_bytes(data[21:25], "little")
                w, h = (b & 0x3FFF) + 1, ((b >> 14) & 0x3FFF) + 1
            elif chunk == b"VP8X":
                w = int.from_bytes(data[24:27], "little") + 1
                h = int.from_bytes(data[27:30], "little") + 1
            else:
                return None
        else:
            return None
    except (struct.error, IndexError):
        return None
    return {"width": int(w), "height": int(h)} if w > 0 and h > 0 else None


class _Refused(ValueError):
    pass


def _has_pillow() -> bool:
    try:
        import PIL  # noqa: F401,PLC0415
        return True
    except ImportError:
        return False


def _clean(data: bytes, fmt: str) -> dict:
    """Decode the photo and re-encode ONLY ITS PIXELS: the EXIF orientation is applied first, then everything else
    is dropped — EXIF (and so GPS), XMP, IPTC, ICC, PNG text and eXIf chunks, WebP EXIF/XMP, comments, later frames
    (`content.residents_images.open_oriented` + `pixels_only`). Stored in its own format, at most STORE_SIDE px a
    side, with a 64 px thumbnail (JPEG, or PNG when it has transparency).

    Returns `{bytes, content_type, dimensions, thumb: (bytes, content_type)}`. Raises `_Refused` without Pillow
    (an unstripped original is never stored) and for a photo Pillow cannot decode."""
    if not _has_pillow():
        raise _Refused(NO_PILLOW)
    import io  # noqa: PLC0415

    from content import residents_images as ri  # noqa: PLC0415

    def encode(im, as_fmt: str, alpha: bool) -> tuple:
        out = io.BytesIO()
        if as_fmt == "JPEG":
            im.save(out, format="JPEG", quality=90, optimize=True)
        elif as_fmt == "WEBP":
            im.save(out, format="WEBP", quality=90)
        else:
            im.save(out, format="PNG", optimize=True)
        return out.getvalue()

    with ri.decoding(lambda _status, reason: _Refused(reason)):
        try:
            im = ri.open_oriented(data, fmt, max_side=MAX_SIDE, max_pixels=MAX_PIXELS[fmt], fit=STORE_SIDE,
                                  too_large="the photo is {w}×{h}; that is more than this place decodes",
                                  unreadable="the photo cannot be read as the image it says it is")
        except ri.ImageRefused as exc:
            raise _Refused(exc.reason) from None
        clean, alpha = ri.pixels_only(im)
        stored = encode(clean, fmt, alpha)
        small = clean.copy()
        small.thumbnail((THUMB_SIDE, THUMB_SIDE))
        thumb_fmt = "PNG" if alpha else "JPEG"
        thumb = encode(small, thumb_fmt, alpha)
    ctype = {"JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp"}
    return {"bytes": stored, "content_type": ctype[fmt],
            "dimensions": {"width": clean.size[0], "height": clean.size[1]},
            "thumb": (thumb, ctype[thumb_fmt])}


def _check_photo(image_b64: Any, content_type: Any) -> tuple:
    """`(data, fmt, dimensions)` or raises `_Refused` with the sentence the answer gives."""
    if content_type not in PHOTO_TYPES:
        raise _Refused(f"a photo is one of {sorted(PHOTO_TYPES)}")
    if not isinstance(image_b64, str) or len(image_b64) > (MAX_PHOTO_BYTES * 4) // 3 + 8:
        raise _Refused(f"a photo is at most {MAX_PHOTO_BYTES // (1024 * 1024)} MB")
    try:
        data = base64.b64decode(image_b64, validate=True)
    except (binascii.Error, ValueError):
        raise _Refused("image_b64 is not base64") from None
    if not data:
        raise _Refused("the photo is empty")
    if len(data) > MAX_PHOTO_BYTES:
        raise _Refused(f"a photo is at most {MAX_PHOTO_BYTES // (1024 * 1024)} MB (this one is {len(data)} bytes)")
    from content.residents_images import sniff  # noqa: PLC0415

    fmt = PHOTO_TYPES[content_type]
    if sniff(data) != fmt:
        raise _Refused(f"the bytes are not a {content_type} (their magic bytes say otherwise)")
    dims = _dimensions(data, fmt)
    if dims is None:
        raise _Refused("the photo's header cannot be read")
    if max(dims["width"], dims["height"]) > MAX_SIDE or dims["width"] * dims["height"] > MAX_PIXELS[fmt]:
        raise _Refused(f"the photo is {dims['width']}×{dims['height']}; at most {MAX_SIDE} px a side and "
                       f"{MAX_PIXELS[fmt] // 1_000_000} megapixels for a {content_type}")
    return data, fmt, dims


def _valid_handle(handle: Any) -> bool:
    from content import directory_identity as di  # noqa: PLC0415

    try:
        di.actant_path(handle)
        return True
    except (TypeError, ValueError):
        return False


# ---- the write ---------------------------------------------------------------------------------------------

def put_photo(ctx: Any, *, directory: dict, deployment: dict, handle: str, image_b64: Any, content_type: Any,
              dry_run: bool = False, now: Optional[str] = None) -> dict:
    from content.files import ypath_for  # noqa: PLC0415
    from content.leaf import build_media_leaf  # noqa: PLC0415
    from content.tree import canonical_json  # noqa: PLC0415

    from .onboarding import _anchored_root, _pinned_anchor  # noqa: PLC0415

    if not _valid_handle(handle):
        return {"status": "missing", "reason": NO_ONE, "handle": handle}
    signer = None if dry_run else getattr(ctx, "signer", None)
    db, people = _people(ctx, directory, deployment, signer=signer)
    doc = people.identity(handle)
    if doc is None:
        return {"status": "missing", "reason": NO_ONE, "handle": handle}
    # EVERY CHECK FIRST: the type, size, magic bytes and declared canvas (no decode), then the decode and the
    # metadata strip, then the record built and validated against a placeholder address. Nothing is uploaded until
    # all of them have passed.
    try:
        data, fmt, _declared = _check_photo(image_b64, content_type)
        clean = _clean(data, fmt)
    except _Refused as exc:
        return {"status": "routed", "reason": str(exc), "handle": handle}
    stored, thumb = clean["bytes"], clean["thumb"]
    path = photo_path(handle, photo_id(db.key, stored))
    out = {"handle": handle, "path": path, "sha256": hashlib.sha256(stored).hexdigest(), "bytes": len(stored),
           "content_type": clean["content_type"], "dimensions": clean["dimensions"],
           "thumbnail": {"content_type": thumb[1], "bytes": len(thumb[0]),
                         "sha256": hashlib.sha256(thumb[0]).hexdigest()},
           "before": doc.get("photo")}

    def record(kuri: str, thumb_kuri: str) -> dict:
        yobj = build_media_leaf(db.book_uuid, kuri, mime_type=clean["content_type"], size=len(stored),
                                dimensions=clean["dimensions"], thumbnail=ypath_for(db.book_uuid, thumb_kuri),
                                label=f"photo {handle}", description="A person's photo in the directory.")
        yobj["thumbnail"]["mime_type"] = thumb[1]
        return yobj

    placeholder = "blake3://" + "0" * 64
    try:
        record(placeholder, placeholder)                  # the record validates BEFORE any blob is uploaded
    except ValueError as exc:
        return {"status": "routed", "handle": handle, "reason": f"the photo record would not be valid "
                                                                f"({type(exc).__name__})"}
    if dry_run:
        return {"status": "planned", **out}

    stamp = now or _now()
    actor = getattr(signer, "ss58_address", None) or "custodian"
    root = _anchored_root(db)
    if not db.has_path(path):
        # FROM HERE A FAILURE LEAVES: the sealed photo and thumbnail blobs in the store, attested on the channel and
        # pointed at by no leaf (as an identity blob put and never pointed at) — nothing in the tree, the identity
        # unchanged, nothing anchored. A re-run files the same photo at the same path.
        kuri = db.archiver.upload(stored, db.channel_id, key=db.key, signer=signer)
        thumb_kuri = db.archiver.upload(thumb[0], db.channel_id, key=db.key, signer=signer)
        db.file_leaf(path, canonical_json(record(kuri, thumb_kuri)).encode("utf-8"), signer=signer,
                     ytype=IMAGE_YTYPE)
    if doc.get("photo") != path:
        people.update(handle, actor=actor, now=stamp, photo=path)
    if not db.pending:
        return {"status": "done", **out, "unchanged": True}
    _pinned_anchor(db, root, signer=signer, now=stamp)
    copies = list(refresh_copies(_raw(ctx), people, handle, signer=signer, now=stamp).values())
    return {"status": "done", **out, "updated_by": actor, "updated_at": stamp, "copies": copies}


@tool("directory_put_photo")
def directory_put_photo(ctx: Any, *, handle: str, image_b64: str, content_type: str, deployment: dict,
                        directory: dict, dry_run: bool = False, now: Optional[str] = None) -> dict:
    """The custodian files a person's photo and points `identity.photo` at it. Answers `{tool, status:
    planned|done|routed|missing, reason?, handle, path, sha256, bytes, content_type, dimensions, thumbnail: {content_type,
    bytes, sha256} | null, before, updated_by?, updated_at?, copies?}`; `dry_run` writes nothing."""
    try:
        out = put_photo(ctx, directory=directory, deployment=deployment, handle=handle, image_b64=image_b64,
                        content_type=content_type, dry_run=bool(dry_run), now=now)
    except Exception as exc:  # noqa: BLE001
        from .onboarding import anchor_failure  # noqa: PLC0415
        return {"tool": "directory_put_photo", "status": "failed", "handle": handle,
                "reason": anchor_failure(exc, f"could not file this photo ({type(exc).__name__})")}
    return {"tool": "directory_put_photo", **out}


# ---- the reads (no signer) ----------------------------------------------------------------------------------

def _read_people(ctx: Any, directory: dict, deployment: dict):
    return _people(ctx, directory, deployment, signer=None)


def _blob(db: Any, yobj: dict, field: str) -> Optional[bytes]:
    """The bytes a `{field: {ypath}}` edge of `yobj` names in THIS book, or None when it names none."""
    from content.navigate import leaf_source  # noqa: PLC0415

    src = leaf_source(yobj, field=field)
    if src is None or src[0] != db.book_uuid:
        return None
    return db.archiver.retrieve(src[1], db.channel_id, key=db.key)


def _image_yobj(db: Any, handle: str, path: Any) -> Optional[dict]:
    """The image yObj at `path` — only when `path` is a photo leaf in THIS person's own folder; anything else
    `identity.photo` might name (another person's photo, another record, a path outside the book) is not followed."""
    if not own_photo_path(handle, path) or not db.has_path(path):
        return None
    rec = json.loads(db.retrieve(path))
    return rec if isinstance(rec, dict) and rec.get("ytype") == IMAGE_YTYPE else None


@tool("directory_photo")
def directory_photo(ctx: Any, *, handle: str, deployment: dict, directory: dict) -> dict:
    """One person's photo, the bytes inline: `{tool, status: ok|none|routed|missing, reason?, content_type,
    bytes_b64, sha256, path}`. `none` when they have no photo; `missing` when the handle names no one; routed when
    `identity.photo` names anything but a photo in their own folder (`/media/people/<shard>/<handle>/`).
    Integrity rides on the blob's content address (the kuri the record names)."""
    name = "directory_photo"
    if not _valid_handle(handle):
        return {"tool": name, "status": "missing", "reason": NO_ONE, "handle": handle}
    try:
        db, people = _read_people(ctx, directory, deployment)
        doc = people.identity(handle)
        if doc is None:
            return {"tool": name, "status": "missing", "reason": NO_ONE, "handle": handle}
        path = doc.get("photo")
        if not path:
            return {"tool": name, "status": "none", "handle": handle}
        rec = _image_yobj(db, handle, path)
        data = _blob(db, rec, "source") if rec else None
        if data is None:
            return {"tool": name, "status": "routed", "handle": handle,
                    "reason": "the photo on record is not a photo in this person's own folder of the directory "
                              "book; it is not followed"}
        sha = hashlib.sha256(data).hexdigest()
        return {"tool": name, "status": "ok", "handle": handle, "path": path,
                "content_type": (rec.get("source") or {}).get("mime_type"),
                "bytes_b64": base64.b64encode(data).decode("ascii"), "sha256": sha}
    except Exception as exc:  # noqa: BLE001
        return {"tool": name, "status": "failed", "handle": handle,
                "reason": f"could not read the photo ({type(exc).__name__})"}


@tool("directory_photo_thumbs")
def directory_photo_thumbs(ctx: Any, *, handles: list, deployment: dict, directory: dict) -> dict:
    """Each person's 64 px thumbnail: `{tool, status: ok|routed, reason?, thumbs: {handle: {content_type,
    bytes_b64, sha256} | null}}`. At most 200 handles a call (more is routed). A handle that names no one, a
    person with no photo, a photo with no thumbnail, or an `identity.photo` outside their own folder maps to null; one unreadable thumbnail never fails the
    batch."""
    name = "directory_photo_thumbs"
    if not isinstance(handles, list) or not all(isinstance(h, str) for h in handles):
        return {"tool": name, "status": "routed", "reason": "handles is a list of handles"}
    wanted = list(dict.fromkeys(handles))
    if len(wanted) > MAX_THUMBS:
        return {"tool": name, "status": "routed", "reason": f"at most {MAX_THUMBS} handles per call"}
    try:
        db, people = _read_people(ctx, directory, deployment)
    except Exception as exc:  # noqa: BLE001
        return {"tool": name, "status": "failed", "reason": f"could not read the directory ({type(exc).__name__})"}
    from content.residents_images import sniff  # noqa: PLC0415

    thumbs: dict = {}
    for h in wanted:
        thumbs[h] = None
        if not _valid_handle(h):
            continue
        try:
            doc = people.identity(h)
            rec = _image_yobj(db, h, (doc or {}).get("photo"))
            data = _blob(db, rec, "thumbnail") if rec else None
        except Exception:  # noqa: BLE001 — one unreadable thumbnail leaves that card without a photo
            continue
        if not data:
            continue
        ctype = (rec.get("thumbnail") or {}).get("mime_type") or {
            "JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp"}.get(sniff(data))
        if ctype:
            thumbs[h] = {"content_type": ctype, "bytes_b64": base64.b64encode(data).decode("ascii"),
                         "sha256": hashlib.sha256(data).hexdigest()}
    return {"tool": name, "status": "ok", "thumbs": thumbs}


def _links_to(rec: dict, target: str) -> bool:
    """`rec` has the subject edge to `target`: PROFILE_SUBJECT_PREDICATE, and no other predicate, counts."""
    return any(isinstance(e, dict) and e.get("predicate") == PROFILE_SUBJECT_PREDICATE and e.get("yobj") == target
               for e in rec.get("graph") or [])


@tool("directory_public_profile")
def directory_public_profile(ctx: Any, *, handle: str, deployment: dict, directory: dict) -> dict:
    """The person's public profile: `{tool, status: ok|none|missing, reason?, profile, path?}` — the
    `public_profile` yObj at their profile path whose `graph` links to their actant (and so their identity).
    `none` when there is none (the usual answer: nothing files one yet); `missing` when the handle names no one."""
    from content import directory_identity as di  # noqa: PLC0415

    name = "directory_public_profile"
    if not _valid_handle(handle):
        return {"tool": name, "status": "missing", "reason": NO_ONE, "handle": handle}
    try:
        db, people = _read_people(ctx, directory, deployment)
        if people.identity(handle) is None:
            return {"tool": name, "status": "missing", "reason": NO_ONE, "handle": handle}
        path = public_profile_path(handle)
        rec = json.loads(db.retrieve(path)) if db.has_path(path) else None
    except Exception as exc:  # noqa: BLE001
        return {"tool": name, "status": "failed", "handle": handle,
                "reason": f"could not read the public profile ({type(exc).__name__})"}
    if not (isinstance(rec, dict) and rec.get("ytype") == PUBLIC_PROFILE_YTYPE
            and _links_to(rec, di.actant_path(handle))):
        return {"tool": name, "status": "none", "handle": handle, "profile": None}
    return {"tool": name, "status": "ok", "handle": handle, "profile": rec, "path": path}
