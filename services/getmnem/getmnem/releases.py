"""The release databook, as getmnem reads it (docs/release-databook-plan.md, R4).

    /<product>/<channel>/<YYYY-MM>/<DD>/<version>.yobj    one sealed `release` record per build (in the book)

getmnem holds a LISTENER seat on that one book (the operator, 2026-12-01): the book's content key, from Secret Manager.
It lists folders through the deployment index (HTTP, no bucket access) and opens records with the key.

It NEVER reads the deployment's content bucket (the operator, 2026-12-03): the nightly copies each build, byte for byte,
into the release bucket of its own, named by content alone (`content.release_book.release_object_key`):

    files/<blake3 hex>      the build's file, plaintext: only ever signed out by URL, never read here
    records/<blake3 hex>    the record's SEALED leaf: read, re-hashed against the index's kuri, opened with the key

A zip is never read at all. getmnem writes nothing to the book.

This module is the image's own small reader, not `content.release_book` (the library that FILES builds): the
image does not ship the `content` package. What the two must agree on is pinned in the tests: the path shape, the
object keys, the seal (ChaCha20-Poly1305, `nonce || ciphertext`, AAD `mnembook:<channel>`), the version ordering
(:func:`version_key`) and which build is latest.

Every name that reaches the index or the bucket is built from segments a regex fullmatched, and every kuri from
a record must be `blake3://<64 hex>` before it becomes an object key, always under its fixed prefix.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from typing import Callable, Iterable, Optional

SEGMENT_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
MONTH_RE = re.compile(r"[0-9]{4}-(0[1-9]|1[0-2])")      # ASCII digits only (\d takes any script's)
DAY_RE = re.compile(r"(0[1-9]|[12][0-9]|3[01])")
NAME_RE = re.compile(r"[0-9A-Za-z][0-9A-Za-z._+-]{0,127}")
VERSION_RE = re.compile(r"[0-9A-Za-z][0-9A-Za-z.+_-]{0,63}")
SHA256_RE = re.compile(r"[0-9a-f]{64}")
_KURI_RE = re.compile(r"blake3://([0-9a-f]{64})")
_DATED_RE = re.compile(r"(\d{4})\.(\d{2})\.(\d{2})-([1-9]\d{0,5})")
NONCE_LEN = 12
MAX_PER_DAY = 16                   # builds a page reads from one day folder (a day holds a handful)
MAX_SKIPPED = 8                    # unreadable builds `latest` passes over before it gives up
log = logging.getLogger("getmnem.releases")


class BookUnreadable(RuntimeError):
    """The book answered with something getmnem cannot use: a record that does not open with the key, or does not
    parse. Served as a 503: the release exists, getmnem cannot read it right now."""


class RecordGone(BookUnreadable):
    """The index lists a record whose copy is no longer in the release bucket: a deliberate retraction. It is the ONE
    unreadable kind that does not make the book unreadable: a line whose every record is gone has no build (404),
    while a record that is there and does not open (or hash) stays a 503. Still a BookUnreadable to any caller that
    does not tell them apart."""


FILES_PREFIX = "files/"            # content.release_book.RELEASE_FILES_PREFIX
RECORDS_PREFIX = "records/"        # content.release_book.RELEASE_RECORDS_PREFIX
PREFIX_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,62}/")


def object_key(kuri: str, *, prefix: str) -> Optional[str]:
    """`<prefix><blake3 hex>` (a pinned copy of `content.release_book.release_object_key`), or None for anything
    that is not a blake3 kuri. `prefix` is one folder (`files/`, `records/`): a key can never leave it."""
    if not (isinstance(prefix, str) and PREFIX_RE.fullmatch(prefix)):
        raise ValueError(f"an object prefix is one lower-case folder ending in '/', not {prefix!r}")
    m = _KURI_RE.fullmatch(kuri) if isinstance(kuri, str) else None
    return f"{prefix}{m[1]}" if m else None


def blake3_kuri(data: bytes) -> str:
    import blake3
    return "blake3://" + blake3.blake3(data).hexdigest()


def unseal(token: bytes, key: bytes, *, channel_id: int) -> bytes:
    """`content.crypto.unseal` for a book leaf: raises BookUnreadable on a wrong key, tampering or a short token."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
    if len(token) < NONCE_LEN:
        raise BookUnreadable("a sealed record shorter than its nonce")
    try:
        return ChaCha20Poly1305(key).decrypt(token[:NONCE_LEN], token[NONCE_LEN:], f"mnembook:{channel_id}".encode())
    except InvalidTag as e:
        raise BookUnreadable("a record that does not open with the book key") from e


def _base(entry: dict) -> tuple:
    return str(entry.get("path", "")).rstrip("/").rsplit("/", 1)[-1], bool(entry.get("is_folder"))


UNORDERED = (0, 0, 0, 0, 0)
_SEMVER_RE = re.compile(r"(0|[1-9]\d{0,8})\.(0|[1-9]\d{0,8})\.(0|[1-9]\d{0,8})")


def version_key(v) -> tuple:
    """A COPY of `content.release_book.version_key` (this image does not ship `content`); the tests pin the two
    equal. `M.N.P` as integers, then dated `YYYY.MM.DD-n` below every `M.N.P`, then anything else
    (:data:`UNORDERED`), which is never compared as text and never latest."""
    if isinstance(v, str):
        m = _SEMVER_RE.fullmatch(v)
        if m:
            return (2, int(m[1]), int(m[2]), int(m[3]), 0)
        m = _DATED_RE.fullmatch(v)
        if m:
            return (1, int(m[1]), int(m[2]), int(m[3]), int(m[4]))
    return UNORDERED


class ReleaseBook:
    """Read-only view of the release book. `list_folder(folder) -> [{"path", "kuri", "is_folder"}]` is the index's
    `/books/{uuid}/list` (every page); `read_object(key) -> bytes | None` is the RELEASE bucket (never the
    deployment's content bucket). `latest` is cached for `latest_ttl` seconds per line, so a burst of `/download`s
    costs one index walk."""

    def __init__(self, *, channel_id: int, key: bytes,
                 list_folder: Callable[[str], Iterable[dict]], read_object: Callable[[str], Optional[bytes]],
                 files_prefix: str = FILES_PREFIX, records_prefix: str = RECORDS_PREFIX,
                 latest_ttl: float = 30.0, clock: Callable[[], float] = time.monotonic,
                 hasher: Callable[[bytes], str] = blake3_kuri,
                 store_ok: Callable[[], bool] = lambda: True, store_ok_ttl: float = 10.0):
        if not isinstance(key, (bytes, bytearray)) or len(key) != 32:
            raise ValueError("the release book key is 32 bytes")
        object_key("blake3://" + "0" * 64, prefix=files_prefix)          # each prefix is one folder…
        object_key("blake3://" + "0" * 64, prefix=records_prefix)
        if files_prefix == records_prefix:                               # …and they are two different ones
            raise ValueError("the files and records prefixes must differ")
        self.channel_id, self.key = int(channel_id), bytes(key)
        self.files_prefix, self.records_prefix = files_prefix, records_prefix
        self._ls, self._read_object, self._hash = list_folder, read_object, hasher
        self._ttl, self._clock = float(latest_ttl), clock
        self._latest: dict = {}
        self._pages: dict = {}
        self._lock = threading.Lock()
        self._store_ok, self._store_ok_ttl, self._store_seen = store_ok, float(store_ok_ttl), None

    def key_of(self, kuri: str) -> Optional[str]:
        """The object key a build's FILE is signed out from: always `<files_prefix><hex>`, or None."""
        return object_key(kuri, prefix=self.files_prefix)

    def _record(self, kuri: str) -> Optional[dict]:
        k = object_key(kuri, prefix=self.records_prefix)
        if k is None:
            return None
        raw = self._read_object(k)
        if raw is None:                          # listed in the book, not copied yet (or the copy failed)
            raise RecordGone("a record the index lists has no copy in the release bucket")
        if self._hash(raw) != kuri:              # the copy must be the leaf the index names, byte for byte
            raise BookUnreadable("a record copy that does not hash to its leaf's kuri")
        try:
            doc = json.loads(unseal(raw, self.key, channel_id=self.channel_id))
        except ValueError as e:
            raise BookUnreadable("a record that is not JSON") from e
        return doc if isinstance(doc, dict) else None

    def _gone_is_a_retraction(self) -> bool:
        """True when the release bucket itself is there (checked, cached briefly). A store's `get` answers None for
        every 404, a missing bucket included, so "every record is gone" is only a retraction if the bucket exists."""
        now = self._clock()
        with self._lock:
            seen = self._store_seen
        if seen and now - seen[0] < self._store_ok_ttl:
            return seen[1]
        try:
            ok = bool(self._store_ok())
        except Exception as e:                                 # a bucket that cannot be asked about is not known to be there
            log.warning("release bucket check failed: %s", type(e).__name__)   # never the text: it can carry the bucket URL
            ok = False
        with self._lock:
            self._store_seen = (now, ok)
        return ok

    def _records_on(self, folder: str, ls: Optional[Callable] = None) -> list:
        """`[(version, leaf_kuri)]` of the `<version>.yobj` leaves in a day folder."""
        out = []
        for e in (ls or self._ls)(folder):
            name, is_folder = _base(e)
            v = name[:-len(".yobj")] if name.endswith(".yobj") else ""
            if not is_folder and VERSION_RE.fullmatch(v) and isinstance(e.get("kuri"), str):
                out.append((v, e["kuri"]))
        return out

    def _pick(self, line: str, ls: Callable, skip: set) -> Optional[tuple]:
        """`(key, month, day, kuri)` of the highest version on the line whose leaf is not in `skip`, walked as
        `content.release_book.latest` walks it: days newest first, stopping at the first day whose best is an
        `M.N.P`; dated builds never beat an `M.N.P`."""
        best = None
        months = sorted((n for n, f in map(_base, ls(line)) if f and MONTH_RE.fullmatch(n)), reverse=True)
        for month in months:
            days = sorted((n for n, f in map(_base, ls(f"{line}/{month}")) if f and DAY_RE.fullmatch(n)),
                          reverse=True)
            for day in days:
                found = [(v, k) for v, k in self._records_on(f"{line}/{month}/{day}", ls)
                         if version_key(v) != UNORDERED and k not in skip]
                if not found:
                    continue
                v, kuri = max(found, key=lambda vk: version_key(vk[0]))
                if best is None or version_key(v) > best[0]:
                    best = (version_key(v), month, day, kuri)
                if best[0][0] == 2:
                    break
            else:
                continue
            break
        return best

    def _latest_uncached(self, line: str) -> Optional[dict]:
        """The highest build on the line whose record can be read. A build whose record copy is missing or bad
        (the nightly pushed it but its copy has not landed) is skipped and logged, and the next highest is served,
        up to :data:`MAX_SKIPPED` of them. When none can be read: None (no build) if every one was a retracted record
        (:class:`RecordGone`), BookUnreadable if any was there and would not open."""
        memo: dict = {}

        def ls(folder: str) -> list:                       # each folder listed once per walk, however many retries
            if folder not in memo:
                memo[folder] = list(self._ls(folder))
            return memo[folder]

        skip: set = set()
        unreadable = None                                  # the last record that was THERE and would not open
        for _ in range(MAX_SKIPPED + 1):
            best = self._pick(line, ls, skip)
            if best is None:
                break
            try:
                rec = self._record(best[3])
            except BookUnreadable as e:
                log.warning("release line %s: skipping %s/%s %s: %s", line, best[1], best[2], best[3], e)
                skip.add(best[3])
                if not isinstance(e, RecordGone):
                    unreadable = e
                continue
            if rec is None:
                skip.add(best[3])
                continue
            return {"month": best[1], "day": best[2], "record": rec}
        else:                                              # out of attempts: is there still a build we did not try?
            if self._pick(line, ls, skip) is not None:
                raise BookUnreadable(f"no readable build on {line} in {MAX_SKIPPED + 1} tries: "
                                     f"{unreadable or 'records gone'}")
        if unreadable is not None:
            raise BookUnreadable(f"no readable build on {line}: {unreadable}")
        if skip and not self._gone_is_a_retraction():
            raise BookUnreadable(f"every record on {line} is gone, and so may be the release bucket")
        return None

    def latest(self, product: str, channel: str) -> Optional[dict]:
        """`{"month", "day", "record"}` of the highest readable build on the line (:func:`version_key`), or None
        when it has none."""
        line = f"/{product}/{channel}"
        now = self._clock()
        with self._lock:
            hit = self._latest.get(line)
            if hit and now - hit[0] < self._ttl:
                return hit[1]
        found = self._latest_uncached(line)
        with self._lock:
            self._latest[line] = (now, found)
        return found

    def _cached(self, key: tuple, fill: Callable):
        now = self._clock()
        with self._lock:
            hit = self._pages.get(key)
            if hit and now - hit[0] < self._ttl:
                self._pages[key] = self._pages.pop(key)       # LRU: a hit goes to the back
                return hit[1]
        got = fill()
        with self._lock:
            self._pages.pop(key, None)                        # LRU: a refilled entry goes to the back
            self._pages[key] = (now, got)
            while len(self._pages) > 64:                      # a bounded cache: months are few, but URLs are free
                self._pages.pop(next(iter(self._pages)))
        return got

    def months(self, product: str, channel: str) -> list:
        """The line's `YYYY-MM` folders, newest first (the line's page)."""
        line = f"/{product}/{channel}"
        return self._cached(("months", line), lambda: _months(self, line))

    def month_builds(self, product: str, channel: str, month: str) -> list:
        """Every readable build filed in `month`, newest first (the month's page)."""
        line = f"/{product}/{channel}"
        return self._cached(("month", line, month), lambda: _month_builds(self, line, month))

    def artifact(self, product: str, channel: str, month: str, day: str, name: str) -> Optional[dict]:
        """`{"record", "artifact"}` for the file called `name` filed on that day, or None. Reads each record on the
        day (a day holds a handful of builds). A record that cannot be read is passed over, so one build's missing
        copy never hides another; BookUnreadable only when nothing matched and some record could not be read."""
        unreadable, gone = None, False
        for _, kuri in sorted(self._records_on(f"/{product}/{channel}/{month}/{day}"),
                              key=lambda vk: version_key(vk[0]), reverse=True):
            try:
                rec = self._record(kuri)
            except BookUnreadable as e:
                log.warning("release line /%s/%s/%s/%s: skipping %s: %s", product, channel, month, day, kuri, e)
                if isinstance(e, RecordGone):              # a retracted record is simply not there
                    gone = True
                else:
                    unreadable = e
                continue
            for a in (rec or {}).get("artifacts") or []:
                if isinstance(a, dict) and a.get("name") == name:
                    return {"record": rec, "artifact": a}
        if unreadable is not None:
            raise BookUnreadable(f"{name} not found among the readable records: {unreadable}")
        if gone and not self._gone_is_a_retraction():
            raise BookUnreadable(f"{name}: its records are gone, and so may be the release bucket")
        return None


def _months(book: "ReleaseBook", line: str) -> list:
    return sorted((n for n, f in map(_base, book._ls(line)) if f and MONTH_RE.fullmatch(n)), reverse=True)


def _month_builds(book: "ReleaseBook", line: str, month: str) -> list:
    """`[{"day", "version", "record"}]` of every readable build filed in `month`, newest first. A record that cannot
    be read is passed over and logged (a page lists what can be downloaded, never what cannot)."""
    out, unreadable, gone = [], None, False
    days = sorted((n for n, f in map(_base, book._ls(f"{line}/{month}")) if f and DAY_RE.fullmatch(n)), reverse=True)
    for day in days[:31]:
        found = [(v, k) for v, k in book._records_on(f"{line}/{month}/{day}") if version_key(v) != UNORDERED]
        for v, kuri in sorted(found, key=lambda vk: version_key(vk[0]), reverse=True)[:MAX_PER_DAY]:
            try:
                rec = book._record(kuri)
            except BookUnreadable as e:          # as `artifact`: a retracted record is simply not there
                log.warning("release line %s: page skips %s/%s %s: %s", line, month, day, kuri, e)
                if isinstance(e, RecordGone):
                    gone = True
                else:
                    unreadable = e
                continue
            if isinstance(rec, dict):
                out.append({"day": day, "version": v, "record": rec})
    if not out and unreadable is not None:
        raise BookUnreadable(f"{line}/{month}: no readable build: {unreadable}")
    if not out and gone and not book._gone_is_a_retraction():
        raise BookUnreadable(f"{line}/{month}: its records are gone, and so may be the release bucket")
    out.sort(key=lambda b: (b["day"], version_key(b["version"])), reverse=True)
    return out


def index_list_folder(get_json: Callable[[str], Optional[dict]], book_uuid: str, *, page: int = 200):
    """`list_folder` over the index's `/books/{uuid}/list`, following `next_cursor`. `get_json(path)` returns the
    decoded body, or None for a folder that is not there."""
    from urllib.parse import quote

    def ls(folder: str) -> list:
        out: list = []
        cursor: Optional[str] = None
        for _ in range(1000):                                  # a bound, never a loop on a cursor that repeats
            q = f"/books/{quote(book_uuid, safe='')}/list?folder={quote(folder, safe='/')}&limit={int(page)}"
            if cursor:
                q += f"&cursor={quote(cursor, safe='')}"
            body = get_json(q)
            if not body:
                break
            out.extend(e for e in body.get("entries") or [] if isinstance(e, dict))
            nxt = body.get("next_cursor")
            if not nxt or nxt == cursor:
                break
            cursor = nxt
        return out
    return ls


def http_get_json(base_url: str, *, timeout: float = 10.0):  # pragma: no cover — live wiring
    """GET `<base_url><path>` → decoded JSON; None on 404. Unsigned: the index's list route accepts that during
    its accept-both transition. When the index requires signed lists, this is where the listener's
    X-Mnem-Token/X-Mnem-Delegation headers go (R6)."""
    import urllib.error
    import urllib.request

    def get(path: str) -> Optional[dict]:
        try:
            with urllib.request.urlopen(base_url.rstrip("/") + path, timeout=timeout) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            raise
    return get
