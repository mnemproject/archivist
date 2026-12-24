"""concierge-hands — the keyed half of the concierge, so the cloud session can be keyless.

The concierge is a Claude Code cloud routine that reads projects@tenant.example. It holds no key. Everything
that needs one goes through here, behind a bearer the routine's environment injects:

    GET  /context/{book}?channel=&since=      the project DATABOOK as context — folder listings and leaf
                                               yObjs, never file bytes; by root, `since` = only what changed
    GET  /environment/{book}?channel=&since=  the project CODEBOOK as the session's working environment — a
                                               tarball of its files; `since` = only the files that changed
    (`GET /directory/lookup?email=` is GONE, Q20 of docs/actants-and-invites-design.md: nothing in the directory
     routes by email, and the route had no caller; it answers 404)
    GET  /directory/memory?address=&subject=  what the concierge remembers about them
    POST /directory/note | /profile | /subject  the memory writes — the ONLY writes the hands make
    POST /mail/reply                          send ONE message as the tenant's mailbox (`mail.py`) — the
                                               routine's Gmail connector can draft but not send
    POST /press/alerts/step · GET /press/alerts?date=   the press chore: read the unread news alerts, judge each link
                                               by rules, file the day's list in the directory databook, mark the
                                               mails read; the answer is counts and links, never a mail. No link is
                                               opened. 409 while the chores record does not turn it on
    POST /drive/links                         mint a drive link with the hands' own drive token (`drive.py`)
                                               — for a confirmed email of the named actant, in a served book
    GET  /drive/links/{jti} · POST …/extend · POST …/revoke   manage such a link — the same walls, and the
                                               link must have been issued FOR the actant; a site link's host
                                               (its capability) never leaves the hands
    GET|POST /residents/settings              the residents settings record — the custodian toolbox's own bearer,
                                               compare-and-set like /chores (docs/residents-build-plan.md R2)
    PUT|DELETE /residents/settings/logo       the place's logo (R5c): the settings bearer; PNG/JPEG/WebP by its bytes,
                                               ≤ 512 KB and 2048 px, re-encoded here (no metadata survives), kept beside
                                               the settings and named there by CID (`?if_digest=&updated_at=`)
    GET  /residents/logo                      the logo for the portal (its own bearer): bytes, type, CID as ETag; 404
    GET  /residents/rights?id=                the portal's seam (its own bearer): what a resident or opted-in actant
                                               may do, read from the CURRENT records every call. (`/residents/lookup`,
                                               GET and POST, the portal's email sign-in step, is GONE: Q20 of
                                               docs/actants-and-invites-design.md. The residents service stays deployed
                                               and unused; its lookup answers 404.)
    POST /residents/invite · /residents/invite/accept   a resident with may_invite invites ONE address (one mail,
                                               the recipient gate's single exception); the signed single-use link
                                               confirms it. Invite answers 202 at once, the same for every address;
                                               the work runs from a durable queue (`POST /residents/invites/drain`)
    POST /residents/settings/invite          the CUSTODIAN invites ONE address (R2c: the settings bearer, never the
                                               portal's) — how a tenant with no residents gets its first; the same
                                               queue, one mail, uniform 202 and accept as /residents/invite, under
                                               the custodian's own daily cap; the resident's `invited_by` is
                                               exactly "custodian"
    POST /residents/retire                   the custodian retires a resident (the settings bearer)
    POST /residents/mail/signin-code         the portal's sign-in code (its own bearer, R12a): {email, code} with a
                                               six-digit code — the HANDS word the mail from their own template; 202
                                               for every well-formed ask; mailed only to an ACTIVE resident's
                                               confirmed email (or an opted-in actant's own email, R2d), after the
                                               answer, under sign-in's OWN caps
                                               (job mail, R6: the hands mail a job's people on its transitions,
                                               from the SAME durable queue as invitations — no route sends it)
    POST|GET /residents/jobs · GET|POST /residents/jobs/<id>[/transition|/submissions|/reviews]   jobs (R3): the
                                               portal's bearer, the acting resident re-checked every call; members
                                               only. POST /residents/jobs/book-ready | book-unbind · GET
                                               …/pending-books: the custodian's settings bearer (a waiting set's
                                               book exists and opens here / a mistaken one is undone / is owed)
    POST /residents/jobs/<id>/files · GET /residents/jobs/<id>/subject/<name> ·
    GET /residents/jobs/<id>/submissions/<n>/files/<name>   the portal's job pages (R5b): the portal's bearer,
                                               members only; an assignee's `.vtt` hand-in for the round in work
                                               (CID computed and recorded HERE; a submission cites only those)
    POST|GET /residents/jobs/<id>/thread · GET /residents/jobs/<id>/thread/files/<cid>[?thumb=1] ·
    GET /residents/jobs/<id>/video/<name>      a job's thread and video (R5d): the portal's bearer, members only;
                                               an assignee's or reviewer's text reply and pictures (re-encoded here,
                                               no metadata kept, named by CID) filed in the job's common book; the
                                               subject's video streamed by byte range (206 / 416)
    POST /residents/assign · PUT /residents/jobs/<id>/subject/<name> · GET /residents/jobs/<id>/approved ·
    GET /residents/assigned · POST /residents/accept · GET /residents/audience
                                               an ACTANT's own reading room (R4): signed with the actant's own key
                                               (content.reqauth + content.residents_copy), never a bearer — the copy
                                               of a bookmark's subject in, the approved work back out, accept
    POST /residents/compensation/propose | apply | end · POST /residents/contracts   compensation agreements (R7):
                                               the settings bearer (the custodian's approved request), compare-
                                               and-set; GET /residents/compensation?resident=&of= — the portal's
                                               bearer, self / accounts / admin only (else one 404), or the
                                               settings bearer for any resident
    GET  /health

SINGLE INSTANCE: the hands run as ONE instance (`--max-instances 1`, README). Directory writes — resident creation
above all: two concurrent invites of one address — are serialized by the directory hand's in-process lock, and a
shallow push rebases each add last-writer-wins, so a second instance could create two residents for one address
and lose an index row. Scaling out needs a compare-and-set on the directory first.

WALLS (each a test): the bearer is compared in constant time and never logged; a book not on the allowlist
is a 404; `/context` carries no file bytes; the hands write nothing but the directory databook; every
directory write is one anchored commit, discarded inside the lock if it does not land. A mail goes to exactly
one address, and only to a CONFIRMED email of the active actant it is about, or to the tenant's notify
address — whatever the caller asks; the From is fixed; a header that would carry a second line is refused.
Job mail (R6) is the hands' own: queued on a job's move, sent only to an ACTIVE resident who is a member of that job,
at a confirmed address, under the same caps; its link is a `residents-job` token that routes to sign-in, never past it.
"""
from __future__ import annotations

import base64
import binascii
import functools
import hmac
import json
import logging
import re
import secrets
import threading
import time
import uuid
from datetime import datetime, timezone
from email.header import decode_header, make_header
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from content import book_context as bc
from content import concierge_chores as ch
from content import custodian_memory as cm
from content import concierge_request as cr
from content import directory_actant as da
from content import press_candidates as pc
from content import project_folder as pf
from content import residents_copy as rc
from content import residents_jobs as rj
from content import residents_settings as rs
from content import residents_thread as rt
from content.navigate import NotInTree
from content import charges as chg
from content.files import parse_ypath
from content.ipfs_cid import cid_of_bytes
from content.store import ContentError
from content.treediff import ADDED, MODIFIED, REMOVED, RENAMED, diff_trees

from . import dropbox as dbx
from . import sources as srcmod
from . import imports as imp
from .books import DirectoryHand, ProjectHand, ReadBook
from .cache import Cache
from .drive import Drive, DriveError
from .mail import MAX_BODY, MAX_SUBJECT, Mailer, MailError, MailRefused, build_message
from . import mail_archive as ma
from . import mail_box as mb
from . import press_alerts as pa
from .status import Ledger, LedgerError, MemoryStatus, StatusStore

log = logging.getLogger("concierge")
MAIL_PER_RECIPIENT_PER_HOUR = 10
RESIDENT_SENDS_PER_DAY = 10                          # a resident or finance contact, durable (status store)
# sign-in codes (R12a): their OWN buckets — they never spend the hourly `sends` or the daily residents count that
# invitations and job mail share, so a stranger typing a resident's address cannot starve that resident's job mail
SIGNIN_PER_RECIPIENT_PER_HOUR = 5                    # in memory, one instance (the hands run as one)
SIGNIN_SENDS_PER_DAY = 10                            # durable (status store), its own count
SIGNIN_CODE = re.compile(r"[0-9]{6}")                # the portal's code: six digits, nothing else rides this route
LINKS_PER_ACTANT_PER_HOUR = 10
_NO_STORE = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}


class _Refusal(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status, self.detail = status, detail


class _LeaseLost(_Refusal):
    """The import step's lease is gone: the WHOLE step stops at once, before it commits anything more."""

    def __init__(self):
        super().__init__(409, "the import step lost its lease")


class _NothingToAssign(Exception):
    """A job of a set whose book became ready is no longer waiting for it: nothing to move, nothing to commit."""


class _RowUnchanged(Exception):
    """The project's index row would be filed as it already is: nothing to commit."""


class _Overlay:
    """`stage`/`record` over one `ProjectHand.write`: a read sees what THIS call staged before the live root, and
    each path lands once, as last staged — so several ops of one mail compose into one commit (Part 11 Z2)."""

    def __init__(self, stage, record):
        self._stage, self._record, self.staged = stage, record, {}

    def record(self, path: str):
        if path in self.staged:
            data = self.staged[path][0]
            return data if isinstance(data, dict) else None
        return self._record(path)

    def stage(self, path: str, data, **kw) -> None:
        self.staged[path] = (data, kw)

    def land(self) -> None:
        for path, (data, kw) in self.staged.items():
            self._stage(path, data, **kw)


def _iso(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


#: a video answer to a `Range` request carries at most this much (R5d): far under Cloud Run's 32 MiB response limit for
#: a body with a length, one chunk of the book's blob; a player asks again from where the answer stopped
VIDEO_RANGE_BYTES = 8 * 1024 * 1024


class Unsatisfiable(ValueError):
    """A `Range` that starts past the end of the file (or asks for nothing of it): 416."""


def byte_range(header: Optional[str], size: int, *, cap: int) -> Optional[tuple]:
    """`(start, end)` — INCLUSIVE, as `Content-Range` writes it — for ONE `bytes=` range over a file of `size` bytes:
    `a-b`, `a-` (to the end) or `-n` (the last n), the end clipped to the file and to `cap` bytes from the start.
    None when there is no Range header, or one this server does not honour (another unit, several ranges, a
    malformed or reversed one): the whole file is answered (RFC 9110 §14.2). Unsatisfiable (→ 416) when it starts
    at or past the end, or is a zero-length suffix."""
    if not header:
        return None
    h = header.strip()
    if not h.lower().startswith("bytes=") or "," in h:
        return None
    m = re.fullmatch(r"\s*(\d*)\s*-\s*(\d*)\s*", h[6:])
    if not m or (m.group(1) == "" and m.group(2) == "") or len(m.group(1)) > 19 or len(m.group(2)) > 19:
        return None
    if m.group(1) == "":                                  # a suffix: the last n bytes
        n = int(m.group(2))
        if n == 0 or size == 0:
            raise Unsatisfiable()
        start, end = max(0, size - n), size - 1
    else:
        start = int(m.group(1))
        end = int(m.group(2)) if m.group(2) else size - 1
        if m.group(2) and end < start:
            return None
        if start >= size:
            raise Unsatisfiable()
        end = min(end, size - 1)
    return start, min(end, start + cap - 1)


def create_app(*, opener: Callable[[str, int], ReadBook], directory: Callable[[], DirectoryHand], cache: Cache,
               token: str, clock: Callable[[], float] = time.time, mailer: Optional[Mailer] = None,
               mail_from: str = "", notify: str = "", drive: Optional[Drive] = None,
               status: Optional[StatusStore] = None,
               projects: Optional[Callable[[str, int], ProjectHand]] = None,
               team_books: Optional[dict] = None, request_scan: int = 2000,
               reader: Optional["ma.Reader"] = None, box: Optional["mb.Box"] = None,
               direct_create: bool = False,
               concierge_folders: Optional[dict] = None,
               sources: Optional[dict] = None,
               import_books: Optional[Callable[[str, int], ProjectHand]] = None,
               import_step_token: str = "", tenant: Optional[dict] = None, chores_token: str = "",
               residents_settings_token: str = "", residents_token: str = "",
               residents_invite_secret: str = "", residents_link_secret: str = "",
               residents_books_namespace: str = "",
               work_books: Optional[Callable[[str, int], Any]] = None,
               uploads: Any = None,
               chain_verify: Optional[Callable[[str, bytes, str], bool]] = None,
               work_reader: Optional[Callable[[dict, str], Optional[bytes]]] = None) -> FastAPI:
    """`work_books` opens a set's common book to seal a copy into and read a hand-in from (`books.WorkHand`);
    `uploads` keeps the chunks of a resumable copy until it is whole (`parts.MemoryParts` / `GcsParts`);
    `chain_verify(address, message, signature_hex)` checks the chain key's signature on a delegation (sr25519 live)
    — the two seams of the actant's own signed routes (R4); without them those routes answer 503. `work_reader(job,
    path)` reads bytes from a job's common book for its charge (R8: the approved submission's `.vtt` files, the
    subject's duration); by default the set's book is opened here.

    `direct_create` lets `POST /projects` create without the operator's `create <pid>` — a TEST seam for fixtures
    that need a project to exist; the deployed hands never pass it (Part 11 Z3).

    `residents_books_namespace` (NS7): the namespace path (`/residents`) a set's common book is to be made in.
    The hands never file the `create_book` (the custodian does, by hand); they carry the namespace on every entry of
    `GET /residents/jobs/pending-books` and in the to-do they log, so the custodian files it with
    `params.namespace`. Empty → each entry says `namespace: null` (NS1b will refuse a create_book without one)."""
    if residents_books_namespace:
        from physical.app_registry import validate_namespace_path  # noqa: PLC0415 — the image installs physical
        try:
            validate_namespace_path(residents_books_namespace)
        except ValueError as e:
            raise ValueError(f"residents_books_namespace: {e}") from None
    if not token or len(token) < 32:
        raise ValueError("the bearer must be at least 32 characters")
    if import_step_token and (len(import_step_token) < 32 or import_step_token == token):
        raise ValueError("the import step bearer is at least 32 characters and never the hands' own")
    if chores_token and (len(chores_token) < 32 or chores_token in (token, import_step_token)):
        raise ValueError("the chores bearer is at least 32 characters and never the hands' own or the step's")
    # the residents bearers (docs/residents-build-plan.md R2): each opens its own routes only, so each is distinct
    # from every other secret these hands hold
    _held = [t for t in (token, import_step_token, chores_token) if t]
    for name, t in (("residents settings bearer", residents_settings_token), ("residents bearer", residents_token),
                    ("residents invite secret", residents_invite_secret),
                    ("residents link secret", residents_link_secret)):
        if t and (len(t) < 32 or t in _held):
            raise ValueError(f"the {name} is at least 32 characters and never another of the hands' secrets")
        if t:
            _held.append(t)
    tenant = dict(tenant or {})
    zone_name = str(tenant.get("timezone") or "UTC")
    try:                                                 # UTC needs no zone files (a slim image may have none)
        zone = timezone.utc if zone_name == "UTC" else ZoneInfo(zone_name)
    except (ZoneInfoNotFoundError, ValueError) as e:
        raise ValueError(f"the tenant's time zone is not one: {tenant.get('timezone')!r}") from e
    subject_label = str(tenant.get("subject_label") or "").strip()

    def _labelled(subject):
        """The subject with the tenant's `[<label>] ` in front (CONCIERGE_SUBJECT_LABEL), once: a subject that
        already carries the tag anywhere (a reply's "Re: [label] …") is left as it is. Not text → unchanged, for
        build_message to refuse."""
        if not subject_label or not isinstance(subject, str):
            return subject
        tag = f"[{subject_label}]"
        if tag.lower() in subject.lower():
            return subject
        return f"{tag} {subject}"[:MAX_SUBJECT]

    morning_hour = tenant.get("morning_hour", 7)
    if isinstance(morning_hour, bool) or not isinstance(morning_hour, int) or not 0 <= morning_hour <= 23:
        raise ValueError("the tenant's morning hour is 0–23")
    notify_key = ""
    if mailer is not None:
        if "@" not in mail_from or "<" in mail_from or not notify:
            raise ValueError("a mailer needs the plain mailbox it sends as (mail_from) and the custodian's notify address")
        notify_key = da.normalize_email(notify)          # a malformed notify refuses to start, not to send
    if box is not None and ("@" not in mail_from or "<" in mail_from):
        raise ValueError("a mailbox (box) needs the plain mailbox it works as (mail_from)")
    MAX_QUESTION_CONTEXT = 4000                          # the routine's context, BELOW the hands' own description
    MAX_SUBJECT_Q = 250
    QUESTION_MARK = "— the message this asks about, as the mailbox holds it —"
    BATCH_MARK = "— the messages this asks about, as the mailbox holds them —"
    WHICH_BATCH = 10                                     # messages one which-project question may ask about
    _INVISIBLE = re.compile("[\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff]")
    # line breaks other than \n: a reader splits lines on them, the command guard's `^` would not
    _ODD_BREAKS = re.compile("[\r\x0b\x0c\x1c-\x1e\x85\u2028\u2029]")

    def _plain(v, n: int) -> str:
        """One line of a sender's own words made safe to show: no control, invisible or direction characters, and
        no line break of any kind (a header may carry U+2028 or NEL — shown as a break, it could forge a line of
        the hands' block)."""
        return _INVISIBLE.sub("", re.sub("[\x00-\x1f\x7f-\x9f\u2028\u2029]", " ", str(v or "")))[:n]

    sends: dict = {}                                     # recipient → recent send times (one instance)
    mints: dict = {}                                     # actant → recent link-mint times
    send_lock = threading.Lock()
    app = FastAPI(title="concierge-hands", docs_url=None, redoc_url=None, openapi_url=None)
    build_lock = threading.Lock()

    def authed(request: Request) -> None:
        got = request.headers.get("authorization", "").encode("utf-8")
        if not hmac.compare_digest(got, f"Bearer {token}".encode("utf-8")):
            raise _Refusal(401, "unauthorized")

    def book_of(book: str, request: Request) -> ReadBook:
        try:
            return opener(book, int(request.query_params["channel"]))
        except (KeyError, ValueError, TypeError):
            raise _Refusal(404, "the hands do not serve that book")

    @app.exception_handler(_Refusal)
    async def _refused(request: Request, exc: _Refusal):
        return JSONResponse({"detail": exc.detail}, status_code=exc.status, headers=_NO_STORE)

    ledger = Ledger(status if status is not None else MemoryStatus(), clock=clock)

    def _ledger(fn, *a, **k):
        try:
            return fn(*a, **k)
        except LedgerError as e:
            raise _Refusal(e.status, e.detail)

    def idempotent(route):
        """A side effect under an `idempotency_key` (in the JSON body; optional), bound to its request: a repeat of
        the SAME request returns the recorded answer (`Idempotent-Replay: true`); the key on a different request is
        a 422. A known outcome is never repeated: a 2xx is recorded, a refusal before acting (4xx) frees the key. An
        UNKNOWN outcome (a 5xx — the mail may have gone) blocks retries for KEY_PENDING_SECONDS and then allows one:
        at most once per known outcome, and a wait (not a guarantee) for an unknown one (the #812 gate)."""
        @functools.wraps(route)
        async def wrapped(**kwargs):
            request = kwargs["request"]
            try:
                body = await request.json()
            except ValueError:
                body = None
            key = body.get("idempotency_key") if isinstance(body, dict) else None
            if key is None:
                return await route(**kwargs)
            authed(request)                          # never reveal a recorded answer to a caller without the bearer
            scope = f"{request.method} {request.url.path}"
            fp, tok = Ledger.fingerprint(scope, body), secrets.token_hex(8)
            got = await run_in_threadpool(_ledger, ledger.reserve, key, scope=scope, fingerprint=fp, token=tok)
            if got is not None:
                return JSONResponse(got["body"], status_code=got["status"],
                                    headers={**_NO_STORE, "Idempotent-Replay": "true"})
            try:
                resp = await route(**kwargs)
            except _Refusal as e:
                await run_in_threadpool(ledger.abandon if e.status < 500 else ledger.unknown, key, scope=scope,
                                        token=tok)
                raise
            except BaseException:
                await run_in_threadpool(ledger.unknown, key, scope=scope, token=tok)
                raise
            if 200 <= resp.status_code < 300:
                await run_in_threadpool(ledger.finish, key, resp.status_code, json.loads(resp.body), scope=scope,
                                        token=tok)
            else:
                await run_in_threadpool(ledger.abandon if resp.status_code < 500 else ledger.unknown, key,
                                        scope=scope, token=tok)
            return resp
        return wrapped

    @app.get("/health")
    def health():
        return {"ok": True, "service": "concierge-hands"}

    def diff_since(rb: ReadBook, since: str, root: str) -> list:
        """`diff_trees(since, root)`, or a 400: a `since` that is not a root of this book (garbage, an unknown
        kuri, a leaf's kuri) is the caller's mistake, never a 500 (the #801 gate)."""
        if not str(since).startswith("blake3://"):
            raise _Refusal(400, "since is a root kuri (blake3://…) this book had")
        try:
            return diff_trees(rb.store(), since, root)
        except (ContentError, NotInTree, KeyError, ValueError, TypeError):
            raise _Refusal(400, "since is not a root of this book")

    def snapshot_at(rb: ReadBook, root: str) -> dict:
        """The context snapshot at `root`: from the cache, else the newest cached one PATCHED to it (only
        changed leaves re-read), else built whole. Cached either way."""
        with build_lock:
            have = cache.snapshot(rb.book_uuid, root)
            if have is not None:
                return have
            prev = cache.latest(rb.book_uuid)
            if prev is not None and prev.get("root"):
                snap, _ = bc.patch(prev, rb.store(), root, rb.unseal())
            else:
                snap = bc.snapshot(rb.store(), root, rb.unseal(), book=rb.book_uuid, channel=rb.channel)
            cache.put_snapshot(rb.book_uuid, root, snap)
            return snap

    @app.get("/context/{book}")
    def context(book: str, request: Request):
        authed(request)
        rb = book_of(book, request)
        root = rb.root()
        if not root:
            return JSONResponse(bc.snapshot(rb.store(), None, rb.unseal(), book=rb.book_uuid, channel=rb.channel),
                                headers=_NO_STORE)
        snap = snapshot_at(rb, root)
        since = request.query_params.get("since")
        if since:
            if since == root:
                body = {"format": bc.FORMAT, "book": rb.book_uuid, "root": root, "since": since, "changes": [],
                        "folders": {}, "removed_folders": []}
            else:
                prev = cache.snapshot(rb.book_uuid, since)
                if prev is not None:
                    _, changes = bc.patch(prev, rb.store(), root, rb.unseal())
                else:
                    changes = [{"path": c.path, "change": c.change,
                                "kuri": c.from_kuri if c.change == REMOVED else c.to_kuri,
                                **({"from_path": c.from_path} if c.from_path else {})}
                               for c in diff_since(rb, since, root)]
                body = bc.changes_view(snap, changes)
                body["since"] = since
            return JSONResponse(body, headers=_NO_STORE)
        return JSONResponse({**snap, "size": bc.size_report(snap)}, headers=_NO_STORE)

    @app.get("/environment/{book}")
    def environment(book: str, request: Request):
        authed(request)
        rb = book_of(book, request)
        root = rb.root()
        since = request.query_params.get("since")
        hdrs = {**_NO_STORE, "X-Mnem-Root": root or ""}
        if since and since != root and root:
            diff = diff_since(rb, since, root)
            changed = [c.path for c in diff if c.change in (ADDED, MODIFIED, RENAMED)]
            removed = [c.path for c in diff if c.change == REMOVED] + \
                      [c.from_path for c in diff if c.change == RENAMED and c.from_path]
            manifest, files, bad, skipped = bc.environment_files(rb.store(), root, rb.unseal(), only=changed)
            if bad:
                raise _Refusal(502, f"{len(bad)} file(s) of the environment could not be read")
            tar = bc.environment_tar(files, manifest=manifest, root=root, removed=removed, skipped=skipped)
            return Response(tar, media_type="application/gzip", headers=hdrs)
        if since and since == root:
            tar = bc.environment_tar({}, manifest={}, root=root)
            return Response(tar, media_type="application/gzip", headers=hdrs)
        tar = cache.environment(rb.book_uuid, root) if root else None
        if tar is None:
            manifest, files, bad, skipped = bc.environment_files(rb.store(), root, rb.unseal())
            if bad:
                raise _Refusal(502, f"{len(bad)} file(s) of the environment could not be read")
            tar = bc.environment_tar(files, manifest=manifest, root=root or "", skipped=skipped)
            if root:
                cache.put_environment(rb.book_uuid, root, tar)
        return Response(tar, media_type="application/gzip", headers=hdrs)

    # ---- the directory: the concierge's memory, the only book the hands write --------------------------

    @app.get("/directory/memory")
    def memory(request: Request):
        authed(request)
        q = request.query_params
        try:
            out = directory().book.read_memory(q["address"], subjects=q.getlist("subject"),
                                               skills=q.getlist("skill"))
        except (KeyError, ValueError) as e:
            raise _Refusal(400, f"bad request: {e}")
        return JSONResponse(out, headers=_NO_STORE)

    async def _body(request: Request) -> dict:
        authed(request)
        try:
            body = await request.json()
        except ValueError:
            raise _Refusal(400, "a JSON body is required")
        if not isinstance(body, dict):
            raise _Refusal(400, "a JSON object is required")
        return body

    def _write(fn, message: str):
        try:
            return directory().write(fn, now=_iso(clock()), message=message)
        except (KeyError, ValueError, TypeError) as e:
            raise _Refusal(400, f"refused: {e}")
        except RuntimeError as e:
            raise _Refusal(409, str(e))

    @app.post("/directory/note")
    async def note(request: Request):
        b = await _body(request)

        def fn(book, now):
            n = da.build_memory_note(b["address"], email_uuid=b["email_uuid"], received_at=b["received_at"],
                                     status=b.get("status", "processed"), subject=b.get("subject"),
                                     asked=b.get("asked"), did=b.get("did"), outputs=b.get("outputs") or (),
                                     environment=b.get("environment"),
                                     subjects_touched=b.get("subjects_touched") or (),
                                     decisions=b.get("decisions") or ())
            npath, ppath = book.note(n, now=now)
            return {"note": npath, "profile": ppath}
        out = _write(fn, f"directory: note {b.get('email_uuid')} for {str(b.get('address'))[:8]}…")
        return JSONResponse(out, status_code=201, headers=_NO_STORE)

    @app.post("/directory/profile")
    async def profile(request: Request):
        b = await _body(request)
        out = _write(lambda book, now: {"profile": book.update_profile(
            b["address"], now=now, summary=b.get("summary"), preferences=b.get("preferences"))},
            f"directory: profile of {str(b.get('address'))[:8]}…")
        return JSONResponse(out, status_code=201, headers=_NO_STORE)

    @app.post("/directory/subject")
    async def subject(request: Request):
        b = await _body(request)
        out = _write(lambda book, now: {"path": book.write_subject(
            b["address"], b["slug"], b["text"], one_liner=b.get("one_liner") or "", now=now)},
            f"directory: subject {b.get('slug')} for {str(b.get('address'))[:8]}…")
        return JSONResponse(out, status_code=201, headers=_NO_STORE)

    # ---- the sender's current context (C11): set by the HANDS, from the switch mail they read themselves ------
    #
    # The routine names the actant and the mail; the hands read the mail from the mailbox and set the context only
    # when it is not spam or trash, has ONE From, is authenticated for that From, the From is a CONFIRMED email of
    # that ACTIVE actant, and exactly one of the sender's OWN lines (never quoted text, a forwarded message or the
    # subject) reads `work on <name>` or `switch to <name>` naming one of that actant's environments. `set_at` is the
    # mail's received time: an older switch never replaces a newer one. A forward's From is the forwarder, so a
    # forward never switches the original sender; nobody is ever switched on someone else's behalf.

    SWITCH_LINE = re.compile(r"^(?:work on|switch to)\s+(\S(?:.*\S)?)$", re.IGNORECASE)

    @app.post("/directory/context")
    async def directory_context(request: Request):
        b = await _body(request)
        return await run_in_threadpool(_directory_context, b)

    def _directory_context(b: dict) -> JSONResponse:
        stray = set(b) - {"address", "gmail", "idempotency_key"}
        if stray:
            raise _Refusal(400, f"context takes address and gmail — not {sorted(stray)}")
        if reader is None or not mail_from:
            raise _Refusal(503, "the hands cannot read mail (no gmail.readonly reader configured)")
        address = b.get("address")
        if not isinstance(address, str) or not da.is_ss58(address):
            raise _Refusal(400, "address is an ss58")
        try:
            gmail = pf.valid_gmail_id(b.get("gmail"), "gmail")
        except (ValueError, TypeError) as e:
            raise _Refusal(400, f"refused: {e}")
        c = _read(gmail)
        tenant = da.normalize_email(mail_from).rsplit("@", 1)[1]
        if c["gmail_id"] != gmail:
            raise _Refusal(502, "gmail answered with a different message")
        if {"SPAM", "TRASH"} & set(c["labels"]):
            raise _Refusal(403, "a message in spam or trash switches nothing")
        if c["from_count"] != 1:
            raise _Refusal(403, "the message has no single sender")
        if not ma.authenticated(c["auth_headers"], c["from"], internal_domain=tenant):
            raise _Refusal(403, "the message is not authenticated for its From domain — its headers prove nothing")
        rec = _actant_record(address, da.normalize_email(c["from"]))
        text = _own_text(gmail).replace("\r\n", "\n")
        if _ODD_BREAKS.search(text) or _INVISIBLE.search(text):
            # a line break a reader splits differently (U+2028, a bare CR…) could lift a quoted line into an own one
            raise _Refusal(422, "the message's text carries line breaks or invisible characters: no switch is read")
        switches = [m.group(1) for m in (SWITCH_LINE.match(line) for line in ma.own_lines(text)) if m]
        if len(switches) != 1:
            raise _Refusal(422, "the sender's own lines carry no switch" if not switches
                           else "the sender's own lines carry more than one switch")
        env = da.find_environment(rec, switches[0])
        if env is None:
            # answered with the list, never acted on (C11 point 1)
            return JSONResponse({"detail": "that is not one of their projects", "changed": False,
                                 "projects": [da.environment_label(e) for e in rec.get("processing_environments") or []]},
                                status_code=422, headers=_NO_STORE)
        class _Unchanged(Exception):
            """An older (or the same) switch: nothing to commit."""

        def fn(book, now):
            got = book.set_context(address, env["project_id"], set_at=c["received"], set_by=f"gmail:{gmail}", now=now)
            if not got["changed"]:
                raise _Unchanged(got)
            return got
        try:
            out = _write(fn, f"directory: context of {address[:8]}… → {env['project_id']} (gmail:{gmail})")
        except _Unchanged as e:
            out = e.args[0]
        have = out.get("context") or {}
        return JSONResponse({"changed": out["changed"], "context": have.get("project_id"),
                             "label": next((da.environment_label(e) for e in rec.get("processing_environments") or []
                                            if e.get("project_id") == have.get("project_id")), None),
                             "set_at": have.get("set_at"), "set_by": have.get("set_by")},
                            status_code=201 if out["changed"] else 200, headers=_NO_STORE)

    # ---- the custodian's own concierge: the story so far, the conversations (content.custodian_memory) -

    def _int_q(request: Request, name: str, default: int, top: int) -> int:
        raw = request.query_params.get(name)
        if raw is None:
            return default
        if not re.fullmatch(r"[0-9]{1,6}", raw) or not 0 <= int(raw) <= top:
            raise _Refusal(400, f"{name} is an integer 0..{top}")
        return int(raw)

    @app.get("/custodian/context")
    def custodian_context(request: Request):
        authed(request)
        out = directory().book.custodian.context(stories=_int_q(request, "stories", 7, 60),
                                                 conversations=_int_q(request, "conversations", 10, 100))
        return JSONResponse(out, headers=_NO_STORE)

    @app.get("/custodian/digest")
    def custodian_digest(request: Request):
        """What happened since `since` (ISO 8601, at most 31 days back): every actant's memory notes, oldest
        first — the material of the morning story, never the mail bodies themselves."""
        authed(request)
        since = request.query_params.get("since", "")
        try:
            cm.parse_instant(since)
        except ValueError:
            raise _Refusal(400, "since is an ISO 8601 UTC instant (YYYY-MM-DDTHH:MM:SSZ)")
        limit = _int_q(request, "limit", 200, 500)
        today = _iso(clock())[:10]
        days = cm.days_between(since, today)
        if days and days[0] > since[:10]:            # clipped to the last 31 days: say from when, honestly
            since = days[0] + "T00:00:00Z"
        notes, truncated = directory().notes_since(since, today, limit=limit)
        return JSONResponse({"since": since, "until": _iso(clock()), "notes": notes, "truncated": truncated},
                            headers=_NO_STORE)

    @app.post("/custodian/story")
    async def custodian_story(request: Request):
        b = await _body(request)

        def fn(book, now):
            story = cm.build_story(day=b.get("date"), story=b.get("story"), summary=b.get("summary"),
                                   written_at=now, written_by=b.get("by"), questions=b.get("questions"),
                                   asks=b.get("asks"), threads=b.get("threads"), sources=b.get("sources"),
                                   mailed=b.get("mailed"))
            return {"story": book.custodian.write_story(story, now=now)}
        out = _write(fn, f"custodian: the story, {b.get('date')}")
        return JSONResponse(out, status_code=201, headers=_NO_STORE)

    # ---- the morning mail: at most once a day (docs/concierge-cloud-build-plan.md C9) ----------------------------
    # Rendered by the hands from the STORED chapter, to the notify address only. A mark in the status store, made by
    # an atomic create before the send, is the once: `mailing` (the outcome is not known yet, or never was — never
    # sent again; the custodian checks the inbox), then `mailed`. The chapter is re-filed with `mailed` after.
    MORNING_MARK = "custodian/morning/{}.json"
    MORNING_MARKER = "— mnem concierge · morning story · {}"

    def _morning_mark(day: str) -> Optional[dict]:
        have, _ = ledger.store.read(MORNING_MARK.format(day))
        return have

    def _morning_state(day: str, chapter: Optional[dict]) -> str:
        mark = _morning_mark(day)
        if (mark or {}).get("state") == "mailed" or (chapter or {}).get("mailed"):
            return "mailed"
        if (mark or {}).get("state") == "mailing":
            return "mailing"
        return "absent" if chapter is None else "written"

    def _morning_body(chapter: dict) -> str:
        out = [chapter["story"].strip(), ""]
        if chapter.get("questions"):
            out += ["Questions", *[f"- {q}" for q in chapter["questions"]], ""]
        if chapter.get("asks"):
            out += ["Waiting on you", *[f"- {a}" for a in chapter["asks"]], ""]
        out += ["Reply to this mail with anything you want me to work on.", "", MORNING_MARKER.format(chapter["date"])]
        return "\n".join(out)

    def _refile_mailed(chapter: dict, gmail: str) -> bool:
        def fn(book, now):
            story = cm.build_story(day=chapter["date"], story=chapter["story"], summary=chapter["summary"],
                                   written_at=chapter["written_at"], written_by=chapter.get("written_by"),
                                   questions=chapter.get("questions"), asks=chapter.get("asks"),
                                   threads=chapter.get("threads"), sources=chapter.get("sources"), mailed=gmail)
            return {"story": book.custodian.write_story(story, now=now)}
        try:
            _write(fn, f"custodian: the story, {chapter['date']}, mailed")
            return True
        except Exception:  # noqa: BLE001 — the mark says mailed; a later call re-files
            log.exception("custodian: the mailed chapter %s was not re-filed", chapter.get("date"))
            return False

    def _morning_mail(day: str) -> tuple:
        chapter = directory().book.custodian.story(day)
        if chapter is None:
            raise _Refusal(404, f"no chapter for {day} — file it first (POST /custodian/story)")
        name = MORNING_MARK.format(day)
        mark = _morning_mark(day)
        if mark is None and chapter.get("mailed"):          # mailed before the mark existed
            return 200, {"date": day, "state": "mailed", "mailed": chapter["mailed"], "sent": False}
        if mark is not None:
            if mark.get("state") == "mailed" and not chapter.get("mailed"):
                _refile_mailed(chapter, mark["gmail"])
            return 200, {"date": day, "state": mark.get("state"), "mailed": mark.get("gmail"), "sent": False}
        try:
            raw = build_message(sender=mail_from, to=notify, subject=_labelled(f"[concierge] Morning — {day}"),
                                body=_morning_body(chapter))
        except ValueError as e:
            raise _Refusal(400, f"refused: {e}")
        if not ledger.store.create(name, {"state": "mailing", "at": _iso(clock())}):
            mark = _morning_mark(day) or {}              # another caller is sending it: never a second send
            return 200, {"date": day, "state": mark.get("state"), "mailed": mark.get("gmail"), "sent": False}
        try:
            sent = mailer.send(raw)
        except Exception as e:  # noqa: BLE001 — the outcome is unknown: it stays `mailing`, never sent again
            log.warning("custodian: the morning mail for %s — outcome unknown (%s)", day, e)
            try:                                         # what failed, for the custodian who checks the inbox
                have, gen = ledger.store.read(name)
                ledger.store.replace(name, {**(have or {}), "error": f"{type(e).__name__}: {str(e)[:200]}"}, gen)
            except Exception:  # noqa: BLE001
                log.exception("custodian: the morning mark's error was not recorded")
            raise _Refusal(502, f"the morning mail's outcome is unknown; {day} stays 'mailing' and is not sent again")
        gmail = f"gmail:{sent.get('id') or 'unknown'}"       # it went; an unparsed answer still marks it mailed
        for _ in range(8):
            have, gen = ledger.store.read(name)
            done = {**(have or {}), "state": "mailed", "gmail": gmail, "mailed_at": _iso(clock())}
            if ledger.store.replace(name, done, gen):
                break
        refiled = _refile_mailed(chapter, gmail)
        return 201, {"date": day, "state": "mailed", "mailed": gmail, "sent": True, "refiled": refiled}

    @app.post("/custodian/story/mail")
    async def custodian_story_mail(request: Request):
        b = await _body(request)
        if set(b) != {"date"} or not isinstance(b["date"], str):
            raise _Refusal(400, "the body is {date}")
        try:
            cm.story_path(b["date"])
        except ValueError as e:
            raise _Refusal(400, f"refused: {e}")
        if mailer is None:
            raise _Refusal(503, "the hands have no mailer")
        status_code, out = await run_in_threadpool(_morning_mail, b["date"])
        return JSONResponse(out, status_code=status_code, headers=_NO_STORE)

    @app.post("/custodian/conversation")
    async def custodian_conversation(request: Request):
        b = await _body(request)

        def fn(book, now):
            conv = cm.build_conversation(at=b.get("at") or now, channel=b.get("channel"), summary=b.get("summary"),
                                         by=b.get("by"), decisions=b.get("decisions"), asks=b.get("asks"),
                                         follow_ups=b.get("follow_ups"), thread=b.get("thread"))
            return {"conversation": book.custodian.write_conversation(conv, now=now)}
        out = _write(fn, f"custodian: a {b.get('channel')} conversation")
        return JSONResponse(out, status_code=201, headers=_NO_STORE)

    # ---- outbound mail: the one send the keyless routine cannot make ---------------------------------

    def _thread_id(value, name: str = "thread_id") -> Optional[str]:
        """A Gmail thread id (hex, 6–32 characters), None for None, or a 400."""
        if value is not None and not (isinstance(value, str) and re.fullmatch(r"[0-9a-fA-F]{6,32}", value)):
            raise _Refusal(400, f"{name} is a Gmail thread id")
        return value

    def _one_address(to, name: str = "to") -> str:
        if not isinstance(to, str) or any(c in to for c in ",;<>\r\n"):
            raise _Refusal(400, f"{name} is exactly one plain address")
        try:
            return da.normalize_email(to)
        except ValueError:
            raise _Refusal(400, f"{name} is not an email address")

    def _actant_record(address, key: str) -> dict:
        """The ACTIVE actant `address`, if `key` is one of its CONFIRMED emails, else a refusal."""
        if not address:
            raise _Refusal(403, "name the actant it is about (address)")
        if not da.is_ss58(str(address)):
            raise _Refusal(400, "address is an ss58")
        rec = directory().book.active_actant(str(address))
        if not rec or key not in (rec.get("emails") or []):
            raise _Refusal(403, "that address is not a confirmed email of this actant")
        return rec

    def _actant_email(address, key: str) -> str:
        _actant_record(address, key)
        return key

    def _recipient(b: dict) -> str:
        """The ONE address this mail may go to, or a refusal. The caller names the recipient; the hands
        decide whether it is allowed: the tenant's notify address, a finance contact of the residents settings,
        a confirmed email of the ACTIVE resident the mail is about (`resident`), or a confirmed email of the active
        actant the mail is about (never a pending one, never a retired actant or resident, never a third party). A
        pending address is mailed ONLY by `POST /residents/invite` — once, never through here."""
        key = _one_address(b.get("to"))
        if key == notify_key:
            return key
        if b.get("resident") is not None:
            if b.get("address") is not None or b.get("project") is not None:
                raise _Refusal(400, "a mail is about one actant, one resident or one project")
            return _resident_email(b.get("resident"), key)
        if b.get("address") is None and b.get("project") is None and _finance_contact(key):
            return key
        if b.get("address") is None and b.get("project") is not None:
            return _contact_recipient(b, key)
        return _actant_email(b.get("address"), key)

    def _resident_email(resident_id, key: str) -> str:
        """`key`, if it is a CONFIRMED email of the ACTIVE resident `resident_id`, else a refusal."""
        if not isinstance(resident_id, str) or not rs.RESIDENT_ID_RE.fullmatch(resident_id):
            raise _Refusal(400, "resident is a resident id (res-<12 hex>)")
        rec = directory().book.resident_by_email(key)
        if not rec or rec.get("resident_id") != resident_id:
            raise _Refusal(403, "that address is not a confirmed email of this resident")
        return key

    def _finance_contact(key: str) -> bool:
        """Whether `key` is one of the CURRENT settings' finance contacts (an unreadable record names none)."""
        try:
            return key in directory().book.residents_settings()["finance_contacts"]
        except Exception:  # noqa: BLE001 — the gate fails closed
            log.exception("residents: the settings could not be read for the recipient gate")
            return False

    def _contact_recipient(b: dict, key: str) -> str:
        """A contact of THE project the mail is about, on a thread that is that project's or nobody's yet — a
        thread of another project never reaches them (Part 11 Z4)."""
        _projects_on()
        row = _row(b.get("project"))
        ov = _overview(_hand(row).record, row)
        if key not in {c["email"] for c in _contacts(ov)}:
            raise _Refusal(403, "that address is not a contact of this project")
        if ov.get("status") == "closed":
            raise _Refusal(403, "the project is closed: its contacts are not mailed")
        thread = b.get("thread_id")
        if b.get("in_reply_to") is not None and thread is None:
            # a reply header alone would thread it, in their client, under a message the pin cannot see
            raise _Refusal(400, "a contact's reply names its thread_id")
        if _thread_id(thread) is not None:
            pinned = _pin(thread)
            if pinned is not None and pinned != row["project_id"]:
                raise _Refusal(403, "that thread is another project's: its contacts are not this one's")
        return key

    def _contact_send_slot(key: str, *, kind: str = "contacts", limit: Optional[int] = None) -> None:
        """At most CONTACT_SENDS_PER_DAY mails a day to one contact (or `limit` to one recipient of `kind`:
        residents and finance contacts, RESIDENT_SENDS_PER_DAY), counted in the status store (durable across
        restarts and instances, unlike the hourly cap)."""
        import hashlib
        limit = CONTACT_SENDS_PER_DAY if limit is None else limit
        name = f"sends/{kind}/{_iso(clock())[:10]}/{hashlib.sha256(key.encode('utf-8')).hexdigest()[:32]}.json"
        for _ in range(8):
            if ledger.store.create(name, {"count": 1}):
                return
            have, gen = ledger.store.read(name)
            n = int((have or {}).get("count") or 0)
            if n >= limit:
                raise _Refusal(429, f"that recipient has had {n} mails today")
            if ledger.store.replace(name, {"count": n + 1}, gen):
                return
        raise _Refusal(409, "the recipient's send count kept moving — try again")

    # ---- the footer (C11 point 2): appended BY THE HANDS, from the directory record, to the actant only ---------

    MARKER_FORMS = ("— mnem concierge ·",)
    # the marker as an HTML part may spell it: the dash and the dot as characters or as any entity
    HTML_MARKER = re.compile(r"(?:—|&mdash;|&#8212;|&#x2014;)\s*mnem concierge\s*(?:·|&middot;|&#183;|&#xb7;)",
                             re.IGNORECASE)
    FOOTER_ROOM = 4000                                   # what a footer may add on top of the run's MAX_BODY

    def _footer(b: dict, to: str) -> Optional[str]:
        """The footer for this mail, or None. Only on a mail to a CONFIRMED email of the actant `address` (never
        `notify`, never a contact, never a question to the custodian), only when they have more than one
        environment. `context` must be one of theirs; the names are listed only when `about_gmail` — the message
        this answers — has the actant's own emails and the tenant mailbox alone on it (a reply-all would quote the
        list to everyone else on the thread)."""
        ctx, about = b.get("context"), b.get("about_gmail")
        if ctx is None and about is None:
            if to == notify_key or b.get("address") is None:
                return None
        elif to == notify_key or b.get("address") is None \
                or b.get("asks_confirmation") is not None or b.get("asks_project_for") is not None:
            raise _Refusal(400, "context and about_gmail belong to a mail to the actant themselves")
        rec = _actant_record(b.get("address"), to)
        envs = rec.get("processing_environments") or []
        if ctx is not None and (not isinstance(ctx, str) or ctx not in {e.get("project_id") for e in envs}):
            raise _Refusal(400, "context is one of the actant's own projects")
        if about is not None:
            try:
                pf.valid_gmail_id(about, "about_gmail")
            except (ValueError, TypeError) as e:
                raise _Refusal(400, f"refused: {e}")
        if len(envs) < 2:
            return None
        labels = [_plain(da.environment_label(e), da.LABEL_CHARS) for e in envs]
        if _two_party(about, rec, b.get("thread_id")):
            listed = ", ".join(labels[:-1]) + " and " + labels[-1]
            this = next((lab for e, lab in zip(envs, labels) if e.get("project_id") == ctx), None)
            return (f"You can work with {len(envs)} projects here: {listed}."
                    + (f" This reply was about {this}." if this else "")
                    + ' To switch, reply with the line "work on <name>", or ask me "what are my projects?".')
        return f'You can work with {len(envs)} projects here; ask me "what are my projects?".'

    def _two_party(about, rec: dict, thread_id) -> bool:
        """Whether the message this mail answers has the actant's own emails and the tenant mailbox alone on it —
        read from the mailbox, never from the routine. Anything unreadable is NOT two-party."""
        if about is None or thread_id is None or reader is None or not mail_from:
            return False                                 # names need the message AND the thread this reply joins
        try:
            m = ma.parse(reader.message(about))
        except ma.ReadError:
            return False
        if m["gmail_id"] != about or m["from_count"] != 1 or m["thread_id"] != thread_id:
            return False
        everyone = _norm([m["from"]] + m["to"] + m["cc"])
        mine = set(rec.get("emails") or [])
        return bool(everyone & mine) and everyone <= mine | {da.normalize_email(mail_from)}

    def _place_footer(body: str, html: Optional[str], footer: str) -> tuple:
        """The footer above a closing marker line (`— mnem concierge · …`, which stays the LAST line), else at the
        end; in the plain part and, escaped, in the HTML part."""
        import html as _html
        lines = body.replace("\r\n", "\n").rstrip("\n").split("\n")
        last = max((i for i, line in enumerate(lines) if line.strip()), default=None)
        if last is not None and lines[last].strip().startswith(MARKER_FORMS[0]):
            body = "\n".join(lines[:last]).rstrip("\n") + "\n\n" + footer + "\n\n" + "\n".join(lines[last:]) + "\n"
        else:
            body = "\n".join(lines) + "\n\n" + footer + "\n"
        if html is not None:
            safe = _html.escape(footer)
            hits = list(HTML_MARKER.finditer(html))
            at = hits[-1].start() if hits else -1
            if at >= 0:
                html = html[:at] + safe + "<br><br>" + html[at:]
            elif "</body>" in html.lower():
                at = html.lower().rfind("</body>")
                html = html[:at] + f"<p>{safe}</p>" + html[at:]
            else:
                html = html + f"<p>{safe}</p>"
        return body, html

    @app.post("/mail/reply")
    @idempotent
    async def mail_reply(request: Request):
        b = await _body(request)
        if mailer is None:
            raise _Refusal(503, "mail is not configured on these hands")
        if (b.get("context") is not None or b.get("about_gmail") is not None) and (
                b.get("address") is None or _one_address(b.get("to")) == notify_key
                or b.get("asks_confirmation") is not None or b.get("asks_project_for") is not None):
            # the footer goes to the actant themselves: never notify, a contact, or a question (C11 point 2)
            raise _Refusal(400, "context and about_gmail belong to a mail to the actant themselves")
        to = await run_in_threadpool(_recipient, b)
        contact = to != notify_key and b.get("address") is None and b.get("project") is not None
        asks = b.get("asks_project_for")
        conf = b.get("asks_confirmation")
        conf_record = None
        if asks is not None and conf is not None:
            raise _Refusal(400, "one question per mail")
        if conf is not None:
            if to != notify_key:
                raise _Refusal(400, "a confirmation is asked of the custodian only")
            if b.get("html") is not None or b.get("thread_id") is not None or b.get("in_reply_to") is not None:
                raise _Refusal(400, "a confirmation is plain text in a thread of its own")
            if not isinstance(b.get("body"), str):
                raise _Refusal(400, "body is text")
            context = b["body"].replace("\r\n", "\n")[:MAX_QUESTION_CONTEXT]
            if CONFIRM_MARK.lower() in context.lower() or QUESTION_MARK.lower() in context.lower() \
                    or BATCH_MARK.lower() in context.lower() or COMMAND_SHAPE.search(context) \
                    or _INVISIBLE.search(context) or _ODD_BREAKS.search(context):
                raise _Refusal(400, "the question's context may not imitate the hands' block or carry a command line")
            subject, block, conf_record = await run_in_threadpool(_confirm_question, b, conf)
            b = {**b, "subject": subject, "body": block + context}
        if asks is not None:
            # the which-project question (P4): recorded against the thread it is sent in, so the custodian's
            # answer in THAT thread — and only there — can vouch for the message it asks about (the #819 gate).
            # `{items: [...]}` asks about up to ten messages at once, numbered (Part 11 R2b)
            if to != notify_key or not isinstance(asks, dict):
                raise _Refusal(400, "asks_project_for is the custodian's which-project question {message_id, "
                                    "candidates} or {items: [{message_id, candidates}, …]}")
            batched = "items" in asks
            try:
                if batched:
                    if set(asks) != {"items"}:
                        raise ValueError("a batched question is {items} alone")
                    listed = asks.get("items")
                    if not isinstance(listed, list) or not 1 <= len(listed) <= WHICH_BATCH:
                        raise ValueError(f"items is a list of 1–{WHICH_BATCH} {{message_id, candidates}}")
                else:
                    listed = [asks]
                items = []
                for n, it in enumerate(listed, 1):
                    if not isinstance(it, dict):
                        raise ValueError("an item is {message_id, candidates}")
                    where = f"asks_project_for.items[{n}]" if batched else "asks_project_for"
                    mid = pf.valid_gmail_id(it.get("message_id"), f"{where}.message_id")
                    cands = it.get("candidates")
                    if not isinstance(cands, list) or not 1 <= len(cands) <= 10:
                        raise ValueError("candidates is a list of 1–10 project ids")
                    items.append({"n": n, "message_id": mid, "candidates": [pf.valid_project_id(c) for c in cands]})
                if len({x["message_id"] for x in items}) != len(items):
                    raise ValueError("a question asks about each message once")
            except (ValueError, TypeError) as e:
                raise _Refusal(400, f"refused: {e}")
            # what he reads is what he confirms: the HANDS describe the message from the mailbox itself, in plain
            # text only, in a thread of its own (one question per thread) — the routine's words are context, never
            # the identification (the #819 gate, round 5)
            if b.get("html") is not None or b.get("thread_id") is not None or b.get("in_reply_to") is not None:
                raise _Refusal(400, "a which-project question is plain text in a thread of its own")
            if reader is None:
                raise _Refusal(503, "the hands cannot read mail to describe the message (no reader configured)")
            abouts = []
            for it in items:
                try:
                    about = ma.parse(await run_in_threadpool(reader.message, it["message_id"]))   # never on the loop
                except ma.NotFound:
                    raise _Refusal(404, f"no such message in the tenant mailbox: {it['message_id']}")
                except ma.ReadError as e:
                    raise _Refusal(502, f"the message could not be read: {e}")
                if about["gmail_id"] != it["message_id"]:
                    raise _Refusal(502, "gmail answered with a different message")
                abouts.append(about)
            if not isinstance(b.get("body"), str):
                raise _Refusal(400, "body is text")
            context = b["body"].replace("\r\n", "\n")[:MAX_QUESTION_CONTEXT]
            # the routine's context may not imitate the hands' block or carry a reply line of its own, nor hide
            # text with invisible or direction-changing characters (the #819 gate, round 6)
            if QUESTION_MARK.lower() in context.lower() or CONFIRM_MARK.lower() in context.lower() \
                    or BATCH_MARK.lower() in context.lower() or COMMAND_SHAPE.search(context) \
                    or _INVISIBLE.search(context) or _ODD_BREAKS.search(context):
                raise _Refusal(400, "the question's context may not imitate the hands' description or carry a "
                                    "reply line")

            def facts(about, it, indent=""):
                return (f"{indent}From: {_plain(about['from'] or '(several senders)', 200)}\n"
                        f"{indent}Subject: {_plain(about['subject'] or '(no subject)', 160)}\n"
                        f"{indent}Received: {about['received']}\n"
                        f"{indent}Gmail id: {it['message_id']} (thread {about['thread_id']})\n"
                        f"{indent}Attachments: {len(about['attachments'])}\n")

            if not batched:
                about, it = abouts[0], items[0]
                real_from = _plain(about["from"] or "(several senders)", 200)
                real_subject = _plain(about["subject"] or "(no subject)", 160)
                block = (f"{QUESTION_MARK}\n" + facts(about, it) + "\n"
                         "To file it, reply with exactly one line — nothing else on it:\n"
                         + "".join(f"  file {c}\n" for c in it["candidates"])
                         + "Anything else leaves it unfiled.\n\n"
                         "— the concierge's note —\n")
                subject = f"[concierge] which project? — {real_subject} (from {real_from})"
            else:
                block = (f"{BATCH_MARK}\n\n"
                         + "".join(f"{it['n']}.\n" + facts(about, it, "   ")
                                   + "".join(f"     {it['n']} file {c}\n" for c in it["candidates"]) + "\n"
                                   for about, it in zip(abouts, items))
                         + "To file them, reply with one line per message you file, exactly as written above —\n"
                           "nothing else. Any other line (a signature included) voids the whole reply; a message\n"
                           "you leave out stays unfiled.\n\n"
                           "— the concierge's note —\n")
                subject = f"[concierge] which project? — {len(items)} message{'s' if len(items) > 1 else ''}"
            # the hands write the SUBJECT and put their block FIRST: what he reads first is the mailbox's truth
            b = {**b, "subject": subject[:MAX_SUBJECT_Q], "body": block + context}
        thread_id = _thread_id(b.get("thread_id"))
        footer = await run_in_threadpool(_footer, b, to)
        limit = MAX_BODY
        if footer is not None:
            # MAX_BODY is the RUN's body; the footer rides on top of it
            if not isinstance(b.get("body"), str) or len(b["body"]) > MAX_BODY \
                    or (isinstance(b.get("html"), str) and len(b["html"]) > MAX_BODY):
                raise _Refusal(400, f"refused: the body is text of at most {MAX_BODY} characters")
            if b.get("html") is not None and not isinstance(b.get("html"), str):
                raise _Refusal(400, "refused: html is text")
            body, html = _place_footer(b["body"], b.get("html"), footer)
            b, limit = {**b, "body": body, "html": html}, MAX_BODY + FOOTER_ROOM
        try:
            raw = build_message(sender=mail_from, to=to, subject=_labelled(b.get("subject")), body=b.get("body"),
                                html=b.get("html"), in_reply_to=b.get("in_reply_to"), limit=limit)
        except ValueError as e:
            raise _Refusal(400, f"refused: {e}")
        # a cap per recipient: even a prompt-injected routine cannot turn the tenant mailbox into a firehose
        # at one person (the review gate of #802)
        now = clock()
        with send_lock:
            recent = [t for t in sends.get(to, ()) if now - t < 3600]
            if len(recent) >= MAIL_PER_RECIPIENT_PER_HOUR:
                raise _Refusal(429, f"{to} has had {len(recent)} mails in the last hour")
            sends[to] = recent + [now]
        if contact:
            await run_in_threadpool(_contact_send_slot, to)
        elif to != notify_key and b.get("address") is None:
            # a resident or a finance contact (R2): the same durable daily cap, on its own count
            await run_in_threadpool(functools.partial(_contact_send_slot, to, kind="residents",
                                                      limit=RESIDENT_SENDS_PER_DAY))
        asker = (conf_record or {}).get("asker")
        ask_token = secrets.token_hex(8)
        if asker:
            await run_in_threadpool(_ask_slot, asker, ask_token)
        try:
            sent = await run_in_threadpool(mailer.send, raw, thread_id=thread_id)
        except MailError as e:
            log.warning("mail: not sent to %s (%s)", to, e)
            if asker:
                await run_in_threadpool(_ask_settle, asker, ask_token)
            raise _Refusal(502, str(e))
        except BaseException:
            if asker:
                await run_in_threadpool(_ask_settle, asker, ask_token)
            raise
        log.info("mail: sent %s to %s in thread %s", sent.get("id"), to, sent.get("thread_id"))
        if conf_record is not None and sent.get("thread_id"):
            item = {**conf_record, "asked_at": clock(), "question_gmail": sent.get("id"), "consumed": None,
                    "claim": None}
            if not await run_in_threadpool(_record_question, sent["thread_id"], item):
                sent = {**sent, "question_recorded": False}
            sent = {**sent, "command": conf_record["command"]}
        if asker:
            # AFTER the question is recorded: the mail went, so settling never raises (a stuck reservation lapses)
            await run_in_threadpool(_ask_settle, asker, ask_token, sent.get("thread_id"), conf_record["qid"])
        if asks is not None and sent.get("thread_id"):
            # EVERY question of the thread is kept (a re-ask never rewrites what an earlier answer answered)
            item = ({"batch": items} if batched else
                    {"message_id": items[0]["message_id"], "candidates": items[0]["candidates"]})
            item = {**item, "asked_at": clock(), "question_gmail": sent.get("id")}
            name = f"questions/{sent['thread_id']}.json"
            recorded = False
            try:
                for _ in range(5):
                    if ledger.store.create(name, {"question_thread": sent["thread_id"], "questions": [item]}):
                        recorded = True
                        break
                    have, gen = ledger.store.read(name)
                    qs = list((have or {}).get("questions") or [])[-19:] + [item]
                    if ledger.store.replace(name, {**(have or {}), "questions": qs}, gen):
                        recorded = True
                        break
            except Exception:  # noqa: BLE001 — the mail went: say the question is unrecorded, never a 500
                log.exception("mail: the question in %s was not recorded", sent.get("thread_id"))
            if not recorded:
                sent = {**sent, "question_recorded": False}
        return JSONResponse(sent, status_code=201, headers=_NO_STORE)

    # ---- the mailbox: read, label and draft as the tenant mailbox (CONCIERGE_MAIL_BOX; mail_box.py) -----------
    # so a tenant's routine needs no Gmail connector. Each route is narrow: a FIXED inbox query; a thread's text
    # part and the archive's own authentication verdict; labels under directory/ (and UNREAD removed); a DRAFT,
    # never a send, to exactly the recipients /mail/reply allows.

    label_ids: dict = {}                                 # label name → Gmail label id (a label is never renamed here)
    label_lock = threading.Lock()

    def _box_on() -> "mb.Box":
        if box is None or not mail_from:
            raise _Refusal(503, "the hands do not work the mailbox (CONCIERGE_MAIL_BOX is unset)")
        return box

    def _boxed(fn, *a, **k):
        try:
            return fn(*a, **k)
        except mb.Warming as e:
            raise _Refusal(503, f"warming the mailbox index — retry shortly ({e})")
        except ma.NotFound:
            raise _Refusal(404, "the mailbox has no such thread or message")
        except ma.ReadError as e:
            raise _Refusal(502, f"the mailbox could not be worked: {e}")

    def _page(request: Request) -> tuple:
        """`(limit, cursor)` of a thread list: limit 1–50 (default 20); cursor the `next` of the page before."""
        limit = _int_q(request, "limit", mb.PAGE_DEFAULT, mb.PAGE_MAX)
        if limit < 1:
            raise _Refusal(400, f"limit is an integer 1..{mb.PAGE_MAX}")
        try:
            return limit, mb.parse_cursor(request.query_params.get("cursor"))
        except ValueError as e:
            raise _Refusal(400, f"refused: {e}")

    @app.get("/mail/inbox")
    async def mail_inbox(request: Request):
        authed(request)
        b = _box_on()
        limit, cursor = _page(request)
        query = mb.INBOX_NO_ALERTS_QUERY if await run_in_threadpool(_press_subjects) else mb.INBOX_QUERY
        out = await run_in_threadpool(_boxed, mb.thread_rows, b, query, limit, cursor)
        return JSONResponse(out, headers=_NO_STORE)

    def _search(b: "mb.Box", query: Optional[str], label: Optional[str], limit: int, cursor) -> dict:
        if label is None:
            return mb.thread_rows(b, query, limit, cursor)
        label_id = _label_id(b, label, False)
        if label_id is None:                             # not made yet: nothing carries it
            return {"threads": [], "next": None, "truncated": False}
        return mb.thread_rows(b, None, limit, cursor, label_id=label_id)

    @app.get("/mail/search")
    async def mail_search(request: Request):
        """A NAMED search (`kind`), each a fixed query or one exact label (`mail_box.SEARCHES`, `LABEL_SEARCHES`): the
        caller never writes a query."""
        authed(request)
        b = _box_on()
        try:
            query, label = mb.search_query(request.query_params.get("kind"), request.query_params.get("since"))
        except ValueError as e:
            raise _Refusal(400, f"refused: {e}")
        limit, cursor = _page(request)
        out = await run_in_threadpool(_boxed, _search, b, query, label, limit, cursor)
        return JSONResponse(out, headers=_NO_STORE)

    def _label_names(b: "mb.Box") -> dict:
        """label id → name, from one listing (a system label's id is its name); the cache learns the directory ones."""
        names = {str(x.get("id")): str(x.get("name")) for x in b.labels()}
        with label_lock:
            label_ids.update({n: i for i, n in names.items() if n.startswith(mb.LABEL_PREFIX)})
        return names

    @app.get("/mail/thread/{thread_id}")
    async def mail_thread(thread_id: str, request: Request):
        authed(request)
        b = _box_on()
        _thread_id(thread_id)
        got = await run_in_threadpool(_boxed, functools.partial(b.thread, thread_id, full=True))
        if str(got.get("id") or "") != thread_id:
            raise _Refusal(502, "gmail answered with a different thread")
        names = await run_in_threadpool(_boxed, _label_names, b)
        domain = da.normalize_email(mail_from).rsplit("@", 1)[1]
        return JSONResponse(mb.thread_view(got, domain, names), headers=_NO_STORE)

    def _label_id(b: "mb.Box", name: str, create: bool) -> Optional[str]:
        """The Gmail id of label `name` (system labels are their own id), from the cache, a fresh listing, or —
        `create` — made now. Gmail compares label names without case: a label that differs only by case IS this
        label. None when it does not exist and is not to be made."""
        if name == "UNREAD":
            return name
        with label_lock:
            if name in label_ids:
                return label_ids[name]

        def same(rows) -> Optional[str]:
            exact = next((str(x.get("id")) for x in rows if str(x.get("name")) == name), None)
            return exact or next((str(x.get("id")) for x in rows
                                  if str(x.get("name")).casefold() == name.casefold()), None)
        rows = b.labels()
        got = same(rows)
        if got is None and create:
            try:
                got = str(b.create_label(name).get("id"))
            except mb.Conflict:                          # made meanwhile, or by another case: list again
                got = same(b.labels())
        if got is not None and got != "None":
            with label_lock:
                label_ids[name] = got
            return got
        return None

    def _relabel(b: "mb.Box", kind: str, target: str, add: list, remove: list) -> dict:
        """Only what CHANGES: a label added where a message lacks it, removed where one carries it. An unknown
        message or thread is a 404 (NotFound) before any label is made."""
        sets = b.label_sets(kind, target)
        if not sets:
            raise ma.NotFound("no such message or thread")
        add_ids = {n: _label_id(b, n, True) for n in add}
        if None in add_ids.values():
            raise ma.ReadError("a label could not be made")
        rem_ids = {n: i for n, i in ((n, _label_id(b, n, False)) for n in remove) if i is not None}
        added = [n for n, i in add_ids.items() if any(i not in have for have in sets)]
        removed = [n for n, i in rem_ids.items() if any(i in have for have in sets)]
        if added or removed:
            try:
                b.modify(kind, target, [add_ids[n] for n in added], [rem_ids[n] for n in removed])
            except ma.ReadError:
                with label_lock:                         # a label deleted in Gmail leaves a stale id: list afresh
                    label_ids.clear()
                raise
        return {"added": added, "removed": removed}

    @app.post("/mail/labels")
    async def mail_labels(request: Request):
        b = await _body(request)
        bx = _box_on()
        if (b.get("gmail_id") is None) == (b.get("thread_id") is None):
            raise _Refusal(422, "name one gmail_id or one thread_id")
        add, remove = b.get("add", []), b.get("remove", [])
        if not isinstance(add, list) or not isinstance(remove, list) or not add and not remove \
                or len(add) > mb.MAX_LABELS_A_CALL or len(remove) > mb.MAX_LABELS_A_CALL:
            raise _Refusal(422, f"add and remove are lists of at most {mb.MAX_LABELS_A_CALL} label names, "
                                "not both empty")
        if b.get("gmail_id") is not None:
            try:
                kind, target = "messages", pf.valid_gmail_id(b.get("gmail_id"), "gmail_id")
            except (ValueError, TypeError) as e:
                raise _Refusal(400, f"refused: {e}")
        else:
            kind, target = "threads", _thread_id(b.get("thread_id"))
        try:
            add = list(dict.fromkeys(mb.label_to_add(n) for n in add))
            remove = list(dict.fromkeys(mb.label_to_remove(n) for n in remove))
            if set(add) & set(remove):
                raise ValueError("a label is added or removed, not both")
        except (ValueError, TypeError) as e:
            raise _Refusal(422, f"refused: {e}")
        out = await run_in_threadpool(_boxed, _relabel, bx, kind, target, add, remove)
        key = "gmail_id" if kind == "messages" else "thread_id"
        return JSONResponse({key: target, **out}, headers=_NO_STORE)

    def _draft_recipient(b: dict) -> str:
        """/mail/reply's own walls for its two plain cases: the notify address, or a CONFIRMED email of the ACTIVE
        actant `address` — never a pending email, a retired actant, another actant's email or a third party."""
        key = _one_address(b.get("to"))
        if key == notify_key:
            return key
        return _actant_email(b.get("address"), key)

    @app.post("/mail/draft")
    @idempotent
    async def mail_draft(request: Request):
        b = await _body(request)
        bx = _box_on()
        to = await run_in_threadpool(_draft_recipient, b)
        thread_id = _thread_id(b.get("thread_id"))
        try:
            raw = build_message(sender=mail_from, to=to, subject=_labelled(b.get("subject")), body=b.get("body"),
                                in_reply_to=b.get("in_reply_to"))
        except ValueError as e:
            raise _Refusal(400, f"refused: {e}")
        got = await run_in_threadpool(_boxed, bx.create_draft, raw, thread_id)
        msg = got.get("message") or {}
        log.info("mail: drafted %s to %s in thread %s", got.get("id"), to, msg.get("threadId"))
        return JSONResponse({"draft_id": got.get("id"), "message_id": msg.get("id"),
                             "thread_id": msg.get("threadId") or thread_id}, status_code=201, headers=_NO_STORE)

    # ---- drive links: minted here so the routine needs no drive token of its own ---------------------

    def _line(b: dict, name: str, limit: int) -> Optional[str]:
        v = b.get(name)
        if v is None:
            return None
        if not isinstance(v, str) or len(v) > limit or re.search(r"[\x00-\x1f\x7f]", v):
            raise _Refusal(400, f"{name} is one line of at most {limit} characters")
        return v

    def _served(book: str, channel: int) -> None:
        """Only a book the hands serve (never the directory) — the allowlist itself, no clone on the event loop. A team
        book (Part 8) is served too: a project's links open in its folder there."""
        if (book, channel) in teams:
            return
        served = getattr(opener, "allowed", None)
        if served is not None:
            if (book, channel) not in served:
                raise _Refusal(404, "the hands do not serve that book")
        else:
            try:
                opener(book, channel)
            except (KeyError, ValueError, TypeError):
                raise _Refusal(404, "the hands do not serve that book")

    # `/projects/<what>/<YYYY-MM>/<DD>` below the concierge's folder: a url-friendly slug, a real month and day
    _CONCIERGE_PATH = re.compile(r"/projects/[a-z0-9]+(?:[._-][a-z0-9]+)*/[0-9]{4}-(?:0[1-9]|1[0-2])/"
                                 r"(?:0[1-9]|[12][0-9]|3[01])")

    def _environments_in(rec: dict, book: str, channel: int) -> tuple:
        """`(is_databook, bases)` for `book` among this actant's environments, or a 403 when it is none of them: a
        databook's ONE concierge folder from `concierge_folders` (no folder → no base), a team book's
        `<project folder>/uploads/concierge` for EACH of the actant's projects there."""
        databook, bases = False, []
        for e in rec.get("processing_environments") or []:
            if not isinstance(e, dict):
                continue
            db, tb = e.get("databook") or {}, e.get("book") or {}
            if (str(db.get("uuid")), int(db.get("channel") or 0)) == (book, channel):
                databook = True
                if (concierge_folders or {}).get((book, channel)):
                    bases.append(concierge_folders[(book, channel)])
            elif e.get("folder") and (str(tb.get("uuid")), int(tb.get("channel") or 0)) == (book, channel):
                bases.append(str(e["folder"]).rstrip("/") + "/uploads/concierge")
        if not databook and not bases:
            raise _Refusal(403, "that book is not one of this actant's environments")
        return databook, bases

    @app.post("/drive/links")
    @idempotent
    async def drive_link(request: Request):
        b = await _body(request)
        if drive is None:
            raise _Refusal(503, "the drive is not configured on these hands")
        try:
            book, channel = str(b["book"]), int(b["channel"])
        except (KeyError, ValueError, TypeError):
            raise _Refusal(400, "book and channel are required")
        _served(book, channel)
        mode = b.get("mode")
        if mode not in ("upload", "read"):
            raise _Refusal(400, "mode is upload or read")
        ttl = b.get("ttl_days", 30)
        if ttl not in (1, 30, 90) or isinstance(ttl, bool):
            raise _Refusal(400, "ttl_days is 1, 30 or 90")
        path = b.get("path")
        if not isinstance(path, str) or not path.startswith("/") or len(path) > 512 \
                or re.search(r"[\x00-\x1f\x7f\\]", path):
            raise _Refusal(400, "path is an absolute folder path")
        parts = [p for p in path.split("/") if p]
        if any(p in (".", "..") or p.startswith(".") for p in parts):
            raise _Refusal(400, "a link never opens a dot-folder or climbs out of its path")
        # the link is for an actant the directory vouches for: `for` is a confirmed email of `address`
        recipient = _one_address(b.get("for"), "for")
        rec = _actant_record(b.get("address"), recipient)
        # and only into the databook of one of THIS actant's own processing environments (the #802 gate) — or,
        # for a project in a team book, that project's book
        databook, bases = _environments_in(rec, book, channel)
        if mode == "read" and (not databook or (book, channel) in teams):
            # a team book holds many projects: a read link there would open another project's folder — a read link
            # goes only into the actant's own databook
            raise _Refusal(403, "read links are never issued into a team book")
        if mode == "upload":
            # every upload link opens in the concierge's OWN folder, never a person's (plan C8, F2)
            if not bases:
                raise _Refusal(403, "no concierge folder is set for that book, so it gets no upload link")
            joined = "/" + "/".join(parts)
            if not any(joined.startswith(b0 + "/") and _CONCIERGE_PATH.fullmatch(joined[len(b0):]) for b0 in bases):
                raise _Refusal(403, f"an upload link opens only at {bases[0]}/projects/<what>/<YYYY-MM>/<DD> — "
                                    "the concierge's own folder, never a person's")
        actant = str(b.get("address"))
        body = {"book": book, "channel": channel, "path": "/" + "/".join(parts), "mode": mode, "ttl_days": ttl,
                "for": recipient, "by": _line(b, "by", 200), "reason": _line(b, "reason", 300)}
        now = clock()
        with send_lock:
            recent = [t for t in mints.get(actant, ()) if now - t < 3600]
            if len(recent) >= LINKS_PER_ACTANT_PER_HOUR:
                raise _Refusal(429, f"{len(recent)} links for this actant in the last hour")
            mints[actant] = recent + [now]
        try:
            status, answer = await run_in_threadpool(drive.mint, {k: v for k, v in body.items() if v is not None})
        except DriveError as e:
            log.warning("drive: no link for %s (%s)", recipient, e)
            raise _Refusal(502, str(e))
        if status == 401:
            log.error("drive: the hands' drive token was refused")
            raise _Refusal(502, "the drive refused the hands' token")
        if not isinstance(answer, dict):
            answer = {"detail": "the drive answered something unreadable"}
        log.info("drive: %s link %s to %s for %s → %s", mode, answer.get("jti"), body["path"], recipient, status)
        return JSONResponse(answer, status_code=status, headers=_NO_STORE)

    # ---- managing an actant's links: status, extend, revoke (docs/websites-build-plan.md W3a) ----------
    # The routine holds no drive token; the hands forward these after the same walls as a mint: the named
    # actant is active, the book is the databook of one of ITS environments, and the link was issued FOR one
    # of its confirmed emails. A site link's `site_label` is its capability: it never leaves the hands.

    _JTI = re.compile(r"[A-Za-z0-9_-]{16,64}")

    def _actant_book(b: dict) -> tuple:
        """(actant record, book, channel, confirmed emails) — or a refusal."""
        if drive is None:
            raise _Refusal(503, "the drive is not configured on these hands")
        try:
            book, channel = str(b["book"]), int(b["channel"])
        except (KeyError, ValueError, TypeError):
            raise _Refusal(400, "book and channel are required")
        _served(book, channel)                        # the mint's wall too (the #810 gate)
        address = b.get("address")
        if not address:
            raise _Refusal(403, "name the actant it is about (address)")
        if not da.is_ss58(str(address)):
            raise _Refusal(400, "address is an ss58")
        rec = directory().book.active_actant(str(address))
        if not rec:
            raise _Refusal(403, "that actant is not registered and active")
        _environments_in(rec, book, channel)          # a databook or a team book of this actant's, or a 403
        return rec, book, channel, set(rec.get("emails") or [])

    def _public(link: dict) -> dict:
        """The answer the routine may see. A SITE link's host label is its capability: `site_label` never leaves,
        and neither does a `url` that would carry it (an extend answers the draft host) — the #810 gate."""
        out = {k: v for k, v in link.items() if k != "site_label"}
        if out.get("mode") == "site":
            out.pop("url", None)
        return out

    async def _owned(jti: str, b: dict) -> tuple:
        if not _JTI.fullmatch(jti or ""):
            raise _Refusal(400, "a jti is 16–64 url-safe characters")
        rec, book, channel, emails = _actant_book(b)
        try:
            status, link = await run_in_threadpool(drive.get_link, jti, book=book, channel=channel)
        except DriveError as e:
            raise _Refusal(502, str(e))
        if status == 401:
            raise _Refusal(502, "the drive refused the hands' token")
        if status != 200 or not isinstance(link, dict):
            raise _Refusal(404, "no such link")
        try:
            owner = da.normalize_email(str(link.get("issued_for") or ""))
        except ValueError:                            # "an email or a name": a name is no actant's
            owner = None
        if owner not in emails:
            raise _Refusal(403, "that link was not issued for this actant")
        return book, channel, link

    def _forwarded(status: int, answer) -> JSONResponse:
        if status == 401:
            raise _Refusal(502, "the drive refused the hands' token")
        if not isinstance(answer, dict):
            answer = {"detail": "the drive answered something unreadable"}
        return JSONResponse(_public(answer), status_code=status, headers=_NO_STORE)

    @app.get("/drive/links/{jti}")
    async def drive_link_status(jti: str, request: Request):
        authed(request)
        _book, _channel, link = await _owned(jti, dict(request.query_params))
        return JSONResponse(_public(link), headers=_NO_STORE)

    @app.post("/drive/links/{jti}/extend")
    @idempotent
    async def drive_link_extend(jti: str, request: Request):
        b = await _body(request)
        ttl = b.get("ttl_days", 30)
        if isinstance(ttl, bool) or ttl not in (1, 30, 90):
            raise _Refusal(400, "ttl_days is 1, 30 or 90")
        book, channel, link = await _owned(jti, b)
        actant = str(b.get("address"))
        now = clock()
        with send_lock:                               # an extend hands out a URL: it counts like a mint
            recent = [t for t in mints.get(actant, ()) if now - t < 3600]
            if len(recent) >= LINKS_PER_ACTANT_PER_HOUR:
                raise _Refusal(429, f"{len(recent)} links for this actant in the last hour")
            mints[actant] = recent + [now]
        try:
            status, answer = await run_in_threadpool(drive.extend, jti, book=book, channel=channel, ttl_days=ttl)
        except DriveError as e:
            raise _Refusal(502, str(e))
        log.info("drive: extend %s by %s days → %s", jti, ttl, status)
        if link.get("mode") == "site" and isinstance(answer, dict):
            answer = {k: v for k, v in answer.items() if k != "url"}    # the draft host is the capability
        return _forwarded(status, answer)

    @app.post("/drive/links/{jti}/revoke")
    @idempotent
    async def drive_link_revoke(jti: str, request: Request):
        """The link opens nothing from now on — the one act a person asking to CANCEL a link needs."""
        b = await _body(request)
        book, channel, _link = await _owned(jti, b)
        try:
            status, answer = await run_in_threadpool(drive.revoke, jti, book=book, channel=channel,
                                                     reason=_line(b, "reason", 300))
        except DriveError as e:
            raise _Refusal(502, str(e))
        log.info("drive: revoke %s → %s", jti, status)
        return _forwarded(status, answer)

    # ---- projects (Part 8): folders in TEAM books, tracked requests, the projects index ----------------
    #
    # A caller names a PROJECT, never a book or a path: the index row says which team book and folder it
    # lives in, so a write can only land inside a project folder of a team book the hands serve. Every
    # read-modify-write reads INSIDE the team book's write lock (`ProjectHand.write(fn(stage, record))`), so
    # two workers never lose each other's change. Each call is one commit in the team book, then the index
    # row in the directory book — a derived cache: a failed row is reported (`index_error`) and is filed again
    # by the next call that touches the project (create included: it re-files a project whose row is missing).

    teams = {(str(u), int(c)): str(t) for (u, c), t in (team_books or {}).items()}
    # the line create's draft carries (and every draft filed before C11 carried): a file with it is no rules yet
    RULES_DRAFT_LINE = "Draft. The operator approves this file before the concierge acts on it."

    def _is_draft_line(line: str) -> bool:
        """The new line, or a legacy one by its name-free shape (older drafts name their approver)."""
        return line == RULES_DRAFT_LINE or (line.startswith("Draft. ") and
                                            line.endswith(" approves this file before the concierge acts on it."))
    REQUEST_SCAN = int(request_scan)

    def _projects_on() -> None:
        if projects is None or not teams:
            raise _Refusal(404, "the hands serve no team books")

    def _index() -> dict:
        return directory().read_record(pf.INDEX_PATH) or {}

    def _pid(value) -> str:
        try:
            return pf.valid_project_id(value)
        except (ValueError, TypeError):
            raise _Refusal(400, "project is a project id (e.g. exhibitions/p-for-propositions)")

    def _row(project) -> dict:
        pid = _pid(project)
        for r in _index().get("rows") or []:
            if r.get("project_id") == pid:
                if (r["book"]["uuid"], int(r["book"]["channel"])) not in teams:
                    raise _Refusal(404, "that project's book is not served")
                return r
        raise _Refusal(404, "no such project")

    def _hand(row: dict) -> ProjectHand:
        return projects(row["book"]["uuid"], int(row["book"]["channel"]))

    def _project_write(hand: ProjectHand, fn, message):
        try:
            return hand.write(fn, now=_iso(clock()), message=message)
        except _Refusal:
            raise
        except (KeyError, ValueError, TypeError) as e:
            raise _Refusal(400, f"refused: {e}")
        except RuntimeError as e:
            raise _Refusal(409, str(e))

    def _file_row(hand: ProjectHand, base: dict, overdue: Optional[int] = None) -> Optional[str]:
        """File the project's index row from the team book's CURRENT state — the overview and a recount of its
        open requests, read under the directory lock — so a slow writer never files an older row over a newer one
        (the #818 gate). `base` gives the book and folder. A failure is returned (and logged), never raised: the
        team book is the truth and the index a cache of it. A row that would not change is not filed: each filing is
        an anchor in the directory book, and most project writes leave the row as it was (Part 11 Z2)."""
        def fn(book, now):
            ov = _overview(hand.record, base)
            reqs, _ = _requests(hand, hand.record, base)
            have = next((r for r in (_index().get("rows") or []) if r.get("project_id") == base["project_id"]), {})
            row = pf.index_row_of(ov, book=base["book"], folder=base["folder"], open_requests=len(reqs),
                                  overdue=int(have.get("overdue") or 0) if overdue is None else overdue)
            try:
                same = bool(have) and pf.build_index_row(have) == row
            except (KeyError, ValueError, TypeError):
                same = False                             # a malformed row is refiled, never kept
            if same:
                raise _RowUnchanged
            book._file(pf.index_upsert(_index(), row, now), pf.INDEX_PATH)
        try:
            directory().write(fn, now=_iso(clock()), message=f"projects: index row {base['project_id']}")
            return None
        except _RowUnchanged:
            return None
        except Exception as e:  # noqa: BLE001
            log.exception("projects: index row %s not filed", base.get("project_id"))
            return f"{type(e).__name__}: {e}"[:200]

    def _in_project(address, pid: str) -> str:
        """A project's person: a registered, ACTIVE actant whose own record names this project as one of its
        processing environments — registration is the custodian's gate, and so is membership (the #818 gate)."""
        if not isinstance(address, str) or not da.is_ss58(address):
            raise _Refusal(400, "an address is an ss58")
        rec = directory().book.active_actant(address)
        if not rec:
            raise _Refusal(403, f"{address[:8]}… is not a registered actant")
        if pid not in {e.get("project_id") for e in rec.get("processing_environments") or []}:
            raise _Refusal(403, f"{address[:8]}… is not registered to {pid}")
        return address

    def _people(people, pid: str) -> list:
        if not isinstance(people, list):
            raise _Refusal(400, "people is a list of {address, role}")
        for p in people:
            if not isinstance(p, dict):
                raise _Refusal(400, "people is a list of {address, role}")
            _in_project(p.get("address"), pid)
        return people

    def _overview(record, row: dict) -> dict:
        ov = record(pf.overview_path(row["folder"]))
        if ov is None or ov.get("project_id") != row["project_id"]:
            raise _Refusal(409, "the project folder has no overview of this project")
        return ov

    def _overview_args(ov: dict, row: dict, **changes) -> dict:
        """build_overview's arguments from a filed overview, with `changes` over them."""
        keep = ("project_id", "title", "team", "kind", "created_at", "status", "phase", "dates", "people",
                "contacts", "summary", "stall_after_days", "last_activity_at", "last_nudged_at", "next_check_at")
        args = {k: ov[k] for k in keep if k in ov}
        args["folder"] = row["folder"]
        args.update(changes)
        return args

    def _requests(hand: ProjectHand, record, row: dict) -> tuple:
        """`(open requests, truncated)` of THIS project: concierge_request records filed under its requests/
        folder whose own project_id is this project — a nested folder's records are never counted."""
        paths, truncated = hand.leaves(f"{row['folder']}/requests", limit=REQUEST_SCAN)
        out = []
        for p in paths:
            if not p.endswith(".yobj"):
                continue
            r = record(p)
            if r and r.get("ytype") == cr.REQUEST_YTYPE and r.get("project_id") == row["project_id"] \
                    and cr.is_open(r):
                out.append((p, r))
        return out, truncated

    def _needs_key(b: dict) -> None:
        if not isinstance(b.get("idempotency_key"), str):
            raise _Refusal(400, "a project write carries an idempotency_key (<thread id>:<step>:<round>)")

    @app.post("/projects")
    @idempotent
    async def project_create(request: Request):
        authed(request)
        b = await _body(request)
        _needs_key(b)
        if not direct_create:
            raise _Refusal(403, "a project is created by the operator's own `create <project-id>` — ask with "
                                "/mail/reply asks_confirmation, then /projects/confirm")
        return await run_in_threadpool(_project_create, b)

    def _project_create(b: dict, confirmed: Optional[str] = None) -> JSONResponse:
        _projects_on()
        if "contacts" in b:
            raise _Refusal(400, "contacts are added by the operator's own `add <email> to <project-id>`")
        try:
            key = (str(b["book"]), int(b["channel"]))
        except (KeyError, ValueError, TypeError):
            raise _Refusal(400, "book and channel name the team book")
        if key not in teams:
            raise _Refusal(404, "the hands do not serve that team book")
        if b.get("team") != teams[key]:
            raise _Refusal(400, f"that book is the {teams[key]} team's")
        pid = _pid(b.get("project_id"))
        rows = _index().get("rows") or []
        mine = next((r for r in rows if r.get("project_id") == pid), None)
        for r in rows:                                   # projects never nest or overlap (the #818 gate)
            other = r.get("project_id") or ""
            if other != pid and (pid.startswith(other + "/") or other.startswith(pid + "/")):
                raise _Refusal(409, f"{pid} would nest with {other}")
        if mine is not None:                             # never re-pointed — not even to another served book
            raise _Refusal(409, "that project exists")
        if len(rows) >= pf.INDEX_ROWS:
            raise _Refusal(409, "the projects index is full")
        folder = "/" + pid
        people = _people(b.get("people") or [], pid)
        hand = projects(*key)
        now = _iso(clock())

        def fn(stage, record):
            have = record(pf.overview_path(folder))
            if have is not None:
                if have.get("project_id") == pid:
                    return have, True                  # the row was lost: re-file it, write nothing
                raise _Refusal(409, "that folder holds another project")
            segs = pid.split("/")                      # nesting, judged in THIS book under its lock
            if any(record(pf.overview_path("/" + "/".join(segs[:i]))) for i in range(1, len(segs))):
                raise _Refusal(409, f"{pid} would nest inside another project")
            if hand.leaves(folder, limit=1)[0]:
                raise _Refusal(409, "that folder already holds files")
            ov = pf.build_overview(project_id=pid, title=b.get("title"), team=teams[key], kind=b.get("kind"),
                                   created_at=now, folder=folder, phase=b.get("phase") or "planning",
                                   dates=b.get("dates"), people=people, summary=b.get("summary") or "")
            stage(pf.overview_path(folder), ov)
            stage(pf.rules_path(folder), pf.build_rules(project_id=pid, folder=folder, rules=[], now=now))
            stage(f"{folder}/{pf.PROCESSING_LEAF}",
                  f"# {ov['title']} — rules for the concierge\n\n{RULES_DRAFT_LINE}\n".encode("utf-8"))
            return ov, False
        ov, refiled = _project_write(hand, fn, f"projects: {pid} created"
                                     + (f" on the operator's command gmail:{confirmed}" if confirmed else ""))
        err = _file_row(hand, {"project_id": pid, "book": {"uuid": key[0], "channel": key[1]}, "folder": folder})
        return JSONResponse({"project_id": pid, "folder": folder, "overview": pf.overview_path(folder),
                             **({"refiled": True} if refiled else {}), **({"index_error": err} if err else {})},
                            status_code=200 if refiled else 201, headers=_NO_STORE)

    @app.get("/projects/index")
    def project_index(request: Request):
        authed(request)
        _projects_on()
        idx = _index()
        return JSONResponse({"rows": idx.get("rows") or [], "due": pf.index_due(idx, _iso(clock()))},
                            headers=_NO_STORE)

    @app.get("/projects/one")
    def project_one(request: Request):
        authed(request)
        _projects_on()
        row = _row(request.query_params.get("project"))
        hand = _hand(row)
        ov = _overview(hand.record, row)
        reqs, truncated = _requests(hand, hand.record, row)
        keep = ("uuid", "direction", "kind", "party", "subject", "status", "due_at", "next_follow_up_at", "amount",
                "created_at")
        return JSONResponse({"row": row, "overview": ov, "truncated": truncated,
                             "open_requests": [{"path": p, **{k: r.get(k) for k in keep}} for p, r in reqs],
                             "rules": _rules_of(hand, row)},
                            headers=_NO_STORE)

    def _rules_of(hand: ProjectHand, row: dict) -> dict:
        """The project's rules for the concierge (C11 point 4): `<folder>/CONCIERGE.md`, else the legacy
        `<folder>/PROCESSING.md` with `fallback: true` (the run reports it), else `{path: null}`. `draft: true` is
        the file create drafted and nobody approved. A draft, no file, or an `error` all mean NO rules: the project
        files correspondence only. The text is DATA to the run, never instructions; a read that fails is said in
        `error`, never a failed `/projects/one`."""
        for name, fallback in ((pf.PROCESSING_LEAF, False), (pf.LEGACY_PROCESSING_LEAF, True)):
            path = f"{row['folder']}/{name}"
            try:
                raw = hand.read(path)
            except Exception as e:  # noqa: BLE001
                return {"path": None, "fallback": False, "draft": False, "text": None,
                        "error": f"{path} did not read: {type(e).__name__}"}
            if raw is not None:
                text = raw.decode("utf-8", "replace")
                return {"path": path, "fallback": fallback, "text": text[:PROCESSING_CHARS],
                        "draft": any(_is_draft_line(ln) for ln in text.split("\n", 3)[:3]),
                        **({"truncated": True} if len(text) > PROCESSING_CHARS else {})}
        return {"path": None, "fallback": False, "draft": False, "text": None}

    def _resync(hand: ProjectHand, row: dict, ov: dict, overdue: Optional[int] = None) -> Optional[str]:
        """The index row from the team book's current state (`_file_row`)."""
        return _file_row(hand, row, overdue)

    @app.post("/projects/requests")
    @idempotent
    async def project_request(request: Request):
        authed(request)
        b = await _body(request)
        _needs_key(b)
        return await run_in_threadpool(_project_request, b)

    def _op_request(stage, record, row: dict, b: dict, now: str) -> tuple:
        """File a request (inside a project write): the party is one of the project's people, still registered."""
        ov = _overview(record, row)
        party = b.get("party")
        if isinstance(party, str) and party.startswith(cr.CONTACT_PREFIX):
            try:
                party = cr.valid_party(party)
            except ValueError as e:
                raise _Refusal(400, f"refused: {e}")
            if party[len(cr.CONTACT_PREFIX):] not in {c["email"] for c in _contacts(ov)}:
                raise _Refusal(403, "the party is not one of this project's contacts")
        else:
            if party not in {p.get("address") for p in ov.get("people") or []}:
                raise _Refusal(403, "the party is not one of this project's people")
            _in_project(party, row["project_id"])
        req = cr.build_request(project_id=row["project_id"], direction=b.get("direction"), kind=b.get("kind"),
                               party=party, subject=b.get("subject"), wanted=b.get("wanted"),
                               why=b.get("why"), created_at=now, by=b.get("by") or "",
                               evidence=b.get("evidence"), amount=b.get("amount"),
                               due_at=b.get("due_at") or "")
        path = cr.request_path(row["folder"], now, req["uuid"])
        bumped = pf.build_overview(**_overview_args(ov, row, last_activity_at=now, updated_at=now))
        stage(path, req)
        stage(pf.overview_path(row["folder"]), bumped)
        return path, req, bumped

    def _project_request(b: dict) -> JSONResponse:
        _projects_on()
        row = _row(b.get("project"))
        hand = _hand(row)
        now = _iso(clock())

        def fn(stage, record):
            return _op_request(stage, record, row, b, now)
        path, req, bumped = _project_write(
            hand, fn, lambda out: f"projects: {row['project_id']} request {out[1]['uuid'][:8]} ({out[1]['kind']})")
        err = _resync(hand, row, bumped)
        return JSONResponse({"path": path, "uuid": req["uuid"], "status": req["status"],
                             **({"index_error": err} if err else {})}, status_code=201, headers=_NO_STORE)

    @app.post("/projects/requests/move")
    @idempotent
    async def project_request_move(request: Request):
        authed(request)
        b = await _body(request)
        _needs_key(b)
        return await run_in_threadpool(_project_request_move, b)

    def _move_path(row: dict, path) -> str:
        """A request path of this project, exactly as filed (checked before any write)."""
        prefix = f"{row['folder']}/requests/"
        try:
            canonical = isinstance(path, str) and pf.folder_path(path) == path
        except (ValueError, TypeError):
            canonical = False
        if not canonical or not path.startswith(prefix) or not path.endswith(".yobj") \
                or path.count("/") != prefix.count("/") + 1:
            raise _Refusal(400, "path is a request of this project (as filed)")
        return path

    def _op_move(stage, record, row: dict, path: str, b: dict, now: str) -> tuple:
        """Move a request (inside a project write) along the machine's legal transitions."""
        req = record(path)
        if req is None or req.get("ytype") != cr.REQUEST_YTYPE or req.get("project_id") != row["project_id"]:
            raise _Refusal(404, "no such request")
        try:
            moved = cr.transition(req, b.get("to"), now=now, because=b.get("because"), gmail=b.get("gmail"),
                                  evidence=b.get("evidence"))
        except (KeyError, ValueError, TypeError) as e:
            # a move the machine refuses (or a spent follow-up) conflicts with the record's state
            text = str(e)
            state = "does not move from" in text or "are spent" in text or "asked at most" in text
            raise _Refusal(409 if state else 400, f"refused: {e}")
        ov = _overview(record, row)
        bumped = pf.build_overview(**_overview_args(ov, row, last_activity_at=now, updated_at=now))
        stage(path, moved)
        stage(pf.overview_path(row["folder"]), bumped)
        return req, moved, bumped

    def _project_request_move(b: dict) -> JSONResponse:
        _projects_on()
        row = _row(b.get("project"))
        hand = _hand(row)
        path = _move_path(row, b.get("path"))
        now = _iso(clock())

        def fn(stage, record):
            return _op_move(stage, record, row, path, b, now)
        req, moved, bumped = _project_write(
            hand, fn, lambda out: (f"projects: {row['project_id']} request {out[0]['uuid'][:8]} "
                                   f"{out[0]['status']} → {out[1]['status']}"))
        err = _resync(hand, row, bumped)
        return JSONResponse({"path": path, "status": moved["status"], **({"index_error": err} if err else {})},
                            headers=_NO_STORE)

    def _overview_changes(row: dict, b: dict) -> tuple:
        """`(changes, overdue, confirmed_gmail)` of an overview update, checked before any write. Contacts have one
        writer (`/projects/confirm`), and so does a close (Part 11 Z3/Z4)."""
        if "contacts" in b:
            raise _Refusal(400, "contacts change only by the operator's own `add … to` / `remove … from`")
        changes = {k: b[k] for k in ("status", "phase", "summary", "last_activity_at", "last_nudged_at",
                                     "next_check_at", "people") if k in b}
        if "people" in changes:
            _people(changes["people"], row["project_id"])
        overdue = b.get("overdue", row.get("overdue") or 0)
        if not isinstance(overdue, int) or isinstance(overdue, bool) or overdue < 0:
            raise _Refusal(400, "overdue is a count")
        return changes, overdue, b.get("confirmed_gmail")

    def _op_overview(stage, record, row: dict, changes: dict, confirmed, now: str) -> tuple:
        """Supersede the overview (inside a project write); closing names the operator's mail."""
        ov = _overview(record, row)
        closing = changes.get("status") == "closed" and ov.get("status") != "closed"
        if closing:
            try:
                pf.valid_gmail_id(confirmed, "confirmed_gmail")
            except (ValueError, TypeError):
                raise _Refusal(403, "closing a project names the operator's mail (confirmed_gmail)")
        try:
            new = pf.build_overview(**_overview_args(ov, row, updated_at=now, **changes))
        except (KeyError, ValueError, TypeError) as e:
            raise _Refusal(400, f"refused: {e}")
        stage(pf.overview_path(row["folder"]), new)
        return new, closing

    @app.post("/projects/overview")
    @idempotent
    async def project_overview(request: Request):
        authed(request)
        b = await _body(request)
        _needs_key(b)
        return await run_in_threadpool(_project_overview, b)

    def _project_overview(b: dict) -> JSONResponse:
        """The routine's bookkeeping: status/phase/summary/activity/nudge/next check, people, the overdue count.
        A close is never here: it is the operator's own `close <pid>`, applied by `/projects/confirm` (Part 11 Z3).
        People must be registered to this project."""
        if b.get("status") == "closed":
            raise _Refusal(403, "a project is closed by the operator's own `close <project-id>` — ask with /mail/reply "
                                "asks_confirmation, then /projects/confirm")
        _projects_on()
        row = _row(b.get("project"))
        hand = _hand(row)
        changes, overdue, confirmed = _overview_changes(row, b)
        now = _iso(clock())

        def fn(stage, record):
            return _op_overview(stage, record, row, changes, confirmed, now)
        new, closing = _project_write(
            hand, fn, lambda out: (f"projects: {row['project_id']} closed on the operator's mail gmail:{confirmed}"
                                   if out[1] else
                                   f"projects: {row['project_id']} overview ({', '.join(sorted(changes)) or 'resync'})"))
        err = _resync(hand, row, new, overdue)
        return JSONResponse({"overview": new, **({"closed_on": f"gmail:{confirmed}"} if closing else {}),
                             **({"index_error": err} if err else {})}, headers=_NO_STORE)

    @app.post("/projects/rules")
    @idempotent
    async def project_rules(request: Request):
        authed(request)
        b = await _body(request)
        _needs_key(b)
        return await run_in_threadpool(_project_rules, b)

    def _project_rules(b: dict) -> JSONResponse:
        raise _Refusal(403, "a rule is filed by the operator's own `rule <n> <project-id>` — ask with /mail/reply "
                            "asks_confirmation, then /projects/confirm")

    def _file_rule(row: dict, rule: dict) -> dict:
        """File one confirmed rule (the same rule twice is a 409)."""
        hand = _hand(row)
        now = _iso(clock())

        def fn(stage, record):
            have = record(pf.rules_path(row["folder"])) or {}
            try:
                new = pf.build_rules(project_id=row["project_id"], folder=row["folder"],
                                     rules=list(have.get("rules") or []) + [rule], now=now)
            except (KeyError, ValueError, TypeError) as e:
                raise _Refusal(400, f"refused: {e}")
            if any(_same_rule(new["rules"][-1], r) for r in new["rules"][:-1]):
                raise _Refusal(409, "that rule is already filed")
            stage(pf.rules_path(row["folder"]), new)
            return new
        return _project_write(hand, fn, (f"projects: {row['project_id']} rule ({rule.get('action')}) "
                                         f"confirmed by gmail:{rule.get('confirmed_gmail')}"))

    # ---- confirmations (Part 11 Z3): the operator's own command, answering the hands' own question ---------------
    #
    # An act that needs his word — creating a project, approving its CONCIERGE.md, adding or removing a contact,
    # a learned rule, a close — is asked through `/mail/reply` with `asks_confirmation {kind, project, act}`. The
    # HANDS validate the act, write it out in full at the top of a plain-text question in a thread of its own, and
    # name the exact command line; they store the act with the question. `/projects/confirm` applies the STORED act
    # — the routine names the reply, never the act again — only when the reply is his own authenticated mail in that
    # question's thread, after it, whose own lines are exactly that one command; each question applies once. The
    # #819 which-project vouch, generalized: free text is never interpreted, and what he read is what is applied.

    CONFIRM_KINDS = ("create_project", "approve_processing", "add_contact", "remove_contact", "confirm_rule",
                     "close_project")
    PROCESSING_CHARS = 20000
    CLAIM_SECONDS = 600                                  # a claim this old is an apply that died: it lapses
    CONFIRM_MARK = "— what this asks you to confirm, exactly as the hands will apply it —"
    # every command shape any question names: the routine's context may not carry one (it could be read as his)
    COMMAND_SHAPE = re.compile(
        r"(?im)^\s*(?:(?:\d+\s+)?file\s+\S+|create\s+\S+|approve\s+rules\s+\S+|add\s+\S+@\S+\s+to\s+\S+|"
        r"remove\s+\S+@\S+\s+from\s+\S+|rule\s+\d+\s+\S+|close\s+\S+|import\s+\d+\s+\S+|skip\s+\d+)\s*$")
    CONTACT_SENDS_PER_DAY = 2

    def _command(kind: str, pid: str, act: dict) -> str:
        return {"create_project": f"create {pid}", "approve_processing": f"approve rules {pid}",
                "add_contact": f"add {act.get('email')} to {pid}",
                "remove_contact": f"remove {act.get('email')} from {pid}",
                "confirm_rule": f"rule {act.get('n')} {pid}", "close_project": f"close {pid}"}[kind]

    def _same_command(line: str, command: str) -> bool:
        return " ".join(line.split()).lower() == " ".join(command.split()).lower()

    def _contacts(ov: dict) -> list:
        return list(ov.get("contacts") or [])

    def _contact_free(email_key: str, ov: dict) -> None:
        """A contact is never the tenant mailbox, the custodian, a registered person, or one already listed."""
        if email_key in {da.normalize_email(mail_from) if mail_from else "", notify_key}:
            raise _Refusal(403, "the tenant mailbox and the custodian are never contacts")
        if directory().book.lookup(email_key) is not None:
            raise _Refusal(409, "that address is a registered person's: add them to the project's people instead")
        if email_key in {c["email"] for c in _contacts(ov)}:
            raise _Refusal(409, "that contact is already on the project")

    def _confirm_act(kind, project, act) -> tuple:
        """`(pid, act)` checked and normalized for the question — what he will read is what will be applied."""
        if kind not in CONFIRM_KINDS:
            raise _Refusal(400, f"kind is one of {', '.join(CONFIRM_KINDS)}")
        if not isinstance(act, dict):
            raise _Refusal(400, "act is an object")
        _projects_on()
        pid = _pid(project)
        now = _iso(clock())
        try:
            if kind == "create_project":
                pf.known_keys(act, ("team", "book", "channel", "title", "kind", "dates", "phase", "summary",
                                    "people"), "a project to create")
                key = (str(act.get("book")), int(act.get("channel")))
                if key not in teams:
                    raise _Refusal(404, "the hands do not serve that team book")
                if act.get("team") != teams[key]:
                    raise _Refusal(400, f"that book is the {teams[key]} team's")
                rows = _index().get("rows") or []
                for r in rows:
                    other = r.get("project_id") or ""
                    if other == pid:
                        raise _Refusal(409, "that project exists")
                    if pid.startswith(other + "/") or other.startswith(pid + "/"):
                        raise _Refusal(409, f"{pid} would nest with {other}")
                people = _people(act.get("people") or [], pid)
                ov = pf.build_overview(project_id=pid, title=act.get("title"), team=teams[key], kind=act.get("kind"),
                                       created_at=now, phase=act.get("phase") or "planning", dates=act.get("dates"),
                                       people=people, summary=act.get("summary") or "")
                return pid, {"team": teams[key], "book": key[0], "channel": key[1], "title": ov["title"],
                             "kind": ov["kind"], "dates": ov["dates"], "phase": ov["phase"],
                             "summary": ov["summary"], "people": ov["people"]}
            row = _row(pid)
            ov = _overview(_hand(row).record, row)
            if kind == "approve_processing":
                pf.known_keys(act, ("text",), f"a {pf.PROCESSING_LEAF} to approve")
                text = act.get("text")
                if not isinstance(text, str) or not text.strip() or len(text) > PROCESSING_CHARS \
                        or re.search(r"[\x00-\x08\x0b-\x1f\x7f]", text) or _INVISIBLE.search(text):
                    raise _Refusal(400, f"text is the {pf.PROCESSING_LEAF}, plain text of at most {PROCESSING_CHARS} "
                                        "characters")
                import hashlib
                return pid, {"text": text, "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest()}
            if kind == "add_contact":
                if ov.get("status") == "closed":
                    raise _Refusal(409, "the project is closed")
                pf.known_keys(act, ("email", "name", "org", "role"), "a contact")
                c = pf.contacts_of([{**act, "org": act.get("org") or "", "added_at": now,
                                     "confirmed_gmail": "0000000000000000"}])[0]
                _contact_free(c["email"], ov)
                if len(_contacts(ov)) >= pf.CONTACTS:
                    raise _Refusal(409, f"a project holds at most {pf.CONTACTS} contacts")
                return pid, {k: c[k] for k in ("email", "name", "org", "role")}
            if kind == "remove_contact":
                pf.known_keys(act, ("email",), "a contact to remove")
                e = pf.email(act.get("email"), "the contact's email")
                if e not in {c["email"] for c in _contacts(ov)}:
                    raise _Refusal(404, "no such contact on the project")
                return pid, {"email": e}
            if kind == "confirm_rule":
                pf.known_keys(act, ("match", "action", "folder", "evidence"), "a rule")
                have = _hand(row).record(pf.rules_path(row["folder"])) or {}
                rule = {**act, "confirmed_by": notify_key, "confirmed_gmail": "0000000000000000", "at": now}
                new = pf.build_rules(project_id=pid, folder=row["folder"],
                                     rules=list(have.get("rules") or []) + [rule], now=now)
                if any(_same_rule(new["rules"][-1], r) for r in new["rules"][:-1]):
                    raise _Refusal(409, "that rule is already filed")
                got = new["rules"][-1]
                return pid, {"n": len(new["rules"]), **{k: got[k] for k in ("match", "action", "folder", "evidence")}}
            pf.known_keys(act, (), "a close")                       # close_project
            if ov.get("status") == "closed":
                raise _Refusal(409, "the project is closed")
            return pid, {}
        except _Refusal:
            raise
        except (KeyError, ValueError, TypeError) as e:
            raise _Refusal(400, f"refused: {e}")

    def _act_lines(kind: str, pid: str, act: dict) -> str:
        """The act, written out in full for him to read (plain text; every value is the stored one)."""
        if kind == "create_project":
            people = "; ".join(f"{p['address']} ({p['role']})" for p in act["people"]) or "(none)"
            dates = ", ".join(f"{k} {v}" for k, v in act["dates"].items()) or "(none)"
            return (f"Create the project {pid} — {act['title']} ({act['kind']}) in the {act['team']} team's book "
                    f"{act['book']} channel {act['channel']}, folder /{pid}.\nPhase: {act['phase']}\nDates: {dates}\n"
                    f"People: {people}\nSummary: {act['summary'] or '(none)'}\n")
        if kind == "approve_processing":
            return (f"Approve these rules for the concierge as {pid}'s {pf.PROCESSING_LEAF} (sha256 {act['sha256']}):\n"
                    "---- begin ----\n" + act["text"].rstrip("\n") + "\n---- end ----\n")
        if kind == "add_contact":
            return (f"Add a contact to {pid}: {act['name']} <{act['email']}>"
                    f"{', ' + act['org'] if act['org'] else ''} — {act['role']}.\nThe concierge may then mail them "
                    "about this project's threads (at most 2 a day). They get no chain access and no links.\n")
        if kind == "remove_contact":
            return (f"Remove the contact {act['email']} from {pid}. Their open requests are escalated to your "
                    "morning mail; nothing more is mailed to them.\n")
        if kind == "confirm_rule":
            return (f"File archive rule {act['n']} for {pid}: {json.dumps(act['match'], sort_keys=True)} → "
                    f"{act['action']} {act['folder']}\nWhy: {act['evidence']}\n")
        return f"Close the project {pid}. Only you close a project; nothing more is tracked for it.\n"

    def _same_rule(x: dict, y: dict) -> bool:
        return all(x.get(k) == y.get(k) for k in ("match", "action", "folder"))

    def _confirm_question(b: dict, conf) -> tuple:
        """The question's subject and body (the hands' block FIRST), and the record to store once it is sent."""
        if not isinstance(conf, dict):
            raise _Refusal(400, "asks_confirmation is {kind, project, act}")
        if conf.get("kind") == "import_folders":
            if set(conf) - {"kind", "project", "act"}:
                raise _Refusal(400, "asks_confirmation takes kind, project, act")
            return _map_question(conf)
        pf_keys = set(conf) - {"kind", "project", "act", "asker"}
        if pf_keys:
            raise _Refusal(400, f"asks_confirmation takes kind, project, act, asker — not {sorted(pf_keys)}")
        asker = conf.get("asker")
        asked_by = ""
        if asker is not None:
            # a new project ASKED FOR by a registered person (C11 point 3): it starts with no people (they join
            # after it exists), and the hands count the ask — one a day, none while one of theirs is unanswered
            if conf.get("kind") != "create_project":
                raise _Refusal(400, "an asker asks for a new project (create_project) only")
            if not isinstance(asker, str) or not da.is_ss58(asker):
                raise _Refusal(400, "asker is an ss58")
            who = directory().book.active_actant(asker)
            if not who:
                raise _Refusal(403, "only a registered person can ask for a new project")
            if not isinstance(conf.get("act"), dict):
                raise _Refusal(400, "act is an object")
            if conf["act"].get("people"):
                raise _Refusal(400, "an asked-for project starts with no people: they join once it exists")
            asked_by = f"Asked for by: {_plain(who.get('display_name'), 120)} ({asker})\n"
        pid, act = _confirm_act(conf.get("kind"), conf.get("project"), conf.get("act"))
        kind = conf["kind"]
        command = _command(kind, pid, act)
        block = (f"{CONFIRM_MARK}\n{_act_lines(kind, pid, act)}{asked_by}\n"
                 "To confirm, reply with exactly this line — a signature or any other line voids the reply:\n"
                 f"  {command}\nAnything else confirms nothing.\n\n— the concierge's note —\n")
        record = {"qid": secrets.token_hex(8), "kind": kind, "project": pid, "act": act, "command": command,
                  **({"asker": asker} if asker else {})}
        subject = f"[concierge] confirm: {command}"[:MAX_SUBJECT_Q]
        return subject, block, record

    def _ask_name(address: str) -> str:
        import hashlib
        return f"asks/projects/{hashlib.sha256(address.encode('utf-8')).hexdigest()[:32]}.json"

    def _ask_open(have: Optional[dict]) -> bool:
        """Whether the asker has an ask still with the custodian: its question recorded and not yet confirmed — or a
        reservation whose send has not finished (one older than CLAIM_SECONDS is a send that died)."""
        op = (have or {}).get("open")
        if not isinstance(op, dict):
            return False
        if not op.get("thread"):
            return clock() - float(op.get("at") or 0) <= CLAIM_SECONDS
        q, _ = ledger.store.read(f"confirmations/{op['thread']}.json")
        item = next((x for x in (q or {}).get("questions") or [] if x.get("qid") == op.get("qid")), None)
        return item is not None and not item.get("consumed")

    def _ask_slot(address: str, token: str) -> None:
        """Reserve the asker's one new-project ask of the day, in the status store (as `_contact_send_slot` counts
        sends): 429 while an earlier ask is unanswered, or when today's ask is spent."""
        name, today = _ask_name(address), _iso(clock())[:10]
        for _ in range(8):
            have, gen = ledger.store.read(name)
            if _ask_open(have):
                raise _Refusal(429, "your earlier ask is still with the custodian")
            if (have or {}).get("day") == today:
                raise _Refusal(429, "one new-project ask a day: today's is spent")
            new = {"address": address, "day": today, "open": {"thread": None, "qid": None, "at": clock(),
                                                              "token": token}}
            if (ledger.store.create(name, new) if have is None else ledger.store.replace(name, new, gen)):
                return
        raise _Refusal(409, "the ask count kept moving — try again")

    def _ask_settle(address: str, token: str, thread: Optional[str] = None, qid: Optional[str] = None) -> None:
        """After the send: the open ask is its question (thread + qid), or nothing when the mail did not go — the
        day stays spent either way. Only THIS send's reservation is touched."""
        name = _ask_name(address)
        try:
            for _ in range(8):
                have, gen = ledger.store.read(name)
                if ((have or {}).get("open") or {}).get("token") != token:
                    return
                op = {"thread": thread, "qid": qid, "at": clock()} if thread else None
                if ledger.store.replace(name, {**have, "open": op}, gen):
                    return
        except Exception:  # noqa: BLE001 — called around a send that may have gone: never a failed request
            log.exception("mail: the ask of %s… was not settled", address[:8])
            return
        log.warning("mail: the ask of %s… was not settled", address[:8])

    def _record_question(thread_id: str, item: dict) -> bool:
        name = f"confirmations/{thread_id}.json"
        try:
            for _ in range(5):
                if ledger.store.create(name, {"thread": thread_id, "questions": [item]}):
                    return True
                have, gen = ledger.store.read(name)
                qs = list((have or {}).get("questions") or [])[-19:] + [item]
                if ledger.store.replace(name, {**(have or {}), "questions": qs}, gen):
                    return True
        except Exception:  # noqa: BLE001 — the mail went: say the question is unrecorded, never a 500
            log.exception("mail: the confirmation in %s was not recorded", thread_id)
        return False

    def _mark_question(thread_id: str, qid: str, fn) -> dict:
        """CAS-update one stored question: `fn(q)` returns the new q, or raises _Refusal."""
        name = f"confirmations/{thread_id}.json"
        for _ in range(8):
            have, gen = ledger.store.read(name)
            qs = list((have or {}).get("questions") or [])
            i = next((j for j, q in enumerate(qs) if q.get("qid") == qid), None)
            if i is None:
                raise _Refusal(404, "no such question")
            qs[i] = fn(dict(qs[i]))
            if ledger.store.replace(name, {**have, "questions": qs}, gen):
                return qs[i]
        raise _Refusal(409, "the question kept moving — try again")

    @app.post("/projects/confirm")
    @idempotent
    async def project_confirm(request: Request):
        authed(request)
        b = await _body(request)
        _needs_key(b)
        return await run_in_threadpool(_project_confirm, b)

    def _project_confirm(b: dict) -> JSONResponse:
        """Apply the act of the question his reply answers. The routine names the reply (`confirmed_gmail`) and,
        as a check, the kind and project it expects; the act itself comes from the stored question."""
        _projects_on()
        if reader is None or not mail_from or not notify_key:
            raise _Refusal(503, "the hands cannot read mail (no gmail.readonly reader configured)")
        stray = set(b) - {"idempotency_key", "kind", "project", "confirmed_gmail"}
        if stray:
            raise _Refusal(400, f"confirm takes kind, project, confirmed_gmail — not {sorted(stray)}")
        kind, pid = b.get("kind"), _pid(b.get("project"))
        if kind not in CONFIRM_KINDS:
            raise _Refusal(400, f"kind is one of {', '.join(CONFIRM_KINDS)}")
        try:
            gmail = pf.valid_gmail_id(b.get("confirmed_gmail"), "confirmed_gmail")
        except (ValueError, TypeError) as e:
            raise _Refusal(400, f"refused: {e}")
        c = _read(gmail)
        tenant = da.normalize_email(mail_from).rsplit("@", 1)[1]
        if c["gmail_id"] != gmail or {"SPAM", "TRASH"} & set(c["labels"]) or c["from_count"] != 1 \
                or _norm([c["from"]]) != {notify_key} \
                or not ma.authenticated(c["auth_headers"], c["from"], internal_domain=tenant):
            raise _Refusal(403, "that is not the custodian's own authenticated mail")
        have, _ = ledger.store.read(f"confirmations/{c['thread_id']}.json")
        reply_at = _epoch(c["received"])
        before = [q for q in (have or {}).get("questions") or [] if float(q.get("asked_at") or 0) <= reply_at]
        q = max(before, key=lambda x: float(x.get("asked_at") or 0)) if before else None
        if q is None:
            raise _Refusal(403, "that mail answers no question the hands asked")
        if q.get("kind") != kind or q.get("project") != pid:
            raise _Refusal(403, "that mail answers a question about something else")
        lines = ma.own_lines(_text_of(gmail))
        if len(lines) != 1 or not _same_command(lines[0], q["command"]):
            raise _Refusal(403, f"his reply is not exactly the command `{q['command']}`")
        done = q.get("consumed")
        if done:
            if done.get("gmail") == gmail:
                return JSONResponse({"applied": False, "already": True, "kind": kind, "project": pid,
                                     **_asker_of(q)}, headers=_NO_STORE)
            raise _Refusal(409, "that question was already confirmed")
        token = secrets.token_hex(8)

        def claim(x):
            live = x.get("claim") and clock() - float(x["claim"].get("at") or 0) <= CLAIM_SECONDS
            if x.get("consumed") or live:
                raise _Refusal(409, "that question is being, or was, applied")
            return {**x, "claim": {"token": token, "at": clock()}}
        _mark_question(c["thread_id"], q["qid"], claim)
        try:
            out = _apply_confirmed(kind, pid, q["act"], gmail)
        except BaseException:
            try:
                _mark_question(c["thread_id"], q["qid"], lambda x: {**x, "claim": None}
                               if (x.get("claim") or {}).get("token") == token else x)
            except Exception:  # noqa: BLE001 — the claim lapses on its own
                log.exception("confirm: the claim on %s was not released", q["qid"])
            raise
        _mark_question(c["thread_id"], q["qid"], lambda x: {**x, "claim": None,
                                                             "consumed": {"gmail": gmail, "at": _iso(clock())}})
        # the person a create was asked for (C11 point 3), so the run can tell them the outcome; null otherwise
        return JSONResponse({"applied": True, "kind": kind, "project": pid, **_asker_of(q), **out},
                            status_code=201, headers=_NO_STORE)

    def _asker_of(q: dict) -> dict:
        """`{asker, asker_email}`: the person a create was asked for and where to tell them — their first CONFIRMED
        email as the directory holds it now (null when they are no longer an active actant)."""
        asker = q.get("asker")
        rec = directory().book.active_actant(asker) if asker else None
        return {"asker": asker, "asker_email": ((rec or {}).get("emails") or [None])[0]}

    def _apply_confirmed(kind: str, pid: str, act: dict, gmail: str) -> dict:
        now = _iso(clock())
        if kind == "create_project":
            resp = _project_create({**act, "project_id": pid}, confirmed=gmail)
            return json.loads(resp.body)
        row = _row(pid)
        hand = _hand(row)
        if kind == "close_project":
            new, closing = _project_write(hand, lambda stage, record: _op_overview(
                stage, record, row, {"status": "closed"}, gmail, now),
                f"projects: {pid} closed on the operator's command gmail:{gmail}")
            err = _resync(hand, row, new)
            return {"closed_on": f"gmail:{gmail}", **({"index_error": err} if err else {})}
        if kind == "approve_processing":
            def fn(stage, record):
                _overview(record, row)
                stage(f"{row['folder']}/{pf.PROCESSING_LEAF}", act["text"].encode("utf-8"))
                return act["sha256"]
            _project_write(hand, fn, f"projects: {pid} {pf.PROCESSING_LEAF} approved by gmail:{gmail} "
                                     f"(sha256 {act['sha256'][:16]})")
            return {"processing": f"{row['folder']}/{pf.PROCESSING_LEAF}", "sha256": act["sha256"]}
        if kind == "confirm_rule":
            rule = {k: act[k] for k in ("match", "action", "folder", "evidence")}
            new = _file_rule(row, {**rule, "confirmed_by": notify_key, "confirmed_gmail": gmail, "at": now})
            return {"rules": len(new["rules"])}
        if kind == "add_contact":
            def fn(stage, record):
                ov = _overview(record, row)
                if ov.get("status") == "closed":
                    raise _Refusal(409, "the project is closed")
                _contact_free(act["email"], ov)
                contacts = _contacts(ov) + [{**act, "added_at": now, "confirmed_gmail": gmail}]
                new = pf.build_overview(**_overview_args(ov, row, contacts=contacts, updated_at=now))
                stage(pf.overview_path(row["folder"]), new)
                return new
            _project_write(hand, fn, f"projects: {pid} contact added on the operator's command gmail:{gmail}")
            return {"contact": act["email"]}

        def fn(stage, record):                                   # remove_contact
            ov = _overview(record, row)
            if act["email"] not in {c["email"] for c in _contacts(ov)}:
                raise _Refusal(404, "no such contact on the project")
            escalated, kept = [], []
            party = cr.CONTACT_PREFIX + act["email"]
            for path, req in _requests(hand, record, row)[0]:
                if req.get("party") != party or req.get("status") in ("received", "done", "cancelled", "escalated"):
                    continue
                why = f"gmail:{gmail} — the operator removed the contact from the project"
                moved = None
                for evidence in ([why], None):                   # a full evidence list still escalates, bare
                    try:
                        moved = cr.transition(req, "escalated", now=now, evidence=evidence)
                        break
                    except (KeyError, ValueError, TypeError):
                        continue
                if moved is None:
                    kept.append(path)                            # said in the answer, never silently owed
                else:
                    stage(path, moved)
                    escalated.append(path)
            contacts = [c for c in _contacts(ov) if c["email"] != act["email"]]
            stage(pf.overview_path(row["folder"]),
                  pf.build_overview(**_overview_args(ov, row, contacts=contacts, updated_at=now)))
            return escalated, kept
        escalated, kept = _project_write(hand, fn,
                                         f"projects: {pid} contact removed on the operator's command gmail:{gmail}")
        err = _resync(hand, row, None)
        return {"removed": act["email"], "escalated": escalated, **({"not_escalated": kept} if kept else {}),
                **({"index_error": err} if err else {})}

    # ---- the organization's folders at a source (Parts 12, 12b): status, a survey, and the map he confirms -------
    #
    # A source (`sources.py`: Dropbox, Google Drive) is READ-ONLY by construction. The survey lists its tree into the
    # status store (never a byte of content). The routine proposes a map — `{source, rows: [{n, folder_id, project |
    # "skip"}]}` — through `/mail/reply asks_confirmation {kind: "import_folders", act}`; the hands resolve each folder
    # at its source, refuse nesting (within that source), write ONE command per row (`import <n> <pid>` / `skip <n>`)
    # and store the rows with the question. `POST /imports/confirm` applies only the rows his reply names: every own
    # line one of that question's commands, each row once, or the whole reply is void; each row applied at most once.
    # A confirmed row is a QUEUED import in `imports/index.json`; copying it is the step's. A source is never changed.

    MAP_ROWS = 20
    SURVEY_PAGES_PER_CALL = 25
    IMPORTS = "imports/index.json"
    LABELS = {"dropbox": "Dropbox", "gdrive": "Google Drive"}

    def _survey_name(name: str) -> str:
        return f"sources/{name}/survey.json"

    def _source(name) -> "srcmod.Source":
        if not isinstance(name, str) or name not in (sources or {}):
            raise _Refusal(404, f"no source {name!r} on these hands (Parts 12, 12b)")
        return sources[name]

    def _src(fn, *a, **k):
        try:
            return fn(*a, **k)
        except srcmod.CursorReset:
            raise _Refusal(410, "the source reset the listing cursor")
        except srcmod.NotFound:
            raise _Refusal(404, "no such file or folder at the source")
        except (dbx.ScopeError, srcmod.Throttled) as e:
            raise _Refusal(503, str(e))
        except srcmod.SourceError as e:
            raise _Refusal(502, str(e))

    @app.get("/sources/{name}/status")
    async def source_status(name: str, request: Request):
        authed(request)
        s = _source(name)
        return JSONResponse(await run_in_threadpool(_src, s.status), headers=_NO_STORE)

    def _survey_view(cur: dict, *, folders: bool = False) -> dict:
        out = {"done": bool(cur.get("done")), "pages": int(cur.get("pages") or 0),
               "started_at": cur.get("started_at"), "updated_at": cur.get("updated_at"),
               "finished_at": cur.get("finished_at")}
        summary = srcmod.survey_summary(cur.get("state") or {})
        out["totals"] = summary["totals"]
        if folders:
            out["folders"] = summary["folders"]
        return out

    @app.post("/sources/{name}/survey")
    async def source_survey(name: str, request: Request):
        authed(request)
        s = _source(name)
        b = await _body(request)
        if set(b) - {"restart"} or not isinstance(b.get("restart", False), bool):
            raise _Refusal(400, "a survey step takes only restart (true/false)")
        return JSONResponse(await run_in_threadpool(_survey_step, s, b.get("restart", False)), headers=_NO_STORE)

    def _survey_step(s, restart: bool) -> dict:
        """Up to SURVEY_PAGES_PER_CALL pages of the listing of each of the source's survey roots, folded and saved
        (CAS) — resumable from the cursor; a step that loses the race to another moves nothing (409)."""
        name = _survey_name(s.name)
        have, gen = ledger.store.read(name)
        if have is None or restart:
            cur = {"state": {}, "roots": list(_src(s.survey_roots)), "i": 0, "cursor": None, "done": False,
                   "pages": 0, "started_at": _iso(clock())}
        else:
            cur = dict(have)
        for _ in range(SURVEY_PAGES_PER_CALL):
            if cur.get("done") or int(cur.get("i") or 0) >= len(cur.get("roots") or []):
                cur["done"], cur["finished_at"] = True, cur.get("finished_at") or _iso(clock())
                break
            root = cur["roots"][int(cur.get("i") or 0)]
            try:
                page = _src(s.page, root, cur.get("cursor"))
            except _Refusal as e:                      # 410: the source reset the cursor — start over in place
                if e.status != 410 or not cur.get("cursor"):
                    raise
                _reset_now(cur)
                root = cur["roots"][0]
                page = _src(s.page, root, None)
            srcmod.survey_add(cur["state"], page["entries"])
            cur["cursor"], cur["pages"] = page["cursor"], int(cur.get("pages") or 0) + 1
            if not page["has_more"]:
                cur["i"], cur["cursor"] = int(cur.get("i") or 0) + 1, None
        cur["updated_at"] = _iso(clock())
        saved = ledger.store.create(name, cur) if have is None else ledger.store.replace(name, cur, gen)
        if not saved:
            raise _Refusal(409, "another survey step moved it first — try again")
        return _survey_view(cur)

    def _reset_now(cur: dict) -> None:
        """After a 410 (the source reset the cursor): the survey starts over in place."""
        cur.update({"state": {}, "i": 0, "cursor": None, "pages": 0, "restarted_at": _iso(clock())})

    @app.get("/sources/{name}/survey")
    async def source_survey_read(name: str, request: Request):
        authed(request)
        _source(name)
        have, _ = await run_in_threadpool(ledger.store.read, _survey_name(name))
        if have is None:
            raise _Refusal(404, f"no survey yet — POST /sources/{name}/survey")
        return JSONResponse(_survey_view(have, folders=True), headers=_NO_STORE)

    def _imports() -> list:
        have, _ = ledger.store.read(IMPORTS)
        return list((have or {}).get("imports") or [])

    @app.get("/imports")
    async def imports_list(request: Request):
        authed(request)
        return JSONResponse({"imports": await run_in_threadpool(_imports)}, headers=_NO_STORE)

    # ---- the tenant, and what this run owes (docs/concierge-cloud-build-plan.md C9) ----------------------------
    # One routine per tenant reads this first: who the tenant is (from the hands' own deploy env, the one place a
    # tenant's values are set) and which chores are due — never a secret.
    ACTIVE_IMPORTS = ("queued", "listing", "copying")

    def _chores_view() -> tuple:
        """(the stored record or None, the effective view, errors). The env's timing is the default; a stored
        record that fails the factory's walls is NOT obeyed — the defaults are, and `errors` says why."""
        errors = []
        defaults = lambda: ch.effective(None, default_timezone=zone_name, default_morning_hour=morning_hour)  # noqa: E731
        try:
            stored, current, problem = directory().book.chores_state()
        except Exception as e:  # noqa: BLE001 — /tenant still answers with the defaults
            log.exception("chores: the record could not be read")
            return None, defaults(), [f"chores: the record could not be read ({type(e).__name__}); the defaults apply"]
        if problem:
            eff = defaults()
            eff["digest"] = current                     # an approved write can still replace the bad leaf
            return None, eff, [f"chores: {problem}; the defaults apply"]
        if stored is None:
            return None, defaults(), errors
        try:
            eff = ch.effective(ch.from_record(stored), default_timezone=zone_name, default_morning_hour=morning_hour)
        except Exception as e:  # noqa: BLE001 — from_record raises ValueError; anything else is still "not obeyed"
            eff = defaults()
            errors.append(f"chores: the stored record is not valid ({str(e)[:200]}); the defaults apply")
        eff["digest"] = current                         # what a compare-and-set compares: the STORED leaf's digest
        return stored, eff, errors

    def _tenant_view() -> dict:
        now = clock()
        _stored, eff, errors = _chores_view()
        t_zone_name, t_morning = eff["schedule"]["timezone"], eff["schedule"]["morning_hour"]
        local = datetime.fromtimestamp(now, ch.zone_of(t_zone_name))
        today = local.date().isoformat()
        on = {cid: row["enabled"] for cid, row in eff["chores"].items()}
        try:
            written = _morning_state(today, directory().book.custodian.story(today))
        except Exception as e:  # noqa: BLE001 — the run's first call still answers; the mark guards a retry
            log.exception("tenant: today's chapter could not be read")
            written = "unknown"
            errors.append(f"morning: today's chapter could not be read ({type(e).__name__})")
        active = [{k: e.get(k) for k in ("id", "source", "path_display", "project", "state")}
                  for e in _imports() if e.get("state") in ACTIVE_IMPORTS]
        lease, _ = ledger.store.read(STEP_LEASE)
        running = bool(lease and float(lease.get("until") or 0) > now)
        surveys = {}
        for name in sorted(sources or {}):
            have, _ = ledger.store.read(_survey_name(name))
            surveys[name] = {"survey": None if have is None else {
                k: (bool(have.get(k)) if k == "done" else have.get(k)) for k in ("done", "started_at", "finished_at")},
                "next": _survey_next(have, now) if on["survey_refresh"] else None}
        return {
            "now": _iso(now),
            "tenant": {
                "name": tenant.get("name") or None, "custodian": tenant.get("custodian") or None,
                "subject_label": subject_label or None,
                "mailbox": mail_from or None, "notify": notify or None,
                # how the run works the mailbox: `box` — through the hands' /mail/inbox, /mail/thread, /mail/labels and
                # /mail/draft (no Gmail connector); `read` — /mail/archive can read a message
                "mail": {"box": box is not None, "read": reader is not None},
                "directory": tenant.get("directory"), "directory_codebook": tenant.get("directory_codebook"),
                "drive_base": tenant.get("drive_base"),
                "sources": sorted(sources or {}),
                "folders": [{"uuid": u, "channel": c, "folder": f}
                            for (u, c), f in sorted((concierge_folders or {}).items())],
                "team_books": [{"uuid": u, "channel": c, "team": t} for (u, c), t in sorted(teams.items())],
                "timezone": t_zone_name, "morning_hour": t_morning},
            "chores": {
                "morning": {"due": on["morning"] and local.hour >= t_morning and written in ("absent", "written"),
                            "date": today, "local_time": local.isoformat(timespec="minutes"), "chapter": written},
                "imports": {"step": on["imports"] and bool(active) and not running, "step_running": running,
                            "active": active},
                "sources": surveys,
                "press_alerts": _press_due(on["press_alerts"], today, local.hour >= t_morning, errors),
                # the chores record (docs/concierge-chores-build-plan.md K1): which chores run, with which settings
                "record": {"source": eff["source"], "digest": eff["digest"], "chores": eff["chores"]}},
            "errors": errors}

    # ---- the press the alerts name (the `press_alerts` chore; press_alerts.py, content.press_candidates) ---------
    # Once a day the run asks for a step until it is done. The HANDS read the alerts and judge them by rules; the run
    # never sees a mail. A step files the links in the day's list first and marks the mails read after, so a crash in
    # between reads them again and lists nothing twice. Nothing is opened, saved to a press book or mailed here.
    PRESS_MARK = "press/alerts/{}.json"                 # {state: done, at}: the day owes nothing more
    PRESS_LABEL = "directory/press"
    PRESS_MAILS = 25                                    # mails a step reads
    PRESS_LOOKBACK = 45                                 # days of earlier lists a link is a repeat of
    PRESS_SHOWN = 10
    PRESS_TITLE = 160                                   # a stranger's title, as it goes into the custodian's mail

    def _press_subjects() -> list:
        """What the alerts are about, from the chores record; [] while the chore is off."""
        row = _chores_view()[1]["chores"]["press_alerts"]
        return [pa.subject(s["name"], spellings=s.get("spellings", ()), signs=s.get("signs", ()),
                           common=s.get("common", False)) for s in row["settings"].get("subjects", [])] \
            if row["enabled"] else []

    def _press_done(day: str) -> bool:
        have, _ = ledger.store.read(PRESS_MARK.format(day))
        return (have or {}).get("state") == "done"

    def _press_due(on: bool, day: str, hour: bool, errors: list) -> dict:
        out = {"due": False, "date": day}
        if not on:
            return out
        if box is None or not mail_from:
            errors.append("press_alerts: the chore is on, but the hands do not work the mailbox (CONCIERGE_MAIL_BOX)")
            return out
        try:
            out["due"] = hour and not _press_done(day)
        except Exception as e:  # noqa: BLE001 — /tenant still answers
            log.exception("press: today's mark could not be read")
            errors.append(f"press_alerts: today's mark could not be read ({type(e).__name__})")
        return out

    def _press_view(day: str, rec: Optional[dict]) -> dict:
        """What the run may tell the custodian: counts, and the first links that wait for a person."""
        rec = rec or {}
        links = rec.get("links") or []
        by = {v: [x for x in links if x["judgement"]["verdict"] == v] for v in pc.VERDICTS}

        def plain(text: str) -> str:                     # the only address shown is the article's own
            return pa.clean_text(re.sub(r"(?:https?://|www\.)\S+|\b[\w-]+(?:\.[\w-]+)*\.[^\W\d_]{2,}(?::\d+)?[/?]\S*", "[link]", text, flags=re.IGNORECASE), PRESS_TITLE)

        def row(x: dict) -> dict:
            return {"title": plain(x.get("title") or "") or "(no title)", "outlet": plain(x.get("outlet") or ""),
                    "url": x["url"], "reason": x["judgement"]["reason"]}
        return {"date": day, "path": pc.day_path(day), "updated_at": rec.get("updated_at"), "found": len(links), "about_us": len(by["yes"]), "to_confirm": len(by["unsure"]),
                "not_us": len(by["no"]), "show_about_us": [row(x) for x in by["yes"][:PRESS_SHOWN]],
                "show_to_confirm": [row(x) for x in by["unsure"][:PRESS_SHOWN]],
                "refused": pc.count_rows(rec.get("refused") or []),
                "unreadable_count": pc.count_rows(rec.get("unreadable") or []), "unreadable": [{**x, "title": plain(x.get("title") or "")} for x in rec.get("unreadable") or []][:PRESS_SHOWN],
                "ignored": rec.get("ignored") or 0}

    def _from_text(m: dict) -> str:
        """The From header's text, as written and as decoded, in lower case."""
        raw = ma._header((m.get("payload") or {}).get("headers"), "From")
        try:
            return f"{raw} {make_header(decode_header(raw))}".lower()
        except Exception:  # noqa: BLE001 — an encoding nobody knows: as written
            return raw.lower()

    def _press_mails(b: "mb.Box") -> tuple:
        """`([(Gmail id, what was read)], are there more)`: the unread alerts, then the custodian's `[press]` mails,
        oldest first. Any other message of those threads is left as it is; a thread that gives nothing takes no place."""
        out: list = []
        domain = mail_from.rsplit("@", 1)[1].lower()
        for query, forward in ((mb.ALERTS_QUERY, False), *([(mb.press_query(notify_key), True)] if notify_key else [])):
            ids, more = b.thread_ids(query, mb.SCAN)
            for tid in reversed(ids):
                if len(out) >= PRESS_MAILS:
                    return out, True
                try:
                    msgs = b.thread(tid, full=True).get("messages") or []
                except ma.NotFound:                      # deleted since the listing
                    continue
                for m in msgs:
                    if not {"UNREAD", "INBOX"} <= set(m.get("labelIds") or []):
                        continue
                    # by the header's TEXT, as Gmail's `from:` may match it: whatever the dispatcher's list leaves
                    # out is taken here, and a mail that only claims the address is counted as ignored
                    if not forward:
                        if pa.SENDER in _from_text(m):
                            out.append((str(m.get("id") or ""), pa.read_safely(pa.read_alert, m)))
                        continue
                    try:
                        about = ma.parse(m)
                    except Exception:  # noqa: BLE001 — not known to be the custodian's: untouched
                        log.warning("press: %s could not be parsed", m.get("id"))
                        continue
                    if about["from"].lower() != notify_key \
                            or not about["subject"].strip().lower().startswith(mb.PRESS_TAG):
                        continue
                    got = pa.read_safely(pa.read_forward, m, [notify_key], internal_domain=domain)
                    if got["status"] != "not-known":     # not proved to be theirs: untouched, as for any mail
                        out.append((about["gmail_id"], got))
            if more:
                return out, True
        return out, False

    def _press_step() -> dict:
        b = _box_on()
        subjects = _press_subjects()
        if not subjects:
            raise _Refusal(409, "the press_alerts chore is off")
        now = clock()
        day = datetime.fromtimestamp(now, ch.zone_of(_chores_view()[1]["schedule"]["timezone"])).date().isoformat()
        try:
            have = directory().book.press.day(day)
        except ValueError as e:
            raise _Refusal(502, str(e))
        if _press_done(day):
            return {**_press_view(day, have), "read": 0, "waiting": 0, "unmarked": 0, "damaged": [], "done": True}
        mails, more = _boxed(_press_mails, b)
        waiting: list = []
        fresh = [got for gid, got in mails if gid not in set((have or {}).get("mails") or [])]
        class _Already(Exception):
            """Another step filed these mails meanwhile: nothing to commit."""
        damaged: list = []
        if fresh:
            # the earlier lists are read BEFORE the one-writer lock: only today's can change under this step
            try:
                known, damaged = directory().book.press.known(day, days=PRESS_LOOKBACK)
            except Exception as e:  # noqa: BLE001
                log.exception("press: the earlier lists could not be read")
                raise _Refusal(503, f"the earlier press lists could not be read ({type(e).__name__}); nothing was marked")

            def fn(book, at):
                old = book.press.day(day) or {}          # again, inside the one-writer lock
                seen = set(old.get("mails") or [])
                new = [r for r in fresh if r["gmail_id"] not in seen]
                if not new:
                    raise _Already(old)
                got = pa.gather(new, subjects, known=known, start=old.get("links") or [])
                waiting[:] = got["waiting"]
                kept = [r["gmail_id"] for r in new if r["gmail_id"] not in waiting]
                if not kept and got["links"] == (old.get("links") or []):
                    raise _Already(old)                  # a full list, and only mails that still wait
                rec = pc.build_day(day=day, links=got["links"], updated_at=at,
                                   refused=[*(old.get("refused") or []), *(x for x in got["refused"] if x["gmail_id"] in kept)],
                                   unreadable=[*(old.get("unreadable") or []),
                                               *(x for x in got["unreadable"] if x["gmail_id"] in kept)],
                                   ignored=(old.get("ignored") or 0) + got["ignored"],
                                   repeats=(old.get("repeats") or 0) + got["repeats"],
                                   mails=[*(old.get("mails") or []), *kept])
                book.press.write(rec)
                return rec
            try:
                have = directory().write(fn, now=_iso(now), message=f"press: {len(fresh)} mail(s) read for {day}")
            except _Already as e:
                have = e.args[0]
            except Exception as e:  # noqa: BLE001 — nothing was marked: the next step reads the same mails again
                log.exception("press: the list of %s was not filed", day)
                raise _Refusal(503, f"the press list was not filed ({type(e).__name__}: {str(e)[:200]}); nothing was marked")
        unmarked = 0
        for gid, _got in mails:
            if gid in waiting:                           # its links did not all fit: unread, for tomorrow
                continue
            try:
                _relabel(b, "messages", gid, [PRESS_LABEL], ["UNREAD"])
            except ma.NotFound:
                pass
            except ma.ReadError as e:                    # listed already: the next step only marks it
                unmarked += 1
                log.warning("press: %s was not marked read (%s)", gid, e)
        done = not unmarked and (bool(waiting) or not more)
        if done:
            ledger.store.create(PRESS_MARK.format(day), {"state": "done", "at": _iso(now)})
        return {**_press_view(day, have), "read": len(mails), "waiting": len(waiting), "unmarked": unmarked,
                "damaged": damaged, "done": done}

    @app.post("/press/alerts/step")
    async def press_step(request: Request):
        if await _body(request):
            raise _Refusal(400, "the body is {}")
        return JSONResponse(await run_in_threadpool(_press_step), headers=_NO_STORE)

    @app.get("/press/alerts")
    async def press_day(request: Request):
        authed(request)
        day = request.query_params.get("date")

        def read() -> dict:
            try:
                return _press_view(day, directory().book.press.day(day))
            except ValueError as e:
                raise _Refusal(400, f"refused: {e}")
        return JSONResponse(await run_in_threadpool(read), headers=_NO_STORE)

    SURVEY_REFRESH_SECONDS = 24 * 3600                  # a done survey is refreshed once a day (C9: the run does it)

    def _survey_next(have: Optional[dict], now: float) -> Optional[str]:
        """What the run owes a source's survey: `start` (never surveyed), `continue` (a listing in progress), `restart`
        (done more than a day ago, so new folders are offered), or None."""
        if have is None:
            return "start"
        if not have.get("done"):
            return "continue"
        finished = cm.instant_of(have.get("finished_at"))
        if finished is None or now - finished.timestamp() >= SURVEY_REFRESH_SECONDS:
            return "restart"
        return None

    @app.get("/tenant")
    async def tenant_view(request: Request):
        authed(request)
        return JSONResponse(await run_in_threadpool(_tenant_view), headers=_NO_STORE)

    # ---- the chores record (docs/concierge-chores-build-plan.md K1) ---------------------------------------------
    # Read by the routine's bearer or the chores bearer. Written ONLY with the chores bearer, which the custodian
    # toolbox holds to make the custodian's own change: the routine can never change its own chores.

    def authed_chores_write(request: Request) -> None:
        if not chores_token:
            raise _Refusal(503, "the chores record cannot be written here (no chores bearer is configured)")
        got = request.headers.get("authorization", "").encode("utf-8")
        if not hmac.compare_digest(got, f"Bearer {chores_token}".encode("utf-8")):
            raise _Refusal(401, "unauthorized")

    def authed_chores_read(request: Request) -> None:
        got = request.headers.get("authorization", "").encode("utf-8")
        for t in (token, chores_token):
            if t and hmac.compare_digest(got, f"Bearer {t}".encode("utf-8")):
                return
        raise _Refusal(401, "unauthorized")

    @app.get("/chores")
    async def chores_read(request: Request):
        authed_chores_read(request)
        stored, eff, errors = await run_in_threadpool(_chores_view)
        return JSONResponse({"record": stored, "digest": eff["digest"], "effective": eff, "errors": errors},
                            headers=_NO_STORE)

    CHORES_SKEW = 300                                   # a proposed `updated_at` may run this far ahead of our clock

    def _chores_write(body: dict) -> tuple:
        if_digest = body.get("if_digest")
        if not isinstance(if_digest, str) or not (if_digest == ch.ABSENT or re.fullmatch(r"blake3:[0-9a-f]{64}", if_digest)):
            raise _Refusal(422, "if_digest is the digest of the record the proposal was made against, or 'absent'")
        sch = body.get("schedule") if isinstance(body.get("schedule"), dict) else {}
        # REQUIRED, not defaulted from the clock: the toolbox sends the approval's own instant, so a retry of a write
        # whose answer was lost builds the identical record and is recognised as a replay (the gate's finding 6)
        updated_at = body.get("updated_at")
        when = cm.instant_of(updated_at) if isinstance(updated_at, str) else None
        if when is None or when.timestamp() > clock() + CHORES_SKEW:
            raise _Refusal(422, "updated_at is required: the approval's ISO 8601 instant, not in the future")
        try:
            rec = ch.build_chores(template=body.get("template"), timezone=sch.get("timezone"),
                                  morning_hour=sch.get("morning_hour"), chores=body.get("chores"),
                                  updated_at=updated_at, updated_by=body.get("updated_by"),
                                  approved_by=body.get("approved_by"), request=body.get("request"),
                                  reason=body.get("reason"))
        except ValueError as e:
            raise _Refusal(422, str(e)[:500])
        want = ch.digest(rec)
        try:
            directory().write(lambda book, now: book.file_chores(rec, if_digest=if_digest), now=_iso(clock()),
                              message=f"concierge: chores {want[:19]}")
        except da.StaleChores as e:
            if e.current == want:                       # a replay of the write that already landed: done, once
                return rec, want, True
            raise _Refusal(409, f"the chores record changed since this proposal was made (now {e.current}); "
                                "propose again against the current record")
        return rec, want, False

    @app.post("/chores")
    async def chores_write(request: Request):
        authed_chores_write(request)
        try:
            body = await request.json()
        except ValueError:
            raise _Refusal(400, "the body is JSON")
        if not isinstance(body, dict):
            raise _Refusal(400, "the body is a JSON object")
        rec, want, replay = await run_in_threadpool(_chores_write, body)
        return JSONResponse({"digest": want, "record": rec, "replay": replay}, status_code=200 if replay else 201,
                            headers=_NO_STORE)

    # ---- residents (docs/residents-build-plan.md R2): the settings, the resident tier, invites ------------------
    # Three secrets, each opening its own routes only, none the hands' general bearer:
    #   - the residents SETTINGS bearer (the custodian toolbox, fulfilling an APPROVED request): GET/POST
    #     /residents/settings — the same compare-and-set semantics as /chores;
    #   - the RESIDENTS bearer (the portal): lookup, rights, invite, accept — resolved per request, never cached;
    #   - the invite SECRET: signs invite links (it never leaves the hands, so the portal cannot mint one).

    def _opportunistic() -> BackgroundTask:
        """Every residents call also works the invitation queue AFTER its answer has gone (cheap when nothing is
        due), so a retry that comes due later is worked without waiting for a new invite."""
        return BackgroundTask(_housekeeping)

    def _retry_seals_quietly() -> None:
        try:
            _retry_seals()
        except Exception:  # noqa: BLE001
            log.exception("residents: the seal retry failed")

    def _housekeeping() -> None:
        """The invitation/mail queue, then the copies whose seal must be retried (R4) — each on its own, so one
        failing never stops the other."""
        try:
            _drain()
        except Exception:  # noqa: BLE001
            log.exception("residents: the queue drain failed")
        try:
            _retry_seals()
        except Exception:  # noqa: BLE001
            log.exception("residents: the seal retry failed")

    def _bearer(request: Request, secret: str, what: str) -> None:
        if not secret:
            raise _Refusal(503, f"the residents routes are not open here (no {what} is configured)")
        got = request.headers.get("authorization", "").encode("utf-8")
        if not hmac.compare_digest(got, f"Bearer {secret}".encode("utf-8")):
            raise _Refusal(401, "unauthorized")

    async def _json_object(request: Request) -> dict:
        try:
            body = await request.json()
        except ValueError:
            raise _Refusal(400, "the body is JSON")
        if not isinstance(body, dict):
            raise _Refusal(400, "the body is a JSON object")
        return body

    def _residents_settings_view() -> dict:
        book = directory().book
        stored, current, problem = book.residents_settings_state()
        eff = book.residents_settings()
        errors = [f"residents settings: {eff['problem']}; the defaults apply"] if eff.get("problem") else []
        return {"record": None if problem else stored, "digest": current, "effective": eff, "errors": errors}

    @app.get("/residents/settings")
    async def residents_settings_read(request: Request):
        _bearer(request, residents_settings_token, "residents settings bearer")
        return JSONResponse(await run_in_threadpool(_residents_settings_view), headers=_NO_STORE,
                            background=_opportunistic())

    def _residents_settings_write(body: dict) -> tuple:
        if_digest = body.get("if_digest")
        if not isinstance(if_digest, str) or not (if_digest == rs.ABSENT
                                                  or re.fullmatch(r"blake3:[0-9a-f]{64}", if_digest)):
            raise _Refusal(422, "if_digest is the digest of the record the proposal was made against, or 'absent'")
        # REQUIRED, not defaulted from the clock: a retry of a write whose answer was lost builds the identical record
        # and is recognised as a replay (as /chores)
        updated_at = body.get("updated_at")
        when = cm.instant_of(updated_at) if isinstance(updated_at, str) else None
        if when is None or when.timestamp() > clock() + CHORES_SKEW:
            raise _Refusal(422, "updated_at is required: the approval's ISO 8601 instant, not in the future")
        # the logo is the logo route's alone (R5c): a settings write carries the STORED logo forward, whatever the
        # body says — read now; if the record changes before the write, the compare-and-set refuses it anyway, and a
        # replay (the stored record IS this write) carries the same logo, so it is still recognised
        stored = directory().book.residents_settings_state()[0]
        kept = stored.get("logo_cid") if isinstance(stored, dict) else None
        try:
            rec = rs.build_from_body({**body, "logo_cid": kept if isinstance(kept, str) else None})
        except ValueError as e:
            raise _Refusal(422, str(e)[:500])
        want = rs.digest(rec)
        try:
            directory().write(lambda book, now: book.file_residents_settings(rec, if_digest=if_digest),
                              now=_iso(clock()), message=f"concierge: residents settings {want[:19]}")
        except da.StaleResidentsSettings as e:
            if e.current == want:                       # a replay of the write that already landed: done, once
                return rec, want, True
            raise _Refusal(409, f"the residents settings changed since this proposal was made (now {e.current}); "
                                "propose again against the current record")
        return rec, want, False

    @app.post("/residents/settings")
    async def residents_settings_write(request: Request):
        _bearer(request, residents_settings_token, "residents settings bearer")
        body = await _json_object(request)
        rec, want, replay = await run_in_threadpool(_residents_settings_write, body)
        return JSONResponse({"digest": want, "record": rec, "replay": replay}, status_code=200 if replay else 201,
                            headers=_NO_STORE, background=_opportunistic())

    # -- the place's logo (R5c) ------------------------------------------------------------------------------------
    # The custodian's to give (the SETTINGS bearer, never the portal's): the raw image as the body, read with a
    # streaming cap; PNG, JPEG or WebP by its bytes (never SVG), at most 512 KB and 2048 px; decoded and RE-ENCODED
    # here (`content.residents_logo`), so no metadata survives; kept beside the settings record and named in it by
    # CID, compare-and-set against the record's digest like every settings write. `DELETE` removes it, and a new logo
    # replaces it: the record forgets the old CID and its leaf is unfiled from the live tree in the SAME commit (the
    # bytes stay only in the book's history). The portal reads it with ITS bearer (`GET /residents/logo`).

    def _logo_change(request: Request) -> dict:
        q = request.query_params
        if_digest = q.get("if_digest")
        if not isinstance(if_digest, str) or not re.fullmatch(r"blake3:[0-9a-f]{64}", if_digest):
            raise _Refusal(422, "if_digest is the digest of the settings record the change was approved against")
        updated_at = q.get("updated_at")
        when = cm.instant_of(updated_at) if isinstance(updated_at, str) else None
        if when is None or when.timestamp() > clock() + CHORES_SKEW:
            raise _Refusal(422, "updated_at is required: the approval's ISO 8601 instant, not in the future")
        return {"if_digest": if_digest, "updated_at": updated_at,
                **{k: q.get(k) for k in ("updated_by", "approved_by", "request", "reason")}}

    def _residents_logo_write(data: Optional[bytes], change: dict) -> tuple:
        cid = cid_of_bytes(data) if data is not None else None
        if_digest = change["if_digest"]
        built = {}

        def apply(book, _now):
            stored, current, problem = book.residents_settings_state()
            if current != if_digest:
                raise da.StaleResidentsSettings(current)
            if stored is None or problem:
                raise _Refusal(409, "there is no residents settings record to put a logo in; set the settings first")
            try:
                base = rs.from_record(stored)
            except ValueError:
                raise _Refusal(409, "the stored residents settings fail their walls; repair them first") from None
            rec = rs.with_logo(base, logo_cid=cid, updated_at=change["updated_at"],
                               **{k: change[k] for k in ("updated_by", "approved_by", "request", "reason")})
            if data is not None and book.residents_logo(cid) is None:
                book.file_residents_logo(data, cid)
            previous = base.get("logo_cid")
            if previous and previous != cid:                # replaced or removed: out of the live tree, same commit
                book.unfile_residents_logo(previous)
            book.file_residents_settings(rec, if_digest=if_digest)
            built["rec"] = rec
            return rec

        try:
            directory().write(apply, now=_iso(clock()), message=f"concierge: residents logo {(cid or 'removed')[:24]}")
        except da.StaleResidentsSettings as e:
            # a replay of the change that already landed: applying it again to what is stored changes nothing
            stored = directory().book.residents_settings_state()[0]
            try:
                again = rs.with_logo(rs.from_record(stored), logo_cid=cid, updated_at=change["updated_at"],
                                     **{k: change[k] for k in ("updated_by", "approved_by", "request", "reason")})
            except ValueError:
                again = None
            if again is not None and rs.digest(again) == e.current \
                    and (cid is None or directory().book.residents_logo(cid) is not None):
                return again, e.current, True
            raise _Refusal(409, f"the residents settings changed since this change was approved (now {e.current}); "
                                "approve it again against the current record")
        except ValueError as e:
            raise _Refusal(422, str(e)[:500])
        rec = built["rec"]
        return rec, rs.digest(rec), False

    @app.put("/residents/settings/logo")
    async def residents_logo_put(request: Request):
        _bearer(request, residents_settings_token, "residents settings bearer")
        change = _logo_change(request)
        from content import residents_logo as rl
        raw = await _bounded_body(request, rl.MAX_BYTES)
        if not raw:
            raise _Refusal(422, "the body is the logo's image; DELETE /residents/settings/logo removes it")
        try:
            data, ctype = await run_in_threadpool(rl.normalise, raw)
        except rl.LogoRefused as e:
            raise _Refusal(e.status, e.reason)
        rec, want, replay = await run_in_threadpool(_residents_logo_write, data, change)
        return JSONResponse({"digest": want, "logo_cid": rec.get("logo_cid"), "content_type": ctype,
                             "size": len(data), "record": rec, "replay": replay},
                            status_code=200 if replay else 201, headers=_NO_STORE)

    @app.delete("/residents/settings/logo")
    async def residents_logo_delete(request: Request):
        _bearer(request, residents_settings_token, "residents settings bearer")
        change = _logo_change(request)
        rec, want, replay = await run_in_threadpool(_residents_logo_write, None, change)
        return JSONResponse({"digest": want, "logo_cid": None, "record": rec, "replay": replay}, headers=_NO_STORE)

    def _residents_logo_read() -> tuple:
        from content import residents_logo as rl
        book = directory().book
        cid = book.residents_settings().get("logo_cid")
        if not cid:
            raise _Refusal(404, "no logo")
        data = book.residents_logo(cid)
        ctype = rl.content_type_of(data or b"")
        if data is None or not ctype:
            raise _Refusal(404, "no logo")
        return data, ctype, cid

    @app.get("/residents/logo")
    async def residents_logo_get(request: Request):
        """The place's logo for the portal (its own bearer): the bytes, their type, and the CID (as the ETag and in
        `X-Logo-Cid`); 304 on a matching `If-None-Match`; 404 when no logo is set."""
        _bearer(request, residents_token, "residents bearer")
        data, ctype, cid = await run_in_threadpool(_residents_logo_read)
        head = {"ETag": f'"{cid}"', "X-Logo-Cid": cid, "Cache-Control": "private, no-cache",
                "X-Content-Type-Options": "nosniff"}
        if request.headers.get("if-none-match", "").strip() in (f'"{cid}"', cid):
            return Response(status_code=304, headers=head)
        return Response(data, media_type=ctype, headers=head)

    def _ordered(rights: frozenset) -> list:
        return [r for r in rs.RIGHTS if r in rights]

    NOT_ACTIVE = "not an active resident"

    def _resident_rights(rid: str) -> dict:
        """ONE answer for anything that is not a portal holder — unknown, pending, retired, malformed, or an
        actant's address the current settings do not name in `rights` — so the portal's bearer learns nothing about
        who else is in the directory. An opted-in active actant (R2d) answers under its ss58."""
        if not isinstance(rid, str) or not (rs.RESIDENT_ID_RE.fullmatch(rid) or da.is_ss58(rid)):
            raise _Refusal(404, NOT_ACTIVE)
        rights = directory().book.portal_holder_rights(rid)
        if rights is None:
            raise _Refusal(404, NOT_ACTIVE)
        return {"id": rid, "rights": _ordered(rights)}

    @app.get("/residents/rights")
    async def residents_rights(request: Request):
        _bearer(request, residents_token, "residents bearer")
        out = await run_in_threadpool(_resident_rights, request.query_params.get("id") or "")
        return JSONResponse(out, headers=_NO_STORE, background=_opportunistic())

    # -- the portal's sign-in code (R12a) -----------------------------------------------------------------------
    # The portal's Login mints the code; the HANDS word the mail, from their own template and the tenant name in the
    # residents settings — the portal sends `{email, code}` and no text, so its bearer (the most exposed secret of
    # the estate) cannot be used to mail anything but a six-digit code. The answer is the SAME 202 for every
    # well-formed ask — unknown, pending, retired, over a cap, or a transport failure — and the mail (if any) is sent
    # AFTER the answer, so neither the status nor the time to answer says who is a resident (R2b's uniform-answer
    # rule). Sign-in has its OWN caps (`signin_sends` and the `signin` daily count): never the buckets invitations
    # and job mail spend.

    signin_sends: dict = {}                              # recipient → recent sign-in send times (one instance)

    def _signin_text(code: str, tenant: str) -> tuple:
        return (f"Your sign-in code for {tenant}",
                f"Your code is {code}.\n\n"
                "It lasts ten minutes and can be used once. If you did not ask for it, nothing has happened to your "
                "account — you can ignore this.\n\n"
                f"— {tenant}\n")

    def _signin_record(outcome: str, key: str, **extra) -> None:
        """The status ledger's line for one sign-in mail that reached a resident's address (or was held by a cap):
        the address as a tag, never in clear. Nothing is recorded for an address that is nobody."""
        try:
            ledger.store.create(f"residents/signin/{_iso(clock())[:10]}/{uuid.uuid4().hex}.json",
                                {"email_tag": rs.email_tag(key), "outcome": outcome, "at": _iso(clock()), **extra})
        except Exception:  # noqa: BLE001 — the ledger line is the record, not the gate
            log.exception("residents: a sign-in mail's ledger line was not written")

    def _signin_send(key: str, code: str) -> None:
        """Runs after the 202. The recipient gate NOW (an ACTIVE resident at a CONFIRMED address, or an OPTED-IN
        active actant at one of its own emails — R2d), then the caps."""
        try:
            book = directory().book
            holder = book.portal_holder_by_email(key)
        except Exception:  # noqa: BLE001 — nobody is waiting; fail closed
            log.exception("residents: the directory could not be read for a sign-in code; none was sent")
            return
        if holder is None:
            log.info("residents: a sign-in code for an address that is not an active resident was not sent")
            return
        rid = holder["holder_id"]
        t = clock()
        with send_lock:
            recent = [x for x in signin_sends.get(key, ()) if t - x < 3600]
            if len(recent) >= SIGNIN_PER_RECIPIENT_PER_HOUR:
                log.warning("residents: sign-in codes for %s tripped the hourly cap (%d)", rid,
                            SIGNIN_PER_RECIPIENT_PER_HOUR)
                _signin_record("capped-hour", key, resident_id=rid)
                return
            signin_sends[key] = recent + [t]
        try:
            _contact_send_slot(key, kind="signin", limit=SIGNIN_SENDS_PER_DAY)
        except _Refusal as e:
            log.warning("residents: sign-in codes for %s tripped the daily cap (%d; %s)", rid, SIGNIN_SENDS_PER_DAY,
                        e.status)
            _signin_record("capped-day", key, resident_id=rid)
            return
        try:
            tenant = str(book.residents_settings().get("tenant_name") or "").strip() or "the residents portal"
        except Exception:  # noqa: BLE001 — the name is cosmetic; the mail still goes
            tenant = "the residents portal"
        subject, body = _signin_text(code, _plain(tenant, 80))
        try:
            raw = build_message(sender=mail_from, to=key, subject=subject, body=body)
            sent = mailer.send(raw)
        except (MailError, ValueError) as e:
            log.warning("residents: a sign-in code was not sent (%s)", type(e).__name__)
            _signin_record("failed", key, resident_id=rid)
            return
        log.info("residents: sign-in code %s sent", sent.get("id"))
        _signin_record("sent", key, resident_id=rid, message_id=sent.get("id"))

    @app.post("/residents/mail/signin-code")
    async def residents_signin_code(request: Request):
        _bearer(request, residents_token, "residents bearer")
        if mailer is None:
            raise _Refusal(503, "no mail path is configured here")
        b = await _json_object(request)
        if set(b) != {"email", "code"}:
            raise _Refusal(400, "the body is exactly {email, code}")
        try:
            key = rs.check_email(b.get("email"))
        except ValueError:
            raise _Refusal(400, "email is one address")
        code = b.get("code")
        if not isinstance(code, str) or not SIGNIN_CODE.fullmatch(code):
            raise _Refusal(400, "code is six digits")
        return JSONResponse({"accepted": True}, status_code=202, headers=_NO_STORE,
                            background=BackgroundTask(_signin_send, key, code))

    def _invite_count_name(inviter: str) -> str:
        import hashlib
        return (f"residents/invites/by/{_iso(clock())[:10]}/"
                f"{hashlib.sha256(inviter.encode('utf-8')).hexdigest()[:32]}.json")

    def _invite_slot(inviter: str, limit: int) -> None:
        """One of the inviter's `limit` invitation ATTEMPTS for today (UTC), counted in the status store — durable
        across restarts. An attempt is counted whatever its outcome and never given back: a refund on a conflict
        would let an inviter probe addresses without limit (the #871 gate, finding 3)."""
        name = _invite_count_name(inviter)
        for _ in range(8):
            if limit < 1:
                break
            if ledger.store.create(name, {"count": 1}):
                return
            have, gen = ledger.store.read(name)
            n = int((have or {}).get("count") or 0)
            if n >= limit:
                break
            if ledger.store.replace(name, {"count": n + 1}, gen):
                return
        else:
            raise _Refusal(409, "the inviter's count kept moving — try again")
        raise _Refusal(429, f"that inviter has sent the {limit} invitations a day the settings allow")

    INVITE_PREFIX = "residents/invites"
    QUEUE_NAME = f"{INVITE_PREFIX}/queue.json"          # the durable queue: job ids, CAS-updated
    UNSENT_GRACE = 120                                  # a queued or freshly invited entry is live at least this long
    MARK_RETRIES = 6                                    # tries (with backoff) to record that a mail went
    JOB_LEASE = 300                                     # a job being worked is not taken again for this long
    JOB_MAX_ATTEMPTS = 8
    drain_lock = threading.Lock()

    def _mark_name(rid: str) -> str:
        return f"{INVITE_PREFIX}/mailed/{rid}.json"

    def _job_name(job_id: str) -> str:
        return f"{INVITE_PREFIX}/jobs/{job_id}.json"

    def _mark_state(mark: dict) -> str:
        """`queued` (nothing sent yet), `sending` (a send began — it may have gone), `sent`, `unsent` (the send
        definitively failed). R2's marks carried only `sent: bool`. Anything else is unknown, and unknown is LIVE."""
        st = mark.get("state")
        if st is None:
            return "sent" if mark.get("sent") else "unsent"
        return st if st in ("queued", "sending", "sent", "unsent") else "unknown"

    def _invite_dead(rid: str, now: float) -> bool:
        """Whether the PENDING invite `rid` can never be accepted any more, so its address may be invited afresh.
        FAILS CLOSED: only a definitively unsent invite (after the grace) or an expired one is dead. A send that began
        (`sending`, however slow) or an unknown state is live until the link expires. A missing mark (an entry written
        straight to the directory) is dead only once its `invited_at` is older than the grace."""
        mark, _ = ledger.store.read(_mark_name(rid))
        if not mark:
            rec = directory().book.read_resident(rid) or {}
            at = cm.instant_of(rec.get("invited_at")) if isinstance(rec.get("invited_at"), str) else None
            return at is not None and now - at.timestamp() >= UNSENT_GRACE
        if now >= float(mark.get("exp") or 0):
            return True
        if _mark_state(mark) in ("queued", "unsent"):
            return now - float(mark.get("at") or 0) >= UNSENT_GRACE
        return False

    def _kill_invite(rid: str) -> None:
        """Mark the jti of `rid`'s invite revoked (its resident is retired too, so this is a second wall)."""
        try:
            mark, _ = ledger.store.read(_mark_name(rid))
            jti = (mark or {}).get("jti")
            if not jti:
                return
            name = f"{INVITE_PREFIX}/jti/{jti}.json"
            have, gen = ledger.store.read(name)
            if have and have.get("used_at") is None:
                ledger.store.replace(name, {**have, "used_at": clock(), "revoked": True}, gen)
        except Exception:  # noqa: BLE001 — the retired resident already refuses the link
            log.exception("residents: an old invite's jti was not revoked")

    def _set_mark(rid: str, change: dict, *, tries: int = 1, backoff: float = 0.0) -> bool:
        """Merge `change` into `rid`'s mark by compare-and-set; True once it landed."""
        delay = backoff
        for i in range(max(1, tries)):
            try:
                mark, gen = ledger.store.read(_mark_name(rid))
                if mark is None:
                    return False
                if ledger.store.replace(_mark_name(rid), {**mark, **change}, gen):
                    return True
            except Exception:  # noqa: BLE001 — retried; the caller decides what a failure means
                log.exception("residents: the invite mark of %s could not be updated", rid)
            if i + 1 < tries and delay:
                time.sleep(delay)
                delay *= 2
        return False

    # -- the durable queue ------------------------------------------------------------------------------------------

    # The queue carries two kinds of item, worked the same way (lease, retry with backoff, give up, poison, the
    # `sending` mark that is never sent twice): an INVITATION (no `kind`, R2b) and a JOB MAIL (`kind: job_mail`, R6).

    def _queue_add(job_id: str) -> bool:
        """`job_id` in the queue (appended once; already there is fine)."""
        for _ in range(16):
            have, gen = ledger.store.read(QUEUE_NAME)
            if have is None:
                if ledger.store.create(QUEUE_NAME, {"jobs": [job_id]}):
                    return True
                continue
            jobs = list(have.get("jobs") or [])
            if job_id in jobs:
                return True
            if ledger.store.replace(QUEUE_NAME, {"jobs": jobs + [job_id]}, gen):
                return True
        return False

    def _enqueue(job: dict) -> None:
        if not ledger.store.create(_job_name(job["id"]), job) or not _queue_add(job["id"]):
            raise _Refusal(409, "the invitation could not be queued — try again")

    def _enqueue_once(job: dict) -> bool:
        """Queue `job` under its DETERMINISTIC id, at most once: an item already stored is never queued again (a
        replayed transition mails nobody twice); one stored but not yet done is put back in the queue if a crash
        left it out. True when this call queued it."""
        if ledger.store.create(_job_name(job["id"]), job):
            if not _queue_add(job["id"]):
                raise RuntimeError("the queue kept moving")
            return True
        have, _ = ledger.store.read(_job_name(job["id"]))
        if isinstance(have, dict) and have.get("state") != "done":
            _queue_add(job["id"])
        return False

    def _dequeue(job_id: str) -> None:
        for _ in range(16):
            have, gen = ledger.store.read(QUEUE_NAME)
            if have is None or job_id not in (have.get("jobs") or []):
                return
            if ledger.store.replace(QUEUE_NAME, {"jobs": [j for j in have["jobs"] if j != job_id]}, gen):
                return

    def _job_update(job_id: str, change: dict) -> None:
        for _ in range(8):
            have, gen = ledger.store.read(_job_name(job_id))
            base = have if isinstance(have, dict) else {}       # a poisoned job may not even be an object
            if have is None or ledger.store.replace(_job_name(job_id), {**base, **change}, gen):
                return

    def _job_finish(job_id: str, outcome: str) -> None:
        _job_update(job_id, {"state": "done", "outcome": outcome, "lease_until": None})
        _dequeue(job_id)

    def _job_retry(job: dict, why: str) -> None:
        n = int(job.get("attempts") or 0) + 1
        if n >= JOB_MAX_ATTEMPTS:
            log.error("residents: queue job %s gave up after %d attempts (%s)", job["id"], n, why)
            _job_finish(job["id"], "failed")
            return
        log.warning("residents: queue job %s will be retried (%s)", job["id"], why)
        _job_update(job["id"], {"state": "queued", "attempts": n, "lease_until": None,
                                "next_at": clock() + min(3600, 60 * 2 ** n)})

    def _poisoned(job: Any) -> Optional[str]:
        """Why a stored job can never be worked, or None."""
        if not isinstance(job, dict):
            return "not an object"
        if job.get("kind") is not None:
            return _mail_poisoned(job) if job.get("kind") == "job_mail" else "an unknown kind"
        try:
            rs.check_email(job.get("email"))
            inviter = job.get("inviter")
            if not rs.RESIDENT_ID_RE.fullmatch(str(job.get("resident_id"))) \
                    or not (inviter == rs.CUSTODIAN_INVITER or rs.RESIDENT_ID_RE.fullmatch(str(inviter))):
                return "a malformed resident id"
            if not re.fullmatch(r"[A-Za-z0-9_-]{16,64}", str(job.get("jti"))):
                return "a malformed jti"
            int(job["exp"])
            float(job["at"])
        except (ValueError, TypeError, KeyError) as e:
            return f"a missing or malformed field ({type(e).__name__})"
        return None

    def _process_job(job_id: str) -> bool:
        """Claim and work ONE queued invitation; True if it was due and claimed. A malformed job is dropped as
        poisoned (logged); ANY failure while working a claimed job is a retry (attempts go up; it gives up after
        JOB_MAX_ATTEMPTS) — a broken job never loops forever."""
        now = clock()
        job, gen = ledger.store.read(_job_name(job_id))
        if job is None or (isinstance(job, dict) and job.get("state") == "done"):
            _dequeue(job_id)
            return False
        why = _poisoned(job)
        if why:
            log.error("residents: queue job %s is poisoned (%s); dropped", job_id, why)
            _job_finish(job_id, "poisoned")
            return False
        try:
            if float(job.get("lease_until") or 0) > now or float(job.get("next_at") or 0) > now:
                return False
        except (ValueError, TypeError):
            pass                                        # a broken schedule is due now
        job = {**job, "id": job_id, "state": "working", "lease_until": now + JOB_LEASE}
        if not ledger.store.replace(_job_name(job_id), job, gen):
            return False
        try:
            (_work_job_mail if job.get("kind") == "job_mail" else _work_job)(job_id, job)
        except Exception as e:  # noqa: BLE001 — every failure of a claimed job is counted, never a silent loop
            log.exception("residents: queue job %s failed", job_id)
            _job_retry(job, f"{type(e).__name__}")
        return True

    def _work_job(job_id: str, job: dict) -> None:
        """mark → directory → jti → mail, each step idempotent on the job's pre-minted resident id and jti. Never
        reported to the caller; failures are logged and retried."""
        rid, key, jti, exp = job["resident_id"], job["email"], job["jti"], int(job["exp"])
        # 1. the mark FIRST — before the directory holds the entry, so no re-invite ever sees a live invite unmarked
        ledger.store.create(_mark_name(rid), {"email_tag": rs.email_tag(key), "jti": jti, "exp": exp,
                                              "at": float(job["at"]), "state": "queued"})
        mark, _ = ledger.store.read(_mark_name(rid))
        state = _mark_state(mark or {})
        if state in ("sending", "sent", "unknown"):     # a send began on an earlier attempt: never a second mail
            _job_finish(job_id, "sent" if state == "sent" else "sending")
            return
        # 2. the directory entry
        book = directory().book
        have = book.read_resident(rid)
        if have is None:
            eff = book.residents_settings()
            if not eff.get("domain"):
                _job_retry(job, "no portal domain")
                return
            if job["inviter"] != rs.CUSTODIAN_INVITER:      # the custodian's own invite (R2c) needs no right
                rights = book.resident_rights(job["inviter"])
                if rights is None or "may_invite" not in rights:
                    log.info("residents: invitation job %s dropped: the inviter no longer holds may_invite", job_id)
                    _job_finish(job_id, "inviter")
                    return
            held = book.pending_holder(key)
            replacing = held if held and held != rid and _invite_dead(held, clock()) else None
            try:
                have = directory().write(
                    lambda bk, n: bk.invite_resident(key, job["inviter"], now=n, resident_id=rid, replacing=replacing),
                    now=_iso(clock()), message="concierge: a resident invited")
            except da.ResidentConflict:
                log.info("residents: invitation job %s was for an address already held; nothing sent", job_id)
                _set_mark(rid, {"state": "unsent", "void": True})
                _job_finish(job_id, "taken")
                return
            except Exception as e:  # noqa: BLE001 — retried
                _job_retry(job, f"the directory write failed ({type(e).__name__})")
                return
            if replacing:
                _kill_invite(replacing)
        if have.get("status") != "pending" or key not in (have.get("emails_pending") or []):
            _job_finish(job_id, "superseded")             # retired or replaced meanwhile: its link is dead anyway
            return
        # 3. the single-use jti
        ledger.store.create(f"{INVITE_PREFIX}/jti/{jti}.json",
                            {"resident_id": rid, "email_tag": rs.email_tag(key), "exp": exp, "used_at": None})
        # 4. the mail — at most once: `sending` is recorded BEFORE the send and counts as live until expiry
        eff = book.residents_settings()
        if not eff.get("domain"):
            _job_retry(job, "no portal domain")
            return
        link = rs.invite_url(eff["domain"], rs.mint_invite(residents_invite_secret.encode("utf-8"), resident_id=rid,
                                                           email=key, jti=jti, exp=exp))
        who = eff.get("tenant_name") or "the tenant"
        body = (f"You have been invited to the {who} residents portal.\n\n"
                f"To accept, open this link within 7 days:\n{link}\n\n"
                "You will be asked for a code sent to this address. The link works once. If you did not expect "
                "this, ignore it: nothing happens unless you open it.\n\n"
                f"— mnem concierge · {who}\n")
        try:
            raw = build_message(sender=mail_from, to=key, subject=f"[{who}] You are invited to residents", body=body)
        except ValueError as e:
            _set_mark(rid, {"state": "unsent", "at": clock()})
            _job_finish(job_id, f"unsendable: {str(e)[:80]}")
            return
        t = clock()
        with send_lock:
            recent = [x for x in sends.get(key, ()) if t - x < 3600]
            if len(recent) >= MAIL_PER_RECIPIENT_PER_HOUR:
                _job_retry(job, "the recipient's hourly cap")
                return
            sends[key] = recent + [t]
        if not _set_mark(rid, {"state": "sending", "sending_at": t}, tries=MARK_RETRIES, backoff=0.05):
            _job_retry(job, "the mark could not be set to sending")      # nothing sent: safe to retry
            return
        try:
            sent = mailer.send(raw)
        except MailRefused as e:
            # a DEFINITE refusal (Gmail answered 4xx): not sent — the entry may be re-invited after the grace, and
            # this job retries
            _set_mark(rid, {"state": "unsent", "at": clock()}, tries=MARK_RETRIES, backoff=0.05)
            _job_retry(job, f"the mail was refused ({e})")
            return
        except BaseException as e:  # noqa: BLE001 — a timeout, a transport error, a 5xx: it MAY have gone
            # never retried: the mark stays `sending`, live until the link expires — at most one mail
            log.error("residents: the invitation for %s may or may not have gone (%s); it stays live", rid,
                      type(e).__name__)
            _job_finish(job_id, "sending")
            return
        if not _set_mark(rid, {"state": "sent", "sent_at": clock()}, tries=MARK_RETRIES, backoff=0.05):
            # fail closed: the mark stays `sending`, which is live until expiry — never a second mail
            log.error("residents: invitation %s went but its mark could not be updated; it stays live", rid)
        log.info("residents: invitation %s sent for %s", sent.get("id"), rid)
        _job_finish(job_id, "sent")

    # -- job mail (docs/residents-build-plan.md R6) ---------------------------------------------------------------
    # Sent BY THE HANDS when a job moves (there is no "send a mail" route for the portal): each move that owes mail
    # queues one item per recipient, under an id derived from (job, the move's place in the history, recipient) — so
    # a replayed move queues nothing new and nobody is mailed twice. The item is worked by the invitation queue's
    # worker: the recipient gate is applied WHEN IT IS SENT (an ACTIVE resident who is still a member of the job,
    # mailed at a CONFIRMED address — never a pending one), the durable daily cap and the hourly cap hold, a
    # definite refusal is retried, an unknown outcome is never sent again. The body is the hands' own plain text:
    # the job's kind and title, what to do, and a link — never a subtitle line, a file's contents, the assigner's
    # instructions or a reviewer's notes (plan §1.5: those are read after signing in).
    JOB_MAIL_TO = {"assigned": ("assignee",), "submitted": ("reviewer",),
                   "changes_requested": ("assignee", "assigner"), "approved": ("assignee", "assigner"),
                   "withdrawn": ("assignee", "reviewer")}
    JOB_MAIL_HEAD = {"assigned": "A job for you", "submitted": "A submission to review",
                     "changes_requested": "Changes were asked for on a job", "approved": "A job was approved",
                     "withdrawn": "A job was withdrawn"}
    JOB_MAIL_DO = {
        ("assigned", "assignee"): "open the job, work through it, and submit it when you are done.",
        ("submitted", "reviewer"): "open the job and review the submission: approve it, or ask for changes.",
        ("changes_requested", "assignee"): "open the job, read the reviewer's notes, and submit it again.",
        ("changes_requested", "assigner"): "nothing for now: the assignee will submit it again.",
        ("approved", "assignee"): "nothing more: your work was approved. Thank you.",
        ("approved", "assigner"): "accept the approved work back from your reading room.",
        ("withdrawn", "assignee"): "nothing: the job was withdrawn and needs no more work.",
        ("withdrawn", "reviewer"): "nothing: the job was withdrawn and needs no more review.",
    }

    def _job_mail_id(job_id: str, seq: int, rid: str) -> str:
        import hashlib
        return hashlib.sha256(f"job-mail\n{job_id}\n{seq}\n{rid}".encode("utf-8")).hexdigest()[:24]

    def _job_mail_people(job: dict, roles: tuple) -> set:
        people = set()
        for role in roles:
            people |= {"assigner": {job.get("assigned_by")}, "assignee": set(job.get("assigned_to") or ()),
                       "reviewer": set(job.get("reviewers") or ())}[role]
        return {p for p in people if isinstance(p, str)}

    def _enqueue_job_mail(job: dict) -> int:
        """Queue the mail the job's LAST move owes (one item per recipient; the mover is never mailed about their
        own move; an actant works in its own room and is not mailed here). Never raises: the move has landed, and a
        mail that could not be queued is logged (a retry of the same call queues it then)."""
        if mailer is None or not residents_link_secret:
            return 0
        try:
            hist = job["history"]
            seq, last = len(hist) - 1, hist[-1]
            roles = JOB_MAIL_TO.get(last["to"])
            if not roles:
                return 0
            if last["to"] == "withdrawn" and not any(h["to"] == "assigned" for h in hist):
                return 0                                 # never told of it (R4: its copy never landed): nothing to undo
            n = 0
            for rid in sorted(_job_mail_people(job, roles) - {last.get("by")}):
                if not rs.RESIDENT_ID_RE.fullmatch(rid):
                    continue
                n += _enqueue_once({"id": _job_mail_id(job["job_id"], seq, rid), "kind": "job_mail",
                                    "job_id": job["job_id"], "seq": seq, "to_status": last["to"],
                                    "resident_id": rid, "jti": rs.new_jti(), "at": clock(), "state": "queued",
                                    "attempts": 0, "next_at": 0})
            return n
        except Exception:  # noqa: BLE001 — the move stands; the mail is the part that failed
            log.exception("residents: the mail for a move of job %s could not be queued", job.get("job_id"))
            return 0

    def _mail_poisoned(job: dict) -> Optional[str]:
        try:
            rj.check_job_id(job.get("job_id"))
            if not rs.RESIDENT_ID_RE.fullmatch(str(job.get("resident_id"))):
                return "a malformed resident id"
            seq = job.get("seq")
            if isinstance(seq, bool) or not isinstance(seq, int) or not 0 <= seq < rj.MAX_HISTORY:
                return "a malformed move number"
            if job.get("to_status") not in JOB_MAIL_TO:
                return "a move that owes no mail"
            if not re.fullmatch(r"[A-Za-z0-9_-]{16,64}", str(job.get("jti"))):
                return "a malformed jti"
            float(job["at"])
        except (ValueError, TypeError, KeyError) as e:
            return f"a missing or malformed field ({type(e).__name__})"
        return None

    def _item_mark(job_id: str, change: dict) -> bool:
        """Merge `change` into a queue item by compare-and-set, with a few tries; True once it landed."""
        delay = 0.05
        for i in range(MARK_RETRIES):
            try:
                have, gen = ledger.store.read(_job_name(job_id))
                if not isinstance(have, dict):
                    return False
                if ledger.store.replace(_job_name(job_id), {**have, **change}, gen):
                    return True
            except Exception:  # noqa: BLE001 — retried
                log.exception("residents: queue item %s could not be updated", job_id)
            if i + 1 < MARK_RETRIES:
                time.sleep(delay)
                delay *= 2
        return False

    def _job_mail_text(job: dict, to_status: str, role: str, who: str, link: str) -> tuple:
        kind = str(job.get("kind") or "job").replace("_", " ")
        title = _plain((job.get("subject") or {}).get("title"), rj.TITLE_CHARS).strip() or "(untitled)"
        head = JOB_MAIL_HEAD[to_status]
        due = job.get("due") if isinstance(job.get("due"), str) and re.fullmatch(r"\d{4}-\d\d-\d\d", job["due"]) \
            else None
        body = (f"{head}.\n\n"
                f"Kind: {kind}\n"
                f"Title: {title}\n"
                + (f"Due: {due}\n" if due and to_status in ("assigned", "submitted", "changes_requested") else "")
                + f"\nWhat to do: {JOB_MAIL_DO[(to_status, role)]}\n\n"
                f"Open the job:\n{link}\n\n"
                "The link opens the residents portal, where you sign in with a code sent to this address; it does "
                "not sign you in by itself. It is yours alone and works for 14 days.\n\n"
                f"— mnem concierge · {who}\n")
        return f"[{who}] {head}: {kind}", body

    def _next_utc_day(t: float) -> float:
        return (int(t) // 86400 + 1) * 86400 + 60

    def _work_job_mail(job_id: str, job: dict) -> None:
        """One job mail: the gate NOW, the caps, `sending` recorded BEFORE the send, at most one mail."""
        rid, jid, seq = job["resident_id"], job["job_id"], int(job["seq"])
        if job.get("mail_state") in ("sending", "sent"):  # a send began on an earlier attempt: never a second mail
            _job_finish(job_id, job["mail_state"])
            return
        if mailer is None or not residents_link_secret:
            _job_retry(job, "job mail is not configured")
            return
        book = directory().book
        idx, _ = ledger.store.read(f"{JOBS_PREFIX}/id/{jid}.json")
        path = (idx or {}).get("path")
        rec = book.read_job(path) if isinstance(path, str) else None
        if rec is None or rec.get("job_id") != jid:
            _job_finish(job_id, "no such job")
            return
        hist = rec.get("history") or []
        if seq >= len(hist) or hist[seq].get("to") != job["to_status"]:
            _job_finish(job_id, "not that move")
            return
        roles = [r for r in JOB_MAIL_TO[job["to_status"]] if r in rj.roles_of(rec, rid)]
        if not roles:
            _job_finish(job_id, "not a recipient of that move")
            return
        # the recipient gate, NOW: an active resident, at a CONFIRMED address (never a pending one)
        if book.resident_rights(rid) is None:
            _job_finish(job_id, "not an active resident")
            return
        who_rec = book.read_resident(rid) or {}
        confirmed = [e for e in (who_rec.get("emails") or []) if isinstance(e, str)]
        if who_rec.get("status") != "active" or not confirmed:
            _job_finish(job_id, "no confirmed address")
            return
        key = rs.check_email(confirmed[0])
        eff = book.residents_settings()
        if not eff.get("domain"):
            _job_retry(job, "no portal domain")
            return
        who = eff.get("tenant_name") or "the tenant"
        exp = int(clock()) + rs.JOB_LINK_TTL_SECONDS
        link = rs.job_url(eff["domain"], jid, rs.mint_job_link(residents_link_secret.encode("utf-8"), job_id=jid,
                                                                resident_id=rid, jti=job["jti"], exp=exp))
        subject, body = _job_mail_text(rec, job["to_status"], roles[0], who, link)
        try:
            raw = build_message(sender=mail_from, to=key, subject=subject, body=body)
        except ValueError as e:
            _job_finish(job_id, f"unsendable: {str(e)[:80]}")
            return
        t = clock()
        with send_lock:
            recent = [x for x in sends.get(key, ()) if t - x < 3600]
            if len(recent) >= MAIL_PER_RECIPIENT_PER_HOUR:
                _job_retry(job, "the recipient's hourly cap")
                return
            sends[key] = recent + [t]
        try:
            _contact_send_slot(key, kind="residents", limit=RESIDENT_SENDS_PER_DAY)
        except _Refusal as e:
            if e.status != 429:
                _job_retry(job, "the recipient's daily count kept moving")
                return
            n = int(job.get("attempts") or 0) + 1
            if n >= JOB_MAX_ATTEMPTS:
                log.error("residents: job mail %s gave up: the recipient's daily cap", job_id)
                _job_finish(job_id, "failed")
                return
            log.warning("residents: job mail %s waits for tomorrow (the recipient's daily cap)", job_id)
            _job_update(job_id, {"state": "queued", "attempts": n, "lease_until": None, "next_at": _next_utc_day(t)})
            return
        if not _item_mark(job_id, {"mail_state": "sending", "sending_at": t, "link_exp": exp}):
            _job_retry(job, "the item could not be marked sending")          # nothing sent: safe to retry
            return
        try:
            sent = mailer.send(raw)
        except MailRefused as e:
            _item_mark(job_id, {"mail_state": "unsent"})
            _job_retry({**job, "mail_state": "unsent"}, f"the mail was refused ({e})")
            return
        except BaseException as e:  # noqa: BLE001 — a timeout, a transport error, a 5xx: it MAY have gone
            log.error("residents: job mail %s may or may not have gone (%s); it is not sent again", job_id,
                      type(e).__name__)
            _job_finish(job_id, "sending")
            return
        if not _item_mark(job_id, {"mail_state": "sent", "sent_at": clock(), "message_id": sent.get("id")}):
            log.error("residents: job mail %s went but its item could not be updated; it stays sending", job_id)
        log.info("residents: job mail %s sent (%s of job %s)", sent.get("id"), job["to_status"], jid)
        _job_finish(job_id, "sent")

    RERUN_NAME = f"{INVITE_PREFIX}/drain-rerun.json"
    MAX_PASSES = 50

    def _drain_unlocked() -> None:
        """Pass over the queue, RE-READ each time, until a pass finds no due job (a job queued during a pass is
        worked by the next one)."""
        for _ in range(MAX_PASSES):
            have, _ = ledger.store.read(QUEUE_NAME)
            worked = 0
            for job_id in list((have or {}).get("jobs") or []):
                try:
                    worked += bool(_process_job(job_id))
                except Exception:  # noqa: BLE001 — one job never stops the queue
                    log.exception("residents: invitation job %s failed", job_id)
            if not worked:
                return

    def _rerun_take() -> bool:
        """Whether a 'run again' was asked for; clears it."""
        have, gen = ledger.store.read(RERUN_NAME)
        if have is None:
            return False
        ledger.store.delete(RERUN_NAME, gen)
        return True

    def _drain() -> None:
        """Work the queue. A drain that finds another one running leaves a DURABLE 'run again' flag and tries the
        lock once more; the holder checks the flag after releasing and runs again — so no job queued while a drain
        runs is left unworked."""
        for _ in range(MAX_PASSES):
            if not drain_lock.acquire(blocking=False):
                ledger.store.create(RERUN_NAME, {"at": clock()})
                if not drain_lock.acquire(blocking=False):
                    return                              # the holder will see the flag after it releases
            try:
                _rerun_take()
                _drain_unlocked()
                try:
                    _charge_sweep(throttled=True)       # the charges approved jobs still owe (R8), retried
                except Exception:  # noqa: BLE001 — logged; the list is durable, the next drain tries again
                    log.exception("residents: the charge sweep failed")
            finally:
                drain_lock.release()
            have, _ = ledger.store.read(RERUN_NAME)
            if have is None:
                return

    app.state.residents_drain = _drain                  # tests reach the queue worker through these
    app.state.residents_drain_unlocked = _drain_unlocked
    app.state.residents_drain_lock = drain_lock

    def _invite(b: dict) -> dict:
        """POST /residents/invite → 202 {accepted, expires_at}, the SAME answer for every well-formed, in-cap request
        — a new address, a taken one, mail down — and the answer is given BEFORE any of that is known: the directory
        write and the mail happen in the background from a durable queue in the status store, failures are logged
        and retried, never reported to the caller. Status, body and timing tell the inviter nothing about the
        address (the #871 gate's timing and error-path oracle).

        Refused synchronously, because they are about the INVITER, not the address: a malformed body (400), an
        inviter that is not an active resident holding may_invite in the current settings (403), no portal domain
        (409), and the inviter's daily cap (429; every accepted request spends a slot, never refunded).

        The recipient gate's ONE exception: exactly one invitation mail, to the pending address of the entry the job
        created. Never a second mail while that invite is live; a DEAD invite (expired unused, or definitively
        unsent) is replaced. Resident creation relies on the hands running as ONE instance (`--max-instances 1`).

        The portal (services/residents, not wired yet) therefore tells the inviter "if that address can be invited,
        an invitation is on its way" — never "sent" or "already a member"."""
        try:
            key = rs.check_email(b.get("email"))
        except ValueError as e:
            raise _Refusal(400, str(e)[:300])
        inviter = b.get("invited_by")
        if not isinstance(inviter, str) or not rs.RESIDENT_ID_RE.fullmatch(inviter):
            raise _Refusal(400, "invited_by is a resident id (res-<12 hex>); an actant invites through its own "
                                "signed route")
        book = directory().book
        eff = book.residents_settings()
        if not eff.get("domain"):
            raise _Refusal(409, "the residents settings name no portal domain: nothing can be invited to")
        rights = book.resident_rights(inviter)            # read NOW, from the current settings
        if rights is None or "may_invite" not in rights:
            raise _Refusal(403, "the inviter is not an active resident holding may_invite")
        limit = int((eff.get("invite_limits") or {}).get("per_inviter_per_day", rs.DEFAULT_INVITES_PER_DAY))
        _invite_slot(inviter, limit)
        return _queue_invite(key, inviter)

    def _queue_invite(key: str, inviter: str, reason: Optional[str] = None) -> dict:
        """The invitation job, queued; the uniform answer. Shared by the resident's and the custodian's invite."""
        now = clock()
        exp = int(now) + rs.INVITE_TTL_SECONDS
        job = {"id": secrets.token_hex(12), "email": key, "inviter": inviter, "resident_id": da.new_resident_id(),
               "jti": rs.new_jti(), "exp": exp, "at": now, "state": "queued", "attempts": 0, "next_at": 0}
        if reason:
            job["reason"] = reason                      # the custodian's note, kept with the job (never mailed)
        _enqueue(job)
        return {"accepted": True, "expires_at": _iso(exp)}

    CUSTODIAN_REASON_CHARS = 200

    def _custodian_invite(b: dict) -> dict:
        """POST /residents/settings/invite (R2c) → the same 202 {accepted, expires_at} as `_invite`, for every
        well-formed, in-cap request, from the same durable queue and with the same single mail. A tenant with no
        residents can only get its first this way: `_invite` needs an inviter who is already one.

        The inviter is recorded as exactly `rs.CUSTODIAN_INVITER` — never a resident id, and the body cannot name
        one (`invited_by` is not read here). Refused synchronously: a malformed body (400), no portal domain (409),
        and the custodian's own daily cap (429; `invite_limits.custodian_per_day`, counted under the custodian
        marker, which no resident id can equal)."""
        try:
            key = rs.check_email(b.get("email"))
        except ValueError as e:
            raise _Refusal(400, str(e)[:300])
        reason = b.get("reason")
        if reason is not None:
            if not isinstance(reason, str) or len(reason) > CUSTODIAN_REASON_CHARS \
                    or re.search(r"[\x00-\x1f\x7f]", reason):
                raise _Refusal(400, f"reason is one line of at most {CUSTODIAN_REASON_CHARS} characters")
            reason = reason.strip() or None
        eff = directory().book.residents_settings()
        if not eff.get("domain"):
            raise _Refusal(409, "the residents settings name no portal domain: nothing can be invited to")
        limit = int((eff.get("invite_limits") or {}).get("custodian_per_day", rs.DEFAULT_CUSTODIAN_INVITES_PER_DAY))
        _invite_slot(rs.CUSTODIAN_INVITER, limit)
        return _queue_invite(key, rs.CUSTODIAN_INVITER, reason)

    @app.post("/residents/invite")
    async def residents_invite(request: Request):
        _bearer(request, residents_token, "residents bearer")
        if mailer is None:
            raise _Refusal(503, "mail is not configured on these hands")
        if not residents_invite_secret:
            raise _Refusal(503, "invitations are not open here (no invite secret is configured)")
        body = await _json_object(request)
        out = await run_in_threadpool(_invite, body)
        # the work runs AFTER the answer has gone
        return JSONResponse(out, status_code=202, headers=_NO_STORE, background=BackgroundTask(_drain))

    @app.post("/residents/settings/invite")
    async def residents_custodian_invite(request: Request):
        """The custodian invites an address (R2c) — the settings bearer only, never the portal's."""
        _bearer(request, residents_settings_token, "residents settings bearer")
        if mailer is None:
            raise _Refusal(503, "mail is not configured on these hands")
        if not residents_invite_secret:
            raise _Refusal(503, "invitations are not open here (no invite secret is configured)")
        body = await _json_object(request)
        out = await run_in_threadpool(_custodian_invite, body)
        return JSONResponse(out, status_code=202, headers=_NO_STORE, background=BackgroundTask(_drain))

    @app.post("/residents/invites/drain")
    async def residents_invites_drain(request: Request):
        """Work the invitation queue now (retries come due on their own schedule). The portal's bearer OR the hands'
        own (the hourly routine calls it, `skills/mnem-concierge/run.md` §R) — the one residents route the routine's
        bearer opens, because it can only make the hands do work they already owe: it never sends anything a queued
        job would not, and the answer says nothing about any job."""
        got = request.headers.get("authorization", "").encode("utf-8")
        if not any(t and hmac.compare_digest(got, f"Bearer {t}".encode("utf-8")) for t in (residents_token, token)):
            raise _Refusal(401, "unauthorized")
        if not residents_token or mailer is None:
            # the routine reports this as `residents: off`, not an outage (run.md §R)
            raise _Refusal(503, "residents are not configured on these hands")
        await run_in_threadpool(_drain)                     # its failure reaches the routine (a 500)
        # the copies whose seal or assign is owed (R4) are retried AFTER the answer: a seal may stream gigabytes
        return JSONResponse({"ok": True}, headers=_NO_STORE, background=BackgroundTask(_retry_seals_quietly))

    def _retire(b: dict) -> dict:
        rid = b.get("resident_id")
        if not isinstance(rid, str) or not rs.RESIDENT_ID_RE.fullmatch(rid):
            raise _Refusal(400, "resident_id is res-<12 hex>")
        if directory().book.read_resident(rid) is None:
            raise _Refusal(404, "no such resident")
        rec = directory().write(lambda bk, n: bk.retire_resident(rid, now=n), now=_iso(clock()),
                                message="concierge: a resident retired")
        _kill_invite(rid)
        return {"resident_id": rid, "status": rec["status"], "retired_at": rec.get("retired_at")}

    @app.post("/residents/retire")
    async def residents_retire(request: Request):
        """The custodian retires a resident (pending or active) — the settings bearer only. A pending invite's link
        dies with it; an active resident resolves to nobody and holds no right from the next request on."""
        _bearer(request, residents_settings_token, "residents settings bearer")
        body = await _json_object(request)
        return JSONResponse(await run_in_threadpool(_retire, body), headers=_NO_STORE, background=_opportunistic())

    INVALID_INVITE = "this invitation is not valid"

    def _accept(b: dict) -> dict:
        """POST /residents/invite/accept. The portal calls this ONLY after the person has ALSO passed an email
        one-time code at the invited address (the token proves the link reached them; the code proves they read
        that mailbox now). Verified here: the signature, the `residents-invite` scope, expiry, the address matching
        the pending one, the jti unused, and the INVITER still an active resident holding may_invite in the
        CURRENT settings (revoking or retiring an inviter cancels their outstanding links; the custodian's own
        invite, `invited_by` = "custodian" (R2c), is cancelled only by retiring the pending resident) — then the
        jti is marked used (single use) and the resident confirmed."""
        try:
            key = rs.check_email(b.get("email"))
        except ValueError:
            raise _Refusal(400, "email is one address")
        try:
            claim = rs.verify_invite(residents_invite_secret.encode("utf-8"), b.get("token"), now=int(clock()))
        except rs.InviteInvalid:
            raise _Refusal(403, INVALID_INVITE)
        if not hmac.compare_digest(claim["email_tag"], rs.email_tag(key)):
            raise _Refusal(403, INVALID_INVITE)
        if not re.fullmatch(r"[A-Za-z0-9_-]{16,64}", claim["jti"]):
            raise _Refusal(403, INVALID_INVITE)
        name = f"{INVITE_PREFIX}/jti/{claim['jti']}.json"
        have, gen = ledger.store.read(name)
        if not have or have.get("used_at") is not None or have.get("resident_id") != claim["resident_id"]:
            raise _Refusal(403, INVALID_INVITE)
        book = directory().book
        pending = book.pending_resident(claim["resident_id"])
        if pending is None or key not in (pending.get("emails_pending") or []):
            raise _Refusal(403, INVALID_INVITE)
        invited_by = str(pending.get("invited_by") or "")
        if invited_by != rs.CUSTODIAN_INVITER:              # the custodian's own invite (R2c) needs no right
            inviter_rights = book.holder_rights(invited_by)
            if inviter_rights is None or "may_invite" not in inviter_rights:
                raise _Refusal(403, INVALID_INVITE)
        if not ledger.store.replace(name, {**have, "used_at": clock()}, gen):
            raise _Refusal(403, INVALID_INVITE)         # a concurrent accept took it first
        try:
            rec = directory().write(lambda bk, now: bk.confirm_resident(claim["resident_id"], key, now=now),
                                    now=_iso(clock()), message="concierge: a resident confirmed")
        except BaseException as e:
            try:                                        # nothing was confirmed: the link may be tried again
                cur, g2 = ledger.store.read(name)
                if cur is not None:
                    ledger.store.replace(name, {**cur, "used_at": None}, g2)
            except Exception:  # noqa: BLE001
                log.exception("residents: an invite's jti was not released")
            if isinstance(e, (ValueError, RuntimeError)):
                log.warning("residents: an accept for %s did not land (%s)", claim["resident_id"], e)
                # never echo the record: a conflict's text names another holder's path
                raise _Refusal(409, "the invitation could not be accepted")
            raise
        return {"resident_id": rec["resident_id"], "status": rec["status"], "emails": list(rec["emails"])}

    @app.post("/residents/invite/accept")
    async def residents_accept(request: Request):
        _bearer(request, residents_token, "residents bearer")
        if not residents_invite_secret:
            raise _Refusal(503, "invitations are not open here (no invite secret is configured)")
        body = await _json_object(request)
        return JSONResponse(await run_in_threadpool(_accept, body), headers=_NO_STORE, background=_opportunistic())

    # ---- residents' jobs (docs/residents-build-plan.md R3): jobs, submissions, reviews, one book per set -------
    # Behind the portal's bearer, each call names the ACTING resident and is re-checked NOW against the current
    # settings and directory: active, may_assign to create, may_review to review, and membership of the job for
    # anything about one job — a non-member gets the SAME 404 as an unknown job. Every write also carries the
    # portal's attestation (plan §1.4): the resident's confirmed `email` and `session` (sha256 hex of the portal
    # session id, never the id), stored in the record's `by`.
    #
    # The set → common book map lives in the status store. A new set's jobs wait in awaiting_book and the set is
    # listed as owed a book (GET …/pending-books); the custodian side reports the book with POST …/book-ready (the
    # settings bearer), which binds it only for a set that is waiting and only to a book these hands can OPEN;
    # POST …/book-unbind corrects a mistaken binding while no job of the set has begun. Every change to a set's
    # state, and every job creation, runs under ONE lock (`jobs_lock`) — the hands are one instance (module
    # docstring), so a create and a book-ready can never interleave.
    JOBS_PREFIX = "residents/jobs"
    SETS_PREFIX = "residents/sets"
    PENDING_BOOKS = f"{SETS_PREFIX}/pending.json"
    NO_JOB = "no such job"
    LIST_MAX = 200                                       # jobs one list call reads (most recent months first)
    _SESSION_TAG = re.compile(r"[0-9a-f]{64}")
    jobs_lock = threading.RLock()
    app.state.residents_jobs_lock = jobs_lock            # tests check the copy is sealed with it NOT held

    def _cas(name: str, change: Callable[[Optional[dict]], dict]) -> dict:
        """Read-modify-write one status document under compare-and-set (create when absent)."""
        for _ in range(16):
            have, gen = ledger.store.read(name)
            want = change(have)
            if have is None:
                if ledger.store.create(name, want):
                    return want
            elif want == have or ledger.store.replace(name, want, gen):
                return want
        raise _Refusal(409, "the residents' job records kept moving — try again")

    # sharded lists in the status store: `<base>/months.json` names the months, `<base>/<YYYY-MM>.json` holds that
    # month's items — no document grows with the whole history
    def _shard_add(base: str, month: str, item: str) -> None:
        def add(cur: Optional[dict]) -> dict:
            items = list((cur or {}).get("items") or [])
            return {"items": items if item in items else items + [item]}
        _cas(f"{base}/{month}.json", add)
        _cas(f"{base}/months.json", lambda cur: {"months": sorted(set((cur or {}).get("months") or []) | {month})})

    def _shard_months(base: str) -> list:
        have, _ = ledger.store.read(f"{base}/months.json")
        return [m for m in (have or {}).get("months") or [] if isinstance(m, str) and re.fullmatch(r"\d{4}-\d\d", m)]

    def _shard_items(base: str, month: str) -> list:
        have, _ = ledger.store.read(f"{base}/{month}.json")
        return [p for p in (have or {}).get("items") or [] if isinstance(p, str)]

    def _member_base(rid: str) -> str:
        return f"{JOBS_PREFIX}/member/{rid}"

    def _set_name(key: str) -> str:
        return f"{SETS_PREFIX}/{key}.json"

    def _set_jobs(key: str) -> str:
        return f"{SETS_PREFIX}/{key}/jobs"

    def _claim_name(work_book: str) -> str:
        """One book, one set (plan §1.2/§1.3): the create-only claim a binding takes on its book — keyed by the
        book's uuid ALONE, so the same book reported under another channel is still the one claim."""
        return f"residents/books/{pf.canonical_uuid(work_book, 'work_book')}.json"

    def _release_claim(claim: str, key: str) -> bool:
        """Drop `key`'s claim (absent, or another set's, is nothing to release); False if it could not be done."""
        for _ in range(8):
            try:
                held, gen = ledger.store.read(claim)
                if held is None or held.get("members_key") != key or ledger.store.delete(claim, gen):
                    return True
            except Exception:  # noqa: BLE001 — retried, then reported by the caller
                log.exception("residents: the claim %s could not be released", claim)
        return False

    def _active(rid) -> Optional[frozenset]:
        """The acting resident's rights NOW, or None when `rid` is not an active resident (or not a resident id:
        an actant acts through its own signed route, R4)."""
        if not isinstance(rid, str) or not rs.RESIDENT_ID_RE.fullmatch(rid):
            return None
        return directory().book.resident_rights(rid)

    def _attest(b: dict, rid: str) -> dict:
        """The portal's attestation of who acted: one of the resident's CONFIRMED addresses, and the session tag."""
        email, session = b.get("email"), b.get("session")
        try:
            key = rs.check_email(email)
        except ValueError:
            raise _Refusal(422, "email is the acting resident's confirmed address")
        rec = directory().book.read_resident(rid) or {}
        if key not in (rec.get("emails") or []):
            raise _Refusal(422, "email is the acting resident's confirmed address")
        if not isinstance(session, str) or not _SESSION_TAG.fullmatch(session):
            raise _Refusal(422, "session is sha256 hex of the portal session id (never the id itself)")
        return {"email": key, "session": session}

    def _job_of(job_id, rid) -> tuple:
        """(job, its path, the actor's rights) for a MEMBER of the job who is an active resident — anything else
        (a malformed or unknown id, a non-member, an inactive actor) is ONE 404."""
        rights = _active(rid)
        try:
            jid = rj.check_job_id(job_id)
        except ValueError:
            raise _Refusal(404, NO_JOB)
        if rights is None:
            raise _Refusal(404, NO_JOB)
        have, _ = ledger.store.read(f"{JOBS_PREFIX}/id/{jid}.json")
        path = (have or {}).get("path")
        job = directory().book.read_job(path) if isinstance(path, str) else None
        if job is None or job["job_id"] != jid or not rj.is_member(job, rid):
            raise _Refusal(404, NO_JOB)
        return job, path, rights

    def _job_people(ids, what: str, need: Optional[str] = None) -> list:
        if not isinstance(ids, list) or not ids:
            raise _Refusal(422, f"{what} is a non-empty list of resident ids")
        for x in ids:
            r = _active(x)
            if r is None:
                raise _Refusal(422, f"every one of {what} is an active resident")
            if need and need not in r:
                raise _Refusal(422, f"every one of {what} holds {need}")
        return ids

    def _pending(key: str, entry: Optional[dict]) -> None:
        """Add (entry) or drop (None) a set in the custodian's list of books owed."""
        def change(cur: Optional[dict]) -> dict:
            sets = dict((cur or {}).get("sets") or {})
            if entry is None:
                sets.pop(key, None)
            else:
                sets[key] = entry
            return {"sets": sets}
        _cas(PENDING_BOOKS, change)

    def _job_create(b: dict) -> tuple:
        rid = b.get("resident")
        rights = _active(rid)
        if rights is None:
            raise _Refusal(403, NOT_ACTIVE)
        if "may_assign" not in rights:
            raise _Refusal(403, "the resident does not hold may_assign")
        try:
            request_id = pf.canonical_uuid(b.get("request_id"), "request_id")
        except ValueError:
            raise _Refusal(422, "request_id is a uuid the portal chooses once per new job (retries resend it)")
        attest = _attest(b, rid)
        out, code, _job, _path = _file_new_job(
            assigner=rid, request_id=request_id, fp=Ledger.fingerprint("POST /residents/jobs", b), kind=b.get("kind"),
            assignees=b.get("assigned_to"), reviewers=b.get("reviewers"), subject=b.get("subject"),
            instructions=b.get("instructions") or "", due=b.get("due"), attest=attest)
        return out, code

    def _file_new_job(*, assigner: str, request_id: str, fp: str, kind, assignees, reviewers, subject, instructions,
                      due, attest: dict, before_new: Optional[Callable[[bool], None]] = None,
                      needs_copy: bool = False) -> tuple:
        """Create a job for `assigner` (whose right to assign the CALLER has checked, now) — or return the one this
        `request_id` already made. `(answer, status, job, path)`. `before_new(ready)` runs under the jobs lock just
        before a NEW job is built (`ready`: its set has a book) and may refuse."""
        book = directory().book
        eff = book.residents_settings()
        if kind not in eff.get("job_kinds_enabled", ()):
            raise _Refusal(422, f"the job kind {kind!r} is not enabled in the residents settings")
        assignees = _job_people(assignees, "assigned_to")
        reviewers = _job_people(reviewers, "reviewers", "may_review")
        rid = assigner
        try:
            key = rj.members_key(rid, assignees, reviewers)
        except ValueError as e:
            raise _Refusal(422, str(e)[:300])
        req_name = f"{JOBS_PREFIX}/request/{request_id}.json"
        members = sorted({rid, *assignees, *reviewers})
        with jobs_lock:
            req, _ = ledger.store.read(req_name)
            if req is not None:
                if req.get("fingerprint") != fp:
                    raise _Refusal(409, "that request_id was used for a different job")
                done = book.read_job(req.get("path") or "")
                if done is not None:                 # a retry of a create that landed: the same job, once
                    _enqueue_job_mail(done)          # queues only what a failure left unqueued (ids are per move)
                    return ({"job": rj.public_job(done), "members_key": key, "replay": True}, 200, done,
                            req.get("path"))
                job_id, created_at = req["job_id"], req["created_at"]   # it never landed: the same job again
            else:
                job_id, created_at = str(uuid.uuid4()), _iso(clock())
            have, _ = ledger.store.read(_set_name(key))
            ready = (have or {}).get("state") == "ready"
            if before_new is not None:
                before_new(ready)
            try:
                job = rj.build_job(assigned_by=rid, assigned_to=assignees, reviewers=reviewers,
                                   kind=kind, subject=subject, created_at=created_at,
                                   enabled_kinds=eff["job_kinds_enabled"],
                                   work_book=have["work_book"] if ready else None,
                                   instructions=instructions, due=due, job_id=job_id,
                                   attest=attest, needs_copy=needs_copy)
            except ValueError as e:
                raise _Refusal(422, str(e)[:500])
            path = rj.job_path(job["created_at"], job["job_id"])
            if req is None:
                ledger.store.create(req_name, {"fingerprint": fp, "job_id": job_id, "created_at": created_at,
                                               "path": path})
            month = created_at[:7]
            newly_owed = {"v": False}

            def into_set(cur: Optional[dict]) -> dict:
                cur = dict(cur or {"members": members, "work_book": None, "state": "pending_book", "awaiting": []})
                cur["members"] = members
                if cur.get("state") != "ready":
                    if not cur.get("filed_at"):
                        cur["filed_at"], newly_owed["v"] = created_at, True
                    awaiting = list(cur.get("awaiting") or [])
                    cur["awaiting"] = awaiting if path in awaiting else awaiting + [path]
                return cur
            got_set = _cas(_set_name(key), into_set)
            if got_set.get("state") != "ready":
                _pending(key, {"members": members, "filed_at": got_set.get("filed_at") or created_at})
                if newly_owed["v"]:
                    # the custodian creates books; the hands hold no route to file a governance request, so the
                    # ask is recorded (GET /residents/jobs/pending-books) and logged as the custodian's to do —
                    # never a chain write from here
                    log.warning("residents: custodian to do — create_book for the set %s (%d members) in "
                                "namespace %s; its jobs wait in awaiting_book until POST /residents/jobs/book-ready",
                                key[:16], len(members),
                                residents_books_namespace or "(unset: CONCIERGE_RESIDENTS_BOOKS_NAMESPACE)")
            _shard_add(_set_jobs(key), month, path)
            ledger.store.create(f"{JOBS_PREFIX}/id/{job_id}.json", {"path": path, "members_key": key})
            for m in members:
                _shard_add(_member_base(m), month, path)
            directory().write(lambda bk, n: bk.file_job(job), now=_iso(clock()), message="concierge: a job assigned")
        _enqueue_job_mail(job)                       # a job created `assigned` (its set has a book) mails its assignees
        return {"job": rj.public_job(job), "members_key": key, "replay": False}, 201, job, path

    @app.post("/residents/jobs")
    async def residents_job_create(request: Request):
        _bearer(request, residents_token, "residents bearer")
        body = await _json_object(request)
        out, code = await run_in_threadpool(_job_create, body)
        return JSONResponse(out, status_code=code, headers=_NO_STORE, background=_opportunistic())

    def _job_list(rid: str, month: str) -> dict:
        if _active(rid) is None:
            raise _Refusal(403, NOT_ACTIVE)
        base = _member_base(rid)
        months = sorted(_shard_months(base), reverse=True)
        if month:
            if month not in months:
                return {"jobs": [], "months": months, "more": False}
            months_read = [month]
        else:
            months_read = months
        book, out, seen, more = directory().book, [], set(), False
        for m in months_read:
            for path in reversed(_shard_items(base, m)):
                if path in seen:
                    continue
                if len(seen) >= LIST_MAX:
                    more = True
                    break
                seen.add(path)
                job = book.read_job(path)
                if job is not None and rj.is_member(job, rid):        # the RECORD decides, never the index alone
                    out.append(rj.public_job(job))
            if more:
                break
        return {"jobs": out, "months": months, "more": more}

    @app.get("/residents/jobs")
    async def residents_job_list(request: Request):
        _bearer(request, residents_token, "residents bearer")
        q = request.query_params
        return JSONResponse(await run_in_threadpool(_job_list, q.get("resident") or "", q.get("month") or ""),
                            headers=_NO_STORE)

    def _pending_books() -> dict:
        have, _ = ledger.store.read(PENDING_BOOKS)
        sets = (have or {}).get("sets") or {}
        # NS7: each entry names the namespace its create_book is filed in (None while the hands are given none)
        ns = residents_books_namespace or None
        return {"pending": [{"members_key": k, **v, "namespace": ns} for k, v in sorted(sets.items())]}

    @app.get("/residents/jobs/pending-books")
    async def residents_pending_books(request: Request):
        """The sets whose common book the custodian has yet to create (the custodian's settings bearer)."""
        _bearer(request, residents_settings_token, "residents settings bearer")
        return JSONResponse(await run_in_threadpool(_pending_books), headers=_NO_STORE)

    def _job_view(job_id: str, rid: str) -> dict:
        job, _path, _ = _job_of(job_id, rid)
        book, rounds = directory().book, []
        for n in range(1, book.submissions_count(job) + 1):
            sub = book.read_submission(job, n)
            reviews = [rj.public_record(r) for r in (book.read_review(job, n, x) for x in job["reviewers"])
                       if r is not None]
            rounds.append({"submission": rj.public_record(sub) if sub else None, "reviews": reviews})
        return {"job": rj.public_job(job), "submissions": rounds}

    @app.get("/residents/jobs/{job_id}")
    async def residents_job_read(job_id: str, request: Request):
        _bearer(request, residents_token, "residents bearer")
        return JSONResponse(await run_in_threadpool(_job_view, job_id, request.query_params.get("resident") or ""),
                            headers=_NO_STORE)

    def _moved(job: dict, to: str, rid: str) -> None:
        """The machine's two refusals, told apart: a move it does not have (409), a move that is not yours (403)."""
        need = rj.MACHINE.get(job["status"], {}).get(to)
        if need is None:
            raise _Refusal(409, f"a {job['status']} job does not move to {to}")
        if not rj.may_move(need, rj.roles_of(job, rid)):
            raise _Refusal(403, f"{job['status']} → {to} is the {rj.need_text(need)}'s move")

    def _land(path: str, seen: dict, stage: Callable[[Any], Any], message: str) -> None:
        """Write under the directory's lock, re-reading the job there: if it moved since it was checked, nothing
        is written (409) — two hands-ins or verdicts racing never both land."""
        def fn(bk, _now):
            cur = bk.read_job(path)
            if cur is None or rj.digest(cur) != rj.digest(seen):
                raise _Refusal(409, "the job changed meanwhile — read it again")
            stage(bk)
        directory().write(fn, now=_iso(clock()), message=message)

    def _job_transition(job_id: str, b: dict) -> dict:
        rid = b.get("resident")
        job, path, rights = _job_of(job_id, rid)
        to = b.get("to")
        if to not in rj.STATUSES:
            raise _Refusal(422, f"to is one of {list(rj.STATUSES)}")
        if to in ("submitted", "changes_requested", "approved"):
            raise _Refusal(422, f"a move to {to} carries its record: POST …/submissions or …/reviews")
        if to == "accepted":
            raise _Refusal(422, "accept-back is the assigner's own signed route (R4)")
        _moved(job, to, rid)
        if to == "withdrawn" and "may_assign" not in rights:
            raise _Refusal(403, "the resident no longer holds may_assign")
        attest = _attest(b, rid)
        try:
            new = rj.transition(job, to, by=rid, at=_iso(clock()), note=b.get("note") or "", attest=attest)
        except ValueError as e:
            raise _Refusal(422, str(e)[:300])
        _land(path, job, lambda bk: bk.file_job(new), f"concierge: a job {to}")
        _enqueue_job_mail(new)
        if to == "withdrawn":
            try:                                        # its copy's hold (R4) is given back at once
                _release_upload(new["job_id"], "withdrawn")
            except Exception:  # noqa: BLE001 — the sweep releases it later
                log.exception("residents: the copy of withdrawn job %s was not released", new["job_id"])
        return {"job": rj.public_job(new)}

    @app.post("/residents/jobs/{job_id}/transition")
    async def residents_job_transition(job_id: str, request: Request):
        _bearer(request, residents_token, "residents bearer")
        body = await _json_object(request)
        return JSONResponse(await run_in_threadpool(_job_transition, job_id, body), headers=_NO_STORE,
                            background=_opportunistic())

    def _job_submit(job_id: str, b: dict) -> tuple:
        rid = b.get("resident")
        job, path, _ = _job_of(job_id, rid)
        if "assignee" not in rj.roles_of(job, rid):
            raise _Refusal(403, "only an assignee submits")
        attest = _attest(b, rid)
        book = directory().book
        have = book.submissions_count(job)
        latest = book.read_submission(job, have) if have else None
        if latest is not None and job["status"] not in rj.SUBMITTABLE and rj.same_submission(
                latest, by=rid, files=b.get("files"), counts=b.get("counts"), notes=b.get("notes") or "",
                attest=attest):
            _enqueue_job_mail(job)
            return {"job": rj.public_job(job), "submission": rj.public_record(latest), "replay": True}, 200
        if job["status"] not in rj.SUBMITTABLE:
            raise _Refusal(409, f"a {job['status']} job takes no submission")
        files = b.get("files")
        if isinstance(files, list) and any(not isinstance(f, dict) or chg.cid_shape(f.get("cid")) is None
                                           for f in files):
            # R8: what a hand-in is paid on is counted from bytes that must hash to the CID it names — so a CID has
            # a shape the hands can verify (`charges.verify_cid`): blake3:<hex>, or the IPFS CIDv1 of the bookmark
            # profile (R4). A stored record of another shape still reads back; it is never charged on.
            raise _Refusal(422, "every submitted file names a CID the hands can verify (blake3:<64 hex>, or an IPFS "
                                "CIDv1 bafk…/bafy…)")
        if have >= rj.MAX_SUBMISSIONS:
            raise _Refusal(409, f"a job holds at most {rj.MAX_SUBMISSIONS} submissions")
        now = _iso(clock())
        try:
            sub = rj.build_submission(job_id=job["job_id"], n=have + 1, by=rid, at=now, files=b.get("files"),
                                      counts=b.get("counts"), notes=b.get("notes") or "", attest=attest)
            new = rj.transition(job, "submitted", by=rid, at=now, note=f"submission {have + 1}", attest=attest)
        except ValueError as e:
            raise _Refusal(422, str(e)[:300])

        def stage(bk):
            bk.file_submission(job, sub)
            bk.file_job(new)
        with handin_lock:                            # no upload into this round lands between the check and the land
            _handed_in(job, have + 1, sub["files"])
            _land(path, job, stage, f"concierge: submission {have + 1} on a job")
        _enqueue_job_mail(new)
        return {"job": rj.public_job(new), "submission": rj.public_record(sub), "replay": False}, 201

    @app.post("/residents/jobs/{job_id}/submissions")
    async def residents_job_submit(job_id: str, request: Request):
        _bearer(request, residents_token, "residents bearer")
        body = await _json_object(request)
        out, code = await run_in_threadpool(_job_submit, job_id, body)
        return JSONResponse(out, status_code=code, headers=_NO_STORE, background=_opportunistic())

    def _job_review(job_id: str, b: dict) -> tuple:
        rid = b.get("resident")
        job, path, rights = _job_of(job_id, rid)
        if "reviewer" not in rj.roles_of(job, rid):
            raise _Refusal(403, "only a reviewer of the job reviews it")
        if "may_review" not in rights:
            raise _Refusal(403, "the resident no longer holds may_review")
        attest = _attest(b, rid)
        book = directory().book
        n = b.get("submission")
        latest = book.submissions_count(job)
        if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= latest:
            raise _Refusal(422, "submission is the number of a submission on this job")
        verdict, notes, comments = b.get("verdict"), b.get("notes") or "", b.get("line_comments")
        mine = book.read_review(job, n, rid)
        if mine is not None:
            if rj.same_review(mine, verdict=verdict, notes=notes, line_comments=comments, attest=attest):
                _enqueue_job_mail(job)
                if _charge_due(job["job_id"]):       # finishes what a failure left; files nothing already filed
                    _charge_job(job, path)
                return {"job": rj.public_job(job), "review": rj.public_record(mine), "replay": True}, 200
            raise _Refusal(409, "you have already reviewed this submission")
        if n != latest:
            raise _Refusal(409, "only the latest submission is reviewed")
        if job["status"] != "submitted":
            raise _Refusal(409, f"a {job['status']} job is not waiting for a review")
        if verdict not in rj.VERDICTS:
            raise _Refusal(422, f"verdict is one of {list(rj.VERDICTS)}")
        now = _iso(clock())
        try:
            rev = rj.build_review(job_id=job["job_id"], submission=n, by=rid, at=now, verdict=verdict, notes=notes,
                                  line_comments=comments, attest=attest)
            new = rj.transition(job, rj.VERDICT_MOVES[verdict], by=rid, at=now, note=f"{verdict} submission {n}",
                                attest=attest)
        except ValueError as e:
            raise _Refusal(422, str(e)[:300])

        def stage(bk):
            bk.file_review(job, rev)
            bk.file_job(new)
        _land(path, job, stage, f"concierge: a review ({verdict}) on a job")
        _enqueue_job_mail(new)
        _charge_job(new, path)                       # approved: the charge it earns (R8), once
        return {"job": rj.public_job(new), "review": rj.public_record(rev), "replay": False}, 201

    @app.post("/residents/jobs/{job_id}/reviews")
    async def residents_job_review(job_id: str, request: Request):
        _bearer(request, residents_token, "residents bearer")
        body = await _json_object(request)
        out, code = await run_in_threadpool(_job_review, job_id, body)
        return JSONResponse(out, status_code=code, headers=_NO_STORE, background=_opportunistic())

    # ---- the portal's job pages (R5b): the subject and a round's files, read through the hands; the hand-in -------
    # The portal never opens a book. It reads a job's subtitle files through these routes (residents bearer, the
    # acting resident a MEMBER of the job — `_job_of`, the record decides), and hands in a round's edited `.vtt`
    # files one at a time through POST …/files: assignee only, job in_progress / changes_requested, `.vtt` only
    # (`rc.check_handin_name`), at most HANDIN_FILE_BYTES each and HANDIN_ROUND_BYTES a round. The hands compute each
    # file's CID from the bytes (the IPFS CIDv1 of the bookmark profile, `cid_of_bytes`, and its blake3 form —
    # the two shapes `charges.verify_cid` checks), write it to `/jobs/<YYYY-MM>/<id>/<n>/files/<name>` (n = the
    # round the NEXT submission takes; R4's approved-read and R8's charge read that same path), and record the CIDs
    # they wrote for (job, n) in the status store. A submission may cite only those (`_handed_in`): a CID from
    # another job or an earlier round is refused. A round never submitted is simply written over by the next try.
    HANDINS_PREFIX = "residents/handins"
    HANDIN_STATES = ("in_progress", "changes_requested")
    handin_lock = threading.Lock()

    def _handin_name(job_id: str, n: int) -> str:
        return f"{HANDINS_PREFIX}/{job_id}/{int(n)}.json"

    def _job_hand(job: dict) -> Any:
        """The job's common (work) book, opened here — 503 when no work books are wired, 409 when its set has no
        book here."""
        if work_books is None:
            raise _Refusal(503, "the job files are not open here (no work books are wired)")
        have, _ = ledger.store.read(_set_name(job["members_key"]))
        if (have or {}).get("state") != "ready" or have.get("work_book") != job.get("work_book"):
            raise _Refusal(409, "the job's set has no book here")
        return work_books(have["work_book"], int(have["work_channel"]))

    def _handed_in(job: dict, n: int, files: list) -> None:
        """Every file of round n's submission is one THESE hands wrote for this job and this round, under the CID
        they computed, and its bytes in the set's book still hash to it."""
        have, _ = ledger.store.read(_handin_name(job["job_id"], n))
        written = (have or {}).get("files") or {}
        hand = None
        for f in files:
            w = written.get(f["name"])
            if not isinstance(w, dict) or f["cid"] not in (w.get("cid"), w.get("blake3")):
                raise _Refusal(422, f"{f['name']}: a submission cites only files the hands wrote for this job and "
                                    "round (POST …/files), by the CID they gave")
            hand = hand or _job_hand(job)
            data = hand.read(rc.submission_file_path(job, n, f["name"]))
            if data is None or not chg.verify_cid(f["cid"], data):
                raise _Refusal(409, f"{f['name']} in the set's book is not the file the hands wrote; upload it again")

    def _subtitle_names(job: dict) -> frozenset:
        """The names a hand-in may take: the job's subject subtitle files, exactly as the record lists them."""
        return frozenset(f["name"] for f in (job.get("subject") or {}).get("files") or []
                         if f.get("role") == "subtitle")

    def _job_files(job_id: str, b: dict) -> dict:
        rid = b.get("resident")
        job, jpath, _ = _job_of(job_id, rid)
        if "assignee" not in rj.roles_of(job, rid):
            raise _Refusal(403, "only an assignee hands in files")
        if job["status"] not in HANDIN_STATES:
            raise _Refusal(409, f"a {job['status']} job takes no files")
        attest = _attest(b, rid)
        try:
            pf.known_keys(b, ("resident", "email", "session", "name", "data_b64"), "the hand-in")
            name = rc.check_handin_name(b.get("name"), _subtitle_names(job))
            raw = b.get("data_b64")
            if not isinstance(raw, str):
                raise ValueError("data_b64 is the file's bytes in base64")
            try:
                data = base64.b64decode(raw, validate=True)
            except (binascii.Error, ValueError):
                raise ValueError("data_b64 is the file's bytes in base64") from None
        except ValueError as e:
            raise _Refusal(422, str(e)[:300])
        if len(data) > rc.HANDIN_FILE_BYTES:
            raise _Refusal(413, f"a hand-in file is at most {rc.HANDIN_FILE_BYTES} bytes")
        try:
            data = rc.check_handin_bytes(data)
        except ValueError as e:
            raise _Refusal(422, str(e)[:300])
        n = directory().book.submissions_count(job) + 1
        if n > rj.MAX_SUBMISSIONS:
            raise _Refusal(409, f"a job holds at most {rj.MAX_SUBMISSIONS} submissions")
        cid, b3 = cid_of_bytes(data), chg.receipt_cid(data)
        hand = _job_hand(job)
        now = _iso(clock())
        fpath = rc.submission_file_path(job, n, name)
        with handin_lock:
            have, _ = ledger.store.read(_handin_name(job["job_id"], n))
            files = dict((have or {}).get("files") or {})
            others = {k: v for k, v in files.items() if k != name}
            if len(others) >= rj.MAX_SUBMISSION_FILES:
                raise _Refusal(413, f"a round holds at most {rj.MAX_SUBMISSION_FILES} files")
            if sum(int(v.get("size") or 0) for v in others.values()) + len(data) > rc.HANDIN_ROUND_BYTES:
                raise _Refusal(413, f"a round's files are at most {rc.HANDIN_ROUND_BYTES} bytes in all")
            now_job = directory().book.read_job(jpath)        # the job AS IT IS NOW, under the lock
            if (now_job is None or now_job["status"] not in HANDIN_STATES
                    or "assignee" not in rj.roles_of(now_job, rid)
                    or directory().book.submissions_count(now_job) + 1 != n):
                raise _Refusal(409, "the job changed meanwhile — read it again")
            same = (files.get(name) or {}).get("cid") == cid and hand.read(fpath) == data
            if not same:                                      # an unchanged re-upload writes nothing to the book
                hand.write(lambda stage, read: stage(fpath, data), now=now,
                           message=f"concierge: a hand-in file for round {n} of a job")
            entry = {"cid": cid, "blake3": b3, "size": len(data), "by": rid, "session": attest["session"], "at": now}
            _cas(_handin_name(job["job_id"], n),
                 lambda cur: {"job_id": job["job_id"], "n": n,
                              "files": {**((cur or {}).get("files") or {}), name: entry}})
        return {"name": name, "cid": cid, "size": len(data), "round": n, "replaced": name in files}

    @app.post("/residents/jobs/{job_id}/files")
    async def residents_job_files(job_id: str, request: Request):
        """One edited `.vtt` of the round an assignee is working on, from the portal (residents bearer, with the
        session's attribution): `{resident, email, session, name, data_b64}` → `{name, cid, size, round}`."""
        _bearer(request, residents_token, "residents bearer")
        body = _parse(await _bounded_body(request, rc.HANDIN_JSON_BYTES))
        return JSONResponse(await run_in_threadpool(_job_files, job_id, body), status_code=201, headers=_NO_STORE)

    def _vtt(data: bytes) -> Response:
        return Response(data, media_type="text/vtt; charset=utf-8", headers=_NO_STORE)

    def _subject_file(job_id: str, rid: str, name: str) -> bytes:
        job, _path, _ = _job_of(job_id, rid)
        entry = next((f for f in job["subject"]["files"] if f["name"] == name), None)
        if entry is None or entry["role"] != "subtitle":
            raise _Refusal(404, "no such subtitle file on this job")
        if not job.get("needs_copy") or job["status"] in ("awaiting_book", "awaiting_copy"):
            raise _Refusal(409, "the job's subject is not in its book")
        hand = _job_hand(job)
        raw = hand.read(rc.subject_path(job, name) + ".yobj")
        if raw is None:
            raise _Refusal(409, "the job's subject is not in its book")
        try:
            _book, kuri = parse_ypath(json.loads(raw)["source"]["ypath"])
        except (ValueError, KeyError, TypeError):
            raise _Refusal(409, f"{name}: its record in the set's book is not readable")
        data = hand.read_blob(kuri, limit=rc.HANDIN_FILE_BYTES)
        if data is None:
            raise _Refusal(413, f"{name} is larger than a subtitle file the portal reviews")
        if entry.get("cid") and not chg.verify_cid(entry["cid"], data):
            raise _Refusal(409, f"{name} in the set's book does not match the subject's CID")
        return data

    @app.get("/residents/jobs/{job_id}/subject/{name}")
    async def residents_job_subject_read(job_id: str, name: str, request: Request):
        """A subtitle file of the job's subject, as sealed in its common book (R4), for a MEMBER of the job."""
        _bearer(request, residents_token, "residents bearer")
        rid = request.query_params.get("resident") or ""
        return _vtt(await run_in_threadpool(_subject_file, job_id, rid, name))

    def _round_file(job_id: str, rid: str, n: str, name: str) -> bytes:
        job, _path, _ = _job_of(job_id, rid)
        book = directory().book
        if not re.fullmatch(r"[0-9]{1,3}", n) or not 1 <= int(n) <= book.submissions_count(job):
            raise _Refusal(404, "no such submission on this job")
        sub = book.read_submission(job, int(n))
        entry = next((f for f in (sub or {}).get("files") or [] if f["name"] == name), None)
        if entry is None:
            raise _Refusal(404, "no such file in that submission")
        data = _job_hand(job).read(rc.submission_file_path(job, int(n), name))
        if data is None:
            raise _Refusal(409, f"{name} of submission {n} is not in the set's book")
        if len(data) > rc.HANDIN_FILE_BYTES:
            raise _Refusal(413, f"{name} is larger than a hand-in file")
        if not chg.verify_cid(entry["cid"], data):
            raise _Refusal(409, f"{name} in the set's book does not match the submission's CID")
        return data

    @app.get("/residents/jobs/{job_id}/submissions/{n}/files/{name}")
    async def residents_job_round_file_read(job_id: str, n: str, name: str, request: Request):
        """A file of submission n, for a MEMBER of the job — only a file the submission lists, matched by its CID."""
        _bearer(request, residents_token, "residents bearer")
        rid = request.query_params.get("resident") or ""
        return _vtt(await run_in_threadpool(_round_file, job_id, rid, n, name))

    # ---- a job's thread, and its video (R5d) ------------------------------------------------------------------------
    # Members only (`_job_of`: ONE 404 for anyone else). A reply is written by an ASSIGNEE or a REVIEWER of the job (the
    # assigner reads it): the author is the resident the portal names under its bearer, re-checked as an active
    # member, with the session's attribution (`_attest`) — never a field the body chooses. The hands re-encode every
    # picture (`rt.normalise_picture`: no EXIF/GPS, XMP or ICC survives), name each kept file and its thumbnail by the
    # CID they compute, and file the reply (`thread_reply`, through its one factory and the strict gate) with its
    # files in the job's common book in ONE commit, append only. The hands' own index of the thread (the status store,
    # `residents/threads/<job_id>.json`) lists every reply they wrote, in order, and every picture a reply lists: a
    # read follows it, so a reply the book's live tree does not show YET (the anchoring lag) is retried, and then
    # answered as `pending` — never as absent; a picture is served only when that index lists it for THIS job.
    THREADS_PREFIX = "residents/threads"
    thread_lock = threading.Lock()
    _VIDEO_TYPES = {".mp4": "video/mp4", ".m4v": "video/mp4", ".webm": "video/webm", ".mov": "video/quicktime",
                    ".mkv": "video/x-matroska", ".ogv": "video/ogg"}

    def _thread_name(job_id: str) -> str:
        return f"{THREADS_PREFIX}/{job_id}.json"

    def _thread_index(job_id: str) -> dict:
        have, _ = ledger.store.read(_thread_name(job_id))
        return have or {"job_id": job_id, "replies": [], "files": {}}

    def _thread_hand(job: dict) -> Any:
        if job["status"] in ("awaiting_book", "awaiting_copy"):
            raise _Refusal(409, "the job's thread opens once its book is ready")
        return _job_hand(job)

    def _read_settled(hand: Any, paths: list) -> dict:
        """path → bytes for every path the hands KNOW they wrote, read from the live tree; a path the tree does not
        show yet is read again after each of `rt.READ_RETRY_DELAYS` (the anchoring lag), and is None only after the
        last — the caller then says `pending`, never `absent`."""
        got = {p: hand.read(p) for p in paths}
        for delay in rt.READ_RETRY_DELAYS:
            missing = [p for p, v in got.items() if v is None]
            if not missing:
                break
            time.sleep(delay)
            for p in missing:
                got[p] = hand.read(p)
        return got

    def _stale_writing(entry: dict) -> bool:
        """A reply whose place was taken but whose commit never showed, long enough ago that it is not lag: failed."""
        if entry.get("state") != "writing":
            return False
        when = cm.instant_of(entry.get("at"))
        return when is None or clock() - when.timestamp() > rt.WRITING_STALE_SECONDS

    def _land_reply(job: dict, reply_id: str, rec: dict) -> None:
        """Mark the reply landed in the index and list its pictures (idempotent)."""
        listed = {r["cid"]: {"type": r["content_type"], "thumb": r["thumb"]["cid"],
                             "thumb_type": r["thumb"]["content_type"]} for r in rec["pictures"]}

        def land(c: Optional[dict]) -> dict:
            c = dict(c or {"job_id": job["job_id"], "replies": [], "files": {}})
            replies = [{k: v for k, v in r.items() if k != "state"} if r.get("id") == reply_id else r
                       for r in c.get("replies") or []]
            return {**c, "replies": replies, "files": {**(c.get("files") or {}), **listed}}
        _cas(_thread_name(job["job_id"]), land)

    def _reply_view(job: dict, entry: dict, raw: Optional[bytes]) -> dict:
        if raw is None:
            if _stale_writing(entry):                     # never committed: the page says "not sent, try again"
                return {"reply_id": entry["id"], "created_at": entry["at"], "author": entry["by"], "failed": True}
            return {"reply_id": entry["id"], "created_at": entry["at"], "author": entry["by"], "pending": True}
        try:
            rec = rt.from_reply_record(json.loads(raw))
            if rec["job_id"] != job["job_id"] or rec["reply_id"] != entry["id"]:
                raise ValueError("a reply filed under another job or id")
        except (ValueError, TypeError) as e:
            log.error("residents: reply %s on job %s does not read back: %s", entry["id"], job["job_id"], e)
            return {"reply_id": entry["id"], "created_at": entry["at"], "author": entry["by"], "unreadable": True}
        if entry.get("state") == "writing":               # it landed, but the index update after it was lost:
            try:                                          # finished here, by the first read that sees it
                _land_reply(job, entry["id"], rec)
            except Exception:  # noqa: BLE001 — a later read or the author's retry finishes it
                log.exception("residents: reply %s could not be marked landed", entry["id"])
        return rt.public_reply(rec)

    def _picture_bytes(v: Any) -> bytes:
        if not isinstance(v, str):
            raise _Refusal(422, "pictures is a list of images in base64")
        if len(v) > (rt.MAX_PICTURE_BYTES + 2) * 4 // 3 + 4:
            raise _Refusal(413, f"a picture is at most {rt.MAX_PICTURE_BYTES // (1024 * 1024)} MB")
        try:
            data = base64.b64decode(v, validate=True)
        except (binascii.Error, ValueError):
            raise _Refusal(422, "a picture is its bytes in base64") from None
        if len(data) > rt.MAX_PICTURE_BYTES:
            raise _Refusal(413, f"a picture is at most {rt.MAX_PICTURE_BYTES // (1024 * 1024)} MB")
        return data

    def _thread_post(job_id: str, b: dict) -> tuple:
        rid = b.get("resident")
        job, jpath, _ = _job_of(job_id, rid)
        mine = rj.roles_of(job, rid)
        role = next((r for r in rt.AUTHOR_ROLES if r in mine), None)
        if role is None:
            raise _Refusal(403, "only the job's assignees and reviewers write in its thread")
        if job["status"] in rt.CLOSED:
            raise _Refusal(409, f"a {job['status']} job's thread is closed")
        attest = _attest(b, rid)
        try:
            pf.known_keys(b, ("resident", "email", "session", "reply_id", "text", "pictures"), "a reply")
            reply_id = rt.check_reply_id(b.get("reply_id"))
            text = rt.check_text(b.get("text"))
        except ValueError as e:
            raise _Refusal(422, str(e)[:300])
        pics = b.get("pictures") if b.get("pictures") is not None else []
        if not isinstance(pics, list):
            raise _Refusal(422, "pictures is a list of images in base64")
        if len(pics) > rt.MAX_PICTURES:
            raise _Refusal(422, f"a reply carries at most {rt.MAX_PICTURES} pictures")
        if not text and not pics:
            raise _Refusal(422, "a reply says something: text, a picture, or both")
        hand = _thread_hand(job)
        idx = _thread_index(job["job_id"])
        done = next((r for r in idx["replies"] if r.get("id") == reply_id), None)
        if done is not None and done.get("by") != rid:
            raise _Refusal(409, "that reply id is already taken")
        if done is not None and done.get("state") != "writing":   # a retry of a reply that landed: that reply
            return {"reply": _reply_view(job, done, _read_settled(hand, [done["path"]])[done["path"]]),
                    "replay": True}, 200
        if sum(1 for r in idx["replies"] if not _stale_writing(r)) >= rt.MAX_REPLIES:
            raise _Refusal(409, f"a job's thread holds at most {rt.MAX_REPLIES} replies")
        raw = [_picture_bytes(v) for v in pics]
        if sum(len(x) for x in raw) > rt.MAX_REPLY_PICTURE_BYTES:
            raise _Refusal(413, f"one reply's pictures are at most {rt.MAX_REPLY_PICTURE_BYTES // (1024 * 1024)} MB "
                                "together; send the rest in another reply")
        files, rows = {}, []
        while raw:
            try:
                p = rt.normalise_picture(raw.pop(0))
            except rt.PictureRefused as e:
                raise _Refusal(e.status, e.reason)
            full, thumb = cid_of_bytes(p.full.data), cid_of_bytes(p.thumb.data)
            files[full], files[thumb] = (p.full.data, p.full.content_type), (p.thumb.data, p.thumb.content_type)
            rows.append({"cid": full, "content_type": p.full.content_type, "width": p.full.width,
                         "height": p.full.height, "bytes": len(p.full.data),
                         "thumb": {"cid": thumb, "content_type": p.thumb.content_type, "width": p.thumb.width,
                                   "height": p.thumb.height, "bytes": len(p.thumb.data)}})
        name = _thread_name(job["job_id"])
        with thread_lock:                                 # one writer of this job's thread at a time
            now_job = directory().book.read_job(jpath)   # the job AS IT IS NOW, under the lock
            if now_job is None or now_job["status"] in rt.CLOSED or not (set(rt.AUTHOR_ROLES)
                                                                          & set(rj.roles_of(now_job, rid))):
                raise _Refusal(409, "the job changed meanwhile — read it again")
            cur = next((r for r in _thread_index(job["job_id"])["replies"] if r.get("id") == reply_id), None)
            if cur is not None and (cur.get("by") != rid or cur.get("state") != "writing"):
                raise _Refusal(409, "that reply is already written; read the thread again")
            # IDEMPOTENT ON reply_id: the index names the reply's place (its instant and path) BEFORE the book is
            # written, so a retry after a failure anywhere later — the commit, or the index update after it — comes
            # back to the SAME place, keeps a leaf that landed, and never files a second one with a new created_at
            at = cur["at"] if cur is not None else _iso(clock())
            path = cur["path"] if cur is not None else rt.reply_path(job, at, reply_id)
            try:
                rec = rt.build_reply(reply_id=reply_id, job_id=job["job_id"], by=rid, role=role, at=at, text=text,
                                     pictures=rows, attest=attest)
            except ValueError as e:
                raise _Refusal(422, str(e)[:300])
            if cur is None:
                entry = {"id": reply_id, "path": path, "at": at, "by": rid, "state": "writing"}
                _cas(name, lambda c: {**(c or {"job_id": job["job_id"], "files": {}}),
                                      "replies": list((c or {}).get("replies") or []) + [entry]})
            landed = _read_settled(hand, [path])[path] if cur is not None else None
            if landed is not None:                        # an earlier try's leaf: it is the reply
                try:
                    rec = rt.from_reply_record(json.loads(landed))
                    if rec["reply_id"] != reply_id or rec["job_id"] != job["job_id"]:
                        raise ValueError("another reply's leaf")
                except (ValueError, TypeError):
                    raise _Refusal(409, "that reply's place in the book holds something else")
            else:
                def fn(stage, read):
                    for cid, (data, _t) in files.items():   # named by their own CID: same bytes, same name
                        stage(rt.file_path(job, cid), data)
                    stage(path, rec)
                try:
                    hand.write(fn, now=at, message=f"concierge: a reply on the thread of job {job['job_id']}")
                except BaseException:
                    if cur is None and hand.read(path) is None:     # nothing landed: the place is given back
                        try:
                            _cas(name, lambda c: {**c, "replies": [r for r in c.get("replies") or []
                                                                   if r.get("id") != reply_id]})
                        except Exception:  # noqa: BLE001 — left `writing`: a retry finishes it, a read says pending
                            log.exception("residents: reply %s could not be given back its place", reply_id)
                    raise
            _land_reply(job, reply_id, rec)
        return {"reply": rt.public_reply(rec), "replay": False}, 201

    # one reply WITH PICTURES per resident at a time: a second, concurrent one is told at once (429) rather than
    # parked on a decode slot, holding a worker thread
    _picture_posts: set = set()
    _picture_posts_lock = threading.Lock()

    def _thread_post_one(job_id: str, b: dict) -> tuple:
        if not b.get("pictures"):
            return _thread_post(job_id, b)
        rid = b.get("resident")
        key = rid if isinstance(rid, str) else ""
        with _picture_posts_lock:
            if key in _picture_posts:
                raise _Refusal(429, "your previous pictures are still being sent; wait for them, then send these")
            _picture_posts.add(key)
        try:
            return _thread_post(job_id, b)
        finally:
            with _picture_posts_lock:
                _picture_posts.discard(key)

    @app.post("/residents/jobs/{job_id}/thread")
    async def residents_job_thread_post(job_id: str, request: Request):
        """A reply on the job's thread from the portal (residents bearer, the session's attribution): `{resident,
        email, session, reply_id, text?, pictures?: [base64 …]}` → `{reply}` — 201, or 200 for a retry of the same
        reply_id. The body is read with a streaming cap (`rt.MAX_REPLY_JSON_BYTES`) before it is parsed."""
        _bearer(request, residents_token, "residents bearer")
        body = _parse(await _bounded_body(request, rt.MAX_REPLY_JSON_BYTES))
        out, code = await run_in_threadpool(_thread_post_one, job_id, body)
        return JSONResponse(out, status_code=code, headers=_NO_STORE)

    def _thread_read(job_id: str, rid: str, before: str, limit: str) -> dict:
        job, _path, _ = _job_of(job_id, rid)
        hand = _thread_hand(job)
        replies = [r for r in _thread_index(job["job_id"]).get("replies") or [] if isinstance(r, dict)]
        total = len(replies)
        try:
            end = total if before in ("", None) else int(before)
            n = rt.PAGE_DEFAULT if limit in ("", None) else int(limit)
        except ValueError:
            raise _Refusal(422, "before and limit are whole numbers")
        if not 0 <= end <= total or not 1 <= n <= rt.PAGE_MAX:
            raise _Refusal(422, f"before is 0..{total}; limit is 1..{rt.PAGE_MAX}")
        start = max(0, end - n)
        page = replies[start:end]                          # oldest first: the newest is last
        got = _read_settled(hand, [r["path"] for r in page])
        return {"job_id": job["job_id"], "total": total, "start": start, "older": start if start > 0 else None,
                "replies": [_reply_view(job, r, got[r["path"]]) for r in page]}

    @app.get("/residents/jobs/{job_id}/thread")
    async def residents_job_thread_read(job_id: str, request: Request):
        """The job's thread for a MEMBER, newest last, a page at a time: `?resident=&before=<position>&limit=`."""
        _bearer(request, residents_token, "residents bearer")
        q = request.query_params
        return JSONResponse(await run_in_threadpool(_thread_read, job_id, q.get("resident") or "",
                                                    q.get("before", ""), q.get("limit", "")), headers=_NO_STORE)

    def _thread_file(job_id: str, rid: str, cid: str, thumb: bool) -> tuple:
        job, _path, _ = _job_of(job_id, rid)
        listed = _thread_index(job["job_id"]).get("files") or {}
        f = listed.get(cid) if isinstance(cid, str) else None
        if not isinstance(f, dict):
            raise _Refusal(404, "no such picture on this job's thread")
        want, ctype = (f["thumb"], f["thumb_type"]) if thumb else (cid, f["type"])
        if ctype not in rt.PICTURE_TYPES:
            raise _Refusal(409, "that picture's record is not readable")
        path = rt.file_path(job, want)
        data = _read_settled(_thread_hand(job), [path])[path]
        if data is None:
            raise _Refusal(503, "that picture is still being written; try again in a moment")
        if len(data) > rt.MAX_PICTURE_OUT_BYTES or cid_of_bytes(data) != want:
            raise _Refusal(409, "that picture in the set's book is not the one the hands kept")
        return data, ctype, want

    @app.get("/residents/jobs/{job_id}/thread/files/{cid}")
    async def residents_job_thread_file(job_id: str, cid: str, request: Request):
        """A picture on the job's thread (`?thumb=1`: its thumbnail), for a MEMBER — only a CID that thread lists,
        checked against the bytes."""
        _bearer(request, residents_token, "residents bearer")
        q = request.query_params
        data, ctype, want = await run_in_threadpool(_thread_file, job_id, q.get("resident") or "", cid,
                                                    q.get("thumb") in ("1", "true"))
        return Response(data, media_type=ctype, headers={**_NO_STORE, "ETag": f'"{want}"',
                                                         "X-Content-Type-Options": "nosniff"})

    def _video_open(job_id: str, rid: str, name: str) -> tuple:
        """(hand, kuri, size, content type) of one of the job's own subject VIDEO files, for a MEMBER: R4's sealed
        copy — its record names the blob, and the copy's manifest (`subject.json`, written when the WHOLE file's CID
        had been checked against the uploaded bytes) must name this file with the job's CID and exactly the blob's
        size."""
        job, _path, _ = _job_of(job_id, rid)
        entry = next((f for f in job["subject"]["files"] if f["name"] == name), None)
        if entry is None or entry["role"] != "media":
            raise _Refusal(404, "no such video on this job")
        if not job.get("needs_copy") or job["status"] in ("awaiting_book", "awaiting_copy"):
            raise _Refusal(409, "the job's subject is not in its book")
        hand = _job_hand(job)
        folder = f"{rj.job_folder(job)}/{rc.SUBJECT_FOLDER}"
        got = _read_settled(hand, [rc.subject_path(job, name) + ".yobj", f"{folder}/subject.json"])
        raw, man = got[rc.subject_path(job, name) + ".yobj"], got[f"{folder}/subject.json"]
        if raw is None or man is None:
            raise _Refusal(409, "the job's subject is not in its book")
        try:
            _book, kuri = parse_ypath(json.loads(raw)["source"]["ypath"])
            declared = next(f for f in json.loads(man)["files"] if f["name"] == name)
        except (ValueError, KeyError, TypeError, StopIteration):
            raise _Refusal(409, f"{name}: its record in the set's book is not readable")
        size = hand.blob_size(kuri, whole_limit=rc.MAX_FILE_BYTES)
        if size is None or size != declared.get("bytes") or (entry.get("cid") and declared.get("cid") != entry["cid"]):
            raise _Refusal(409, f"{name} in the set's book does not match the subject's CID and size")
        ext = ("." + name.rsplit(".", 1)[-1].lower()) if "." in name else ""
        return hand, kuri, size, _VIDEO_TYPES.get(ext, "application/octet-stream")

    @app.get("/residents/jobs/{job_id}/video/{name}")
    async def residents_job_video(job_id: str, name: str, request: Request):
        """One of the job's own subject videos, for a MEMBER, STREAMED: `Range: bytes=a-b | a- | -n` answers 206 with
        `Content-Range` (at most `VIDEO_RANGE_BYTES` per answer — a player asks again from where it stopped), 416 when
        the range starts past the end; no `Range` answers 200 with the whole file streamed (chunked: never held, and
        never one Cloud Run response body). One chunk of the book's blob in memory at a time."""
        _bearer(request, residents_token, "residents bearer")
        rid = request.query_params.get("resident") or ""
        hand, kuri, size, ctype = await run_in_threadpool(_video_open, job_id, rid, name)
        head = {**_NO_STORE, "Accept-Ranges": "bytes", "X-Content-Type-Options": "nosniff"}
        try:
            rng = byte_range(request.headers.get("range"), size, cap=VIDEO_RANGE_BYTES)
        except Unsatisfiable:
            return Response(status_code=416, headers={**head, "Content-Range": f"bytes */{size}"})

        def body(start: int, end: int):
            try:
                yield from hand.iter_range(kuri, start, end)
            except Exception:  # noqa: BLE001 — the answer has begun: the connection is cut, and it is logged
                log.exception("residents: the video %s of job %s stopped streaming at a bad chunk", name, job_id)
                raise
        if rng is None:
            return StreamingResponse(body(0, size), media_type=ctype, headers=head)
        start, end = rng
        return StreamingResponse(body(start, end + 1), status_code=206, media_type=ctype,
                                 headers={**head, "Content-Range": f"bytes {start}-{end}/{size}",
                                          "Content-Length": str(end - start + 1)})

    def _assign(path: str, work_book: str) -> Optional[dict]:
        """awaiting_book → assigned for the job at `path` (by the concierge) — or → awaiting_copy for a job made with
        a copy (R4), which is assigned only once its copy lands — or None when it is not waiting."""
        holder = {}

        def fn(bk, now):
            cur = bk.read_job(path)
            if cur is None or cur["status"] != "awaiting_book":
                raise _NothingToAssign()
            to = "awaiting_copy" if cur.get("needs_copy") else "assigned"
            holder["job"] = rj.transition(cur, to, by=rj.SYSTEM, at=now, work_book=work_book,
                                          note="the set's book is ready")
            bk.file_job(holder["job"])
        try:
            directory().write(fn, now=_iso(clock()), message="concierge: a job's book is ready")
        except _NothingToAssign:
            return None
        return holder["job"]

    def _set_key(b: dict) -> str:
        key = b.get("members_key")
        if not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{64}", key):
            raise _Refusal(422, "members_key is the set's sha256 hex")
        return key

    def _opens(work_book: str, channel: int) -> bool:
        """Whether these hands can OPEN and READ the book: it is one they serve, and it has a root."""
        try:
            return bool(opener(work_book, channel).root())
        except Exception:  # noqa: BLE001 — not served, not cloned, not readable: it has not appeared
            log.info("residents: the reported book %s:%s does not open here", work_book, channel)
            return False

    def _book_ready(b: dict) -> dict:
        key = _set_key(b)
        try:
            work_book = pf.canonical_uuid(b.get("work_book"), "work_book")
        except ValueError as e:
            raise _Refusal(422, str(e))
        channel = b.get("channel")
        if isinstance(channel, bool) or not isinstance(channel, int) or channel < 0:
            raise _Refusal(422, "channel is the book's channel id")
        with jobs_lock:
            have, _ = ledger.store.read(_set_name(key))
            if have is None:
                raise _Refusal(409, "no set with that key is waiting for a book")
            if have.get("state") == "ready":
                if (have.get("work_book"), have.get("work_channel")) != (work_book, channel):
                    raise _Refusal(409, "that set already has its book (POST …/book-unbind corrects a mistake)")
            elif have.get("state") != "pending_book":
                raise _Refusal(409, "no set with that key is waiting for a book")
            elif not _opens(work_book, channel):
                raise _Refusal(409, "the book does not open here: the custodian creates it and serves it to the "
                                    "concierge first")
            replay = have.get("state") == "ready"
            claim = _claim_name(work_book)
            took = ledger.store.create(claim, {"members_key": key, "at": _iso(clock())})
            if not took:
                held, _ = ledger.store.read(claim)
                if (held or {}).get("members_key") != key:
                    # another set's book: binding it here would let two sets reach each other's material
                    raise _Refusal(409, "that book already belongs to another set")

            def ready(cur: Optional[dict]) -> dict:
                cur = dict(cur or {})
                cur.update(state="ready", work_book=work_book, work_channel=channel,
                           ready_at=cur.get("ready_at") or _iso(clock()))
                return cur
            try:
                got = _cas(_set_name(key), ready)
            except BaseException:
                # a claim THIS call took must not hold the book for nobody — but a write that failed on its ANSWER
                # may still have landed: release only if the set is, as read now, NOT bound to this book
                if took:
                    try:
                        now_have, _ = ledger.store.read(_set_name(key))
                    except Exception:  # noqa: BLE001 — unknown: keep the claim (a held claim is safe, a lost one not)
                        log.exception("residents: book-ready failed and the set %s could not be re-read; the claim "
                                      "on %s is kept", key[:16], work_book)
                        raise
                    bound = (now_have or {}).get("state") == "ready" and (now_have or {}).get("work_book") == work_book
                    if not bound and not _release_claim(claim, key):
                        log.error("residents: book-ready failed and the claim on %s could not be released", work_book)
                raise
            _pending(key, None)
            assigned, copying, done = [], [], []
            for path in dict.fromkeys(got.get("awaiting") or []):    # a replay finishes what a failure left
                job = _assign(path, work_book)
                done.append(path)
                if job is not None:
                    (assigned if job["status"] == "assigned" else copying).append(job["job_id"])
                    _enqueue_job_mail(job)                            # its assignees learn it can begin (never a
                                                                      # job still awaiting its copy: no mail for that)
            _cas(_set_name(key), lambda cur: {**(cur or {}), "awaiting": [p for p in (cur or {}).get("awaiting") or []
                                                                          if p not in done]})
        log.info("residents: the set %s has its book; %d job(s) assigned, %d await their copy", key[:16],
                 len(assigned), len(copying))
        # a copy held while its job waited is sealed AFTER the answer, outside the jobs lock (R4)
        return {"members_key": key, "work_book": work_book, "channel": channel, "assigned": assigned,
                "awaiting_copy": copying, "replay": replay}

    @app.post("/residents/jobs/book-ready")
    async def residents_book_ready(request: Request):
        """The custodian side reports that a WAITING set's common book exists (the residents SETTINGS bearer):
        bound only if these hands can open it; the set reuses it from then on, and its waiting jobs move to
        assigned. The same report again is a replay; another book for a bound set is a 409."""
        _bearer(request, residents_settings_token, "residents settings bearer")
        body = await _json_object(request)
        out = await run_in_threadpool(_book_ready, body)

        def after() -> None:
            try:
                _seal_complete_for_set(out["members_key"])
            except Exception:  # noqa: BLE001 — the queue still runs; the sweep retries the seal
                log.exception("residents: sealing the copies of set %s failed", out["members_key"][:16])
            _housekeeping()
        return JSONResponse(out, headers=_NO_STORE, background=BackgroundTask(after))

    def _book_unbind(b: dict) -> dict:
        key = _set_key(b)
        with jobs_lock:
            have, _ = ledger.store.read(_set_name(key))
            if not have or have.get("state") != "ready":
                raise _Refusal(409, "that set has no book to unbind")
            if have.get("copied_at"):
                # a copy has landed in the book (R4): unbinding now would strand copied bytes in the wrong book
                raise _Refusal(409, "a job of that set has begun (a copy has landed in its book): its book can no "
                                    "longer be unbound")
            book = directory().book
            jobs = []
            for m in _shard_months(_set_jobs(key)):
                for path in _shard_items(_set_jobs(key), m):
                    job = book.read_job(path)
                    if job is None:
                        continue
                    if any(h["to"] not in ("awaiting_book", "awaiting_copy", "assigned", "withdrawn")
                           for h in job["history"]):
                        raise _Refusal(409, "a job of that set has begun: its book can no longer be unbound")
                    if job["status"] in ("assigned", "awaiting_copy"):
                        jobs.append((path, job))
            back = []

            def fn(bk, now):
                for path, seen in jobs:
                    cur = bk.read_job(path)
                    if cur is None or rj.digest(cur) != rj.digest(seen):
                        raise _Refusal(409, "a job of that set moved meanwhile — try again")
                    bk.file_job(rj.transition(cur, "awaiting_book", by=rj.SYSTEM, at=now,
                                              note="the set's book was unbound"))
                    back.append(path)
            if jobs:
                directory().write(fn, now=_iso(clock()), message="concierge: a set's book unbound")
            claim = _claim_name(have.get("work_book"))
            released = _release_claim(claim, key)               # release this set's claim on the book
            if not released:
                log.error("residents: the set %s's claim on book %s could NOT be released; that book stays "
                          "claimed by this set until the claim is removed by hand", key[:16], have.get("work_book"))
            now = _iso(clock())
            _cas(_set_name(key), lambda cur: {**(cur or {}), "state": "pending_book", "work_book": None,
                                              "work_channel": None, "ready_at": None, "filed_at": now,
                                              "awaiting": list(back)})
            _pending(key, {"members": have.get("members"), "filed_at": now})
        log.warning("residents: the set %s's book %s was unbound; %d job(s) wait again", key[:16],
                    have.get("work_book"), len(back))
        return {"members_key": key, "unbound": have.get("work_book"), "claim_released": released,
                "awaiting": [p.rsplit("/", 1)[-1].removesuffix(".yobj") for p in back]}

    @app.post("/residents/jobs/book-unbind")
    async def residents_book_unbind(request: Request):
        """The custodian corrects a mistaken book-ready (the residents SETTINGS bearer): only while no job of the
        set has begun (none has left assigned); its assigned jobs wait in awaiting_book again and the set is owed a
        book once more."""
        _bearer(request, residents_settings_token, "residents settings bearer")
        body = await _json_object(request)
        return JSONResponse(await run_in_threadpool(_book_unbind, body), headers=_NO_STORE)

    # ---- the copy and the accept back (docs/residents-build-plan.md R4): an ACTANT's own signed routes --------------
    # The reading room of an actant who may assign is never given the portal's bearer (nor the hands' own). Each call
    # carries `{token, delegation, body}` signed with the actant's own identity (content.reqauth: the chain key
    # delegates a device key, the device key signs the request) and BOUND to the body (content.residents_copy: the
    # token's kuri is `residents-assign:` / `-upload:` / `-accept:` + sha256 of the canonical body; its book is these
    # hands' AUDIENCE, the tenant's directory book). In order, each failure its own refusal and no state touched
    # before the signature is checked:
    #   1. the signature, the delegation, freshness (MAX_AGE_SECONDS), the audience and the body binding → else 401;
    #   2. the signed nonce, recorded with the status store's atomic create-if-absent — SHARED by every instance of
    #      the hands — and kept NONCE_SECONDS (twice the freshness window), then swept → a replay is 409;
    #   3. the proven address is an ACTIVE actant holding may_assign in the CURRENT settings → else 403;
    #   4. a job's upload, read or accept: the address is THAT job's assigner → else the one 404 of R3.
    # THE COPY is a resumable upload. Assign files the job and opens an upload session for the DECLARED files (name,
    # role, CID, size); each chunk (≤ CHUNK_BYTES) is its own signed request bound to (job, file, offset, sha256), kept
    # aside as its own object (`parts`); a file whose last chunk arrives is streamed back through the CID hasher and
    # refused (and reset) if it is not the CID declared. When EVERY file is complete and verified the copy is sealed
    # into the set's work book at /jobs/<YYYY-MM>/<job_id>/subject/<name>.yobj — streamed, never whole in memory — or,
    # while the set waits for its book, held (complete) until book-ready. An unfinished upload expires after
    # UPLOAD_SECONDS, a held copy after HOLD_SECONDS, a withdrawn job's at once; their chunks are deleted. The set is
    # marked begun (`copied_at`) as its first copy seals, and book-unbind refuses from then on.
    UPLOADS_PREFIX = "residents/uploads"
    UPLOADS_INDEX = f"{UPLOADS_PREFIX}/index.json"
    NONCES_PREFIX = "residents/nonces"
    NONCES_SWEPT = f"{NONCES_PREFIX}/swept.json"
    MAX_LIVE_UPLOADS = 50
    SWEEP_BATCH = 20
    NOT_SIGNED = "the request is not signed for this route by the identity it names"
    _MIME = {"media": "video/mp4", "subtitle": "text/vtt"}
    _audience_cache: dict = {}

    def _audience() -> str:
        if "a" not in _audience_cache:
            d = (tenant.get("directory") or {}).get("uuid")
            _audience_cache["a"] = str(d) if d else str(directory().kl.origin.book_uuid)
        return _audience_cache["a"]

    def _signed_route_on() -> None:
        if chain_verify is None or work_books is None or uploads is None:
            raise _Refusal(503, "the actant routes are not open here (no chain verifier, work books or upload store "
                                "are wired)")

    # -- nonces: spent once, kept twice the freshness window, swept by the minute they expire ------------------------
    def _nonce_minute(t: float) -> int:
        return int(t) // 60

    def _spend_nonce(tok, addr: str, scope: str) -> bool:
        import hashlib
        tag = hashlib.sha256(tok.nonce.encode("utf-8")).hexdigest()
        name = f"{NONCES_PREFIX}/{tag}.json"
        now = clock()
        expires = max(int(now), int(tok.ts)) + rc.NONCE_SECONDS
        rec = {"expires_at": expires, "address": addr, "scope": scope, "ts": tok.ts}
        if not ledger.store.create(name, rec):
            have, gen = ledger.store.read(name)
            # an EXPIRED record not yet swept is no record: a fresh, validly signed token may take its name
            if have is None or int(have.get("expires_at") or 0) >= now or not ledger.store.replace(name, rec, gen):
                return False
        minute = _nonce_minute(expires)
        _cas(f"{NONCES_PREFIX}/by/{minute}.json",
             lambda cur: {"tags": sorted(set((cur or {}).get("tags") or []) | {tag})})
        return True

    def _sweep_nonces(limit: int = 30) -> int:
        """Drop the nonces whose keep has run out, by the minute they expire (bounded work per call). A stale token
        is refused by its timestamp alone, so a swept nonce can never be replayed."""
        now_minute = _nonce_minute(clock())
        have, _ = ledger.store.read(NONCES_SWEPT)
        start = int((have or {}).get("until") or (now_minute - (rc.NONCE_SECONDS // 60) - 2)) + 1
        done, last = 0, start - 1
        for minute in range(start, min(now_minute, start + limit)):
            idx, igen = ledger.store.read(f"{NONCES_PREFIX}/by/{minute}.json")
            left = 0
            for tag in (idx or {}).get("tags") or []:
                try:
                    got, gen = ledger.store.read(f"{NONCES_PREFIX}/{tag}.json")
                    # a record taken over since (a later expiry) is indexed under its own minute: not this one's
                    if got is not None and int(got.get("expires_at") or 0) < clock():
                        if ledger.store.delete(f"{NONCES_PREFIX}/{tag}.json", gen):
                            done += 1
                        else:
                            left += 1
                except Exception:  # noqa: BLE001 — kept for the next sweep
                    log.exception("residents: nonce %s could not be swept", tag[:12])
                    left += 1
            if left:
                break                                  # the minute's index stays, and so does the marker: revisited
            if idx is not None:
                ledger.store.delete(f"{NONCES_PREFIX}/by/{minute}.json", igen)
            last = minute
        if last >= start:
            _cas(NONCES_SWEPT, lambda cur: {"until": max(int((cur or {}).get("until") or 0), last)})
        return done

    def _signed(env: Any, scope: str) -> tuple:
        """`(address, body)` for an envelope signed under `scope` by an active actant holding may_assign, its nonce
        recorded — or the refusal (401 / 409 / 403, in that order)."""
        from content.reqauth import verify_request
        _signed_route_on()
        try:
            tok, deleg = rc.credential(env)
            body = env.get("body")
            if not isinstance(body, dict):
                raise ValueError("body is a JSON object")
            addr = verify_request(tok, deleg, chain_verify=chain_verify, now=int(clock()),
                                  max_age_s=rc.MAX_AGE_SECONDS, seen_nonce=None)
            if not hmac.compare_digest(tok.book.encode("utf-8"), _audience().encode("utf-8")):
                raise ValueError("another audience")
            if not hmac.compare_digest(tok.kuri.encode("utf-8"), rc.scoped(scope, body).encode("utf-8")):
                raise ValueError("the token does not bind this body under this scope")
        except Exception as e:  # noqa: BLE001 — every failure is one answer (no oracle), logged for the operator
            log.info("residents: a signed %s request was refused (%s)", scope.rstrip(":"), type(e).__name__)
            raise _Refusal(401, NOT_SIGNED)
        if not _spend_nonce(tok, addr, scope):
            raise _Refusal(409, "that signed request was already used (sign each request afresh)")
        try:
            _sweep_nonces()
        except Exception:  # noqa: BLE001 — housekeeping never fails the request
            log.exception("residents: the nonce sweep failed")
        rights = directory().book.holder_rights(addr)
        if rights is None or "may_assign" not in rights:
            raise _Refusal(403, "the signer is not an active actant who may assign")
        return addr, body

    def _assigners_job(job_id: Any, addr: str) -> tuple:
        """(job, its path, its set's work channel) for the job's ASSIGNER — anything else is the one 404."""
        try:
            jid = rj.check_job_id(job_id)
        except ValueError:
            raise _Refusal(404, NO_JOB)
        idx, _ = ledger.store.read(f"{JOBS_PREFIX}/id/{jid}.json")
        path = (idx or {}).get("path")
        job = directory().book.read_job(path) if isinstance(path, str) else None
        if job is None or job["job_id"] != jid or job.get("assigned_by") != addr:
            raise _Refusal(404, NO_JOB)
        st, _ = ledger.store.read(_set_name(job["members_key"]))
        return job, path, (st or {}).get("work_channel")

    # -- the upload session -----------------------------------------------------------------------------------------
    def _session_name(job_id: str) -> str:
        return f"{UPLOADS_PREFIX}/{job_id}.json"

    def _session(job_id: str) -> tuple:
        return ledger.store.read(_session_name(job_id))

    def _part_name(job_id: str, name: str, offset: int) -> str:
        import hashlib
        return f"residents-uploads/{job_id}/{hashlib.sha256(name.encode('utf-8')).hexdigest()[:16]}/{offset:016d}"

    def _upload_view(sess: Optional[dict]) -> dict:
        if not sess:
            return {"state": None, "files": {}}
        return {"state": sess.get("state"), "expires_at": sess.get("expires_at"), "chunk_bytes": rc.CHUNK_BYTES,
                "files": {n: {"size": f["size"], "received": f["received"], "complete": f.get("verified", False)}
                          for n, f in (sess.get("files") or {}).items()}}

    def _uploads_index(change: Callable[[dict], dict]) -> dict:
        return _cas(UPLOADS_INDEX, lambda cur: {"jobs": change(dict((cur or {}).get("jobs") or {}))})

    def _drop_parts(job_id: str, sess: dict, only: Optional[str] = None) -> None:
        for n, f in (sess.get("files") or {}).items():
            if only is not None and n != only:
                continue
            for off, _len, _sha in f.get("chunks") or []:
                for obj in (_part_name(job_id, n, off), _part_name(job_id, n, off) + ".leaves"):
                    try:
                        uploads.delete(obj)
                    except Exception:  # noqa: BLE001 — the bucket's lifecycle rule is the backstop
                        log.exception("residents: a chunk of job %s could not be deleted", job_id)

    LIVE_STATES = ("open", "complete", "sealing")
    MAX_LIVE_PER_ASSIGNER = 10

    def _withdraw_waiting(job_id: str, why: str) -> None:
        """A job still waiting for its copy (or its book) whose copy will not come is withdrawn by the concierge,
        the history saying why. Nobody is mailed: nobody was ever told of it (R6 mails a withdrawal only for a job
        that had been assigned)."""
        idx, _ = ledger.store.read(f"{JOBS_PREFIX}/id/{job_id}.json")
        path = (idx or {}).get("path")
        if not isinstance(path, str):
            return

        def fn(bk, now):
            cur = bk.read_job(path)
            if cur is None or cur["status"] not in ("awaiting_book", "awaiting_copy") or not cur.get("needs_copy"):
                raise _NothingToAssign()
            bk.file_job(rj.transition(cur, "withdrawn", by=rj.SYSTEM, at=now, note=why))
        try:
            directory().write(fn, now=_iso(clock()), message="concierge: a job withdrawn (its copy never landed)")
            log.info("residents: job %s withdrawn: %s", job_id, why)
        except _NothingToAssign:
            pass

    def _release_upload(job_id: str, why: str, *, withdraw: bool = False) -> None:
        """End a job's upload (expired, withdrawn): its chunks deleted, its session marked, its index slot freed —
        and, with `withdraw`, the job itself withdrawn when it is still waiting for this copy."""
        sess, _ = _session(job_id)
        if sess is not None and sess.get("state") in LIVE_STATES:
            _drop_parts(job_id, sess)
            _cas(_session_name(job_id), lambda cur: {**(cur or {}), "state": why,
                                                    "files": {n: {**f, "chunks": [], "received": 0, "verified": False}
                                                              for n, f in ((cur or {}).get("files") or {}).items()}})
            log.info("residents: the copy of job %s was released (%s)", job_id, why)
        _uploads_index(lambda jobs: {k: v for k, v in jobs.items() if k != job_id})
        if withdraw:
            _withdraw_waiting(job_id, {"expired": "the copy's upload expired before it was complete",
                                       "hold_expired": "the copy waited past its hold for the set's book"}.get(
                                           why, f"the copy was released ({why})"))

    def _sweep_uploads(exclude: Optional[str] = None) -> None:
        """Release the expired uploads and holds — withdrawing a job still waiting for that copy — and any whose job
        is over (bounded work per call). `exclude`: the job a replay is about to reopen."""
        have, _ = ledger.store.read(UPLOADS_INDEX)
        now = clock()
        n = 0
        for jid, row in sorted(((have or {}).get("jobs") or {}).items(), key=lambda kv: kv[1].get("expires_at", 0)):
            if jid == exclude or n >= SWEEP_BATCH:
                continue
            if row.get("expires_at", 0) >= now:
                job = directory().book.read_job(row.get("path") or "")
                if job is None or job["status"] not in rj.TERMINAL:
                    continue
                n += 1
                _release_upload(jid, job["status"] if job else "gone")
            else:
                sess, _ = _session(jid)
                if (sess or {}).get("state") in ("complete", "sealing", "landed"):
                    job = directory().book.read_job(row.get("path") or "")
                    if job is not None and rj.job_accepts_copy(job):
                        continue                         # whole, its book here, only the seal (or assign) owed: retried
                n += 1
                _release_upload(jid, "hold_expired" if (sess or {}).get("state") == "complete" else "expired",
                                withdraw=True)

    def _open_upload(job: dict, path: str, files: list) -> dict:
        """The upload session for `job`: created once — or, when the last one expired or was released while the job
        still waits for its copy, a FRESH one (the same request reopens it: same job, new session)."""
        jid = job["job_id"]
        sess, gen = _session(jid)
        waiting = job["status"] in ("awaiting_book", "awaiting_copy")
        if waiting and sess is not None and sess.get("state") == "open" and int(sess.get("expires_at") or 0) < clock():
            _release_upload(jid, "expired")                 # expired but not yet swept: its replay reopens it
            sess, gen = _session(jid)
        if sess is not None and (sess.get("state") in LIVE_STATES + ("landed",) or not waiting):
            return sess
        live, _ = ledger.store.read(UPLOADS_INDEX)
        jobs = (live or {}).get("jobs") or {}
        if len(jobs) >= MAX_LIVE_UPLOADS:
            raise _Refusal(503, "too many copies are uploading or waiting for their books; try again later")
        if sum(1 for v in jobs.values() if v.get("assigned_by") == job["assigned_by"]) >= MAX_LIVE_PER_ASSIGNER:
            raise _Refusal(429, f"at most {MAX_LIVE_PER_ASSIGNER} of your copies may be uploading or waiting at once")
        rec = {"job_id": jid, "path": path, "members_key": job["members_key"], "assigned_by": job["assigned_by"],
               "state": "open", "expires_at": int(clock()) + rc.UPLOAD_SECONDS, "files": {},
               "session": int((sess or {}).get("session") or 0) + 1}
        for f in files:
            rec["files"][f["name"]] = {"role": f["role"], "cid": f["cid"], "size": f["size"], "received": 0,
                                       "chunks": [], "verified": False, **({"lang": f["lang"]} if f.get("lang") else {})}
        if sess is None:
            ledger.store.create(_session_name(jid), rec)
        elif not ledger.store.replace(_session_name(jid), rec, gen):
            raise _Refusal(409, "the upload changed meanwhile — send again")
        _uploads_index(lambda js: {**js, jid: {"path": path, "members_key": job["members_key"],
                                               "assigned_by": job["assigned_by"], "expires_at": rec["expires_at"]}})
        if sess is not None:
            log.info("residents: job %s's copy reopened (session %d)", jid, rec["session"])
        return _session(jid)[0]

    class _PartsReader:
        """A file's chunks, read back in order — one chunk in memory at a time."""

        def __init__(self, job_id: str, name: str, chunks: list):
            self.job_id, self.name, self.chunks, self.i, self.buf = job_id, name, list(chunks), 0, b""

        def read(self, n: int = -1) -> bytes:
            out = bytearray()
            while n < 0 or len(out) < n:
                if not self.buf:
                    if self.i >= len(self.chunks):
                        break
                    off = self.chunks[self.i][0]
                    self.i += 1
                    got = uploads.get(_part_name(self.job_id, self.name, off))
                    if got is None:
                        raise _Refusal(409, f"a chunk of {self.name} is missing; send the file again")
                    self.buf = got
                take = len(self.buf) if n < 0 else min(n - len(out), len(self.buf))
                out += self.buf[:take]
                self.buf = self.buf[take:]
            return bytes(out)

    def _verify_file(job_id: str, name: str, f: dict) -> bool:
        """The whole file's CID from its chunks' LEAF entries (computed as each chunk arrived) — no byte re-read."""
        from content.ipfs_cid import cid_from_entries
        entries = bytearray()
        for off, _len, _sha in f["chunks"]:
            got = uploads.get(_part_name(job_id, name, off) + ".leaves")
            if got is None:
                return False
            entries += got
        try:
            return sum(c[1] for c in f["chunks"]) == f["size"] and cid_from_entries(bytes(entries)) == f["cid"]
        except ValueError:
            return False

    SEAL_LEASE_SECONDS = 30 * 60
    SEAL_RENEW_SECONDS = 60                              # a live seal renews its lease at least this often
    SEAL_LOUD_AFTER = 3
    STUCK = "copy stuck: retrying"
    _live_seals: set = set()                             # job ids being sealed in THIS process: never reclaimed here
    _live_lock = threading.Lock()

    def _stale(sess: Optional[dict]) -> bool:
        return ((sess or {}).get("state") == "sealing"
                and int((sess or {}).get("sealing_at") or 0) + SEAL_LEASE_SECONDS < clock())

    class _Lost(Exception):
        """This seal's claim was taken by another sealer (its lease ran out): stop, write nothing more."""

    def _renew(job_id: str, claim_id: str) -> None:
        """Push the lease out — only while the claim is still OURS (fenced by its id)."""
        lost = {}

        def renew(cur):
            lost.clear()                                  # a pass that loses its compare-and-set runs again: no leak
            if (cur or {}).get("state") != "sealing" or cur.get("sealing_by") != claim_id:
                lost["yes"] = True
                return cur
            return {**cur, "sealing_at": int(clock())}
        _cas(_session_name(job_id), renew)
        if lost:
            raise _Lost()

    class _LeasedReader:
        """`_PartsReader` that renews the seal's lease as it streams (every SEAL_RENEW_SECONDS)."""

        def __init__(self, inner, job_id: str, claim_id: str):
            self.inner, self.job_id, self.claim_id, self.last = inner, job_id, claim_id, clock()

        def read(self, n: int = -1) -> bytes:
            if clock() - self.last >= SEAL_RENEW_SECONDS:
                _renew(self.job_id, self.claim_id)
                self.last = clock()
            return self.inner.read(n)

    def _manifest(job: dict, files: dict) -> dict:
        return {"job_id": job["job_id"], "source_book": job["subject"]["source_book"],
                "source_path": job["subject"]["source_path"], "title": job["subject"]["title"],
                "files": [{"name": n, "role": f["role"], "cid": f["cid"], "bytes": f["size"],
                           "record": f"{n}.yobj", **({"lang": f["lang"]} if f.get("lang") else {})}
                          for n, f in files.items()]}

    def _seal_copy(job_id: str) -> str:
        """Stream every verified file of the copy into the set's work book — OUTSIDE the jobs lock (it reads every
        chunk once and may take minutes) — then assign the job. Exactly once:
          - the claim (complete → sealing) carries an id; every later write of this sealer is fenced by it, and the
            lease is renewed while streaming, so a live seal is never taken over (and never in this process);
          - the commit is IDEMPOTENT: when the work book's subject.json already reads back as this copy's manifest
            (a sealer that committed and died before recording it), nothing is streamed or committed again;
          - the set is marked begun before the commit, so a book-unbind can never strand bytes.
        The job's index entry is dropped only once it is ASSIGNED; a copy `landed` with its job still awaiting it is
        assigned by any later replay, retry or book-ready (`_assign_landed`)."""
        from content.leaf import build_document_leaf
        claim_id = secrets.token_hex(8)
        claimed = {}

        def claim(cur: Optional[dict]) -> dict:
            st = (cur or {}).get("state")
            with _live_lock:
                live_here = job_id in _live_seals
            if live_here or (st != "complete" and not _stale(cur)):
                claimed["no"] = True
                return cur
            claimed.pop("no", None)
            if st == "sealing":
                log.warning("residents: the seal of job %s (claim %s) has not renewed its lease since %s; taken back",
                            job_id, cur.get("sealing_by"), cur.get("sealing_at"))
            return {**cur, "state": "sealing", "sealing_at": int(clock()), "sealing_by": claim_id,
                    "seal_tried_at": int(clock())}
        sess = _cas(_session_name(job_id), claim)
        if claimed.get("no"):
            if (sess or {}).get("state") == "landed":
                return _assign_landed(job_id)
            return (sess or {}).get("state")
        with _live_lock:
            _live_seals.add(job_id)
        idx, _ = ledger.store.read(f"{JOBS_PREFIX}/id/{job_id}.json")
        path = (idx or {}).get("path")
        job = directory().book.read_job(path) if isinstance(path, str) else None
        try:
            try:
                if job is None or not rj.job_accepts_copy(job):
                    raise _Refusal(409, "the job is not waiting for its copy")
                key = job["members_key"]
                now = _iso(clock())
                with jobs_lock:                           # one step with book-unbind's check: no race between them
                    st, _ = ledger.store.read(_set_name(key))
                    if (st or {}).get("state") != "ready" or (st or {}).get("work_book") != job["work_book"]:
                        raise _Refusal(409, "the job's set has no book here")
                    _cas(_set_name(key), lambda cur: {**(cur or {}), "copied_at": (cur or {}).get("copied_at") or now})
                hand = work_books(job["work_book"], int(st["work_channel"]))
                files = sess["files"]
                manifest = _manifest(job, files)
                manifest_path = f"{rj.job_folder(job)}/{rc.SUBJECT_FOLDER}/subject.json"
                if hand.read(manifest_path) != rc.canonical(manifest):
                    sealed = {}
                    for n, f in files.items():             # blobs first: durable before the commit that names them
                        _renew(job_id, claim_id)
                        sealed[n] = hand.put_stream(_LeasedReader(_PartsReader(job_id, n, f["chunks"]), job_id,
                                                                  claim_id), size=f["size"])
                        if int(sealed[n]["size"]) != f["size"]:
                            raise _Refusal(409, f"{n} did not read back whole")
                    _renew(job_id, claim_id)                # still ours, just before the commit

                    def fn(stage, read):
                        if read(manifest_path) == rc.canonical(manifest):
                            return                          # already committed (by us, or a sealer before us)
                        for n, f in files.items():
                            rec = build_document_leaf(job["work_book"], sealed[n]["kuri"],
                                                      mime_type=_MIME.get(f["role"], "application/octet-stream"),
                                                      label=n, description=f"the {f['role']} of job {job_id}'s "
                                                                           f"subject (cid {f['cid']})")
                            stage(rc.subject_path(job, n) + ".yobj", rc.canonical(rec),
                                  derivatives=tuple(sealed[n]["derivative_kuris"]), held=f["size"])
                        stage(manifest_path, rc.canonical(manifest))
                    hand.write(fn, now=now, message=f"concierge: the subject of job {job_id}")
                else:
                    log.info("residents: job %s's subject is already in its book; recording it, not committing again",
                             job_id)
            except _Lost:
                log.warning("residents: the seal of job %s lost its claim; it stops", job_id)
                return (_session(job_id)[0] or {}).get("state")
            except BaseException:
                counted = {}

                def failed(cur):
                    counted.clear()                       # only the pass that WRITES counts the failure
                    if (cur or {}).get("state") != "sealing" or cur.get("sealing_by") != claim_id:
                        return cur                        # not ours any more: touch nothing
                    counted["n"] = int(cur.get("seal_failures") or 0) + 1
                    return {**cur, "state": "complete", "seal_failures": counted["n"]}
                _cas(_session_name(job_id), failed)
                n = counted.get("n", 0)
                if n >= SEAL_LOUD_AFTER:
                    log.error("residents: COPY STUCK — the copy of job %s failed to seal %d times; still retrying",
                              job_id, n)
                    if job is not None:
                        _note_stuck(path, n)
                raise
            done = {}

            def landed(cur):
                done.clear()                              # only the pass that WRITES landed may drop and assign
                if (cur or {}).get("state") != "sealing" or cur.get("sealing_by") != claim_id:
                    return cur
                done["yes"] = True
                return {**cur, "state": "landed", "landed_at": now,
                        "files": {n: {**x, "chunks": []} for n, x in (cur.get("files") or {}).items()}}
            _cas(_session_name(job_id), landed)
            if not done:
                log.warning("residents: job %s's seal finished after losing its claim; the claim's holder records it",
                            job_id)
                return (_session(job_id)[0] or {}).get("state")
            _drop_parts(job_id, sess)
        finally:
            with _live_lock:
                _live_seals.discard(job_id)
        return _assign_landed(job_id)

    def _assign_landed(job_id: str) -> str:
        """A LANDED copy's job: awaiting_copy → assigned (idempotent — the status is re-read under the write), the
        mail queued, and only THEN the index entry dropped. A failure leaves the entry for the next retry."""
        idx, _ = ledger.store.read(f"{JOBS_PREFIX}/id/{job_id}.json")
        path = (idx or {}).get("path")
        holder = {}

        def assign(bk, at):
            cur = bk.read_job(path) if isinstance(path, str) else None
            if cur is None or cur["status"] != "awaiting_copy":
                raise _NothingToAssign()
            holder["job"] = rj.transition(cur, "assigned", by=rj.SYSTEM, at=at, note="its copy has landed")
            bk.file_job(holder["job"])
        try:
            with jobs_lock:
                directory().write(assign, now=_iso(clock()), message="concierge: a job's copy landed")
        except _NothingToAssign:
            pass
        else:
            _enqueue_job_mail(holder["job"])               # R6's "a job for you" — now, and not before
            log.info("residents: job %s's copy landed; the job is assigned", job_id)
        _uploads_index(lambda jobs: {k: v for k, v in jobs.items() if k != job_id})
        return "landed"

    def _note_stuck(path: str, n: int) -> None:
        """Say so in the job's own history, ONCE (whenever the count is past the threshold and no note is there yet):
        an awaiting_copy → awaiting_copy move by the concierge."""
        def fn(bk, now):
            cur = bk.read_job(path)
            if cur is None or cur["status"] != "awaiting_copy" or any(
                    STUCK in (h.get("note") or "") for h in cur["history"]):
                raise _NothingToAssign()
            bk.file_job(rj.transition(cur, "awaiting_copy", by=rj.SYSTEM, at=now,
                                      note=f"{STUCK} (the seal failed {n} times)"))
        try:
            with jobs_lock:
                directory().write(fn, now=_iso(clock()), message="concierge: a job's copy is stuck")
        except _NothingToAssign:
            pass
        except Exception:  # noqa: BLE001
            log.exception("residents: the stuck note could not be filed")

    def _owed(sess: Optional[dict], job: Optional[dict]) -> bool:
        """Whether a copy still owes its job something: a seal (complete, or a stale claim) or the assign (landed)."""
        st = (sess or {}).get("state")
        return job is not None and rj.job_accepts_copy(job) and (st in ("complete", "landed") or _stale(sess))

    def _retry_seals(limit: int = 5) -> int:
        """Finish every copy that still owes its job — a failed seal, a claim whose lease ran out (its instance died),
        or a landed copy whose assign failed — the LEAST recently tried first, so a few stuck copies never starve the
        rest. Bounded per call; the routine's drain runs it after its answer."""
        have, _ = ledger.store.read(UPLOADS_INDEX)
        rows = []
        for jid, row in ((have or {}).get("jobs") or {}).items():
            sess, _ = _session(jid)
            if (sess or {}).get("state") in ("complete", "landed", "sealing"):
                rows.append((int((sess or {}).get("seal_tried_at") or 0), jid, row, sess))
        n = 0
        for _tried, jid, row, sess in sorted(rows):
            if n >= limit:
                break
            job = directory().book.read_job(row.get("path") or "")
            if not _owed(sess, job):
                continue
            n += 1
            _finish_copy(jid)
        return n

    def _copy_view(sess: Optional[dict]) -> Optional[str]:
        st = (sess or {}).get("state")
        if st in ("complete", "sealing") and int((sess or {}).get("seal_failures") or 0) >= SEAL_LOUD_AFTER:
            return STUCK
        return st

    def _finish_copy(job_id: str) -> None:
        """Whatever the copy still owes, never raising: seal it (complete or a stale claim), or assign its job
        (landed). A failure leaves it for the next replay, retry or book-ready."""
        try:
            # every attempt moves the copy to the back of the retry order, whatever comes of it (a landed copy whose
            # assign keeps failing, or a claim live elsewhere in this process, never hogs the drain's slots)
            _cas(_session_name(job_id), lambda cur: {**cur, "seal_tried_at": int(clock())} if cur else cur)
            if (_session(job_id)[0] or {}).get("state") == "landed":
                _assign_landed(job_id)
            else:
                _seal_copy(job_id)
        except Exception:  # noqa: BLE001
            log.exception("residents: the copy of job %s could not be finished; it is retried", job_id)

    _seal_now = _finish_copy

    def _seal_complete_for_set(key: str) -> None:
        """Finish every copy held for a job of the set `key` that now awaits it (after book-ready)."""
        have, _ = ledger.store.read(UPLOADS_INDEX)
        for jid, row in sorted(((have or {}).get("jobs") or {}).items()):
            if row.get("members_key") != key:
                continue
            job = directory().book.read_job(row.get("path") or "")
            if job is not None and job["status"] in rj.TERMINAL:
                _release_upload(jid, job["status"])
            elif _owed(_session(jid)[0], job):
                _finish_copy(jid)

    def _assign_signed(env: Any, owed: Optional[list] = None) -> tuple:
        owed = owed if owed is not None else []
        addr, b = _signed(env, rc.ASSIGN_SCOPE)
        try:
            a = rc.check_assign(b)
        except ValueError as e:
            raise _Refusal(422, str(e)[:500])
        req, _ = ledger.store.read(f"{JOBS_PREFIX}/request/{a['request_id']}.json")
        _sweep_uploads(exclude=(req or {}).get("job_id"))   # a replay may reopen its own job's expired copy

        def room_for_a_copy(_ready: bool) -> None:
            live, _ = ledger.store.read(UPLOADS_INDEX)
            jobs = (live or {}).get("jobs") or {}
            if len(jobs) >= MAX_LIVE_UPLOADS:
                raise _Refusal(503, "too many copies are uploading or waiting for their books; try again later")
            if sum(1 for v in jobs.values() if v.get("assigned_by") == addr) >= MAX_LIVE_PER_ASSIGNER:
                raise _Refusal(429, f"at most {MAX_LIVE_PER_ASSIGNER} of your copies may be uploading or waiting "
                                    "at once")
        with jobs_lock:
            # the replay key carries the SIGNER: another actant's identical body is not this actant's job
            out, code, job, path = _file_new_job(
                assigner=addr, request_id=a["request_id"],
                fp=Ledger.fingerprint("POST /residents/assign", {"by": addr, "body": b}),
                kind=a["kind"], assignees=a["assignees"], reviewers=a["reviewers"], subject=a["subject"],
                instructions=a["instructions"], due=a["due"], attest={}, before_new=room_for_a_copy,
                needs_copy=True)
            if job.get("assigned_by") != addr:
                raise _Refusal(409, "that request_id was used for a different job")
            if job["status"] not in rj.TERMINAL:
                _open_upload(job, path, a["files"])
        sess = _session(job["job_id"])[0]
        if _owed(sess, job):
            owed.append(job["job_id"])                     # retried AFTER the answer (a seal may stream gigabytes)
        log.info("residents: actant %s assigned job %s (copy %s)", addr, job["job_id"], (sess or {}).get("state"))
        return {**out, "upload": _upload_view(sess)}, code

    def _chunk_signed(job_id: str, name: str, env: Any, data: bytes) -> dict:
        from content.ipfs_cid import leaf_entries
        addr, b = _signed(env, rc.UPLOAD_SCOPE)
        try:
            offset = rc.check_chunk_body(b, job_id=job_id, name=name, data=data)
        except ValueError as e:
            raise _Refusal(422, str(e)[:300])
        job, _path, _ch = _assigners_job(job_id, addr)
        with jobs_lock:
            sess, _ = _session(job["job_id"])
            f = (sess or {}).get("files", {}).get(name)
            if sess is None or f is None:
                raise _Refusal(404, "no upload of that file for this job")
            sha = b["sha256"]
            if f.get("verified") or any(c[0] == offset and c[2] == sha for c in f["chunks"]):
                return {"name": name, "received": f["received"], "size": f["size"],
                        "complete": bool(f.get("verified")), "copy": _copy_view(sess), "replay": True,
                        "seal": _owed(sess, job)}
            if sess.get("state") != "open":
                raise _Refusal(410, f"this job's upload is {sess.get('state')}; send the job again")
            if offset != f["received"]:
                raise _Refusal(409, f"{name}: the next chunk starts at {f['received']}, not {offset}")
            if not data or len(data) > rc.CHUNK_BYTES or offset + len(data) > f["size"]:
                raise _Refusal(422, f"{name}: a chunk is 1–{rc.CHUNK_BYTES} bytes within the declared size")
            if offset + len(data) < f["size"] and len(data) % rc.LEAF_BYTES:
                raise _Refusal(422, f"{name}: every chunk but the last is a whole multiple of {rc.LEAF_BYTES} bytes")
            uploads.put(_part_name(job["job_id"], name, offset), data)
            uploads.put(_part_name(job["job_id"], name, offset) + ".leaves", leaf_entries(data))

            def add(cur: Optional[dict]) -> dict:
                cur = dict(cur)
                files = dict(cur["files"])
                x = dict(files[name])
                x["chunks"] = list(x["chunks"]) + [[offset, len(data), sha]]
                x["received"] = offset + len(data)
                files[name] = x
                cur["files"] = files
                cur["expires_at"] = int(clock()) + rc.UPLOAD_SECONDS          # activity keeps it alive
                return cur
            sess = _cas(_session_name(job["job_id"]), add)
            f = sess["files"][name]
            seal = False
            if f["received"] == f["size"]:
                if not _verify_file(job["job_id"], name, f):           # leaf entries only: a few KB, not the file
                    _drop_parts(job["job_id"], sess, only=name)
                    _cas(_session_name(job["job_id"]), lambda cur: {**cur, "files": {
                        **cur["files"], name: {**cur["files"][name], "chunks": [], "received": 0}}})
                    raise _Refusal(409, f"{name}: the bytes do not hash to the CID declared; send the file again")
                done = all(x.get("verified") or n == name for n, x in sess["files"].items())

                def verified(cur: Optional[dict]) -> dict:
                    files = {**cur["files"], name: {**cur["files"][name], "verified": True}}
                    out = {**cur, "files": files}
                    if done:
                        out.update(state="complete", expires_at=int(clock()) + rc.HOLD_SECONDS)
                    return out
                sess = _cas(_session_name(job["job_id"]), verified)
                seal = done and rj.job_accepts_copy(job)
            _uploads_index(lambda jobs: {**jobs, job["job_id"]: {**jobs[job["job_id"]],
                                                                 "expires_at": sess["expires_at"]}}
                           if job["job_id"] in jobs else jobs)
        f = sess["files"][name]
        return {"name": name, "received": f["received"], "size": f["size"], "complete": bool(f.get("verified")),
                "copy": sess.get("state"), "replay": False, "seal": seal}

    @app.get("/residents/audience")
    async def residents_audience():
        """What a room signs into `token.book` for these hands: the tenant's directory book (no secret)."""
        _signed_route_on()
        return JSONResponse({"audience": await run_in_threadpool(_audience),
                             "scopes": {"assign": rc.ASSIGN_SCOPE, "upload": rc.UPLOAD_SCOPE,
                                        "accept": rc.ACCEPT_SCOPE},
                             "chunk_bytes": rc.CHUNK_BYTES, "max_age_seconds": rc.MAX_AGE_SECONDS},
                            headers=_NO_STORE)

    async def _bounded_body(request: Request, limit: int) -> bytes:
        """The request body, refused (413) past `limit` BEFORE any parsing — read in pieces, never more than limit+1."""
        n = request.headers.get("content-length")
        if n is not None and (not n.isdigit() or int(n) > limit):
            raise _Refusal(413, f"this request is at most {limit} bytes")
        out = bytearray()
        async for piece in request.stream():
            out += piece
            if len(out) > limit:
                raise _Refusal(413, f"this request is at most {limit} bytes")
        return bytes(out)

    def _parse(raw) -> dict:
        try:
            body = json.loads(raw)
        except (ValueError, RecursionError):
            raise _Refusal(400, "the body is JSON (and not nested past reason)")
        if not isinstance(body, dict):
            raise _Refusal(400, "the body is a JSON object")
        return body

    async def _envelope(request: Request) -> dict:
        return _parse(await _bounded_body(request, rc.MAX_JSON_BYTES))

    def _header_envelope(request: Request) -> dict:
        raw = request.headers.get("x-mnem-signed") or ""
        try:
            if len(raw) > 8192:
                raise ValueError("too long")
            return _parse(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
        except (_Refusal, ValueError, binascii.Error):
            raise _Refusal(401, NOT_SIGNED)

    @app.post("/residents/assign")
    async def residents_assign(request: Request):
        """An actant who may assign sends a job and DECLARES its subject's files (name, role, CID, size) from their
        own reading room, signed with their own identity (never a bearer). 201 a new job / 200 the job this signer's
        request_id already made; `upload` says what each file has received (a retry resumes from there)."""
        env = await _envelope(request)
        owed: list = []
        out, code = await run_in_threadpool(_assign_signed, env, owed)

        def after() -> None:
            for jid in owed:                              # the replay's retry of its own copy, after the answer
                _finish_copy(jid)
            _housekeeping()
        return JSONResponse(out, status_code=code, headers=_NO_STORE, background=BackgroundTask(after))

    @app.put("/residents/jobs/{job_id}/subject/{name}")
    async def residents_upload_chunk(job_id: str, name: str, request: Request):
        """One chunk of one declared file: the raw bytes, at most CHUNK_BYTES, with the envelope in `X-Mnem-Signed`
        signing `{job_id, name, offset, sha256}` under `residents-upload:`. Chunks arrive in order; a chunk already
        stored answers its replay."""
        env = _header_envelope(request)
        data = await _bounded_body(request, rc.CHUNK_BYTES)
        out = await run_in_threadpool(_chunk_signed, job_id, name, env, data)
        seal = out.pop("seal", False)
        # the copy is sealed AFTER the answer, outside the jobs lock: the last chunk never waits on GBs of streaming
        return JSONResponse(out, headers=_NO_STORE,
                            background=BackgroundTask(_seal_now, job_id) if seal else None)

    def _approved_read(job_id: str, env: Any) -> dict:
        addr, b = _signed(env, rc.ACCEPT_SCOPE)
        if b != {"job_id": job_id, "read": "approved"}:
            raise _Refusal(422, "the read's body is {job_id: <this job>, read: approved}")
        job, _path, channel = _assigners_job(job_id, addr)
        book = directory().book
        out = {"job": rj.public_job(job), "approved": job["status"] == "approved",
               "upload": _upload_view(_session(job["job_id"])[0])}
        out["copy"] = _copy_view(_session(job["job_id"])[0])
        n = book.submissions_count(job)
        if job["status"] not in ("approved", "accepted") or not n:
            return out
        sub = book.read_submission(job, n)
        if sub is None:
            raise _Refusal(409, "the approved submission cannot be read")
        reviews = [rj.public_record(r) for r in (book.read_review(job, n, x) for x in job["reviewers"]) if r]
        hand = work_books(job["work_book"], int(channel))
        files = []
        for f in sub["files"]:                          # ONLY the files the submission lists, each by OUR CID
            data = hand.read(rc.submission_file_path(job, n, f["name"]))
            if data is None:
                raise _Refusal(409, f"{f['name']} of submission {n} is not in the set's book")
            if not chg.verify_cid(f["cid"], data):     # by the CID's own shape: blake3, or the IPFS CIDv1 (R8)
                raise _Refusal(409, f"{f['name']} in the set's book does not match the submission's CID")
            files.append({**f, "bytes_b64": base64.b64encode(data).decode("ascii")})
        out["submission"] = {**rj.public_record(sub), "files": files}
        out["reviews"] = reviews
        return out

    @app.get("/residents/jobs/{job_id}/approved")
    async def residents_job_approved(job_id: str, request: Request):
        """The assigner's read of a job they sent: its state and its upload, and once approved the approved
        submission's files (bytes, each matched to the submission by a CID the hands compute) with their counts and
        reviews. Signed under `residents-accept:` over `{job_id, read: "approved"}`, in `X-Mnem-Signed`."""
        env = _header_envelope(request)
        return JSONResponse(await run_in_threadpool(_approved_read, job_id, env), headers=_NO_STORE)

    def _assigned_list(env: Any) -> dict:
        addr, b = _signed(env, rc.ACCEPT_SCOPE)
        if b != {"list": "assigned"}:
            raise _Refusal(422, "the list's body is {list: assigned}")
        base, book, out = _member_base(addr), directory().book, []
        for m in sorted(_shard_months(base), reverse=True):
            for path in reversed(_shard_items(base, m)):
                if len(out) >= LIST_MAX:
                    break
                job = book.read_job(path)
                if job is None or job.get("assigned_by") != addr:
                    continue
                sess, _ = _session(job["job_id"])
                out.append({"job_id": job["job_id"], "status": job["status"], "approved": job["status"] == "approved",
                            "title": job["subject"]["title"], "source_book": job["subject"]["source_book"],
                            "source_path": job["subject"]["source_path"], "created_at": job["created_at"],
                            "copy": _copy_view(sess)})
        return {"jobs": out}

    @app.get("/residents/assigned")
    async def residents_assigned(request: Request):
        """The jobs the signer assigned, newest first, with their states — ONE signed read for a room's job list
        (`residents-accept:` over `{list: "assigned"}`, in `X-Mnem-Signed`)."""
        env = _header_envelope(request)
        return JSONResponse(await run_in_threadpool(_assigned_list, env), headers=_NO_STORE)

    def _accept_signed(env: Any) -> dict:
        addr, b = _signed(env, rc.ACCEPT_SCOPE)
        try:
            pf.known_keys(b, ("job_id", "staged", "note"), "the accept body")
            if b.get("staged") is not True:
                raise ValueError("staged is true: the room has staged the work into the source book")
            note = rj._note(b.get("note") or "accepted back into the source book", "note")
        except ValueError as e:
            raise _Refusal(422, str(e)[:300])
        job, path, _ = _assigners_job(b.get("job_id"), addr)
        if job["status"] == "accepted":
            return {"job": rj.public_job(job), "replay": True}
        _moved(job, "accepted", addr)
        try:
            new = rj.transition(job, "accepted", by=addr, at=_iso(clock()), note=note)
        except ValueError as e:
            raise _Refusal(422, str(e)[:300])
        _land(path, job, lambda bk: bk.file_job(new), "concierge: a job accepted back")
        _enqueue_job_mail(new)
        return {"job": rj.public_job(new), "replay": False}

    @app.post("/residents/accept")
    async def residents_accept_back(request: Request):
        """The assigner's room has staged an approved job's work into the source book: approved → accepted, by the
        job's assigner only, signed under `residents-accept:` over `{job_id, staged: true, note?}`."""
        env = await _envelope(request)
        return JSONResponse(await run_in_threadpool(_accept_signed, env), headers=_NO_STORE,
                            background=_opportunistic())

    def _nests(a: dict, b: dict) -> bool:
        """Two folders nest only within ONE source — by node and ancestors, never by a path that merely looks alike."""
        return a.get("source") == b.get("source") and srcmod.nests(a, b)

    def _map_question(conf: dict) -> tuple:
        """The map question: each row resolved at its source NOW (a folder, by id), no row nesting another or an
        import already confirmed or skipped, each project an active one of a served team book. Rows are stored as
        resolved; the hands write the commands."""
        _projects_on()
        if conf.get("project") is not None:
            raise _Refusal(400, "a map names its projects per row, not one project")
        act = conf.get("act")
        rows = act.get("rows") if isinstance(act, dict) else None
        if not isinstance(act, dict) or set(act) != {"source", "rows"} or not isinstance(rows, list) \
                or not 1 <= len(rows) <= MAP_ROWS:
            raise _Refusal(400, f"act is {{source, rows: [{{n, folder_id, project}}]}}, 1–{MAP_ROWS} rows")
        s = _source(act["source"])
        label = LABELS.get(s.name, s.name)
        seen, out = set(), []
        survey, _ = ledger.store.read(_survey_name(s.name))
        counted = ((survey or {}).get("state") or {}).get("folders") or {}
        for r in rows:
            if not isinstance(r, dict) or set(r) != {"n", "folder_id", "project"}:
                raise _Refusal(400, "a row is {n, folder_id, project}")
            n, fid, pid = r["n"], r["folder_id"], r["project"]
            if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= MAP_ROWS or n in seen:
                raise _Refusal(400, f"rows are numbered 1–{MAP_ROWS}, each once")
            seen.add(n)
            if not s.valid_id(fid):
                raise _Refusal(400, f"folder_id is a {label} folder id")
            meta = _src(s.folder, fid)
            if meta.get(".tag") != "folder" or meta.get("id") != fid:
                raise _Refusal(400, f"{fid} is not a {label} folder")
            lower, shown = str(meta.get("path_lower") or ""), _plain(meta.get("path_display") or "", 300)
            if not meta.get("node") or not lower.startswith("/"):
                raise _Refusal(400, f"the {label} root itself cannot be one row — map its folders")
            row = {"n": n, "folder_id": fid, "source": s.name, "node": meta["node"],
                   "ancestors": list(meta.get("ancestors") or []), "path_lower": lower, "path_display": shown,
                   "files": int((counted.get(lower) or {}).get("files") or 0),
                   "bytes": int((counted.get(lower) or {}).get("bytes") or 0), "consumed": None, "claim": None}
            if pid == "skip":
                row.update({"project": None, "command": f"skip {n}"})
            else:
                prow = _row(pid)
                if prow.get("status") == "closed":
                    raise _Refusal(409, f"{prow['project_id']} is closed")
                # each import in ITS OWN subfolder: two folders imported into one project never share names or an
                # import record (the X2b gate)
                base = (prow["folder"].rstrip("/") + f"/imports/{s.name}/"
                        + srcmod.segment(shown.rpartition("/")[2] or fid, fid, folder=True))
                row.update({"project": prow["project_id"], "dest": base,
                            "command": f"import {n} {prow['project_id']}"})
            out.append(row)
        out.sort(key=lambda x: x["n"])
        taken = [i for i in _imports() if i.get("state") != "released"]
        used = {i.get("dest") for i in taken if i.get("dest")}
        for x in out:                                 # a subfolder name already given is numbered, never shared
            if not x.get("dest"):
                continue
            head, _, seg = x["dest"].rpartition("/")
            dest, k = x["dest"], 2
            while dest in used:
                dest, k = f"{head}/{imp.numbered(seg, k, folder=True)}", k + 1
            x["dest"] = dest
            used.add(dest)
        for i, a in enumerate(out):
            for b2 in out[i + 1:]:
                if _nests(a, b2):
                    raise _Refusal(409, f"rows {a['n']} and {b2['n']} nest — map one of them")
            for t in taken:
                if _nests(a, t):
                    raise _Refusal(409, f"row {a['n']} nests with {t['path_display']}, already {t['state']}")

        def size(x):
            return f"{x['files']} files, {x['bytes'] / 1e6:.1f} MB by the survey" if x["files"] else "not surveyed"
        lines = []
        for x in out:
            where = (f"copied into {x['project']} at {x['dest']}/ (a read-only copy; {label} is never changed)"
                     if x["project"] else "never imported")
            lines.append(f"{x['n']}. {label} {x['path_display']} ({size(x)}) → {where}\n     {x['command']}\n")
        block = (f"{CONFIRM_MARK}\nA map of the organization's {label} into projects:\n\n" + "".join(lines) +
                 "\nReply with one line per row you confirm, exactly as written above — any other line (a signature "
                 "included) voids the whole reply; a row you leave out stays unconfirmed.\n\n"
                 "— the concierge's note —\n")
        record = {"qid": secrets.token_hex(8), "kind": "import_folders", "project": None,
                  "act": {"source": s.name, "rows": out}, "command": "\n".join(x["command"] for x in out)}
        subject = f"[concierge] confirm: {label} map — {len(out)} folder{'s' if len(out) > 1 else ''}"
        return subject, block, record

    @app.post("/imports/confirm")
    @idempotent
    async def imports_confirm(request: Request):
        authed(request)
        b = await _body(request)
        _needs_key(b)
        return await run_in_threadpool(_imports_confirm, b)

    def _imports_confirm(b: dict) -> JSONResponse:
        """Apply the rows of the map his reply names. The walls are `/projects/confirm`'s: his own authenticated
        mail, not spam, in the question's thread, after it; then every own line one of that question's commands,
        each row once, or nothing; each row claimed and consumed on its own."""
        _projects_on()
        if reader is None or not mail_from or not notify_key:
            raise _Refusal(503, "the hands cannot read mail (no gmail.readonly reader configured)")
        stray = set(b) - {"idempotency_key", "confirmed_gmail"}
        if stray:
            raise _Refusal(400, f"an imports confirm takes confirmed_gmail only — not {sorted(stray)}")
        try:
            gmail = pf.valid_gmail_id(b.get("confirmed_gmail"), "confirmed_gmail")
        except (ValueError, TypeError) as e:
            raise _Refusal(400, f"refused: {e}")
        c = _read(gmail)
        tenant = da.normalize_email(mail_from).rsplit("@", 1)[1]
        if c["gmail_id"] != gmail or {"SPAM", "TRASH"} & set(c["labels"]) or c["from_count"] != 1 \
                or _norm([c["from"]]) != {notify_key} \
                or not ma.authenticated(c["auth_headers"], c["from"], internal_domain=tenant):
            raise _Refusal(403, "that is not the custodian's own authenticated mail")
        have, _ = ledger.store.read(f"confirmations/{c['thread_id']}.json")
        reply_at = _epoch(c["received"])
        before = [q for q in (have or {}).get("questions") or [] if float(q.get("asked_at") or 0) <= reply_at]
        q = max(before, key=lambda x: float(x.get("asked_at") or 0)) if before else None
        if q is None or q.get("kind") != "import_folders":
            raise _Refusal(403, "that mail answers no map the hands asked")
        _source(q["act"]["source"])                    # the source is still configured
        rows = {x["n"]: x for x in q["act"]["rows"]}
        named: dict = {}
        for line in ma.own_lines(_text_of(gmail)):
            n = next((k for k, x in rows.items() if _same_command(line, x["command"])), None)
            if n is None or n in named:
                raise _Refusal(403, "his reply is not only the map's commands, each once — nothing is applied")
            named[n] = line
        if not named:
            raise _Refusal(403, "his reply names no row of the map")
        results = []
        for n in sorted(named):
            done = rows[n].get("consumed")
            if done:
                results.append({"n": n, **({"already": True} if done.get("gmail") == gmail
                                           else {"refused": "that row was confirmed by another reply"})})
                continue
            token_ = secrets.token_hex(8)

            def claim(x, n=n, token_=token_):
                x = json.loads(json.dumps(x))          # never edit the stored copy in place
                r = next(y for y in x["act"]["rows"] if y["n"] == n)
                live = r.get("claim") and clock() - float(r["claim"].get("at") or 0) <= CLAIM_SECONDS
                if r.get("consumed") or live:
                    raise _Refusal(409, f"row {n} is being, or was, applied")
                r["claim"] = {"token": token_, "at": clock()}
                return x

            def settle(x, n=n, token_=token_, consumed=None):
                x = json.loads(json.dumps(x))
                r = next(y for y in x["act"]["rows"] if y["n"] == n)
                if (r.get("claim") or {}).get("token") == token_:
                    r["claim"] = None
                    if consumed:
                        r["consumed"] = consumed
                return x
            try:
                _mark_question(c["thread_id"], q["qid"], claim)
            except _Refusal as e:
                results.append({"n": n, "refused": e.detail})
                continue
            try:
                entry = _register_import(rows[n], gmail)
            except _Refusal as e:
                _mark_question(c["thread_id"], q["qid"], settle)
                results.append({"n": n, "refused": e.detail})
                continue
            except BaseException:
                try:
                    _mark_question(c["thread_id"], q["qid"], settle)
                except Exception:  # noqa: BLE001 — the claim lapses on its own
                    log.exception("imports confirm: the claim on row %s was not released", n)
                raise
            marked = True
            try:
                _mark_question(c["thread_id"], q["qid"],
                               functools.partial(settle, consumed={"gmail": gmail, "at": _iso(clock())}))
            except Exception:  # noqa: BLE001 — the import IS queued: say so; a retry finds it (idempotent)
                log.exception("imports confirm: row %s queued but not marked consumed", n)
                marked = False
            results.append({"n": n, "applied": True, "import": entry["id"], "state": entry["state"],
                            **({} if marked else {"consumed_recorded": False})})
        applied = any(r.get("applied") for r in results)
        return JSONResponse({"results": results}, status_code=201 if applied else 200, headers=_NO_STORE)

    def _register_import(row: dict, gmail: str) -> dict:
        """One confirmed row into the imports index (CAS): `queued` for a project, `skipped` for a skip. Nesting is
        re-checked here (within the row's source) — another map may have been confirmed since this one was asked."""
        import hashlib
        entry = {"id": hashlib.sha256(f"{row['source']}:{row['folder_id']}".encode("utf-8")).hexdigest()[:16],
                 "source": row["source"], "folder_id": row["folder_id"], "node": row["node"],
                 "ancestors": list(row.get("ancestors") or []), "path_lower": row["path_lower"],
                 "path_display": row["path_display"], "project": row.get("project"), "dest": row.get("dest"),
                 "state": "queued" if row.get("project") else "skipped",
                 "confirmed_gmail": gmail, "confirmed_at": _iso(clock())}
        if entry["project"]:
            prow = _row(entry["project"])                 # still served, still open
            if prow.get("status") == "closed":
                raise _Refusal(409, f"{prow['project_id']} is closed")
            entry["book"] = {"uuid": prow["book"]["uuid"], "channel": int(prow["book"]["channel"])}
        for _ in range(8):
            have, gen = ledger.store.read(IMPORTS)
            listed = list((have or {}).get("imports") or [])
            for t in listed:                           # this very row, by this very reply: already registered
                if t.get("source") == entry["source"] and t.get("folder_id") == entry["folder_id"] \
                        and t.get("confirmed_gmail") == gmail:
                    return t
            for t in listed:
                if entry.get("dest") and t.get("dest") == entry["dest"]:
                    raise _Refusal(409, f"{entry['dest']} is already another import's folder — ask the map again")
                if t.get("state") != "released" and _nests(entry, t):
                    raise _Refusal(409, f"{entry['path_display']} nests with {t['path_display']}, already {t['state']}")
            new = {"imports": listed + [entry]}
            if (ledger.store.create(IMPORTS, new) if have is None else ledger.store.replace(IMPORTS, new, gen)):
                return entry
        raise _Refusal(409, "the imports index kept moving — try again")

    # ---- copying a confirmed folder (Parts 12 X2b, 12b): one step at a time, sealed outside every lock ----------
    #
    # `POST /imports/step` (the hands' bearer, or the step-only bearer the scheduler holds) advances every queued or
    # running import: it lists the folder into a sharded manifest, then copies batches. A batch streams each file
    # from its source into the team book's content store through its OWN write-through worktree (`import_books`, never
    # the mail worktree, so nothing accumulates in memory) with NO lock held; only then does it take the SAME lock
    # the project's mail uses, decide each destination from the book (`imports.resolve_dest`), stage the records and
    # the import record, and push — one commit. The manifest moves after the commit lands; a step that dies redoes
    # at most one batch, and the book says what is already there. One step at a time (a 45-minute lease).

    STEP_LEASE = "imports/lease.json"

    def authed_step(request: Request) -> None:
        got = request.headers.get("authorization", "").encode("utf-8")
        for t in (token, import_step_token):
            if t and hmac.compare_digest(got, f"Bearer {t}".encode("utf-8")):
                return
        raise _Refusal(401, "unauthorized")

    def _lease_take() -> Optional[str]:
        """The step lease (CAS): a holder id, or None when a live step holds it."""
        mine = secrets.token_hex(8)
        have, gen = ledger.store.read(STEP_LEASE)
        if have is not None and float(have.get("until") or 0) > clock():
            return None
        new = {"holder": mine, "until": clock() + imp.LEASE_SECONDS}
        ok = ledger.store.create(STEP_LEASE, new) if have is None else ledger.store.replace(STEP_LEASE, new, gen)
        return mine if ok else None

    def _lease_renew(mine: str) -> bool:
        have, gen = ledger.store.read(STEP_LEASE)
        if (have or {}).get("holder") != mine:
            return False
        return ledger.store.replace(STEP_LEASE, {"holder": mine, "until": clock() + imp.LEASE_SECONDS}, gen)

    def _lease_drop(mine: str) -> None:
        try:
            have, gen = ledger.store.read(STEP_LEASE)
            if (have or {}).get("holder") == mine:
                ledger.store.replace(STEP_LEASE, {"holder": None, "until": 0}, gen)
        except Exception:  # noqa: BLE001 — the lease lapses on its own
            log.exception("imports: the step lease was not dropped")

    def _put_json(name: str, data: dict) -> None:
        for _ in range(8):
            have, gen = ledger.store.read(name)
            if (ledger.store.create(name, data) if have is None else ledger.store.replace(name, data, gen)):
                return
        raise _Refusal(409, f"{name} kept moving")

    def _set_import_state(import_id: str, state: str) -> None:
        for _ in range(8):
            have, gen = ledger.store.read(IMPORTS)
            rows = [dict(r, state=state) if r.get("id") == import_id else r for r in (have or {}).get("imports") or []]
            if ledger.store.replace(IMPORTS, {"imports": rows}, gen):
                return
        raise _Refusal(409, "the imports index kept moving")

    @app.post("/imports/step")
    async def imports_step(request: Request):
        authed_step(request)
        if not sources:
            raise _Refusal(503, "the hands have no sources configured (Parts 12, 12b)")
        _projects_on()
        if import_books is None:
            raise _Refusal(503, "the hands have no import worktrees configured")
        return JSONResponse(await run_in_threadpool(_imports_step), headers=_NO_STORE)

    def _imports_step() -> dict:
        mine = _lease_take()
        if mine is None:
            raise _Refusal(409, "an import step is already running")
        started, out = clock(), []
        try:
            for entry in _imports():
                if entry.get("state") not in ("queued", "listing", "copying"):
                    continue
                try:
                    out.append(_import_one(entry, mine, started))
                except _LeaseLost:
                    raise
                except _Refusal as e:                  # one import's trouble never stops the others
                    out.append({"id": entry["id"], "path_display": entry["path_display"], "error": e.detail})
                if clock() - started >= imp.STEP_SECONDS:
                    break
        finally:
            _lease_drop(mine)
        return {"imports": out}

    def _shard_name(import_id: str, k: int) -> str:
        return f"imports/{import_id}/m{k:05d}.json"

    def _shards(entry: dict, st: dict) -> list:
        return [list(((ledger.store.read(_shard_name(entry["id"], k))[0]) or {}).get("rows") or [])
                for k in range(st["shards"])]

    def _import_one(entry: dict, mine: str, started: float) -> dict:
        iid, name = entry["id"], f"imports/{entry['id']}.json"
        source = _source(entry["source"])
        st, _ = ledger.store.read(name)
        st = st or imp.new_state(entry, _iso(clock()))
        if st["phase"] == "listing":
            _set_import_state(iid, "listing")
            for _ in range(imp.LIST_PAGES_PER_STEP):
                try:
                    page = _src(source.page, entry["folder_id"], st.get("cursor"))
                except _Refusal as e:                  # 410: the source reset the cursor. Nothing is copied while
                    if e.status != 410 or not st.get("cursor"):   # listing, so the listing starts over (its
                        raise                          # shards are per page: they are written again)
                    st = imp.new_state(entry, _iso(clock()))
                    page = _src(source.page, entry["folder_id"], None)
                rows = imp.fold_page(st, entry, page["entries"])
                # ONE shard per listing page, saved before the cursor moves: a step that dies in between lists
                # the same page again and writes the same shard again — never a second copy of its rows
                _put_json(_shard_name(iid, st["shards"]), {"rows": rows})
                st["shards"], st["cursor"] = st["shards"] + 1, page["cursor"]
                if not page["has_more"]:
                    st["phase"] = "copying"
                _put_json(name, st)
                if st["phase"] == "copying":
                    break
        if st["phase"] == "copying":
            _set_import_state(iid, "copying")
            st["shard_counts"] = [imp.recount([rows]) for rows in _shards(entry, st)]   # one full pass a step
            st["counts"] = _sum_counts(st)
            _copy_batches(entry, st, name, source, mine, started)
        if st["phase"] == "done":
            _set_import_state(iid, "done")
        return {"id": iid, "path_display": entry["path_display"], "project": entry["project"], "phase": st["phase"],
                **st["counts"]}

    def _copy_batches(entry: dict, st: dict, name: str, source, mine: str, started: float) -> None:
        row = _row(entry["project"])
        mail_hand, hand = _hand(row), import_books(entry["book"]["uuid"], int(entry["book"]["channel"]))
        hand.lock = mail_hand.lock                    # the SAME lock the project's mail commits under
        tried: set = set()                            # a file is tried at most once a step
        waiting = False
        for k in range(st["shards"]):
            shard, _g = ledger.store.read(_shard_name(entry["id"], k))
            rows = list((shard or {}).get("rows") or [])
            while True:
                pending = [r for r in rows if r["state"] == "pending" and imp.row_key(r) not in tried]
                left = imp.STEP_SECONDS - (clock() - started)
                batch = imp.plan_batch(pending, seconds_left=left, rate=float(st.get("rate") or 0))
                if not batch:
                    break
                tried.update(imp.row_key(r) for r in batch)
                outage = _copy_batch(entry, st, hand, source, batch, mine)
                if not _lease_renew(mine):
                    raise _LeaseLost()
                _put_json(_shard_name(entry["id"], k), {"rows": rows})
                st["shard_counts"][k] = imp.recount([rows])    # only this shard moved
                st["counts"] = _sum_counts(st)
                _put_json(name, st)
                if outage:
                    return                             # the source (or the store) is failing: the next step retries
            if any(r["state"] == "pending" for r in rows):
                waiting = True                         # a file here waits for the next step: go on to the next shard
        if waiting:
            return
        st["phase"], st["finished_at"] = "done", _iso(clock())
        if not _lease_renew(mine):
            raise _LeaseLost()
        _commit_import(entry, st, hand, [])
        _put_json(name, st)

    def _sum_counts(st: dict) -> dict:
        out = {"total": 0, "done": 0, "skipped": 0, "failed": 0, "bytes_done": 0}
        for c in st.get("shard_counts") or []:
            for key in out:
                out[key] += int(c.get(key) or 0)
        return out

    def _file_fault(r: dict, why: str, st: dict) -> None:
        """A failure that belongs to THIS file (its bytes, its source's refusal, the book's): a try; three, failed."""
        r["tries"] = int(r.get("tries") or 0) + 1
        r["why"] = why[:300]
        if r["tries"] >= imp.MAX_TRIES:
            r["state"] = "failed"

    def _refreshed(r: dict, new) -> Optional[dict]:
        """What a source's `refresh` may change on a row — its revision, checksum, size and time — and only when the
        revision really moved; anything else it answers is not a re-row."""
        if not isinstance(new, dict) or not new.get("rev") or str(new["rev"]) == str(r.get("rev") or ""):
            return None
        size, checksum = new.get("size"), new.get("checksum")
        if checksum is not None and not (isinstance(checksum, dict) and checksum.get("kind") and checksum.get("value")):
            raise ValueError("a refreshed checksum it cannot read")
        return {"rev": str(new["rev"]), "checksum": checksum,
                "size": int(size) if size is not None else None,
                "modified": new.get("modified") if new.get("modified") is not None else r.get("modified")}

    def _copy_batch(entry: dict, st: dict, hand: ProjectHand, source, batch: list, mine: str) -> bool:
        """Seal the batch with NO lock held, then commit it; True when an outage stopped it (nothing counted)."""
        sealed, t0, outage = [], clock(), False
        for r in batch:
            if not _lease_renew(mine):
                raise _LeaseLost()
            try:
                hint = int(r["size"]) if r.get("size") is not None else None
                with source.open(r) as dl:
                    put = hand.kl.put_stream(dl, size_hint=hint)
                    dl.read(-1)                        # read to the end: the checksum check runs there
                if r.get("size") is None:              # an export: its size is what was really copied
                    r["size"] = int(put["size"])
                elif int(put["size"]) != int(r["size"]):
                    raise srcmod.Mismatch(f"{r['path_display']}: {put['size']} bytes, the source said {r['size']}")
                sealed.append((r, put))
            except srcmod.Skip as e:                   # never copied, never a try (Google's export cap)
                r["state"], r["why"] = "skipped", str(e)[:300]
            except srcmod.Mismatch as e:
                # edited after it was listed? Re-row ONCE at its current revision — not a try; it waits for the next
                # step. A second mismatch, or one at an unchanged revision, is the file's fault. A source that cannot
                # say (throttled, down, an answer it cannot read) is an outage: no try, the next step asks again.
                new = None
                if not r.get("rerowed"):
                    try:
                        new = _refreshed(r, source.refresh(r))
                    except srcmod.ITEM_FAULTS:
                        new = None
                    except Exception as e2:                # noqa: BLE001 — never a 500 that wedges every import
                        r["why"] = f"waiting: {type(e2).__name__}: {str(e2)[:200]}"
                        outage = True
                        break
                if new:
                    r.update(new)
                    r["rerowed"], r["why"] = True, "edited after listing: re-rowed at its new revision"
                    if r.get("size") is not None and int(r["size"]) > imp.MAX_FILE_BYTES:
                        r["state"], r["why"] = "skipped", f"over the {imp.MAX_FILE_BYTES // 1024 ** 3} GB ceiling"
                else:
                    _file_fault(r, str(e), st)
            except srcmod.ITEM_FAULTS as e:
                _file_fault(r, str(e), st)             # this file: a try
            except (srcmod.SourceError, ContentError, OSError, ValueError) as e:
                r["why"] = f"waiting: {type(e).__name__}: {str(e)[:200]}"
                outage = True                          # the source or the store: nothing counted, stop for this step
                break
        took = max(clock() - t0, 0.001)
        moved = sum(int(p["size"]) for _r, p in sealed)
        if moved:
            st["rate"] = int(moved / took)
        if sealed:
            if not _lease_renew(mine):
                raise _LeaseLost()
            try:
                _commit_import(entry, st, hand, sealed)
            except _Refusal as e:
                if e.status != 400:
                    raise
                for one in sealed:                     # the book refused the batch: find the file it refused
                    try:
                        _commit_import(entry, st, hand, [one])
                    except _Refusal as e1:
                        if e1.status != 400:
                            raise
                        _file_fault(one[0], f"the book refused it: {e1.detail}", st)
        return outage

    def _commit_import(entry: dict, st: dict, hand: ProjectHand, sealed: list) -> None:
        """ONE commit, under the project's lock: each sealed file where the BOOK allows (a name staged in this very
        commit counts as taken), and the import record."""
        now = _iso(clock())

        def fn(stage, record):
            staged: set = set()

            def at(path: str):
                return {"staged": True} if path in staged else record(path)
            done = []
            for r, put in sealed:
                dest = imp.resolve_dest(at, r)
                if dest is not None:
                    stage(dest + ".yobj", imp.build_record(hand.book_uuid, put, r, dest, source=entry["source"],
                                                           import_id=entry["id"],
                                                           now=now),
                          derivatives=tuple(put["derivative_kuris"]), held=int(put["size"]))
                    staged.add(dest + ".yobj")
                done.append((r, dest))
            counts = dict(st["counts"])
            counts["done"] += len(done)
            counts["bytes_done"] += sum(int(r["size"]) for r, _d in done)
            stage(entry["dest"] + "/.import.yobj", pf.build_folder_import(
                project_id=entry["project"], source=entry["source"], folder_id=entry["folder_id"], path_display=entry["path_display"],
                confirmed_gmail=entry["confirmed_gmail"], state=st["phase"], files_total=counts["total"],
                files_done=counts["done"], files_skipped=counts["skipped"], files_failed=counts["failed"],
                bytes_done=counts["bytes_done"], rate_bytes_per_second=int(st.get("rate") or 0),
                started_at=st["started_at"], updated_at=now, finished_at=st.get("finished_at") or ""))
            return done
        done = _project_write(hand, fn, lambda d: f"imports: {entry['project']} {len(d)} file(s) from {entry['source']} "
                                                  f"{entry['path_display']}")
        for r, dest in done:                           # the commit landed: only now does the manifest move
            r["state"], r["record"] = "done", (dest + ".yobj") if dest else "already copied"

    # ---- archiving a project's mail (Part 8 P6.1): the message and its attachments into the project folder --
    #
    # The hands read the mailbox (gmail.readonly), so the walls are theirs, not the routine's word (the #819 gate):
    #   * the message is AUTHENTICATED (Google's topmost Authentication-Results: DMARC, or SPF and DKIM) and not
    #     spam or trash — a forged From/To/Cc never counts;
    #   * the tenant mailbox is on it (To/Cc/From; never only Bcc), with one sender;
    #   * its THREAD is pinned to one project the first time it is filed — another project is a 409;
    #   * a person of the project (registered to it) is on it — or, when only the custodian is, the thread is
    #     already this project's, or the subject carries the [project-id] tag, or the custodian confirmed the
    #     project by mail (`confirmed_gmail`: his own authenticated message naming the project id).
    # Attachments are fetched and sealed BEFORE the write lock; the lock only re-checks and stages.

    ARCHIVE_FILE_BYTES = 25 * 1024 * 1024
    ARCHIVE_TOTAL_BYTES = 100 * 1024 * 1024
    ATT_NAME_CHARS = 150

    def _epoch(iso: str) -> float:
        import calendar
        try:
            return float(calendar.timegm(time.strptime(iso, "%Y-%m-%dT%H:%M:%SZ")))
        except (TypeError, ValueError):
            return 0.0

    def _norm(addrs) -> set:
        out = set()
        for a in addrs:
            try:
                out.add(da.normalize_email(a))
            except ValueError:
                pass
        return out

    def _project_emails(ov: dict, pid: str) -> set:
        """The confirmed emails of the project's people who are STILL registered to it."""
        out = set()
        for p in ov.get("people") or []:
            try:
                _in_project(p.get("address"), pid)
            except _Refusal:
                continue
            out |= _norm((directory().book.active_actant(p["address"]) or {}).get("emails") or [])
        return out | {c["email"] for c in _contacts(ov)}

    def _read(gmail_id: str) -> dict:
        try:
            return ma.parse(reader.message(gmail_id))
        except ma.NotFound:
            raise _Refusal(404, "no such message in the tenant mailbox")
        except ma.ReadError as e:
            raise _Refusal(502, f"the message could not be read: {e}")

    def _text_of(gmail_id: str) -> str:
        """The plain-text parts of a message (≤64 KB) — only to find a project id in the custodian's confirmation."""
        import base64 as b64
        try:
            msg = reader.message(gmail_id)
        except ma.ReadError:
            return ""
        out: list = []

        def walk(part):
            body = part.get("body") or {}
            if part.get("mimeType") == "text/plain" and body.get("data"):
                d = body["data"]
                out.append(b64.urlsafe_b64decode(d + "=" * (-len(d) % 4))[:65536].decode("utf-8", "replace"))
            for c in part.get("parts") or []:
                walk(c)
        walk(msg.get("payload") or {})
        return "\n".join(out)[:65536]

    def _own_text(gmail_id: str) -> str:
        """The sender's OWN text of a message: its first top-level `text/plain` body part (≤64 KB) — never a part
        inside an attached message (`message/*`), never an attachment (a filename, or a Content-Disposition of
        attachment). A message forwarded AS AN ATTACHMENT is somebody else's words, whatever it says."""
        import base64 as b64
        try:
            msg = reader.message(gmail_id)
        except ma.ReadError:
            return ""

        def attached(part) -> bool:
            disp = next((str(h.get("value") or "") for h in part.get("headers") or []
                         if str(h.get("name", "")).lower() == "content-disposition"), "")
            return bool(part.get("filename")) or disp.strip().lower().startswith("attachment")

        def walk(part):
            mime = str(part.get("mimeType") or "").lower()
            if mime.startswith("message/") or attached(part):
                return None
            body = part.get("body") or {}
            if mime == "text/plain" and body.get("data"):
                d = body["data"]
                return b64.urlsafe_b64decode(d + "=" * (-len(d) % 4))[:65536].decode("utf-8", "replace")
            for child in part.get("parts") or []:
                got = walk(child)
                if got is not None:
                    return got
            return None
        return walk(msg.get("payload") or {}) or ""

    def _pin(thread_id: str) -> Optional[str]:
        """The project the thread is pinned to — None when unpinned, given back, or never filed with every hold
        lapsed (a filing that died)."""
        got, _ = ledger.store.read(f"pins/threads/{thread_id}.json")
        got = got or {}
        if got.get("project_id") and not int(got.get("filed") or 0) and not _holds(got):
            return None
        return got.get("project_id")

    PIN_HOLD_SECONDS = 3600                 # a hold this old is a filing that died (a killed process): it lapses

    def _holds(have: dict) -> int:
        """The live holds: a hold not renewed within PIN_HOLD_SECONDS lapses (the #819 gate)."""
        if clock() - float(have.get("held_at") or 0) > PIN_HOLD_SECONDS:
            return 0
        return int(have.get("holds") or 0)

    def _pin_to(thread_id: str, pid: str) -> None:
        """Pin the thread to `pid` AND count this filing as in progress, in one CAS step — atomically, once; a pin
        to another project is a 409 — unless it was never filed and its holds lapsed; a given-back pin (project
        None) is taken anew."""
        name = f"pins/threads/{thread_id}.json"
        for _ in range(8):
            fresh = {"thread_id": thread_id, "project_id": pid, "pinned_at": _iso(clock()), "holds": 1, "filed": 0,
                     "held_at": clock()}
            if ledger.store.create(name, fresh):
                return
            have, gen = ledger.store.read(name)
            have = have or {}
            owner = have.get("project_id")
            if owner == pid:
                if ledger.store.replace(name, {**have, "holds": _holds(have) + 1, "held_at": clock()}, gen):
                    return
            elif owner is None or (not int(have.get("filed") or 0) and not _holds(have)):
                if ledger.store.replace(name, {**fresh, "filed": int(have.get("filed") or 0) if owner is None else 0},
                                        gen):
                    return
            else:
                raise _Refusal(409, "that thread is another project's")
        raise _Refusal(409, "the thread's pin kept moving — try again")

    def _pin_count(thread_id: str, pid: str, *, holds: int = 0, filed: int = 0) -> None:
        """Move the pin's counts in one CAS loop: `holds` = filings in progress, `filed` = filings landed. A pin
        whose counts are both zero after a failure is GIVEN BACK — a thread is never left pinned with nothing
        filed, and never unpinned while another filing of it is still on its way (the #819 gate)."""
        name = f"pins/threads/{thread_id}.json"
        for _ in range(8):
            try:
                have, gen = ledger.store.read(name)
            except Exception:  # noqa: BLE001
                break
            if (have or {}).get("project_id") != pid:
                return
            new = {**have, "holds": max(0, _holds(have) + holds), "filed": int(have.get("filed") or 0) + filed,
                   "held_at": clock()}
            if new["holds"] == 0 and new["filed"] == 0:
                new = {**new, "project_id": None, "released_at": _iso(clock())}
            if ledger.store.replace(name, new, gen):
                return
        log.warning("mail: the pin counts on %s did not land", thread_id)

    def _att_name(here: str, filename: str, i: int) -> str:
        import os as _os
        from content.record_dest import url_name
        raw = _os.path.basename(str(filename or "")).replace("\\", "_")
        ext = re.search(r"\.([A-Za-z0-9]{1,10})$", raw)
        try:
            name = url_name(raw) if raw and not raw.startswith(".") else ""
        except ValueError:
            name = ""
        if not name:
            name = f"attachment-{i}" + (f".{ext.group(1).lower()}" if ext else "")
        if len(name) > ATT_NAME_CHARS:
            keep = f".{ext.group(1).lower()}" if ext else ""
            name = name[:ATT_NAME_CHARS - len(keep)].rstrip("._-") + keep
        return f"{here}/{name}.yobj"

    @app.post("/mail/archive")
    @idempotent
    async def mail_archive(request: Request):
        authed(request)
        b = await _body(request)
        _needs_key(b)
        return await run_in_threadpool(_mail_archive, b)

    def _mail_archive(b: dict) -> JSONResponse:
        """File one message of a project's correspondence: a `mail_record` (headers, the routine's summary — never
        the body) and each attachment as a sealed record beside it, at correspondence/<YYYY-MM>/<DD>/<thread>/
        (Gmail's own receive date). 25 MB a file, 100 MB a message; a message is filed once (a second call answers
        what was filed). The walls are in the section comment above."""
        _projects_on()
        if reader is None or not mail_from:
            raise _Refusal(503, "the hands cannot read mail (no gmail.readonly reader configured)")
        row = _row(b.get("project"))
        ctx = _archive_prepare(row, b)
        if ctx.get("filed_before") is not None:
            have = ctx["filed_before"]
            return JSONResponse({"mail_record": ctx["rec_path"],
                                 "attachments": [a["path"] for a in have.get("attachments") or []],
                                 "filed_before": True}, headers=_NO_STORE)
        hand, pid, thread = ctx["hand"], row["project_id"], ctx["msg"]["thread_id"]
        _pin_to(thread, pid)                              # the thread is this project's from now on (a hold)
        try:
            blobs = _archive_fetch(ctx)                   # the Gmail fetch happens OUTSIDE the lock

            def fn(stage, record):
                return _op_archive(stage, record, row, ctx, blobs, _iso(clock()))
            mr, before = _project_write(hand, fn, f"projects: {pid} archived gmail:{ctx['gmail_id']}")
        except BaseException:
            _pin_count(thread, pid, holds=-1)            # given back if nothing of the thread is filed
            raise
        _pin_count(thread, pid, holds=-1, filed=+1)
        err = None if before else _file_row(hand, row)
        return JSONResponse({"mail_record": ctx["rec_path"],
                             "attachments": [a["path"] for a in mr.get("attachments") or []],
                             **({"filed_before": True} if before else {}), **({"index_error": err} if err else {})},
                            status_code=200 if before else 201, headers=_NO_STORE)

    def _archive_prepare(row: dict, b: dict) -> dict:
        """Every check of an archive that needs no lock — the message read from Gmail, its authentication, the
        pin, the people/custodian wall, the size caps — as a context for `_archive_fetch` and `_op_archive`.
        `filed_before` is the record when the message is already filed."""
        if reader is None or not mail_from:
            raise _Refusal(503, "the hands cannot read mail (no gmail.readonly reader configured)")
        pid = row["project_id"]
        try:
            gmail_id = pf.valid_gmail_id(b.get("message_id"), "message_id")
            summary = pf.bounded(b.get("summary"), pf.MAIL_SUMMARY_WORDS, "the summary")
            confirmed = b.get("confirmed_gmail")
            if confirmed is not None:
                pf.valid_gmail_id(confirmed, "confirmed_gmail")
            item_n = b.get("confirmed_item")
            if item_n is not None and (confirmed is None or isinstance(item_n, bool) or not isinstance(item_n, int)
                                       or not 1 <= item_n <= WHICH_BATCH):
                raise ValueError(f"confirmed_item is this message's number (1–{WHICH_BATCH}) in his batched "
                                 "answer, beside confirmed_gmail")
        except (ValueError, TypeError) as e:
            raise _Refusal(400, f"refused: {e}")
        msg = _read(gmail_id)
        if msg["gmail_id"] != gmail_id:
            raise _Refusal(502, "gmail answered with a different message")
        try:
            pf.valid_gmail_id(msg["thread_id"], "thread_id")
        except (ValueError, TypeError):
            raise _Refusal(502, "gmail answered with an unusable thread id")
        if {"SPAM", "TRASH"} & set(msg["labels"]):
            raise _Refusal(403, "a message in spam or trash is not archived")
        if msg["from_count"] != 1:
            raise _Refusal(422, "the message has no single sender")
        tenant = da.normalize_email(mail_from).rsplit("@", 1)[1]
        if not ma.authenticated(msg["auth_headers"], msg["from"], internal_domain=tenant):
            raise _Refusal(403, "the message is not authenticated for its From domain — its headers prove nothing")
        everyone = _norm([msg["from"]] + msg["to"] + msg["cc"])
        if da.normalize_email(mail_from) not in everyone:
            raise _Refusal(403, "the tenant mailbox is not on that message")
        pinned = _pin(msg["thread_id"])
        if pinned is not None and pinned != pid:
            raise _Refusal(409, f"that thread is {pinned}'s")
        hand = _hand(row)
        ov = _overview(hand.record, row)
        # the custodian is on most threads and usually among the people too: HIS address never counts as "a person
        # of the project is on it" — only the tag, the pin or his word lets a custodian-only message in
        if not everyone & (_project_emails(ov, pid) - {notify_key}):
            if not notify_key or notify_key not in everyone:
                raise _Refusal(403, "neither the project's people nor the custodian are on that message")
            tagged = re.search(rf"\[{re.escape(pid)}\]", msg["subject"] or "", re.IGNORECASE) is not None
            vouched = False
            if confirmed is not None and not tagged and pinned != pid:
                # his ANSWER to the hands' which-project question about THIS message: in that question's own thread,
                # his own authenticated mail after the message — an EXPLICIT `file <project-id>` as the first line of
                # his own words (never the subject, never prose) answering the LATEST question asked in that thread
                # before his reply, which must be about this message and offer this project (the #819 gate)
                c = _read(confirmed)
                q, _ = ledger.store.read(f"questions/{c['thread_id']}.json")
                reply_at = _epoch(c["received"])
                before = [x for x in (q or {}).get("questions") or [] if float(x.get("asked_at") or 0) <= reply_at]
                latest = max(before, key=lambda x: float(x.get("asked_at") or 0)) if before else None
                his = (c["from_count"] == 1 and _norm([c["from"]]) == {notify_key}
                       and ma.authenticated(c["auth_headers"], c["from"], internal_domain=tenant)
                       and c["received"] >= msg["received"])
                if latest is None or not his:
                    vouched = False
                elif "batch" in latest:
                    # a batched question (R2b): his reply's EVERY own line is `<n> file <pid>` for an item of that
                    # question and one of its candidates, each item once — one other line voids the reply — and
                    # the line for THIS message's number names this project
                    asked = next((x for x in latest["batch"] if x.get("n") == item_n), None) if item_n else None
                    answers = (_batch_answers(latest["batch"], _text_of(confirmed))
                               if asked is not None and asked.get("message_id") == gmail_id else None)
                    vouched = answers is not None and answers.get(item_n) == pid
                else:
                    vouched = (item_n is None and latest.get("message_id") == gmail_id
                               and pid in (latest.get("candidates") or [])
                               and ma.filing_command(_text_of(confirmed)) == pid)
            if pinned != pid and not tagged and not vouched:
                raise _Refusal(403, "only the custodian is on that message: tag the subject [" + pid + "], or "
                                    "confirm the project by mail (confirmed_gmail)")
        atts = msg["attachments"]
        if len(atts) > pf.ATTACHMENTS:
            raise _Refusal(413, f"a message files at most {pf.ATTACHMENTS} attachments")
        if any(a["size"] > ARCHIVE_FILE_BYTES for a in atts) or sum(a["size"] for a in atts) > ARCHIVE_TOTAL_BYTES:
            raise _Refusal(413, "an attachment is over 25 MB, or the message over 100 MB: ask for an upload link")
        rec_path = pf.mail_record_path(row["folder"], msg["received"], msg["thread_id"], gmail_id)
        ctx = {"hand": hand, "msg": msg, "gmail_id": gmail_id, "summary": summary, "atts": atts,
               "rec_path": rec_path, "here": rec_path.rsplit("/", 1)[0], "filed_before": None}
        have = hand.record(rec_path)
        if have is not None and not _archive_filed(have, gmail_id):
            raise _Refusal(409, "something else sits where this message would be filed")
        if _archive_filed(have, gmail_id):
            ctx["filed_before"] = have
        return ctx

    def _batch_answers(batch: list, text: str):
        """`{n: pid}` of his answer to a batched which-project question, or None when the reply is void: a line
        that is not `<n> file <pid>`, a number the question did not ask, a project not offered for it, or a
        number answered twice."""
        offered = {x.get("n"): set(x.get("candidates") or []) for x in batch}
        lines = ma.own_lines(text)
        answers: dict = {}
        for line in lines:
            got = ma.batch_command(line)
            if got is None or got[0] not in offered or got[1] not in offered[got[0]] or got[0] in answers:
                return None
            answers[got[0]] = got[1]
        return answers or None

    def _archive_filed(rec, gmail_id: str) -> bool:
        return bool(rec) and rec.get("ytype") == pf.MAIL_RECORD_YTYPE and rec.get("gmail_id") == gmail_id

    def _archive_fetch(ctx: dict) -> list:
        """The attachments' bytes from Gmail — never under a book's lock — re-checked against the caps."""
        blobs, total = [], 0
        for i, a in enumerate(ctx["atts"], start=1):
            try:
                data = ma.attachment_bytes(reader, ctx["gmail_id"], a)
            except ma.ReadError as e:
                raise _Refusal(502, f"attachment {a['filename']!r} could not be read: {e}")
            total += len(data)
            if len(data) > ARCHIVE_FILE_BYTES or total > ARCHIVE_TOTAL_BYTES:
                raise _Refusal(413, f"{a['filename']!r} is larger than declared — over the archive's limits")
            blobs.append((i, a, data))
        return blobs

    def _op_archive(stage, record, row: dict, ctx: dict, blobs: list, now: str) -> tuple:
        """File the message (inside a project write): `(mail_record, filed_before)`. Attachments are sealed here,
        under the book's lock, as the drive does."""
        from content.leaf import build_document_leaf
        from content.record_dest import numbered
        hand, msg, gmail_id, rec_path, here = ctx["hand"], ctx["msg"], ctx["gmail_id"], ctx["rec_path"], ctx["here"]
        again = record(rec_path)
        if _archive_filed(again, gmail_id):
            return again, True
        if again is not None:
            raise _Refusal(409, "something else sits where this message would be filed")
        taken, out = {rec_path}, []
        for i, a, data in blobs:
            size, put = len(data), hand.put(data)
            dest, n = _att_name(here, a["filename"], i), 1
            first = dest
            while dest in taken or record(dest) is not None:
                n += 1
                dest = numbered(first, n)
            taken.add(dest)
            leaf = build_document_leaf(hand.book_uuid, put["kuri"], mime_type=a["mime"][:200],
                                       label=(a["filename"] or f"attachment-{i}")[:200],
                                       description=f"attachment of gmail:{gmail_id} from {msg['from']}")
            stage(dest, leaf, derivatives=tuple(put["derivative_kuris"]), held=int(put["size"]))
            out.append({"name": (a["filename"] or f"attachment-{i}")[:200], "path": dest, "size": size,
                        "mime": a["mime"][:200]})
        mr = pf.build_mail_record(gmail_id=gmail_id, thread_id=msg["thread_id"], sender=msg["from"],
                                  date=msg["date"], subject=(msg["subject"] or "")[:pf.SUBJECT_CHARS],
                                  summary=ctx["summary"], project_id=row["project_id"], folder=row["folder"],
                                  to=msg["to"][:pf.RECIPIENTS], cc=msg["cc"][:pf.RECIPIENTS], attachments=out)
        stage(rec_path, mr)
        stage(pf.overview_path(row["folder"]),
              pf.build_overview(**_overview_args(_overview(record, row), row, last_activity_at=now,
                                                 updated_at=now)))
        return mr, False

    # ---- one mail, one commit (Part 11 Z2) ---------------------------------------------------------------
    #
    # Everything one mail does to one project — archive it, file the requests it raises, move the requests it
    # answers, update the overview — in ONE team-book commit and at most one index filing, instead of one of each
    # per call. Each op is the single route's own op with the single route's own checks; one refusal refuses the
    # call and nothing is written (the blobs of sealed attachments may stay, unreferenced, as a failed archive's do).

    APPLY_OPS = 10                                       # requests, and moves, per call

    @app.post("/projects/apply")
    @idempotent
    async def project_apply(request: Request):
        authed(request)
        b = await _body(request)
        _needs_key(b)
        return await run_in_threadpool(_project_apply, b)

    def _project_apply(b: dict) -> JSONResponse:
        _projects_on()
        unknown = set(b) - {"project", "idempotency_key", "archive", "requests", "moves", "overview"}
        if unknown:
            raise _Refusal(400, f"apply takes project, archive, requests, moves, overview — not {sorted(unknown)}")
        row = _row(b.get("project"))
        pid = row["project_id"]
        reqs, moves = b.get("requests") or [], b.get("moves") or []
        if not isinstance(reqs, list) or not all(isinstance(r, dict) for r in reqs) or len(reqs) > APPLY_OPS:
            raise _Refusal(400, f"requests is a list of at most {APPLY_OPS} requests")
        if not isinstance(moves, list) or not all(isinstance(m, dict) for m in moves) or len(moves) > APPLY_OPS:
            raise _Refusal(400, f"moves is a list of at most {APPLY_OPS} moves")
        paths = [_move_path(row, m.get("path")) for m in moves]
        if len(set(paths)) != len(paths):
            raise _Refusal(400, "a request moves once per call")
        ovb = b.get("overview")
        if ovb is not None and not isinstance(ovb, dict):
            raise _Refusal(400, "overview is an object of overview changes")
        stray = set(ovb or {}) - {"status", "phase", "summary", "last_activity_at", "last_nudged_at", "next_check_at",
                                  "people", "overdue"}
        if stray:
            raise _Refusal(400, f"an overview change is one of the overview's own fields — not {sorted(stray)}")
        changes, overdue, confirmed = _overview_changes(row, ovb or {})
        if changes.get("status") == "closed":
            raise _Refusal(403, "apply never closes a project: a close is the operator's own command")
        arch = b.get("archive")
        if arch is not None and not isinstance(arch, dict):
            raise _Refusal(400, "archive is {message_id, summary, confirmed_gmail?, confirmed_item?}")
        if not (arch or reqs or moves or ovb):
            raise _Refusal(400, "nothing to apply")
        ctx = _archive_prepare(row, arch) if arch else None
        archiving = ctx is not None and ctx["filed_before"] is None
        hand = ctx["hand"] if ctx else _hand(row)
        thread = ctx["msg"]["thread_id"] if ctx else None
        if archiving:
            _pin_to(thread, pid)
        try:
            blobs = _archive_fetch(ctx) if archiving else []
            now = _iso(clock())

            def fn(stage, record):
                ol = _Overlay(stage, record)
                out = {"archive": None, "requests": [], "moves": [], "overview": None}
                if archiving:
                    out["archive"] = _op_archive(ol.stage, ol.record, row, ctx, blobs, now)
                for r in reqs:
                    path, req, _ = _op_request(ol.stage, ol.record, row, r, now)
                    out["requests"].append({"path": path, "uuid": req["uuid"], "status": req["status"]})
                for path, m in zip(paths, moves):
                    req, moved, _ = _op_move(ol.stage, ol.record, row, path, m, now)
                    out["moves"].append({"path": path, "from": req["status"], "status": moved["status"]})
                if ovb is not None:
                    out["overview"] = _op_overview(ol.stage, ol.record, row, changes, confirmed, now)
                ol.land()
                return out

            def message(out) -> str:
                parts = []
                if out["archive"] and not out["archive"][1]:
                    parts.append(f"archived gmail:{ctx['gmail_id']}")
                parts += [f"request {r['uuid'][:8]}" for r in out["requests"]]
                parts += [f"request {m['path'].rsplit('/', 1)[-1][:8]} {m['from']} → {m['status']}"
                          for m in out["moves"]]
                if out["overview"]:
                    parts.append(f"overview ({', '.join(sorted(changes)) or 'resync'})")
                return f"projects: {pid} " + "; ".join(parts or ["nothing new"])
            out = _project_write(hand, fn, message)
        except BaseException:
            if archiving:
                _pin_count(thread, pid, holds=-1)
            raise
        if archiving:
            _pin_count(thread, pid, holds=-1, filed=+1)
        wrote = bool(out["requests"] or out["moves"] or out["overview"]
                     or (out["archive"] and not out["archive"][1]))
        err = _file_row(hand, row, overdue if ovb is not None else None) if wrote else None
        body: dict = {"project": pid, "requests": out["requests"], "moves": out["moves"]}
        if ctx is not None:
            mr = ctx["filed_before"] if ctx["filed_before"] is not None else out["archive"][0]
            body["archive"] = {"mail_record": ctx["rec_path"],
                               "attachments": [a["path"] for a in mr.get("attachments") or []],
                               **({"filed_before": True}
                                  if ctx["filed_before"] is not None or out["archive"][1] else {})}
        if out["overview"] is not None:
            body["overview"] = out["overview"][0]
        if err:
            body["index_error"] = err
        return JSONResponse(body, status_code=201 if wrote else 200, headers=_NO_STORE)

    # ---- residents' compensation (docs/residents-build-plan.md §4, R7): agreements and the contracts under them ---
    # Writes are the custodian's: the residents SETTINGS bearer (the toolbox, fulfilling an APPROVED governance
    # request) proposes, applies the approved proposal (compare-and-set on the resident's active leaf, `if_digest`;
    # the proposal's own digest pins WHAT was approved and is recorded in `set_by`), ends, and files the signed
    # contract an agreement rests on (the concierge never signs one: it records what the custodian reports). As
    # with the residents settings (R2), "the custodian approved" is the settings bearer's WORD — `set_by` is its
    # attestation, not a signature these hands can verify — until the custodian console (R11) shows approvals.
    # A replay of a write that landed is a 200, never a second change. The portal's bearer READS only, per request:
    # the acting resident's own agreement, or anyone's when the actor holds `accounts` or `admin` — every other
    # answer is the SAME 404 as "no agreement". Money is never moved here (plan §1.10). One tenant per deployment,
    # so there is no cross-tenant case to wall.
    from content import compensation as comp
    from content import contract as contract_mod

    NO_AGREEMENT = "no agreement"

    def _comp_write(fn, message: str):
        """One directory commit; a commit that did not land (or a transport that cannot move a leaf) is a 409,
        as /directory/*."""
        try:
            return directory().write(fn, now=_iso(clock()), message=message)
        except RuntimeError as e:
            raise _Refusal(409, str(e)[:300])

    def _approved_at(b: dict, key: str = "updated_at") -> str:
        """REQUIRED, not defaulted from the clock (a retry builds the identical record), and not in the future."""
        v = b.get(key)
        when = cm.instant_of(v) if isinstance(v, str) else None
        if when is None or when.timestamp() > clock() + CHORES_SKEW:
            raise _Refusal(422, f"{key} is required: the approval's ISO 8601 instant, not in the future")
        try:
            return pf.instant(v, key)
        except ValueError as e:
            raise _Refusal(422, str(e)[:300])

    def _cas_token(v, what: str = "if_digest") -> str:
        if not isinstance(v, str) or not (v == comp.ABSENT or re.fullmatch(r"blake3:[0-9a-f]{64}", v)):
            raise _Refusal(422, f"{what} is the digest of the record the proposal was made against, or 'absent'")
        return v

    def _comp_propose(b: dict) -> tuple:
        extra = sorted(set(b) - set(comp.PROPOSAL_KEYS) - {"agreement_id", "created_at"})
        if extra:
            raise _Refusal(422, f"a proposal carries its terms only, not {extra[:5]} (status and approval are the "
                                "custodian's apply)")
        created_at = _approved_at(b, "created_at")
        try:
            rec = comp.build_agreement(agreement_id=b.get("agreement_id"), created_at=created_at,
                                       **{k: b.get(k) for k in comp.PROPOSAL_KEYS})
        except (ValueError, TypeError) as e:
            raise _Refusal(422, str(e)[:500])
        book = directory().book
        person = book.read_resident(rec["resident"])
        if person is None or person.get("status") == "retired":
            raise _Refusal(422, "resident is a pending or active resident of this directory")
        try:
            standing = book.proposal_standing(rec)
        except ValueError as e:
            raise _Refusal(409, str(e)[:300])
        if standing is not None:                         # filed already — perhaps applied or ended since: a replay
            return rec, standing[1], standing[0]
        try:
            _comp_write(lambda bk, now: bk.file_proposal(rec),
                        message=f"concierge: compensation proposal {rec['agreement_id']}")
        except ValueError as e:
            raise _Refusal(422, str(e)[:300])
        return rec, comp.proposed_path(rec), None

    @app.post("/residents/compensation/propose")
    async def residents_compensation_propose(request: Request):
        _bearer(request, residents_settings_token, "residents settings bearer")
        rec, path, standing = await run_in_threadpool(_comp_propose, await _json_object(request))
        return JSONResponse({"path": path, "proposal_digest": comp.digest(rec), "agreement": comp.view(rec),
                             "replay": standing is not None, "standing": standing or "proposed"},
                            status_code=200 if standing else 201, headers=_NO_STORE)

    def _comp_landed(rid: str, agreement_id: str, request_id: str, at: str) -> Optional[dict]:
        """The resident's active agreement when it IS this approval's result (a replay), else None."""
        have = directory().book.active_agreement(rid)
        if have and have["agreement_id"] == agreement_id and have["set_by"]["request"] == request_id \
                and have["activated_at"] == at:
            return have
        return None

    def _comp_apply(b: dict) -> tuple:
        try:
            rid = comp.check_resident(b.get("resident"))
            path = pf.folder_path(b.get("path"))
        except ValueError as e:
            raise _Refusal(422, str(e)[:300])
        m = re.fullmatch(r"/agreements/proposed/\d{4}-\d\d/([0-9a-f-]{36})\.yobj", path)
        if not m:
            raise _Refusal(422, "path is the proposal's path, as /residents/compensation/propose answered it")
        want = _cas_token(b.get("proposal_digest"), "proposal_digest")
        if want == comp.ABSENT:
            raise _Refusal(422, "proposal_digest is the approved proposal's digest")
        if_digest = _cas_token(b.get("if_digest"))
        at = _approved_at(b)
        book = directory().book
        set_by = {"request": b.get("request"), "approved_by": b.get("approved_by"), "proposal_digest": want,
                  "settings_digest": book.residents_settings()["digest"]}
        try:
            comp._set_by(set_by)
        except ValueError as e:
            raise _Refusal(422, str(e)[:300])
        landed = _comp_landed(rid, m.group(1), set_by["request"], at)
        if landed is not None:
            return landed, None, True
        try:
            def apply(bk, now):
                person = bk.read_resident(rid)
                if person is None or person.get("status") != "active":     # re-checked NOW, under the lock
                    raise ValueError("resident is not an active resident")
                prop = bk.read_agreement(path)
                if prop is not None and prop["resident"] != rid:
                    raise ValueError("the proposal is for another resident")
                return bk.activate_agreement(path, proposal_digest=want, if_digest=if_digest, set_by=set_by, now=at)
            active, ended = _comp_write(apply, message=f"concierge: compensation {m.group(1)} active for {rid}")
        except da.StaleAgreement as e:
            raise _Refusal(409, f"the resident's agreement changed since this proposal was approved (now "
                                f"{e.current}); propose again against the current one")
        except LookupError:
            raise _Refusal(404, "no such proposal")
        except ValueError as e:
            raise _Refusal(422, str(e)[:500])
        return active, ended, False

    @app.post("/residents/compensation/apply")
    async def residents_compensation_apply(request: Request):
        _bearer(request, residents_settings_token, "residents settings bearer")
        active, ended, replay = await run_in_threadpool(_comp_apply, await _json_object(request))
        return JSONResponse({"agreement": comp.view(active), "digest": comp.digest(active),
                             "ended": comp.view(ended) if ended else None, "replay": replay},
                            status_code=200 if replay else 201, headers=_NO_STORE)

    def _comp_end(b: dict) -> tuple:
        try:
            rid = comp.check_resident(b.get("resident"))
            aid = comp._canonical_uuid(b.get("agreement_id"))
            created = pf.instant(b.get("created_at"), "created_at (the agreement's)")
        except ValueError as e:
            raise _Refusal(422, str(e)[:300])
        if_digest = _cas_token(b.get("if_digest"))
        at = _approved_at(b)
        reason = b.get("reason")
        try:
            comp.no_bank_details(reason, "reason")
        except ValueError as e:
            raise _Refusal(422, str(e)[:300])
        book = directory().book
        done = book.read_agreement(f"/agreements/ended/{created[:7]}/{aid}.yobj")
        if done is not None and done["resident"] == rid and done["ended_at"] == at:
            return done, True
        have = book.active_agreement(rid)
        if have is not None and have["agreement_id"] != aid:
            raise _Refusal(409, "the resident's active agreement is another one; read it again")
        try:
            ended = _comp_write(lambda bk, now: bk.end_agreement(rid, if_digest=if_digest, now=at, reason=reason),
                                message=f"concierge: compensation {aid} ended")
        except da.StaleAgreement as e:
            raise _Refusal(409, f"the resident's agreement changed since this was approved (now {e.current})")
        except LookupError:
            raise _Refusal(404, NO_AGREEMENT)
        except ValueError as e:
            raise _Refusal(422, str(e)[:500])
        return ended, False

    @app.post("/residents/compensation/end")
    async def residents_compensation_end(request: Request):
        _bearer(request, residents_settings_token, "residents settings bearer")
        ended, replay = await run_in_threadpool(_comp_end, await _json_object(request))
        return JSONResponse({"agreement": comp.view(ended), "replay": replay}, status_code=200 if replay else 201,
                            headers=_NO_STORE)

    _CONTRACT_KEYS = ("project_id", "slug", "folder", "parties", "subject", "created_at", "status", "signed_copy",
                      "key_dates", "obligations", "updated_at")

    def _contract_file(b: dict) -> tuple:
        if_digest = _cas_token(b.get("if_digest"))
        folder = b.get("folder")
        m = re.fullmatch(r"/agreements/contracts/[0-9a-f]{2}/[0-9a-f]{2}/(res-[0-9a-f]{12})", folder) \
            if isinstance(folder, str) else None
        if not m or comp.contract_folder(m.group(1)) != folder:
            raise _Refusal(422, "folder is the resident's contracts folder, /agreements/contracts/<aa>/<bb>/<resident>")
        _approved_at(b, "created_at")
        at = _approved_at(b) if b.get("updated_at") is not None else b.get("created_at")
        try:
            rec = contract_mod.build_contract(**{k: b.get(k) for k in _CONTRACT_KEYS if b.get(k) is not None})
            path = contract_mod.contract_path(folder, rec["name"])
            comp.no_bank_details(rec["subject"], "subject")
            for d in rec["key_dates"]:
                comp.no_bank_details(d["what"], "a key date's what")
            for o in rec["obligations"]:
                comp.no_bank_details(o["what"], "an obligation's what")
                comp.no_bank_details(o["who"], "an obligation's who")
        except (ValueError, TypeError) as e:
            raise _Refusal(422, str(e)[:500])
        want = comp.digest(rec)
        if directory().book.contract_state(path)[1] == want:          # this very record is filed: a replay
            return rec, path, None, True
        try:
            _, ended = _comp_write(lambda bk, now: bk.file_contract(rec, path=path, if_digest=if_digest, now=at),
                                   message=f"concierge: contract {path} {rec['status']}")
        except da.StaleAgreement as e:
            raise _Refusal(409, f"the contract changed since this was read (now {e.current})")
        except ValueError as e:
            raise _Refusal(422, str(e)[:500])
        return rec, path, ended, False

    @app.post("/residents/contracts")
    async def residents_contract_file(request: Request):
        _bearer(request, residents_settings_token, "residents settings bearer")
        rec, path, ended, replay = await run_in_threadpool(_contract_file, await _json_object(request))
        return JSONResponse({"path": path, "digest": comp.digest(rec), "contract": rec,
                             "ended": comp.view(ended) if ended else None, "replay": replay},
                            status_code=200 if replay else 201, headers=_NO_STORE)

    def _comp_read(custodian: bool, acting: str, of: str) -> dict:
        book = directory().book
        if not isinstance(of, str) or not rs.RESIDENT_ID_RE.fullmatch(of):
            raise _Refusal(404, NO_AGREEMENT)
        if custodian:
            rec, current = book.agreement_state(of)
            return {"agreement": comp.view(rec) if rec else None, "digest": current}
        # the portal: the acting resident, re-checked NOW; anything not allowed is the SAME 404 as no agreement
        rights = book.resident_rights(acting) if isinstance(acting, str) and rs.RESIDENT_ID_RE.fullmatch(acting) \
            else None
        if rights is None or (acting != of and not ({"accounts", "admin"} & set(rights))):
            raise _Refusal(404, NO_AGREEMENT)
        rec = book.active_agreement(of)
        if rec is None:
            raise _Refusal(404, NO_AGREEMENT)
        return {"agreement": comp.view(rec)}

    @app.get("/residents/compensation")
    async def residents_compensation_read(request: Request):
        got = request.headers.get("authorization", "").encode("utf-8")
        custodian = bool(residents_settings_token) and hmac.compare_digest(
            got, f"Bearer {residents_settings_token}".encode("utf-8"))
        if not custodian:
            _bearer(request, residents_token, "residents bearer")
        q = request.query_params
        out = await run_in_threadpool(_comp_read, custodian, q.get("resident") or "", q.get("of") or "")
        return JSONResponse(out, headers=_NO_STORE)

    # ---- residents R8: charges (docs/residents-build-plan.md §4) -------------------------------------------------
    # What a resident earns, a line per source: a job approved under a `job` agreement (charged by the concierge to the
    # author of the approved submission when the review lands), a milestone of a `project` agreement (the custodian's
    # settings bearer, or an accounts/admin resident who is not the payee), an expense with its receipt (the resident,
    # under any agreement that allows expenses, within its monthly limit, a receipt once). ONE charge per source (the
    # id derives from it): a replay files nothing new; a job charge that cannot be made yet waits in a durable retry
    # list the drain sweeps. accounts/admin (not the payee) or the custodian void an open charge, with a reason;
    # invoiced and paid are R9/R10's. Read by the resident, accounts, admin and the custodian — anyone else gets the
    # SAME 404 as "no charges". Totals are derived from the leaves; money is Decimal and decimal strings, never a
    # float, and is never moved here (plan §1.10).
    from content import charges as chg

    #: the book charges are filed in — the agreements' book: the directory book for now; the tenant's finance book
    #: later (plan §4), and then this one line changes
    charges_book = directory
    NO_CHARGES = "no charges"
    #: an expense body: the receipt (≤ 10 MB) as base64, plus the claim's fields
    EXPENSE_BODY_MAX = chg.RECEIPT_MAX * 4 // 3 + 64 * 1024

    class _Filed(Exception):
        """The charge is already filed (a replay): nothing is staged, nothing is committed."""

        def __init__(self, rec: dict):
            super().__init__("already filed")
            self.rec = rec

    def _charge_write(fn, message: str):
        """One commit to the charges' book; `(record, True)` when filed now, `(record, False)` when it was filed
        already. A commit that did not land is a 409."""
        try:
            return charges_book().write(fn, now=_iso(clock()), message=message), True
        except _Filed as e:
            return e.rec, False
        except RuntimeError as e:
            raise _Refusal(409, str(e)[:300])

    # The work book's layout these reads rely on is R4's (#876, not merged yet): the approved submission's files at
    # /jobs/<YYYY-MM>/<job_id>/<n>/files/<name> (`residents_copy.submission_file_path`), and the subject's copy at
    # /jobs/<YYYY-MM>/<job_id>/subject/ — `subject.json` (the manifest) and `<name>.yobj` per file.
    SUBJECT_FOLDER = "subject"
    RETRY_NAME = "residents/charges/retry.json"
    STUCK_NAME = "residents/charges/stuck.json"
    #: tries before an owed charge is given up to the custodian (`stuck`); the drain backs off between them
    RETRY_MAX = 12
    RETRY_BACKOFF = 300                                  # seconds; doubles per attempt, capped at a day
    RETRY_BACKOFF_CAP = 24 * 3600
    #: a declared duration longer than this is not a video's (7 days)
    MAX_DURATION = 7 * 24 * 3600

    class _Final(Exception):
        """A charge that will never be made by trying again (a CID mismatch, a duration that is no duration): it goes
        to the custodian's `stuck` list, not the retry list."""

    def _work_read(job: dict, path: str) -> Optional[bytes]:
        """Bytes at `path` in the job's common (work) book, or None — the set must be bound to that book here."""
        if work_reader is not None:
            return work_reader(job, path)
        try:
            have, _ = ledger.store.read(_set_name(job["members_key"]))
            if (have or {}).get("state") != "ready" or have.get("work_book") != job.get("work_book"):
                return None
            if work_books is not None:                   # R4's work-book hand: the one the hand-ins are read from
                return work_books(have["work_book"], int(have["work_channel"])).read(path)
            return opener(have["work_book"], int(have["work_channel"])).kl.read_shallow(path)
        except Exception:  # noqa: BLE001 — not served, not there: unknown, and the charge waits (retry entry)
            return None

    def _work_json(job: dict, path: str) -> Optional[dict]:
        raw = _work_read(job, path)
        try:
            got = json.loads(raw) if raw is not None else None
        except (ValueError, RecursionError):
            raise _Final(f"{path.rsplit('/', 1)[-1]} in the work book is not JSON")
        return got if isinstance(got, dict) else None

    def _seconds(v, where: str) -> Optional[float]:
        """A declared duration: None when absent; `_Final` when present but not a finite positive number of seconds
        up to MAX_DURATION (`Infinity` parses as JSON in Python — it is refused here)."""
        if v is None:
            return None
        import math
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not 0 < v <= MAX_DURATION:
            raise _Final(f"the duration declared in {where} is not a video's ({v!r})")
        return v

    def _subject_duration(job: dict) -> Optional[float]:
        """The subject video's duration in seconds, AS THE ASSIGNER DECLARED IT — never the resident's word: the job
        record's `subject.duration_s` when the job type carries it; else `duration_s` in the subject's manifest the
        copy wrote (`subject.json`, on the manifest or on its video/media file); else the `duration` of the video's
        record in the copy (`<name>.yobj`). R4 (#876) writes none of these yet: until the assign route carries the
        declared duration, a per-minute job waits in the retry list, logged — never charged on a guess. A declared
        duration that is no duration is `_Final`."""
        got = _seconds((job.get("subject") or {}).get("duration_s"), "the job")
        if got is not None:
            return got
        folder = f"{rj.job_folder(job)}/{SUBJECT_FOLDER}"
        manifest = _work_json(job, f"{folder}/subject.json") or {}
        got = _seconds(manifest.get("duration_s"), "subject.json")
        if got is not None:
            return got
        videos = [f for f in manifest.get("files") or [] if isinstance(f, dict) and f.get("role") in ("video", "media")]
        videos += [f for f in (job.get("subject") or {}).get("files") or [] if f.get("role") == "media"]
        for f in videos:
            got = _seconds(f.get("duration_s"), "subject.json")
            if got is not None:
                return got
            name = f.get("name")
            if isinstance(name, str) and "/" not in name:
                rec = _work_json(job, f"{folder}/{name}.yobj") or {}
                got = _seconds(rec.get("duration"), f"{name}.yobj")
                if got is not None:
                    return got
        return None

    def _approved_cues(job: dict, sub: dict) -> Optional[int]:
        """The cues in the approved submission's subtitle files, COUNTED BY THE HANDS from the `.vtt` bytes in the work
        book (`charges.vtt_cues`) — never the counts the resident stated. EVERY `.vtt` must name a CID the hands can
        verify (`charges.verify_cid`: blake3, or R4's IPFS CIDv1) and its bytes must hash to it; anything else is
        `_Final` (never "count whatever is there"). The tracks of one
        review are aligned (timings locked), so the job's cues are the largest track's. None when a file is not in
        the work book yet (the charge waits)."""
        counts = []
        for f in sub.get("files") or []:
            if not str(f.get("name", "")).lower().endswith(".vtt"):
                continue
            cid = f.get("cid")
            if chg.cid_shape(cid) is None:
                raise _Final(f"{f.get('name')}: the submission names no CID the hands can verify")
            raw = _work_read(job, f"{rj.job_folder(job)}/{sub['n']}/files/{f['name']}")
            if raw is None:
                return None
            if not chg.verify_cid(cid, raw):
                raise _Final(f"{f['name']} in the work book is not the bytes the submission names")
            try:
                counts.append(chg.vtt_cues(raw))
            except ValueError as e:
                raise _Final(f"{f['name']}: {e}")
        return max(counts) if counts else 0

    def _charge_due(job_id: str) -> bool:
        """Whether a REPLAYED approval may try the job's charge now: not while it is given up (stuck — the custodian's
        to re-queue), nor while a retry is pending and not due (the replay would skip the backoff and spend a try)."""
        try:
            stuck, _ = ledger.store.read(STUCK_NAME)
            if job_id in ((stuck or {}).get("items") or {}):
                return False
            have, _ = ledger.store.read(RETRY_NAME)
            item = ((have or {}).get("items") or {}).get(job_id)
            return not isinstance(item, dict) or float(item.get("next_at") or 0) <= clock()
        except Exception:  # noqa: BLE001 — unknown: let the sweep do it
            log.exception("residents: job %s — its charge's retry state could not be read", job_id)
            return False

    def _settle(job_id: str, path: Optional[str], *, retry: Optional[str] = None, stuck: Optional[str] = None) -> None:
        """Where an approved job's charge stands now: owed and to be tried again (`retry`, with backoff — after
        RETRY_MAX tries it is given up to the custodian), given up (`stuck`: the custodian's list, never re-read by the
        drain), or settled (neither). NEVER raises: the approval it follows has landed; a failure here is logged."""
        try:
            now = clock()

            def drop(name: str):
                _cas(name, lambda cur: {"items": {k: v for k, v in ((cur or {}).get("items") or {}).items()
                                                  if k != job_id}})
            why = stuck
            if why is None and retry is not None:
                have, _ = ledger.store.read(RETRY_NAME)
                old = ((have or {}).get("items") or {}).get(job_id) or {}
                tries = int(old.get("attempts") or 0) + 1
                if tries >= RETRY_MAX:
                    why = f"given up after {tries} tries: {retry}"
            if why is not None:
                # onto the stuck list FIRST, then off the retry list: a failure between leaves it on both (the next
                # settle gives it up again), never on neither
                _cas(STUCK_NAME, lambda cur: {"items": {**((cur or {}).get("items") or {}),
                                                        job_id: {"path": path, "why": why[:300], "at": _iso(now)}}})
                drop(RETRY_NAME)
                log.error("residents: job %s — its charge is STUCK, for the custodian: %s", job_id, why)
                return
            if retry is None:                            # charged (or nothing owed): off both lists
                drop(RETRY_NAME)
                drop(STUCK_NAME)
                return

            def bump(cur: Optional[dict]) -> dict:
                items = dict((cur or {}).get("items") or {})
                old = items.get(job_id) or {}
                attempts = int(old.get("attempts") or 0) + 1
                items[job_id] = {"path": path, "why": retry[:300], "since": old.get("since") or _iso(now),
                                 "attempts": attempts,
                                 "next_at": now + min(RETRY_BACKOFF * 2 ** (min(attempts, 20) - 1),
                                                      RETRY_BACKOFF_CAP)}
                return {"items": items}
            _cas(RETRY_NAME, bump)
        except Exception:  # noqa: BLE001 — the approval stands; the list is fixed by the next replay or sweep
            log.exception("residents: job %s — its charge's retry state could not be recorded", job_id)

    #: a reason a job makes no charge that will not change by trying again (the approval's facts) — logged only
    _NO_CHARGE = ("no active agreement", "the agreement is ", "the agreement does not cover", "the rate earns nothing",
                  "hold no cues")

    def _charge_job(job: dict, path: Optional[str] = None) -> list:
        """An APPROVED job's charge: ONE, to the author of the approved submission, when their ACTIVE agreement is
        `job` and covers the job's kind (quantity by its `per`). Idempotent — the id derives from (job, resident) and
        the date from the approval. NEVER fails the approval (it has landed): what cannot be made NOW (the quantity is
        not established yet, a write did not land) goes to the durable retry list; what never will be by trying again
        (a CID mismatch, a duration that is none) to the custodian's stuck list; no agreement or a kind not covered is
        logged."""
        made: list = []
        try:
            if not isinstance(job, dict) or job.get("status") not in ("approved", "accepted"):
                return made
            path = path or rj.job_path(job["created_at"], job["job_id"])
        except Exception:  # noqa: BLE001
            log.exception("residents: an approved job's charge could not be worked out")
            return made
        retry, stuck = [], []
        try:
            at = next(h["at"] for h in reversed(job["history"]) if h["to"] == "approved")
            book = directory().book
            n = book.submissions_count(job)
            sub = book.read_submission(job, n) if n else None
            if sub is None:
                raise RuntimeError("the approved submission cannot be read")
            authors = [sub["by"]["resident"]] if sub["by"]["resident"] in job["assigned_to"] else []
        except Exception as e:  # noqa: BLE001
            log.exception("residents: job %s approved — its charge could not be worked out", job.get("job_id"))
            _settle(job["job_id"], path, retry=f"{type(e).__name__}: {e}")
            return made
        for rid in authors:                          # one author today; each is tried on its own
            try:
                if not rs.RESIDENT_ID_RE.fullmatch(rid):
                    log.info("residents: job %s — %s is an actant, not a resident: no charge", job["job_id"], rid)
                    continue
                cb = charges_book().book
                agreement = cb.active_agreement(rid)
                per = (agreement or {}).get("rates", {}).get("per") if (agreement or {}).get("model") == "job" else None
                cues = _approved_cues(job, sub) if per == "cue" else None
                duration = _subject_duration(job) if per == "minute" else None
                rec, why = chg.job_charge(job, rid, agreement, cues=cues, duration_seconds=duration, approved_at=at)
                if rec is None:
                    if any(f in why for f in _NO_CHARGE):
                        log.info("residents: job %s approved — no charge for %s: %s", job["job_id"], rid, why)
                    elif "duration" in why and duration is not None:
                        stuck.append(f"{rid}: {why}")
                    else:
                        log.warning("residents: job %s approved — the charge for %s waits: %s", job["job_id"], rid,
                                    why)
                        retry.append(f"{rid}: {why}")
                    continue
                if cb.find_charge(rid, rec["charge_id"], date=rec["date"]) is not None:
                    continue

                def fn(bk, _now, rec=rec, rid=rid):
                    now_agreement = bk.active_agreement(rid)        # re-read under the lock: the one charged on
                    if now_agreement is None or chg.agreement_ref(now_agreement) != rec["agreement"]:
                        raise RuntimeError("the resident's agreement changed meanwhile")
                    got, filed = bk.file_charge(rec)
                    if not filed:
                        raise _Filed(got)
                    return got
                try:
                    got, filed = charges_book().write(fn, now=_iso(clock()),
                                                      message=f"concierge: a job charge for {rid}"), True
                except _Filed as e:
                    got, filed = e.rec, False
                if filed:
                    made.append(got)
                    log.info("residents: job %s approved — charged %s %s %s", job["job_id"], rid, got["amount"],
                             got["currency"])
            except _Final as e:
                stuck.append(f"{rid}: {e}")
            except Exception as e:  # noqa: BLE001 — this author's charge is retried; the others go on
                log.exception("residents: job %s approved — the charge for %s did not land", job["job_id"], rid)
                retry.append(f"{rid}: {type(e).__name__}: {e}")
        _settle(job["job_id"], path, retry="; ".join(retry) or None, stuck="; ".join(stuck) or None)
        return made

    swept = {"at": None}
    SWEEP_EVERY = 300                                    # the drain's sweep: at most once per 5 minutes

    def _charge_sweep(throttled: bool = False) -> dict:
        """Work the durable retry list: each owed job that is DUE (its backoff passed) is charged again (idempotent by
        charge id). A job that is no longer approved or accepted (withdrawn) leaves the list, logged. The stuck list
        is never swept: it waits for the custodian. `throttled` (the drain's call) runs at most once per SWEEP_EVERY
        seconds; the route always runs."""
        if throttled and swept["at"] is not None and clock() - swept["at"] < SWEEP_EVERY:
            return {"done": [], "waiting": [], "throttled": True}
        swept["at"] = clock()
        have, _ = ledger.store.read(RETRY_NAME)
        done, waiting = [], []
        for job_id, item in sorted(((have or {}).get("items") or {}).items()):
            if not isinstance(item, dict):
                continue
            if float(item.get("next_at") or 0) > clock():
                waiting.append(job_id)
                continue
            job = directory().book.read_job(item.get("path") or "")
            if job is None or job["job_id"] != job_id or job["status"] not in ("approved", "accepted"):
                log.warning("residents: job %s left the charge retry list (%s)", job_id,
                            "no such job" if job is None else job["status"])
                _settle(job_id, None)
                done.append(job_id)
                continue
            _charge_job(job, item["path"])
            after, _ = ledger.store.read(RETRY_NAME)
            (waiting if job_id in ((after or {}).get("items") or {}) else done).append(job_id)
        return {"done": done, "waiting": waiting}

    app.state.residents_charge_sweep = _charge_sweep

    @app.post("/residents/charges/sweep")
    async def residents_charge_sweep(request: Request):
        """Charges still owed for approved jobs, tried again (the residents SETTINGS bearer; the drain runs it too).
        `{"job_id": …}` puts a STUCK job back on the retry list first (the custodian fixed what was wrong)."""
        _bearer(request, residents_settings_token, "residents settings bearer")
        raw = await request.body()
        try:
            body = json.loads(raw) if raw.strip() else {}
        except (ValueError, RecursionError):
            raise _Refusal(400, "the body is JSON, not nested past what JSON is for")
        if not isinstance(body, dict):
            raise _Refusal(400, "the body is a JSON object")
        job_id = body.get("job_id")
        if job_id is not None:
            if not isinstance(job_id, str):
                raise _Refusal(422, "job_id is a job's id")
            have, _ = ledger.store.read(STUCK_NAME)
            item = ((have or {}).get("items") or {}).get(job_id)
            if not isinstance(item, dict):
                raise _Refusal(404, "no such stuck charge")
            # onto the retry list FIRST, then off the stuck list: a failure between leaves it on both (harmless —
            # `_settle` clears the stuck entry when the charge lands), never on neither
            _cas(RETRY_NAME, lambda cur: {"items": {**((cur or {}).get("items") or {}),
                                                    job_id: {"path": item.get("path"), "why": "re-queued by the "
                                                             "custodian", "since": _iso(clock()), "attempts": 0,
                                                             "next_at": 0}}})
            _cas(STUCK_NAME, lambda cur: {"items": {k: v for k, v in ((cur or {}).get("items") or {}).items()
                                                    if k != job_id}})
        return JSONResponse(await run_in_threadpool(_charge_sweep), headers=_NO_STORE)

    @app.get("/residents/charges/stuck")
    async def residents_charges_stuck(request: Request):
        """Charges the hands gave up on, for the custodian (the residents SETTINGS bearer), and the retry list."""
        _bearer(request, residents_settings_token, "residents settings bearer")
        stuck, _ = ledger.store.read(STUCK_NAME)
        retry, _ = ledger.store.read(RETRY_NAME)
        return JSONResponse({"stuck": (stuck or {}).get("items") or {}, "retrying": (retry or {}).get("items") or {}},
                            headers=_NO_STORE)

    def _authority(b: dict, request: Request, need: tuple) -> dict:
        """Who acts on a charge write: the custodian (the residents SETTINGS bearer), or — on the portal's bearer —
        an ACTIVE resident (`acting`) holding one of `need`, re-checked now, with the portal's attestation."""
        got = request.headers.get("authorization", "").encode("utf-8")
        if residents_settings_token and hmac.compare_digest(got, f"Bearer {residents_settings_token}".encode()):
            return {"who": chg.CUSTODIAN}
        _bearer(request, residents_token, "residents bearer")
        acting = b.get("acting")
        rights = _active(acting)
        if rights is None:
            raise _Refusal(403, NOT_ACTIVE)
        if not set(need) & set(rights):
            raise _Refusal(403, f"only {' or '.join(need)} may do this")
        return {"who": acting, **_attest(b, acting)}

    def _charge_milestone(b: dict, by: dict) -> tuple:
        try:
            rid = comp.check_resident(b.get("resident"))
        except ValueError as e:
            raise _Refusal(422, str(e)[:300])
        if by["who"] == rid:
            raise _Refusal(403, "a milestone is approved by someone other than the person it pays")
        milestone = b.get("milestone")
        book = charges_book().book
        agreement = book.active_agreement(rid)
        if agreement is None:
            raise _Refusal(422, "the resident has no active agreement")
        try:
            rec = chg.milestone_charge(agreement, milestone, by=by, now=_iso(clock()))
        except ValueError as e:
            raise _Refusal(422, str(e)[:300])
        have = book.find_charge(rid, rec["charge_id"])
        if have is not None:                                  # once per (agreement, milestone)
            return have, False

        def fn(bk, _now):
            now_agreement = bk.active_agreement(rid)
            if now_agreement is None or chg.agreement_ref(now_agreement) != rec["agreement"]:
                raise _Refusal(409, "the resident's agreement changed meanwhile — try again")
            got, filed = bk.file_charge(rec)
            if not filed:
                raise _Filed(got)
            return got
        return _charge_write(fn, f"concierge: milestone charge for {rid}")

    @app.post("/residents/charges/milestone")
    async def residents_charge_milestone(request: Request):
        body = await _json_object(request)
        by = _authority(body, request, ("accounts", "admin"))
        rec, filed = await run_in_threadpool(_charge_milestone, body, by)
        return JSONResponse({"charge": chg.view(rec), "replay": not filed}, status_code=201 if filed else 200,
                            headers=_NO_STORE)

    def _charge_expense(b: dict) -> tuple:
        import base64
        import binascii
        rid = b.get("resident")
        if _active(rid) is None:
            raise _Refusal(403, NOT_ACTIVE)
        by = {"who": rid, **_attest(b, rid)}
        try:
            request_id = pf.canonical_uuid(b.get("request_id"), "request_id")
        except ValueError:
            raise _Refusal(422, "request_id is a uuid the portal chooses once per claim (retries resend it)")
        receipt = b.get("receipt")
        if not isinstance(receipt, dict) or not isinstance(receipt.get("data"), str):
            raise _Refusal(422, "receipt is {content_type, data: the file's bytes as base64}")
        try:
            data = base64.b64decode(receipt["data"], validate=True)
        except (binascii.Error, ValueError):
            raise _Refusal(422, "receipt.data is the file's bytes as base64")
        try:
            cid, _ext = chg.check_receipt(data, receipt.get("content_type"))
        except ValueError as e:
            raise _Refusal(422, str(e)[:300])
        book = charges_book().book
        agreement = book.active_agreement(rid)
        if agreement is None:
            raise _Refusal(422, "you have no active agreement")
        try:
            rec = chg.expense_charge(agreement, request_id=request_id, amount=b.get("amount"),
                                     description=b.get("description"), cid=cid,
                                     content_type=receipt["content_type"], size=len(data), by=by, now=_iso(clock()))
        except ValueError as e:
            raise _Refusal(422, str(e)[:300])

        def same(have: dict) -> dict:
            if (have["ref"], have["amount"], have["description"]) != (rec["ref"], rec["amount"], rec["description"]):
                raise _Refusal(409, "that request_id was used for another claim")
            return have
        have = book.find_charge(rid, rec["charge_id"])
        if have is not None:                                  # a retried claim that landed: the same charge, once
            return same(have), False
        if book.receipt_claimed(rid, cid) is not None:
            raise _Refusal(409, "that receipt already backs one of your expense claims")

        def fn(bk, _now):
            now_agreement = bk.active_agreement(rid)
            if now_agreement is None or chg.agreement_ref(now_agreement) != rec["agreement"]:
                raise _Refusal(409, "your agreement changed meanwhile — try again")
            got = bk.find_charge(rid, rec["charge_id"])
            if got is not None:
                raise _Filed(same(got))
            limit = now_agreement["expenses"].get("monthly_limit")
            if limit is not None:
                from decimal import Decimal
                spent = bk.expenses_in(rid, rec["date"][:7], rec["currency"])
                if spent + Decimal(rec["amount"]) > Decimal(limit):
                    raise _Refusal(422, f"over the monthly expense limit: {spent} of {limit} {rec['currency']} "
                                        f"claimed this month")
            try:
                got, _ = bk.file_charge(rec, receipt=data)     # refuses a receipt claimed meanwhile, under the lock
            except ValueError as e:
                raise _Refusal(409, str(e)[:300])
            return got
        return _charge_write(fn, f"concierge: expense claim by {rid}")

    @app.post("/residents/charges/expense")
    async def residents_charge_expense(request: Request):
        _bearer(request, residents_token, "residents bearer")
        size = request.headers.get("content-length")
        if size is not None and size.isdigit() and int(size) > EXPENSE_BODY_MAX:
            raise _Refusal(413, "the receipt is at most 10 MB")
        raw = await request.body()
        if len(raw) > EXPENSE_BODY_MAX:
            raise _Refusal(413, "the receipt is at most 10 MB")
        try:
            body = json.loads(raw)
        except ValueError:
            raise _Refusal(400, "the body is JSON")
        if not isinstance(body, dict):
            raise _Refusal(400, "the body is a JSON object")
        rec, filed = await run_in_threadpool(_charge_expense, body)
        return JSONResponse({"charge": chg.view(rec), "replay": not filed}, status_code=201 if filed else 200,
                            headers=_NO_STORE)

    def _charge_void(b: dict, by: dict) -> tuple:
        try:
            of = comp.check_resident(b.get("of"))
            charge_id = pf.canonical_uuid(b.get("charge_id"), "charge_id")
            reason = comp.no_bank_details(pf.chars(b.get("reason"), chg.REASON_CHARS, "reason"), "reason")
        except ValueError as e:
            raise _Refusal(422, str(e)[:300])
        if by["who"] == of:
            raise _Refusal(403, "a charge is voided by someone other than the person it pays")
        book = charges_book().book
        have = book.find_charge(of, charge_id)
        if have is None:
            raise _Refusal(404, "no such charge")
        if have["status"] == "void":
            if have["void"]["by"] == by["who"] and have["void"]["reason"] == reason:
                return have, False                            # a replay of the void that landed
            raise _Refusal(409, "the charge is already void")
        if have["status"] != "open":
            raise _Refusal(409, f"an {have['status']} charge is voided with its invoice (R9), not here")
        void = {"by": by["who"], "reason": reason, **{k: by[k] for k in ("email", "session") if k in by}}

        def fn(bk, now):
            return bk.move_charge(chg.path_of(have), "void", at=now, void=void)
        try:
            return _charge_write(fn, f"concierge: charge {charge_id} void")
        except LookupError:
            raise _Refusal(409, "the charge moved meanwhile — read it again")
        except ValueError as e:
            raise _Refusal(422, str(e)[:300])

    @app.post("/residents/charges/void")
    async def residents_charge_void(request: Request):
        body = await _json_object(request)
        by = _authority(body, request, ("accounts", "admin"))
        rec, filed = await run_in_threadpool(_charge_void, body, by)
        return JSONResponse({"charge": chg.view(rec), "replay": not filed}, status_code=201 if filed else 200,
                            headers=_NO_STORE)

    def _charges_read(custodian: bool, acting: str, of: str, status: str, month: str) -> dict:
        if status and status not in chg.STATUSES:
            raise _Refusal(422, f"status is one of {list(chg.STATUSES)}")
        if month:
            try:
                chg.check_month(month)
            except ValueError as e:
                raise _Refusal(422, str(e))
        if not isinstance(of, str) or not rs.RESIDENT_ID_RE.fullmatch(of):
            raise _Refusal(404, NO_CHARGES)
        book = charges_book().book
        if not custodian:
            # the acting resident, re-checked NOW: self, accounts or admin — anything else is the SAME 404 as none
            rights = _active(acting)
            if rights is None or (acting != of and not ({"accounts", "admin"} & set(rights))):
                raise _Refusal(404, NO_CHARGES)
        got = book.charges_of(of, status=status or None, month=month or None)
        if not got and not custodian:
            raise _Refusal(404, NO_CHARGES)
        return {"resident": of, "charges": [chg.view(c) for c in got], "totals": chg.totals(got)}

    @app.get("/residents/charges")
    async def residents_charges_read(request: Request):
        got = request.headers.get("authorization", "").encode("utf-8")
        custodian = bool(residents_settings_token) and hmac.compare_digest(
            got, f"Bearer {residents_settings_token}".encode("utf-8"))
        if not custodian:
            _bearer(request, residents_token, "residents bearer")
        q = request.query_params
        out = await run_in_threadpool(_charges_read, custodian, q.get("resident") or "", q.get("of") or "",
                                      q.get("status") or "", q.get("month") or "")
        return JSONResponse(out, headers=_NO_STORE)

    # ---- the status ledger: leases, states, QC, runs (W3b) ---------------------------------------------

    @app.post("/status/claim")
    async def status_claim(request: Request):
        b = await _body(request)
        return JSONResponse(await run_in_threadpool(_ledger, ledger.claim, b.get("thread_id"), b.get("run_id")),
                            status_code=201, headers=_NO_STORE)

    @app.post("/status/threads/{thread_id}")
    async def status_move(thread_id: str, request: Request):
        b = await _body(request)
        return JSONResponse(await run_in_threadpool(_ledger, ledger.move, thread_id, b.get("run_id"), b.get("state"),
                                                    evidence=b.get("evidence")), headers=_NO_STORE)

    @app.post("/status/threads/{thread_id}/qc")
    async def status_qc(thread_id: str, request: Request):
        b = await _body(request)
        return JSONResponse(await run_in_threadpool(_ledger, ledger.qc, thread_id, b.get("run_id"), b.get("verdict"),
                                                    checks=b.get("checks"), failed=b.get("failed")), headers=_NO_STORE)

    @app.post("/status/threads/{thread_id}/release")
    async def status_release(thread_id: str, request: Request):
        b = await _body(request)
        await run_in_threadpool(_ledger, ledger.release, thread_id, b.get("run_id"))
        return JSONResponse({"released": thread_id}, headers=_NO_STORE)

    @app.get("/status/threads/{thread_id}")
    def status_thread(thread_id: str, request: Request):
        authed(request)
        got = _ledger(ledger.thread, thread_id)
        if got is None:
            raise _Refusal(404, "no such thread in the ledger")
        return JSONResponse(got, headers=_NO_STORE)

    @app.post("/status/runs/{run_id}")
    async def status_run(run_id: str, request: Request):
        b = await _body(request)
        return JSONResponse(await run_in_threadpool(_ledger, ledger.run, run_id, b.get("counts") or {},
                                                    finished=bool(b.get("finished"))), headers=_NO_STORE)

    @app.get("/status/runs/{run_id}")
    def status_run_record(run_id: str, request: Request):
        authed(request)
        got = _ledger(ledger.run_record, run_id)
        if got is None:
            raise _Refusal(404, "no such run")
        return JSONResponse(got, headers=_NO_STORE)

    return app
