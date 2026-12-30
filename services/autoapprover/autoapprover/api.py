"""FastAPI trigger surface for the request-processor (LOCAL, bound to 127.0.0.1).

Routes:
  POST /tick        -> run one request-loop cycle; returns the CycleReport. Triggered by the local
                       chain-watcher (ops/watch-channels.py) on a ch4 root change.
  GET  /healthz     -> liveness + the current cursor.
  GET  /routed      -> the state book's routed/ list (requests handed to intelligence / left pending).
  GET  /seal-queue  -> the state book's seal-queue/ list (book grants awaiting the HUMAN seal step).
  GET  /seat-terms  -> the seat-terms lane (seat_terms.py): on or off and why, the stop switch ("sweeps paused"),
                       the last cycle, and the overdue items (a seat still on an hour after its end).
  POST /seat-terms/pause   {by, why?} -> turn the stop switch on: the lane reads and removes nothing.
  POST /seat-terms/resume  {by}       -> turn it off. Removes nothing by itself: the next cycle catches up.
                       The three /seat-terms routes are the TOOLBOX's only (its `seat_terms`, `pause_seat_terms`,
                       `resume_seat_terms` acts): `Authorization: Bearer <TOOLBOX_TOKEN>` (the same token the toolbox's
                       own routes take, which arann gives this process too), a loopback Host, no Origin or a loopback
                       one, and for the two POSTs `Content-Type: application/json` with a JSON object. With no token
                       configured they refuse everything. A web page the custodian visits can reach none of them.

`create_app(processor, state, cursor_store)` is a factory so tests inject a processor wired with
fakes. `live_app(...)` wires the real components (the stack + the custodian's real configurator/
custodian signing key, already on this machine + the books) — live-only, behind the `.[live,api]`
extras.

KEYS: this service runs LOCALLY and signs with the custodian's REAL keys — the SAME custody as the
interactive request loop (no hot cloud key, no dedicated sub-governor key). The signer is loaded from
env at boot (a mnemonic / a per-book keyring); key material is NEVER hardcoded, returned over HTTP, or
logged.
"""
from __future__ import annotations

import logging
from typing import Optional

from fastapi import FastAPI, HTTPException, Request

from .processor import RequestProcessor
from .state import CursorStore, StateBook
from .top_up_ledger import open_ledger


def keyring_label_resolvers(stack, custody_inv):
    """The B10 role-LABELLED keyring resolvers `(role_of, project_uuid_of)` for the `KeyDeliverer` — module
    level (not a `live_app` closure) so their degradation rules are unit-testable without a live stack.

    `project_uuid_of` reads the granted book's owning project from the custodian's book_registration ledger;
    `role_of` reads the requester's relationship to the book (writer if an on-chain actant, else reader — a
    cleartext label, NOT authority and NOT a partition). Both are best-effort: an UNKNOWN returns None and
    the deliverer falls back to the legacy flat leaf. That fallback costs the LABEL, never the grant, because
    readers merge both layouts (`content.keygrants.select_grants_paths`) — but it does move the write to the
    other home, so every unknown must degrade the SAME way. Manufacturing a label instead (the old
    `return "reader"` when the book is unbound) splits one book across two homes off an invented value.

    `list_book_registrations()` with no argument is the O(all-registrations) branch — every registration in
    the ledger, decrypted — and there is no book→project reverse index, so it is CACHED per resolver: a hit
    is free, and a miss rebuilds the map at most once (so a book registered after the last rebuild is still
    found). Unbounded per-delivery scanning inside a request was both slow on a large custodian and, on a
    timeout, a silent move to the other layout."""
    project_of_book: dict = {}

    def project_uuid_of(book_uuid: str):
        if custody_inv is None:           # no custody ledger configured → no project label (flat)
            return None
        if book_uuid in project_of_book:
            return project_of_book[book_uuid]
        for r in custody_inv.list_book_registrations():
            if r.get("book_uuid") and r.get("project_uuid"):
                project_of_book[r["book_uuid"]] = r["project_uuid"]
        return project_of_book.get(book_uuid)

    def role_of(book_uuid: str, requester: str):
        try:
            channel = stack.mnembook.channel_for_book(book_uuid)
            if not channel:
                # `channel_for_book` is "None UNTIL the book is bound" (mnembook/client.py:959) — an
                # UNKNOWN, not a reader. Degrade to None like every other unknown here; inventing "reader"
                # for an unbound book filed a writer's grant under `reader/` and then moved it to `writer/`
                # the moment the binding resolved — two homes for one book, from a label we made up.
                return None
            return "writer" if requester in stack.mnembook.channel_actants(channel) else "reader"
        except Exception:  # noqa: BLE001 — an unresolvable ACL just means the cleartext label is unknown
            return None

    return role_of, project_uuid_of


_LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1"})


def _loopback_name(value: str) -> bool:
    """Whether a Host header value (`name[:port]`, `[v6][:port]`) names this machine's loopback."""
    v = (value or "").strip().lower()
    if v.startswith("["):
        name = v[1:v.find("]")] if "]" in v else ""
    else:
        name = v.rsplit(":", 1)[0] if v.count(":") == 1 else v
    return name in _LOOPBACK


def _loopback_origin(origin: str) -> bool:
    from urllib.parse import urlsplit  # noqa: PLC0415
    try:
        parts = urlsplit(origin.strip())
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and (parts.hostname or "") in _LOOPBACK


def toolbox_only(request: Request, token: Optional[str]) -> None:
    """The seat-terms routes' guard (CSRF and DNS rebinding): the toolbox's bearer token, a loopback Host, and no
    Origin or a loopback one. Raises HTTPException; nothing is done before it passes."""
    import hmac  # noqa: PLC0415
    if not _loopback_name(request.headers.get("host", "")):
        raise HTTPException(status_code=403, detail="refused: not addressed to this machine's loopback")
    origin = request.headers.get("origin")
    if origin is not None and not _loopback_origin(origin):
        raise HTTPException(status_code=403, detail="refused: a cross-site request")
    if not token:
        raise HTTPException(status_code=403, detail="refused: no toolbox token is configured here (TOOLBOX_TOKEN)")
    got = (request.headers.get("authorization") or "").removeprefix("Bearer ").strip()
    if not got or not hmac.compare_digest(got.encode(), token.encode()):
        raise HTTPException(status_code=401, detail="toolbox token required")


async def _json_object(request: Request) -> dict:
    """The POST's body: `Content-Type: application/json` and a JSON object, else 415 / 400 (a CORS simple request
    can carry neither)."""
    import json as _json  # noqa: PLC0415
    ctype = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
    if ctype != "application/json":
        raise HTTPException(status_code=415, detail="refused: the body must be application/json")
    try:
        body = _json.loads(await request.body() or b"")
    except ValueError:
        raise HTTPException(status_code=400, detail="refused: the body is not JSON") from None
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="refused: the body must be a JSON object")
    return body


def create_app(processor: RequestProcessor, state: StateBook,
               cursor_store: CursorStore, seat_terms=None, seat_terms_why: str = "",
               toolbox_token: Optional[str] = None) -> FastAPI:
    app = FastAPI(title="mnem autoapprover")

    @app.post("/tick")
    def tick():
        return processor.run_cycle().as_dict()

    @app.get("/healthz")
    def healthz():
        from content.build_info import health_fields
        cur = cursor_store.load()
        cursors = processor.book_cursors() if processor is not None else {}      # health answers without a loop too
        others = {b: {"uuid": c.uuid, "created_at": c.created_at} for b, c in cursors.items()}
        return {"status": "ok", "cursor": {"uuid": cur.uuid, "created_at": cur.created_at},
                **({"request_books": others} if others else {}),
                **health_fields("processor")}

    @app.get("/version")
    def version():
        """What build this request processor runs (auto-update plan S1)."""
        from content.build_info import version_body
        return version_body("processor")

    @app.get("/routed")
    def routed():
        return state.list_routed()

    @app.get("/seal-queue")
    def seal_queue():
        return state.list_seal_tasks()

    def _no_lane() -> dict:
        return {"enabled": False, "why": seat_terms_why or "the seat-terms lane is not wired here", "paused": False,
                "overdue": [], "note": f"the seat-terms lane is off: {seat_terms_why or 'not wired here'}"}

    @app.get("/seat-terms")
    def seat_terms_status(request: Request):
        toolbox_only(request, toolbox_token)
        return seat_terms.status() if seat_terms is not None else _no_lane()

    @app.post("/seat-terms/pause")
    async def seat_terms_pause(request: Request):
        toolbox_only(request, toolbox_token)
        body = await _json_object(request)
        if seat_terms is None:
            return _no_lane()
        return seat_terms.pause(by=str(body.get("by") or "custodian"), why=str(body.get("why") or ""))

    @app.post("/seat-terms/resume")
    async def seat_terms_resume(request: Request):
        toolbox_only(request, toolbox_token)
        body = await _json_object(request)
        # the switch only: nothing is removed here; the next cycle catches up, through the same checks
        return seat_terms.resume(by=str(body.get("by") or "custodian")) if seat_terms is not None else _no_lane()

    return app


def _plancks_env(name: str) -> Optional[int]:
    """A whole, non-negative number of plancks from the environment; None when unset or not one (the lane routes)."""
    import os  # noqa: PLC0415
    raw = (os.environ.get(name) or "").strip()
    return int(raw) if raw.isdigit() else None


def behind_keeper(keeper, build):
    """The processor of an archive whose chain node may be asleep (content/keeper.py), as an ASGI app.

    Its `/tick` comes every minute, so it must never wake the node: it only LOOKS, and while the node sleeps the cycle is
    skipped. What waits is done in the first cycle after something else woke it. `build()` makes the real app and dials the
    chain. While the node is awake it is called here, at the start, so a new version that cannot work never becomes ready and
    never gets the traffic (an update holds the node awake). While it sleeps, the first request that finds it awake calls it."""
    import threading  # noqa: PLC0415

    from fastapi.concurrency import run_in_threadpool  # noqa: PLC0415
    from fastapi.responses import JSONResponse  # noqa: PLC0415
    lock, made = threading.Lock(), []

    def ready():
        """(the real app, None), or (None, why there is none now)."""
        said = keeper.look()
        if not said.ok:
            return None, said.words
        with lock:
            if not made:
                made.append(build())
        return made[0], None
    ready()

    async def app(scope, receive, send):
        if scope["type"] == "lifespan":
            while True:
                kind = (await receive())["type"]
                await send({"type": f"{kind}.complete"})
                if kind == "lifespan.shutdown":
                    return
        if scope["type"] != "http":
            return
        if scope["path"] in ("/healthz", "/version") and made:
            return await made[0](scope, receive, send)          # health asks nothing of the chain
        if scope["path"] == "/healthz":
            from content.build_info import health_fields  # noqa: PLC0415
            return await JSONResponse({"status": "ok", **health_fields("processor")})(scope, receive, send)
        inner, words = await run_in_threadpool(ready)
        if inner is None:
            tick = scope["path"] == "/tick"                      # skipped, and that is no failure: the scheduler does not retry
            return await JSONResponse({"skipped": words} if tick else {"detail": words}, 200 if tick else 503)(scope, receive, send)
        await inner(scope, receive, send)
    return app


def cloud_app():
    """What the image serves: the processor, behind the archive's keeper where there is one (MNEM_KEEPER_URL)."""
    from content.keeper import KeeperClient  # noqa: PLC0415
    keeper = KeeperClient.from_env()
    return live_app() if keeper is None else behind_keeper(keeper, live_app)


def live_app(intelligence_endpoint: Optional[str] = None,
             cursor_db_path: str = "autoapprover-cursor.sqlite"):  # pragma: no cover — live-chain wiring
    """Wire the real request-processor against the LOCAL node + the books (live-only — `.[live,api]`).
    Serve LOCALLY with: `uvicorn --factory 'autoapprover.api:live_app' --host 127.0.0.1`.

    Runs on the custodian's machine and signs with the custodian's REAL configurator/custodian key —
    the same key already on this box driving the interactive request loop (no hot cloud key, no
    dedicated sub-governor key). The stack + signer come from env, mirroring
    `ops/timeline.py::_build_book_from_env` and the local watcher:

      MNEM_RPC                 the local node (ws://127.0.0.1:9944) — or a remote fallback while it's down
      MNEM_CONTENT_KEY_HEX     the content key (or a per-book keyring via MNEM_KEYRING_PATH)
      MNEM_OPERATOR_MNEMONIC   the custodian's signing key (configurator == signer)
      MNEM_STORE_DIR           the local content store (or MNEM_CLOUD_STORE_REF for a cloud-authoritative book)
      MNEM_INDEX_DB            the lookup-path index db (the LOCAL read-through cache)
      MNEM_SHARED_INDEX_URL    (cloud) the master content-node index origin — set → each write ALSO pushes the
                               book's projection there (W2), so remote members resolve it; unset → local only
      MNEM_CAPABILITY_KEY_HEX  (optional) the deployment's INDEX_CAPABILITY_KEY (hex) — enables self-serve
                               stream_capability. Lives ONLY in this process (inside the CapabilityMinter);
                               only minted, scoped, short-lived tokens leave, sealed to a verified enc_key.
                               UNSET → stream_capability routes to a human (the operator opts in).
      AUTOAPPROVER_REQUEST_CHANNEL / AUTOAPPROVER_REQUEST_BOOK_UUID   the custodian's ch4 request book
      AUTOAPPROVER_POLICY_CHANNEL  / AUTOAPPROVER_POLICY_BOOK_UUID    the operator's policy book (the allowlist)
      AUTOAPPROVER_STATE_CHANNEL   / AUTOAPPROVER_STATE_BOOK_UUID     the state book (seal-queue / routed / log)
      INTAKE_URL / INTAKE_CUSTODIAN_TOKEN + AUTOAPPROVER_RESTORE_DEPLOYMENT (JSON: deployment_name, rpc, media,
                               index_url, relay_url, custodian_request_book, custodian_principal_book,
                               custodian_principal_channel — the ch1 seating record a restore is checked
                               against; without it every restore is HELD for a human — and optionally
                               directory_databook / directory_model. Coordinates and PUBLIC endpoints only)
                               the RESTORE lane (docs/intake-restore-lane-plan.md). All three set → each tick
                               drains signed restores from the intake into the request book and a `restore` rule
                               auto-fulfils them; unset, or no MNEM_KEYRING_PATH → off (restores wait at the
                               intake). The relay token is
                               re-minted from MNEM_RELAY_TOKEN / MNEM_RELAY_TOKEN_TTL_DAYS, as join_accept does.
      AUTOAPPROVER_PLACEMENT_DEPLOYMENT  (optional, A3; the same JSON shape as the restore one, naming
                               directory_databook {uuid, channel}, directory_model, deployment_name) the identity
                               directory a namespace create_book's PLACEMENT consults: a requester not active
                               there (a person by its 2.0 entry, an agent by its B1 records) is routed, and the
                               directory tells a person from an agent. Read only when a placement runs; malformed →
                               that placement routes. UNSET → the directory is not consulted for placement. The
                               restore lane's env never turns this on.
                               It is also the directory a SELF-PUBLISHED profile is checked against: a person's
                               own profile-only `update_whoami` (filed by their root or an active machine address)
                               is applied with no custodian; names, email, status and projects go to the custodian.
                               Unset (or no deployment_name) → every update_whoami routes, as before.
      AUTOAPPROVER_SELF_PUBLISH  (optional) `0` turns self-published profiles off (every update_whoami routes to the
                               custodian) without touching placement or seats. Default on.
      AUTOAPPROVER_ADDRESS_KIND  (optional) `0` turns the address-kind lane off: every signed ask the intake holds is
                               answered `refused` (`unavailable`) without reading the directory. Default on, and it runs
                               only with INTAKE_URL, INTAKE_CUSTODIAN_TOKEN, INTAKE_DEPLOYMENT (or
                               AUTOAPPROVER_DEPLOYMENT_NAME) and a people directory (as `seat_deployment` reads it).
                               See docs/directory.md, "Asking from outside the custodian".
      AUTOAPPROVER_REQUEST_KEYS  (optional) `0` turns the narrow request_keys rule off (every key request routes
                               to the custodian). Default on. With it on, request_keys still needs the people
                               directory (AUTOAPPROVER_PLACEMENT_DEPLOYMENT or AUTOAPPROVER_SEAT_DEPLOYMENT) AND a
                               key deliverer, else every request routes to the custodian. A refusal that can never
                               succeed by waiting (no seat now; identity revoked, rotated or retired; an agent
                               asking for a namespace actant's keys) is rejected with its reason; others stay pending.
      MNEM_DELEGATED_ASKS      (opt-in; OFF unless EXACTLY `1` (live) or `dry-run` (decide and audit, approve nothing): the
                               standing-rule lane, ST3, delegated_asks.py. The live readers are not wired yet: with it on,
                               each tick reports that and approves nothing)
      AUTOAPPROVER_MACHINE_LISTENERS  (opt-in; OFF unless EXACTLY `seat-self-invited-listeners`, the custodian's
                               explicit setting: `1`, `true`, `on` and every other value leave it off) the narrow
                               listener rule (Actants PR G, machine_listeners.py): a self-invited, unclassified machine
                               of an active person seated as a LISTENER, never an actant, when every check holds. Runs
                               only with INTAKE_URL, INTAKE_CUSTODIAN_TOKEN and AUTOAPPROVER_MACHINE_LISTENER_DEPLOYMENT
                               (the join deployment JSON join_accept takes). It never signs a sudo act, so a joiner
                               that is not yet a funded scribe waits for the custodian. Like every join, the seat
                               also gives an actant (write) seat on the custodian's request book, so the machine can
                               file requests; it governs no namespace. Each decision is in the session log.
      AUTOAPPROVER_ADDRESS_INVITES  (opt-in; OFF unless EXACTLY `let-in-approved-addresses`) lets in an address the
                               custodian already approved by hand with "let them in without asking me again"
                               (address_invites.py), when everything is as they approved it. Same three settings as the
                               rule above. It never signs a sudo act: the approval made those. Everything else waits for
                               the custodian. Each decision is in the session log. TO TURN IT OFF, clear this one and
                               leave the three settings: the lane then lets nobody in, and still takes back what it
                               gave where the join is declined. Without them it cannot, and nothing says so.
      AUTOAPPROVER_SEAT_REGISTRY  (JSON: custodian_principal_book, custodian_principal_channel) the custodian's ch1
                               seating record. KeyDeliverer seals a granted book's key only after checking the
                               requester's seat there (docs/intake-restore-lane-plan.md, D6); without it (and
                               without the ch1 pair in AUTOAPPROVER_RESTORE_DEPLOYMENT) every key delivery is
                               left to the human seal queue.
      AUTOAPPROVER_ARCHIVE_SYNC_SECONDS  (opt-in; OFF when unset, `0`, `false`, `off`, `no`) seconds between runs of
                               `sync_archive_entries` at the end of the tick (the repair and backfill of namespace-book
                               copies of an archive state; at least 300). It copies an archive state's reason from the
                               custodian's private ledger into the namespace books members read, so the person reads
                               a dry run first. Needs the ch1 seating record (AUTOAPPROVER_SEAT_REGISTRY or the restore
                               deployment).
      AUTOAPPROVER_SEAT_TERMS  (optional) `0` / `false` / `off` / `no` turns the seat-terms lane off (seat-expiry X3,
                               seat_terms.py). Default on, and it runs only with MNEM_ONE_WRITER_LOCK (arann's
                               one-writer lock file, shared with the toolbox), the ch1 seating record,
                               AUTOAPPROVER_REQUEST_CHANNEL and INTAKE_DEPLOYMENT (or AUTOAPPROVER_DEPLOYMENT_NAME). Each
                               cycle ends each due seat term (`expire_seat`, which re-checks everything); the
                               custodian's stop switch (POST /seat-terms/pause) holds it. Each decision is in the
                               session log; a seat still on an hour after its end is an overdue item (GET /seat-terms).
      AUTOAPPROVER_TRUSTED_REQUEST_FILERS  (optional) comma-separated ss58s, besides the custodian's own key,
                               whose filings the requester binding accepts for another requester

    This is the ONLY place substrate/stack are imported, so `decision.py` / `state.py` stay
    import-light and the unit tests run offline. The cursor persists in a local sqlite file
    (`cursor_db_path`) beside the process; on restart it rebuilds from the file (or re-reads the book —
    advancing status is idempotent).

    The concrete chain/stack collaborators (`SubstrateChainSubmitter`, `StackBookGranter`,
    `KeyDeliverer`, an `ingest_drain` closure) live in a `.live` submodule assembled at deploy time —
    kept out of the import-light core so a missing live extra never breaks `import autoapprover`. This
    wiring is intentionally NOT exercised by the offline unit tests.
    """
    import os

    from mnembook.client import dial_substrate
    from substrateinterface import Keypair

    from bootstrap.plan import default_config
    from bootstrap.stack import build_stack
    from content.archiver import Archiver
    from content.crypto import generate_key
    from physical.inventory import PrincipalBook

    from .execute import Executor
    from .intelligence import IntelligenceRouter
    from .state import SqliteCursorStore

    # ---- the stack + the custodian's real signer (local; never logged) ----------------------------
    rpc = os.environ["MNEM_RPC"]
    signer = Keypair.create_from_mnemonic(os.environ["MNEM_OPERATOR_MNEMONIC"], ss58_format=42)
    configurator_addr = signer.ss58_address              # the custodian is the configurator of its books
    # Dial through the stale-socket armor, never a bare SubstrateInterface: this `si` lives for the
    # whole process, and one idle-dropped websocket would wedge every later chain read
    # permanently (rationale in `mnembook.client.dial_substrate`'s docstring).
    si = dial_substrate(rpc)

    req_channel = int(os.environ["AUTOAPPROVER_REQUEST_CHANNEL"])
    req_uuid = os.environ["AUTOAPPROVER_REQUEST_BOOK_UUID"]
    cloud_ref = os.environ.get("MNEM_CLOUD_STORE_REF")
    if cloud_ref:
        cfg = default_config("cloud", chain_url=rpc, cloud_store_ref=cloud_ref,
                             index_db_path=os.environ.get("MNEM_INDEX_DB", "./inv-index.db"),
                             inventory_channel_id=req_channel, inventory_book_uuid=req_uuid)
    else:
        cfg = default_config("local", storage_dir=os.environ.get("MNEM_STORE_DIR", "./inv-store"),
                             index_db_path=os.environ.get("MNEM_INDEX_DB", "./inv-index.db"),
                             inventory_channel_id=req_channel, inventory_book_uuid=req_uuid)
    # A per-book-keyed deployment passes its KeyRing (MNEM_KEYRING_PATH) — the deliverer/granter need
    # key_for() to resolve EACH book's own key (the requester's principal book, the new book); a
    # single-key deployment falls back to the one MNEM_CONTENT_KEY_HEX.
    keyring_path = os.environ.get("MNEM_KEYRING_PATH")
    # W2 — write-through to the MASTER index: when the deployment's index lives on a content node
    # (MNEM_SHARED_INDEX_URL set), every stack write pushes the book's non-secret projection there too, R3
    # write-authed with the custodian's LOCAL signing key (the key never leaves this box). None → a
    # single-node deployment writes only its local index (unchanged). See content.index_sync.
    from content.index_sync import pusher_from_env
    index_pusher = pusher_from_env(chain_sign=lambda m: signer.sign(m).hex(), address=configurator_addr)
    if keyring_path:
        from content.keyring import KeyRing
        from content.custodian_escrow import custodian_escrow_from_env
        # K2: the loop MINTS per-book keys (create_book / join_project) — escrow each under the custodian's
        # principal-book key, on chain, as it is minted. The signer is the custodian, built from its words; the
        # home grant goes v2 to its PQ seed when it was born post-quantum native (MNEM_OPERATOR_PQ_NATIVE_SINCE +
        # MNEM_OPERATOR_PQ_WORDS[_FILE]), else v1 to its words as before [transition: PQ4] (build plan N2).
        stack = build_stack(cfg, chain_client=si, keyring=KeyRing.load(keyring_path),
                            index_pusher=index_pusher, escrow=custodian_escrow_from_env(signer))
        # The toolbox saves keys to the same file: it is read again before a key is made, and a new one is saved to it
        # before anything uses it.
        stack.keyring_source = lambda: KeyRing.load(keyring_path)
        stack.keyring_saver = lambda _book: stack.keyring.save(keyring_path, merge=True)
    else:
        key = bytes.fromhex(os.environ["MNEM_CONTENT_KEY_HEX"]) if os.environ.get("MNEM_CONTENT_KEY_HEX") \
            else generate_key()
        stack = build_stack(cfg, chain_client=si, content_key=key, index_pusher=index_pusher)

    def _book(channel_env: str, uuid_env: str) -> PrincipalBook:
        """The request/policy books default to the ch4 request book when their own env is unset."""
        return _open(os.environ.get(uuid_env, req_uuid), int(os.environ.get(channel_env, req_channel)))

    def _open(uuid: str, channel: int) -> PrincipalBook:
        """A PrincipalBook (list_requests / list_policies / update_request_status) over the stack. The
        per-book Archiver is built exactly as bootstrap.stack does (a bookUUID-namespaced store)."""
        archiver = Archiver(stack.book_store(uuid), stack.mnembook)
        return PrincipalBook(archiver, channel_id=channel, book_uuid=uuid, key=stack.key_for(uuid))

    request_book = _book("AUTOAPPROVER_REQUEST_CHANNEL", "AUTOAPPROVER_REQUEST_BOOK_UUID")
    policy_book = _book("AUTOAPPROVER_POLICY_CHANNEL", "AUTOAPPROVER_POLICY_BOOK_UUID")
    # The seal-queue / routed / session-log live in durable local .jsonl files beside the process (the
    # AUDITABLE trail stays on-chain: request statuses + policy version trails). AUTOAPPROVER_STATE_DIR
    # defaults beside the cursor.
    from .state import JsonlStateBook
    state = JsonlStateBook(os.environ.get("AUTOAPPROVER_STATE_DIR", "./autoapprover-state"))

    # ---- the live chain/stack collaborators (deploy-time `.live` seam) -----------------------------
    # sr25519 verify with content.principal's canonical contract — verify(address, msg: bytes,
    # sig_hex: str) — the shape content.keydelivery's principal gate calls. The KeyDeliverer implements
    # execute.Deliverer over content.keydelivery + the stack: it seals the book's content key to the
    # requester's VERIFIED principal enc_key and files the (per-recipient sealed) grants yObj into the
    # REQUESTER'S principal book; any gate failure DEFERS to the seal queue.
    def _sr25519_verify(address: str, msg: bytes, sig_hex: str) -> bool:
        try:
            return Keypair(ss58_address=address).verify(msg, bytes.fromhex(sig_hex.removeprefix("0x")))
        except Exception:  # noqa: BLE001 — a bad/unknown signature is simply "not verified"
            return False

    from .live import (CapabilityDeliverer, KeyDeliverer, StackBookGranter,  # type: ignore
                       SubstrateActantGate, SubstrateChainSubmitter, ingest_drain)

    custody_inv = None
    if os.environ.get("AUTOAPPROVER_CUSTODY_BOOK_UUID"):
        custody_inv = stack.conversation_book(os.environ["AUTOAPPROVER_CUSTODY_BOOK_UUID"],
                                              int(os.environ["AUTOAPPROVER_CUSTODY_CHANNEL"]))

    # The B10 role-labelled keyring resolvers for the KeyDeliverer (see `keyring_label_resolvers`). When
    # custody_inv is unset there is no project ledger to read, so grouped writes stay off (flat) until the
    # operator configures the custody book.
    _role_of, _project_uuid_of = keyring_label_resolvers(stack, custody_inv)

    # ---- self-serve stream_capability: the minter + the ACL gate + the sealed deliverer ------------
    # SECURITY: MNEM_CAPABILITY_KEY_HEX is the deployment's INDEX_CAPABILITY_KEY (hex) — the media
    # server's shared verification key. It is loaded ONCE here and lives ONLY inside the CapabilityMinter
    # in THIS process; only minted, scoped, short-lived tokens ever leave (sealed to a verified enc_key).
    # UNSET → the three seams stay None and stream_capability ROUTEs to a human (no crash) — the operator
    # opts in by configuring the key. The ACTANT GATE (SubstrateActantGate) is the hard security wall,
    # re-checked at execution regardless of any decision_policy.
    capability_minter = None
    actant_gate = None
    capability_deliverer = None
    cap_key_hex = os.environ.get("MNEM_CAPABILITY_KEY_HEX")
    if cap_key_hex:
        from index.capability import CapabilityMinter
        capability_minter = CapabilityMinter(bytes.fromhex(cap_key_hex))
        actant_gate = SubstrateActantGate(stack.mnembook)
        capability_deliverer = CapabilityDeliverer(stack, signer, verify=_sr25519_verify)

    # create_book is fulfilled by the SHARED custodian_toolbox registry (the loop uses the same toolbox as
    # the console). The tool runs against a ToolContext carrying the custodian signer + the raw bootstrap
    # `stack` (chain unused — create_book touches only `getattr(ctx.stack, "raw", ctx.stack)`). Keyring +
    # custody coords are the tool's book-creation inputs (same env the StackBookGranter's custody uses).
    from custodian_toolbox import ToolContext
    toolbox_ctx = ToolContext(chain=None, signer=signer, stack=stack)

    router = IntelligenceRouter(state=state, http=_requests_poster(), endpoint=intelligence_endpoint)

    # ---- the custodian's ch1 seating record (what key delivery and restores trust, not PrincipalChannelOf) ----
    import json as _seat_json
    _seat_src = (_seat_json.loads(os.environ["AUTOAPPROVER_SEAT_REGISTRY"])
                 if os.environ.get("AUTOAPPROVER_SEAT_REGISTRY")
                 else _seat_json.loads(os.environ.get("AUTOAPPROVER_RESTORE_DEPLOYMENT") or "{}"))
    seat_registry = {k: _seat_src[k] for k in ("custodian_principal_book", "custodian_principal_channel")
                     if _seat_src.get(k)} or None
    if seat_registry is not None:
        from content.book_id import book_uuid as _canonical_book_uuid
        if seat_registry.get("custodian_principal_book") != _canonical_book_uuid(
                stack.mnembook.genesis_hash(), int(seat_registry.get("custodian_principal_channel") or 0)):
            raise ValueError("AUTOAPPROVER_SEAT_REGISTRY: the ch1 book is not the canonical book of its channel")

    # ---- the RESTORE lane (off unless the intake is configured) ---------------------------------------
    restore_lane = None
    # PER-BOOK KEYRING ONLY: in single-key mode `stack.key_for` returns the one inventory key for EVERY uuid,
    # so a restore would hand that key out labelled as each of the seat's books (and no escrow-home guard runs).
    if keyring_path and os.environ.get("INTAKE_URL") and os.environ.get("INTAKE_CUSTODIAN_TOKEN") \
            and os.environ.get("AUTOAPPROVER_RESTORE_DEPLOYMENT"):
        import json as _json
        import time as _time

        from .requester_binding import BookStatusWriter
        from .restores import IntakeRestoreClient, RestoreLane, SqliteRestoreLedger
        # A recorded decision (`done` / `in_progress` / `rejected`) is acted on only when the signed commit that
        # last wrote the leaf is the custodian's (this loop signs with the custodian key). Never the requester's,
        # never an ingress drain's: they file asks, they do not decide them.
        restore_lane = RestoreLane(
            intake=IntakeRestoreClient(os.environ["INTAKE_URL"], os.environ["INTAKE_CUSTODIAN_TOKEN"]),
            request_book=request_book, chain=stack.mnembook, stack=stack,
            deployment=_json.loads(os.environ["AUTOAPPROVER_RESTORE_DEPLOYMENT"]), signer=signer,
            verify=_sr25519_verify, now=lambda: int(_time.time()),
            relay_secret=os.environ.get("MNEM_RELAY_TOKEN", "").strip(),
            relay_ttl_days=int(os.environ.get("MNEM_RELAY_TOKEN_TTL_DAYS") or 0),
            status_writer=BookStatusWriter(request_book, verify=_sr25519_verify),
            # the console's request tools sign decisions with the toolbox context's `signer` — this same
            # custodian key — so a console approval or decline is a trusted decision; nothing else is
            trusted_status_writers={configurator_addr, signer.ss58_address},
            ledger=SqliteRestoreLedger(cursor_db_path),          # a final decision stays final across restarts
            route=router.route)
    custody_channel = int(os.environ["AUTOAPPROVER_CUSTODY_CHANNEL"]) \
        if os.environ.get("AUTOAPPROVER_CUSTODY_CHANNEL") else None
    # THE REQUESTER BINDING: every auto-executed kind acts FOR the leaf's `requester`, so the loop first
    # proves that address signed the commit that FILED the leaf (the index row's `created_commit`). Trusted
    # filers: the custodian's own key, plus AUTOAPPROVER_TRUSTED_REQUEST_FILERS (comma-separated ss58s — an
    # ingress drain that already enforced `requester == by`). Unproven → routed to a human, never executed.
    trusted_filers = {configurator_addr} | {a.strip() for a in os.environ.get(
        "AUTOAPPROVER_TRUSTED_REQUEST_FILERS", "").split(",") if a.strip()}
    # The row is read from the MASTER index when there is one: a kilai-filed leaf is stamped there by the
    # filer's follow-on projection (`ops/kilai.py`), while this box's local index only ever LOADS that root,
    # with no commit — so its rows for other lanes' filings carry no `created_commit`. The index is only a
    # pointer here: whatever it names is re-verified against the signed commit and the leaf itself.
    shared_index = os.environ.get("MNEM_SHARED_INDEX_URL")
    if shared_index:
        from content.index_sync import IndexReadClient
        _index_reader = IndexReadClient.for_signer(shared_index, signer)   # signed: an index may ask for it

        _row_of = _index_reader.row
    else:
        _row_of = stack.repository.leaf_row
    from .request_lanes import OwnLanes, binding_for
    bind_requester = binding_for(request_book, row_of=_row_of, verify=_sr25519_verify, trusted_filers=trusted_filers)
    # D3: the post office drain over the spool the endpoint writes, so the narrow auto-delivery rule can release
    # a held message. Unset POSTOFFICE_BUCKET → every deliver_message routes to the custodian. The post office's
    # address is the drain's signer (POSTOFFICE_ADDRESS, default this custodian key, which ops/drain-postoffice.py
    # runs as); only a deliver_message it filed is ever auto-approved.
    message_releaser = None
    if os.environ.get("POSTOFFICE_BUCKET"):
        from postoffice.drain import MailDrain
        from postoffice.store import GcsStore
        message_releaser = MailDrain(GcsStore(os.environ["POSTOFFICE_BUCKET"],
                                              prefix=os.environ.get("POSTOFFICE_PREFIX", "postoffice")),
                                     stack, signer, verify=_sr25519_verify, inventory=stack.inventory,
                                     send_verify=_sr25519_verify,
                                     sender_ref_secret=bytes.fromhex(os.environ["POSTOFFICE_SENDER_REF_SECRET"])
                                     if os.environ.get("POSTOFFICE_SENDER_REF_SECRET") else None)
    from bootstrap.correspondence_delivery import ResponseDeliverer
    granter = StackBookGranter(stack, signer, configurator_addr,
                               ch1_channel=(seat_registry or {}).get("custodian_principal_channel"),
                               keyring_path=keyring_path, custody_inventory=custody_inv,
                               registry_path=os.environ.get("AUTOAPPROVER_REGISTRY"))
    executor = Executor(submitter=SubstrateChainSubmitter(stack, signer), granter=granter,
                        state=state, configurator_addr=configurator_addr,
                        deliverer=KeyDeliverer(stack, signer, verify=_sr25519_verify, seat_registry=seat_registry,
                                               role_of=_role_of, project_uuid_of=_project_uuid_of),
                        # a key request's answer names the namespace to its requester alone, in their own book
                        deliver_response=ResponseDeliverer(stack, signer, verify=_sr25519_verify).try_deliver,
                        actant_gate=actant_gate, capability_minter=capability_minter,
                        capability_deliverer=capability_deliverer,
                        toolbox_ctx=toolbox_ctx, keyring_path=keyring_path or "",
                        custody_book_uuid=os.environ.get("AUTOAPPROVER_CUSTODY_BOOK_UUID", ""),
                        custody_channel=custody_channel, bind_requester=bind_requester,
                        restorer=restore_lane,
                        # A3: AUTOAPPROVER_PLACEMENT_DEPLOYMENT is read from this environment only when a namespace
                        # placement runs (`execute.placement_deployment`); a malformed value routes, never stops startup
                        placement_env=os.environ, message_releaser=message_releaser,
                        postoffice_address=os.environ.get("POSTOFFICE_ADDRESS") or signer.ss58_address,
                        # top_up: the requester's free balance, read from the chain at fulfilment; the custodian's
                        # own payment ledger (shared with arann on this host) and the balance it keeps for itself.
                        # Either unset → every automated top_up routes to the custodian.
                        balance_of=lambda address: int(stack.mnembook.free_balance(address)),
                        top_up_ledger=open_ledger(os.environ.get("TOP_UP_LEDGER_PATH")),
                        top_up_floor=_plancks_env("AUTOAPPROVER_TOP_UP_FLOOR"),
                        # self-published profiles: the toolbox's update_whoami settles the leaf through THIS book
                        # (the loop's one writer); the directory is AUTOAPPROVER_PLACEMENT_DEPLOYMENT's
                        request_book=request_book,
                        # the real ch1 for the seal-task note (`--seat-channel`), never a placeholder
                        seat_channel=(seat_registry or {}).get("custodian_principal_channel"))
    # ---- the ADDRESS-KIND lane (docs/directory.md; off unless the intake and a people directory are configured) ----
    address_kind_lane = None
    if os.environ.get("INTAKE_URL") and os.environ.get("INTAKE_CUSTODIAN_TOKEN") and os.environ.get(
            "INTAKE_DEPLOYMENT", os.environ.get("AUTOAPPROVER_DEPLOYMENT_NAME")):
        from custodian_toolbox.address_kind_ask import answer_ask

        from .address_kind import AddressKindLane, IntakeAskClient, address_kind_enabled
        _ak_name = os.environ.get("INTAKE_DEPLOYMENT") or os.environ["AUTOAPPROVER_DEPLOYMENT_NAME"]
        try:                       # the joiners' mailbox and ch1 channels, when the restore deployment names them
            _restore_dep = _seat_json.loads(os.environ.get("AUTOAPPROVER_RESTORE_DEPLOYMENT") or "{}")
        except ValueError:
            _restore_dep = {}

        def _answer_ask(*, asker, addresses):
            from .execute import seat_deployment as _seat_dep
            try:
                dep = _seat_dep(os.environ)           # read each time: arann's directory file appears after boot
            except ValueError:
                dep = None
            if dep is None:
                return {"outcome": "refused", "code": "unavailable"}
            try:      # an operator's own request book widens nobody's reach either, like the shared one
                own_books = [b["channel"] for b in granter.own_request_books()]
            except Exception:  # noqa: BLE001
                return {"outcome": "refused", "code": "unavailable"}
            executor._learn_directory_key(stack, {"directory_databook": dep["directory_databook"]})
            deployment = {**dep, "deployment_name": dep.get("deployment_name") or _ak_name,
                          "genesis": dep.get("genesis") or str(stack.mnembook.genesis_hash())}
            return answer_ask(toolbox_ctx, deployment=deployment, asker=asker, addresses=addresses,
                              exclude_channels=[*own_books, os.environ.get("AUTOAPPROVER_REQUEST_CHANNEL"),
                                                os.environ.get("AUTOAPPROVER_CUSTODY_CHANNEL"),
                                                (seat_registry or {}).get("custodian_principal_channel"),
                                                *[_restore_dep.get(k) for k in ("custodian_request_channel",
                                                                                "custodian_principal_channel")]])

        import time as _ak_time
        address_kind_lane = AddressKindLane(
            intake=IntakeAskClient(os.environ["INTAKE_URL"], os.environ["INTAKE_CUSTODIAN_TOKEN"]),
            answer=_answer_ask, deployment={"deployment_name": _ak_name}, chain=stack.mnembook,
            verify=_sr25519_verify, now=lambda: int(_ak_time.time()),
            enabled=address_kind_enabled(os.environ))
    # ---- the MACHINE-REQUESTS lane and the DEPOSIT PUSH (docs/design/admit-this-address.md §3, §3.6). The machine-requests lane is ON
    # unless `AUTOAPPROVER_MACHINE_REQUESTS=0` (a read-only answer); the push is OFF unless AUTOAPPROVER_MACHINE_PUSH is on, and both need the intake and a people
    # directory, like the address-kind lane above ----
    machine_requests_lane = None
    deposit_push_lane = None
    from .deposit_push import DepositPushLane, machine_push_enabled
    from .machine_requests import IntakeMachineClient, make_machine_requests_lane, machine_requests_enabled
    _mr_on = machine_requests_enabled(os.environ)        # once: a mistyped value is warned about once
    _admit_on = _mr_on or machine_push_enabled(os.environ)
    if _admit_on and not (os.environ.get("INTAKE_URL") and os.environ.get("INTAKE_CUSTODIAN_TOKEN") and os.environ.get(
            "INTAKE_DEPLOYMENT", os.environ.get("AUTOAPPROVER_DEPLOYMENT_NAME"))):
        logging.getLogger("autoapprover").warning(
            "admit-this-address: a switch is on, but INTAKE_URL / INTAKE_CUSTODIAN_TOKEN / the deployment name is not set: off")
    elif _admit_on:
        _mr_name = os.environ.get("INTAKE_DEPLOYMENT") or os.environ["AUTOAPPROVER_DEPLOYMENT_NAME"]

        def _mr_deployment():
            from .execute import seat_deployment as _seat_dep
            try:
                dep = _seat_dep(os.environ)           # read each time: arann's directory file appears after boot
            except ValueError:
                return None
            if dep is None:
                return None
            executor._learn_directory_key(stack, {"directory_databook": dep["directory_databook"]})
            return {**dep, "deployment_name": dep.get("deployment_name") or _mr_name,
                    "genesis": dep.get("genesis") or str(stack.mnembook.genesis_hash())}

        _mr_intake = IntakeMachineClient(os.environ["INTAKE_URL"], os.environ["INTAKE_CUSTODIAN_TOKEN"])
        if _mr_on:
            from custodian_toolbox.machine_requests_ask import answer_ask as _mr_answer_ask

            def _mr_answer(*, asker, deposits, now, cache=None):
                dep = _mr_deployment()
                if dep is None:
                    return {"outcome": "refused", "code": "unavailable"}
                return _mr_answer_ask(toolbox_ctx, deployment=dep, asker=asker, deposits=deposits, now=now,
                                      verify=_sr25519_verify, cache=cache)

            import time as _mr_time
            machine_requests_lane = make_machine_requests_lane(
                os.environ, answer=_mr_answer, signer=signer, toolbox_ctx=toolbox_ctx, chain=stack.mnembook,
                verify=_sr25519_verify, deployment_name=_mr_name, now=lambda: int(_mr_time.time()))
            logging.getLogger("autoapprover").warning("machine-requests lane: on (%s)", _mr_name)
        if machine_push_enabled(os.environ):
            from datetime import datetime as _dp_dt, timezone as _dp_tz

            from custodian_toolbox.machine_deposit_push import push_deposit_notices as _dp_push

            def _dp_run(*, deposits, now, skip=None, limit=None):
                dep = _mr_deployment()
                if dep is None:
                    raise RuntimeError("no deployment")
                return _dp_push(toolbox_ctx, deployment=dep, deposits=deposits, now=now, skip=skip, limit=limit)
            deposit_push_lane = DepositPushLane(
                intake=_mr_intake, push=_dp_run, deployment={"deployment_name": _mr_name},
                now=lambda: _dp_dt.now(_dp_tz.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
            logging.getLogger("autoapprover").warning("deposit push: on (%s)", _mr_name)
    # ---- the MACHINE-LISTENER lane (machine_listeners.py; Actants PR G): OFF unless AUTOAPPROVER_MACHINE_LISTENERS is
    # exactly `execute.MACHINE_LISTENERS_ON`, and only with the intake and the join deployment configured too ----
    # ---- the ADDRESS-INVITE lane (address_invites.py): the same, behind its own switch, `execute.ADDRESS_INVITES_ON` ----
    from .execute import (address_invites_enabled, address_invites_setting, machine_listeners_enabled,
                          machine_listeners_setting)
    machine_listener_lane = address_invite_lane = None
    _ml_on, _ai_on = machine_listeners_enabled(os.environ), address_invites_enabled(os.environ)
    _ml_why, _ai_why = machine_listeners_setting(os.environ), address_invites_setting(os.environ)
    # With the switch off this lane lets nobody in, but still takes back what it gave where the join was declined. The other three
    # settings are what it needs for that: turn the lane off by its switch, and leave them
    _ai_built = _ai_on or all(os.environ.get(k) for k in ("INTAKE_URL", "INTAKE_CUSTODIAN_TOKEN",
                                                        "AUTOAPPROVER_MACHINE_LISTENER_DEPLOYMENT"))
    if _ai_built and not (_ml_on or _ai_on):
        try:
            _named = _seat_json.loads(os.environ["AUTOAPPROVER_MACHINE_LISTENER_DEPLOYMENT"])
        except ValueError:
            _named = None
        _named = _named.get("deployment_name") if isinstance(_named, dict) else None
        if not (isinstance(_named, str) and _named):    # both switches are off: a bad setting does not keep the service from starting
            _ai_built = False
            _ai_why += ("; AUTOAPPROVER_MACHINE_LISTENER_DEPLOYMENT is not usable, so nothing it gave before is taken back "
                        "either")
    if _ml_on or _ai_built:
        _ml_missing = [k for k in ("INTAKE_URL", "INTAKE_CUSTODIAN_TOKEN", "AUTOAPPROVER_MACHINE_LISTENER_DEPLOYMENT")
                       if not os.environ.get(k)]
        if _ml_missing:
            _off = f"off: the flag is set, but {', '.join(_ml_missing)} is not, so no join is read"
            _ml_why, _ai_why = _off if _ml_on else _ml_why, _off if _ai_on else _ai_why
        else:
            from custodian_toolbox import dispatch as _ml_dispatch
            from custodian_toolbox.livestack import LiveStack
            from mnembook.cloud_chain import CloudChain

            from .address_invites import AddressInviteLane
            from .machine_listeners import (IntakeJoinClient, IntakeListenerLedger, MachineListenerLane,
                                            SqliteListenerLedger)
            # the join deployment, as arann and the console hand it to join_accept (rpc, genesis, media, index_url,
            # deployment_name, custodian_principal_book/channel, custodian_request_book/channel, directory_databook)
            _ml_dep = _seat_json.loads(os.environ["AUTOAPPROVER_MACHINE_LISTENER_DEPLOYMENT"])
            # THE SEAT'S HAND: the custodian key for the custodian's acts; sudo is PARKED (never this key), and the
            # seat's own sudo hand is `NO_SUDO` besides (`join_accept` with `listener_only` / `auto_seat`): no sudo act is signed
            _ml_ctx = ToolContext(chain=CloudChain(stack.mnembook), signer=signer,
                                  stack=LiveStack(stack, signer, index_url=_ml_dep.get("index_url") or ""),
                                  sudo_parked=True)

            def _seat_by(tool_name):
                return lambda **kw: _ml_dispatch(tool_name, _ml_ctx, {
                    **kw, "deployment": _ml_dep, "custodian": configurator_addr, "verify": _sr25519_verify})
            _ml_intake = IntakeJoinClient(os.environ["INTAKE_URL"], os.environ["INTAKE_CUSTODIAN_TOKEN"])
            if _ml_on:
                machine_listener_lane = MachineListenerLane(
                    intake=_ml_intake, seat=_seat_by("seat_machine_listener"), deployment_name=_ml_dep["deployment_name"],
                    enabled=True, ledger=IntakeListenerLedger(_ml_intake, _ml_dep["deployment_name"],
                                                              older=SqliteListenerLedger(cursor_db_path)))
            if _ai_built:
                address_invite_lane = AddressInviteLane(
                    intake=_ml_intake, seat=_seat_by("seat_invited_address"),
                    undo=lambda **kw: _ml_dispatch("undo_declined_address", _ml_ctx, {**kw, "deployment": _ml_dep}),
                    deployment_name=_ml_dep["deployment_name"],
                    enabled=_ai_on)
    logging.getLogger("autoapprover").warning("machine listener rule: %s", _ml_why)
    logging.getLogger("autoapprover").warning("address invite rule: %s", _ai_why)
    # ---- the DELEGATED-ASKS lane (delegated_asks.py; ST3): OFF unless MNEM_DELEGATED_ASKS is exactly `1` (live) or
    # `dry-run`. The live readers (the rules from the policy book, the deposits from the intake, the directory facts) and
    # the approval path are NOT wired here (`delegated_readers.py` holds the W4 readers, un-injected until the person
    # settles the open questions in the PR): with the flag on, every tick says so as an error and approves nothing, so
    # the ask waits for the custodian exactly as with the flag off. The flag is read in ONE place, `lane_for_app` ----
    from .delegated_asks import delegated_asks_setting, lane_for_app
    logging.getLogger("autoapprover").warning("delegated asks: %s", delegated_asks_setting(os.environ))
    delegated_asks_lane = lane_for_app(os.environ, cursor_db_path)
    # ---- the AGENT-NOTES lane (agent_notes.py; WK6): OFF unless MNEM_AGENT_NOTES is exactly `1` (live) or `dry-run`. The live
    # readers (the pending messages, the shared namespace), the router (`route_message` with one long-lived FileDailyCap) and the
    # close are NOT wired in this row: with the flag on, every tick says so as an error and routes nothing ----
    from .agent_notes import SqliteNoteLedger, agent_notes_mode, agent_notes_setting
    from .agent_notes import lane_from_env as _agent_notes_lane_from_env
    logging.getLogger("autoapprover").warning("agent notes: %s", agent_notes_setting(os.environ))
    agent_notes_lane = _agent_notes_lane_from_env(
        os.environ, ledger=SqliteNoteLedger(cursor_db_path) if agent_notes_mode(os.environ) != "off" else None)
    # ---- the ARCHIVE-ENTRY sync (archive_sync.py): OFF unless AUTOAPPROVER_ARCHIVE_SYNC_SECONDS is set ----
    from custodian_toolbox import dispatch as _dispatch_tool

    from .archive_sync import archive_sync_lane_from_env
    archive_sync_lane, _sync_why = archive_sync_lane_from_env(os.environ, seat_registry, _dispatch_tool, toolbox_ctx)
    # WARNING so it shows under uvicorn (which leaves the root logger at WARNING): the person must see it is on or off
    logging.getLogger("autoapprover").warning("archive-entry sync: %s", _sync_why)
    # ---- the SEAT-TERMS lane (seat_terms.py; seat-expiry X3): on unless AUTOAPPROVER_SEAT_TERMS is 0/false/off/no, and
    # only with arann's one-writer lock (MNEM_ONE_WRITER_LOCK) and the ch1 seating record. It reads the people
    # directory each cycle (arann's directory file appears after boot: no directory, no terms) ----
    from custodian_toolbox import one_writer as _one_writer

    from .seat_terms import SeatTermsLane, SqliteSeatTermsLedger, now_iso, seat_terms_enabled
    _st_lock_path = _one_writer.configured(os.environ)
    _st_name = os.environ.get("INTAKE_DEPLOYMENT") or os.environ.get("AUTOAPPROVER_DEPLOYMENT_NAME") or ""
    _st_missing = [k for k, v in (("MNEM_ONE_WRITER_LOCK", _st_lock_path),
                                  ("AUTOAPPROVER_SEAT_REGISTRY", seat_registry),
                                  ("AUTOAPPROVER_REQUEST_CHANNEL", os.environ.get("AUTOAPPROVER_REQUEST_CHANNEL")),
                                  ("INTAKE_DEPLOYMENT", _st_name)) if not v]
    if not seat_terms_enabled(os.environ):
        _st_on, _st_why = False, "off (AUTOAPPROVER_SEAT_TERMS turns it off)"
    elif _st_missing:
        _st_on, _st_why = False, f"off: {', '.join(_st_missing)} is not set, so no seat is ever removed here"
    else:
        _st_on, _st_why = True, ("on: each due term's expire_seat runs under arann's one-writer lock; the "
                                 "custodian's stop switch pauses it")
    from custodian_toolbox import dispatch as _st_dispatch

    def _st_deployment():
        from .execute import seat_deployment as _seat_dep
        dep = _seat_dep(os.environ)              # each cycle: arann's directory file appears after boot
        if dep is None:
            return None
        executor._learn_directory_key(stack, {"directory_databook": dep["directory_databook"]})
        return {**dep, "deployment_name": dep.get("deployment_name") or _st_name,
                "genesis": dep.get("genesis") or str(stack.mnembook.genesis_hash()),
                "custodian_principal_book": seat_registry["custodian_principal_book"],
                "custodian_principal_channel": int(seat_registry["custodian_principal_channel"]),
                "custodian_request_channel": int(os.environ["AUTOAPPROVER_REQUEST_CHANNEL"])}

    def _st_read_terms():
        from content.seat_terms import read_terms
        from custodian_toolbox.tools import key_cleanup as _st_kt
        dep = _st_deployment()
        return [] if dep is None else read_terms(_st_kt._directory(stack, dep)[0])

    # THE SWEEP'S HAND: the custodian key (the namespaces' configurator), as the machine-listener lane's; sudo is PARKED
    _st_ctx: list = []                          # made on first use: an off lane builds nothing

    def _st_expire(*, address, channel, version):
        dep = _st_deployment()
        if dep is None:
            return {"status": "failed", "reason": "the people directory is not there yet"}
        if not _st_ctx:
            from custodian_toolbox.livestack import LiveStack as _StLiveStack
            from mnembook.cloud_chain import CloudChain as _StCloudChain
            _st_ctx.append(ToolContext(chain=_StCloudChain(stack.mnembook), signer=signer,
                                       stack=_StLiveStack(stack, signer,
                                                          index_url=os.environ.get("MNEM_SHARED_INDEX_URL") or ""),
                                       sudo_parked=True))
        return _st_dispatch("expire_seat", _st_ctx[0], {
            "address": address, "channel": channel, "version": version, "deployment": dep, "now": now_iso(),
            "inventory_book_uuid": os.environ.get("AUTOAPPROVER_CUSTODY_BOOK_UUID") or None,
            "inventory_channel": custody_channel})

    seat_terms_lane = SeatTermsLane(read_terms=_st_read_terms, expire=_st_expire, now=now_iso,
                                    lock=lambda: _one_writer.one_writer(_st_lock_path, wait=0),
                                    enabled=_st_on, why=_st_why, ledger=SqliteSeatTermsLedger(cursor_db_path))
    logging.getLogger("autoapprover").warning("seat-terms lane: %s", _st_why)
    processor = RequestProcessor(request_book=request_book, policy_book=policy_book,
                                 executor=executor, router=router,
                                 cursor_store=SqliteCursorStore(cursor_db_path),
                                 state=state, signer=signer, now=_today, drain=ingest_drain(stack),
                                 restore_drain=restore_lane.drain if restore_lane else None,
                                 address_kind_drain=address_kind_lane.drain if address_kind_lane else None,
                                 machine_requests_drain=machine_requests_lane.drain if machine_requests_lane else None,
                                 deposit_push_drain=deposit_push_lane.drain if deposit_push_lane else None,
                                 archive_sync_drain=archive_sync_lane.drain if archive_sync_lane else None,
                                 machine_listener_drain=machine_listener_lane.drain if machine_listener_lane else None,
                                 address_invite_drain=address_invite_lane.drain if address_invite_lane else None,
                                 seat_terms_drain=seat_terms_lane.drain,
                                 delegated_asks_drain=delegated_asks_lane.drain if delegated_asks_lane else None,
                                 agent_notes_drain=agent_notes_lane.drain if agent_notes_lane else None,
                                 # each operator's own request book: the list the grants refuse by is the list it reads
                                 more_lanes=OwnLanes(books=granter.own_request_books, open_book=_open, stack=stack,
                                                     shared=executor, row_of=_row_of, verify=_sr25519_verify,
                                                     custodian=configurator_addr, cursor_db_path=cursor_db_path,
                                                     # a hosted archive's service key reads them at most
                                                     may_write=lambda ch: signer.ss58_address in
                                                     stack.mnembook.channel_actants(ch),
                                                     keyring_path=keyring_path),
                                 requester_ids_for=restore_lane.requester_ids_for() if restore_lane else None)
    return create_app(processor, state, SqliteCursorStore(cursor_db_path), seat_terms=seat_terms_lane,
                      seat_terms_why=_st_why, toolbox_token=os.environ.get("TOOLBOX_TOKEN") or None)


def _today() -> str:  # pragma: no cover — trivial live clock
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).date().isoformat()


def _requests_poster():  # pragma: no cover — live-only
    """A live HttpPoster backed by `requests.post` (the `live` extra)."""
    import requests

    class RequestsPoster:
        def post(self, url: str, json: dict):
            return requests.post(url, json=json, timeout=10)

    return RequestsPoster()
