"""The index HTTP API (I-HTTP): the control-plane surface the media server calls over its own port.

- `POST /authorize {book_uuid, path, principal}` → `{kuri, capability, redirect_url?}` (200) or 403 —
  the gated read: the media server calls this, then validates the capability offline and serves the
  bytes for `kuri`. `redirect_url` is present only for a PRIVATE cloud backend (a per-object signed URL
  the index minted); the client relays it to the media server (`x-mnem-redirect`), which 302s to it when
  it holds no local copy — the private-bucket last mile. It is `null`/absent when the gateway serves.
- `POST /authorize-write-batch` → N signed PUT URLs from ONE gate verification (the write twin of
  `/authorize-batch`; actant-gated, the signed token binds the exact set).
- `POST /authorize-prefix` → ONE capability for a WHOLE BOOK, on the same reader gate — so a
  transfer's negotiation count stops scaling with its object count. Read only, no list; the
  signed token binds `reqauth.book_scope(book)` so a per-object token cannot be replayed here.
- `POST /presence-batch` → which of N kuris the authoritative store already holds — the push NEGOTIATION,
  so a pusher stops GETting every object just to learn it need not send it.
- `GET /books/{book}/root_kuri` → the book's whole-book version (404 if unknown).
- `POST /books/versions {books: [uuid, …]}` → the same whole-book version for MANY books in one question,
  each with its own routing answer: what a page listing every book asks, instead of once per book.
- `GET /books/{book}/list?folder=` → a folder's direct children (navigation).
- `GET /books/{book}/recent?prefix=&ytype=&before=&since=&cursor=&limit=` → IX2: one page of the book's LEAF
  rows under a prefix, newest `changed_at` first (`path` ascending within a second), `{rows, cursor}`.
- `GET /books/{book}/folders?parent=` → the CURATED sub-folders of a folder (shard buckets excluded) —
  the Resources sub-filter. Both gated exactly like `/list`.
- `GET /books/{book}/head` → the book's HEAD-commit summary `{commit_kuri, seq, size_bytes,
  size_delta_bytes, root_kuri}` (404 if unknown) — an O(1) counts/size read for self-discovery,
  mounted only when `head_provider=` is wired (B2).
- `GET /principal-book?address=` → `{address, principal_channel, principal_book}` (404 if the address
  has no principal channel) — the node-less address→principal-book lookup a cold operator needs to
  reach their whoami without a chain RPC of their own; mounted only when `principal_resolver=` is
  wired (B2). Chain-public, unauthenticated (same posture as the path→kuri `/list` surface).
- `GET /public/feed?limit=&cursor=&book=` → the PUBLIC TIMELINE: a bounded, keyset-paged page of public
  posts ACROSS every book, newest first by each record's own `posted_at`. The one cross-book read here;
  every route above is book-scoped because the path projection is. Unauthenticated because a row exists
  only where the ANCHORED record proved itself public to a keyless read (`content.public_feed`), so the
  page discloses nothing the anchored tree does not already publish in the clear.

Every book-scoped route is fronted by the ROUTING GUARD (opt-in, `routing_guard=`): a book whose
channel's published `channel_config` names a DIFFERENT index answers `421 Misdirected Request` +
`{error, book_uuid, channel_id, index_endpoint, media_endpoint}` — chain-public routing facts only,
raised BEFORE the ACL gate so a served channel's denial surface stays byte-identical (uniform 403,
no leak of why). See `routing.py` for the fail-open contract.

`create_app(authorizer, resolver)` injects the deps so the app is testable; a runtime entrypoint wires
the real `AuthorizingResolver` (over a Datastore/sqlite `Repository`, a `CapabilityMinter`, and the
mnembook client) against the live chain. This is `:` a SEPARATE port from the media server's `:8066`.
"""
from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor, wait
from typing import Annotated, Any, Optional

from fastapi import BackgroundTasks, FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, StringConstraints

from .authz import MAX_BATCH_KURIS
from .repository import (DEFAULT_CHILDREN_LIMIT, DEFAULT_FEED_LIMIT, DEFAULT_RECENT_LIMIT, FEED_FIELDS,
                         MAX_CHILDREN_LIMIT, MAX_RECENT_LIMIT, BadRecentQuery,
                         canonical_instant, prefix_levels)
from .routing import MisdirectedBook


#: The most paths one `/resolve` answers. Every lookup is one keyed read, but a shared short-timeout index
#: (App Engine) must not take an unbounded request any more than `/list` takes an unbounded page.
MAX_RESOLVE_PATHS = 256
#: The longest path one `/resolve` looks up, in CHARACTERS. A path is a Datastore key name (whose limit is
#: in bytes, a few KiB — 1024 characters of UTF-8 fits under it) and it is compared as an indexed `path`
#: property elsewhere (1500 bytes). This is a lookup of paths a book could hold, and no writer here files
#: a path anywhere near this long; the bound is for the parse, not a claim about Datastore's exact limit.
MAX_RESOLVE_PATH_CHARS = 1024


class ResolveRequest(BaseModel):
    # BOUNDED AT THE MODEL, as `AuthorizeBatchRequest` is and for its reason: the body is parsed before the
    # gate runs, so an unbounded list is a parse any caller with no credentials can make the index do. The
    # bound counts RAW items — 200,000 copies of one path is 200,000 items to parse however few survive
    # dedupe. An oversized body is a 422 before any handler code, gate included.
    paths: list[Annotated[str, StringConstraints(max_length=MAX_RESOLVE_PATH_CHARS)]] = Field(
        default_factory=list, max_length=MAX_RESOLVE_PATHS)


#: The most books one `/books/versions` answers, and the longest book uuid it looks up. Bounded at the model for
#: the reason `ResolveRequest` is.
MAX_VERSION_BOOKS = 1000
MAX_BOOK_UUID_CHARS = 64
#: How long one `/books/versions` spends finding out which books this index serves: a book not reached in time is
#: `unread`, never guessed at. ONE routing read at a time, and one request reading at a time, for the WHOLE app: the
#: reads share the chain client's one websocket, which hands one thread's answer to another when several use it, and a
#: request that waits holds a handler thread the authorize routes need. Verdicts already known cost neither.
VERSIONS_ROUTING_SECONDS = 8.0


class VersionsRequest(BaseModel):
    books: list[Annotated[str, StringConstraints(min_length=1, max_length=MAX_BOOK_UUID_CHARS)]] = Field(
        max_length=MAX_VERSION_BOOKS, min_length=1)


class AuthorizeRequest(BaseModel):
    book_uuid: str
    path: str
    principal: str


class AuthorizeResponse(BaseModel):
    kuri: str
    capability: str
    expires_at: Optional[int] = None   # unix seconds; a caching client honours THIS, never a guessed TTL
    # Private-cloud last mile: a per-object pre-signed GET URL the INDEX mints (it holds the bucket creds —
    # signing belongs with the brain, not the thin gateway). The client relays it to the media server
    # (`x-mnem-redirect`), which 302s to it on a local miss. `None` when the gateway serves the bytes itself
    # (local / LAN / public mirror).
    redirect_url: Optional[str] = None


class WriteAuthorizeResponse(BaseModel):
    """The durable-write mint: the kuri + a per-object pre-signed PUT URL into the private content bucket
    (the write mirror of `AuthorizeResponse.redirect_url`). The actant PUTs the sealed bytes there."""
    kuri: str
    put_url: str
    # Unix seconds at which the signed PUT URL stops being valid. A client that CACHES a pre-authorized URL
    # (the batch write path does) must honour this rather than assume a TTL — the read batch learned that
    # lesson by guessing an hour for a 300s capability. Optional: the per-object route states no expiry.
    expires_at: Optional[int] = None


class TokenModel(BaseModel):           # content.reqauth.RequestToken over the wire
    book: str
    kuri: str
    ts: int
    nonce: str
    signature: str


class DelegationModel(BaseModel):      # content.reqauth.Delegation over the wire
    address: str
    device_pub: str
    expiry: int
    signature: str


class AuthorizePrefixRequest(BaseModel):
    """R3 PREFIX: one signed token + delegation asking for a BOOK-SCOPED read capability.

    Carries NO kuris — that is the point. `token.kuri` carries `content.reqauth.book_scope(token.book)`,
    which is what binds the request KIND and the book; without it a token signed to read one object would
    come back from this route as a grant over the whole book."""
    token: TokenModel
    delegation: DelegationModel


class AuthorizeBatchRequest(BaseModel):
    """R3 BATCH: one signed token + delegation covering a SET of kuris. `token.kuri` carries
    `content.reqauth.batch_scope(kuris)`, so the single signature binds the whole set — the server
    recomputes it from `kuris` and refuses a mismatch."""
    token: TokenModel
    delegation: DelegationModel
    # BOUNDED AT THE MODEL, so an oversized body is a 422 before any handler code runs. The authorizer
    # enforces the same ceiling, but only after FastAPI has parsed the body — and this endpoint is reachable
    # UNAUTHENTICATED (the token is verified inside). Unbounded, a caller with no credentials at all could
    # post a million kuris: a ~19MB parse on a single-process index, and a metrics loop that recorded a deny
    # per element into the per-channel counters a custodian reads as load evidence.
    kuris: list[str] = Field(max_length=MAX_BATCH_KURIS, min_length=1)


class AuthorizeBatchResponse(BaseModel):
    grants: list[AuthorizeResponse]


class WriteAuthorizeBatchResponse(BaseModel):
    """The BATCH durable-write mint: one signed PUT URL per requested kuri, from ONE gate verification."""
    grants: list[WriteAuthorizeResponse]


class PresenceResponse(BaseModel):
    """The negotiation answer: which of the requested kuris the authoritative store already holds. Absence
    from `present` means "send it" — the safe direction."""
    present: list[str]


class AuthorizeRequestRequest(BaseModel):
    """R3: a SIGNED request (no trusted `principal` field) — the device-signed token + the chain-key
    delegation that vouches for the device. The index verifies both + the on-chain listener set."""
    token: TokenModel
    delegation: DelegationModel


def create_app(authorizer: Any, resolver: Any, *, upload_spool: Any = None,
               upload_authorizer: Any = None, api_deposit_authorizer: Any = None,
               projection_writer: Any = None, projection_authorizer: Any = None,
               acl_status: Any = None, integrity_status: Any = None,
               routing_guard: Any = None, metrics: Any = None,
               metrics_report: Any = None, require_list_auth: bool = False,
               open_list_books: "frozenset[str]" = frozenset(),
               principal_resolver: Any = None, head_provider: Any = None,
               trusted_principal_lane: bool = False) -> FastAPI:
    """`metrics` (Stage 3): a `metrics.MetricsRecorder`. When wired, every book-scoped handler counts its
    verdict (`metrics.record(book, class, ok)`) — but NOTE the interaction with the 421 pre-gate: a
    request the routing guard rejects raises inside `_routed(...)` BEFORE the handler reaches its
    `record(...)` call, so a misdirected book is never counted in ok/deny (it is not this index's
    traffic — see metrics.py). `metrics_report` (optional) is a zero-arg callable returning the full
    `GET /metrics` payload (recorder snapshot + the durable `persisted`/`watcher` sections read from the
    repo); the runtime builds it where the repo is in scope. The `/metrics` route is NOT book-scoped, so
    it goes through neither the routing guard nor the ACL gate. All default `None` → today's behavior
    exactly (no metrics, no /metrics route)."""
    app = FastAPI(title="mnem index", version="0.1.0")

    # The wrong-index answer (routing.py): a book on a channel this index provably does NOT serve gets a
    # 421 naming who does — chain-public facts only, so nothing authz protects leaks. Raised before the
    # ACL gate in every book-scoped route below; `routing_guard=None` (the default) keeps today's
    # behavior exactly.
    @app.exception_handler(MisdirectedBook)
    def _misdirected(request, exc: MisdirectedBook) -> JSONResponse:
        return JSONResponse(status_code=421, content={
            "error": "misdirected", "book_uuid": exc.book_uuid, "channel_id": exc.channel_id,
            "index_endpoint": exc.index_endpoint, "media_endpoint": exc.media_endpoint})

    def _routed(book_uuid: str) -> None:
        """The routing pre-gate: no-op without a guard; raises `MisdirectedBook` (→ 421) when the book's
        channel is published to a different index. FIRST line of every book-scoped route."""
        if routing_guard is not None:
            routing_guard.check(book_uuid)

    if acl_status is not None:
        # the channel-ACL table's gauges (cursor/head lags, heartbeat age, fail-closed verdict) — the
        # surface an infra watch scrapes. Always 200; `ok: false` + `reason` IS the alert signal.
        @app.get("/acl/status")
        def acl_status_route() -> dict:
            return acl_status()
    if integrity_status is not None:
        # the path→kuri refresh's integrity alarms (an anchored tree referencing content ABSENT from the
        # store — data-loss risk, raised by the chain watcher, cleared by the next healthy refresh of the
        # book). Same contract as /acl/status: always 200; `ok: false` IS the alert the infra loop files on.
        @app.get("/integrity/status")
        def integrity_status_route() -> dict:
            return integrity_status()
    if metrics_report is not None:
        # Per-channel request metrics (Stage 3). NOT book-scoped: no `_routed` pre-gate, no ACL gate —
        # the payload is chain-public routing/load shape (channel ids + counts), the same posture as
        # /acl/status and /integrity/status. Always 200; the custodian's hotspot detector diffs two
        # scrapes. Book_uuid detail is gated one layer up (INDEX_METRICS_PUBLIC, design risk #4).
        @app.get("/metrics")
        def metrics_route() -> dict:
            return metrics_report()
    if upload_spool is not None:                 # the device-ingest surface (opt-in wiring)
        from .uploads import add_upload_routes
        add_upload_routes(app, upload_spool, upload_authorizer,
                          authorize_api_deposit=api_deposit_authorizer,
                          routing_check=_routed, metrics=metrics)
    if projection_writer is not None and projection_authorizer is not None:
        # the custodian write-through surface (W2): a remote ACTANT pushes a book's path→kuri projection so
        # the master index resolves it for remote readers. Mounted whenever the write verdict is available
        # (chain_verify wired) — independent of the ingest spool.
        from .projection import add_projection_route
        add_projection_route(app, projection_writer, projection_authorizer,
                             routing_check=_routed, metrics=metrics)

    @app.get("/health")
    def health() -> dict:
        from content.build_info import health_fields
        return {"ok": True, **health_fields("index")}

    @app.get("/version")
    def version() -> dict:
        """What build this index runs (auto-update plan S1): an updater asks this, never a record of the deploy."""
        from content.build_info import version_body
        return version_body("index")

    if trusted_principal_lane:
        # THE PATH-BASED READ THAT TRUSTS A SELF-CLAIMED `principal` — opt-in, and it must stay that way.
        #
        # No signature, no delegation, no shared secret: it takes `{book_uuid, path, principal}` and hands
        # back a capability plus a pre-signed GET URL into the private content bucket. `authorize_read`'s
        # own docstring has always said "only safe behind the host's own boundary" — but the route was
        # mounted UNCONDITIONALLY, and the index's permanent home is App Engine Standard with no ingress
        # restriction and no `login:` handler. Both inputs an attacker needs are PUBLIC CHAIN FACTS: a book
        # uuid derives from genesis + channel, and every actant/listener address is on-chain. So anyone on
        # the internet could mint a read for a private book and walk straight past the R3 signature gate
        # (`/authorize-request`, `/authorize-batch`) that exists precisely to replace this route.
        #
        # The content key still holds, so what leaks is ciphertext — plus the full path/existence oracle
        # `authorize_read` says it deliberately withholds from non-readers.
        #
        # A host serving its OWN closed boundary passes `trusted_principal_lane=True` deliberately.
        # `appengine_app()` does not, and must not.
        @app.post("/authorize", response_model=AuthorizeResponse)
        def authorize(req: AuthorizeRequest) -> AuthorizeResponse:
            _routed(req.book_uuid)                   # 421 raises here → uncounted (not this index's)
            grant = authorizer.authorize_read(req.book_uuid, req.path, req.principal)
            if metrics is not None:
                metrics.record(req.book_uuid, "read", grant is not None)
            if grant is None:
                raise HTTPException(status_code=403, detail="not authorized")  # no leak of why
            return AuthorizeResponse(kuri=grant.kuri, capability=grant.capability,
                                     redirect_url=grant.redirect_url)

    @app.post("/authorize-request", response_model=AuthorizeResponse)
    def authorize_request(req: AuthorizeRequestRequest) -> AuthorizeResponse:
        """R3 cross-operator mint: verify the signed request + delegation + the on-chain listener set, then
        mint a capability for the requested kuri. No host secret, no trusted principal — a granted listener
        on ANOTHER operator's machine gets a per-kuri capability self-service (and it's kuri-based, so it
        covers the media blob the path-based `/authorize` can't)."""
        _routed(req.token.book)
        from content.reqauth import Delegation, RequestToken  # lazy: content is a sibling service
        token = RequestToken(**req.token.model_dump())
        delegation = Delegation(**req.delegation.model_dump())
        grant = authorizer.authorize_request(token, delegation)
        if metrics is not None:
            metrics.record(req.token.book, "read", grant is not None)
        if grant is None:
            raise HTTPException(status_code=403, detail="not authorized")
        return AuthorizeResponse(kuri=grant.kuri, capability=grant.capability,
                                 redirect_url=grant.redirect_url)

    @app.post("/authorize-batch", response_model=AuthorizeBatchResponse)
    def authorize_batch(req: AuthorizeBatchRequest) -> AuthorizeBatchResponse:
        """R3 BATCH mint — `/authorize-request` for many kuris, verified ONCE.

        The signature, the delegation and the on-chain listener check are all per-BOOK; only the capability
        is per-kuri. Charging the whole gate per object cost ~90 App Engine round trips to open one book,
        which is what made a gateway-backed operator read take minutes rather than seconds. The security
        model is unchanged: same gate, same per-kuri capabilities, run once instead of N times, with the
        signed token bound to the exact set via `reqauth.batch_scope`.

        Metrics record ONE read per grant, not one per call, so the batch does not silently deflate the
        read counters the ACL surface is watched on."""
        _routed(req.token.book)
        from content.reqauth import Delegation, RequestToken  # lazy: content is a sibling service
        token = RequestToken(**req.token.model_dump())
        delegation = Delegation(**req.delegation.model_dump())
        grants = authorizer.authorize_batch(token, delegation, req.kuris)
        if metrics is not None:
            # One record per GRANT on success — a batch must not deflate the read counters the ACL surface
            # is watched on. On DENIAL exactly one, never one per element: the element count is
            # attacker-controlled and these counters are evidence a custodian acts on.
            for _ in (grants if grants is not None else [None]):
                metrics.record(req.token.book, "read", grants is not None)
        if grants is None:
            raise HTTPException(status_code=403, detail="not authorized")
        return AuthorizeBatchResponse(
            grants=[AuthorizeResponse(kuri=g.kuri, capability=g.capability,
                                      expires_at=g.expires_at, redirect_url=g.redirect_url)
                    for g in grants])

    @app.post("/authorize-prefix", response_model=AuthorizeResponse)
    def authorize_prefix(req: AuthorizePrefixRequest) -> AuthorizeResponse:
        """R3 PREFIX mint — ONE capability covering every kuri in the book, on the same gate.

        `/authorize-batch` reduced the negotiation from one round trip per OBJECT to one per chunk. That
        was not enough: on a large transfer the batch's grants EXPIRE before the reads reach them, and the
        reads then fall back to per-object mints — the original cost, restored silently. A book-scoped
        capability makes the negotiation count independent of the object count, and a renewal one call.

        Not a widening: the chain ACL is BOOK-granular, and `/authorize-batch` already hands this caller
        the same authority `MAX_BATCH` objects at a time. Read only, no list.

        Metrics record exactly ONE read, because that is what this is — one authorization decision. It
        would be wrong to inflate it by the book's object count (unknown here, and not requested)."""
        _routed(req.token.book)
        from content.reqauth import Delegation, RequestToken  # lazy: content is a sibling service
        token = RequestToken(**req.token.model_dump())
        delegation = Delegation(**req.delegation.model_dump())
        grant = authorizer.authorize_prefix(token, delegation)
        if metrics is not None:
            metrics.record(req.token.book, "read", grant is not None)
        if grant is None:
            raise HTTPException(status_code=403, detail="not authorized")
        return AuthorizeResponse(kuri=grant.kuri, capability=grant.capability,
                                 expires_at=grant.expires_at, redirect_url=grant.redirect_url)

    @app.post("/authorize-write", response_model=WriteAuthorizeResponse)
    def authorize_write(req: AuthorizeRequestRequest) -> WriteAuthorizeResponse:
        """R3 DURABLE-WRITE mint (the push mirror of `/authorize-request`): verify the signed request +
        delegation + the on-chain ACTANT set, then mint a signed PUT URL into the private content bucket, so
        a remote actant PUSHES sealed bytes straight into the authoritative store. Closes the gap where an
        HTTP push only reached the thin gateway's ephemeral disk. 403 if not an actant / R3 or the cloud
        bucket isn't wired (no leak of why)."""
        _routed(req.token.book)
        from content.reqauth import Delegation, RequestToken  # lazy: content is a sibling service
        token = RequestToken(**req.token.model_dump())
        delegation = Delegation(**req.delegation.model_dump())
        grant = authorizer.authorize_write_request(token, delegation)
        ok = grant is not None and bool(grant.redirect_url)
        if metrics is not None:
            metrics.record(req.token.book, "write", ok)
        if not ok:
            raise HTTPException(status_code=403, detail="not authorized")
        return WriteAuthorizeResponse(kuri=grant.kuri, put_url=grant.redirect_url)

    @app.post("/authorize-write-prefix", response_model=AuthorizeResponse)
    def authorize_write_prefix(req: AuthorizePrefixRequest) -> AuthorizeResponse:
        """R3 WRITE PREFIX — ONE book-scoped WRITE capability on the ACTANT gate (`token.kuri` carries
        `content.reqauth.book_write_scope(token.book)`). The media server's accept routes spend it; see
        `Authorizer.authorize_write_prefix`. Metrics record exactly one write decision."""
        _routed(req.token.book)
        from content.reqauth import Delegation, RequestToken  # lazy: content is a sibling service
        token = RequestToken(**req.token.model_dump())
        delegation = Delegation(**req.delegation.model_dump())
        grant = authorizer.authorize_write_prefix(token, delegation)
        if metrics is not None:
            metrics.record(req.token.book, "write", grant is not None)
        if grant is None:
            raise HTTPException(status_code=403, detail="not authorized")
        return AuthorizeResponse(kuri=grant.kuri, capability=grant.capability,
                                 expires_at=grant.expires_at, redirect_url=None)

    @app.post("/authorize-write-batch", response_model=WriteAuthorizeBatchResponse)
    def authorize_write_batch(req: AuthorizeBatchRequest) -> WriteAuthorizeBatchResponse:
        """R3 BATCH durable-write mint — `/authorize-write` for many kuris, verified ONCE.

        The write twin of `/authorize-batch`, and the same argument: the device signature, the chain-key
        delegation and the on-chain ACTANT check are all per-BOOK; only the signed PUT URL is per-kuri.
        The read path was given this and the write path was not, so a 321-file push paid 321 full gate
        verifications (~0.6s each, measured) on top of its 321 PUTs. Same gate, same per-kuri URLs, run once.

        Metrics are tagged `"write"`, not `"read"` — a push must show up as write load on the counters a
        custodian reads."""
        _routed(req.token.book)
        from content.reqauth import Delegation, RequestToken  # lazy: content is a sibling service
        token = RequestToken(**req.token.model_dump())
        delegation = Delegation(**req.delegation.model_dump())
        grants = authorizer.authorize_write_batch(token, delegation, req.kuris)
        if metrics is not None:
            # One record per GRANT on success — a batch must not deflate the write counters. On DENIAL
            # exactly one, never one per element: the element count is attacker-controlled and these
            # counters are evidence a custodian acts on. (The read batch's rule, held on the write side.)
            for _ in (grants if grants is not None else [None]):
                metrics.record(req.token.book, "write", grants is not None)
        if grants is None:
            raise HTTPException(status_code=403, detail="not authorized")
        return WriteAuthorizeBatchResponse(
            grants=[WriteAuthorizeResponse(kuri=g.kuri, put_url=g.redirect_url, expires_at=g.expires_at)
                    for g in grants])

    @app.post("/presence-batch", response_model=PresenceResponse)
    def presence_batch(req: AuthorizeBatchRequest) -> PresenceResponse:
        """THE NEGOTIATION: "which of these kuris do you already hold?", answered in ONE call.

        A gateway-backed operator has no HEAD route, so `exists()` probes by GETting the whole object — a
        push to a destination that already holds most of the closure downloads the entire book to learn it
        need not send it. That is the dominant cost of a push, and it is pure waste. This is the git
        `have`/`want` negotiation: one question, one answer, then transfer only the difference.

        Read-gated (ACTANT ∪ LISTENER) through the same one-per-book gate as every other batch; a pusher is
        an actant, so it passes. 403 when refused OR when no presence probe is wired — the client then falls
        back to per-object `has()`, which is what it did before. Metrics record ONE `read` per call, not one
        per kuri: this answers a question, it mints nothing, and inflating the per-channel read counters by
        the batch size would make a negotiation look like a book being served."""
        _routed(req.token.book)
        from content.reqauth import Delegation, RequestToken  # lazy: content is a sibling service
        token = RequestToken(**req.token.model_dump())
        delegation = Delegation(**req.delegation.model_dump())
        present = authorizer.presence_batch(token, delegation, req.kuris)
        if metrics is not None:
            metrics.record(req.token.book, "read", present is not None)
        if present is None:
            raise HTTPException(status_code=403, detail="not authorized")
        return PresenceResponse(present=list(present))

    @app.get("/books/{book_uuid}/root_kuri")
    def root_kuri(book_uuid: str) -> dict:
        _routed(book_uuid)
        rk = resolver.root_kuri(book_uuid)
        if metrics is not None:
            metrics.record(book_uuid, "list", rk is not None)   # 200 vs 404
        if rk is None:
            raise HTTPException(status_code=404, detail="unknown book")
        return {"book_uuid": book_uuid, "root_kuri": rk}

    if hasattr(resolver, "root_kuris"):
        versions_lock, versions_pool, versions_reading = threading.Lock(), [], threading.Lock()

        def _pool() -> ThreadPoolExecutor:
            with versions_lock:
                if not versions_pool:
                    versions_pool.append(ThreadPoolExecutor(1, "versions-routing"))
                return versions_pool[0]

        def _route_of(book_uuid: str) -> Optional[dict]:
            """None when this index serves the book, else the facts its own 421 carries."""
            try:
                routing_guard.check(book_uuid)
            except MisdirectedBook as exc:
                return {"channel_id": exc.channel_id, "index_endpoint": exc.index_endpoint,
                        "media_endpoint": exc.media_endpoint}
            return None

        def _routes(books: list) -> tuple:
            """`(misdirected, unread)` of `books`."""
            misdirected: dict = {}
            ask = []
            for b in books:
                hit, facts = routing_guard.cached(b)
                if not hit:
                    ask.append(b)
                elif facts is not None:
                    misdirected[b] = dict(zip(("channel_id", "index_endpoint", "media_endpoint"), facts))
            if not ask:
                return misdirected, []
            if not versions_reading.acquire(blocking=False):
                return misdirected, ask         # another request is reading: these are asked again, not queued here
            try:
                jobs = {_pool().submit(_route_of, b): b for b in ask}
                done, late = wait(jobs, timeout=VERSIONS_ROUTING_SECONDS)
                for job in late:
                    job.cancel()
            finally:
                versions_reading.release()
            misdirected.update({jobs[job]: job.result() for job in done if job.result() is not None})
            return misdirected, [b for job, b in jobs.items() if job in late]

        def _count_versions(found: list, unknown: list) -> None:
            for b in found:
                metrics.record(b, "list", True)
            for b in unknown[:1]:       # one, never one per element: the caller chooses how many there are
                metrics.record(b, "list", False)

        @app.post("/books/versions")
        def book_versions(req: VersionsRequest, after: BackgroundTasks) -> dict:
            """`/books/{book}/root_kuri` for MANY books: `{versions: {book: root_kuri}, unknown: [book, …],
            misdirected: {book: {channel_id, index_endpoint, media_endpoint}}, unread: [book, …]}`.

            Every book asked for is in exactly one of the four, and each says only what `/root_kuri` answers for
            that book alone: its version (200), that this index knows none (404), or who serves it (421). No
            commit, size or time: `/head` withholds those when it cannot read the commit, and checking that is a
            blob read per book. Each book's routing check runs before anything is read of it. `unread` is a book
            whose check did not finish in time, or was not begun because another request was reading: ask again in a
            while, and never take it for an empty one."""
            asked = list(dict.fromkeys(req.books))
            misdirected, unread = _routes(asked) if routing_guard is not None else ({}, [])
            late_books = set(unread)
            here = [b for b in asked if b not in misdirected and b not in late_books]
            versions = resolver.root_kuris(here)
            unknown = [b for b in here if b not in versions]
            if metrics is not None:     # after the answer: a first count of a book may read its channel
                after.add_task(_count_versions, list(versions), unknown)
            return {"versions": versions, "unknown": unknown, "misdirected": misdirected, "unread": unread}

    if principal_resolver is not None:
        @app.get("/principal-book")
        def principal_book(address: str) -> dict:
            """Node-less address→principal-book resolution (B2): the index-side twin of
            `principal_channel_of` + `book_uuid(genesis, channel)` `ops/collect-keys.py` did over its
            own RPC. NOT book-scoped (there is no book to route yet — this is what FINDS it), so no
            `_routed` pre-gate. Chain-public + unauthenticated (the on-chain map is a keyed read; the
            derived UUID is deterministic), matching the path→kuri `/list` surface's posture."""
            res = principal_resolver(address)
            if res is None:
                raise HTTPException(status_code=404, detail="no principal channel for address")
            return {"address": address, "principal_channel": res["principal_channel"],
                    "principal_book": res["principal_book"]}

    if head_provider is not None:
        @app.get("/books/{book_uuid}/head")
        def book_head(book_uuid: str) -> dict:
            """The book's HEAD-commit summary (B2): `{commit_kuri, seq, size_bytes, size_delta_bytes,
            root_kuri}`, an O(1) counts/size read (one head-record read + one commit-blob read, never a
            tree walk). Book-scoped, so the 421 routing pre-gate runs first; counted as a `list`-class
            read (200 vs 404), the same bucket as `/root_kuri`."""
            _routed(book_uuid)
            summary = head_provider(book_uuid)
            if metrics is not None:
                metrics.record(book_uuid, "list", summary is not None)   # 200 vs 404
            if summary is None:
                raise HTTPException(status_code=404, detail="unknown book")
            return {"book_uuid": book_uuid, **summary}

    def _read_gate(book_uuid: str, x_mnem_token: Optional[str], x_mnem_delegation: Optional[str], *,
                   metric: str) -> None:
        """THE READ-ACL GATE for every path-projection read — `/list` and `/resolve` — in ONE place.

        Extracted from `/list` verbatim rather than copied, for the reason `/list`'s own docstring gives
        for riding one route: a second gate is a second thing to keep in step. The routing pre-gate
        (`_routed`), then ACCEPT-BOTH: a request carrying the signed `X-Mnem-Token` + `X-Mnem-Delegation`
        pair is verified and listener-checked; one without them is served as legacy and counted
        (`<metric>_unsigned`) unless `require_list_auth` refuses it. `open_list_books` are the exceptions to
        that: books an operator named as still listed unsigned, because a caller of theirs cannot sign yet.
        A signed request for such a book is judged like any other. Every refusal is the same 403 with no
        reason, so the gate cannot be used to learn why."""
        _routed(book_uuid)
        signed = x_mnem_token is not None and x_mnem_delegation is not None
        if signed:
            import json

            from content.reqauth import Delegation, RequestToken  # lazy: content is a sibling service
            try:
                token = RequestToken(**json.loads(x_mnem_token))
                delegation = Delegation(**json.loads(x_mnem_delegation))
                if not (type(token.ts) is int and type(delegation.expiry) is int
                        and all(isinstance(v, str) for v in (token.book, token.kuri, token.nonce, token.signature,
                                                             delegation.address, delegation.device_pub,
                                                             delegation.signature))):
                    raise ValueError("a field of the wrong type")
                for v in (token.book, token.kuri, token.nonce, token.signature, delegation.address,
                          delegation.device_pub, delegation.signature):
                    v.encode("utf-8")           # a lone surrogate is signed by nobody, and would fail later as a 500
            except Exception:  # noqa: BLE001 — malformed auth header is a denial, not a 500
                if metrics is not None:
                    metrics.record(book_uuid, metric, False)
                raise HTTPException(status_code=403, detail="not authorized") from None
            if token.book != book_uuid or not authorizer.authorize_list(token, delegation):
                if metrics is not None:
                    metrics.record(book_uuid, metric, False)
                raise HTTPException(status_code=403, detail="not authorized")  # no leak of why
            if metrics is not None:
                metrics.record(book_uuid, metric, True)
        else:
            if require_list_auth and book_uuid not in open_list_books:
                if metrics is not None:         # its own class: an operator sees who the switch still cuts off
                    metrics.record(book_uuid, f"{metric}_unsigned", False)
                raise HTTPException(status_code=403, detail="not authorized")
            if metrics is not None:
                metrics.record(book_uuid, f"{metric}_unsigned", True)   # accept-both: watch this drain

    @app.get("/books/{book_uuid}/list")
    def list_folder(book_uuid: str, folder: str = "/",
                    x_mnem_token: Optional[str] = Header(default=None),
                    x_mnem_delegation: Optional[str] = Header(default=None),
                    limit: int = DEFAULT_CHILDREN_LIMIT, cursor: Optional[str] = None,
                    ytype: Optional[str] = None, order: Optional[str] = None) -> dict:
        """A BOUNDED page of a folder's direct children, gated on the book's READ ACL (B1).
        ACCEPT-BOTH transition: a request carrying the signed `X-Mnem-Token` + `X-Mnem-Delegation`
        header pair (same shape as `/authorize-request`) is verified + listener-checked; a request
        WITHOUT them is served as legacy AND counted (`list_unsigned`) so unsigned traffic can be
        watched to zero — UNLESS `require_list_auth` is set, in which case unsigned is refused.
        O(page), NEVER O(book): `limit` (capped at `MAX_CHILDREN_LIMIT`) + `cursor` (the keyset token
        from a prior page's `next_cursor`) paginate; `next_cursor` is None at exhaustion.

        `ytype=` switches the page from "this folder's children" to "this BOOK's entries of that yType",
        spanning every folder — the timeline read (a book's posts live sharded under
        `/<YYYY>/W<week>/<day>/…`, so they are not any one folder's children). `folder` is then ignored.
        Such a page is NEWEST FIRST unless `order=asc` says otherwise — newest-first being path order
        reversed and nothing else; `order=desc` just says the default out loud. It rides
        THIS route rather than a new one because `/list` already carries the 421 routing pre-gate and the
        read-ACL gate; a second route would be a second gate to keep in step.
        Design: docs/plans/b1-list-gating.md."""
        _read_gate(book_uuid, x_mnem_token, x_mnem_delegation, metric="list")
        # Parameter validation sits AFTER the gate: an unauthorized caller learns "not authorized" and
        # nothing about which query shapes this index supports.
        if order is not None and order not in ("asc", "desc"):
            raise HTTPException(status_code=400, detail="order must be 'asc' or 'desc'")
        if order == "desc" and ytype is None:
            # A descending FOLDER page would need its own keyset direction through `children` (and, on
            # Datastore, its own composite index). Nobody asked for it; refuse rather than silently
            # serving ascending under a parameter that says otherwise.
            raise HTTPException(status_code=400, detail="order=desc requires a ytype filter")
        limit = min(max(1, limit), MAX_CHILDREN_LIMIT)
        if ytype is not None:
            entries, next_cursor = resolver.by_ytype(book_uuid, ytype, limit=limit, after=cursor,
                                                     descending=(order != "asc"))
        else:
            entries, next_cursor = resolver.children(book_uuid, folder, limit=limit, after=cursor)
        return {
            "book_uuid": book_uuid,
            "folder": folder,
            "ytype": ytype,
            "next_cursor": next_cursor,
            "entries": [{"path": e.path, "kuri": e.kuri, "is_folder": e.is_folder, "ytype": e.ytype,
                         "size": e.size} for e in entries],
        }

    if hasattr(resolver, "recent"):
        @app.get("/books/{book_uuid}/recent")
        def recent(book_uuid: str, prefix: Optional[str] = None, ytype: Optional[str] = None,
                   before: Optional[str] = None, since: Optional[str] = None,
                   cursor: Optional[str] = None,
                   limit: int = DEFAULT_RECENT_LIMIT,
                   x_mnem_token: Optional[str] = Header(default=None),
                   x_mnem_delegation: Optional[str] = Header(default=None)) -> dict:
            """IX2 — ONE page of the book's LEAF rows under `prefix`, NEWEST CHANGED FIRST: `{book_uuid,
            prefix, ytype, before, rows, cursor}`, each row `{path, kuri, ytype, ytypes, size, level1,
            level2, level3, created_commit, created_at, changed_commit, changed_at}`.

            - `prefix` (REQUIRED): one to three leading segments — `/archive/` (All), `/archive/journal/`,
              `/archive/journal/<actant>/`. Equality on the index levels, so a prefix the book lacks is an
              empty page, never an error. None or a deeper one is a 400.
            - `ytype`: rows whose `ytypes` contains it — the type or any descendant of it.
            - `before`: rows with `changed_at <= before`, INCLUSIVE. Exactly the stamps' own spelling,
              `YYYY-MM-DDTHH:MM:SSZ` (UTC, seconds); anything else is a 400, so the lexical compare the
              backends make is a time compare and nothing else (`canonical_instant`).
            - `since`: rows with `changed_at >= since`, INCLUSIVE — the matching LOWER bound, validated
              identically. `since` and `before` are both on `changed_at`, so the pair is a single-property
              RANGE (`since <= changed_at <= before`): no OR, no multi-property inequality, native cursors
              and the composite indexes UNCHANGED. Empty/absent means no lower bound (today's behaviour).
            - `cursor`: the previous page's `cursor`, opaque and BACKEND-OWNED (IX2b) — the route passes
              it through untouched to the backend that minted it and echoes back the backend's next token;
              a cursor from a different backend, or an unreadable one, is a 400. `null` at exhaustion.
            - `limit`: 1..`MAX_RECENT_LIMIT`.

            Ordered `(changed_at DESC, path ASC)` — the path breaks the seconds-precision tie, so a page
            boundary inside one commit neither repeats nor skips a row. ONE query per page. A row the
            index holds no `changed_at` for is not listed (IX1b: unknown until the backfill).

            Gated by `_read_gate`, the one gate `/list` and `/resolve` use; parameters are validated
            after it, so an unauthorized caller learns nothing about which shapes this index serves."""
            _read_gate(book_uuid, x_mnem_token, x_mnem_delegation, metric="recent")
            try:
                levels = prefix_levels(prefix)
            except BadRecentQuery as e:
                raise HTTPException(status_code=400, detail=str(e)) from None
            at_most = None
            if before:
                at_most = canonical_instant(before)
                if at_most is None:
                    raise HTTPException(status_code=400,
                                        detail="before must be a UTC instant YYYY-MM-DDTHH:MM:SSZ")
            at_least = None
            if since:
                at_least = canonical_instant(since)
                if at_least is None:
                    raise HTTPException(status_code=400,
                                        detail="since must be a UTC instant YYYY-MM-DDTHH:MM:SSZ")
            # IX2b: the cursor is the backend's OWN opaque token — pass it through unopened, and let the
            # backend that minted it decode/reject it (a foreign or stale cursor is a `BadRecentQuery`).
            try:
                rows, next_cursor = resolver.recent(book_uuid, levels=levels, ytype=ytype or None,
                                                    before=at_most, since=at_least, cursor=cursor or None,
                                                    limit=min(max(1, limit), MAX_RECENT_LIMIT))
            except BadRecentQuery as e:
                raise HTTPException(status_code=400, detail=str(e)) from None
            return {"book_uuid": book_uuid, "prefix": "/" + "/".join(levels.values()) + "/",
                    "ytype": ytype or None, "before": at_most, "since": at_least, "rows": rows,
                    "cursor": next_cursor}

    if hasattr(resolver, "leaf_row"):
        @app.get("/books/{book_uuid}/row")
        def leaf_row(book_uuid: str, path: str,
                     x_mnem_token: Optional[str] = Header(default=None),
                     x_mnem_delegation: Optional[str] = Header(default=None)) -> dict:
            """ONE leaf's row by path — `{book_uuid, row}` with the `/recent` row shape — for the
            timeline's `?at=` (open the page at a record). One keyed read. 404 when the book holds no
            LEAF at that path (absent, or a folder: `/recent` never lists folders, so neither does this).
            A leaf whose stamps are unknown is returned with them null. Gated exactly as `/list`."""
            _read_gate(book_uuid, x_mnem_token, x_mnem_delegation, metric="recent")
            row = resolver.leaf_row(book_uuid, path)
            if row is None:
                raise HTTPException(status_code=404, detail="no leaf row at that path")
            return {"book_uuid": book_uuid, "row": row}

    if hasattr(resolver, "folders"):
        @app.get("/books/{book_uuid}/folders")
        def folders(book_uuid: str, parent: str = "/",
                    x_mnem_token: Optional[str] = Header(default=None),
                    x_mnem_delegation: Optional[str] = Header(default=None)) -> dict:
            """The CURATED sub-folders of `parent` — `{book_uuid, parent, folders: [name, …], truncated}`,
            sorted — for the timeline's Resources sub-filter (`parent=/archive/resources/`). One bounded
            `children` query (the one `/list` makes), minus every shard bucket (`ab/`, `2026-09/`, `27/`:
            `content.shard_audit.is_shard_bucket`) and dot-folder. An unknown parent is an empty list.
            Gated and counted exactly as `/list`."""
            _read_gate(book_uuid, x_mnem_token, x_mnem_delegation, metric="list")
            names, truncated = resolver.folders(book_uuid, parent)
            return {"book_uuid": book_uuid, "parent": parent, "folders": names, "truncated": truncated}

    @app.post("/books/{book_uuid}/resolve")
    def resolve_paths(book_uuid: str, body: ResolveRequest,
                      x_mnem_token: Optional[str] = Header(default=None),
                      x_mnem_delegation: Optional[str] = Header(default=None)) -> dict:
        """The kuri at each of `paths`, in ONE call, and the root the projection holds — gated exactly
        as `/list` is (`_read_gate`).

        **A READER WALKED THE WHOLE BOOK TO ANSWER THIS.** A client app's reader resolved a record's path by
        loading the tree (`TreeBook.load`), and reloaded it whenever the root moved — so after every
        commit, the next page read on each instance re-walked the book through the gateway: measured on
        an app's book at tens of seconds and over a hundred HTTP calls, O(book), growing with every record filed. This
        projection already holds every path's kuri; each lookup here is one keyed read.

        **WHAT AN ANSWER MEANS.** Each kuri is the node at that path AS LISTED IN ITS PARENT FOLDER — a
        leaf's kuri for a record, a folder's kuri for a folder path (and the root's for `/`); a content
        address, so it names exactly those bytes. A path the projection does not hold maps to None.
        `root_kuri` is the root the projection has RECORDED, and every backend's writers keep the paths
        never BEHIND it — root-last, in Datastore because nothing is a transaction and in SQLite because
        the handler threads share the connection and see a transaction's uncommitted steps. Every path of
        that root is here. An answer can be AHEAD — a path of the next root, already written — so None
        means "absent at this root or a newer one", never "not projected yet". **A `root_kuri` of None
        makes nothing in the answer authoritative**: the book is unknown, or mid-rebuild (a cold
        re-projection holds it at no root while it writes), and None for a path then means only "not
        here yet".

        Bounded at the model (`ResolveRequest`): at most `MAX_RESOLVE_PATHS` raw items of at most
        `MAX_RESOLVE_PATH_CHARS` each, for the same reason `/list` pages — a short-timeout shared index."""
        _read_gate(book_uuid, x_mnem_token, x_mnem_delegation, metric="resolve")
        paths = list(dict.fromkeys(str(p) for p in (body.paths or []) if p))
        return {"book_uuid": book_uuid, "root_kuri": resolver.root_kuri(book_uuid),
                "kuris": {p: resolver.resolve(book_uuid, p) for p in paths}}

    if hasattr(resolver, "public_feed"):
        @app.get("/public/feed")
        def public_feed(limit: int = DEFAULT_FEED_LIMIT, cursor: Optional[str] = None,
                        book: Optional[str] = None) -> dict:
            """The PUBLIC TIMELINE — a bounded page of public posts across every book, newest first by
            each record's own `posted_at`. Same pagination contract as `/list`: `limit` (capped at
            `repository.MAX_FEED_LIMIT`) + `cursor` (the keyset token from a prior page's
            `next_cursor`), and
            `next_cursor` is null at exhaustion. `book=` narrows the page to one book's public posts.

            NOT BOOK-SCOPED, and therefore deliberately outside both the 421 routing pre-gate and the read
            ACL: there is no single book to route or to gate. That is safe for one reason and it is
            structural, not a policy choice — a row reached this projection only because the ANCHORED
            record proved itself public to a keyless read (`content.public_feed`), so every field served
            here is already published in the clear by the anchored tree. Nothing a request says can put a
            row in this page.

            The personalized/follow feed is a later surface over the same rows; it is not this route.

            ⚠️ NOT TENANT-SCOPED. This serves every book the index holds. On a single-tenant index that is
            the intended answer; on a SHARED one it silently serves the wrong timeline. See
            `Repository.public_feed` — the precondition is an event (a second tenant's book landing on
            this index), not a date."""
            # Only the LOWER bound is clamped here. The upper cap belongs to the repository, which every
            # caller goes through and where it is enforced for all three backends — re-imposing it at the
            # route would be a second copy of the ceiling to keep in step, and one no test could tell
            # apart from the first.
            entries, next_cursor = resolver.public_feed(limit=max(1, limit), after=cursor,
                                                        book_uuid=book)
            return {"book_uuid": book, "next_cursor": next_cursor,
                    "entries": [{k: e.get(k) for k in (*FEED_FIELDS, "cursor")} for e in entries]}

    return app
