"""mnembyte — the mnem drive. A link that is a folder.

The tenant's concierge (or the tenant by hand) asks `POST /links` for a link into one folder of one book;
the drive files the link's record in that book and answers a URL. Whoever holds the URL can, until it
expires:

    upload  drop files into the folder — any size up to the link's ceilings. The browser sends the bytes
            straight to the tenant's draft bucket over a resumable session; the drive streams them into the
            book (sealed, chunked, anchored) and counts them on the link's record.
    read    list the folder (or the one file) and download what is in it. The drive decrypts with the book
            key it holds; the holder holds nothing. Items the archive marked `non_distributable` are never
            listed and never served.

THE WALLS (each is a test in tests/test_app.py):
- a forged, expired or revoked link, or one whose record disagrees with it, is one 401 with no detail;
- a path outside the link's scope is a 404 (nothing is confirmed to exist), and so is a dot-folder;
- ceilings are checked before an upload session opens AND again when the bytes are counted;
- the drive writes only into the link's own book, as its own seat; the holder is attribution;
- read links never serve a `non_distributable` item and never list the book's own bookkeeping;
- the API bearer is compared in constant time and never logged; every write is one anchored commit
  whose message names the link.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import mimetypes
import re
import secrets
import threading
import time
import unicodedata
from typing import Any, Callable, Optional
from urllib.parse import quote

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from starlette.concurrency import run_in_threadpool

from content import distributable
from content import drive_link as dl
from content import drive_sign as ds
from content import drive_types
from content import reqauth
from content import navigate
from content import site as st
from content import threat_scan as ts
from content.chunked import ChunkedError, SealProgress
from content.record_dest import folder_base, numbered, record_dest

from .refuel import FloatEmpty
from . import pages
from . import rescan
from . import safety
from .book import BookNotReady, DriveBook, PushFailed, iso
from .drafts import DraftStore
from .state import LocalState

log = logging.getLogger("mnembyte")

HEAD_LIMIT = 32 * 1024 * 1024          # a file this small is read whole for metadata + a thumbnail
MAX_RECEIVED = 500                     # files the drop page lists as removable (one batched read)
MAX_KEPT_DEPTH = 8                     # folders a sent folder may keep under the link's scope
MAX_SCANNED = 2000                     # records read in all when listing what a link brought
MAX_RECEIVED_FOLDERS = 50              # folders that list walks in all
MAX_KEPT_SEGMENT = 200                 # characters in any one kept folder or file name (a filesystem holds 255)
RESERVE_SECONDS = 24 * 3600            # an upload that never completes stops holding its ceiling after this
MAX_PIECES = 8                         # sessions one upload may be sent through side by side (compose takes 32)
MIN_PIECE_BYTES = 32 * 1024 * 1024     # a piece smaller than this is not worth a connection of its own
_TICKET_DOMAIN = b"mnembyte-upload-ticket:v1"
_INLINE_MIMES = set(pages.INLINE_MIMES)   # what the viewer shows in the page (pages.py says why each)
# A player's ranged request is answered with at most this much (a SHORT 206: Content-Length and Content-Range
# say so, and every browser asks again for the next piece). iOS Safari will not seek a 206 without a declared
# length, and Cloud Run refuses to declare one over 32 MiB — so an open-ended `bytes=N-` on a large video would
# otherwise go out chunked and the phone could not skip. Downloads (no `inline=1`) keep the whole range.
MEDIA_PIECE = 16 * 1024 * 1024
THUMB_MAX = 2 * 1024 * 1024       # a preview picture is ~10-60 KB (320 px JPEG); anything larger is not one
# …and it is SMALL: the drive makes 320 px ones. A record's `thumbnail.ypath` is an edge its writer chose, so a
# writer of the book could aim it at any JPEG blob in the book (a withheld photo, one outside a link's scope);
# refusing anything wider or taller than this keeps the worst case a preview, never the original.
THUMB_SIDE_MAX = 480


EXIF_HEAD = 128 * 1024          # a JPEG's EXIF block (APP1) is at most 64 KiB and comes first: this reaches it.
# (A sealed source reads whole chunks, so the I/O is the picture's first chunk — up to 8 MiB — not 128 KiB.)


def exif_thumbnail(data: bytes) -> Optional[bytes]:
    """The preview picture a camera or phone stored INSIDE a JPEG (EXIF IFD1: JPEGInterchangeFormat / Length),
    read from the file's first bytes — nothing is decoded or made. None when the file carries none."""
    if not data.startswith(b"\xff\xd8"):
        return None
    i, n = 2, len(data)
    while i + 4 <= n:
        if data[i] != 0xFF:
            return None
        m = data[i + 1]
        if m == 0xFF:
            i += 1
            continue
        if m == 0x01 or 0xD0 <= m <= 0xD8:
            i += 2
            continue
        if m in (0xD9, 0xDA):
            return None
        seg = int.from_bytes(data[i + 2:i + 4], "big")
        if seg < 2:
            return None
        if m == 0xE1 and data[i + 4:i + 10] == b"Exif\x00\x00":
            return _tiff_thumbnail(data[i + 10:i + 2 + seg])
        i += 2 + seg
    return None


def _tiff_thumbnail(t: bytes) -> Optional[bytes]:
    order = {b"II": "little", b"MM": "big"}.get(t[:2])
    if order is None or len(t) < 8:
        return None

    def u(off: int, size: int) -> Optional[int]:
        return int.from_bytes(t[off:off + size], order) if 0 <= off and off + size <= len(t) else None
    ifd0 = u(4, 4)
    count0 = u(ifd0, 2) if ifd0 is not None else None
    if count0 is None:
        return None
    orientation = 1
    for k in range(min(count0, 64)):
        if u(ifd0 + 2 + 12 * k, 2) == 0x0112:                # Orientation (SHORT): how the PICTURE is turned
            orientation = u(ifd0 + 2 + 12 * k + 8, 2) or 1
    ifd1 = u(ifd0 + 2 + 12 * count0, 4)
    if not ifd1:
        return None
    count1 = u(ifd1, 2)
    if count1 is None:
        return None
    start = length = None
    for k in range(min(count1, 64)):
        tag = u(ifd1 + 2 + 12 * k, 2)
        value = u(ifd1 + 2 + 12 * k + 8, 4)
        if tag == 0x0201:
            start = value
        elif tag == 0x0202:
            length = value
    if not start or not length or start + length > len(t):
        return None
    thumb = t[start:start + length]
    if not thumb.startswith(b"\xff\xd8"):
        return None
    return _oriented(thumb, orientation) if 2 <= orientation <= 8 else thumb


def _oriented(thumb: bytes, orientation: int) -> bytes:
    """The preview carrying the PICTURE's orientation. A camera stores both unturned and turns them by the main
    picture's tag; the preview has no tag of its own, so a portrait photo's would show on its side. Browsers
    honour an EXIF Orientation in the JPEG itself: give the preview one (a minimal APP1 after its SOI)."""
    tiff = (b"II*\x00" + (8).to_bytes(4, "little") + (1).to_bytes(2, "little")
            + (0x0112).to_bytes(2, "little") + (3).to_bytes(2, "little") + (1).to_bytes(4, "little")
            + orientation.to_bytes(2, "little") + b"\x00\x00" + (0).to_bytes(4, "little"))
    app1 = b"\xff\xe1" + (2 + 6 + len(tiff)).to_bytes(2, "big") + b"Exif\x00\x00" + tiff
    return thumb[:2] + app1 + thumb[2:]


def jpeg_size(data: bytes) -> Optional[tuple]:
    """(width, height) from a JPEG's frame header, or None when `data` is not a JPEG with one."""
    if not data.startswith(b"\xff\xd8"):
        return None
    i, n = 2, len(data)
    while i + 4 <= n:
        if data[i] != 0xFF:
            return None
        m = data[i + 1]
        if m == 0xFF:                                   # fill byte
            i += 1
            continue
        if m == 0x01 or 0xD0 <= m <= 0xD8:              # markers without a length
            i += 2
            continue
        if m == 0xD9 or m == 0xDA:                      # end of image, or the scan began before any frame header
            return None
        seg = int.from_bytes(data[i + 2:i + 4], "big")
        if 0xC0 <= m <= 0xCF and m not in (0xC4, 0xC8, 0xCC):
            if i + 9 > n:
                return None
            return int.from_bytes(data[i + 7:i + 9], "big"), int.from_bytes(data[i + 5:i + 7], "big")
        if seg < 2:
            return None
        i += 2 + seg
    return None
_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")
# Cloud Run refuses an HTTP/1 response that DECLARES a body over 32 MiB (it answers 500, "Response size was
# too large"); a body with no declared length is streamed chunked and has no limit. So a download declares its
# length only below this, and a larger one (a video part, an archive) goes out chunked. The total size still
# reaches the client in `Content-Range` on a ranged request, and the folder page shows each file's size.
DECLARED_LENGTH_MAX = 30 * 1024 * 1024
_BOOK_ID = re.compile(r"[A-Za-z0-9-]{2,64}")       # a book uuid (or a test's short id) — nothing a chain read
                                                   # should be asked about otherwise
_NO_STORE = {"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer",
             "X-Content-Type-Options": "nosniff"}

Opener = Callable[[str, int], DriveBook]


def _b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _unb64u(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


class _Held(Exception):
    """The threat scan held the file: its held record is pushed, and nothing is sealed."""


class _NotScanned(Exception):
    """The file could not be judged safe (no scan, a changed file): nothing is sealed, the upload resumes."""


class _Refusal(Exception):
    def __init__(self, status: int, detail: str, extra: Optional[dict] = None):
        super().__init__(detail)
        self.status, self.detail, self.extra = status, detail, dict(extra or {})


def _invalid() -> _Refusal:
    return _Refusal(401, dl.LinkInvalid.public)


def _not_here() -> _Refusal:
    return _Refusal(404, "nothing here")


def piece_sizes(size: int, pieces: int) -> list:
    """How `size` bytes are cut into `pieces` in order: equal pieces, the last one taking what is left. The
    ONE place the cut is decided — start opens a session per piece at these sizes, complete counts each
    piece against them, and the page is told them rather than working them out."""
    if pieces <= 1:
        return [int(size)]
    each = -(-int(size) // pieces)
    return [each] * (pieces - 1) + [int(size) - each * (pieces - 1)]


class _KeptForLater(Exception):
    """An upload this drive cannot seal NOW, kept (draft and all) for when it can: the message is the holder's."""


#: The oldest seal progress a seal resumes from. Its chunks are referenced by nothing until the commit, so the
#: custodian's reaper (`ops/orphan-gc.py`) may take them once they pass its grace (48 hours by default): this,
#: plus the longest seal after it (~9 hours for 1 TB), stays under that. Older progress is dropped.
SEAL_PROGRESS_MAX_AGE = 24 * 3600


def progress_name(obj: str) -> str:
    """Where a seal of draft `obj` keeps how far it got (`drafts.DraftStore.put_note`)."""
    return f"{obj}.seal"


def piece_names(obj: str, pieces: int) -> list:
    """The draft objects an upload's pieces land in; a one-piece upload lands in `obj` itself."""
    return [obj] if pieces <= 1 else [f"{obj}.p{k}" for k in range(pieces)]


def inline_runner(job: Callable[[], None]) -> None:
    job()


def thread_runner(job: Callable[[], None]) -> None:  # pragma: no cover — exercised live
    threading.Thread(target=job, daemon=True).start()


def create_app(*, opener: Opener, drafts: DraftStore, link_secret: bytes, api_token: str,
               public_base: str, clock: Callable[[], float] = time.time,
               run_job: Callable[[Callable[[], None]], None] = thread_runner,
               upload_origin: Optional[str] = None, also_served_at: tuple = (), flush_seconds: float = 300.0,
               reserve_seconds: float = RESERVE_SECONDS, sites_apex: Optional[str] = None,
               chain_verify: Optional[Callable[[str, bytes, str], bool]] = None,
               is_actant: Optional[Callable[[str, str, int], bool]] = None,
               seat_address: Optional[str] = None, no_read_links: Any = (),
               book_status: Optional[Callable[[str, int], str]] = None,
               keep_awake: Optional[Callable[[], None]] = None, keep_awake_every: float = 60.0,
               shared: Any = None, seat_of: Optional[Callable[[str, int], Optional[str]]] = None,
               front: Any = None, front_fetch: Optional[Callable] = None,
               spaces_config: Any = None, spaces_opener: Optional[Callable[[str, int], Any]] = None,
               files_roles: Any = None,
               declared_length_max: int = DECLARED_LENGTH_MAX,
               scanner: Any = None) -> FastAPI:
    """`chain_verify` (the chain key's signature scheme) and `is_actant(address, book_uuid, channel)` (the
    chain's write ACL; it may RAISE when the chain cannot be read) open the SIGNED lane (`/signed/…`,
    `content.drive_sign`); without both, those routes answer 503. `seat_address` is the drive's own seat, so a
    book the seat cannot write is refused by name (`drive_not_actant`). `no_read_links` is the `(uuid, channel)`
    of each book a signed READ link is never made into (the tenant's team books). `book_status(uuid, channel)`
    answers `GET /status/{book}` (`deploy.GrantedBooks.status`); without it the route answers from the
    opener's own list.

    `keep_awake()` (a request to the drive's own public address) is called every `keep_awake_every` seconds
    WHILE any upload is waiting to be sealed or being sealed. A seal runs after its request has returned; with
    no page open, nothing else reaches the drive, and Cloud Run stops an instance it sees as idle — mid-seal
    (mummai 2026-11-19: the drive stopped while a 23-minute upload went straight to the bucket). So the page can
    honestly say "you can close this page" once a file has arrived.

    `shared` is where the drive's working state lives (`state.SharedState` over a store every instance reads, so
    the drive can run as many instances); without it, `state.LocalState` — this process, a book's writers on
    the book's own lock, as the drive has always been.

    `seat_of(uuid, channel)` names the seat that writes a book when the drive has MANY (`seats.SeatMap`, a seat
    per space); a refusal and `/status` then name that book's seat. Without it, every book's seat is
    `seat_address`.

    `front` (`front.FrontDoor`) mounts mnembyte.net's front door — the landing page, sign-in with mnem.com, the
    waiting list (plan row A3). Without it the drive serves no `/` at all, as before; `front_fetch` replaces the
    HTTP client it uses (tests). `spaces_config` (`spaces.SpacesConfig`, plan row A4b) gives the front door its
    spaces: the registry book and the custodian's request book, both opened through `spaces_opener` — an INTERNAL
    opener for the drive's own bookkeeping, never `opener` (which serves links: the custodian's request book must
    never be served, and `opener` rightly refuses it).

    `scanner` (`safety.HttpScanner`, mnemdrive security S4) checks every upload-link draft BEFORE it is sealed:
    clean and partial files are sealed with a `threat_scan` record in the same commit; suspicious and infected
    ones are HELD (moved to `held/` in the draft bucket, a held record filed, nothing sealed); a scan that cannot
    be had leaves the upload resumable. Without it, uploads are sealed unscanned, as before."""
    if not api_token or len(api_token) < 32:
        raise ValueError("the API token must be at least 32 characters")
    secret = bytes(link_secret)
    dl._check_secret(secret)
    ticket_key = hmac.new(secret, _TICKET_DOMAIN, hashlib.sha256).digest()
    base = public_base.rstrip("/")
    # every name this drive answers at: a signed ask bound to any of them is bound to THIS drive
    names = tuple(dict.fromkeys([base, *(str(o).rstrip("/") for o in also_served_at if o)]))
    no_read = frozenset((str(u), int(c)) for u, c in no_read_links)
    app = FastAPI(title="mnembyte", docs_url=None, redoc_url=None, openapi_url=None)
    # The reservations (an upload promised a place and a share of its link's ceiling, EXPIRING after
    # `reserve_seconds` — the #798 gate's M1; the recount at complete holds the line either way), the jobs and
    # each book's writers live in `work` (`state.py`). What stays here is this instance's own: its download
    # counts (flushed under the book's lease) and its sealing queue (it orders THIS instance's memory).
    work = shared if shared is not None else LocalState(clock=clock, reserve_seconds=reserve_seconds)
    state = {"downloads": {}, "flushed": clock()}
    guard = threading.Lock()
    # ONE FILE IS SEALED AT A TIME, across every book this drive serves. A seal holds a chunk of the file
    # in memory several times over (as read, as sealed, as sent); files arriving side by side, or pieces of
    # several files finishing together, must not multiply that by however many happened to finish. Each
    # book's own lock orders writers of that book; this orders the drive's memory. An upload whose turn
    # has not come reads `ingesting` to its page, exactly as one being sealed does.
    sealing = threading.Lock()
    state["sealing_order"] = []           # uploads waiting for, or holding, `sealing` — oldest first

    def _keep_awake_tick() -> bool:
        """One beat of the keep-awake: call `keep_awake` if a seal is queued or running. True if it called."""
        with guard:
            busy = bool(state["sealing_order"])
        if not busy or keep_awake is None:
            return False
        try:
            keep_awake()
        except Exception:  # noqa: BLE001 — a missed beat is retried on the next one
            log.warning("mnembyte: the keep-awake request failed", exc_info=True)
        return True
    app.state.keep_awake_tick = _keep_awake_tick
    if keep_awake is not None:
        def _keep_awake_loop() -> None:  # pragma: no cover — a daemon thread; `_keep_awake_tick` is tested
            while True:
                time.sleep(keep_awake_every)
                _keep_awake_tick()
        threading.Thread(target=_keep_awake_loop, daemon=True, name="mnembyte-keep-awake").start()

    def _phase(obj: str, **fields) -> None:
        """What the page shows while a file is archived: `queued` (with how many are ahead), `checking`,
        `sealing` (bytes sealed so far, since when), `recording` (the commit). Progress only — never the
        file's bytes, its key or anything a holder could not already see."""
        # a phase change is worth the wait; a byte count is not (a busy store skips one note)
        work.progress(obj, fields, wait=fields.get("phase") is not None)

    # ---- helpers -------------------------------------------------------------------------------------

    def now() -> int:
        return int(clock())

    def bearer_ok(request: Request) -> bool:
        got = request.headers.get("authorization", "")
        want = f"Bearer {api_token}"
        return hmac.compare_digest(got.encode("utf-8"), want.encode("utf-8"))

    def open_book(book_uuid: str, channel: int) -> DriveBook:
        try:
            return opener(str(book_uuid), int(channel))
        except (KeyError, ValueError, TypeError):
            raise _Refusal(404, "this drive does not serve that book")
        except BookNotReady as e:
            raise _Refusal(e.status, e.detail, extra={**e.extra, "code": e.code, "book": str(book_uuid),
                                                      "channel": int(channel)})

    def link_of(token: str) -> tuple:
        """(claim, record, book) for a token that opens, or a 401."""
        try:
            claim = dl.verify_token(secret, token, now=now())
        except dl.LinkInvalid:
            raise _invalid()
        if claim.mode == dl.SITE:                # a site link is its host; it never opens through a token
            raise _invalid()
        try:
            book = opener(claim.book_uuid, claim.channel)
        except (KeyError, ValueError, TypeError, BookNotReady):
            raise _invalid()
        try:
            rec = dl.check_record(book.record(dl.link_path(claim.jti)), claim, now=now())
        except dl.LinkInvalid:
            raise _invalid()
        return claim, rec, book

    def sign_ticket(body: dict) -> str:
        payload = _b64u(json.dumps(body, separators=(",", ":"), sort_keys=True).encode("utf-8"))
        return payload + "." + _b64u(hmac.new(ticket_key, payload.encode("ascii"), hashlib.sha256).digest())

    def open_ticket(ticket: str, claim: dl.LinkClaim) -> dict:
        try:
            payload, sig = ticket.split(".")
            want = _b64u(hmac.new(ticket_key, payload.encode("ascii"), hashlib.sha256).digest())
            if not hmac.compare_digest(sig.encode("ascii"), want.encode("ascii")):
                raise ValueError("sig")
            body = json.loads(_unb64u(payload))
        except Exception:  # noqa: BLE001
            raise _Refusal(404, "no such upload")
        if body.get("j") != claim.jti or body.get("b") != claim.book_uuid:
            raise _Refusal(404, "no such upload")
        return body

    exif_cache: dict = {}                               # (book, content identity) → the embedded preview, or b""
    # how many embedded previews are read at once: each reads the picture's first chunk whole (up to 8 MiB
    # sealed + 8 MiB open), and a page of thumbnails asks for dozens at once
    exif_gate = threading.BoundedSemaphore(3)

    def is_jpeg(rec: Optional[dict], name: str) -> bool:
        """One rule for "is this a JPEG" — the list and /t both ask it: a record by its source's type, else
        its label; a raw leaf by its name."""
        if isinstance(rec, dict) and isinstance(rec.get("source"), dict):
            label = str(rec.get("label") or (name[:-5] if name.endswith(".yobj") else name))
            return pages.file_mime(rec["source"].get("mime_type"), label) == "image/jpeg"
        return pages.file_mime(None, name) == "image/jpeg"
    walls_cache: dict = {}                              # (book, root, folder) → (withheld, records); bounded
    walls_lock = threading.Lock()

    def withheld_in(book: DriveBook, folder: str, entries: list, root: Optional[str]) -> tuple:
        """(withheld names, parsed records). FAILS CLOSED: if any record or licence in the folder could
        not be read or parsed, the whole folder is withheld — an unread report is a marker nobody saw.
        A complete answer is kept per (book, root, folder): a root names one tree for good, so it never goes
        stale — a page of thumbnails does not read the whole folder's records once per picture."""
        key = (book.book_uuid, root, folder) if root else None
        if key is not None:
            with walls_lock:
                hit = walls_cache.get(key)
            if hit is not None:
                return hit
        names = [e.name for e in entries if not e.is_folder]
        records, licences, complete = book.records_in(folder, names, root=root)
        if not complete:
            return set(names), records                  # never kept: the next ask reads again
        out = (distributable.withheld(names, records, licences), records)
        if key is not None:
            with walls_lock:
                if len(walls_cache) >= 64:
                    walls_cache.pop(next(iter(walls_cache)))
                walls_cache[key] = out
        return out

    def listing(book: DriveBook, scope: str, target: str) -> list:
        """The visible items at `target` (within `scope`): folders, source-bearing records, plain files —
        never a dot-name, never a withheld item, never a bare record (a report, a link)."""
        root = book.root()
        kind = "folder" if target == "/" else book.kind(target, root=root)   # the root has no parent to list it
        if kind is None:
            raise _not_here()
        folder = target if kind == "folder" else (target.rsplit("/", 1)[0] or "/")
        entries = book.entries(folder, root=root) or []
        refused, records = withheld_in(book, folder, entries, root)
        items = []
        for e in entries:
            if e.name.startswith(".") or (kind == "file" and e.path != target):
                continue
            if e.is_folder:
                items.append({"type": "folder", "name": e.name, "path": e.path})
                continue
            if e.name in refused:
                continue
            if e.name.endswith(".yobj"):
                rec = records.get(e.name)
                if not (isinstance(rec, dict) and isinstance(rec.get("source"), dict)):
                    continue
                items.append({"type": "file", "name": str(rec.get("label") or e.name[:-5]), "path": e.path,
                              "size": e.size, "mime": rec["source"].get("mime_type"),
                              # ask /t when the record names a thumbnail, or a JPEG may carry its own (EXIF);
                              # `thumb` means "ask", not "has": the page shows the kind when there is none
                              "thumb": book.has_thumbnail(rec) or is_jpeg(rec, e.name)})
                continue
            items.append({"type": "file", "name": e.name, "path": e.path, "size": e.size,
                          # a JPEG may carry its own preview (EXIF): the list asks /t, and shows the kind if not
                          **({"thumb": True} if is_jpeg(None, e.name) else {})})
        items.sort(key=lambda i: (i["type"] != "folder", i["name"].lower()))
        return items

    def actant(address: str, book_uuid: str, channel: int) -> Optional[bool]:
        """Is `address` a writer on the book's channel? None when the chain could not be asked."""
        if is_actant is None or not address:
            return None
        try:
            return bool(is_actant(address, str(book_uuid), int(channel)))
        except BookNotReady:
            return None                           # the chain is known to be down: said once, where it was seen
        except Exception:  # noqa: BLE001 — an unread chain is "unknown", never a yes
            log.warning("mnembyte: could not read the write ACL of channel %s", channel, exc_info=True)
            return None

    def seat_for(book_uuid: str, channel: int) -> Optional[str]:
        """The seat that writes this book: the book's own (a drive with a seat per space), else the drive's."""
        if seat_of is not None:
            try:
                got = seat_of(str(book_uuid), int(channel))
            except Exception:  # noqa: BLE001 — unread: fall back to the drive's own (a refusal still says why)
                log.warning("mnembyte: could not read which seat writes %s ch%s", book_uuid, channel, exc_info=True)
                got = None
            if got:
                return got
        return seat_address

    def not_seated(book_uuid: str, channel: int) -> _Refusal:
        seat = seat_for(book_uuid, channel)
        return _Refusal(409, f"the drive's seat {seat} is not a writer on this book — the custodian "
                             f"must grant_write it before the drive can file a link here",
                        extra={"code": "drive_not_actant", "seat": seat, "book": str(book_uuid),
                               "channel": int(channel)})

    def check_place(book: DriveBook, mode: str, scope: str) -> None:
        """May a `mode` link open `scope` of this book? The one set of rules both lanes mint under (the
        caller holds the book's lease, `work.lease`)."""
        root = book.root()
        kind = book.kind(scope, root=root)
        if mode == dl.READ:
            if kind is None:
                raise _Refusal(404, "nothing at that path to share")
            if kind == "file":
                folder = scope.rsplit("/", 1)[0] or "/"
                entries = book.entries(folder, root=root) or []
                refused, records = withheld_in(book, folder, entries, root)
                name = scope.rsplit("/", 1)[-1]
                if name in refused:
                    raise _Refusal(403, "that item is marked non_distributable — it may not be shared")
                rec = records.get(name)
                if name.endswith(".yobj") and not (isinstance(rec, dict) and isinstance(rec.get("source"), dict)):
                    raise _Refusal(400, "that path is a record, not a file")
        elif mode == dl.UPLOAD:
            if kind == "file":
                raise _Refusal(400, "an upload link opens a folder, and that path is a file")
            try:
                canonical = folder_base(scope)
            except ValueError as e:
                raise _Refusal(400, str(e))
            if canonical != scope:
                # uploads are filed at url-friendly paths; a scope that is not one would put every
                # upload OUTSIDE the link's own scope (the #798 gate's H2)
                raise _Refusal(400, f"an upload folder is a url-friendly path — use {canonical}")
        elif mode == dl.SITE:
            if not sites_apex:
                raise _Refusal(400, "this drive serves no sites (no sites apex is configured)")
            if kind != "folder":
                raise _Refusal(404 if kind is None else 400, "a site link opens a folder (the draft)")
        else:
            raise _Refusal(400, f"mode is one of {dl.MODES}")

    def land(book: DriveBook, rec: dict, message: str, *, types: bool = True) -> None:
        """File a link's record as one anchored commit (the caller holds the book's lease). A book the drive's own
        seat cannot write is refused BY NAME — before staging when the chain says so, and after a failed push
        when it is the reason — instead of an unexplained 500."""
        seat = seat_for(book.book_uuid, book.channel)
        if actant(seat, book.book_uuid, book.channel) is False:
            raise not_seated(book.book_uuid, book.channel)
        try:
            if types:
                book.ensure_types(now=now())
            book.stage_link(rec, now=now())
            book.push(now=now(), message=message)
        except PushFailed as e:
            if actant(seat, book.book_uuid, book.channel) is False:
                raise not_seated(book.book_uuid, book.channel) from e
            raise _Refusal(409, str(e))
        except BaseException as e:
            book.discard()
            if isinstance(e, Exception) and actant(seat, book.book_uuid, book.channel) is False:
                raise not_seated(book.book_uuid, book.channel) from e
            raise

    def signed(env: Any, scope: str, check: Callable[[Any], dict]) -> tuple:
        """`(signer, body, token, book)` for a request a WRITER of the book signed (`content.drive_sign`), or a
        refusal. In order: the signature and its freshness, the body the token was signed for, the book the
        token names, the drive the body names — any of those failing is ONE 401 that says nothing — then the
        body's own walls, the book this drive serves, and the chain's write ACL."""
        if chain_verify is None or is_actant is None:
            raise _Refusal(503, "this drive takes no signed requests")
        try:
            tok, deleg, body = ds.credential(env)
            addr = reqauth.verify_request(tok, deleg, chain_verify=chain_verify, now=now(),
                                          max_age_s=ds.MAX_AGE_SECONDS)
            # a delegation made for THIS lane lives ten minutes; a longer one was signed for something else
            ok = deleg.expiry - now() <= ds.DELEGATION_TTL_SECONDS + ds.MAX_AGE_SECONDS
            ok = ok and hmac.compare_digest(tok.kuri.encode("utf-8"), ds.scoped(scope, body).encode("utf-8"))
            named, drive = body.get("book"), body.get("drive")
            ok = ok and isinstance(named, str) and hmac.compare_digest(tok.book.encode("utf-8"),
                                                                       named.encode("utf-8"))
            ok = ok and isinstance(drive, str) and any(
                hmac.compare_digest(drive.rstrip("/").encode("utf-8"), name.encode("utf-8")) for name in names)
        except (ValueError, TypeError, reqauth.AuthError):
            ok = False
        if not ok:
            raise _Refusal(401, "not signed")
        try:
            body = check(body)
        except ValueError as e:
            raise _Refusal(400, f"bad request: {e}")
        # THE SIGNER'S SEAT FIRST: a key anyone can make must not get as far as opening a book (a worktree, a
        # key walk) before the chain has said it writes there. A book this drive does not serve reads as "not
        # a writer" here, the same 403 — which also stops this lane telling a stranger which books it serves.
        seated = actant(addr, body["book"], body["channel"])
        if seated is None:
            raise _Refusal(503, "the chain could not be read — try again")
        if not seated:
            raise _Refusal(403, "only a writer of this book may do that")
        book = open_book(body["book"], body["channel"])
        return addr, body, tok, book

    async def signed_json(request: Request) -> Any:
        """The envelope a signed POST carries as its JSON body — bounded before it is parsed."""
        try:
            declared = int(request.headers.get("content-length") or 0)
        except ValueError:
            declared = 0
        if declared > ds.MAX_JSON_BYTES:
            raise _Refusal(413, "a signed request is small")
        raw = await request.body()
        if len(raw) > ds.MAX_JSON_BYTES:
            raise _Refusal(413, "a signed request is small")
        try:
            return json.loads(raw)
        except ValueError:
            raise _Refusal(401, "not signed")

    def flush_downloads(force: bool = False) -> None:
        with guard:
            due = force or (clock() - state["flushed"] >= flush_seconds)
            if not due or not state["downloads"]:
                return
            pending, state["downloads"] = state["downloads"], {}
            state["flushed"] = clock()

        def job() -> None:
            for (book_uuid, channel, jti), n in pending.items():
                try:
                    book = opener(book_uuid, channel)
                    with work.lease(book):
                        try:
                            rec = book.record(dl.link_path(jti))
                            if not rec:
                                continue
                            book.stage_link(dl.record_use(rec, now=now(), downloads=n), now=now())
                            book.push(now=now(), message=f"mnembyte: {n} download(s) through link {jti}")
                        except Exception:
                            book.discard()          # inside the lock: never another writer's buffer
                            raise
                except FloatEmpty:                  # A5: no fees right now — keep the count for the next flush
                    with guard:
                        k = (book_uuid, channel, jti)
                        state["downloads"][k] = state["downloads"].get(k, 0) + n
                    log.warning("mnembyte: %d download(s) for link %s kept for later: the fee float is dry", n, jti)
                except Exception:  # noqa: BLE001 — a lost count is logged, never fatal to a download
                    log.exception("mnembyte: could not record %d download(s) for link %s", n, jti)
        run_job(job)

    app.state.flush_downloads = flush_downloads
    app.state.jobs = work.jobs
    app.state.work = work

    @app.exception_handler(FloatEmpty)
    async def _float_empty(request: Request, exc: FloatEmpty):
        """A5: a write made in a request (a link, a revoke, a delete) refused for want of chain fees says so
        plainly. (A download count is flushed in the background: it is kept for the next flush instead.)"""
        return JSONResponse({"detail": str(exc), "reason": "fee_float_empty"}, status_code=503,
                            headers={**_NO_STORE, "Retry-After": "600"})

    @app.exception_handler(_Refusal)
    async def _refused(request: Request, exc: _Refusal):
        if request.method == "GET" and request.url.path.startswith("/l/") and "/uploads/" not in \
                request.url.path and not request.url.path.endswith("/d"):
            return HTMLResponse(pages.refusal(exc.detail), status_code=exc.status, headers=pages.headers())
        return JSONResponse({**exc.extra, "detail": exc.detail}, status_code=exc.status, headers=_NO_STORE)

    @app.on_event("shutdown")
    def _shutdown() -> None:  # pragma: no cover — process lifecycle
        flush_downloads(force=True)

    # ---- routes ------------------------------------------------------------------------------------

    # `/health` is the one that works on Cloud Run: Google's front end reserves paths ending in `z`
    # (`/healthz` answers Google's own 404 and never reaches the app). `/healthz` stays for local runs.
    door_spaces = None
    if front is not None:
        from .front import register_front_door, urllib_fetch
        if spaces_config is not None:
            if spaces_opener is None:
                raise ValueError("spaces need their own opener (spaces_opener), never the one that serves links")
            if len(spaces_config.id_secret or b"") < 32:
                raise ValueError("spaces need their own id secret (32 bytes or more), never the link secret")
            from .spaces import BookDesk, Spaces
            reg, req = spaces_config.registry, spaces_config.requests
            door_spaces = Spaces(registry=lambda: spaces_opener(*reg),
                                 desk=BookDesk(lambda: spaces_opener(*req), clock=clock),
                                 seat=spaces_config.seat, project_id=spaces_config.project_id,
                                 namespace=spaces_config.namespace,
                                 lease=work.lease, clock=clock, secret=spaces_config.id_secret,
                                 book_ready=lambda u, c: opener(u, c) is not None)
        register_front_door(app, front, public_base=base, fetch=front_fetch or urllib_fetch, clock=clock, defer=run_job,
                            spaces=door_spaces)

    @app.get("/health")
    @app.get("/healthz")
    def healthz():
        return {"ok": True, "service": "mnembyte", "host": base}

    @app.get("/static/{name}")
    def static(name: str):
        got = pages.static(name)
        if got is None:
            return Response(status_code=404)
        return Response(got[0], media_type=got[1], headers={"Cache-Control": "public, max-age=300",
                                                             "X-Content-Type-Options": "nosniff"})

    @app.post("/links")
    async def mint(request: Request):
        if not bearer_ok(request):
            return JSONResponse({"detail": "unauthorized"}, status_code=401, headers=_NO_STORE)
        try:
            body = await request.json()
        except ValueError as e:
            raise _Refusal(400, f"bad request: {e}")
        # the checks read the book and the commit is anchored on the chain: off the event loop, like every
        # other writer, so a mint never stalls the downloads this one process is serving
        return await run_in_threadpool(_bearer_mint, body)

    def _bearer_mint(body: Any) -> JSONResponse:
        try:
            mode = body["mode"]
            scope = dl.normalize_scope(body["path"])
            book_uuid, channel = str(body["book"]), int(body["channel"])
            ttl_raw = body.get("ttl_days", 30)
            if isinstance(ttl_raw, bool):
                raise ValueError("ttl_days is a number of days, not a boolean")
            ttl, who = int(ttl_raw), str(body["for"])
        except (KeyError, ValueError, TypeError) as e:
            raise _Refusal(400, f"bad request: {e}")
        if "issued_by_address" in body:
            raise _Refusal(400, "bad request: issued_by_address is set by the signed lane, never by a caller")
        book = open_book(book_uuid, channel)
        with work.lease(book):
            check_place(book, mode, scope)
            jti = dl.new_jti()
            try:
                rec = dl.build_drive_link(jti=jti, mode=mode, book_uuid=book_uuid, channel=channel, path=scope,
                                          now=now(), ttl_days=ttl, issued_for=who, issued_by=body.get("by"),
                                          reason=body.get("reason"),
                                          max_file_bytes=legacy_default(book, body, "max_file_bytes"),
                                          max_total_bytes=legacy_default(book, body, "max_total_bytes"),
                                          preserve_folders=body.get("preserve_folders") or False,
                                          allow_types=body.get("allow_types"))
            except ValueError as e:
                raise _Refusal(400, str(e))
            check_legacy(book, rec)
            land(book, rec, f"mnembyte: {mode} link {jti} to {scope} for {who}")
        return JSONResponse({"url": link_url(rec), "jti": jti, "mode": mode, "path": scope,
                             "expires_at": rec["expires_at"], **_ceilings(rec)}, status_code=201,
                            headers=_NO_STORE)

    def link_url(rec: dict) -> str:
        """A site link's draft host, or the token URL an upload/read link opens (minted for its expiry)."""
        if rec["mode"] == dl.SITE:
            return f"https://{rec['site_label']}.sites.{sites_apex}/"
        token = dl.mint_token(secret, book_uuid=rec["book_uuid"], channel=int(rec["channel"]), path=rec["path"],
                              mode=rec["mode"], exp=dl.expires_unix(rec), jti=rec["jti"])
        return f"{base}/l/{token}"

    @app.get("/links")
    def list_links(request: Request):
        """Every link of one book, newest first: what the concierge lists and manages (status, not tokens)."""
        if not bearer_ok(request):
            raise _Refusal(401, "unauthorized")
        try:
            book = open_book(request.query_params["book"], int(request.query_params["channel"]))
        except (KeyError, ValueError):
            raise _Refusal(400, "book and channel are required")
        recs = sorted(book.link_records(), key=lambda r: str(r.get("issued_at")), reverse=True)
        return JSONResponse({"links": [dl.public_view(r) for r in recs]}, headers=_NO_STORE)

    @app.post("/links/{jti}/extend")
    async def extend_link(jti: str, request: Request):
        """A new expiry for a live link — the same jti and (for a site) the same host; an upload or read link
        gets a NEW url, because its token carries the expiry and the old one stops opening."""
        if not bearer_ok(request):
            raise _Refusal(401, "unauthorized")
        try:
            body = await request.json()
            book = open_book(str(body["book"]), int(body["channel"]))
            ttl = body.get("ttl_days", 30)
            path = dl.link_path(jti)
        except (KeyError, ValueError, TypeError) as e:
            raise _Refusal(400, f"bad request: {e}")
        if isinstance(ttl, bool) or not isinstance(ttl, int):
            raise _Refusal(400, f"ttl_days is one of {dl.TTL_DAYS}")
        with work.lease(book):
            rec = book.record(path)
            if not rec or rec.get("ytype") != dl.DRIVE_LINK_YTYPE:
                raise _Refusal(404, "no such link")
            if rec.get("mode") == dl.SITE and not sites_apex:
                raise _Refusal(400, "this drive serves no sites (no sites apex is configured)")
            try:
                out = dl.extend(rec, now=now(), ttl_days=ttl)
            except ValueError as e:
                raise _Refusal(400, str(e))
            land(book, out, f"mnembyte: extended link {jti} to {out['expires_at']}")
        return JSONResponse({"url": link_url(out), "jti": jti, "mode": out["mode"], "path": out["path"],
                             "expires_at": out["expires_at"]}, headers=_NO_STORE)

    def _api_record(request: Request, jti: str) -> tuple:
        if not bearer_ok(request):
            raise _Refusal(401, "unauthorized")
        try:
            book = open_book(request.query_params["book"], int(request.query_params["channel"]))
            path = dl.link_path(jti)
        except (KeyError, ValueError):
            raise _Refusal(400, "book, channel and a valid jti are required")
        rec = book.record(path)
        if not rec or rec.get("ytype") != dl.DRIVE_LINK_YTYPE:
            raise _Refusal(404, "no such link")
        return book, rec

    @app.get("/links/{jti}")
    def status(jti: str, request: Request):
        _, rec = _api_record(request, jti)
        return JSONResponse(dl.public_view(rec), headers=_NO_STORE)

    @app.delete("/links/{jti}")
    def revoke(jti: str, request: Request):
        book, _ = _api_record(request, jti)
        with work.lease(book):
            rec = book.record(dl.link_path(jti))
            if rec.get("revoked_at"):
                return JSONResponse(dl.public_view(rec), headers=_NO_STORE)
            out = dl.revoke(rec, now=now(), reason=request.query_params.get("reason"))
            land(book, out, f"mnembyte: revoked link {jti}", types=False)
        return JSONResponse(dl.public_view(out), headers=_NO_STORE)

    # ---- the signed lane: a writer of the book asks, with their own key (content.drive_sign) ------------

    @app.get("/status/{book_uuid}")
    def book_drive_status(book_uuid: str, request: Request):
        """Is this book on the drive? `{book, channel, drive, seat, state}` — `on` | `key_pending` | `off` |
        `unknown` | `unreadable` (see `GrantedBooks.status`). Public, like `/signed/about`: it says only what
        the chain already says, and it never opens a book or collects a key."""
        try:
            channel = int(request.query_params["channel"])
            if not _BOOK_ID.fullmatch(book_uuid or "") or not 0 < channel < 2 ** 32:
                raise ValueError(book_uuid)
        except (KeyError, ValueError):
            raise _Refusal(400, "book and a positive channel are required")
        if book_status is not None:
            state = book_status(book_uuid, channel)
        else:
            state = "on" if (book_uuid, channel) in set(getattr(opener, "allowed", ()) or ()) else "unknown"
        return JSONResponse({"book": book_uuid, "channel": channel, "drive": base, "seat": seat_for(book_uuid, channel),
                             "state": state, "read_links": (book_uuid, channel) not in no_read},
                            headers={"Cache-Control": "no-store"})

    @app.get("/signed/about")
    def signed_about():
        """What a reading room needs before it signs: the drive's name for itself (a signed body must carry
        it) and the drive's seat (the address a book's custodian grants write to). Nothing here is secret."""
        return JSONResponse({"drive": base, "names": list(names), "seat": seat_address,
                             "signed": chain_verify is not None and is_actant is not None,
                             "modes": list(ds.MODES), "ttl_days": list(dl.TTL_DAYS),
                             "types": list(drive_types.CATEGORIES)}, headers=_NO_STORE)

    def _signed_mint(env: Any) -> JSONResponse:
        addr, body, tok, book = signed(env, ds.MINT_SCOPE, ds.check_mint)
        book_uuid, channel = body["book"], body["channel"]
        mode, scope, who = body["mode"], dl.normalize_scope(body["path"]), body["for"]
        if mode == dl.READ and (book_uuid, channel) in no_read:
            raise _Refusal(403, "read links are never issued into a team book")
        jti = ds.jti_for(addr, tok.nonce)
        with work.lease(book):
            if book.record(dl.link_path(jti)) is not None:
                # the SAME signed request, presented again: the link it made is already in the book. This is
                # read-then-write under the book's LEASE (`work.lease`) against the live root, so it is whole
                # across instances too: a second instance reads the record the first one landed.
                raise _Refusal(409, "that signed request was already used")
            if ds.made_within(book.link_records(), addr, now=now()) >= ds.LINKS_PER_SIGNER_PER_HOUR:
                raise _Refusal(429, f"at most {ds.LINKS_PER_SIGNER_PER_HOUR} links an hour in one book")
            check_place(book, mode, scope)
            try:
                rec = dl.build_drive_link(jti=jti, mode=mode, book_uuid=book_uuid, channel=channel, path=scope,
                                          now=now(), ttl_days=body["ttl_days"], issued_for=who,
                                          issued_by=ds.ISSUED_BY, issued_by_address=addr,
                                          reason=body.get("reason"),
                                          max_file_bytes=legacy_default(book, body, "max_file_bytes"),
                                          max_total_bytes=legacy_default(book, body, "max_total_bytes"),
                                          preserve_folders=body.get("preserve_folders") or False,
                                          allow_types=body.get("allow_types"))
            except (ValueError, TypeError) as e:
                raise _Refusal(400, str(e))
            check_legacy(book, rec)
            land(book, rec, f"mnembyte: {mode} link {jti} to {scope} for {who}, asked by {addr}")
        return JSONResponse({"url": link_url(rec), "jti": jti, "mode": mode, "path": scope,
                             "expires_at": rec["expires_at"], **_ceilings(rec)}, status_code=201,
                            headers=_NO_STORE)

    @app.post("/signed/links")
    async def signed_mint(request: Request):
        """A link a WRITER of the book asks for: the same record, rules and ceilings as `POST /links`, for
        `upload` or `read`. The record names the verified signer (`issued_by_address`)."""
        env = await signed_json(request)
        return await run_in_threadpool(_signed_mint, env)

    @app.get("/signed/links")
    def signed_list(request: Request):
        """The LIVE upload and read links at or under one folder (or the whole book), newest first — status,
        never a token. `mine` marks the ones this signer made."""
        try:
            env = ds.from_header(request.headers.get(ds.HEADER))
        except ValueError:
            raise _Refusal(401, "not signed")
        addr, body, _tok, book = signed(env, ds.LIST_SCOPE, ds.check_list)
        scope, out = ds.list_scope(body), []
        for r in sorted(book.link_records(), key=lambda r: str(r.get("issued_at")), reverse=True):
            if r.get("mode") not in ds.MODES or not ds.is_live(r, now=now()):
                continue
            if scope is not None and not dl.within_scope(str(r.get("path") or ""), scope):
                continue
            out.append({**dl.public_view(r), "mine": r.get("issued_by_address") == addr})
        return JSONResponse({"links": out}, headers=_NO_STORE)

    def _signed_revoke(jti: str, env: Any) -> JSONResponse:
        addr, body, _tok, book = signed(env, ds.REVOKE_SCOPE, ds.check_revoke)
        if body["jti"] != jti:
            raise _Refusal(400, "bad request: the signed jti is not this link's")
        with work.lease(book):
            rec = book.record(dl.link_path(jti))
            if not rec or rec.get("ytype") != dl.DRIVE_LINK_YTYPE:
                raise _Refusal(404, "no such link")
            if rec.get("issued_by_address") != addr:
                raise _Refusal(403, "only the writer who made a link may revoke it here")
            if rec.get("revoked_at"):
                return JSONResponse(dl.public_view(rec), headers=_NO_STORE)
            out = dl.revoke(rec, now=now(), reason=body.get("reason") or "revoked by its maker")
            land(book, out, f"mnembyte: revoked link {jti}, asked by {addr}", types=False)
        return JSONResponse(dl.public_view(out), headers=_NO_STORE)

    @app.post("/signed/links/{jti}/revoke")
    async def signed_revoke(jti: str, request: Request):
        """Revoke a link the signer made. Idempotent. (Among writers this is order, not a wall: every writer
        of the book can write `/.links/` directly.)"""
        env = await signed_json(request)
        return await run_in_threadpool(_signed_revoke, jti, env)

    # ---- held files (mnemdrive security S5a): a writer lists them, and releases or discards one -----------
    # Who decides is any WRITER of the book (the same wall as making a link); the record keeps their address.
    # A release seals the quarantined bytes as they are — an override, never re-scanned — with the file's
    # sha256 taken by the seal; a discard files the record and drops the bytes. Both only out of `held`.

    def _held_key(held_object: str) -> str:
        return "held-decide:" + held_object

    @app.get("/signed/held")
    def signed_held(request: Request):
        """The files held at or under one folder (or the whole book), newest first — the custodian's to decide.
        A writer may read the whole record anyway; this is it, plus whether a release is under way."""
        try:
            env = ds.from_header(request.headers.get(ds.HEADER))
        except ValueError:
            raise _Refusal(401, "not signed")
        _addr, body, _tok, book = signed(env, ds.HELD_LIST_SCOPE, ds.check_list)
        out = []
        for r in book.scan_records(ds.list_scope(body)):
            if r.get("disposition") != ts.HELD:
                continue
            obj = r.get("held_object")
            out.append(safety.held_view(r, job=work.job(_held_key(obj)) if obj else None))
        out.sort(key=lambda r: str(r.get("scanned_at")), reverse=True)
        return JSONResponse({"held": out}, headers=_NO_STORE)

    def _held_record(book: DriveBook, body: dict) -> dict:
        """The held file's record — the request must name it EXACTLY (its own path, byte for byte, and its own
        quarantined object), and that object must be one of THIS book's uploads, through a link of this book
        whose folder holds the file: a writer of one book never seals or drops another book's held bytes."""
        try:
            rec = book.record(ts.scan_path(body["path"]))
        except ts.ScanError:
            raise _Refusal(400, "bad request: path is a file's path in the book")
        if not rec or rec.get("ytype") != ts.THREAT_SCAN_YTYPE or rec.get("path") != body["path"]:
            raise _Refusal(404, "no such held file")
        if rec.get("held_object") != body["held_object"]:
            raise _Refusal(409, "that is not the held file this request was signed for")
        jti = body["held_object"].split("/")[1]
        try:
            link = book.record(dl.link_path(jti))
        except ValueError:
            link = None
        if not link or link.get("ytype") != dl.DRIVE_LINK_YTYPE or link.get("book_uuid") != body["book"] or \
                not dl.within_scope(rec["path"] + ".yobj", str(link.get("path") or "")):
            raise _Refusal(409, "that held file did not come through a link of this book")
        return rec

    def _drop_held(obj: str) -> None:
        try:
            drafts.delete(obj)
        except Exception:  # noqa: BLE001 — the draft bucket's lifecycle rule for held/ removes what this could not
            log.exception("mnembyte: could not drop held draft %s", obj)

    def _signed_decide(env: Any) -> JSONResponse:
        addr, body, _tok, book = signed(env, ds.HELD_DECIDE_SCOPE, ds.check_decide)
        rec = _held_record(book, body)
        if rec.get("disposition") != ts.HELD:
            done = {ds.RELEASE: ts.RELEASED, ds.DISCARD: ts.DISCARDED}[body["action"]]
            if rec.get("disposition") == done:              # asked again: the same answer
                return JSONResponse(safety.held_view(rec), headers=_NO_STORE)
            raise _Refusal(409, f"this file was already {rec.get('disposition')}")
        if body["action"] == ds.DISCARD:
            busy = work.job(_held_key(body["held_object"]))
            if busy and busy.get("state") == "ingesting":
                raise _Refusal(409, "it is being released — wait for that to finish")
            with work.lease(book):
                rec = _held_record(book, body)
                if rec.get("disposition") != ts.HELD:
                    raise _Refusal(409, f"this file was already {rec.get('disposition')}")
                out = ts.discard(rec, now=now(), decided_by=addr)
                try:
                    book.stage_scan(out, now=now())
                    book.push(now=now(), message=f"mnembyte: discarded a held file, asked by {addr}")
                except BaseException:
                    book.discard()
                    raise
            _drop_held(body["held_object"])
            return JSONResponse(safety.held_view(out), headers=_NO_STORE)
        key = _held_key(body["held_object"])
        job = work.claim(key, {"state": "ingesting", "phase": "queued", "path": body["path"]},
                         decide=lambda j: j if j and j["state"] == "ingesting" else None)
        if job is not None:
            return JSONResponse(job, status_code=202, headers=_NO_STORE)
        work.own(key)
        with guard:
            state["sealing_order"].append(key)              # the keep-awake beats while it seals
        try:
            run_job(lambda: _release_held(book, body, addr, key))
        except BaseException:
            _unclaim(key)
            raise
        out = work.job(key) or {"state": "ingesting", "path": body["path"]}
        return JSONResponse(out, status_code=202 if out.get("state") == "ingesting" else 200, headers=_NO_STORE)

    def _release_held(book: DriveBook, body: dict, addr: str, key: str) -> None:
        obj, path = body["held_object"], body["path"]       # path == the record's own (`_held_record`)
        result = {"state": "failed", "path": path, "detail": "the drive could not release it — try again"}
        try:
            with sealing, work.lease(book):
                try:
                    rec = _held_record(book, body)
                    if rec.get("disposition") != ts.HELD:
                        raise _Refusal(409, f"this file was already {rec.get('disposition')}")
                    dest = rec["path"] + ".yobj"
                    if book.exists(dest):
                        raise _Refusal(409, "a file of that name is in the book now")
                    size = int(rec["size"])
                    hst = drafts.stat(obj)
                    if hst is None:
                        raise _Refusal(410, "the held file's bytes are gone (past the held/ lifecycle?)")
                    if hst.size != size:
                        raise _Refusal(409, "the held bytes are not the size the record names")
                    if not book.attest_manifest_only and size > dl.LEGACY_MAX_FILE_BYTES:
                        raise _Refusal(409, f"this drive takes files up to {dl.human_bytes(dl.LEGACY_MAX_FILE_BYTES)} "
                                            f"until its manifest-only switch is back on")
                    if book.fee_guard is not None:
                        book.fee_guard()
                    pin = {"generation": hst.generation} if hst.generation is not None else {}
                    sha = hashlib.sha256()
                    _phase(key, phase="sealing", sealed=0, sealing_since=iso(now()))
                    filename = path.rsplit("/", 1)[-1]
                    with _closing(drafts.open(obj, **pin)) as f:
                        out = book.stage_upload(
                            f, size=size, dest=dest, filename=filename,
                            mime=mimetypes.guess_type(filename)[0] or "application/octet-stream", now=now(),
                            head=None, observe=sha.update,   # flagged bytes: no metadata or thumbnail parsing
                            note={"uploaded_at": rec.get("scanned_at", iso(now())), "size": size,
                                  "uploaded_via": "mnembyte held release", "released_by": addr})
                    book.stage_scan(ts.release(rec, now=now(), decided_by=addr, kuri=out["kuri"],
                                               sha256=sha.hexdigest()), now=now())
                    book.push(now=now(), message=f"mnembyte: released a held file, asked by {addr}")
                    result = {"state": "done", "path": path, "kuri": out["kuri"], "size": out["size"]}
                except _Refusal as e:
                    book.discard()
                    result = {"state": "failed", "path": path, "detail": e.detail}
                except (ts.ScanError, FloatEmpty) as e:
                    book.discard()
                    result = {"state": "failed", "path": path, "detail": str(e)}
                except Exception:  # noqa: BLE001 — still held; the writer may ask again
                    book.discard()
                    log.exception("mnembyte: release of %s failed", obj)
                except BaseException:
                    book.discard()
                    raise
        finally:
            work.put(key, result, only_mine=True)
            work.disown(key)
            with guard:
                if key in state["sealing_order"]:
                    state["sealing_order"].remove(key)
        if result["state"] == "done":
            _drop_held(obj)

    @app.post("/signed/held/decide")
    async def signed_decide(request: Request):
        """Release (seal it, as it is) or discard (drop it) ONE held file. Discard answers when done; release
        answers 202 and seals in the background — `GET /signed/held` shows it until it is no longer held."""
        env = await signed_json(request)
        return await run_in_threadpool(_signed_decide, env)

    # ---- later scans (mnemdrive security S6): the daily re-scan, and a writer's "scan this folder now" ------
    # Every later scan files a new version of each file's threat_scan record — one commit per book per run; a
    # finding FLAGS the file and leaves it where it is (`rescan.py`).
    DAILY = "rescan:daily"

    def _served_books() -> list:
        return sorted(getattr(opener, "allowed", ()) or ())

    def _later_scan(key: str, build: Callable[[dict], list], trigger: str) -> None:
        """Build the work INSIDE the job (walking a book is one store read per node: never inside a request), then
        run it — [(book, candidates, message)], one book at a time — and keep the outcome under `key`."""
        result = {"state": "done", "trigger": trigger, "books": {}}
        try:
            try:
                jobs = build(result)
            except Exception as e:  # noqa: BLE001 — said in the outcome, never a crash
                log.exception("mnembyte: could not gather the files for a later scan")
                result["error"] = f"the files could not be gathered ({type(e).__name__})"
                jobs = []
            for book, candidates, message in jobs:
                _phase(key, phase="scanning", book=book.book_uuid, files=len(candidates))
                try:
                    out = rescan.run_book(book, candidates, scanner=scanner, drafts=drafts, now=now,
                                          trigger=trigger, lease=work.lease, message=message)
                    result["books"][book.book_uuid] = out.as_dict()
                except Exception as e:  # noqa: BLE001 — one book never stops the others
                    log.exception("mnembyte: later scan of book %s failed", book.book_uuid)
                    result["books"][book.book_uuid] = {"error": f"{type(e).__name__}"}
        finally:
            work.put(key, result, only_mine=True)
            work.disown(key)
            with guard:
                if key in state["sealing_order"]:
                    state["sealing_order"].remove(key)

    def _start_later_scan(key: str, build: Callable[[dict], list], trigger: str) -> JSONResponse:
        if scanner is None:
            raise _Refusal(503, "this drive has no scanner")
        job = work.claim(key, {"state": "ingesting", "phase": "queued", "trigger": trigger},
                         decide=lambda j: j if j and j["state"] == "ingesting" else None)
        if job is not None:
            return JSONResponse(job, status_code=202, headers=_NO_STORE)
        work.own(key)
        with guard:
            state["sealing_order"].append(key)              # the keep-awake beats while it scans
        try:
            run_job(lambda: _later_scan(key, build, trigger))
        except BaseException:
            _unclaim(key)
            raise
        out = work.job(key) or {"state": "ingesting", "trigger": trigger}
        return JSONResponse(out, status_code=202 if out.get("state") == "ingesting" else 200, headers=_NO_STORE)

    @app.post("/internal/rescan")
    def internal_rescan(request: Request):
        """The daily re-scan (Cloud Scheduler, with the drive's bearer): every file a link brought into a served
        book in the last 30 days, admitted or flagged. 202 while it runs; one run at a time."""
        if not bearer_ok(request):
            raise _Refusal(401, "unauthorized")

        def build(result: dict) -> list:
            jobs = []
            for uuid, channel in _served_books():
                try:                                     # one book that cannot be opened or read stops no other
                    book = open_book(uuid, channel)
                    cands = rescan.daily_candidates(book, now=now())
                except Exception as e:  # noqa: BLE001
                    log.exception("mnembyte: daily re-scan could not read book %s", uuid)
                    result["books"][str(uuid)] = {"error": f"{type(e).__name__}"}
                    continue
                if cands:
                    jobs.append((book, cands, f"mnembyte: daily re-scan of {len(cands)} file(s)"))
            return jobs
        return _start_later_scan(DAILY, build, ts.RESCAN)

    @app.get("/internal/rescan")
    def internal_rescan_status(request: Request):
        if not bearer_ok(request):
            raise _Refusal(401, "unauthorized")
        return JSONResponse(work.job(DAILY) or {"state": "never"}, headers=_NO_STORE)

    def _scan_key(body: dict) -> str:
        """ONE manual scan per book at a time (whatever folder it names): a writer cannot fan out a scan per folder."""
        return f"scan:{body['book']}:{body['channel']}"

    def _signed_scan(env: Any) -> JSONResponse:
        addr, body, _tok, book = signed(env, ds.SCAN_SCOPE, ds.check_list)
        folder = ds.list_scope(body) or "/"

        def build(result: dict) -> list:
            cands, left = rescan.folder_candidates(book, folder)
            result["folder"] = folder
            if left:
                result["left"] = left                    # past MANUAL_MAX_FILES: ask again for a smaller folder
            return [(book, cands, f"mnembyte: scan of {folder} ({len(cands)} file(s)), asked by {addr}")] if cands else []
        return _start_later_scan(_scan_key(body), build, ts.MANUAL)

    @app.post("/signed/scan")
    async def signed_scan(request: Request):
        """A writer asks: scan this folder again now (older files the scanner never saw included). 202 while it
        runs; `GET /signed/scan` (the same body, signed) says how it went."""
        env = await signed_json(request)
        return await run_in_threadpool(_signed_scan, env)

    @app.get("/signed/scan")
    def signed_scan_status(request: Request):
        try:
            env = ds.from_header(request.headers.get(ds.HEADER))
        except ValueError:
            raise _Refusal(401, "not signed")
        _addr, body, _tok, _book = signed(env, ds.SCAN_SCOPE, ds.check_list)
        return JSONResponse(work.job(_scan_key(body)) or {"state": "never"}, headers=_NO_STORE)

    # ---- websites (docs/websites-build-plan.md W2b-2): create, publish, roll back, pause ----------------

    def _site_body(request_body: dict) -> tuple:
        try:
            return open_book(str(request_body["book"]), int(request_body["channel"])), request_body
        except (KeyError, ValueError, TypeError) as e:
            raise _Refusal(400, f"book and channel are required: {e}")

    claims = threading.Lock()                    # one create at a time across ALL books: a name is claimed once

    def _slug_holders(slug: str) -> list:
        """Every served book (or just the asking one when the opener does not say) holding `slug`."""
        books = sorted(getattr(opener, "allowed", ()) or ())
        held = []
        for key in books:
            try:
                b = opener(*key)
            except (KeyError, ValueError, TypeError):
                continue
            except BookNotReady:
                # a book this drive serves that cannot be READ just now cannot be checked — and a name claimed
                # twice is served by neither, so refuse rather than guess it is free
                raise _Refusal(503, "a book this drive serves could not be checked for that name just now — "
                                    "try again shortly")
            if any(r.get("slug") == slug for r in b.site_records()):
                held.append(key)
        return held

    def _land(book: DriveBook, record: dict, message: str) -> None:
        try:
            book.ensure_types(now=now())
            book.stage_site(record, now=now())
            book.push(now=now(), message=message)
        except PushFailed as e:
            book.discard()                       # never leave the failed write staged for the next one to carry
            raise _Refusal(409, str(e))
        except BaseException:
            book.discard()
            raise

    def _site_view(rec: dict) -> dict:
        out = {k: rec.get(k) for k in ("slug", "title", "owner", "status", "draft_path", "current", "domains")}
        out["releases"] = len(rec.get("releases") or [])
        out["live"] = st.live_kuri(rec)
        if sites_apex:
            out["url"] = f"https://{rec['slug']}.sites.{sites_apex}/"
        return out

    async def _authed_json(request: Request) -> dict:
        if not bearer_ok(request):
            raise _Refusal(401, "unauthorized")
        try:
            body = await request.json()
        except ValueError:
            raise _Refusal(400, "a JSON body is required")
        if not isinstance(body, dict):
            raise _Refusal(400, "a JSON object is required")
        return body

    @app.get("/sites")
    def list_sites(request: Request):
        if not bearer_ok(request):
            raise _Refusal(401, "unauthorized")
        try:
            book = open_book(request.query_params["book"], int(request.query_params["channel"]))
        except (KeyError, ValueError):
            raise _Refusal(400, "book and channel are required")
        return JSONResponse({"sites": [_site_view(r) for r in book.site_records()]}, headers=_NO_STORE)

    @app.post("/sites")
    async def create_site(request: Request):
        """A new site, a DRAFT: its record names the draft folder; nothing is live until it is published.
        A slug is unique across every book this drive serves (a name two records claim is served by none)."""
        book, b = _site_body(await _authed_json(request))
        try:
            rec = st.build_website(book_uuid=book.book_uuid, slug=b.get("slug"), owner=str(b.get("owner") or ""),
                                   draft_path=b.get("draft_path"), now=iso(now()), title=b.get("title"),
                                   by=b.get("by"))
        except (ValueError, TypeError) as e:
            raise _Refusal(400, str(e))
        if not rec["owner"]:
            raise _Refusal(400, "owner (the actant's address) is required")
        with claims, work.lease(book):
            if _slug_holders(rec["slug"]) or any(r.get("slug") == rec["slug"] for r in book.site_records()):
                raise _Refusal(409, f"the name {rec['slug']!r} is taken")
            _land(book, rec, f"mnembyte: site {rec['slug']} drafted at {rec['draft_path']}")
        return JSONResponse(_site_view(rec), status_code=201, headers=_NO_STORE)

    def _site_record(book: DriveBook, slug: str) -> dict:
        try:
            path = st.website_path(slug)
        except (ValueError, TypeError):
            raise _Refusal(404, "no such site")
        rec = book.record(path)
        if not rec or rec.get("ytype") != st.WEBSITE_YTYPE:
            raise _Refusal(404, "no such site")
        # a stored record is data, whoever wrote it (the #805 rule): never act on one that names another slug
        if rec.get("slug") != slug:
            raise _Refusal(409, "that site's record is malformed — it names another slug")
        return rec

    @app.post("/sites/{slug}/publish")
    async def publish_site(slug: str, request: Request):
        """Pin the draft folder's kuri AS IT IS NOW as a new release and make it live. Nothing is copied: the
        site host serves the pinned folder; the draft keeps changing."""
        book, b = _site_body(await _authed_json(request))
        with work.lease(book):
            rec = _site_record(book, slug)
            # only PUBLISH reads draft_path: a draft that is not a plain folder path is never pinned (the #809
            # gate) — but a pause or an archive (a takedown) still works on such a record
            try:
                plain = dl.normalize_scope(rec.get("draft_path")) == rec.get("draft_path")
            except (ValueError, TypeError):
                plain = False
            if not plain:
                raise _Refusal(409, "that site's draft path is not a plain folder path — it is not published")
            root = book.root()
            try:
                kuri = navigate.resolve(book.kl._proxy_store(), root, rec["draft_path"]) if root else None
            except Exception:  # noqa: BLE001 — NotInTree, or a leaf where the folder should be
                kuri = None
            if not kuri or book.kind(rec["draft_path"], root=root) != "folder":
                raise _Refusal(404, f"the draft folder {rec['draft_path']} is not in the book")
            try:
                out = st.publish(rec, folder_kuri=kuri, now=iso(now()), by=b.get("by"), note=b.get("note"))
            except ValueError as e:
                raise _Refusal(400, str(e))
            _land(book, out, f"mnembyte: site {slug} published (release {out['current']})")
        return JSONResponse(_site_view(out), headers=_NO_STORE)

    @app.post("/sites/{slug}/rollback")
    async def rollback_site(slug: str, request: Request):
        book, b = _site_body(await _authed_json(request))
        with work.lease(book):
            rec = _site_record(book, slug)
            try:
                out = st.rollback(rec, to=b.get("to"), now=iso(now()))
            except ValueError as e:
                raise _Refusal(400, str(e))
            _land(book, out, f"mnembyte: site {slug} rolled back to release {out['current']}")
        return JSONResponse(_site_view(out), headers=_NO_STORE)

    @app.post("/sites/{slug}/status")
    async def site_status(slug: str, request: Request):
        """Move a site along its status edges: pause (a takedown is a pause), resume, archive, review."""
        book, b = _site_body(await _authed_json(request))
        with work.lease(book):
            rec = _site_record(book, slug)
            try:
                out = st.set_status(rec, b.get("status"), now=iso(now()))
            except ValueError as e:
                raise _Refusal(400, str(e))
            _land(book, out, f"mnembyte: site {slug} is now {out['status']}")
        return JSONResponse(_site_view(out), headers=_NO_STORE)

    @app.get("/l/{token}")
    def page(token: str, request: Request):
        claim, rec, book = link_of(token)
        flush_downloads()
        if claim.mode == dl.UPLOAD:
            return HTMLResponse(pages.upload_page(rec, token), headers=pages.headers())
        sub = request.query_params.get("path") or claim.path
        if not dl.within_scope(sub, claim.path):
            raise _not_here()
        if request.query_params.get("format") != "json" and book.kind(claim.path) == "file":
            return view(claim, rec, book, token, claim.path)     # a link to one file opens straight in the viewer
        items = listing(book, claim.path, dl.normalize_scope(sub))
        if request.query_params.get("format") == "json":
            return JSONResponse({"path": dl.normalize_scope(sub), "scope": claim.path, "items": items,
                                 "expires_at": rec["expires_at"]}, headers=_NO_STORE)
        return HTMLResponse(pages.listing_page(rec, token, dl.normalize_scope(sub), items),
                            headers=pages.headers())

    def _hides_a_dot(seg: str) -> bool:
        """Would `url_name` turn this segment into one that LOST a leading dot? It folds (NFKD, combining marks
        dropped), maps whitespace to `-`, drops everything outside `[a-z0-9._-]` and then strips leading `.-_`:
        so `.git`, `．git`, `_.git`, `-.git`, a zero-width or accented lead before the dot all become a visible
        `git`. Mirror the fold and refuse the dot, rather than let it be folded away (the #811 gate)."""
        folded = "".join(ch for ch in unicodedata.normalize("NFKD", seg) if not unicodedata.combining(ch)).lower()
        kept = "".join("-" if ch.isspace() else ch for ch in folded)
        kept = "".join(ch for ch in kept if ch in "abcdefghijklmnopqrstuvwxyz0123456789._-")
        return kept.lstrip("-_").startswith(".")

    def _kept_folder(scope: str, relpath) -> tuple:
        """`(folder, filename)` for a file sent with its folders kept: `img/a.jpg` under the link's scope. At most
        MAX_KEPT_DEPTH folders; no empty, `.` or `..` segment, no backslash; every segment is made url-friendly by
        `record_dest` (as the room does), and the result is still checked to be within the link's scope."""
        if not isinstance(relpath, str) or not relpath or len(relpath) > 512 or "\\" in relpath \
                or any(ord(c) < 32 for c in relpath):
            raise ValueError("relpath is a relative path of at most 512 characters")
        segs = relpath.strip("/").split("/")
        # a leading dot is REFUSED, never folded away: url_name would turn `.git` into a visible, served `git`
        # (the #811 gate); and every segment is capped, so the applied view always materializes
        if any(seg in ("", ".", "..") or _hides_a_dot(seg) or len(seg) > MAX_KEPT_SEGMENT for seg in segs) \
                or len(segs) - 1 > MAX_KEPT_DEPTH:
            raise ValueError(f"relpath keeps at most {MAX_KEPT_DEPTH} plain folders, no hidden ones, "
                             f"names of at most {MAX_KEPT_SEGMENT} characters")
        return "/".join([scope.rstrip("/")] + segs[:-1]), segs[-1]

    @app.post("/l/{token}/uploads")
    async def start_upload(token: str, request: Request):
        try:
            body = await request.json()
        except ValueError:
            raise _Refusal(400, "bad request: the body is JSON")
        # every book read below is a chain read; on the event loop it would stall every route while an
        # ingest holds the chain client (the #813 review): the work runs in the threadpool
        return await run_in_threadpool(_start_upload, token, body, request.headers.get("origin"))

    # THE ORIGIN A BROWSER UPLOAD SESSION IS OPENED FOR. GCS answers a session's PUTs with CORS for exactly
    # the origin it was opened with, so a page served at a second host (the drive's old name, kept for
    # links already sent) must get sessions for ITS origin, or every PUT fails in the browser. Only the
    # drive's own hosts are honoured; anything else gets the public one.
    session_origins = {o.rstrip("/") for o in (upload_origin or base, base, *also_served_at) if o}

    def _ceilings(rec: dict) -> dict:
        """An upload link's ceilings as the mint answers them — what a caller tells the holder ("up to …"),
        read from the record, never assumed: a drive without the manifest-only switch mints 20 GB a file."""
        return {k: rec[k] for k in ("max_file_bytes", "max_total_bytes") if k in rec}

    _LEGACY = {"max_file_bytes": dl.LEGACY_MAX_FILE_BYTES, "max_total_bytes": dl.LEGACY_MAX_TOTAL_BYTES}

    def legacy_default(book: DriveBook, body: dict, field: str) -> Any:
        """The ceiling a new link carries when the asker named none. Without the manifest-only switch every chunk
        is filed on chain, so a file is bounded by a commit (`chunked.MAX_CHUNKS`) and every byte is a fee:
        such a drive mints the pre-phase-6 ceilings (`dl.LEGACY_*`). With it, the record's own defaults hold."""
        given = body.get(field)
        return given if given is not None or book.attest_manifest_only else _LEGACY[field]

    def check_legacy(book: DriveBook, rec: dict) -> None:
        """Judged on the BUILT record, whatever spelling the asker sent (a string, a float): a drive without the
        switch never mints past the pre-phase-6 ceilings."""
        if book.attest_manifest_only:
            return
        for field, most in _LEGACY.items():
            if int(rec.get(field, 0)) > most:
                raise _Refusal(400, f"bad request: {field} is at most {most} on this drive")

    def _start_upload(token: str, body, origin: Optional[str] = None) -> JSONResponse:
        claim, rec, book = link_of(token)
        if claim.mode != dl.UPLOAD:
            raise _Refusal(403, "this link is for reading, not uploading")
        try:
            filename = str(body["filename"])[:255]
            size = body["size"]
            mime = str(body.get("mime") or "application/octet-stream")[:200]
            if not isinstance(size, int) or isinstance(size, bool):
                raise ValueError("size is an integer")
            # `pieces`: how many sessions the page will send this file through side by side. Each piece is
            # its own session declared at its exact size, so the bucket itself refuses a byte more than
            # the reservation counted — the pieces add up to `size` and to nothing else.
            pieces = body.get("pieces", 1)
            if not isinstance(pieces, int) or isinstance(pieces, bool) or not 1 <= pieces <= MAX_PIECES:
                raise ValueError(f"pieces is a whole number from 1 to {MAX_PIECES}")
            if pieces > 1 and size // pieces < MIN_PIECE_BYTES:
                raise ValueError(f"a piece is at least {MIN_PIECE_BYTES} bytes")
            folder = claim.path
            # a file sent from inside a folder keeps that folder, on EVERY upload link: `photos/img/a.jpg` files
            # at `<scope>/photos/img/a.jpg`, under the same walls (no climbing, no hidden folder, depth and length
            # caps). `preserve_folders` on the record only decides which picker the drop page leads with.
            relpath = body.get("relpath")
            if relpath is not None:
                folder, filename = _kept_folder(claim.path, relpath)
            # the link's FILE-TYPE filter, on the name, before any byte moves; the filed mime is the table's
            try:
                ft = dl.check_upload_name(rec, filename)
            except dl.LinkRefused as e:
                raise _Refusal(415, e.public)
            if ft is not None:
                mime = ft.mime
            dest = record_dest(folder, filename)
            # url_name FOLDS (NFKD) — a name can grow (`㎯` → `rads2`): judge the length of what is filed
            filed = dest[:-5].strip("/").split("/")          # the leaf without its record suffix `.yobj`
            if any(len(seg) > MAX_KEPT_SEGMENT for seg in filed):
                raise ValueError(f"a folder or file name is at most {MAX_KEPT_SEGMENT} characters once filed")
        except (KeyError, ValueError, TypeError) as e:
            raise _Refusal(400, f"bad request: {e}")
        session_origin = (origin or "").rstrip("/")
        if session_origin not in session_origins:
            session_origin = upload_origin or base
        upload_id = secrets.token_urlsafe(12)
        obj = f"{claim.jti}/{upload_id}"
        def choose(taken: set, reserved: int) -> str:
            """Within ONE atomic step of the reservations: the link's ceiling against what is promised, then
            the first free name (never one promised to another upload of this book, never one that exists)."""
            try:
                dl.check_upload(rec, size, reserved=reserved)
            except dl.LinkRefused as e:
                raise _Refusal(413, e.public)
            if not book.attest_manifest_only and size > dl.LEGACY_MAX_FILE_BYTES:
                raise _Refusal(413, f"this drive takes files up to {dl.human_bytes(dl.LEGACY_MAX_FILE_BYTES)}")
            for n in range(1, 51):
                cand = dest if n == 1 else numbered(dest, n)
                # a name a held (or discarded) file was refused under stays taken: its scan record is the
                # custodian's evidence, and a later file of that name must not write over it
                if cand not in taken and not book.exists(cand) and \
                        not book.exists(ts.scan_path(safety.file_path(cand))):
                    if not dl.within_scope(cand, claim.path):
                        raise _Refusal(400, "this link's folder cannot hold that file")
                    return cand
            raise _Refusal(409, "too many files of that name in this folder")
        chosen = work.reserve(book, obj, jti=claim.jti, size=size, choose=choose)
        claims = {"j": claim.jti, "b": claim.book_uuid, "d": chosen, "s": size, "m": mime,
                  "f": filename, "o": obj}
        if pieces > 1:
            claims["n"] = pieces                          # signed: complete and cancel never take it from the page
        ticket = sign_ticket(claims)
        names, sizes = piece_names(obj, pieces), piece_sizes(size, pieces)
        sessions: list = []
        try:
            for name, part in zip(names, sizes):
                sessions.append(drafts.start(name, size=part, mime=mime, origin=session_origin))
        except Exception:
            for name, session in zip(names, sessions):    # the sessions that did open must not outlive this
                try:
                    drafts.cancel(name, session)
                except Exception:  # noqa: BLE001 — unfinished sessions expire on their own; nothing was promised
                    log.exception("mnembyte: could not end session for %s", name)
            _release(book, obj)
            raise
        work.attach_sessions(book, obj, list(zip(names, sessions)))   # a cancel must END every session
        if scanner is not None:                   # a cold scanner loads its signatures while the bytes arrive
            try:
                scanner.warm()
            except Exception:  # noqa: BLE001 — the warm-up only saves a wait
                log.info("mnembyte: scanner warm-up failed", exc_info=True)
        out = {"upload": ticket, "dest": chosen}
        if pieces > 1:
            starts = [sum(sizes[:k]) for k in range(pieces)]
            out["pieces"] = [{"session_uri": u, "start": a, "size": n}
                             for u, a, n in zip(sessions, starts, sizes)]
        else:
            out["session_uri"] = sessions[0]
        return JSONResponse(out, status_code=201, headers=_NO_STORE)

    def _release(book: DriveBook, obj: str) -> None:
        work.release(book, obj)

    @app.post("/l/{token}/uploads/{ticket}/complete")
    def complete(token: str, ticket: str):
        claim, rec, book = link_of(token)
        t = open_ticket(ticket, claim)
        obj, dest, size = t["o"], t["d"], int(t["s"])
        pieces = _pieces_of(t)
        def decide(job: Optional[dict]) -> Optional[dict]:
            if job and (job["state"] in ("ingesting", "done") or job.get("held")):
                return job                            # a HELD upload is final: only the custodian moves it on
            if job and job["state"] in ("cancelled", "cancelling"):
                raise _Refusal(409, "this upload was cancelled — send the file again")
            return None
        # check-and-claim in one step: one job per upload, across every instance
        job = work.claim(obj, {"state": "ingesting", "phase": "queued", "path": dest, "size": size}, decide=decide)
        if job is not None:
            return JSONResponse(job, status_code=202 if job["state"] == "ingesting" else 200, headers=_NO_STORE)
        work.own(obj)
        with guard:
            state["sealing_order"].append(obj)
        try:
            st = drafts.stat(obj)
            if st is None and pieces > 1:             # sent in pieces and not joined yet (a retry finds it joined)
                names, sizes = piece_names(obj, pieces), piece_sizes(size, pieces)
                held = [drafts.stat(name) for name in names]
                if any(h is None for h in held):
                    raise _Refusal(409, "the file has not arrived yet — finish sending it, then try again")
                if any(h.size != want for h, want in zip(held, sizes)):
                    _drop_draft(obj, pieces)
                    _release(book, obj)
                    raise _Refusal(400, "a piece that arrived is not the size declared — send the file again")
                drafts.compose(obj, names, mime=t["m"])
                st = drafts.stat(obj)
                if st is not None:                    # joined: the pieces have done their work
                    _drop_pieces(obj, pieces)
            if st is None:
                raise _Refusal(409, "the file has not arrived yet — finish sending it, then try again")
            if st.size != size:
                _drop_draft(obj, pieces)
                _release(book, obj)
                raise _Refusal(400, f"the file that arrived is {st.size} bytes, not the {size} declared")
        except BaseException:
            _unclaim(obj)
            raise

        def job() -> None:
            try:
                _seal(obj)
            finally:                                  # whatever escaped, the upload leaves the sealing order
                try:
                    work.put(obj, {"state": "failed", "path": dest, "resumable": True,
                                   "detail": "the drive could not save it — it still holds the file: press Resume "
                                             "saving"},
                             unless=lambda j: not (j and j.get("state") == "ingesting"), only_mine=True)
                finally:
                    work.disown(obj)
                    with guard:
                        if obj in state["sealing_order"]:
                            state["sealing_order"].remove(obj)

        def _seal(obj: str) -> None:
            landed, drop = False, False
            result = {"state": "failed", "path": dest, "detail": "the drive could not archive it — try again"}
            def check_types(rec: dict) -> None:
                """The bytes are what the name says (drive_types). An Office file costs ranged reads, so this
                runs BEFORE the sealing lock, never holding every other seal on this instance behind it."""
                sniffed = drafts.head(obj, drive_types.SNIFF_BYTES) if size else b""
                dl.check_upload_bytes(rec, t["f"], sniffed, size=size,
                                      read_range=lambda start, end: drafts.read_range(obj, start, end))

            checked_for, early, judged = None, None, None
            try:
                pre = dl.check_record(book.record(dl.link_path(claim.jti)), claim, now=now())
                if pre.get("allow_types"):
                    _phase(obj, phase="checking")
                    check_types(pre)
                    checked_for = list(pre["allow_types"])
            except Exception as e:  # noqa: BLE001 — raised again inside, where every outcome is handled
                early = e
            if scanner is not None and early is None:
                # The threat scan, BEFORE the sealing lock: a slow scan never holds another upload's seal.
                _phase(obj, phase="checking")
                try:
                    judged = safety.judge(scanner.scan(obj), generation=st.generation, size=size, now=now())
                except safety.ScanUnavailable as e:
                    log.warning("mnembyte: no scan for %s: %s", obj, e)
                    judged = safety.Judgement(ts.ERROR, {}, safety.NOT_SCANNED)
                except Exception:  # noqa: BLE001 — anything else is still "not scanned", and is logged
                    log.exception("mnembyte: the scan of %s failed", obj)
                    judged = safety.Judgement(ts.ERROR, {}, safety.NOT_SCANNED)
            held = False
            with sealing, work.lease(book):
                try:
                    _phase(obj, phase="checking")
                    current = dl.check_record(book.record(dl.link_path(claim.jti)), claim, now=now())
                    dl.check_upload(current, size)               # counted again, against what has landed
                    if early is not None:
                        raise early
                    if current.get("allow_types") and current["allow_types"] != checked_for:
                        check_types(current)                     # the filter changed meanwhile: judge again
                    if book.exists(dest) or book.exists(ts.scan_path(safety.file_path(dest))):
                        raise dl.LinkRefused("a file with that name arrived first — send it again")
                    if not book.attest_manifest_only and size > dl.LEGACY_MAX_FILE_BYTES:
                        # reserved while the drive had the manifest-only switch, sealed after it lost it: such a
                        # file would need chunks too large to seal in bounded memory. Kept for when it is back.
                        raise _KeptForLater(f"this drive takes files up to "
                                           f"{dl.human_bytes(dl.LEGACY_MAX_FILE_BYTES)} until its manifest-only "
                                           f"switch is back on")
                    if judged is not None:
                        if judged.verdict == ts.ERROR:
                            raise _NotScanned(judged.detail or "the safety check could not run")
                        now_st = drafts.stat(obj)
                        if now_st is None or now_st.generation != st.generation:
                            raise _NotScanned("the file changed after it was checked")
                        if not judged.admits:
                            _phase(obj, phase="recording")
                            book.stage_scan(safety.build_record(judgement=judged, book_uuid=claim.book_uuid,
                                                                dest=dest, size=size, now=now(),
                                                                allowed=current.get("allow_types"),
                                                                held_object=safety.held_name(obj)), now=now())
                            book.push(now=now(), message=f"mnembyte: held a file through link {claim.jti}")
                            held = True
                            raise _Held()
                    pin = {"generation": st.generation} if judged is not None else {}
                    head = (drafts.head(obj, size, **pin) if size else b"") if size <= HEAD_LIMIT else None
                    crc = _Crc() if st.crc32c else None
                    sha = hashlib.sha256() if judged is not None else None
                    sealed = [0, 0.0]                         # bytes read into the seal; when it was last told

                    def seen(chunk: bytes) -> None:
                        if crc:
                            crc.update(chunk)
                        if sha is not None:
                            sha.update(chunk)
                        sealed[0] += len(chunk)
                        if time.monotonic() - sealed[1] >= 1.0 or sealed[0] >= size:
                            sealed[1] = time.monotonic()
                            _phase(obj, sealed=sealed[0])
                    if book.fee_guard is not None:       # A5: refuse BEFORE sealing, not after the bytes are in
                        book.fee_guard()
                    _phase(obj, phase="sealing", sealed=0, sealing_since=iso(now()))
                    resume = _seal_progress(obj, st)
                    if resume is not None:
                        log.info("mnembyte: resuming the seal of %s after %d chunks", obj, len(resume.kuris))

                    def keep(progress) -> None:
                        _keep_progress(obj, st, progress)
                    def seal_it(progress) -> dict:
                        with _closing(drafts.open(obj, **pin)) as f:   # the scanned generation, when scanned
                            return book.stage_upload(
                                f, size=size, dest=dest, filename=t["f"], mime=t["m"], now=now(), head=head,
                                observe=seen, resume=progress, checkpoint=keep,
                                note={"uploaded_at": iso(now()), "uploaded_via": f"mnembyte link {claim.jti}",
                                      "uploaded_for": current.get("issued_for", ""), "size": size})
                    try:
                        out = seal_it(resume)
                    except ChunkedError:
                        if resume is None:
                            raise
                        # the progress does not fit this draft (another chunk size, a chunk gone): it is dropped
                        # and the seal starts again from the first byte, its first reader already closed
                        log.warning("mnembyte: the seal progress for %s does not fit; sealing it again", obj)
                        _drop_progress(obj)
                        book.discard()
                        crc = _Crc() if st.crc32c else None
                        sha = hashlib.sha256() if judged is not None else None
                        sealed[0], sealed[1] = 0, 0.0
                        out = seal_it(None)
                    if crc and not crc.matches(st.crc32c):
                        raise ValueError("the file read back does not match the checksum the bucket holds")
                    if judged is not None:
                        sealed_sha = sha.hexdigest()
                        if judged.report.get("sha256") not in (None, sealed_sha):
                            raise _NotScanned("the file sealed is not the file that was checked")
                        book.stage_scan(safety.build_record(judgement=judged, book_uuid=claim.book_uuid, dest=dest,
                                                            size=size, now=now(), kuri=out["kuri"], sha256=sealed_sha,
                                                            allowed=current.get("allow_types")), now=now())
                    _phase(obj, phase="recording", sealed=size)
                    book.stage_link(dl.record_use(current, now=now(), bytes_added=size, files_added=1),
                                    now=now())
                    book.push(now=now(), message=f"mnembyte: {t['f']} through link {claim.jti}")
                    landed = True
                    result = {"state": "done", "path": dest, "kuri": out["kuri"], "size": out["size"]}
                except _Held:
                    result = {"state": "failed", "held": True, "path": dest, "detail": ts.HELD_MESSAGE}
                except _NotScanned as e:            # never sealed unscanned: keep the draft, let the sender resume
                    book.discard()
                    result = {"state": "failed", "path": dest, "resumable": True,
                              "detail": f"{e} — the drive still holds the file: press Resume saving"}
                except dl.LinkError as e:
                    book.discard()                  # inside the lock: never another writer's buffer
                    drop = True
                    result = {"state": "failed", "path": dest, "detail": getattr(e, "public", str(e))}
                except (FloatEmpty, _KeptForLater) as e:   # A5: the fee float is dry — say so, keep the draft
                    book.discard()
                    result = {"state": "failed", "path": dest, "resumable": True, "detail": str(e)}
                except Exception as e:  # noqa: BLE001 — reported as a retry; the draft is kept for it
                    book.discard()
                    log.exception("mnembyte: ingest of %s failed", obj)
                    result = {"state": "failed", "path": dest, "resumable": True,
                              "detail": f"the drive could not save it ({type(e).__name__}) — it still holds "
                                        f"the file: press Resume saving"}
            if landed or drop:
                _drop_draft(obj, pieces)            # a draft that will not delete is the lifecycle rule's
            work.put(obj, result, only_mine=True)   # the outcome first: a release that fails must not hide it
            if held:                                # recorded as held (final) BEFORE the draft moves
                _quarantine(obj)
            work.disown(obj)
            try:
                _release(book, obj)
            except Exception:  # noqa: BLE001 — an unreleased promise expires on its own (`reserve_seconds`)
                log.exception("mnembyte: could not release the reservation for %s", obj)
            with guard:
                if obj in state["sealing_order"]:
                    state["sealing_order"].remove(obj)
        try:
            run_job(job)
        except BaseException:
            _unclaim(obj)
            raise
        out = _with_turn(work.job(obj) or {"state": "waiting", "path": dest}, obj)
        return JSONResponse(out, status_code=202 if out["state"] == "ingesting" else 200, headers=_NO_STORE)

    def _quarantine(obj: str) -> None:
        """A held file's draft moves to `held/<obj>` (a copy inside the bucket: no byte leaves it), where the
        custodian can release or discard it. If the move fails it stays where it is: the job is already HELD
        (final — `complete` will not seal it), its name stays taken by the held record, and the draft bucket's
        lifecycle rule removes it in the end. The held record names `held/<obj>` either way."""
        try:
            drafts.compose(safety.held_name(obj), [obj], mime="application/octet-stream")
        except Exception:  # noqa: BLE001
            log.exception("mnembyte: could not move held draft %s", obj)
            return
        try:
            drafts.delete(obj)
        except Exception:  # noqa: BLE001
            log.exception("mnembyte: could not drop held draft %s after moving it", obj)

    def _unclaim(obj: str) -> None:
        """The upload was never handed to a seal: forget the job, here and in the store."""
        work.disown(obj)
        work.put(obj, None)
        with guard:
            if obj in state["sealing_order"]:
                state["sealing_order"].remove(obj)

    def _with_turn(job: dict, obj: str) -> dict:
        """A queued upload's place (from THIS instance's queue): `ahead` counts only THIS link's uploads queued
        before it, and `busy` says whether anything else is — a link holder learns nothing about other
        links' activity beyond that. Turns behind `sealing` are not strictly first-come, so it is a guide."""
        if job.get("phase") == "queued":
            with guard:
                order = list(state["sealing_order"])
            before = order[:order.index(obj)] if obj in order else []
            mine = obj.split("/", 1)[0] + "/"
            job["ahead"] = sum(1 for o in before if o.startswith(mine))
            job["busy"] = bool(before)
        return job

    def _pieces_of(t: dict) -> int:
        """How many pieces the ticket was signed for. A ticket from before pieces existed carries none."""
        n = t.get("n", 1)
        if not isinstance(n, int) or isinstance(n, bool) or not 1 <= n <= MAX_PIECES:
            raise _invalid()
        return n

    def _drop_draft(obj: str, pieces: int = 1) -> None:
        try:
            drafts.delete(obj)
        except Exception:  # noqa: BLE001 — the bucket's 7-day lifecycle removes what this could not
            log.exception("mnembyte: could not delete draft %s", obj)
        _drop_progress(obj)
        _drop_pieces(obj, pieces)

    def _seal_progress(obj: str, st) -> Optional[Any]:
        """The progress a stopped seal of THIS draft left (`<draft>.seal`), or None. A note written for a
        draft of another size or checksum (the object was replaced) is not this draft's, and is ignored."""
        try:
            raw = drafts.get_note(progress_name(obj))
            if raw is None:
                return None
            doc = json.loads(raw)
            if doc.get("size") != st.size or doc.get("crc32c") != st.crc32c or \
                    doc.get("generation") != st.generation:
                return None
            progress = SealProgress.from_bytes(json.dumps(doc["progress"]).encode())
            if now() - progress.started_at > SEAL_PROGRESS_MAX_AGE:
                # its oldest chunks are unreferenced and near the reaper's grace (ops/orphan-gc.py): seal again
                log.info("mnembyte: the seal progress for %s is too old to trust; sealing from the start", obj)
                _drop_progress(obj)
                return None
            return progress
        except Exception:  # noqa: BLE001 — unreadable progress is no progress: the seal starts at the top
            log.exception("mnembyte: the seal progress for %s does not read; sealing from the start", obj)
            return None

    def _keep_progress(obj: str, st, progress) -> None:
        try:
            drafts.put_note(progress_name(obj), json.dumps(
                {"size": st.size, "crc32c": st.crc32c, "generation": st.generation,
                 "progress": json.loads(progress.to_bytes())},
                sort_keys=True, separators=(",", ":")).encode())
        except Exception:  # noqa: BLE001 — a note that will not write costs only a longer resume
            log.exception("mnembyte: could not record the seal progress of %s", obj)

    def _drop_progress(obj: str) -> None:
        try:
            drafts.delete(progress_name(obj))
        except Exception:  # noqa: BLE001 — the lifecycle rule removes what this could not
            log.exception("mnembyte: could not delete the seal progress of %s", obj)

    def _drop_pieces(obj: str, pieces: int) -> None:
        if pieces <= 1:
            return
        for name in piece_names(obj, pieces):
            try:
                drafts.delete(name)
            except Exception:  # noqa: BLE001 — as above: the lifecycle rule removes what this could not
                log.exception("mnembyte: could not delete draft piece %s", name)

    @app.get("/l/{token}/uploads/{ticket}")
    def upload_status(token: str, ticket: str):
        claim, _, _ = link_of(token)
        t = open_ticket(ticket, claim)
        job = _with_turn(work.job(t["o"]) or {}, t["o"])
        return JSONResponse(job or {"state": "waiting", "path": t["d"]}, headers=_NO_STORE)

    @app.post("/l/{token}/uploads/{ticket}/cancel")
    def cancel_upload(token: str, ticket: str):
        """Stop an upload that is still being SENT: its reservation is released and its draft dropped. Once
        it is being archived it is no longer the page's to stop — it is removed, when kept, like any file."""
        claim, _, book = link_of(token)
        t = open_ticket(ticket, claim)
        obj, pieces = t["o"], _pieces_of(t)
        seen: list = []

        def decide(job: Optional[dict]) -> Optional[dict]:
            seen[:] = [job]
            if job and job["state"] in ("ingesting", "done"):
                raise _Refusal(409, "it is already being archived — remove it once it is kept")
            if job and job["state"] == "cancelled":
                return job
            return None
        if work.claim(obj, {"state": "cancelling", "path": t["d"], "at": clock()}, decide=decide) is not None:
            return JSONResponse({"state": "cancelled", "path": t["d"]}, headers=_NO_STORE)
        before = seen[0]
        sessions = work.sessions_of(book, obj)
        # The reservation is released only once the SESSION is dead: a released reservation over a session
        # that still takes PUTs is a way round the link's ceiling (the #814 gate's B1).
        try:
            for name, session in sessions:                # EVERY piece's session ends, or none is released
                drafts.cancel(name, session)
            for name in {obj, *piece_names(obj, pieces)} - {name for name, _ in sessions}:
                drafts.delete(name)                       # the joined draft, and pieces of a session not known here
        except Exception:  # noqa: BLE001 — the reservation stays (it expires on its own); the page may retry
            log.exception("mnembyte: could not cancel %s", obj)
            work.put(obj, before)                         # back to what it was (a failed job stays failed)
            raise _Refusal(503, "the drive could not stop that upload — try again")
        _drop_progress(obj)                               # a resumable seal's note goes with its draft
        work.put(obj, {"state": "cancelled", "path": t["d"], "at": clock()})
        _release(book, obj)
        return JSONResponse({"state": "cancelled", "path": t["d"]}, headers=_NO_STORE)

    def _via(claim: dl.LinkClaim) -> str:
        return f"mnembyte link {claim.jti}"                 # what stage_upload notes on every record it files

    def _brought_by(record: Optional[dict], claim: dl.LinkClaim) -> bool:
        meta = (record or {}).get("extracted_metadata") or {}
        return isinstance(meta, dict) and meta.get("uploaded_via") == _via(claim)

    @app.get("/l/{token}/files")
    def received(token: str):
        """The files THIS link brought into its folder and the folders it sent, newest first — what its holder may
        remove. Anything else in the folder is not listed: an upload link never shows what others filed. Bounded:
        at most MAX_RECEIVED files, reading at most MAX_SCANNED records from at most MAX_RECEIVED_FOLDERS folders
        in the WHOLE walk, MAX_KEPT_DEPTH deep — and the root is read ONCE: every read below is against that one
        tree, so a page load costs one chain read, not one per folder (the #814 gate's B3)."""
        claim, _, book = link_of(token)
        if claim.mode != dl.UPLOAD:
            raise _Refusal(403, "this link is for reading, not uploading")
        root = book.root()
        if not root:
            return JSONResponse({"files": []}, headers=_NO_STORE)
        out: list = []
        todo, seen, budget = [(claim.path, 0)], 0, MAX_SCANNED   # folders a sent folder made, as deep as one may go
        scope = claim.path.rstrip("/")
        while todo and seen < MAX_RECEIVED_FOLDERS and budget > 0 and len(out) < MAX_RECEIVED:
            folder, depth = todo.pop(0)
            seen += 1
            kids = book.entries(folder, root=root) or []
            names = [e.name for e in kids
                     if not e.is_folder and e.name.endswith(".yobj") and not e.name.startswith(".")][:budget]
            budget -= len(names)                             # reads are bounded; matches are filtered, then capped
            recs: dict = {}
            for i in range(0, len(names), 200):
                recs.update(book.records_in(folder, names[i:i + 200], root=root)[0])
            rel = folder.rstrip("/")[len(scope):].strip("/")
            for n in names:
                r = recs.get(n)
                if not _brought_by(r, claim) or len(out) >= MAX_RECEIVED:
                    continue
                meta = r.get("extracted_metadata") or {}
                label = str(r.get("label") or n[:-5])
                out.append({"name": f"{rel}/{label}" if rel else label, "path": folder.rstrip("/") + "/" + n,
                            # the file's size from its note; never the record leaf's own size, which is not the file's
                            "size": meta.get("size") if isinstance(meta.get("size"), int) else None,
                            "uploaded_at": str(meta.get("uploaded_at") or "")})
            if depth < MAX_KEPT_DEPTH:
                todo += [(e.path, depth + 1) for e in kids if e.is_folder and not e.name.startswith(".")]
        out.sort(key=lambda f: f["uploaded_at"], reverse=True)
        return JSONResponse({"files": out}, headers=_NO_STORE)

    @app.post("/l/{token}/files/delete")
    async def remove_file(token: str, request: Request):
        try:
            path = (await request.json())["path"]
        except (ValueError, KeyError, TypeError):
            raise _Refusal(400, "bad request: {\"path\": \"…\"}")
        return await run_in_threadpool(_remove_file, token, path)

    def _remove_file(token: str, path) -> JSONResponse:
        """Take a file this link brought out of its folder — one anchored commit. Only a record whose own note
        names THIS link is removable; anything else answers 404, so a holder learns nothing about files others
        filed. The archive's history keeps the commit that added it (removal is a new commit, not erasure),
        and the link's counters are NOT refunded: what was sent was sent, so a link cannot churn storage."""
        claim, _, book = link_of(token)
        if claim.mode != dl.UPLOAD:
            raise _Refusal(403, "this link is for reading, not uploading")
        try:
            p = dl.normalize_scope(path)
        except dl.ScopeError:
            raise _not_here()
        if not p.endswith(".yobj") or not dl.within_scope(p, claim.path) or p == claim.path:
            raise _not_here()
        with work.lease(book):
            try:
                root = book.root()                          # ONE tree: the record judged is the leaf retired
                record = book.record(p, root=root) if root else None
                pinned = book.leaf_kuri(p, root=root) if record is not None else None
                if not _brought_by(record, claim) or not pinned:
                    raise _not_here()
                book.stage_remove(p, now=now(), expected_leaf_kuri=pinned)
                book.push(now=now(), message=f"mnembyte: {record.get('label') or p} removed through link "
                                             f"{claim.jti}")
            except PushFailed as e:
                book.discard()
                raise _Refusal(409, str(e))
            except BaseException:
                book.discard()
                raise
        return JSONResponse({"removed": p}, headers=_NO_STORE)

    def servable(book: DriveBook, path: str, root: Optional[str] = None) -> Optional[Any]:
        """The Source a file path stands for, through every wall a listing holds; None when it is not servable
        here. The one gate the bytes (`serve`) and the viewer page both pass."""
        root = root if root is not None else book.root()
        if walled(book, path, root) is None:
            return None
        return book.open_source(path, root=root)

    def walled(book: DriveBook, path: str, root: Optional[str]) -> Optional[dict]:
        """None when `path` may not be served (not a file, a dot-named segment, non_distributable, a bare
        record); else the file's record (`{}` for a raw leaf). Every byte a link gives out passes this.
        NOTE `{}` is falsy: test the answer with `is None`, or every raw leaf is refused."""
        if book.kind(path, root=root) != "file":
            return None
        folder = path.rsplit("/", 1)[0] or "/"
        entries = book.entries(folder, root=root) or []
        refused, records = withheld_in(book, folder, entries, root)
        name = path.rsplit("/", 1)[-1]
        if name in refused or any(seg.startswith(".") for seg in path.split("/")):
            return None                           # no dot-named segment anywhere: drive bookkeeping is never served
        if name.endswith(".yobj"):
            r = records.get(name)
            if not (isinstance(r, dict) and isinstance(r.get("source"), dict)):
                return None
            return r
        return {}

    def serve(book: DriveBook, path: str, request: Request,
              counted: Optional[Callable[[], None]] = None) -> Optional[Response]:
        """One file's bytes (ranged), through every wall a listing holds; None when it is not servable here.
        Shared by a read link (`counted` records a download) and a signed-in member (A6, no count)."""
        src = servable(book, path)
        if src is None:
            return None
        mime = pages.file_mime(src.mime, src.label)
        inline = request.query_params.get("inline") == "1" and mime in _INLINE_MIMES
        start, end, partial = 0, src.size, False
        rng = request.headers.get("range")
        if rng:
            m = _RANGE_RE.match(rng.strip())
            if m and (m.group(1) or m.group(2)):
                if m.group(1):
                    start = int(m.group(1))
                    end = min(src.size, int(m.group(2)) + 1) if m.group(2) else src.size
                else:
                    start = max(0, src.size - int(m.group(2)))
                if start >= src.size or start >= end:
                    return Response(status_code=416, headers={"Content-Range": f"bytes */{src.size}",
                                                              **_NO_STORE})
                partial = True
                if inline:
                    end = min(end, start + min(MEDIA_PIECE, declared_length_max))   # a short 206 (MEDIA_PIECE)
        if start == 0 and counted is not None and not inline:
            counted()          # a player's own requests (served inline) are not downloads: the viewer counted it
        disp = "inline" if inline else "attachment"
        headers = {**_NO_STORE, "Accept-Ranges": "bytes",
                   "Content-Disposition": f"{disp}; filename*=UTF-8''{quote(src.label, safe='')}",
                   "Content-Security-Policy": "sandbox; default-src 'none'"}
        if end - start <= declared_length_max:
            headers["Content-Length"] = str(end - start)   # larger bodies go out chunked (DECLARED_LENGTH_MAX)
        if partial:
            headers["Content-Range"] = f"bytes {start}-{end - 1}/{src.size}"
        return StreamingResponse(src.ranges(start, end), status_code=206 if partial else 200,
                                 media_type=mime if inline else "application/octet-stream",
                                 headers=headers)

    def count_use(claim: dl.LinkClaim) -> None:
        with guard:
            key = (claim.book_uuid, claim.channel, claim.jti)
            state["downloads"][key] = state["downloads"].get(key, 0) + 1
        flush_downloads()

    @app.get("/l/{token}/d")
    def download(token: str, request: Request):
        claim, rec, book = link_of(token)
        if claim.mode != dl.READ:
            raise _Refusal(403, "this link is for uploading, not reading")
        path = request.query_params.get("path") or claim.path
        if not dl.within_scope(path, claim.path):
            raise _not_here()
        path = dl.normalize_scope(path)
        # serve() skips the count for bytes it serves INLINE (a player asks for a video's start several times while
        # it plays and seeks; the viewer counted the opening). `inline=1` on a file it will not show inline is a
        # download like any other, and counted.
        out = serve(book, path, request, lambda: count_use(claim))
        if out is None:
            raise _not_here()
        return out

    def view(claim: dl.LinkClaim, rec: dict, book: DriveBook, token: str, path: str) -> HTMLResponse:
        """The viewer page for one file of a read link — shown by its type (pages.viewer_page). An opening that
        SHOWS the file (a player, a picture, a PDF, text) is one use on the link's count, since its bytes then go
        out uncounted; a file the page only offers to download is counted when it is downloaded."""
        root = book.root()
        rec_of = walled(book, path, root)
        src = book.open_source(path, root=root) if rec_of is not None else None
        if src is None:
            raise _not_here()
        mime = pages.file_mime(src.mime, src.label)
        text = None
        if pages.view_kind(mime, src.label) == "text":
            head = b"".join(src.ranges(0, min(src.size, pages.TEXT_EXCERPT)))
            text = head.decode("utf-8", errors="replace")
        folder = None
        if path != claim.path:                    # a file inside a folder link: a way back to its folder
            folder = path.rsplit("/", 1)[0] or "/"
        if pages.view_kind(mime, src.label) is not None:
            count_use(claim)
        return HTMLResponse(pages.viewer_page(rec, token, path, name=src.label, size=src.size, mime=mime,
                                              text=text, folder=folder,
                                              thumb=bool(rec_of) and book.has_thumbnail(rec_of)),
                            headers=pages.headers())

    @app.get("/l/{token}/t")
    def thumbnail(token: str, request: Request):
        """A file's preview picture, behind the same walls as its bytes: the thumbnail its record names, else the
        one a camera or phone stored inside a JPEG (EXIF). Nothing is made: a file with neither is a 404 and the
        list shows its kind. Not a use on the link's count."""
        claim, _, book = link_of(token)
        if claim.mode != dl.READ:
            raise _Refusal(403, "this link is for uploading, not reading")
        path = request.query_params.get("path") or claim.path
        if not dl.within_scope(path, claim.path):
            raise _not_here()
        path = dl.normalize_scope(path)
        root = book.root()
        rec_of = walled(book, path, root)
        try:
            src = book.thumbnail_source(rec_of) if rec_of else None
            if src is not None:
                if src.size > THUMB_MAX:
                    raise _not_here()
                body = b"".join(src.ranges(0, src.size))
            elif rec_of is None:
                raise _not_here()
            else:
                body = embedded_preview(book, path, root, rec_of)
                if not body:
                    raise _not_here()
        except _Refusal:
            raise
        except Exception:  # noqa: BLE001 — a blob that will not open is "no picture", never a 500 per row
            log.warning("mnembyte: a thumbnail under %s would not open", path, exc_info=True)
            raise _not_here()
        dims = jpeg_size(body)                          # the drive makes small JPEGs; nothing else is served
        if dims is None or max(dims) > THUMB_SIDE_MAX:
            raise _not_here()
        return Response(body, media_type="image/jpeg",
                        headers={**_NO_STORE, "Content-Security-Policy": "sandbox; default-src 'none'"})

    def embedded_preview(book: DriveBook, path: str, root: Optional[str], rec_of: dict) -> bytes:
        """The EXIF preview inside the JPEG at `path` (the caller passed the walls), or b"". Nothing is opened
        unless the file is a JPEG by its record or name. Kept per (book, the bytes' identity — the record's
        source ypath, or the leaf's kuri): a new upload elsewhere in the folder does not throw it away. Only a
        preview that may be served (≤ THUMB_SIDE_MAX) is kept; anything else is kept as "none"."""
        name = path.rsplit("/", 1)[-1]
        if not is_jpeg(rec_of or None, name):
            return b""
        ident = (rec_of.get("source") or {}).get("ypath") if rec_of else book.leaf_kuri(path, root=root)
        key = (book.book_uuid, ident) if ident else (book.book_uuid, root, path)
        with walls_lock:
            hit = exif_cache.get(key)
        if hit is not None:
            return hit
        if not exif_gate.acquire(timeout=20):
            raise _Refusal(503, "busy — try again")     # the page shows the kind; a reload asks again
        try:
            src = book.open_source(path, root=root)
            got = b""
            if src is not None:
                got = exif_thumbnail(b"".join(src.ranges(0, min(src.size, EXIF_HEAD)))) or b""
                dims = jpeg_size(got) if got else None
                if dims is None or max(dims) > THUMB_SIDE_MAX:
                    got = b""
        finally:
            exif_gate.release()
        with walls_lock:
            if len(exif_cache) >= 512:
                exif_cache.pop(next(iter(exif_cache)))
            exif_cache[key] = got
        return got

    @app.get("/l/{token}/v")
    def viewer(token: str, request: Request):
        claim, rec, book = link_of(token)
        if claim.mode != dl.READ:
            raise _Refusal(403, "this link is for uploading, not reading")
        path = request.query_params.get("path") or claim.path
        if not dl.within_scope(path, claim.path):
            raise _not_here()
        return view(claim, rec, book, token, dl.normalize_scope(path))

    if front is not None and door_spaces is not None:      # A6: a signed-in member's files
        from .files import files_roles_for, register_files
        from .front import _shell, page_headers
        register_files(app, session_of=app.state.front_session_of, spaces=door_spaces, opener=opener,
                       listing=listing, serve=serve,
                       roles=files_roles if files_roles is not None else files_roles_for(front, front_fetch),
                       shell=_shell, headers=page_headers, inline_mimes=frozenset(_INLINE_MIMES))

    return app


class _closing:
    def __init__(self, f: Any):
        self.f = f

    def __enter__(self):
        return self.f

    def __exit__(self, *exc):
        close = getattr(self.f, "close", None)
        if close:
            close()


class _Crc:
    """CRC32C over what `put_stream` read, compared with the bucket's own (base64 big-endian)."""

    def __init__(self):
        try:
            import google_crc32c
            self._c = google_crc32c.Checksum()
        except Exception:  # noqa: BLE001 — no library: no comparison (the size check still stands)
            self._c = None

    def update(self, chunk: bytes) -> None:
        if self._c is not None:
            self._c.update(chunk)

    def matches(self, expected_b64: str) -> bool:
        if self._c is None:
            return True
        return base64.b64encode(self._c.digest()).decode("ascii") == expected_b64
