"""`handover_drop`: the custodian's drop for a person's handover package (HO3, docs/design-machine-agents.md §6.2, §6.5).

INERT: a library with no `@tool`, no request kind, no route and no caller. The console and the intake will call it once
the room's package format (HO2) exists. The custodian holds the package as an OPAQUE blob: it never opens, parses or
logs it. The package is sealed by the person's passphrase alone (it must open on a new machine before any identity
exists), so the custodian cannot read it and nothing here could; what it can do is hold it briefly and hand it out once.

THE FOUR RULES
  * ACCEPT only from an active identity of a person: the person's own address or one of their active machines (the old
    room signs with its machine), never an agent, never an address the directory does not know. Size is capped, an empty
    blob is refused, and one PERSON may have only a few packages waiting at once, counted across their own address and
    all their machines, under a per-person file lock (so racing accepts, in threads or processes, cannot pass the cap).
    The OWNER of a drop is that person, not the address that signed it (`by`, kept for the audit only).
  * HAND OUT ONCE. `accept` returns a one-time FETCH TOKEN (the link is the token; the caller builds the URL). A fetch
    by token claims the drop, returns the blob, and deletes the bytes. A second fetch finds it `used`. The person may also
    fetch their own drop from the console (`fetch_as_owner`, the caller has authenticated them); that claims it the same way. The owner routes re-check that
    the requester is ACTIVE now (a retired machine can neither fetch nor revoke) and is the drop's person.
  * EXPIRE. A drop not fetched in time (default 24 hours, at most 7 days) answers `expired`; `purge` deletes its bytes
    at expiry and the whole drop (folder, link hash, index entry) once a GRACE period has passed (default 24 hours after
    the drop was CLOSED, or after expiry if it never was, whichever is earlier; until then a used link answers `used`, not `unknown`). A folder whose metadata file is truly ABSENT (a crash while
    writing) is removed after an hour; one whose metadata cannot be READ right now (no descriptors, permissions, bad JSON)
    is never touched: purge skips it and counts it in `skipped_unreadable`. The store is bounded by what is live plus the grace window.
  * NEVER LEAK. The store keeps only the SHA-256 of the token, so a copy of the store holds no usable link. The audit
    line says who, when, what and how big (never the token, never the bytes, never a passphrase).

THE ONE-TIME CLAIM is a `closed` marker written to a temp file and LINKED into place (`os.link` fails if it exists): whoever creates it (a fetch, a revoke, a purge) wins, and
two fetches racing for one drop cannot both get the bytes, in one process or in two.

KNOWN LIMIT: a folder with no `meta.json` AND no readable `intent.json` older than an hour is swept without its person's
lock (no intent record means no person to lock). `put` writes the intent record right after creating the folder, so only a
put stopped in that instant for over an hour (SIGSTOP, a long suspend) can be swept as it resumes. What the resumed put then
does depends on where the sweep is: usually its next write fails (`unavailable`, nothing left behind), but a put that resumes
DURING the sweep, after the listing saw the blob, can finish a drop with no blob; a fetch answers `unknown` for it, and it
expires and is swept like any drop. The person's remedy is to send the package again.

The caller verifies the sender's signature and builds the fetch URL; this module decides and stores."""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import logging
import math
import os
import re
import secrets
import shutil
import stat
import time
from typing import Any, Callable, Iterator, Optional

_log = logging.getLogger(__name__)

DEFAULT_MAX_BYTES = 8 * 1024 * 1024        # a sealed package carries one encrypted backup file: kilobytes, not megabytes
DEFAULT_TTL_SECONDS = 24 * 3600
MAX_TTL_SECONDS = 7 * 24 * 3600
DEFAULT_MAX_PENDING = 3                    # packages one person may have waiting at once
DEFAULT_GRACE_SECONDS = 24 * 3600          # how long a closed or expired drop's record stays before purge removes it
ORPHAN_SECONDS = 3600                      # a folder with no metadata this old is a crash's leftover
MIN_GRACE_SECONDS = 300                    # a purge must never meet a claim that is still reading its bytes
MAX_LOGGED = 64                            # an address in an audit line is cut to this many characters

ACCEPT_REFUSALS = (
    "empty",               # no bytes
    "too_big",             # over the size cap
    "bad_blob",            # not bytes
    "bad_ttl",             # a ttl that is not a finite positive number
    "sender_not_person",   # an agent, or an address the directory does not know
    "sender_not_active",   # the person or machine is not active now
    "too_many_pending",    # the person already has the most that may wait
    "unavailable",         # the directory could not be read, or the store could not be written
)
FETCH_REFUSALS = (
    "unknown",             # no such link (also an owner asking for a drop that is not theirs)
    "expired",
    "used",
    "revoked",
    "not_active",          # an owner route from an address that is not active now
    "unavailable",         # the directory could not be read
)

_ID = re.compile(r"[0-9a-f]{32}")
_TOKEN = re.compile(r"[A-Za-z0-9_-]{20,128}")


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _iso(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def _ttl(value: Any) -> Optional[float]:
    """`value` as a ttl in seconds clamped to the cap, or None when it is not a finite positive number. Huge ints (JSON
    has no limit) are compared, never converted, so they cannot overflow."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        if isinstance(value, float) and not math.isfinite(value):
            return None
        if value <= 0:
            return None
        return float(MAX_TTL_SECONDS) if value >= MAX_TTL_SECONDS else float(value)
    except (OverflowError, ValueError):
        return None


def _bound(value: Any) -> Any:
    """Every audit field is bounded whatever its type: text is cut, small numbers and None pass, anything else
    (bytes, lists, dicts, huge ints) is replaced."""
    if isinstance(value, str):
        return value[:MAX_LOGGED]
    if value is None or isinstance(value, (bool, float)) or (isinstance(value, int) and abs(value) < 2 ** 53):
        return value
    return "invalid"


def _finite(value: Any) -> bool:
    try:
        return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)
    except OverflowError:                                    # an int too large for a float is not finite for our purposes
        return False


def _is_id(value: Any) -> bool:
    return isinstance(value, str) and _ID.fullmatch(value) is not None


class FileDropStore:
    """Drops on disk: `<root>/drops/<id>/{blob,meta.json,closed}`, `<root>/tokens/<sha256(token)>` (the drop id),
    `<root>/people/<sha256(person)>/<id>` (an index entry per drop still open, so a person's count is a short listing)
    and `<root>/locks/<sha256(person)>`. Every folder is 0700 and every file 0600. Safe across processes: the claim is
    `O_EXCL` and the per-person lock is `flock`. It needs a LOCAL POSIX filesystem (not NFS, not an object-store mount)."""

    def __init__(self, root: str) -> None:
        self.root = root
        for sub in ("", "drops", "tokens", "people", "locks"):
            path = os.path.join(root, sub) if sub else root
            os.makedirs(path, mode=0o700, exist_ok=True)
            os.chmod(path, 0o700)

    def _dir(self, drop_id: str) -> str:
        if not _is_id(drop_id):
            raise ValueError("bad drop id")
        return os.path.join(self.root, "drops", drop_id)

    def _people(self, person: str) -> str:
        return os.path.join(self.root, "people", _digest(person))

    @contextlib.contextmanager
    def lock(self, person: str) -> Iterator[None]:
        fd = os.open(os.path.join(self.root, "locks", _digest(person)),
                     os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)   # a planted symlink is not followed
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)                                       # closing releases the lock

    @staticmethod
    def _write(path: str, data: bytes) -> None:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
        except BaseException:
            with contextlib.suppress(OSError):
                os.remove(path)                              # a file this call made and could not fill
            raise

    def put(self, drop_id: str, blob: bytes, meta: dict, token_digest: str) -> None:
        """Write an intent record, the blob, the link, the index entry, and the metadata LAST (its presence means the
        drop is whole). The intent record names the link and the index entry, so a crash leaves a folder `purge` can
        clean completely. Any failure removes what THIS call wrote and re-raises; a drop id that is already taken fails
        without touching the folder that holds it."""
        d = self._dir(drop_id)
        os.makedirs(d, mode=0o700)                              # FileExistsError: nothing of ours exists yet
        made_token = made_index = False
        try:
            self._write(os.path.join(d, "intent.json"), json.dumps(
                {"person": meta["person"], "token_digest": token_digest}).encode())
            self._write(os.path.join(d, "blob"), blob)
            fd = os.open(os.path.join(self.root, "tokens", token_digest),
                         os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)   # exists: not ours
            made_token = True                                   # created: ours to remove, even half-written
            with os.fdopen(fd, "wb") as f:
                f.write(drop_id.encode())
            os.makedirs(self._people(meta["person"]), mode=0o700, exist_ok=True)
            self._write(os.path.join(self._people(meta["person"]), drop_id), b"")
            made_index = True
            self._write_meta(drop_id, meta)
            with contextlib.suppress(OSError):
                os.remove(os.path.join(d, "intent.json"))        # the drop is whole: the crash record is not needed
        except BaseException:
            shutil.rmtree(d, ignore_errors=True)
            if made_token:
                self.delete_token(token_digest)
            if made_index:
                self.unindex(meta["person"], drop_id)
            raise

    def _write_meta(self, drop_id: str, meta: dict) -> None:
        d = self._dir(drop_id)
        tmp = os.path.join(d, "meta.json.tmp")
        with contextlib.suppress(OSError):
            os.remove(tmp)
        self._write(tmp, json.dumps(meta, sort_keys=True).encode())
        os.replace(tmp, os.path.join(d, "meta.json"))

    def remove(self, drop_id: str, person: Optional[str], token_digest: Optional[str]) -> bool:
        """Delete everything of a drop: its folder, its link and its index entry. Returns True only when the folder is
        really GONE. When it is not (an unwritable folder, an I/O fault) the link and the index entry are KEPT, so the
        drop stays accounted for and the next purge tries again; the caller counts it as skipped."""
        d = self._dir(drop_id)
        if not self._clear(d, keep="meta.json"):                 # everything but the record that names link and person
            return False
        if token_digest:
            self.delete_token(token_digest)
        if person:
            self.unindex(person, drop_id)
        return self._finish(d, "meta.json")                      # the record goes LAST: a crash before it is a retry

    @staticmethod
    def _clear(d: str, keep: str) -> bool:
        """Remove every entry of folder `d` except the file `keep` (the record that names the link and the person, which
        must outlive every partial failure). True when nothing else is left."""
        try:
            names = os.listdir(d)
        except FileNotFoundError:
            return True
        except OSError:
            return False
        for name in names:
            if name == keep:
                continue
            path = os.path.join(d, name)
            if os.path.isdir(path) and not os.path.islink(path):
                shutil.rmtree(path, ignore_errors=True)
            else:
                with contextlib.suppress(OSError):
                    os.remove(path)
            if os.path.lexists(path):
                return False
        return True

    @staticmethod
    def _finish(d: str, keep: str) -> bool:
        """Delete the record file `keep`, then the folder. True when the folder is gone."""
        with contextlib.suppress(OSError):
            os.remove(os.path.join(d, keep))
        with contextlib.suppress(OSError):
            os.rmdir(d)
        return not os.path.lexists(d)

    def _token_text(self, token_digest: str) -> Optional[str]:
        try:
            with open(os.path.join(self.root, "tokens", token_digest)) as f:
                return f.read().strip()
        except OSError:
            return None

    def intent_person(self, drop_id: str) -> Optional[str]:
        """The person a crashed or running `put` recorded in its intent file, or None."""
        try:
            with open(os.path.join(self._dir(drop_id), "intent.json")) as f:
                person = json.load(f).get("person")
        except (OSError, ValueError, AttributeError, RecursionError):
            return None
        return person if isinstance(person, str) and person else None

    def remove_orphan(self, drop_id: str) -> bool:
        """Clean up a folder a crashed `put` left: the folder, and the link and index entry its intent record names (the
        link only when it points at THIS drop)."""
        d = self._dir(drop_id)
        person = digest = None
        try:
            with open(os.path.join(d, "intent.json")) as f:
                intent = json.load(f)
            person, digest = intent.get("person"), intent.get("token_digest")
        except (OSError, ValueError, AttributeError):
            pass
        if not self._clear(d, keep="intent.json"):               # the intent record outlives every partial failure
            return False
        if isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest) \
                and self._token_text(digest) in ("", drop_id):          # this drop's link, or one a crash left empty
            self.delete_token(digest)
        if isinstance(person, str):
            self.unindex(person, drop_id)
        return self._finish(d, "intent.json")

    def unindex(self, person: str, drop_id: str) -> None:
        with contextlib.suppress(OSError):
            os.remove(os.path.join(self._people(person), drop_id))

    def open_ids(self, person: str) -> list:
        try:
            return [n for n in os.listdir(self._people(person)) if _is_id(n)]
        except OSError:
            return []

    def by_token(self, token_digest: str) -> Optional[str]:
        try:
            with open(os.path.join(self.root, "tokens", token_digest)) as f:
                drop_id = f.read().strip()
        except (OSError, ValueError):
            return None
        return drop_id if _is_id(drop_id) else None

    def meta_state(self, drop_id: str) -> tuple:
        """`("ok", meta)`, `("absent", None)` when meta.json truly does not exist (or the folder is gone), or
        `("unreadable", None)` for ANY other failure: no descriptors, no permission, an I/O error, bad or truncated
        JSON. Only "absent" may be read as "there is no such record"."""
        path = os.path.join(self._dir(drop_id), "meta.json")
        try:
            os.lstat(path)
        except FileNotFoundError:
            return "absent", None
        except OSError:
            return "unreadable", None
        try:
            with open(path) as f:
                data = json.load(f)
        except (OSError, ValueError, RecursionError):
            return "unreadable", None
        return ("ok", data) if self._well_formed(drop_id, data) else ("unreadable", None)

    @staticmethod
    def _well_formed(drop_id: str, m: Any) -> bool:
        """Valid JSON of the wrong shape is as unreadable as broken JSON: every field the code reads must be there."""
        return (isinstance(m, dict) and m.get("drop") == drop_id
                and isinstance(m.get("person"), str) and bool(m["person"])
                and isinstance(m.get("by"), str)
                and isinstance(m.get("token_digest"), str) and re.fullmatch(r"[0-9a-f]{64}", m["token_digest"]) is not None
                and _finite(m.get("expires_at_epoch"))
                and isinstance(m.get("size"), int) and not isinstance(m["size"], bool) and m["size"] >= 0)

    def meta(self, drop_id: str) -> Optional[dict]:
        """The drop's metadata, or None when there is none or it cannot be read (the callers that act on None only
        refuse; `purge` uses `meta_state` and never deletes on an unreadable one)."""
        state, data = self.meta_state(drop_id)
        return data if state == "ok" else None

    def is_closed(self, drop_id: str) -> bool:
        return os.path.exists(os.path.join(self._dir(drop_id), "closed"))

    def folders(self) -> list:
        """`(drop_id, folder_mtime)` for every folder under `drops/`, whole or not."""
        out = []
        base = os.path.join(self.root, "drops")
        for name in os.listdir(base):
            if _is_id(name):
                with contextlib.suppress(OSError):
                    out.append((name, os.stat(os.path.join(base, name)).st_mtime))
        return sorted(out)

    def close(self, drop_id: str, reason: str, at: Optional[float] = None) -> Optional[str]:
        """Create the `closed` marker. None when this call created it (it won); the reason already recorded when one was
        there; "gone" when the drop's folder no longer exists. The marker holds the reason and `at` (the drop's own clock,
        default the wall clock). It is written to a temp file and LINKED into place, so it never exists empty or
        half-written, and `os.link` fails if it exists: exactly one caller wins. Any other write failure (no space, no
        descriptors, permissions) RAISES OSError: every caller must answer it (`unavailable`, or skip)."""
        marker = os.path.join(self._dir(drop_id), "closed")
        tmp = f"{marker}.tmp-{secrets.token_hex(4)}"
        try:
            self._write(tmp, f"{reason} {time.time() if at is None else at}".encode())
        except FileNotFoundError:
            return "gone"
        try:
            os.link(tmp, marker)
        except FileNotFoundError:
            return "gone"
        except FileExistsError:
            state, why, _ts = self.closed_state(drop_id)
            return "gone" if state == "open" else (why if state == "closed" else "used")
        finally:
            with contextlib.suppress(OSError):
                os.remove(tmp)
        return None

    def closed_state(self, drop_id: str) -> tuple:
        """`("open", None, None)` when there is no marker (FileNotFoundError and nothing else), `("closed", reason, when)`
        for a marker that parses, and `("unreadable", None, None)` for any other failure or a marker that does not parse.
        Only "open" may be read as "not closed"."""
        marker = os.path.join(self._dir(drop_id), "closed")
        try:
            mode = os.lstat(marker).st_mode                      # lstat: a dangling symlink is NOT "no marker"
        except FileNotFoundError:
            return "open", None, None
        except OSError:
            return "unreadable", None, None
        if not stat.S_ISREG(mode):
            return "unreadable", None, None
        try:
            with open(marker) as f:
                parts = f.read().split()
        except (OSError, ValueError):                           # including a marker that vanished since the lstat
            return "unreadable", None, None
        try:
            if len(parts) == 2 and parts[0] in ("used", "revoked", "expired") and math.isfinite(float(parts[1])):
                return "closed", parts[0], float(parts[1])
        except ValueError:
            pass
        return "unreadable", None, None

    def read_blob(self, drop_id: str) -> Optional[bytes]:
        """The bytes, or None when there is no blob file. Any other failure (EMFILE, EIO...) RAISES OSError: it is not
        "the drop is gone", and the caller answers `unavailable`."""
        try:
            with open(os.path.join(self._dir(drop_id), "blob"), "rb") as f:
                return f.read()
        except FileNotFoundError:
            return None

    def delete_blob(self, drop_id: str) -> bool:
        """True when there is no blob file afterwards (deleted now, or never there); False when it could not be removed."""
        path = os.path.join(self._dir(drop_id), "blob")
        with contextlib.suppress(OSError):
            os.remove(path)
        return not os.path.lexists(path)

    def delete_token(self, token_digest: str) -> None:
        with contextlib.suppress(OSError):
            os.remove(os.path.join(self.root, "tokens", token_digest))


class HandoverDrop:
    """`identify(address) -> (refusal_or_None, kind, person)` is the caller's directory check (`directory_identify`
    builds one): `kind` is "person", "machine", "agent" or "", and `person` is ONE stable key for the person the
    address belongs to (the same for their own address and every one of their machines). `audit(line)` is an optional
    sink; `clock()` is seconds since the epoch."""

    def __init__(self, store: Any, identify: Callable[[str], tuple], *, audit: Optional[Callable[[dict], None]] = None,
                 clock: Callable[[], float] = time.time, max_bytes: int = DEFAULT_MAX_BYTES,
                 ttl_seconds: float = DEFAULT_TTL_SECONDS, max_pending: int = DEFAULT_MAX_PENDING,
                 grace_seconds: float = DEFAULT_GRACE_SECONDS) -> None:
        ttl = _ttl(ttl_seconds)
        if ttl is None:
            raise ValueError("ttl_seconds must be a finite positive number")
        for name, value in (("max_bytes", max_bytes), ("max_pending", max_pending)):
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{name} must be a whole number of at least 1")
        if not _finite(grace_seconds) or grace_seconds < MIN_GRACE_SECONDS:
            raise ValueError(f"grace_seconds must be a finite number of at least {MIN_GRACE_SECONDS}")
        self._store, self._identify, self._sink, self._clock = store, identify, audit, clock
        self.max_bytes = max_bytes
        self.ttl_seconds = ttl
        self.max_pending = max_pending
        self.grace_seconds = float(grace_seconds)
        self.skipped_unreadable = 0               # drops the last `purge` left alone because their metadata could not be read

    # -- audit: who, when, what, how big. Never the token, never the bytes. -----------------------------------------
    def _log(self, action: str, **fields: Any) -> dict:
        fields = {k: _bound(v) for k, v in fields.items()}
        line = {"event": "handover_drop", "action": action, "at": _iso(self._clock()), **fields}
        _log.info("handover_drop %s", {k: v for k, v in line.items() if k != "event"})
        if self._sink is not None:
            try:
                self._sink(line)
            except Exception:  # noqa: BLE001 — a failing audit sink must not lose or free a drop
                _log.warning("handover_drop audit sink failed", exc_info=True)
        return line

    def _pending(self, person: str) -> int:
        """Drops of `person` that are neither expired nor closed. Reads only that person's index entries."""
        now, n = self._clock(), 0
        for drop_id in self._store.open_ids(person):
            state, m = self._store.meta_state(drop_id)
            if state == "unreadable":
                n += 1                                           # unknown: counted, so the cap fails closed
                continue
            if m is None or self._store.is_closed(drop_id):
                continue
            if m.get("expires_at_epoch", 0) > now:
                n += 1
        return n

    def accept(self, sender: str, blob: Any, *, ttl_seconds: Any = None) -> dict:
        """`{outcome: "accepted", drop, token, expires_at, size}` or `{outcome: "refused", code}`. `token` is the one-time
        fetch secret: it is returned here and never again, and only its hash is kept."""
        def refuse(code: str, size: Optional[int] = None) -> dict:
            self._log("refused", by=sender, code=code, **({"size": size} if size is not None else {}))
            return {"outcome": "refused", "code": code}

        if not isinstance(blob, (bytes, bytearray)):
            return refuse("bad_blob")
        blob = bytes(blob)
        if not blob:
            return refuse("empty", 0)
        if len(blob) > self.max_bytes:
            return refuse("too_big", len(blob))
        if ttl_seconds is None:
            ttl = self.ttl_seconds
        else:
            ttl = _ttl(ttl_seconds)
            if ttl is None:
                return refuse("bad_ttl", len(blob))
        if not isinstance(sender, str):
            return refuse("sender_not_person", len(blob))
        try:
            why, kind, person = self._identify(sender)
        except Exception:  # noqa: BLE001 — never a traceback or a message that could carry a value
            return refuse("unavailable", len(blob))
        if kind not in ("person", "machine"):
            return refuse("sender_not_person", len(blob))
        if why:
            return refuse("sender_not_active", len(blob))     # before the person key: a retired machine has none
        if not isinstance(person, str) or not person:         # the key is text: lock() and the index need it
            return refuse("sender_not_person", len(blob))

        now = self._clock()
        drop_id, token = secrets.token_hex(16), secrets.token_urlsafe(32)
        meta = {"drop": drop_id, "person": person, "by": sender, "size": len(blob), "created_at": _iso(now),
                "expires_at": _iso(now + ttl), "expires_at_epoch": now + ttl, "token_digest": _digest(token)}
        try:
            with self._store.lock(person):                       # the count and the write are one step per person
                if self._pending(person) >= self.max_pending:
                    return refuse("too_many_pending", len(blob))
                self._store.put(drop_id, blob, meta, meta["token_digest"])
        except OSError:
            _log.warning("handover_drop could not write a drop", exc_info=True)
            return refuse("unavailable", len(blob))
        self._log("accepted", drop=drop_id, by=sender, person=person, size=len(blob), expires_at=meta["expires_at"])
        return {"outcome": "accepted", "drop": drop_id, "token": token, "expires_at": meta["expires_at"],
                "size": len(blob)}

    def _close_out(self, meta: dict) -> None:
        self._store.unindex(meta["person"], meta["drop"])

    def _claim(self, drop_id: Optional[str], via: str, by: Optional[str]) -> dict:
        def refuse(code: str, size: Optional[int] = None) -> dict:
            self._log("fetch_refused", drop=drop_id, via=via, code=code, **({"by": by} if by else {}),
                      **({"size": size} if size is not None else {}))
            return {"outcome": "refused", "code": code}

        if not drop_id:
            return refuse("unknown")
        mstate, meta = self._store.meta_state(drop_id)
        if mstate == "unreadable":
            return refuse("unavailable")                          # a transient read fault is not a dead link
        if meta is None:
            return refuse("unknown")
        if meta["expires_at_epoch"] <= self._clock():
            return refuse("expired", meta["size"])
        # READ FIRST, CLAIM SECOND: the bytes are in hand before the drop is closed, so a read that fails closes nothing
        # (the person may fetch again) and a purge can never meet a claim that has not read yet.
        try:
            blob = self._store.read_blob(drop_id)
        except OSError:
            return refuse("unavailable", meta["size"])
        if blob is None:
            state, why, _ts = self._store.closed_state(drop_id)
            return refuse(why if state == "closed" else "unknown", meta["size"])
        try:
            already = self._store.close(drop_id, "used", self._clock())      # the claim: the first to create the marker wins
        except OSError:
            _log.warning("handover_drop could not write a close marker", exc_info=True)
            return refuse("unavailable", meta["size"])                # nothing was handed out, nothing was closed
        if already == "gone":
            return refuse("unknown", meta["size"])                # the folder was removed under us
        if already is not None:
            return refuse("revoked" if already == "revoked" else "expired" if already == "expired" else "used",
                          meta["size"])
        self._close_out(meta)
        self._store.delete_blob(drop_id)                       # the bytes go as soon as they are handed out
        self._log("fetched", drop=drop_id, via=via, size=meta["size"], **({"by": by} if by else {}))
        return {"outcome": "fetched", "blob": blob, "size": len(blob), "drop": drop_id}

    def fetch(self, token: Any) -> dict:
        """The one-time link: `{outcome: "fetched", blob, size, drop}` once, then `{outcome: "refused", code}`."""
        if not isinstance(token, str) or _TOKEN.fullmatch(token) is None:
            self._log("fetch_refused", drop=None, via="link", code="unknown")
            return {"outcome": "refused", "code": "unknown"}
        return self._claim(self._store.by_token(_digest(token)), "link", None)

    def _owner_meta(self, drop_id: Any, requester: str, via: str) -> tuple:
        """`(meta, refusal)` for an owner route: the requester must be ACTIVE now and the drop's person. A drop that is
        not theirs is `unknown`, exactly as one that does not exist."""
        try:
            why, kind, person = self._identify(requester)
        except Exception:  # noqa: BLE001
            return None, "unavailable"
        if kind not in ("person", "machine") or not person or why:
            return None, "not_active"
        if not _is_id(drop_id):
            return None, "unknown"
        mstate, meta = self._store.meta_state(drop_id)
        if mstate == "unreadable":
            return None, "unavailable"
        if meta is None or meta.get("person") != person:
            return None, "unknown"
        return meta, None

    def fetch_as_owner(self, drop_id: Any, requester: str) -> dict:
        """The console route: the caller has authenticated `requester`. Only an ACTIVE address of the person the drop
        belongs to (their own, or any of their machines) may fetch this way; anyone else is told `unknown`. It claims the
        drop exactly as the link does."""
        meta, why = self._owner_meta(drop_id, requester, "owner")
        if meta is None:
            self._log("fetch_refused", drop=_bound(drop_id), via="owner", by=requester, code=why)
            return {"outcome": "refused", "code": why}
        return self._claim(drop_id, "owner", requester)

    def revoke(self, drop_id: Any, requester: str) -> dict:
        """The person withdraws a package that has not been fetched: the link dies and the bytes are deleted."""
        def refuse(code: str, size: Optional[int] = None) -> dict:
            self._log("revoke_refused", drop=_bound(drop_id), by=requester, code=code,
                      **({"size": size} if size is not None else {}))
            return {"outcome": "refused", "code": code}

        meta, why = self._owner_meta(drop_id, requester, "revoke")
        if meta is None:
            return refuse(why)
        if meta.get("expires_at_epoch", 0) <= self._clock():
            return refuse("expired", meta.get("size"))
        try:
            already = self._store.close(drop_id, "revoked", self._clock())
        except OSError:
            _log.warning("handover_drop could not write a close marker", exc_info=True)
            return refuse("unavailable", meta.get("size"))
        if already == "gone":
            return refuse("unknown", meta.get("size"))
        if already is not None:
            return refuse("used" if already == "used" else already, meta.get("size"))
        self._close_out(meta)
        self._store.delete_blob(drop_id)
        self._log("revoked", drop=drop_id, by=requester, person=meta["person"], size=meta.get("size"))
        return {"outcome": "revoked", "drop": drop_id}

    def purge(self) -> int:
        """Delete the bytes of every drop that has expired unfetched, and the whole record (folder, link, index entry) of
        every drop `grace_seconds` after it was closed (or, never closed, after it expired). A folder whose metadata
        file is truly ABSENT and that is older than an hour (a crash mid-write) goes too. A folder whose metadata cannot
        be READ now is left alone and counted in `self.skipped_unreadable`: purge never deletes on a read that failed.
        Returns how many drops it acted on."""
        now, n, skipped = self._clock(), 0, 0
        try:
            folders = self._store.folders()
        except OSError:
            _log.warning("handover_drop purge could not list the store", exc_info=True)
            folders = []
            skipped += 1
        try:
            for drop_id, mtime in folders:
                try:                                              # one drop's failure never stops the sweep
                    acted, left = self._purge_one(drop_id, mtime, now)
                except OSError:
                    _log.warning("handover_drop purge left drop %s alone: a file operation failed", drop_id, exc_info=True)
                    acted, left = 0, 1
                n += acted
                skipped += left
        finally:
            self.skipped_unreadable = skipped                     # also when something unexpected escapes the loop
        return n

    def _purge_one(self, drop_id: str, mtime: float, now: float) -> tuple:
        """`(acted, skipped)` for one drop. May raise OSError (the caller counts it as skipped and goes on)."""
        state, meta = self._store.meta_state(drop_id)
        if state == "unreadable":
            _log.warning("handover_drop purge left drop %s alone: its metadata cannot be read now", drop_id)
            return 0, 1
        if state == "absent":
            if now - mtime <= ORPHAN_SECONDS:
                return 0, 0
            person = self._store.intent_person(drop_id)
            if person is None:                                   # no intent record: no person to lock (see the module note)
                return self._removed(drop_id, self._store.remove_orphan(drop_id))
            with self._store.lock(person):                       # a put in progress holds this lock for its whole write
                if self._store.meta_state(drop_id)[0] != "absent":
                    return 0, 0                                  # the put finished while we waited: it is a whole drop
                return self._removed(drop_id, self._store.remove_orphan(drop_id))
        expires = meta["expires_at_epoch"]
        cstate, _why, closed_at = self._store.closed_state(drop_id)
        if cstate == "unreadable":                               # a marker we cannot read is a claim in progress or a fault
            _log.warning("handover_drop purge left drop %s alone: its close marker cannot be read now", drop_id)
            return 0, 1
        if expires > now and cstate == "open":
            return 0, 0
        won = False
        if cstate == "open":
            try:
                won = self._store.close(drop_id, "expired", now) is None
            except OSError:
                # The marker cannot be written (disk full, permissions). The drop IS expired, so its bytes may go anyway:
                # a fetch refuses on time and reads the bytes before it claims. Once the grace has passed it all goes,
                # which needs no space: a full disk is exactly when the sweep must still free it.
                _log.warning("handover_drop purge could not close expired drop %s", drop_id, exc_info=True)
                if not self._store.delete_blob(drop_id):
                    return self._removed(drop_id, False)
                if now - expires >= self.grace_seconds:
                    return self._removed(drop_id, self._store.remove(drop_id, meta["person"], meta["token_digest"]))
                return 0, 1
            if won:
                self._store.delete_blob(drop_id)                # only the call that wins the marker deletes the bytes
                self._close_out(meta)
                self._log("expired", drop=drop_id, by=meta.get("by"), person=meta.get("person"), size=meta.get("size"))
                closed_at = now
            else:
                cstate, _why, closed_at = self._store.closed_state(drop_id)   # someone closed it between the two reads
                if cstate != "closed":
                    return 0, int(cstate == "unreadable")
        # A closed drop holds no bytes: a crash between the claim and the delete leaves them, and the claimant already
        # has them (it reads before it claims), so any drop read as closed has its blob unlinked here.
        blob_gone = self._store.delete_blob(drop_id)
        acted = 1 if won else 0
        base = min(expires, closed_at)                           # the grace runs from the close, or the expiry if earlier
        if now - base >= self.grace_seconds:
            gone = self._store.remove(drop_id, meta["person"], meta["token_digest"])
            return self._removed(drop_id, gone)
        if not blob_gone:                                        # the bytes are still on disk: say so, never "done"
            return self._removed(drop_id, False)
        return acted, 0

    @staticmethod
    def _removed(drop_id: str, gone: bool) -> tuple:
        """`(acted, skipped)` for a removal: only a folder or blob that is really gone is a success; otherwise it is
        logged and counted in `skipped_unreadable`, and its link and index entry were kept for the next purge."""
        if gone:
            return 1, 0
        _log.warning("handover_drop purge could not remove drop %s (its folder or bytes are still there)", drop_id)
        return 0, 1


def _person_key(people: Any, records: list, address: str, kind: str) -> Optional[str]:
    """One stable key for the person an address belongs to: their identity handle. A person's own address and every one of
    their machines give the same key. For a machine the key comes only from LIVE records (machine active, this address
    active on it), and the record's `owner` and its `person` must name the same person and every live record must agree;
    otherwise None (the caller refuses). A directory read that fails RAISES (the caller answers `unavailable`): a
    transient error never files a drop under a different key."""
    from content import directory_machine as dm  # noqa: PLC0415

    def key_of_root(root: Any) -> Optional[str]:
        if not isinstance(root, str):
            return None
        row = people.resolve(root)                              # may raise: never swallowed
        handle = row.get("handle") if isinstance(row, dict) else None
        return handle if isinstance(handle, str) and handle else None

    if kind == "person":
        return key_of_root(address)
    if kind != "machine":
        return None
    keys = set()
    for m in records:
        if not (isinstance(m, dict) and m.get("ytype") == dm.MACHINE_YTYPE and m.get("status") == "active"):
            continue
        if not any(dm.same_address(a, address) for a in dm.machine_addresses_of(m, active_only=True)):
            continue
        who = dm.owner_of(m)
        if who is None or who[0] == "department":
            return None
        by_owner = who[1] if who[0] == "handle" else key_of_root(who[1])
        by_person = key_of_root(m.get("person"))
        if not by_owner or by_owner != by_person:
            return None                                          # the record disagrees with itself
        keys.add(by_owner)
    return keys.pop() if len(keys) == 1 else None


def directory_identify(ctx: Any, deployment: dict) -> Callable[[str], tuple]:
    """`identify(address) -> (refusal, kind, person)` over the deployment's directory. The first two are what every
    signed lane uses (`seat_keys.identity_refusal`); `person` is `_person_key`."""
    from .tools.seat_keys import _open_directory, identity_refusal  # noqa: PLC0415

    def identify(address: str) -> tuple:
        people, records = _open_directory(ctx, deployment, address)
        why, kind = identity_refusal(people, records, address)
        return why, kind, _person_key(people, records, address, kind)
    return identify


__all__ = ["ACCEPT_REFUSALS", "FETCH_REFUSALS", "FileDropStore", "HandoverDrop", "directory_identify"]
