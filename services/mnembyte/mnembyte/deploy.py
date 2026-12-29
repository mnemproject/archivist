"""Cold-start wiring — the drive over a live deployment, one shallow worktree per book it serves.

The drive is ONE seat (`mnembyte--<addr8>` on the tenant's chain): an actant on every book it serves, so it
can file the link records and the uploads, holding those books' keys in its keyring. Nothing secret is in
the image; all of it arrives from Secret Manager at boot. Uvicorn serves `--factory mnembyte.deploy:live_app`.

Env:
  MNEM_RPC                      the chain RPC url (or MNEM_RELAY_URL + MNEM_RELAY_TOKEN for the keyless relay)
  MNEM_OPERATOR_MNEMONIC        the drive seat's key — the signer of every commit the drive makes
  MNEM_CLOUD_STORE_REF          gs://<content bucket> (tier 1) or the media gateway https URL (tier 2)
  MNEM_INDEX_URL                the index, when the store ref is the gateway
  MNEM_KEYRING_PATH             the keyring holding the served books' content keys
  MNEMBYTE_BOOKS                JSON [{"uuid": "...", "channel": N}, ...] — books this drive always serves
                                (their keys in MNEM_KEYRING_PATH). May be [] when MNEMBYTE_SERVE_GRANTED=1.
                                A row may add "no_read_links": true (a team book): a writer's SIGNED ask
                                (`/signed/links`) is never given a read link into it
  MNEMBYTE_LINK_SECRET          ≥32 bytes, url-safe base64 or raw — signs links and upload tickets
  MNEMBYTE_API_TOKEN            ≥32 characters — the bearer `POST /links` requires (the concierge holds it)
  MNEMBYTE_DRAFT_BUCKET         the draft bucket (7-day lifecycle delete; CORS for the public host)
  MNEMBYTE_PUBLIC_BASE          https://mnembyte.<tenant apex>
  MNEMBYTE_WORK_DIR             where the shallow worktrees cache (default /tmp/mnembyte)
  MNEMBYTE_SERVE_GRANTED        "1": ALSO serve every book the drive's seat is a writer on (read from the chain),
                                collecting each one's key from the seat's principal book on first use —
                                connecting a book to the drive is then ONE governed act (seat the drive as a
                                writer and deliver its key), with no redeploy. Needs:
  MNEMBYTE_SEAT_ENC_KEY         JSON {"enc_private_hex", "enc_public_hex"} — the seat's X25519 pair, which
                                unwraps the grants delivered to it (from its join-keys.json; a secret)
  MNEMBYTE_SEAT_PQ_WORDS_MOUNT  path of a file holding the seat's 24 PQ words, for a seat born post-quantum native
                                (its grants are v2 only). Unset: the account-seed key, as before. Set: the key comes
                                from the words and ONLY if they give the seat's recorded enc key, else the drive
                                refuses to start (mnembyte/seat_keys.py)
  MNEM_INDEX_URL                the index whose public listing + /authorize-request the collect walks
  MNEMBYTE_MEDIA_URL            the media gateway (default: the index URL with index. → media.)
  MNEM_RPC                      REQUIRED with the switch: who writes a channel is read from a node (not the relay)
  MNEMBYTE_NO_READ_LINKS        JSON [{"uuid", "channel"}] — team books: no signed read links, not made static
  MNEMBYTE_NEVER_SERVE          JSON [{"uuid", "channel"}] — REQUIRED with the switch (may be [] only by saying
                                so): books the seat WRITES that are not the drive's to serve. The tenant's
                                REQUEST BOOK belongs here — the seat writes it to file its own asks, and so does
                                every operator. The seat's own principal book is never served, listed or not.
  MNEMBYTE_SITES_APEX           the apex draft sites are served under (`<label>.sites.<apex>`); unset → no site links
  MNEMBYTE_ATTEST_MANIFEST_ONLY "1": an upload's commit puts only its manifest's address on chain, not every
                                chunk's (docs/flat-commit-fee-plan.md phase 5): the fee no longer grows with the
                                file. Turn on only where every copier of the served books expands declared files
                                (phases 3-4). Off by default.
  MNEMBYTE_ALSO_SERVED_AT       other https origins the drive answers at (an old name kept for links already
                                sent), comma-separated; a page there gets upload sessions for its own origin
  MNEMBYTE_STATE_BUCKET         a bucket for the drive's SHARED working state (`state.SharedState` over `GcsKV`,
                                objects under `state/`): reservations, jobs, each book's write lease. Set, the
                                drive may run as MANY instances; unset, the state lives in the one process.
                                Not with MNEMBYTE_SITES_APEX (a site name is claimed in one process only).
  MNEMBYTE_SEAT_BUCKET          a bucket of SEALED seats (`seats.SealedSeats`, objects under `seats/`): a seat per
                                space (mnembyte.net). Set, the drive has no seat of its own (no
                                MNEM_OPERATOR_MNEMONIC / MNEMBYTE_SEAT_ENC_KEY): each book is served by the one of
                                its seats that writes it, by grant only (MNEMBYTE_BOOKS empty; MNEM_RPC and
                                MNEMBYTE_NEVER_SERVE required, as for MNEMBYTE_SERVE_GRANTED=1).
  MNEMBYTE_SEAT_KMS_KEY         the Cloud KMS CryptoKey the seats are sealed with (required with the bucket); the
                                drive's service account needs encrypt/decrypt on it, nothing more
  MNEMBYTE_FRONT_*              mnembyte.net's front door (front.py, `front_door_from_env`): SIGNIN off|mnem.com;
                                with mnem.com, all of ISSUER, CLIENT_ID, CLIENT_KEY, CLIENT_KID, SESSION_SECRET;
                                always WAITLIST_BUCKET + MAIL_SA (Gmail) or BREVO_API_KEY (the site's own waiting list, mail from
                                MAIL_FROM, default hello@example.org) + TURNSTILE_SITE_KEY + TURNSTILE_SECRET; REELS_BASE optional: the old reels addresses 308 there
  MNEMBYTE_SPACES_REGISTRY      spaces (spaces.py, decision 11 — one seat writes every space): the registry book,
  MNEMBYTE_SPACES_REQUESTS        <uuid>:<channel>, and the custodian's request book; BOTH on MNEMBYTE_NEVER_SERVE
  MNEMBYTE_SPACES_PROJECT         the project every space's book belongs to (the seat a book-creating member)
  MNEMBYTE_SPACES_SEAT            the drive's one seat (MNEM_OPERATOR_MNEMONIC's address); needs SERVE_GRANTED=1
  MNEMBYTE_SPACES_ID_SECRET       hex, 32+ bytes, keys every space id. GENERATED ONCE, NEVER ROTATED: a new one
                                makes every space look new and asking again makes a second book. (Rotate
                                MNEMBYTE_LINK_SECRET freely — spaces do not depend on it.)
  MNEMBYTE_SPACES_NAMESPACE     the namespace path every space's book is placed in (`/mnembyte`; NS7, Q-A9),
                                filed as create_book's params.namespace. Unset, spaces file with no namespace,
                                no standing rule makes one (each waits for the custodian by hand), and the drive
                                logs a warning at boot; NS1b makes it REQUIRED. The custodian's autoapprover must
                                also know this drive's seat (its MNEM_DRIVE_SEAT). The standing rule approves a space
                                only when this is the MNEMBYTE_SPACES_PROJECT project's OWN namespace (D13); any
                                other and every space waits for the custodian by hand.
  MNEMBYTE_SCAN_URL             the tenant's threat scanner (services/mnemscan, ingress internal; the drive's
                                service account its only invoker). Set → every upload-link draft is scanned
                                before it is sealed, and held if it is suspicious or infected (safety.py).
                                Unset → uploads are sealed unscanned, as before.

Run it with CPU always allocated: an upload is archived in a background thread after its request returns (a
200 GB file takes about two hours at ~30 MB/s; a seal records its progress beside the draft every 2 GiB, so a
restart costs at most that much sealing). Without MNEMBYTE_STATE_BUCKET, also with max-instances=1: the in-flight
bookkeeping (reservations, job states) lives in the one process, and a restart loses only that — a holder whose
upload was mid-archive re-asks `complete`, the draft is still in the bucket, and the seal resumes. With it, an instance that stops mid-seal
stops beating its job, which then reads as failed and resumable on every instance. Download counts are always
this instance's until flushed (every few minutes, and on shutdown, under the book's lease).
"""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import threading
import time
from typing import Any, Callable, Optional

from .app import create_app, thread_runner
from .book import BookNotReady, DriveBook
from .seat_keys import SeatKeyRefused, seat_enc_private

log = logging.getLogger("mnembyte")


_BOOK_ROW_KEYS = frozenset({"uuid", "channel", "no_read_links"})


def parse_books(raw: str) -> dict:
    """`MNEMBYTE_BOOKS` → `{(uuid, channel): True}`; refuses anything that is not a list of book coords."""
    return _parse_books(raw, allow_empty=False)


def _parse_books(raw: str, *, allow_empty: bool) -> dict:
    rows = json.loads(raw or "[]")
    if not isinstance(rows, list) or (not rows and not allow_empty):
        raise ValueError("MNEMBYTE_BOOKS is a non-empty JSON list of {uuid, channel}")
    out = {}
    for r in rows:
        extra = sorted(set(r) - _BOOK_ROW_KEYS) if isinstance(r, dict) else ["<not an object>"]
        if extra:
            # a misspelt mark (`no_read_link`) must not read as "no mark": refuse the row
            raise ValueError(f"unknown key(s) {extra} in MNEMBYTE_BOOKS row {r!r}")
        uuid, channel = str(r["uuid"]), int(r["channel"])
        if not uuid or channel <= 0:
            raise ValueError(f"bad book coords {r!r}")
        out[(uuid, channel)] = True
    return out


def parse_never_serve(raw: Optional[str]) -> frozenset:
    """`MNEMBYTE_NEVER_SERVE`: the books a drive serving by grant must not serve though its seat writes them.
    UNSET is refused — with the switch on, the operator must say which books those are (at least the request
    book), or say `[]` deliberately."""
    if raw is None or not raw.strip():
        raise ValueError("MNEMBYTE_SERVE_GRANTED=1 needs MNEMBYTE_NEVER_SERVE: the books the seat writes that are "
                         "not the drive's to serve — at least the tenant's request book (JSON [{uuid, channel}], "
                         "or [] to say there are none)")
    return parse_no_read_list(raw)


def parse_no_read_list(raw: str) -> frozenset:
    """`MNEMBYTE_NO_READ_LINKS` — JSON `[{"uuid", "channel"}]`: books (team books) a writer's SIGNED ask is
    never given a read link into, WITHOUT making them static. A book connected by grant is marked here."""
    rows = json.loads(raw or "[]")
    if not isinstance(rows, list):
        raise ValueError("MNEMBYTE_NO_READ_LINKS is a JSON list of {uuid, channel}")
    out = set()
    for r in rows:
        if not isinstance(r, dict) or set(r) != {"uuid", "channel"}:
            raise ValueError(f"MNEMBYTE_NO_READ_LINKS rows are exactly {{uuid, channel}}, not {r!r}")
        out.add((str(r["uuid"]), int(r["channel"])))
    return frozenset(out)


def parse_no_read_links(raw: str) -> frozenset:
    """The `(uuid, channel)` of each `MNEMBYTE_BOOKS` row marked `"no_read_links": true` — it must be exactly
    `true`: a mark that is anything else is a mistake to refuse, not a default to guess."""
    out = set()
    for r in json.loads(raw or "[]"):
        mark = r.get("no_read_links", False) if isinstance(r, dict) else False
        if not isinstance(mark, bool):
            raise ValueError(f"no_read_links is true or false, in {r!r}")
        if mark:
            out.add((str(r["uuid"]), int(r["channel"])))
    return frozenset(out)


def chain_actant(opener) -> Any:
    """`is_actant(address, book_uuid, channel)` over the chain each served book's worktree already reads: is
    the address in the channel's write ACL? The opener refuses any `(uuid, channel)` that is not a served book,
    so the pair is the operator's own. It RAISES when the chain cannot be read (the app treats that as unknown,
    never as a yes)."""
    def is_actant(address: str, book_uuid: str, channel: int) -> bool:
        try:
            book = opener(str(book_uuid), int(channel))
        except KeyError:
            return False                          # not a book this drive serves: nobody writes it HERE
        chain = book.kl.origin_stack.mnembook
        return str(address) in set(chain.channel_actants(int(channel)))
    return is_actant


SERVED, NOT_SEATED, UNKNOWN = "served", "not_seated", "unknown"


class WrongKey(Exception):
    """A collected key that does not decrypt its book (raised by `open_one`'s check, live)."""


def chain_actant_on(chain: Callable[[], Any]) -> Any:
    """`is_actant(address, book_uuid, channel)` read straight from the chain (no book opened): the book is
    bound to that channel and the address is in its write ACL. RAISES when the chain cannot be read."""
    def is_actant(address: str, book_uuid: str, channel: int) -> bool:
        c = chain()
        bound = c.channel_for_book(str(book_uuid))
        if bound is None or int(bound) != int(channel):
            return False
        return str(address) in set(c.channel_actants(int(channel)))
    return is_actant


class GrantedBooks:
    """Which books the drive serves, and the key of each one it was granted.

    A STATIC book (`MNEMBYTE_BOOKS`) is always served, its key from the operator's own ring (read by
    `build_stacks` exactly as before) — today's drive. With `collect` set (`MNEMBYTE_SERVE_GRANTED=1`), a book
    is ALSO served when the chain says it is bound to that channel AND the drive's own seat is an actant (a
    writer) there; its key is collected from the seat's principal book on first use and held in memory only.
    So the governed act that seats the drive (and delivers its key) is the whole of connecting a book.

    TIMING. A served verdict is re-read every `recheck_seconds`; a refusal every `miss_seconds`. A chain that
    cannot be read keeps a served book for at most `stale_after` since its last good read (a blip must not
    take a link down; a long outage must not keep a removed seat serving), and refuses a new one — and an
    unreadable answer is remembered for `error_seconds` so a flood re-asks nothing. A key that could not be
    collected (not delivered yet, or the index down) is remembered for `failure_seconds`: whoever asks, a book
    costs at most one walk in that window, and only one walk runs per book at a time."""

    MAX_MISSES = 10_000

    def __init__(self, *, static: dict, seat_address: str, chain: Optional[Callable[[], Any]] = None,
                 collect: Optional[Callable[[str], bytes]] = None, clock: Callable[[], float] = time.monotonic,
                 recheck_seconds: float = 300.0, miss_seconds: float = 60.0, stale_after: Optional[float] = None,
                 failure_seconds: float = 60.0, error_seconds: float = 10.0, enumerate_seconds: float = 300.0,
                 never: Any = ()):
        if collect is not None and chain is None:
            raise ValueError("serving granted books needs the chain")
        self.static = {(str(u), int(c)) for u, c in static}
        # WRITING A BOOK IS NOT CONNECTING IT. The seat writes the tenant's request book (to file its own asks —
        # so does every operator) and its own principal book; neither is the drive's to serve. `never` names the
        # books the operator excludes; the principal channel is excluded whatever the list says.
        self.never = {(str(u), int(c)) for u, c in never}
        self._principal: tuple = (None, None)        # (principal channel or None, read at)
        self.seat, self.chain, self.collect = seat_address, chain, collect
        self.clock, self.recheck, self.miss = clock, float(recheck_seconds), float(miss_seconds)
        self.stale_after = float(stale_after if stale_after is not None else 3 * recheck_seconds)
        self.failure_seconds, self.error_seconds = float(failure_seconds), float(error_seconds)
        self.enumerate_seconds = float(enumerate_seconds)
        self._verdicts: dict = {}            # (uuid, channel) → (verdict, at)
        self._good: dict = {}                # (uuid, channel) → when the chain last SAID served
        self._errors: dict = {}              # (uuid, channel) → when the chain last could not be read for it
        self._keys: dict = {}                # (uuid, channel) → collected key (memory only)
        self._failed: dict = {}              # (uuid, channel) → (BookNotReady, at)
        self._flights: dict = {}             # (uuid, channel) → the lock one collect runs under
        self._refreshing: dict = {}          # (uuid, channel) → the lock one chain re-read runs under
        self._bound: dict = {}               # uuid → (bound channel or None, at) — the binding is the uuid's
        self._pending: set = set()           # (uuid, channel) seated, key not delivered (until a collect works)
        self._down_until = 0.0               # the chain failed: no key asks it again before this
        self._enumerated: tuple = (frozenset(), None)
        self._lock = threading.Lock()

    @property
    def grants(self) -> bool:
        return self.collect is not None

    def is_static(self, uuid: str, channel: int) -> bool:
        return (str(uuid), int(channel)) in self.static

    def _bound_channel(self, uuid: str) -> Optional[int]:
        """The channel `uuid` is bound to on chain — remembered by uuid ALONE (the binding belongs to the
        book), so asking about one uuid under many channels costs one read."""
        now = self.clock()
        with self._lock:
            had = self._bound.get(uuid)
        if had is not None and now - had[1] < (self.recheck if had[0] is not None else self.miss):
            return had[0]
        got = self.chain().channel_for_book(uuid)
        got = int(got) if got not in (None, 0) else None
        with self._lock:
            if uuid not in self._bound:
                self._trim(self._bound)
            self._bound[uuid] = (got, self.clock())
        return got

    def _principal_channel(self) -> Optional[int]:
        """The seat's own principal channel — read once, re-read hourly (it does not move)."""
        got, at = self._principal
        if at is not None and self.clock() - at < 3600:
            return got
        pc = self.chain().principal_channel_of(str(self.seat))
        got = int(pc) if pc not in (None, 0) else None
        self._principal = (got, self.clock())
        return got

    def excluded(self, uuid: str, channel: int) -> bool:
        """A book the seat may write and the drive never serves by grant (listed, or the seat's principal)."""
        if (str(uuid), int(channel)) in self.never:
            return True
        return self._principal_channel() == int(channel)

    def _ask_chain(self, uuid: str, channel: int) -> str:
        """`SERVED`, `NOT_SEATED` (the book is bound to that channel and the seat is not a writer there — the
        custodian's grant would connect it) or `UNKNOWN` (no such book on that channel, or one the drive never
        serves by grant)."""
        if self.excluded(uuid, channel):
            return UNKNOWN
        bound = self._bound_channel(uuid)
        if bound is None or int(bound) != int(channel):
            return UNKNOWN
        return SERVED if str(self.seat) in set(self.chain().channel_actants(int(channel))) else NOT_SEATED

    def actant(self, address: str, uuid: str, channel: int) -> bool:
        """The signed lane's write check. A STATIC book is checked on membership alone, as before the switch
        (it may be unbound, or listed under an alias uuid); a granted book must also be bound to the channel.
        RAISES when the chain cannot be read — and fast, while the chain is known to be down."""
        if self.clock() < self._down_until:
            raise BookNotReady("the chain could not be read — try again", status=503, code="chain_unreadable")
        if not self.is_static(uuid, channel):
            if self.excluded(uuid, channel):
                return False                      # not the drive's to serve: nobody writes it HERE
            bound = self._bound_channel(str(uuid))
            if bound is None or int(bound) != int(channel):
                return False
        return str(address) in set(self.chain().channel_actants(int(channel)))

    def _trim(self, table: dict) -> None:
        if len(table) >= self.MAX_MISSES:
            table.clear()

    def _stale_ok(self, key: tuple, had: Optional[tuple], now: float) -> bool:
        """May a book the chain last said SERVED still be served without a fresh answer?"""
        with self._lock:
            good = self._good.get(key)
        return had is not None and had[0] == SERVED and good is not None and now - good < self.stale_after

    def verdict(self, uuid: str, channel: int) -> str:
        key = (str(uuid), int(channel))
        if key in self.static:
            return SERVED
        if not self.grants:
            return UNKNOWN
        now = self.clock()
        with self._lock:
            had = self._verdicts.get(key)
            erred = self._errors.get(key)
            refresh = self._refreshing.setdefault(key, threading.Lock()) if had is not None else None
        if had is not None and now - had[1] < (self.recheck if had[0] == SERVED else self.miss):
            return had[0]
        # THE CHAIN IS DOWN (for any book, recently): answer from memory, ask nothing
        if now < self._down_until or (erred is not None and now - erred < self.error_seconds):
            if self._stale_ok(key, had, now):
                return SERVED
            raise BookNotReady("the chain could not be read — try again", status=503, code="chain_unreadable")
        # ONE re-read per book at a time; whoever finds it running is answered from memory if it can be
        if refresh is not None and not refresh.acquire(blocking=False):
            if self._stale_ok(key, had, now):
                return SERVED
            refresh.acquire()
        try:
            with self._lock:
                fresh = self._verdicts.get(key)
            if fresh is not None and fresh is not had and self.clock() - fresh[1] < self.recheck:
                return fresh[0]                   # another caller just refreshed it
            try:
                got = self._ask_chain(*key)
            except Exception:  # noqa: BLE001 — an unread chain is never a NEW yes, and not a long-lived old one
                after = self.clock()              # stamped AFTER the call: a slow failure is still remembered
                with self._lock:
                    opened = after >= self._down_until
                    self._down_until = after + self.error_seconds
                    if key not in self._errors:
                        self._trim(self._errors)
                    self._errors[key] = after
                if opened:                        # one line per outage, not one per request
                    log.warning("mnembyte: the chain could not be read (book %s ch%s)", *key, exc_info=True)
                if self._stale_ok(key, had, after):
                    return SERVED
                raise BookNotReady("the chain could not be read — try again", status=503, code="chain_unreadable")
            after = self.clock()
            with self._lock:
                self._errors.pop(key, None)
                if got != SERVED and key not in self._verdicts and len(self._verdicts) >= self.MAX_MISSES:
                    self._verdicts = {k: v for k, v in self._verdicts.items() if v[0] == SERVED}
                self._verdicts[key] = (got, after)
                if got == SERVED:
                    self._good[key] = after
                    self._refreshing.setdefault(key, threading.Lock())
                else:
                    self._good.pop(key, None)
                    self._keys.pop(key, None)
                    self._failed.pop(key, None)
                    self._pending.discard(key)
                    if got == UNKNOWN:
                        self._refreshing.pop(key, None)
            return got
        finally:
            if refresh is not None and refresh.locked():
                try:
                    refresh.release()
                except RuntimeError:
                    pass

    def served(self, uuid: str, channel: int) -> bool:
        return self.verdict(uuid, channel) == SERVED

    def key(self, uuid: str, channel: int) -> bytes:
        """The collected key of a GRANTED book — one walk at a time per book, a failure remembered."""
        key = (str(uuid), int(channel))
        if not self.grants:
            raise KeyError(key)
        with self._lock:
            if key in self._keys:
                return self._keys[key]
            flight = self._flights.setdefault(key, threading.Lock())
        with flight:
            with self._lock:
                if key in self._keys:
                    return self._keys[key]
                failed = self._failed.get(key)
            if failed is not None and self.clock() - failed[1] < self.failure_seconds:
                raise failed[0]
            from content.key_collect import CollectFailed, KeyNotDelivered
            try:
                k = self.collect(key[0])
            except KeyNotDelivered:
                err = BookNotReady(f"the drive's seat {self.seat} is a writer on this book, but the book's key "
                                   f"has not been delivered to it yet — the custodian's grant delivers it; try "
                                   f"again shortly", status=409, code="drive_key_pending")
            except CollectFailed:
                err = BookNotReady("the drive could not collect this book's key just now — try again shortly",
                                   status=503, code="drive_key_unreadable")
            except Exception:  # noqa: BLE001 — a network fault mid-walk is "later", never a 500
                log.warning("mnembyte: key collect for %s failed", key[0], exc_info=True)
                err = BookNotReady("the drive could not collect this book's key just now — try again shortly",
                                   status=503, code="drive_key_unreadable")
            else:
                with self._lock:
                    self._keys[key] = k
                    self._failed.pop(key, None)
                    self._pending.discard(key)
                return k
            with self._lock:                      # stamped AFTER the walk: a slow walk is still remembered
                if key not in self._failed:
                    self._trim(self._failed)
                self._failed[key] = (err, self.clock())
                if err.code == "drive_key_pending":
                    self._pending.add(key)
            raise err

    def status(self, uuid: str, channel: int) -> str:
        """What a reader of the book is told about the drive — from the chain and what the drive already
        holds, NEVER by collecting a key (asking must not start a walk):
          `on`           the drive serves it (a static book, or a granted one whose key it holds or has not
                         needed yet);
          `key_pending`  the drive's seat writes it, and the key has not been delivered;
          `off`          the book is on chain and the drive's seat does not write it — connect_drive would;
          `unknown`      not a book this drive can see on that channel;
          `unreadable`   the chain could not be read just now."""
        try:
            got = self.verdict(uuid, channel)
        except BookNotReady:
            return "unreadable"
        if got == NOT_SEATED:
            return "off"
        if got != SERVED:
            return "unknown"
        with self._lock:
            pending = (str(uuid), int(channel)) in self._pending
        return "key_pending" if pending else "on"

    def forget_key(self, uuid: str, channel: int) -> None:
        """A collected key that did not open its book is dropped (and the failure remembered), so the next
        ask after the window collects again instead of using a key that does not fit."""
        key = (str(uuid), int(channel))
        with self._lock:
            self._keys.pop(key, None)
            self._failed[key] = (BookNotReady("the drive could not open this book with the key it was given — "
                                              "try again shortly", status=503, code="drive_key_unreadable"),
                                 self.clock())

    def _enumerate(self) -> frozenset:
        """Every book the chain says the seat is an actant on (best effort; empty when the chain cannot list
        memberships) — refreshed every `enumerate_seconds`."""
        now = self.clock()
        with self._lock:
            got, at = self._enumerated
        if at is not None and now - at < self.enumerate_seconds:
            return got
        out, ok = set(), True
        try:
            c = self.chain()
            for ch, role in c.books_for_address(str(self.seat)) or []:
                if str(role) != "actant":
                    continue
                uuid = c.book_uuid_of(int(ch))
                if uuid and not self.excluded(str(uuid), int(ch)):
                    out.add((str(uuid), int(ch)))
        except Exception:  # noqa: BLE001
            log.warning("mnembyte: could not list the seat's books", exc_info=True)
            ok = False
        with self._lock:
            # a failed listing is retried soon, not trusted for the full window
            self._enumerated = (frozenset(out), now if ok else now - self.enumerate_seconds + self.error_seconds)
        return frozenset(out)

    def known(self) -> frozenset:
        """The books this drive serves as far as it can tell: the static ones, every one the chain said yes to,
        and (when serving by grant) every one the chain lists the seat as a writer on — a site's name must be
        unique across all of them, touched since boot or not."""
        extra = self._enumerate() if self.grants else frozenset()
        with self._lock:
            return frozenset(self.static | extra | {k for k, v in self._verdicts.items() if v[0] == SERVED})


def check_key(book: DriveBook) -> None:
    """Read the book's anchored root folder, which decrypts it: a collected key that cannot is `WrongKey`.
    Any other failure (the store, the network) is re-raised as itself — it says nothing about the key."""
    try:
        root = book.root()
        if root:
            book.entries("/", root=root)
    except Exception as e:  # noqa: BLE001
        if _is_decrypt_failure(e):
            raise WrongKey(str(type(e).__name__)) from e
        raise


def _is_decrypt_failure(e: BaseException) -> bool:
    try:
        from cryptography.exceptions import InvalidTag
    except Exception:  # noqa: BLE001
        InvalidTag = ()                                   # noqa: N806
    seen, cur = 0, e
    while cur is not None and seen < 5:                   # the store may wrap it
        if (InvalidTag and isinstance(cur, InvalidTag)) or "decrypt" in str(cur).lower() \
                or type(cur).__name__ in ("InvalidTag", "DecryptionError", "IntegrityError"):
            return True
        cur, seen = cur.__cause__ or cur.__context__, seen + 1
    return False


def make_granted_opener(books: GrantedBooks, open_one) -> Any:
    """`(uuid, channel) -> DriveBook` over `GrantedBooks`: KeyError for a book it does not serve (a 404),
    `BookNotReady` for one it serves but cannot open yet (or that its seat no longer writes).

    ONE DriveBook per book for the life of the process: a book that stops being served is REFUSED, not
    replaced, so a job still holding it and a later re-seat share one worktree and one lock. The slow part of
    a first open (collecting the key, building the worktree) runs under that book's OWN lock, never the
    drive-wide one: no book waits for another."""
    cache: dict = {}
    flights: dict = {}
    lock = threading.Lock()

    def opener(uuid: str, channel: int) -> DriveBook:
        key = (str(uuid), int(channel))
        got = books.verdict(*key)
        if got != SERVED:
            if got == NOT_SEATED:
                raise BookNotReady(f"the drive's seat {books.seat} is not a writer on this book — the custodian "
                                   f"must connect it (connect_drive, or grant_write to the seat) before the drive "
                                   f"can serve it", status=409, code="drive_not_actant", extra={"seat": books.seat})
            raise KeyError(key)
        with lock:
            if key in cache:
                return cache[key]
            flight = flights.setdefault(key, threading.Lock())
        with flight:
            with lock:
                if key in cache:
                    return cache[key]
            try:
                b = open_one(*key)
            except BookNotReady:
                raise
            except WrongKey:
                log.warning("mnembyte: the key collected for %s ch%s does not open it", *key)
                books.forget_key(*key)            # collect again after the window — never keep a key that fails
                raise BookNotReady("the drive could not open this book with the key it was given — try again "
                                   "shortly", status=503, code="drive_key_unreadable")
            except Exception:
                if books.is_static(*key):
                    raise                         # today's drive: an operator's book that will not open is loud
                log.warning("mnembyte: could not open granted book %s ch%s", *key, exc_info=True)
                raise BookNotReady("the drive could not open this book just now — try again shortly",
                                   status=503, code="drive_key_unreadable")
            with lock:
                cache[key] = b
            return b

    class _Known:
        def __iter__(self):
            return iter(books.known())

        def __bool__(self):
            return True
    opener.allowed = _Known()
    opener.books = books
    return opener


def parse_secret(raw: str) -> bytes:
    raw = (raw or "").strip()
    try:
        secret = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
        if len(secret) >= 32:
            return secret
    except Exception:  # noqa: BLE001 — not base64: take it as raw text
        pass
    return raw.encode("utf-8")


#: Nothing larger than this is kept in the worktree's local cache (RAM on Cloud Run): file chunks are
#: 8 MiB and up, folder yObjs and records are far below it.
CACHE_MAX_BYTES = 1024 * 1024


def parse_also_served_at(raw: str) -> tuple:
    """`MNEMBYTE_ALSO_SERVED_AT`: the drive's OTHER https origins, comma-separated (an old name kept for
    links already sent). Pages served there get upload sessions for their own origin."""
    out = []
    for part in (raw or "").split(","):
        o = part.strip().rstrip("/")
        if not o:
            continue
        if not re.fullmatch(r"https://[a-z0-9.-]+", o):
            raise ValueError(f"MNEMBYTE_ALSO_SERVED_AT holds {o!r}: each entry is https://<host>, nothing more")
        out.append(o)
    return tuple(out)


def make_opener(allowed: dict, open_one) -> Any:
    """`(uuid, channel) -> DriveBook`, cached, refusing (KeyError) any book not in `allowed`."""
    cache: dict = {}
    lock = threading.Lock()

    def opener(uuid: str, channel: int) -> DriveBook:
        key = (str(uuid), int(channel))
        if key not in allowed:
            raise KeyError(key)
        with lock:
            if key not in cache:
                cache[key] = open_one(*key)
            return cache[key]
    opener.allowed = frozenset(allowed)          # the served books — a slug is unique across all of them
    return opener


def _chain_client():  # pragma: no cover — live wiring
    """The drive's own chain READER for serving by grant: a direct RPC connection that heals a dropped
    socket but FAILS FAST (two tries, a 10 s read): a verdict that cannot be read is answered from memory,
    so waiting minutes on it only stalls requests. The relay cannot answer these reads (`RelayMnembook` has no
    node), so the switch requires `MNEM_RPC`."""
    from bootstrap.kilai import make_rpc_resilient
    from mnembook.client import MnembookClient, ws_options
    from substrateinterface import SubstrateInterface
    return MnembookClient(make_rpc_resilient(SubstrateInterface(url=os.environ["MNEM_RPC"],
                                                                ws_options=ws_options(read_timeout=10)),
                                             tries=2))


def granted_books_from_env(seat) -> GrantedBooks:  # pragma: no cover — live wiring
    grants = os.environ.get("MNEMBYTE_SERVE_GRANTED", "").strip() == "1"
    static = _parse_books(os.environ.get("MNEMBYTE_BOOKS") or "[]", allow_empty=grants)
    if not grants:
        if (os.environ.get("MNEMBYTE_SEAT_PQ_WORDS_MOUNT") or "").strip():
            log.warning("mnembyte: MNEMBYTE_SEAT_PQ_WORDS_MOUNT is set but MNEMBYTE_SERVE_GRANTED is not 1: the drive "
                        "opens no grants in this mode, so the PQ words are not used")
        return GrantedBooks(static=static, seat_address=seat.ss58_address)
    if not os.environ.get("MNEM_RPC"):
        raise SystemExit("MNEMBYTE_SERVE_GRANTED=1 reads the chain directly and needs MNEM_RPC (the relay "
                         "cannot answer who writes a channel)")
    try:
        never = parse_never_serve(os.environ.get("MNEMBYTE_NEVER_SERVE"))
    except ValueError as e:
        raise SystemExit(str(e))

    enc = json.loads(os.environ["MNEMBYTE_SEAT_ENC_KEY"])
    chain = shared_chain()
    try:   # a seat born PQ native opens with the key its mounted PQ words give; any other with its account seed
        enc_private = seat_enc_private(seat.seed_hex, enc)
    except SeatKeyRefused as e:
        raise SystemExit(f"mnembyte: {e}") from None
    books = granted_books_for(seat.ss58_address, seat, enc_private,
                              bytes.fromhex(enc["enc_public_hex"]), static=static, never=never, chain=chain)
    # SAY, AT BOOT, WHAT THE SWITCH SERVES: every book the seat writes, and which of them are excluded — so a book
    # served only because the seat happens to write it is a line in the log, not a surprise in production.
    try:
        c = chain()
        for ch, role in c.books_for_address(seat.ss58_address) or []:
            uuid = c.book_uuid_of(int(ch))
            if not uuid:
                continue
            state = ("static" if books.is_static(uuid, ch) else
                     "never served" if books.excluded(uuid, ch) else "served by grant if the seat writes it")
            log.warning("mnembyte: the seat is a member of book %s ch%s (role %s): %s", uuid, ch, role, state)
    except Exception:  # noqa: BLE001 — a boot listing is information, never a reason not to start
        log.warning("mnembyte: could not list the seat's books at boot", exc_info=True)
    return books


def shared_chain() -> Callable[[], Any]:  # pragma: no cover — live wiring
    """One chain reader for the whole drive (every seat reads the same chain), connected on first use."""
    held: dict = {}
    lock = threading.Lock()

    def chain():
        with lock:
            if "chain" in held:
                return held["chain"]
        made = _chain_client()                    # connect OUTSIDE the lock: a down RPC stalls only its caller
        with lock:
            return held.setdefault("chain", made)
    return chain


def granted_books_for(address: str, signer: Any, enc_private: bytes, enc_public: bytes, *, static: Any,
                      never: Any, chain: Callable[[], Any]) -> GrantedBooks:  # pragma: no cover — live wiring
    """ONE seat's served books: its verdicts, its principal book (where its grants are delivered), and the key
    walk it signs with its own chain key and opens with its own X25519 pair."""
    from content.book_id import book_uuid
    from content.key_collect import CollectFailed, UrllibHttp, collect_content_key

    index = os.environ["MNEM_INDEX_URL"]
    media = os.environ.get("MNEMBYTE_MEDIA_URL") or None
    held: dict = {}
    lock = threading.Lock()

    def principal() -> str:
        with lock:
            if "principal" in held:
                return held["principal"]
        c = chain()
        pc = c.principal_channel_of(address)
        if not pc:
            raise RuntimeError(f"the drive's seat {address} has no principal channel")
        with lock:
            held["principal"] = book_uuid(c.genesis_hash(), int(pc))
            return held["principal"]

    def collect(uuid: str) -> bytes:
        try:
            p = principal()
        except Exception as e:  # noqa: BLE001
            raise CollectFailed("the drive's principal book could not be resolved") from e
        return collect_content_key(http=UrllibHttp(), index_url=index, media_url=media, principal_book=p,
                                   granted_book=uuid, address=address, chain_sign=lambda m: signer.sign(m).hex(),
                                   enc_private=enc_private, enc_public=enc_public)

    return GrantedBooks(static=static, seat_address=address, chain=chain, collect=collect, never=never)


def seat_store_from_env():  # pragma: no cover — live wiring
    """`MNEMBYTE_SEAT_BUCKET` set → the drive's seats sealed there (`seats.SealedSeats`), opened with
    `MNEMBYTE_SEAT_KMS_KEY` (a Cloud KMS CryptoKey name); unset → None (the one seat from the env)."""
    bucket = (os.environ.get("MNEMBYTE_SEAT_BUCKET") or "").strip()
    if not bucket:
        return None
    kms = (os.environ.get("MNEMBYTE_SEAT_KMS_KEY") or "").strip()
    if not kms:
        raise SystemExit("MNEMBYTE_SEAT_BUCKET needs MNEMBYTE_SEAT_KMS_KEY (the key the seats are sealed with)")
    from .seats import KmsSealer, SealedSeats
    from .state import GcsKV
    return SealedSeats(GcsKV.for_bucket(bucket, prefix=""), KmsSealer(kms))


FRONT_ENV = ("MNEMBYTE_FRONT_ISSUER", "MNEMBYTE_FRONT_CLIENT_ID", "MNEMBYTE_FRONT_CLIENT_KEY",
             "MNEMBYTE_FRONT_CLIENT_KID", "MNEMBYTE_FRONT_SESSION_SECRET")
WAITLIST_ENV = ("MNEMBYTE_FRONT_WAITLIST_BUCKET",)
from .waitlist import MAIL_ENV  # noqa: E402 — one of them: waitlist.mailer_from_env
SIGNIN_MODES = ("off", "password", "mnem.com")


def front_door_from_env(env: Any = None, *, public_base: Optional[str] = None, kv: Any = None,
                        fetch: Optional[Callable] = None):
    """mnembyte.net's front door (`front.FrontDoor`, plan rows A3 + A3w) from the environment, or None when none of
    its variables is set (a tenant drive serves no front door).

    `MNEMBYTE_FRONT_SIGNIN` is `off` (the landing text and the waiting list, no sign-in at all), `password`
    (this site's own accounts, plan rows N1-N5: `MNEMBYTE_FRONT_SESSION_SECRET` is all it needs beyond the waiting
    list, and the accounts live in the waiting list's bucket under `accounts/`) or `mnem.com` (sign in with
    mnem.com); unset, it is `mnem.com` when any of `FRONT_ENV` is set. With `mnem.com`, ALL of
    `FRONT_ENV` or boot is refused — half a sign-in configuration is never served; with `off`, none of them is
    needed (any set are ignored). `MNEMBYTE_FRONT_CLIENT_KEY` is the client's P-256 private key (PEM, from Secret
    Manager); `MNEMBYTE_FRONT_SESSION_SECRET` is hex, 32 bytes or more; the issuer must be https.

    The waiting list is this site's own, in either mode: `MNEMBYTE_FRONT_WAITLIST_BUCKET` (its entries, under
    `waitlist/`) and ONE mailer for its confirmation mail, from `MNEMBYTE_FRONT_MAIL_FROM` (default
    hello@example.org): `MNEMBYTE_FRONT_MAIL_SA`, the service account that sends as that Workspace mailbox
    through Gmail by domain-wide delegation, or `MNEMBYTE_FRONT_BREVO_API_KEY` — neither or both refuses boot. `MNEMBYTE_FRONT_TURNSTILE_SITE_KEY` and
    `MNEMBYTE_FRONT_TURNSTILE_SECRET` are both required too. `MNEMBYTE_FRONT_REELS_BASE` (optional, https) is
    where the reels service now answers: its old addresses on this host are sent there with a 308.

    `kv` and `fetch` replace the bucket and the HTTP client (tests)."""
    env = os.environ if env is None else env

    def val(k: str) -> str:
        return (env.get(k) or "").strip()

    got = {k: val(k) for k in FRONT_ENV}
    mode = val("MNEMBYTE_FRONT_SIGNIN")
    others = [k for k in (*WAITLIST_ENV, *MAIL_ENV, "MNEMBYTE_FRONT_TURNSTILE_SITE_KEY", "MNEMBYTE_FRONT_TURNSTILE_SECRET",
                          "MNEMBYTE_FRONT_MAIL_FROM", "MNEMBYTE_FRONT_AUTH_API") if val(k)]
    if not mode and not any(got.values()) and not others:
        if val("MNEMBYTE_FRONT_REELS_BASE"):
            raise SystemExit("MNEMBYTE_FRONT_REELS_BASE is set but the front door is not: the reels redirects "
                             "ride the front door, so set MNEMBYTE_FRONT_SIGNIN and the waiting list too, or none")
        return None
    mode = mode or "mnem.com"
    if mode not in SIGNIN_MODES:
        raise SystemExit(f"MNEMBYTE_FRONT_SIGNIN is one of {', '.join(SIGNIN_MODES)}, not {mode!r}")
    if val("MNEMBYTE_FRONT_AUTH_API"):
        log.warning("mnembyte: MNEMBYTE_FRONT_AUTH_API is no longer used — the waiting list is this site's own")
    missing = [k for k in WAITLIST_ENV if not val(k)]
    if missing:
        raise SystemExit(f"the front door's waiting list needs {', '.join(WAITLIST_ENV)}; missing {', '.join(missing)}")
    site_key, ts_secret = val("MNEMBYTE_FRONT_TURNSTILE_SITE_KEY"), val("MNEMBYTE_FRONT_TURNSTILE_SECRET")
    if not site_key or not ts_secret:
        raise SystemExit("the waiting list needs MNEMBYTE_FRONT_TURNSTILE_SITE_KEY and MNEMBYTE_FRONT_TURNSTILE_SECRET "
                         "(Cloudflare's test pair for a local run): without them the site mails any address on "
                         "request")
    sender = val("MNEMBYTE_FRONT_MAIL_FROM") or "hello@example.org"
    from .waitlist import clean_email
    if clean_email(sender) is None:
        raise SystemExit("MNEMBYTE_FRONT_MAIL_FROM must be an email address")
    reels = val("MNEMBYTE_FRONT_REELS_BASE").rstrip("/") or None
    if reels is not None and not re.fullmatch(r"https://[A-Za-z0-9.-]+(:[0-9]+)?", reels):
        raise SystemExit("MNEMBYTE_FRONT_REELS_BASE must be an https origin (no path)")
    public = (public_base or val("MNEMBYTE_PUBLIC_BASE")).rstrip("/")
    if not public.startswith("https://") and kv is None:
        raise SystemExit("the front door needs MNEMBYTE_PUBLIC_BASE (https): its confirm links point there")

    from .front import FrontDoor, parse_client_key, urllib_fetch
    from .waitlist import Turnstile, Waitlist, mailer_from_env
    fetch = fetch or urllib_fetch
    try:
        mailer = mailer_from_env(env, sender=sender, fetch=fetch)
    except ValueError as e:
        raise SystemExit(f"the front door's waiting list: {e}")
    if kv is None:  # pragma: no cover — live wiring
        from .state import GcsKV
        kv = GcsKV.for_bucket(val("MNEMBYTE_FRONT_WAITLIST_BUCKET"), prefix="")
    waitlist = Waitlist(kv, mailer=mailer,
                        public_base=public)
    turnstile = Turnstile(site_key, ts_secret, fetch=fetch)
    if mode == "off":
        ignored = [k for k, v in got.items() if v]
        if ignored:
            log.warning("mnembyte: sign-in is off; ignoring %s", ", ".join(ignored))
        return FrontDoor(waitlist=waitlist, signin=False, turnstile=turnstile, reels_base=reels)
    if mode == "password":
        secret = _session_secret(got["MNEMBYTE_FRONT_SESSION_SECRET"])
        ignored = [k for k, v in got.items() if v and k != "MNEMBYTE_FRONT_SESSION_SECRET"]
        if ignored:
            log.warning("mnembyte: sign-in is by password; ignoring %s", ", ".join(ignored))
        from .accounts import Accounts
        return FrontDoor(waitlist=waitlist, signin=True, session_secret=secret, turnstile=turnstile,
                         reels_base=reels, accounts=Accounts(kv))

    missing = [k for k, v in got.items() if not v]
    if missing:
        raise SystemExit(f"sign-in with mnem.com needs all of {', '.join(FRONT_ENV)}; missing {', '.join(missing)} "
                         "(or MNEMBYTE_FRONT_SIGNIN=off for the waiting list alone)")
    if not got["MNEMBYTE_FRONT_ISSUER"].startswith("https://"):
        raise SystemExit("MNEMBYTE_FRONT_ISSUER must be an https URL")
    secret = _session_secret(got["MNEMBYTE_FRONT_SESSION_SECRET"])
    try:
        key = parse_client_key(got["MNEMBYTE_FRONT_CLIENT_KEY"])
    except ValueError as e:
        raise SystemExit(f"MNEMBYTE_FRONT_CLIENT_KEY: {e}")
    return FrontDoor(waitlist=waitlist, signin=True, issuer=got["MNEMBYTE_FRONT_ISSUER"].rstrip("/"),
                     client_id=got["MNEMBYTE_FRONT_CLIENT_ID"], client_key=key,
                     client_kid=got["MNEMBYTE_FRONT_CLIENT_KID"], session_secret=secret,
                     turnstile=turnstile, reels_base=reels)


def _session_secret(raw: str) -> bytes:
    if not raw:
        raise SystemExit("sign-in needs MNEMBYTE_FRONT_SESSION_SECRET (hex, 32 bytes or more)")
    try:
        secret = bytes.fromhex(raw)
    except ValueError:
        raise SystemExit("MNEMBYTE_FRONT_SESSION_SECRET must be hex")
    if len(secret) < 32:
        raise SystemExit("MNEMBYTE_FRONT_SESSION_SECRET must be at least 32 bytes")
    return secret


SPACES_ENV = ("MNEMBYTE_SPACES_REGISTRY", "MNEMBYTE_SPACES_REQUESTS", "MNEMBYTE_SPACES_PROJECT",
              "MNEMBYTE_SPACES_SEAT", "MNEMBYTE_SPACES_ID_SECRET")
# NS7: optional beside SPACES_ENV (not part of its all-or-none set) until NS1b requires a namespace.
SPACES_NAMESPACE_ENV = "MNEMBYTE_SPACES_NAMESPACE"


def _book_ref(raw: str, name: str) -> tuple:
    uuid, sep, ch = raw.rpartition(":")
    if not sep or not uuid or not ch.isdigit() or int(ch) <= 0:
        raise SystemExit(f"{name} is <book uuid>:<channel> (a channel above 0)")
    return uuid, int(ch)


def internal_opener(open_one: Callable[..., DriveBook]) -> Callable[[str, int], DriveBook]:
    """`(uuid, channel) -> DriveBook` for the drive's OWN bookkeeping (the spaces registry, the custodian's request
    book): one DriveBook per book for the life of the process, like the serving opener, but it serves nothing —
    no link, listing or download route ever reaches a book through it."""
    cache: dict = {}
    flights: dict = {}
    lock = threading.Lock()

    def open_(uuid: str, channel: int) -> DriveBook:
        key = (str(uuid), int(channel))
        with lock:
            got = cache.get(key)
            if got is not None:
                return got
            flight = flights.setdefault(key, threading.Lock())
        with flight:                               # one first open per book: two would share one work dir
            with lock:
                got = cache.get(key)
            if got is not None:
                return got
            book = open_one(*key)
            with lock:
                cache[key] = book
            return book
    return open_


def spaces_config_from_env(env: Any = None, *, seats: Any = (), front: Any = None, served: Any = (),
                           never: Any = None):
    """mnembyte.net spaces (`spaces.SpacesConfig`, plan row A4b) from the environment, or None when none of
    `SPACES_ENV` is set. ALL of them or none. The seat must be one of THIS drive's seats (`seats`) — the one that
    files each space's create_book and so writes every space (decision 11) — and spaces need the front door (it is
    where a person asks for one). The registry and the request book must be two different books, and NEITHER may
    be served: not among the drive's static books (`served`), and — on a drive serving by grant (`never` given) —
    both on `MNEMBYTE_NEVER_SERVE`, so a link can never be minted into the custodian's request book or the
    registry of every owner."""
    env = os.environ if env is None else env
    got = {k: (env.get(k) or "").strip() for k in SPACES_ENV}
    if not any(got.values()):
        return None
    missing = [k for k, v in got.items() if not v]
    if missing:
        raise SystemExit(f"spaces need all of {', '.join(SPACES_ENV)}; missing {', '.join(missing)}")
    if front is None:
        raise SystemExit("spaces need the front door (MNEMBYTE_FRONT_*): it is where a person asks for one")
    if not getattr(front, "signin", True):
        raise SystemExit("spaces need sign-in (MNEMBYTE_FRONT_SIGNIN=off has none): a space is asked for by a "
                         "signed-in person — unset the MNEMBYTE_SPACES_* variables while sign-in is off")
    if never is None:
        raise SystemExit("spaces need a drive serving by grant (MNEMBYTE_SERVE_GRANTED=1): a space's book is "
                         "granted to the seat by the custodian, never listed in MNEMBYTE_BOOKS")
    try:
        id_secret = bytes.fromhex(got["MNEMBYTE_SPACES_ID_SECRET"])
    except ValueError:
        raise SystemExit("MNEMBYTE_SPACES_ID_SECRET must be hex")
    if len(id_secret) < 32:
        raise SystemExit("MNEMBYTE_SPACES_ID_SECRET must be at least 32 bytes — and is never rotated")
    registry = _book_ref(got["MNEMBYTE_SPACES_REGISTRY"], "MNEMBYTE_SPACES_REGISTRY")
    requests = _book_ref(got["MNEMBYTE_SPACES_REQUESTS"], "MNEMBYTE_SPACES_REQUESTS")
    if registry == requests or registry[0] == requests[0]:
        raise SystemExit("MNEMBYTE_SPACES_REGISTRY and MNEMBYTE_SPACES_REQUESTS must be two different books")
    served_keys = {(str(u), int(c)) for u, c in (served or ())}
    for ref, name in ((registry, "MNEMBYTE_SPACES_REGISTRY"), (requests, "MNEMBYTE_SPACES_REQUESTS")):
        if ref in served_keys:
            raise SystemExit(f"{name} names a book this drive serves (MNEMBYTE_BOOKS) — it must never be served")
        if ref not in {(str(u), int(c)) for u, c in never}:
            raise SystemExit(f"{name} must be on MNEMBYTE_NEVER_SERVE — the drive's bookkeeping is never served")
    seat = got["MNEMBYTE_SPACES_SEAT"]
    if seat not in set(seats or ()):
        raise SystemExit("MNEMBYTE_SPACES_SEAT must be one of this drive's own seats")
    namespace = (env.get(SPACES_NAMESPACE_ENV) or "").strip() or None
    if namespace is None:
        log.warning("mnembyte: %s is unset — spaces file create_book with NO namespace, so no standing rule makes one "
                    "(each waits for the custodian) and NS1b will refuse them; "
                    "set it to the namespace of %s", SPACES_NAMESPACE_ENV, got["MNEMBYTE_SPACES_PROJECT"])
    else:
        from physical.app_registry import validate_namespace_path
        try:
            validate_namespace_path(namespace)
        except ValueError as e:
            raise SystemExit(f"{SPACES_NAMESPACE_ENV}: {e}") from None
    from .spaces import SpacesConfig
    return SpacesConfig(registry=registry, requests=requests, seat=seat, project_id=got["MNEMBYTE_SPACES_PROJECT"],
                        id_secret=id_secret, namespace=namespace)


def _health_ping(public: str):  # pragma: no cover — live wiring
    """A request to the drive's own public `/health`, through Cloud Run's front end, so the instance is not idle
    while it seals with no page open (see `create_app`'s `keep_awake`)."""
    import urllib.request

    def ping() -> None:
        with urllib.request.urlopen(public.rstrip("/") + "/health", timeout=20) as r:  # noqa: S310 — our own URL
            r.read()
    return ping


def parse_switch(raw: str, *, name: str) -> bool:
    """An on/off env switch: "1" on, "" or "0" off, anything else REFUSED — a typo ("true", "yes") must
    not silently leave a fee-bearing switch off while the operator believes it is on."""
    v = (raw or "").strip()
    if v in ("", "0"):
        return False
    if v == "1":
        return True
    raise ValueError(f"{name} is \"1\" (on) or \"0\"/unset (off), not {raw!r}")


def live_app():  # pragma: no cover — live wiring
    from bootstrap.kilai import build_stacks
    from content.keyring import KeyRing
    from content.kilai import KilaiLocal
    from substrateinterface import Keypair

    from .drafts import GcsDrafts

    work = os.environ.get("MNEMBYTE_WORK_DIR", "/tmp/mnembyte")
    store = seat_store_from_env()
    seat = None if store is not None else Keypair.create_from_mnemonic(os.environ["MNEM_OPERATOR_MNEMONIC"],
                                                                        ss58_format=42)
    attest_manifest_only = parse_switch(os.environ.get("MNEMBYTE_ATTEST_MANIFEST_ONLY", ""),
                                        name="MNEMBYTE_ATTEST_MANIFEST_ONLY")
    log.warning("mnembyte: an upload's commit attests %s",
                "its manifest only (MNEMBYTE_ATTEST_MANIFEST_ONLY=1)" if attest_manifest_only
                else "every chunk and its manifest")
    books = granted_books_from_env(seat) if seat is not None else None
    refuel = refuel_from_env(seat)

    def open_one(uuid: str, channel: int, *, books: GrantedBooks = books, seat: Any = seat) -> DriveBook:
        dep_dir = os.path.join(work, f"{uuid}-{channel}")
        os.makedirs(dep_dir, exist_ok=True)
        # THE WORK DIR IS RAM on Cloud Run (tmpfs): a copy kept there is memory nothing frees. So nothing
        # this drive WRITES is kept (`cache_writes=False` — an upload is sealed chunk by chunk, each durable
        # at origin first), and nothing LARGE it READS is kept either (`cache_max_bytes` — a download is
        # ranged reads of 8 MiB+ chunks). What stays cached is the small stuff: folder yObjs and records.
        # a STATIC book's key comes from the operator's own ring (MNEM_KEYRING_PATH / MNEM_CONTENT_KEY_HEX, read
        # by build_stacks as before); a GRANTED book's is the one collected for it, held in memory only
        ring = None if books.is_static(uuid, channel) else KeyRing({uuid: books.key(uuid, channel)})
        origin, local, key, signer = build_stacks(dep_dir, uuid, channel, shallow=True, signer=seat,
                                                  cache_writes=False, cache_max_bytes=CACHE_MAX_BYTES,
                                                  keyring=ring)
        kl = KilaiLocal.clone(origin_book_uuid=uuid, origin_channel_id=channel, origin_stack=origin,
                              local_stack=local, key=key, project_path=os.path.join(dep_dir, "clone-project.json"),
                              signer=signer, shallow=True)
        book = DriveBook(kl, signer=signer, attest_manifest_only=attest_manifest_only)
        if refuel is not None and getattr(signer, "ss58_address", None) == refuel.seat:
            book.fee_guard = refuel                # A5: the seat this refuel tops up pays for this book's commits
        if ring is not None:
            check_key(book)                       # a shallow clone decrypts nothing: read the root to prove it
        return book

    from content.reqauth import sr25519_verifier

    public = os.environ["MNEMBYTE_PUBLIC_BASE"].rstrip("/")
    front = front_door_from_env(public_base=public)
    if front is not None and front.reels_base:
        also = parse_also_served_at(os.environ.get("MNEMBYTE_ALSO_SERVED_AT", ""))
        if front.reels_base in {public, *also}:
            raise SystemExit("MNEMBYTE_FRONT_REELS_BASE is one of the drive's own origins: reels paths would loop")
    no_read = (parse_no_read_links(os.environ.get("MNEMBYTE_BOOKS") or "[]")
               | parse_no_read_list(os.environ.get("MNEMBYTE_NO_READ_LINKS") or "[]"))
    seat_of = None
    if store is None:                             # a tenant drive: one seat, as it has always been
        opener = make_granted_opener(books, open_one)
        is_actant = books.actant if books.grants else chain_actant(opener)
        book_status, seat_address = books.status, seat.ss58_address
    else:                                         # a hosted drive: a seat per space, sealed in the seat store
        opener, is_actant, book_status, seat_of = many_seats(store, open_one)
        seat_address = None
    spaces = spaces_config_from_env(
        seats=[seat.ss58_address] if seat is not None else [], front=front,
        served=books.static if books is not None else (),
        never=(books.never if books is not None and books.grants else None))
    if spaces is not None and store is not None:
        raise SystemExit("spaces run on a single-seat drive (decision 11: one seat writes every space)")
    spaces_opener = internal_opener(open_one) if spaces is not None else None
    return create_app(opener=opener, chain_verify=sr25519_verifier(), is_actant=is_actant, seat_of=seat_of,
                      seat_address=seat_address, no_read_links=no_read, book_status=book_status,
                      drafts=GcsDrafts(os.environ["MNEMBYTE_DRAFT_BUCKET"]),
                      link_secret=parse_secret(os.environ["MNEMBYTE_LINK_SECRET"]),
                      api_token=os.environ["MNEMBYTE_API_TOKEN"], public_base=public,
                      run_job=thread_runner, upload_origin=public,
                      also_served_at=parse_also_served_at(os.environ.get("MNEMBYTE_ALSO_SERVED_AT", "")),
                      sites_apex=(os.environ.get("MNEMBYTE_SITES_APEX") or "").strip() or None,
                      keep_awake=_health_ping(public), shared=shared_state(), front=front,
                      spaces_config=spaces, spaces_opener=spaces_opener, scanner=scanner_from_env())


def scanner_from_env(env: Any = None):
    """`MNEMBYTE_SCAN_URL` → the scanner (an ID token for Cloud Run's IAM on every call), or None."""
    from .safety import HttpScanner, cloud_run_token
    env = os.environ if env is None else env
    url = (env.get("MNEMBYTE_SCAN_URL") or "").strip()
    if not url:
        return None
    if not url.startswith("https://"):
        raise SystemExit("MNEMBYTE_SCAN_URL is the scanner's https:// URL")
    return HttpScanner(url, token=cloud_run_token)


def refuel_from_env(seat: Any, env: Any = None, *, chain: Optional[Callable[[], Any]] = None,
                    keypair: Optional[Callable[[str], Any]] = None):
    """A5: the fee refuel for the drive's ONE seat, or None. Off unless MNEMBYTE_FLOAT_MNEMONIC is set (tenant
    drives keep paying from their seat as before). Needs MNEM_RPC: a balance is read from a node."""
    env = os.environ if env is None else env
    words = (env.get("MNEMBYTE_FLOAT_MNEMONIC") or "").strip()
    if not words:
        return None
    if seat is None:
        raise SystemExit("MNEMBYTE_FLOAT_MNEMONIC refuels a single-seat drive; this drive has a seat store")
    if not (env.get("MNEM_RPC") or "").strip() and chain is None:
        raise SystemExit("MNEMBYTE_FLOAT_MNEMONIC needs MNEM_RPC: the refuel reads balances from a node")
    from .refuel import Refuel, mai
    if keypair is None:
        from substrateinterface import Keypair
        keypair = lambda w: Keypair.create_from_mnemonic(w, ss58_format=42)  # noqa: E731
    float_seat = keypair(words)
    made: list = []

    def client():                                   # one node connection for the refuel, made on first use
        if not made:
            made.append((chain or _chain_client)())
        return made[0]
    threshold = mai(env.get("MNEMBYTE_REFUEL_THRESHOLD_MAI") or 2)
    target = mai(env.get("MNEMBYTE_REFUEL_TARGET_MAI") or 5)
    floor = mai(env.get("MNEMBYTE_FLOAT_FLOOR_MAI") or 10)
    minimum = mai(env.get("MNEMBYTE_SEAT_MINIMUM_MAI") or 0.5)
    return Refuel(seat=seat.ss58_address, float_address=float_seat.ss58_address,
                  balance=lambda a: client().free_balance(a),
                  transfer=lambda dest, n: client().transfer(dest, n, signer=float_seat),
                  threshold=threshold, target=target, float_floor=floor, minimum=minimum)


def many_seats(store: Any, open_one: Callable[..., DriveBook]):  # pragma: no cover — live wiring
    """The opener, write check, status and seat-of for a drive with a seat per space. Every seat serves by
    grant only (no static books: a hosted drive has no operator ring), never the books in
    MNEMBYTE_NEVER_SERVE, never its own principal."""
    from .seats import SeatMap
    if (os.environ.get("MNEMBYTE_BOOKS") or "[]").strip() not in ("", "[]"):
        raise SystemExit("a drive with a seat store serves by grant only: MNEMBYTE_BOOKS must be empty")
    left = [n for n in ("MNEM_OPERATOR_MNEMONIC", "MNEMBYTE_SEAT_ENC_KEY", "MNEMBYTE_SEAT_PQ_WORDS_MOUNT",
                        "MNEM_KEYRING_PATH", "MNEM_CONTENT_KEY_HEX")
            if (os.environ.get(n) or "").strip()]
    if left:                                      # a one-seat drive's keys beside a seat store: say so, never ignore
        raise SystemExit(f"a drive with a seat store has no seat or ring of its own — unset {', '.join(left)}")
    if not os.environ.get("MNEM_RPC"):
        raise SystemExit("a drive with a seat store reads the chain directly and needs MNEM_RPC")
    try:
        never = parse_never_serve(os.environ.get("MNEMBYTE_NEVER_SERVE"))
    except ValueError as e:
        raise SystemExit(str(e))
    chain = shared_chain()
    seat_map = SeatMap(store, chain=chain)
    granted: dict = {}
    lock = threading.Lock()

    def books_of(address: str) -> GrantedBooks:
        with lock:
            if address in granted:
                return granted[address]
        s = store.open(address)
        made = granted_books_for(address, s.signer, s.enc_private, s.enc_public, static={}, never=never,
                                 chain=chain)
        with lock:
            return granted.setdefault(address, made)

    def opener_for(address: str):
        books = books_of(address)
        return make_granted_opener(books, lambda u, c: open_one(u, c, books=books, seat=store.open(address).signer))
    return many_seat_wiring(seat_map, books_of, opener_for)


def many_seat_wiring(seat_map: Any, books_of: Callable[[str], GrantedBooks], opener_for: Callable[[str], Any]):
    """`(opener, is_actant, book_status, seat_of)` over a `SeatMap`: each book answered by its OWN seat's
    `GrantedBooks`. A book no seat of the drive writes: 404 to open, nobody writes it here, status `unknown`."""
    from .seats import make_seat_opener
    opener = make_seat_opener(seat_map, opener_for)

    def is_actant(address: str, uuid: str, channel: int) -> bool:
        seat = seat_map.seat_for(uuid, channel)           # raises when the chain cannot be read
        return False if seat is None else books_of(seat).actant(address, uuid, channel)

    def book_status(uuid: str, channel: int) -> str:
        try:
            seat = seat_map.seat_for(uuid, channel)
        except Exception:  # noqa: BLE001
            return "unreadable"
        return "unknown" if seat is None else books_of(seat).status(uuid, channel)

    return opener, is_actant, book_status, seat_map.seat_for


def shared_state():
    """`MNEMBYTE_STATE_BUCKET` set → the drive's working state in that bucket, shared by every instance; unset →
    None (the one process holds it). Refused beside `MNEMBYTE_SITES_APEX`: a site name is claimed under a lock
    in ONE process, so two instances could each claim the same name."""
    bucket = (os.environ.get("MNEMBYTE_STATE_BUCKET") or "").strip()
    if not bucket:
        return None
    if (os.environ.get("MNEMBYTE_SITES_APEX") or "").strip():
        raise SystemExit("MNEMBYTE_STATE_BUCKET with MNEMBYTE_SITES_APEX: site names are claimed in one process "
                         "only — run sites on a one-instance drive")
    from .state import GcsKV, SharedState
    return SharedState(GcsKV.for_bucket(bucket))
