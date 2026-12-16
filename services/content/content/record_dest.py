"""Where an uploaded file's RECORD goes — the Reading Room's rule, lifted so a second uploader (the mnembyte
drive) files into a folder exactly as the room does, and a file uploaded either way reads the same.

The preservation model: the bytes go to the content store BY ADDRESS and the folder holds ONE yObj per file
(`/<folder>/<name>.yobj`), its `source.ypath` naming the bytes. No date shard here — sharding is a codebook
rule for leaves that ARE content; a folder of records is navigated by the names people gave it.

Segments are URL-FRIENDLY (`url_name`): a path is a URL, a scan link and a `source.ypath` someone will
paste, so the address is normalized once at the door and the person's own name is kept as the record's
`label`. Byte-for-byte the rule in `readingroom/staging.py` (which raises its own `JoinError`; this raises
`ValueError`).
"""
from __future__ import annotations

import os
import unicodedata

_URL_KEEP = set("abcdefghijklmnopqrstuvwxyz0123456789._-")


def url_name(segment: str) -> str:
    """A URL-friendly segment: accents folded (NFKD), lowercased, whitespace → `-`, everything outside
    `[a-z0-9._-]` removed, runs of `.`/`-`/`_` collapsed (a `.` wins, so an extension survives), leading and
    trailing `.`/`-`/`_` dropped. A name that normalizes to nothing is refused."""
    folded = unicodedata.normalize("NFKD", str(segment or ""))
    ascii_ = "".join(ch for ch in folded if not unicodedata.combining(ch)).lower()
    out: list = []
    for ch in ascii_:
        if ch.isspace():
            ch = "-"
        if ch not in _URL_KEEP:
            continue
        if ch in "._-" and out and out[-1] in "._-":
            if ch == ".":
                out[-1] = "."
            continue
        out.append(ch)
    name = "".join(out).strip("._-")
    if not name:
        raise ValueError(f"{segment!r} normalizes to nothing URL-friendly — give it a name with letters or digits")
    return name


def folder_base(folder: str) -> str:
    raw = str(folder or "").strip("/")
    segs = raw.split("/") if raw else []
    if not segs:
        segs = ["files"]
    if any(seg in ("", ".", "..") or any(c < " " for c in seg) for seg in segs):
        raise ValueError("folder must be a simple path — no empty, '.' or '..' segments")
    return "/" + "/".join(url_name(seg) for seg in segs)


def record_dest(folder: str, filename: str) -> str:
    """`/<folder>/<filename>.yobj`, every segment URL-friendly; `.yobj` is appended unless the name carries
    it already (an import IS a record). A missing name, or one starting with a dot, is refused."""
    base = folder_base(folder)
    raw = os.path.basename(str(filename or "")).replace("\\", "_")
    if not raw or raw.startswith("."):
        raise ValueError("a filename is required (and it may not start with a dot)")
    is_record = raw.endswith(".yobj")
    name = url_name(raw[:-5] if is_record else raw)
    return f"{base}/{name}.yobj"


def numbered(dest: str, n: int) -> str:
    """`/f/photo.jpg.yobj` → `/f/photo-2.jpg.yobj` — the name a second file of the same name gets."""
    folder, leaf = dest.rsplit("/", 1)
    stem = leaf[:-5]
    if "." in stem:
        head, ext = stem.rsplit(".", 1)
        return f"{folder}/{head}-{n}.{ext}.yobj"
    return f"{folder}/{stem}-{n}.yobj"
