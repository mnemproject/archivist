"""Make the index runnable (I-RUN): assemble the whole control plane from config into the FastAPI app,
and serve it.

`build_index_app(config, *, mnembook)` wires `SqliteRepository` → `Resolver` → `CapabilityMinter` →
`AuthorizingResolver` → `create_app`. The mnembook client (the chain read-ACL) is INJECTED (duck-typed
`is_listener`), so the factory is testable with a fake and stays decoupled from substrate-interface; the
runtime `main()` builds the real `MnembookClient` over a live RPC. The index runs on its OWN port
(default 8067 — separate from the media server's 8066). The archivist's `TreeBook` write-through points
at the SAME sqlite db, so the index reads the projection the archivist writes.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Any

from fastapi import FastAPI

from .app import create_app
from .authz import DEFAULT_TTL_SECONDS, AuthorizingResolver
from .capability import CapabilityMinter
from .repository import SqliteRepository, integrity_status
from .resolver import Resolver

DEFAULT_PORT = 8067  # the index control plane; the media server is :8066


@dataclass
class IndexConfig:
    """What the index needs to run: where the projection lives, the shared capability key, and the
    book→channel binding (which Metarium channel backs each book, for the listener-set check)."""

    db_path: str
    capability_key: bytes
    book_channels: dict[str, int] = field(default_factory=dict)
    ttl_seconds: int = DEFAULT_TTL_SECONDS
    # The projection backend: "sqlite" (local dev / a node's own disk) or "datastore" (the App Engine
    # home — stateless, wildly scalable). Datastore builds a
    # `GoogleDatastoreClient` (lazy `google-cloud-datastore`); sqlite uses `db_path`.
    backend: str = "sqlite"
    datastore_namespace: str | None = None
    # opt-in device-ingest surface (content.inbox — the GENERIC spool; the field keeps its original
    # name for config compat from when the timeline was its only consumer)
    timeline_spool_dir: str | None = None
    # The channel-ACL table (content-plane-simplification §5): when True the broker's ACL checks read
    # the LOCAL watcher-fed projection (fail-closed on the lag gauges) instead of a per-request chain
    # query — the §1 bottleneck. Needs the chain watcher writing the projection into the SAME db
    # (ops/watch-channels.py --index-db); without it every brokered request denies once the gauges age.
    acl_from_table: bool = False
    acl_max_cursor_lag_blocks: int = 30
    acl_max_finality_lag_blocks: int = 20
    acl_max_heartbeat_age_seconds: float = 90.0
    # Multi-index routing (routing.py): this index's OWN advertised origin — the exact value custodians
    # publish as `channel_config.index_endpoint` for the channels it serves. Set → book-scoped routes
    # answer 421 (naming the right endpoint) for channels published to a DIFFERENT index; unset (the
    # default, every single-index deployment) → no guard, today's behavior exactly.
    public_endpoint: str | None = None
    routing_ttl_seconds: float = 60.0
    # Per-channel request metrics (Stage 3 observability): a since-start count of every book-scoped
    # verdict, bucketed by channel — the raw input the custodian's hotspot detector diffs across two
    # GET /metrics scrapes. `metrics_enabled` (env INDEX_METRICS, default on) wires the recorder + the
    # /metrics route; `metrics_flush_seconds` (env INDEX_METRICS_FLUSH_SECONDS, 0 = never persist) is
    # the flusher daemon's interval — every tick it drains the in-process counters into the durable
    # `request_metrics` table so a restart doesn't zero the history (one small write per interval).
    metrics_enabled: bool = True
    metrics_flush_seconds: float = 300.0


def _build_repo(config: IndexConfig):
    """The projection store for this deployment: Datastore (App Engine — stateless) or sqlite (local)."""
    if config.backend == "datastore":
        from .datastore_repository import DatastoreRepository, GoogleDatastoreClient
        return DatastoreRepository(GoogleDatastoreClient(namespace=config.datastore_namespace))
    return SqliteRepository(config.db_path)


def env_require_list_auth() -> bool:
    """`INDEX_REQUIRE_LIST_AUTH`. A value that is neither yes nor no stops the start: `on` read as "no" would leave
    every book open while the operator believes them closed. So do exceptions with nothing to except from."""
    raw = os.environ.get("INDEX_REQUIRE_LIST_AUTH", "").strip().lower()
    if raw not in ("1", "true", "yes", "", "0", "false", "no"):
        raise ValueError(f"INDEX_REQUIRE_LIST_AUTH is {raw!r}; use 1 or 0")
    on = raw in ("1", "true", "yes")
    if not on and os.environ.get("INDEX_OPEN_LIST_BOOKS", "").strip(" ,"):
        raise ValueError("INDEX_OPEN_LIST_BOOKS names exceptions, but INDEX_REQUIRE_LIST_AUTH is not on: every "
                         "book would be open")
    return on


def open_list_books(value: str) -> "frozenset[str]":
    """`INDEX_OPEN_LIST_BOOKS`: the uuids in it. A value that is not a uuid stops the start: a mistyped book
    would otherwise be closed without a word, and its one unsigned caller cut off."""
    import uuid
    out = set()
    for part in filter(None, (p.strip() for p in value.split(","))):
        try:
            ok = str(uuid.UUID(part)) == part
        except ValueError:
            ok = False
        if not ok:
            raise ValueError(f"INDEX_OPEN_LIST_BOOKS holds {part!r}, which is not a book uuid (lower case, with hyphens)")
        out.add(part)
    return frozenset(out)


def build_index_app(config: IndexConfig, *, mnembook: Any = None, resolve_principal: Any = None,
                    chain_verify: Any = None, url_minter: Any = None,
                    write_url_minter: Any = None, presence_probe: Any = None,
                    acl_source: Any = None,
                    channel_config_store: Any = None, cascade_enqueuer: Any = None,
                    cascade_store_factory: Any = None,
                    trusted_principal_lane: bool = True,
                    require_list_auth: "bool | None" = None) -> FastAPI:
    """Assemble the index app from config + an (injected, duck-typed) mnembook client.

    `resolve_principal` (optional, Phase 2c): `address -> the addresses co-controlled by its principal`,
    so the read-ACL admits a multi-key identity (any of a user's keys being a listener grants read).
    Build it with `content.principal.make_resolve_principal` (or take `Stack.resolve_principal` from
    `build_stack`). None -> bare-address ACL (backward-compatible).

    `chain_verify` (optional, R3): `(address, message, signature) -> bool` for the chain-key scheme
    (sr25519). When wired, `POST /authorize-request` accepts a SIGNED cross-operator request; None disables
    it (the endpoint 403s). The runtime wires substrate-interface's verifier.

    `url_minter` (optional, cloud): `kuri -> signed GET url` for a PRIVATE object store (GCS). When wired,
    every Grant carries a `redirect_url` the client 302s to / fetches directly — so the authoritative bytes
    live in the bucket and neither the index nor the gateway proxies them. None -> local/LAN/public serving
    (the gateway streams the bytes).

    `presence_probe` (optional, cloud): `(book_uuid, kuris) -> the subset the bucket HOLDS`, backing
    `POST /presence-batch` — the push negotiation ("which of these do you already have?"). Without it a
    gateway-backed pusher has no HEAD route and probes presence by GETting each object in full, so a push
    to a mostly-present destination downloads the whole book to learn it need not send it. None -> the
    route 403s and the client falls back to per-object `has()`.

    `acl_source` (optional): an override ACL surface (duck-typed `channel_actants`/`is_listener`/
    `channel_for_book`). Default: `config.acl_from_table` builds an `AclTableView` over the repository
    (the local, fail-closed, watcher-fed table — no chain on the request path); False keeps the direct
    `mnembook` per-request chain reads (the pre-§5 wiring).

    `channel_config_store` (optional, multi-index routing): `book_uuid -> content store` able to resolve
    the channel's PUBLIC published `channel_config` bytes (they live at the book's prefix of the
    deployment's content bucket). Wired together with `config.public_endpoint` it builds the
    `RoutingGuard` — the loud 421 for channels published to a different index. The guard reads the
    LIVE chain (`mnembook`), never `acl_source`: the scoped ACL table returns None for exactly the
    out-of-scope books the guard must classify."""
    repo = _build_repo(config)
    resolver = Resolver(repo)

    # The request-path ACL surface. Use the LOCAL, fail-closed projection (AclTableView over the repo —
    # NEVER a live per-request chain read) when this deployment is projection-backed: chain-free by
    # construction (the Datastore/App Engine home, or simply no `mnembook` injected), or an operator has
    # explicitly opted in (`acl_from_table`) after standing its watcher up. The chain is then touched only
    # by the watcher, out of band, feeding this table (`ops/watch-channels.py --index-db`) — the invariant
    # that lets the index live on App Engine (short timeout, chain-free handlers).
    #
    # OTHERWISE keep the pre-§5 wiring: live per-request chain reads via `mnembook`. This is load-bearing
    # for UPGRADE SAFETY — an existing node deployment that has never run the projector must NOT flip to a
    # fail-closed empty table on upgrade (it would deny every brokered request + /list until a watcher is
    # wired). It opts into the table deliberately, once its watcher is populating the projection.
    # An explicit `acl_source` override always wins (tests / a custom surface).
    if acl_source is None:
        use_table = config.acl_from_table or config.backend == "datastore" or mnembook is None
        if use_table:
            from .acl_projection import AclTableView
            acl_source = AclTableView(
                repo,
                max_cursor_lag_blocks=config.acl_max_cursor_lag_blocks,
                max_finality_lag_blocks=config.acl_max_finality_lag_blocks,
                max_heartbeat_age_seconds=config.acl_max_heartbeat_age_seconds)
            if repo.acl_cursor() is None:
                # the index still starts: the watcher may come up seconds later; until then every brokered
                # request + /list denies fail-closed, visible at GET /acl/status.
                print("[index] WARNING: the channel-ACL table has no cursor — brokered authorize + /list "
                      "FAIL CLOSED until `ops/watch-channels.py --index-db <this db> [--backend datastore]` "
                      "populates it (gauges: GET /acl/status).", flush=True)
        else:
            # Pre-§5 wiring: the request-path ACL reads the live chain per request (`mnembook`). No table,
            # no fail-closed regression for a deployment that hasn't adopted the projection yet.
            acl_source = mnembook
    # expose the gauges endpoint whenever the source can report them (an AclTableView, built or passed)
    acl_view = acl_source if hasattr(acl_source, "status") else None
    # the ONLY request-path ACL surface — the cached projection, never the live chain (`mnembook`).
    acl = acl_source

    def _channel_of_uncached(book_uuid: str):
        """book_uuid -> channel, static config FIRST then the ACL SOURCE's `channel_for_book`. On the
        table wiring that is the projected on-chain BookUuidToChannel map (local, fail-closed with the
        rest of the projection); on the chain wiring it is the live map — either way a book created
        AFTER the index was configured resolves without a restart. Unresolved (or fail-closed) → deny."""
        ch = config.book_channels.get(book_uuid)
        if ch is not None:
            return ch
        try:
            return acl.channel_for_book(book_uuid)
        except Exception:  # noqa: BLE001 — a chain read blip is "unresolved" (deny), never a crash
            return None

    # ONE memoizing wrapper, shared by the authorizer, the actant gate, AND the metrics recorder — so
    # bucketing a request by its channel adds ZERO chain reads (the binding was already resolved to
    # serve the request; on the direct-chain wiring `channel_for_book` is a per-request CHAIN read, the
    # cost this memo removes). Only NON-None results are cached: a book→channel binding is immutable (a
    # book never re-binds), so an unbounded-lifetime memo is safe — but a fail-closed `None` must stay
    # uncached so recovery works (the window closes and the next call resolves + caches). The dict is
    # capped defensively (bindings are few; 10k books is already an implausibly large single index).
    _channel_memo: dict[str, int] = {}

    def _channel_of(book_uuid: str):
        cached = _channel_memo.get(book_uuid)
        if cached is not None:
            return cached
        ch = _channel_of_uncached(book_uuid)
        if ch is not None and len(_channel_memo) < 10_000:
            _channel_memo[book_uuid] = ch
        return ch

    metrics = None
    if config.metrics_enabled:
        from .metrics import MetricsRecorder
        metrics = MetricsRecorder(channel_of=_channel_of)

    authorizer = AuthorizingResolver(
        resolver,
        CapabilityMinter(config.capability_key),
        acl,
        channel_of=_channel_of,
        ttl_seconds=config.ttl_seconds,
        resolve_principal=resolve_principal,
        chain_verify=chain_verify,
        url_minter=url_minter,
        write_url_minter=write_url_minter,   # signed PUT into the private bucket → `/authorize-write` (durable actant push)
        presence_probe=presence_probe,       # (book, kuris) -> the subset the bucket holds → `/presence-batch`
    )
    upload_spool = upload_authorizer = None
    if chain_verify is not None:
        # The R3 WRITE verdict (shared by the ingest surface AND the projection write-through): the proven
        # address must be an ACTANT of the book's channel — writes gate on the actant set, reads on the
        # listener set. Built whenever `chain_verify` is wired, so the projection endpoint is available even
        # on a node with no ingest spool (e.g. the content-node master index).
        import time as _time

        from content.reqauth import AuthError, authorize_write

        def _is_actant(book_uuid: str, address: str) -> bool:
            channel = _channel_of(book_uuid)   # static config, then the ACL source (new books resolve too)
            return channel is not None and address in (acl.channel_actants(channel) or [])

        def upload_authorizer(token, delegation) -> bool:
            try:
                authorize_write(token, delegation, chain_verify=chain_verify,
                                is_actant=_is_actant, now=int(_time.time()))
                return True
            except AuthError:
                return False

        if config.timeline_spool_dir:
            # the device-ingest surface (generic — any book, any registered filer): R3 write-authed uploads
            from content.inbox import Spool
            try:
                # the `request` filer (governance asks over the ingress) — registered when the sibling
                # `physical` service is deployed alongside; without it the edge 400s filer="request"
                from physical.requests import register_ingest_filer
                register_ingest_filer()
            except ImportError:
                pass
            # the `mail` filer (post-office messages) — so the edge's fast `filer not in FILERS` check
            # admits filer="mail" (the drain, ops/ingest.py, registers it again for the write side)
            from content.mail import register_mail_filer
            register_mail_filer()
            # the `stream` filer (Live's remote streamer lane) — so the edge admits filer="stream" for a
            # stream-scoped api key (the drain, ops/ingest.py, registers it again for the write side)
            from content.stream import register_stream_filer
            register_stream_filer()
            upload_spool = Spool(config.timeline_spool_dir)

    # the book-level API deposit lane (the post office's public sender lane): the keyless edge verifies
    # against the projected participant rows (`repo.get_api_participant`, written by the operator at mint
    # time — the sealed book leaf stays source of truth), running the SAME `check_api_key` the book-backed
    # path uses. Deposit-only + mail-only is enforced in `uploads._authorize_api`. Wired only alongside the
    # ingest surface; None keeps the lane closed (every api_key request 403s).
    api_deposit_authorizer = None
    if upload_spool is not None:
        from content.api_participant import check_api_key

        def api_deposit_authorizer(book_uuid: str, key_id: str, secret: str, require_scope: str = "deposit"):
            rec = check_api_key(repo.get_api_participant(book_uuid, key_id), secret,
                                require_scope=require_scope)
            return rec["participant_id"] if rec else None

    routing_guard = None
    if config.public_endpoint and channel_config_store is not None \
            and hasattr(mnembook, "channel_for_book") and hasattr(mnembook, "channel_functional_metadata"):
        from .routing import RoutingGuard
        routing_guard = RoutingGuard(self_endpoint=config.public_endpoint, mnembook=mnembook,
                                     store_factory=channel_config_store,
                                     ttl_seconds=config.routing_ttl_seconds)

    metrics_report = None
    if metrics is not None:
        import os as _os
        import time as _time
        # design risk #4: /metrics leaks book_uuids + traffic shape. Ship with book-level detail
        # SUMMARIZED to channel level (book_uuids stripped) unless INDEX_METRICS_PUBLIC=1 opts in.
        _expose_books = _os.environ.get("INDEX_METRICS_PUBLIC", "") in ("1", "true", "yes")

        def metrics_report() -> dict:
            snap = metrics.snapshot()
            channels = snap["channels"]
            if not _expose_books:
                for ch in channels.values():
                    ch.pop("book_uuids", None)
            now = _time.time()
            report = {"ok": True, "started_at": metrics.started_at,
                      "uptime_seconds": now - metrics.started_at, "now": now,
                      "requests": {"total": snap["total"], "channels": channels}}
            # the durable half — TRUE totals across restarts (absent when flushing is disabled / never
            # happened / a Datastore index returns []): the flush table PLUS the live unflushed tail
            # (counters above the flushed mark), so the number is live to the second, not stale by up
            # to one flush interval. Rolled up by channel like the in-process snapshot. Consumers that
            # want cumulative load (the operator dashboard) read THIS; the hotspot detector diffs the
            # monotonic `requests` section instead.
            persisted_rows = repo.request_metrics()
            if persisted_rows:
                pch: dict[str, dict] = {}
                flushed_at = 0.0
                for r in persisted_rows:
                    flushed_at = max(flushed_at, r["updated_at"])
                for r in persisted_rows + metrics.pending():
                    ckey = "null" if r["channel_id"] is None else str(r["channel_id"])
                    c = pch.setdefault(ckey, {"read": {"ok": 0, "deny": 0},
                                              "write": {"ok": 0, "deny": 0}, "list": {"ok": 0, "deny": 0},
                                              "list_unsigned": {"ok": 0, "deny": 0}, "total": 0})
                    c.setdefault(r["endpoint_class"], {"ok": 0, "deny": 0})[r["outcome"]] += r["count"]
                    c["total"] += r["count"]
                report["persisted"] = {"channels": pch, "flushed_at": flushed_at}
            # Part 2's watcher tables, read through the SAME repo (no /acl/status contract risk)
            refresh_rows = repo.refresh_stats()
            sweep = repo.sweep_stat()
            if refresh_rows or sweep is not None:
                wch = []
                for r in refresh_rows:
                    avg = (r["total_duration_s"] / r["refresh_count"]) if r["refresh_count"] else 0.0
                    wch.append({"channel_id": r["channel_id"], "book_uuid": r["book_uuid"],
                                "last_refresh_at": r["last_refresh_at"],
                                "last_refresh_duration_s": r["last_refresh_duration_s"],
                                "last_paths_changed": r["last_paths_changed"],
                                "refresh_count": r["refresh_count"],
                                "total_duration_s": r["total_duration_s"], "avg_duration_s": avg,
                                "last_outcome": r["last_outcome"]})
                last_sweep = None
                if sweep is not None:
                    last_sweep = {"at": sweep["last_sweep_at"], "duration_s": sweep["last_sweep_duration_s"],
                                  "books_refreshed": sweep["books_refreshed"],
                                  "channels_scanned": sweep["channels_scanned"]}
                report["watcher"] = {"last_sweep": last_sweep, "channels": wch}
            return report

    # Self-discovery reads (B2): the node-less address→principal-book lookup and the O(1) per-book
    # HEAD summary. The principal resolver rides the injected chain client (mnembook) when it exposes
    # the reads; the head provider needs a `book_uuid -> content store` to read the head commit yObj —
    # the cascade store factory (general content store) if wired, else the routing config store (same
    # bucket). Both stay None (routes unmounted) when their dependency is absent.
    from .discovery import make_head_provider, make_principal_resolver
    principal_resolver = None
    if mnembook is not None and hasattr(mnembook, "principal_channel_of") \
            and hasattr(mnembook, "genesis_hash"):
        principal_resolver = make_principal_resolver(mnembook)
    head_store_factory = cascade_store_factory or channel_config_store
    head_provider = (make_head_provider(repo, head_store_factory)
                     if head_store_factory is not None else None)

    app = create_app(authorizer, resolver, upload_spool=upload_spool,
                      upload_authorizer=upload_authorizer,
                      api_deposit_authorizer=api_deposit_authorizer,
                      # the custodian write-through surface — POST /books/{book}/projection, actant-gated,
                      # so a custodian's local write lands the projection on the master index too
                      projection_writer=repo if upload_authorizer is not None else None,
                      projection_authorizer=upload_authorizer,
                      # the ACL-table gauges (GET /acl/status) — what an infra watch scrapes
                      acl_status=acl_view.status if acl_view is not None else None,
                      # the path→kuri integrity alarms (GET /integrity/status) — the watcher raises them
                      # into this same repo; always wired (an alarm-less repo just reports ok:true)
                      integrity_status=lambda: integrity_status(repo),
                      # the wrong-index 421 (routing.py) — None (default) keeps today's behavior
                      routing_guard=routing_guard,
                      # per-channel request metrics (Stage 3) — the recorder each handler counts into,
                      # and the /metrics payload builder (snapshot + durable persisted/watcher sections)
                      metrics=metrics, metrics_report=metrics_report,
                      # self-discovery reads (B2): node-less address→principal-book + O(1) per-book
                      # head summary. None (dependency absent) keeps the route unmounted.
                      principal_resolver=principal_resolver, head_provider=head_provider,
                      # The path-based read that TRUSTS a self-claimed `principal`. Defaults ON for the
                      # NODE/local shape this builder has always served — a host serving its own closed
                      # boundary — and is turned OFF explicitly by `appengine_app()`, which is on the
                      # public internet. See create_app for what the route gives away.
                      trusted_principal_lane=trusted_principal_lane,
                      # Folder listings return every path in the book. The accept-both transition serves
                      # UNSIGNED callers and counts them (`list_unsigned`) so the traffic can be watched to
                      # zero — but until now nothing in the deployed config path could ever flip it, so the
                      # transition had no way to finish. `INDEX_REQUIRE_LIST_AUTH=1` closes it.
                      #
                      # Left OFF by default deliberately: flipping it is a live behaviour change for any
                      # reader still listing unsigned, and that belongs in its own deploy where a
                      # regression is unambiguous — not folded in beside a wire-format change. Check
                      # `list_unsigned` AND `resolve_unsigned` on a warm instance first — the flag gates
                      # `/resolve` through the same `_read_gate` — and a zero from a freshly deployed one
                      # proves nothing.
                      require_list_auth=(require_list_auth if require_list_auth is not None
                                         else env_require_list_auth()),
                      # The books that stay listed unsigned while the rest are closed (one caller that cannot
                      # sign yet must not keep every other book open). Whole uuids, comma separated.
                      open_list_books=open_list_books(os.environ.get("INDEX_OPEN_LIST_BOOKS", "")))
    # The projection CASCADE: the watcher POSTs a root-change event, the index
    # enqueues an adopt Cloud Task per book, and each adopt computes the keyless path→kuri delta from the
    # content store and applies it (size-gated fan-out for bulk/reproject). Mounted only when an enqueuer is
    # wired AND the actant verdict + a cloud store exist (the App-Engine master).
    if cascade_enqueuer is not None and cascade_store_factory is not None and upload_authorizer is not None:
        from content.index_refresh import delta_rows, full_projection, full_rows, landed_steps, project_delta
        from content.public_feed import derive_public_posts, write_public_posts

        from .projection_cascade import add_cascade_routes

        # AUTH for the WATCHER routes is trusted-pusher, NOT the ACL-table actant verdict: the ACL table is
        # the ROOT of every actant check, so it can't gate the very push that populates it (circular on the
        # first snapshot), and a chain-free index can't fall back to a chain read. Instead verify the R3
        # signature chains to a CONFIGURED trusted pusher ss58 (the custodian / runtime key) — keyless
        # sr25519 crypto, no table, not circular. Only the holder of that chain key (the node's watcher) can
        # push. `INDEX_TRUSTED_PUSHERS` = comma-separated ss58.
        import time as _t

        from content.reqauth import AuthError as _AuthErr
        from content.reqauth import authorize_write as _authz_write

        _trusted = {a.strip() for a in os.environ.get("INDEX_TRUSTED_PUSHERS", "").split(",") if a.strip()}

        def _cascade_authorize(token, deleg, book, kuri) -> bool:
            if not _trusted:
                return False   # no trusted pushers configured → the cascade routes refuse (fail-closed)
            try:
                _authz_write(token, deleg, chain_verify=_sr25519_verifier(),
                             is_actant=lambda b, addr: addr in _trusted, now=int(_t.time()))
                return True
            except _AuthErr:
                return False

        add_cascade_routes(
            app, repository=repo, store_factory=cascade_store_factory, enqueuer=cascade_enqueuer,
            authorize_event=_cascade_authorize,
            project_delta=project_delta, full_projection=full_projection,
            derive_public_posts=derive_public_posts, write_public_posts=write_public_posts,
            # IX1b: the adopt carries ytype/size/ancestry and stamps rows with their landed commits
            delta_rows=delta_rows, full_rows=full_rows, landed_steps=landed_steps,
            is_keeper=keeper_check(os.environ),
        )

    # Stash the recorder + repo for main()'s flusher daemon — build_index_app does NOT start a thread
    # (tests build the app without wanting one); main() owns process lifetime and starts the flush loop.
    app.state.metrics_recorder = metrics
    app.state.repo = repo
    return app


def keeper_check(env, verify=None):
    """`(token) -> bool`: did Google sign this for the account in `INDEX_KEEPER_SA`, to be shown to this very index? None when
    no account is named. `verify(token) -> claims` is Google's own check of the signature and the end date."""
    account, project = (env.get("INDEX_KEEPER_SA") or "").strip(), (env.get("GOOGLE_CLOUD_PROJECT") or "").strip()
    if not account or not project:
        return None
    here = re.compile(r"https://index-dot-" + re.escape(project) + r"\.(?:[a-z0-9]+\.r\.)?appspot\.com")

    def google(token):  # pragma: no cover - asks Google for its public keys
        from google.auth.transport.requests import Request
        from google.oauth2 import id_token
        return id_token.verify_oauth2_token(token, Request(), audience=None)

    def check(token: str) -> bool:
        try:
            got = (verify or google)(token)
            return (got.get("email") == account and got.get("email_verified") is True
                    and here.fullmatch(str(got.get("aud") or "")) is not None)
        except Exception:  # noqa: BLE001 - whatever is wrong with it, it proves nothing
            return False
    return check


def _sr25519_verifier():
    """`(ss58_address, message, signature_hex) -> bool` using substrate's sr25519 (the chain-key scheme).

    CROSS-CHECKED against a real signed delegation (the first live joiner probe): the wire
    carries a BARE-hex signature (`keypair.sign(m).hex()` — the reqauth convention), but substrate's
    `Keypair.verify` accepts only `0x`-prefixed hex or bytes and raises TypeError on bare hex — which
    the denial guard swallowed into a uniform 403. Normalize to bytes BEFORE verify."""
    from substrateinterface import Keypair  # noqa: PLC0415

    def verify(address: str, message: bytes, signature: str) -> bool:
        try:
            sig = bytes.fromhex(signature[2:] if signature.startswith("0x") else signature) \
                if isinstance(signature, str) else signature
            return Keypair(ss58_address=address).verify(message, sig)
        except Exception:  # noqa: BLE001 — any decode/verify failure is a denial, not a 500
            return False
    return verify


def build_app_from_env():
    """Build the real index app over a live chain RPC from env. Config from env:
    INDEX_DB_PATH, INDEX_CAPABILITY_KEY (hex), INDEX_BOOK_CHANNELS (JSON {book: channel}),
    INDEX_CHAIN_RPC, INDEX_PORT, INDEX_INGEST_SPOOL_DIR (set → mounts the device-ingest surface,
    `POST /books/{book}/ingest` + the timeline wrapper; the operator drains it with `ops/ingest.py`).
    The custodian write-through surface `POST /books/{book}/projection` (W2 — an actant pushes a book's
    path→kuri projection so this master index resolves it for remote readers) mounts automatically here,
    since the runtime always wires `chain_verify` (the actant gate it reuses),
    and (cloud) INDEX_CLOUD_STORE_REF (gs://bucket[/prefix]) — when set, the
    index mints per-kuri signed GCS URLs so reads redirect to the bucket (authoritative bytes in GCS, no
    VM-disk content store). INDEX_PUBLIC_ENDPOINT (+ optional INDEX_ROUTING_TTL_SECONDS) arms the
    multi-index routing guard: requests for channels published to a DIFFERENT index answer 421 naming
    that endpoint (needs the cloud store to read the published configs).

    This body IS unit-tested (test_runtime.py's `_env_index_app` builds it with the chain `connect` and
    the GCS client constructor monkeypatched, everything else real) and must stay that way. It was once
    marked `pragma: no cover — runtime wiring, not unit-tested`, and that is how a seam computed here and
    passed to nothing survived: `presence_probe` was assigned and never handed to `build_index_app`, so
    every VM index refused the push negotiation while App Engine served it. Wiring is the code most worth
    covering, because there is nothing to it but whether the two ends are joined."""
    import json

    from mnembook.client import connect  # lazy: only the runtime needs mnembook + substrate-interface

    config = IndexConfig(
        db_path=os.environ.get("INDEX_DB_PATH", "index.db"),
        capability_key=bytes.fromhex(os.environ["INDEX_CAPABILITY_KEY"]),
        book_channels={k: int(v) for k, v in json.loads(os.environ.get("INDEX_BOOK_CHANNELS", "{}")).items()},
        timeline_spool_dir=os.environ.get("INDEX_INGEST_SPOOL_DIR") or None,
        # the channel-ACL table (§5): INDEX_ACL_FROM_TABLE=1 flips the broker's ACL checks onto the
        # local watcher-fed projection (fail-closed) — requires ops/watch-channels.py --index-db
        # writing the SAME db. The gauge bounds are policy knobs (see acl_projection.py defaults).
        acl_from_table=os.environ.get("INDEX_ACL_FROM_TABLE", "") in ("1", "true", "yes"),
        acl_max_cursor_lag_blocks=int(os.environ.get("INDEX_ACL_MAX_CURSOR_LAG_BLOCKS", "30")),
        acl_max_finality_lag_blocks=int(os.environ.get("INDEX_ACL_MAX_FINALITY_LAG_BLOCKS", "20")),
        acl_max_heartbeat_age_seconds=float(os.environ.get("INDEX_ACL_MAX_HEARTBEAT_AGE_SECONDS", "90")),
        # multi-index routing: this index's OWN advertised origin (what custodians publish as
        # `index_endpoint` for its channels). Set → wrong-channel requests 421 naming the right index.
        public_endpoint=os.environ.get("INDEX_PUBLIC_ENDPOINT") or None,
        routing_ttl_seconds=float(os.environ.get("INDEX_ROUTING_TTL_SECONDS", "60")),
        # per-channel request metrics (Stage 3): on by default; INDEX_METRICS_FLUSH_SECONDS=0 keeps the
        # live /metrics gauges but never persists (a restart zeroes them — fine for an ephemeral node).
        metrics_enabled=os.environ.get("INDEX_METRICS", "1") in ("1", "true", "yes"),
        metrics_flush_seconds=float(os.environ.get("INDEX_METRICS_FLUSH_SECONDS", "300")),
    )
    # the index is a READ-ONLY chain consumer (only is_listener/query, never an extrinsic), so auto_sign is
    # irrelevant here — set it True to be explicit (no key, the signing gate is never exercised).
    mnembook = connect(os.environ.get("INDEX_CHAIN_RPC", "ws://127.0.0.1:9944"), auto_sign=True)
    # cloud content store (GCS): the index holds the bucket creds and mints per-kuri signed GET URLs so a
    # private bucket's bytes are served by redirect — the authoritative store IS the bucket, the VM holds
    # only this sqlite projection. The object key matches the archiver's per-book layout (book_uuid prefix).
    url_minter = write_url_minter = presence_probe = None
    store_ref = os.environ.get("INDEX_CLOUD_STORE_REF")
    if store_ref:
        # PRIVATE cloud bucket: the index (creds holder) mints per-object signed URLs. READ → a GET redirect
        # the media server 302s to; WRITE → a PUT a remote actant pushes durably to (POST /authorize-write).
        # Both are two-arg per-book closures keyed at `<prefix><book_uuid>/<schema>/…` (the
        # archiver's layout), so the write lands EXACTLY where the read resolves — `content.cloud_store`'s
        # minters produce precisely that.
        from content.cloud_store import (
            GcsObjectStoreClient, presence_prober, signed_url_minter, signed_write_url_minter,
        )
        bucket, _, prefix = store_ref.removeprefix("gs://").partition("/")
        prefix = (prefix + "/") if prefix and not prefix.endswith("/") else prefix
        _client = GcsObjectStoreClient(bucket)
        url_minter = signed_url_minter(_client, prefix=prefix, ttl_seconds=config.ttl_seconds)
        write_url_minter = signed_write_url_minter(_client, prefix=prefix, ttl_seconds=config.ttl_seconds)
        # …and the push NEGOTIATION: HEAD-only membership over the same per-book layout, so a pusher asks
        # "which of these do you hold?" once instead of downloading each object to find out.
        presence_probe = presence_prober(_client, prefix=prefix)
    # A per-book content store over the SAME bucket everything else here writes to — `book_uuid ->
    # ContentStore` at the archiver's `<prefix><book_uuid>/` layout. The bucket is its ONLY dependency,
    # so it is built whenever there is a bucket, and its two consumers gate THEMSELVES inside
    # build_index_app:
    #   - the routing guard's config reader (`publish_channel_config` puts the PUBLIC config bytes at
    #     the book's prefix), which additionally requires config.public_endpoint. It keys the read by
    #     the QUERIED book — correct because a channel's canonical book IS the config's `target_book`
    #     (one book per channel); a book_uuid aliased away from its config's target_book would miss the
    #     read and the guard fails OPEN (misdirection silently undetected, never a denial).
    #   - the B2 head summary (`GET /books/{book}/head`), which needs nothing but this.
    # It was once built INSIDE the public_endpoint branch, which made an unrelated env var the hidden
    # switch for the head route: a VM with a perfectly good bucket answered 404 while appengine_app —
    # which builds the same factory under the bucket alone — served it. Same lesson as the presence
    # probe: the two ends were there and nothing joined them.
    book_store_factory = None
    if store_ref:
        from content.cloud_store import CloudObjectStoreBackend
        from content.store import ContentStore

        def book_store_factory(book_uuid: str):
            return ContentStore(CloudObjectStoreBackend(_client, prefix=f"{prefix}{book_uuid}/"))
    elif config.public_endpoint:
        print("[index] WARNING: INDEX_PUBLIC_ENDPOINT is set but INDEX_CLOUD_STORE_REF is not — "
              "the routing guard needs the content store to read published channel_configs, so "
              "the wrong-index 421 is DISABLED (misdirected requests keep today's silent 403).",
              flush=True)
    app = build_index_app(config, mnembook=mnembook, chain_verify=_sr25519_verifier(),
                          url_minter=url_minter, write_url_minter=write_url_minter,
                          presence_probe=presence_probe,
                          channel_config_store=book_store_factory)

    # The metrics flusher (Stage 3): a daemon thread that periodically persists the counters' DELTAS
    # (drain() advances a flushed high-water mark — the live counters are never reset, so the /metrics
    # `requests` section stays monotonic-since-start for the hotspot detector) into the durable
    # `request_metrics` table (one small write per interval — NOT per request; the index already writes
    # W2 projections, so this adds no new writer class, and busy_timeout=5000 absorbs any collision
    # with the watcher). Started here, not in build_index_app, so tests build the app without a
    # background thread. 0 = never persist (the live /metrics gauges still work).
    recorder = getattr(app.state, "metrics_recorder", None)
    repo = getattr(app.state, "repo", None)
    if recorder is not None and repo is not None and config.metrics_flush_seconds > 0:
        import threading
        import time as _time

        def _flush_loop() -> None:  # pragma: no cover — an unbounded sleep loop; a test drives the two
            # calls it makes (recorder.drain() → repo.bump_request_metrics) directly instead, which is
            # what test_metrics_report_requests_monotonic_across_flush_and_persisted_merges_tail does
            # (one interval, run by hand). Narrowed to THIS body: the
            # wiring around it is exercised through build_app_from_env.
            while True:
                _time.sleep(config.metrics_flush_seconds)
                rows = recorder.drain()
                try:
                    repo.bump_request_metrics(rows, at=_time.time())
                except Exception as e:  # noqa: BLE001 — a persist failure loses ONE interval's deltas
                    # from the durable table only (the live snapshot still holds them — drain never
                    # resets the counters); a lossy gauge is acceptable, a dead process is not.
                    print(f"[index] metrics flush failed ({e}); {len(rows)} row(s) dropped this interval",
                          flush=True)

        threading.Thread(target=_flush_loop, name="index-metrics-flush", daemon=True).start()

    return app


def live_app():  # pragma: no cover - a name for uvicorn to import; it wires NOTHING of its own
    """Cloud Run entrypoint: build the env-wired index app and let uvicorn own the
    bind (`uvicorn --factory index.runtime:live_app --host 0.0.0.0 --port $PORT`).
    Same wiring as `main()`; the difference is only WHO binds — Cloud Run health
    checks require 0.0.0.0:$PORT, whereas `main()` binds 127.0.0.1:INDEX_PORT for a
    local run. Note the index still `connect()`s the chain RPC at build time, so the
    node RPC must be reachable in-VPC at container start (Serverless VPC connector)."""
    return build_app_from_env()


def _resolve_capability_key_hex() -> str:
    """Resolve the capability key's hex string. App Engine Standard has no Secret-Manager mount
    (unlike Cloud Run's `--update-secrets`), and inlining the key into `app.yaml` uploads a live
    secret into the app's env config — so the PREFERRED path is a NAME: set `INDEX_CAPABILITY_KEY_SECRET`
    to a Secret-Manager secret name and the key is fetched at RUNTIME (latest version; project from
    `SECRETS_PROJECT`, else the App-Engine `GOOGLE_CLOUD_PROJECT`), never committed to `app.yaml`.
    `INDEX_CAPABILITY_KEY` (a literal hex value) stays supported for local/dev. This mirrors the
    control plane's `resolve_secret(*_SECRET_NAME)` convention."""
    name = os.environ.get("INDEX_CAPABILITY_KEY_SECRET")
    if name:
        project = os.environ.get("SECRETS_PROJECT") or os.environ.get("GOOGLE_CLOUD_PROJECT")
        if not project:
            raise RuntimeError(
                "INDEX_CAPABILITY_KEY_SECRET set but no project (SECRETS_PROJECT/GOOGLE_CLOUD_PROJECT)")
        from google.cloud import secretmanager
        client = secretmanager.SecretManagerServiceClient()
        path = f"projects/{project}/secrets/{name}/versions/latest"
        return client.access_secret_version(name=path).payload.data.decode().strip()
    return os.environ["INDEX_CAPABILITY_KEY"]


def appengine_app():
    """App Engine Standard entrypoint: the index's permanent home. **Chain-
    free** — it NEVER connects a substrate RPC: the ACL is the watcher-fed cached projection (Datastore),
    and sr25519 verification is connection-free crypto (`_sr25519_verifier`). Served by
    `gunicorn -k uvicorn.workers.UvicornWorker 'index.runtime:appengine_app()'`. Env: the capability key
    as `INDEX_CAPABILITY_KEY_SECRET` (a Secret-Manager NAME, resolved at runtime — preferred on App Engine)
    or `INDEX_CAPABILITY_KEY` (a literal hex, local/dev); optional INDEX_DATASTORE_NAMESPACE /
    INDEX_CLOUD_STORE_REF / INDEX_PUBLIC_ENDPOINT. **Leave INDEX_BOOK_CHANNELS unset here**: every book —
    existing and newly created — resolves from the watcher-projected BookUuidToChannel map, and the static
    map is consulted FIRST (`_channel_of`), so setting it only shadows the projection for what it lists. No INDEX_CHAIN_RPC, no
    substrate connection, no VPC connector needed.

    This body IS unit-tested (test_runtime_appengine.py builds it with the Datastore client constructor
    and the GCS client constructor monkeypatched, everything else real) and must stay that way. It is the
    twin of `build_app_from_env`, and the pair is the reason: a seam wired here and not there is invisible
    to anything but a live deployment, which is precisely how `presence_probe` went years computed and
    unpassed on the VM side. The tests assert both directions — the seams this assembly hands to the app,
    and `trusted_principal_lane`, the one it must keep withholding."""
    import json
    config = IndexConfig(
        db_path="",                        # unused on the Datastore backend
        backend="datastore",
        datastore_namespace=os.environ.get("INDEX_DATASTORE_NAMESPACE") or None,
        capability_key=bytes.fromhex(_resolve_capability_key_hex()),
        book_channels={k: int(v) for k, v in json.loads(os.environ.get("INDEX_BOOK_CHANNELS", "{}")).items()},
        acl_max_cursor_lag_blocks=int(os.environ.get("INDEX_ACL_MAX_CURSOR_LAG_BLOCKS", "30")),
        acl_max_finality_lag_blocks=int(os.environ.get("INDEX_ACL_MAX_FINALITY_LAG_BLOCKS", "20")),
        acl_max_heartbeat_age_seconds=float(os.environ.get("INDEX_ACL_MAX_HEARTBEAT_AGE_SECONDS", "90")),
        public_endpoint=os.environ.get("INDEX_PUBLIC_ENDPOINT") or None,
        metrics_enabled=os.environ.get("INDEX_METRICS", "1") in ("1", "true", "yes"),
        metrics_flush_seconds=0.0,         # App Engine: no background flusher thread; live /metrics only
    )
    url_minter = write_url_minter = presence_probe = None
    cascade_store_factory = None
    store_ref = os.environ.get("INDEX_CLOUD_STORE_REF")
    if store_ref:
        from content.cloud_store import (
            CloudObjectStoreBackend, GcsObjectStoreClient, presence_prober, signed_url_minter,
            signed_write_url_minter,
        )
        from content.store import ContentStore
        bucket, _, prefix = store_ref.removeprefix("gs://").partition("/")
        prefix = (prefix + "/") if prefix and not prefix.endswith("/") else prefix
        _client = GcsObjectStoreClient(bucket)
        url_minter = signed_url_minter(_client, prefix=prefix, ttl_seconds=config.ttl_seconds)
        write_url_minter = signed_write_url_minter(_client, prefix=prefix, ttl_seconds=config.ttl_seconds)
        presence_probe = presence_prober(_client, prefix=prefix)   # the push negotiation (HEAD, never GET)

        # the cascade's per-book content store (keyless tree walk for adopt/reproject) — same physical
        # layout as build_stack's cloud make_store (`<prefix><book_uuid>/`).
        def cascade_store_factory(book_uuid: str, _c=_client, _p=prefix):  # noqa: E306
            return ContentStore(CloudObjectStoreBackend(_c, prefix=f"{_p}{book_uuid}/"))
    # The projection cascade's task enqueuer: wired when a Cloud Tasks queue is
    # configured. INDEX_TASKS_QUEUE + INDEX_TASKS_LOCATION name an App-Engine-target queue in THIS project;
    # Cloud Tasks routes the task internally to this app's /_tasks/* (spoof-proof X-AppEngine-QueueName gate)
    # — no base URL or invoker SA needed. Absent → the cascade routes aren't mounted.
    cascade_enqueuer = None
    queue = os.environ.get("INDEX_TASKS_QUEUE")
    if queue and store_ref:
        from .projection_cascade import CloudTasksEnqueuer
        cascade_enqueuer = CloudTasksEnqueuer(
            project=os.environ.get("GOOGLE_CLOUD_PROJECT"),
            location=os.environ.get("INDEX_TASKS_LOCATION", "asia-southeast1"),
            queue=queue,
        )
    # chain-free: NO mnembook (the multi-index RoutingGuard self-disables); sr25519 verify is pure crypto.
    return build_index_app(config, chain_verify=_sr25519_verifier(),
                           # OFF. App Engine Standard has no ingress restriction and no `login:` handler,
                           # so the principal-trusting `/authorize` would be reachable by anyone — and its
                           # two inputs (book uuid, an actant/listener address) are public chain facts.
                           # Readers here come through the R3 signed lanes: /authorize-request and
                           # /authorize-batch.
                           trusted_principal_lane=False,
                           url_minter=url_minter, write_url_minter=write_url_minter,
                           presence_probe=presence_probe,
                           cascade_enqueuer=cascade_enqueuer, cascade_store_factory=cascade_store_factory)


def main() -> None:  # pragma: no cover - local runtime entrypoint (binds 127.0.0.1)
    """Build the env-wired index and serve it on 127.0.0.1:INDEX_PORT (local run)."""
    app = build_app_from_env()
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=int(os.environ.get("INDEX_PORT", DEFAULT_PORT)))


if __name__ == "__main__":  # pragma: no cover
    main()
