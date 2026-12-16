"""The drive's working state — what every request of one upload, and every writer of one book, must agree on.

Two kinds, one interface:

- `LocalState` — the drive as it has always been: the state lives in this process, a book's writers queue on
  the book's own lock. Right for ONE instance, and the default (`create_app` with no `shared=`), so a tenant
  drive behaves exactly as before.
- `SharedState(kv)` — the state lives in a small key-value store every instance reads (`GcsKV` live,
  `MemoryKV` in tests), so the drive can run as MANY instances (mnembyte.net):
    · a book's writers hold a LEASE: exclusive across instances, renewed while held, EXPIRING (a crashed
      instance never holds a book for longer than `lease_ttl`), and FENCED — `DriveBook.push` re-reads the
      lease before it lands anything, so a holder that lost it (paused past expiry) refuses to push;
    · an upload's reservation (its share of the link's ceiling, its chosen name) is ONE compare-and-set on the
      book's pending document, so two instances cannot both promise the last bytes of a link or the same name;
    · an upload's job (queued → sealing → done/failed) is a document any instance can answer a poll from; the
      instance sealing it BEATS it, and a job whose beat stops (its instance died) reads as failed and resumable,
      never stuck "ingesting".

Reads inside a lease see the book's live root (`DriveBook.root` reads the chain), so a read-modify-write under
the lease — the replay check, a link's counters, the download flush — is whole across instances.

No Datastore: the store is objects with generation preconditions (create-if-absent, replace-if-unchanged).
"""
from __future__ import annotations

import contextlib
import json
import logging
import secrets
import threading
import time
from typing import Any, Callable, Iterator, Optional, Protocol

log = logging.getLogger("mnembyte.state")

#: A job whose instance has not beaten it for this long is taken as dead (its instance stopped mid-seal).
STALE_BEAT_SECONDS = 180.0
#: How often an instance beats the jobs it owns, and renews the leases it holds.
BEAT_SECONDS = 30.0
#: Byte progress is written to the shared store at most this often (a phase change is written at once).
PROGRESS_EVERY = 5.0


class LeaseLost(RuntimeError):
    """This instance no longer holds the book's lease — nothing it staged may land."""


class LeaseBusy(RuntimeError):
    """Another instance held the book's lease for longer than this one was prepared to wait."""


class Conflict(Exception):
    """A precondition failed: the object exists (create), or changed since it was read (replace/delete)."""


# ---- the key-value store ---------------------------------------------------------------------------------

class KV(Protocol):
    def get(self, key: str) -> Optional[tuple]: ...                    # (value: dict, generation: int) | None
    def create(self, key: str, value: dict) -> int: ...                # Conflict if it exists
    def replace(self, key: str, value: dict, generation: int) -> int: ...   # Conflict if it changed or is gone
    def delete(self, key: str, generation: int) -> None: ...           # Conflict if it changed or is gone
    def keys(self, prefix: str) -> list: ...                          # names under `prefix`, the prefix cut off


class MemoryKV:
    """The store as an in-process dict — the contract `GcsKV` keeps, for tests (and two apps sharing one)."""

    def __init__(self):
        self._d: dict = {}
        self._gen = 0
        self._lock = threading.Lock()

    def get(self, key: str) -> Optional[tuple]:
        with self._lock:
            got = self._d.get(key)
            return None if got is None else (json.loads(got[0]), got[1])

    def create(self, key: str, value: dict) -> int:
        with self._lock:
            if key in self._d:
                raise Conflict(key)
            self._gen += 1
            self._d[key] = (json.dumps(value), self._gen)
            return self._gen

    def replace(self, key: str, value: dict, generation: int) -> int:
        with self._lock:
            got = self._d.get(key)
            if got is None or got[1] != generation:
                raise Conflict(key)
            self._gen += 1
            self._d[key] = (json.dumps(value), self._gen)
            return self._gen

    def delete(self, key: str, generation: int) -> None:
        with self._lock:
            got = self._d.get(key)
            if got is None or got[1] != generation:
                raise Conflict(key)
            del self._d[key]

    def keys(self, prefix: str) -> list:
        with self._lock:
            return sorted(k[len(prefix):] for k in self._d if k.startswith(prefix))


class GcsKV:
    """The store as objects in a bucket under `prefix`, every write conditioned on the object's generation
    (`if_generation_match=0` creates only if absent). The bucket's absence/precondition dialect is translated
    here, and only here: `NotFound` on a read is None, `PreconditionFailed` (and `NotFound` on a conditioned
    write) is `Conflict`."""

    def __init__(self, bucket: Any, *, prefix: str = "state/"):
        self.bucket = bucket
        self.prefix = prefix

    @classmethod
    def for_bucket(cls, name: str, *, prefix: str = "state/") -> "GcsKV":  # pragma: no cover — live wiring
        from google.cloud import storage
        return cls(storage.Client().bucket(name), prefix=prefix)

    def _errors(self):
        from google.api_core import exceptions as gx
        return gx.NotFound, gx.PreconditionFailed

    def get(self, key: str) -> Optional[tuple]:
        not_found, changed = self._errors()
        for _ in range(5):                                  # the object changed between stat and read: read again
            blob = self.bucket.get_blob(self.prefix + key)
            if blob is None:
                return None
            try:
                data = blob.download_as_bytes(if_generation_match=blob.generation)
            except not_found:
                return None
            except changed:
                continue
            return json.loads(data), int(blob.generation)
        raise Conflict(key)

    def _write(self, key: str, value: dict, generation: int) -> int:
        not_found, changed = self._errors()
        blob = self.bucket.blob(self.prefix + key)
        try:
            blob.upload_from_string(json.dumps(value), content_type="application/json",
                                    if_generation_match=generation)
        except (changed, not_found):
            raise Conflict(key)
        return int(blob.generation)

    def create(self, key: str, value: dict) -> int:
        return self._write(key, value, 0)

    def replace(self, key: str, value: dict, generation: int) -> int:
        if not generation:
            raise Conflict(key)                             # 0 would mean "create" to the bucket
        return self._write(key, value, generation)

    def delete(self, key: str, generation: int) -> None:
        not_found, changed = self._errors()
        try:
            self.bucket.blob(self.prefix + key).delete(if_generation_match=generation)
        except (changed, not_found):
            raise Conflict(key)

    def keys(self, prefix: str) -> list:
        start = self.prefix + prefix
        return sorted(b.name[len(start):] for b in self.bucket.list_blobs(prefix=start))


#: What a `_cas` change returns to leave the object exactly as it was read (no write at all).
KEEP = object()


def _cas(kv: KV, key: str, change: Callable[[Optional[dict]], Any], *, tries: int = 50) -> Optional[dict]:
    """Read `key`, apply `change(value)` (None = absent), write the result conditioned on what was read; a
    result of None deletes, `KEEP` writes nothing. Retried on a conflict. `change` may raise to abort."""
    for n in range(tries):
        got = kv.get(key)
        value, gen = (got if got is not None else (None, 0))
        new = change(None if value is None else dict(value))
        if new is KEEP:
            return value
        try:
            if new is None:
                if gen:
                    kv.delete(key, gen)
                return None
            if gen:
                kv.replace(key, new, gen)
            else:
                kv.create(key, new)
            return new
        except Conflict:
            time.sleep(min(0.01 * (2 ** min(n, 6)), 0.5))
    raise Conflict(f"{key}: still contended after {tries} tries")


# ---- the interface the app uses ----------------------------------------------------------------------------

class _Base:
    def __init__(self, *, clock: Callable[[], float] = time.time, reserve_seconds: float = 24 * 3600):
        self.clock = clock
        self.reserve_seconds = reserve_seconds

    @staticmethod
    def _book(book: Any) -> str:
        return f"{book.book_uuid}/{int(book.channel)}"

    def _live(self, pending: dict) -> dict:
        cutoff = self.clock() - self.reserve_seconds
        return {o: p for o, p in pending.items() if p.get("at", 0) >= cutoff}

    def _cancel_kept(self, job: Optional[dict]) -> Optional[dict]:
        """A cancelled job is kept only as long as a reservation would be."""
        if job and job.get("state") == "cancelled" and job.get("at", 0) < self.clock() - self.reserve_seconds:
            return None
        return job


class LocalState(_Base):
    """One instance: state in this process, a book's writers on the book's own lock."""

    shared = False

    def __init__(self, **kw):
        super().__init__(**kw)
        self._guard = threading.Lock()
        self._pending: dict = {}      # book → {obj → {jti, dest, size, at, sessions?}}
        self.jobs: dict = {}          # obj → job (tests read and write it directly, as `app.state.jobs`)

    @contextlib.contextmanager
    def lease(self, book: Any) -> Iterator[None]:
        with book.lock:
            yield

    def reserve(self, book: Any, obj: str, *, jti: str, size: int,
                choose: Callable[[set, int], str]) -> str:
        with self._guard:
            pending = self._live(self._pending.get(self._book(book), {}))
            reserved = sum(p["size"] for p in pending.values() if p["jti"] == jti)
            chosen = choose({p["dest"] for p in pending.values()}, reserved)
            pending[obj] = {"jti": jti, "dest": chosen, "size": size, "at": self.clock()}
            self._pending[self._book(book)] = pending
            return chosen

    def attach_sessions(self, book: Any, obj: str, sessions: list) -> None:
        with self._guard:
            entry = self._pending.get(self._book(book), {}).get(obj)
            if entry is not None:
                entry["sessions"] = [list(s) for s in sessions]

    def sessions_of(self, book: Any, obj: str) -> list:
        with self._guard:
            entry = self._live(self._pending.get(self._book(book), {})).get(obj) or {}
            return [tuple(s) for s in entry.get("sessions") or []]

    def release(self, book: Any, obj: str) -> None:
        with self._guard:
            self._pending.get(self._book(book), {}).pop(obj, None)

    # jobs
    def job(self, obj: str) -> Optional[dict]:
        with self._guard:
            got = self._cancel_kept(self.jobs.get(obj))
            if got is None:
                self.jobs.pop(obj, None)
            return None if got is None else dict(got)

    def claim(self, obj: str, job: dict, *, decide: Callable[[Optional[dict]], Optional[dict]]) -> Optional[dict]:
        """Atomically: `decide(current)` returns the current job to answer with (no claim), or raises; None
        claims the upload by writing `job`."""
        with self._guard:
            cutoff = self.clock() - self.reserve_seconds          # cancels are kept as long as a reservation
            for o in [o for o, j in self.jobs.items() if j.get("state") == "cancelled" and j.get("at", 0) < cutoff]:
                self.jobs.pop(o, None)
            current = self.jobs.get(obj)
            answer = decide(None if current is None else dict(current))
            if answer is not None:
                return answer
            self.jobs[obj] = dict(job)
            return None

    def put(self, obj: str, job: Optional[dict], *, unless: Optional[Callable[[Optional[dict]], bool]] = None,
            only_mine: bool = False) -> None:
        with self._guard:
            if unless is not None and unless(self.jobs.get(obj)):
                return
            if job is None:
                self.jobs.pop(obj, None)
            else:
                self.jobs[obj] = dict(job)

    def progress(self, obj: str, fields: dict, *, wait: bool) -> None:
        if not self._guard.acquire(blocking=wait):          # progress never waits: a busy guard skips one note
            return
        try:
            job = self.jobs.get(obj)
            if job and job.get("state") == "ingesting":
                job.update(fields)
        finally:
            self._guard.release()

    def own(self, obj: str) -> None:
        pass

    def disown(self, obj: str) -> None:
        pass

    def beat_tick(self) -> int:
        return 0


class _Held:
    def __init__(self, key: str, token: str, gen: int, until: float):
        self.key, self.token, self.gen, self.until = key, token, gen, until
        self.lost = False
        self.released = False
        self.lock = threading.Lock()      # a renew (the beat thread) and the release never interleave


class SharedState(_Base):
    """Many instances: state in `kv`, a book's writers on an expiring, fenced lease."""

    shared = True

    def __init__(self, kv: KV, *, holder: Optional[str] = None, lease_ttl: float = 120.0,
                 lease_wait: float = 3600.0, beat_every: Optional[float] = BEAT_SECONDS,
                 stale_after: float = STALE_BEAT_SECONDS, **kw):
        super().__init__(**kw)
        self.kv = kv
        self.holder = holder or secrets.token_hex(8)
        self.lease_ttl, self.lease_wait, self.stale_after = lease_ttl, lease_wait, stale_after
        self._lock = threading.Lock()
        self._held: dict = {}            # lease key → _Held (this instance)
        self._local = threading.local()  # which leases THIS thread holds (re-entry)
        self._owned: dict = {}           # obj → latest job this instance is sealing
        self._written: dict = {}         # obj → when its progress was last written
        self.jobs = _JobsView(self)
        if beat_every:
            def loop() -> None:  # pragma: no cover — a daemon thread; `beat_tick` is tested
                while True:
                    time.sleep(beat_every)
                    try:
                        self.beat_tick()
                    except Exception:  # noqa: BLE001 — a missed beat is retried on the next one
                        log.warning("mnembyte: a beat failed", exc_info=True)
            threading.Thread(target=loop, daemon=True, name="mnembyte-beat").start()

    # ---- the lease ----------------------------------------------------------------------------------

    @contextlib.contextmanager
    def lease(self, book: Any) -> Iterator[None]:
        key = "lease/" + self._book(book)
        mine = getattr(self._local, "held", None)
        if mine is None:
            mine = self._local.held = set()
        if key in mine:                                        # re-entry on this thread: already held
            yield
            return
        with book.lock:                                        # this instance's writers queue here first
            held = self._acquire(key)
            mine.add(key)
            before = getattr(book, "before_push", None)
            book.before_push = lambda: self.check(key)
            try:
                yield
            finally:
                book.before_push = before
                mine.discard(key)
                self._release(held)

    def _acquire(self, key: str) -> _Held:
        deadline = time.monotonic() + self.lease_wait
        n = 0
        while True:
            now = self.clock()
            token = secrets.token_hex(8)
            value = {"holder": self.holder, "token": token, "until": now + self.lease_ttl}
            got = self.kv.get(key)
            try:
                if got is None:
                    gen = self.kv.create(key, value)
                elif got[0].get("until", 0) < now:                 # expired: its holder stopped; take it over
                    gen = self.kv.replace(key, value, got[1])
                else:
                    gen = None
            except Conflict:
                gen = None
            if gen is not None:
                held = _Held(key, token, gen, value["until"])
                with self._lock:
                    self._held[key] = held
                return held
            if time.monotonic() > deadline:
                raise LeaseBusy(key)
            time.sleep(min(0.05 * (2 ** min(n, 5)), 1.0))
            n += 1

    def _renew(self, held: _Held) -> None:
        with held.lock:
            if held.lost or held.released:
                return
            until = self.clock() + self.lease_ttl
            try:
                held.gen = self.kv.replace(held.key, {"holder": self.holder, "token": held.token, "until": until},
                                           held.gen)
                held.until = until
            except Conflict:
                held.lost = True                               # someone took it over: we waited past expiry
                log.warning("mnembyte: lost the lease %s", held.key)

    def check(self, key: str) -> None:
        """The FENCE, run by `DriveBook.push` before anything lands: the lease is still this instance's, under
        the token it was taken with, and not expired."""
        with self._lock:
            held = self._held.get(key)
        if held is None or held.lost:
            raise LeaseLost(key)
        got = self.kv.get(key)
        if (got is None or got[0].get("token") != held.token or got[0].get("holder") != self.holder
                or got[0].get("until", 0) < self.clock()):
            held.lost = True
            raise LeaseLost(key)

    def _release(self, held: _Held) -> None:
        with self._lock:
            self._held.pop(held.key, None)
        with held.lock:                                          # after any renew in flight: the gen is current
            held.released = True
            if held.lost:
                return
            try:
                self.kv.delete(held.key, held.gen)
            except Conflict:                                    # taken over already; nothing of ours to drop
                pass

    # ---- reservations ---------------------------------------------------------------------------------

    def reserve(self, book: Any, obj: str, *, jti: str, size: int,
                choose: Callable[[set, int], str]) -> str:
        chosen: list = []

        def change(doc: Optional[dict]) -> dict:
            pending = self._live((doc or {}).get("pending") or {})
            reserved = sum(p["size"] for p in pending.values() if p["jti"] == jti)
            chosen[:] = [choose({p["dest"] for p in pending.values()}, reserved)]
            pending[obj] = {"jti": jti, "dest": chosen[0], "size": size, "at": self.clock()}
            return {"pending": pending}
        _cas(self.kv, "pending/" + self._book(book), change)
        return chosen[0]

    def attach_sessions(self, book: Any, obj: str, sessions: list) -> None:
        def change(doc: Optional[dict]) -> Optional[dict]:
            pending = (doc or {}).get("pending") or {}
            if obj not in pending:
                return KEEP
            pending[obj]["sessions"] = [list(s) for s in sessions]
            return {"pending": pending}
        _cas(self.kv, "pending/" + self._book(book), change)

    def sessions_of(self, book: Any, obj: str) -> list:
        got = self.kv.get("pending/" + self._book(book))
        entry = self._live(((got or ({}, 0))[0]).get("pending") or {}).get(obj) or {}
        return [tuple(s) for s in entry.get("sessions") or []]

    def release(self, book: Any, obj: str) -> None:
        def change(doc: Optional[dict]) -> Optional[dict]:
            if doc is None:
                return KEEP
            pending = self._live(doc.get("pending") or {})
            pending.pop(obj, None)
            return {"pending": pending} if pending else None
        _cas(self.kv, "pending/" + self._book(book), change)

    # ---- jobs ------------------------------------------------------------------------------------------

    def _alive(self, job: Optional[dict]) -> Optional[dict]:
        """A job as a poll should see it: a cancel past its keep is gone; an `ingesting` job whose instance
        stopped beating it is failed and resumable (the draft is still in the bucket)."""
        job = self._cancel_kept(job)
        if job and job.get("state") == "ingesting" and job.get("beat", 0) < self.clock() - self.stale_after:
            return {"state": "failed", "path": job.get("path"), "resumable": True,
                    "detail": "the drive stopped while saving it — it still holds the file: press Resume saving"}
        return job

    def job(self, obj: str) -> Optional[dict]:
        with self._lock:
            mine = self._owned.get(obj)
        if mine is not None:
            return dict(mine)
        got = self.kv.get("jobs/" + obj)
        job = self._alive(None if got is None else got[0])
        return None if job is None else dict(job)

    def claim(self, obj: str, job: dict, *, decide: Callable[[Optional[dict]], Optional[dict]]) -> Optional[dict]:
        answer: list = []

        def change(doc: Optional[dict]) -> Optional[dict]:
            got = decide(self._alive(doc))
            answer[:] = [got]
            if got is not None:
                return KEEP
            return {**job, "beat": self.clock(), "owner": self.holder}
        _cas(self.kv, "jobs/" + obj, change)
        return answer[0]

    def put(self, obj: str, job: Optional[dict], *, unless: Optional[Callable[[Optional[dict]], bool]] = None,
            only_mine: bool = False) -> None:
        """`only_mine`: write only if the job is still this instance's (or has no owner). A seal's outcome is
        written that way: an instance that stalled past its beat — and whose job another instance has since
        resumed and finished — must not write its stale "failed" over the other's "done"."""
        def change(doc: Optional[dict]) -> Optional[dict]:
            if only_mine and doc and doc.get("owner") not in (None, self.holder):
                return KEEP
            if unless is not None and unless(self._alive(doc)):
                return KEEP
            if job is None:
                return None if doc is not None else KEEP
            return {**job, "beat": self.clock(), "owner": self.holder}
        _cas(self.kv, "jobs/" + obj, change)
        with self._lock:
            if obj in self._owned and (job is None or job.get("state") != "ingesting"):
                self._owned.pop(obj, None)
                self._written.pop(obj, None)

    def progress(self, obj: str, fields: dict, *, wait: bool) -> None:
        with self._lock:
            job = self._owned.get(obj)
            if job is None or job.get("state") != "ingesting":
                return
            job.update(fields)
            due = wait or (self.clock() - self._written.get(obj, 0) >= PROGRESS_EVERY)
            if due:
                self._written[obj] = self.clock()
            snapshot = dict(job)
        if due:
            self._write_owned(obj, snapshot)

    def _write_owned(self, obj: str, snapshot: dict) -> None:
        def change(doc: Optional[dict]) -> Optional[dict]:
            if not doc or doc.get("owner") != self.holder or doc.get("state") != "ingesting":
                return KEEP                                      # not ours any more: never overwrite
            return {**snapshot, "beat": self.clock(), "owner": self.holder}
        try:
            _cas(self.kv, "jobs/" + obj, change, tries=5)
        except Conflict:
            pass                                                 # progress only; the next note carries it

    def own(self, obj: str) -> None:
        """This instance is sealing `obj`: it answers polls for it from memory and beats it."""
        got = self.kv.get("jobs/" + obj)
        with self._lock:
            self._owned[obj] = dict(got[0]) if got else {"state": "ingesting"}

    def disown(self, obj: str) -> None:
        with self._lock:
            self._owned.pop(obj, None)
            self._written.pop(obj, None)

    def beat_tick(self) -> int:
        """Beat every job this instance owns and renew every lease it holds. Returns how many jobs it beat."""
        with self._lock:
            owned = {o: dict(j) for o, j in self._owned.items()}
            held = list(self._held.values())
        for h in held:
            self._renew(h)
        for obj, snapshot in owned.items():
            self._write_owned(obj, snapshot)
        return len(owned)


class _JobsView:
    """`app.state.jobs` over the shared store: read a job by its upload, set one, list none (a shared store is
    not enumerated)."""

    def __init__(self, state: SharedState):
        self._s = state

    def get(self, obj: str, default=None):
        got = self._s.job(obj)
        return default if got is None else got

    def __getitem__(self, obj: str) -> dict:
        got = self._s.job(obj)
        if got is None:
            raise KeyError(obj)
        return got

    def __setitem__(self, obj: str, job: dict) -> None:
        self._s.put(obj, job)

    def __contains__(self, obj: str) -> bool:
        return self._s.job(obj) is not None
