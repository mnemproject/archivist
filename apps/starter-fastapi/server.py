"""starter-fastapi — the canonical minimal mnem app deployable.

A new app created via `ops/app.py create` (fork a bootstrap template → code book) starts as THIS: a tiny,
self-contained FastAPI service that a custodian's rebuilder can `gcloud run deploy --source .` unchanged, so
the app is REACHABLE from the moment its host is mapped (`publish_application`) — the owner then git-pushes
real behaviour into the code book over the top. Keeping the starter runnable end-to-end (build → deploy →
200 on `/` and `/healthz`) is what makes "create an app" produce something that actually serves, instead of
an empty code book that 502s until the owner writes a server (the loops code-book gap, gh#143).

`/` and `/healthz` have NO chain deps, no secrets, no state — just the HTTP shape Cloud Run needs, so the
starter boots on `fastapi` + `uvicorn` alone. Config is read from the environment so the same image runs
locally (`uvicorn server:app`) and on Cloud Run (which injects $PORT):
  APP_NAME       — display name shown on `/` (default "mnem app")
  APP_OWNER      — the owner ss58, informational (default "")

To keep what the service makes, use `book.py`: `from book import book; book.save("report.json", data)`. On an
archive that gives services a key of their own, a service deployed from a code book has its key and data book already.

It ALSO ships a WORKING REFERENCE for the write discipline of an app with many small writes:
the fast-ACK windowed session-write (NEVER a synchronous inline anchor — the loops 37 s-signup bug). The
pure logic is `session_write.GuestbookService`; the routes below (`POST /notes`, `GET /notes`,
`POST /handle`, `POST /commit-window`) wire it to a data book + Cloud Tasks. That wiring needs the mnem
service wheels + chain config, so it is imported LAZILY and returns 503 until an author wires it (uncomment
the Dockerfile's bundled-wheels block, add `substrate-interface` + `google-cloud-tasks` to requirements,
set the STARTER_* env below, and run `ops/provision-session-write.sh`). The starter stays chain-free by
default; this is the recipe an author copies, not a baked dependency. Env the reference reads when wired:
  MNEM_RPC / MNEM_INDEX_URL / MNEM_MEDIA / MNEM_KEYRING_PATH / MNEM_RUNTIME_MNEMONIC
  STARTER_DATA_BOOK / STARTER_DATA_CHANNEL / STARTER_CONTENT_BUCKET
  GCP_PROJECT / GCP_REGION / STARTER_TASKS_QUEUE / STARTER_COMMIT_URL / STARTER_COMMIT_SECRET
"""
from __future__ import annotations

import os
import threading
import time

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

APP_NAME = os.environ.get("APP_NAME", "mnem app")
APP_OWNER = os.environ.get("APP_OWNER", "")

app = FastAPI(title=APP_NAME, version="1")


@app.get("/healthz")
def healthz() -> dict:
    """Liveness probe — a green /healthz means the image built and the process is up (NOT that any app
    behaviour exists yet; the owner adds that by pushing to the code book)."""
    return {"status": "ok"}


@app.get("/")
def index() -> dict:
    return {
        "app": APP_NAME,
        "owner": APP_OWNER,
        "message": f"{APP_NAME} is live. This is the mnem FastAPI starter — push your code to the app's "
                   f"code book to replace it.",
    }


# =====================================================================================================
# The fast-ACK windowed session-write REFERENCE (docs/app-session-write-pattern.md;
# skills/mnem-app-data-modeling §5). The write LOGIC is chain-free + unit-tested in session_write.py;
# THIS half is the GCP/chain wiring an author copies. All heavy imports (content.*, bootstrap.*,
# substrate, google.cloud) are LAZY (inside functions) so the starter still boots on fastapi+uvicorn
# alone — an unwired app just 503s these routes, and `/` / `/healthz` never depend on the chain.
# =====================================================================================================

# Built ONCE per process behind `_LOCK` (rebuilding the stack per request is seconds of latency). The
# request path (chain-free session staging) and reads run LOCK-FREE on the cached objects; the COMMITTER
# builds its OWN fresh stack per call (an idle chain websocket dies).
_LOCK = threading.Lock()
_STATE: dict = {}


def _env(name, default=None):
    return os.environ.get(name, default)


def _now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _post_json(url, body):
    import json
    import urllib.request
    req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                 headers={"content-type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:  # noqa: S310 — deployment index URL
            return r.status, json.loads(r.read() or b"{}")
    except Exception as e:  # noqa: BLE001
        return getattr(e, "code", 0), {"detail": str(e)}


def _get_json(url, headers=None):
    import json
    import urllib.request
    try:
        req = urllib.request.Request(url, headers=headers or {})
        with urllib.request.urlopen(req, timeout=30) as r:  # noqa: S310 — deployment index URL
            return r.status, json.loads(r.read() or b"{}")
    except Exception as e:  # noqa: BLE001
        return getattr(e, "code", 0), {"detail": str(e)}


def _make_index_query(index_base: str, signer=None):
    """THE READ PATH the starter's page read takes: one GET of the index's yType query.

    `GET /books/{book_uuid}/list?ytype=…&limit=…&order=desc` is "this BOOK's entries of that yType,
    newest first, spanning every shard folder" — ONE round trip, O(page), whatever the shard depth and
    however long the app has been running. The alternative an author reaches for by instinct — walking
    down `/notes/<YYYY>/<MM>/<DD>/` with one `list(folder)` per folder — is a WALK, and it hides
    because each of its calls looks like an ordinary read (~273 listings a day on a live feed of this
    shape). It does not even go through the index: the default `reader` is the `TreeBook`, so the walk
    reads the tree directly and the index's projection is never consulted. Do not write that — this is
    what `session_write.GuestbookService(index_query=…)` is for.

    Signed by `signer` (the runtime's key, a reader of the book): an index run with `INDEX_REQUIRE_LIST_AUTH`
    answers nobody else. Without a signer the query goes unsigned.
    Raises on a non-200 rather than returning an empty page: a read that quietly answers "no notes" is
    the failure mode this whole read path exists to stop shipping."""
    import urllib.parse

    def index_query(*, book: str, ytype: str, limit: int, order: str = "desc"):
        q = urllib.parse.urlencode({"ytype": ytype, "limit": int(limit), "order": order})
        url = f"{index_base.rstrip('/')}/books/{urllib.parse.quote(book)}/list?{q}"
        headers = None
        if signer is not None:
            import secrets

            from content.reqauth import list_request_headers, signer_delegate
            headers = list_request_headers(signer.ss58_address, signer_delegate(signer), book, route="list",
                                           now=int(time.time()), nonce=secrets.token_hex(8))
        status, body = _get_json(url, headers)
        if status != 200:
            raise RuntimeError(f"index ytype query failed ({status}): {body.get('detail')}")
        return body.get("entries") or []

    return index_query


def _cloud_tasks(*, project: str, region: str, queue: str, secret: str):
    """The durable trigger is `content.app_session.CloudTasksClient` — the LIBRARY'S, not a copy.

    This file held its own twenty-five-line version, which was right when it was the only one. OAR's
    write lanes now need the same client, and two copies of a trigger is two places for the named-
    task contract to drift — so it moved next to `TimerTaskClient` and `InMemoryTaskClient`, which
    is where the `TaskClient` protocol already lives. A starter app is copied wholesale, so what it
    demonstrates should be the import, not the re-implementation."""
    from content.app_session import CloudTasksClient

    return CloudTasksClient(project=project, region=region, queue=queue, secret=secret)


def _verify_committer(request: Request) -> None:
    """Gate /commit-window on a PUBLIC Cloud Run service via a SHARED SECRET in a custom header (the
    write routes must stay public; Cloud Run IAM auth is service-level all-or-nothing). Fail-closed once
    STARTER_COMMIT_SECRET is set; open only when it isn't (dev). Harm surface is tiny even if leaked —
    the committer only anchors actions ALREADY staged in the runtime-write-gated scratch, and is
    idempotent — but the secret stops casual abuse (spurious chain anchors)."""
    import hmac
    want = _env("STARTER_COMMIT_SECRET")
    if not want:
        return
    got = request.headers.get("x-commit-secret", "")
    if not (got and hmac.compare_digest(got, want)):
        raise HTTPException(status_code=403, detail="committer requires the commit secret")


def _new_stack():
    """Build a content stack + data book + runtime signer over a FRESH `SubstrateInterface`. Returns
    `(stack, book, ring, kp)`. Callers: `_boot` (once, cached — its conn is used only for the boot root
    read); the COMMITTER (fresh per invocation — an idle websocket dies). Raises 503 when the runtime
    isn't fully configured OR the mnem service wheels aren't installed (the default starter)."""
    try:
        from bootstrap.plan import default_config
        from bootstrap.stack import build_stack
        from content.gateway_backend import HttpGatewayBackend, make_gateway_mint, make_gateway_put
        from content.keyring import KeyRing
        from substrateinterface import Keypair, SubstrateInterface
    except ImportError as e:  # the default starter ships no chain wheels — this is the "not wired" state
        raise HTTPException(status_code=503, detail=f"session-write not wired (mnem wheels absent): {e}")
    import secrets as _sec

    rpc, index, media = _env("MNEM_RPC"), _env("MNEM_INDEX_URL"), _env("MNEM_MEDIA")
    keyring_path, mnem = _env("MNEM_KEYRING_PATH"), _env("MNEM_RUNTIME_MNEMONIC")
    data_book, data_ch = _env("STARTER_DATA_BOOK"), _env("STARTER_DATA_CHANNEL")
    if not (rpc and index and media and keyring_path and mnem and data_book and data_ch
            and _env("STARTER_CONTENT_BUCKET")):
        raise HTTPException(status_code=503, detail="session-write runtime not fully configured")
    kp = Keypair.create_from_mnemonic(mnem, ss58_format=42)
    si = SubstrateInterface(url=rpc)
    r3 = dict(requester=kp.ss58_address, chain_sign=lambda m: kp.sign(m).hex(),
              now=lambda: int(time.time()), nonce=lambda: _sec.token_hex(8), post_json=_post_json)
    mint = make_gateway_mint(index_base=index, **r3)
    put = make_gateway_put(index_base=index, **r3)
    cfg = default_config("local", storage_dir="/tmp/starter-scratch", index_db_path="/tmp/starter-index.db",
                         inventory_channel_id=int(data_ch), inventory_book_uuid=data_book)
    ring = KeyRing.load(keyring_path)
    stack = build_stack(cfg, chain_client=si, keyring=ring,
                        content_backend_factory=lambda bu: HttpGatewayBackend(media, bu, mint, put=put))
    return stack, stack.book_for(data_book), ring, kp


def _tasks():
    project, region = _env("GCP_PROJECT"), _env("GCP_REGION")
    queue, secret = _env("STARTER_TASKS_QUEUE"), _env("STARTER_COMMIT_SECRET")
    if not (project and region and queue and secret):
        raise HTTPException(status_code=503, detail="Cloud Tasks not configured (queue/region/secret)")
    return _cloud_tasks(project=project, region=region, queue=queue, secret=secret)


def _boot() -> dict:
    """Build the serving stack + session store + GuestbookService ONCE per process (behind `_LOCK`);
    cache in `_STATE`. Never caches a failure. The page read goes to the INDEX (one yType query —
    `_make_index_query`); only the per-leaf fetch-by-kuri goes through the book. Staging is chain-free;
    the committer builds its own fresh connection — so the cached socket going idle is harmless."""
    if _STATE.get("ready"):
        return _STATE
    with _LOCK:
        if _STATE.get("ready"):
            return _STATE
        try:
            import session_write
            from content.app_session import ObjectSessionStore
            from content.cloud_store import GcsObjectStoreClient
        except ImportError as e:  # the default starter ships no chain wheels — the "not wired" state
            raise HTTPException(status_code=503,
                                detail=f"session-write not wired (mnem wheels absent): {e}")
        bucket = _env("STARTER_CONTENT_BUCKET")
        stack, book, ring, kp = _new_stack()
        book.resume()  # load the anchored root so reads see committed notes (no-op on an empty book)
        store = ObjectSessionStore(GcsObjectStoreClient(bucket), prefix=f"starter/{book.book_uuid}/")
        commit_url = _env("STARTER_COMMIT_URL") or "http://localhost:8080/commit-window"
        svc = session_write.GuestbookService(
            book=book, key=ring.key_for(book.book_uuid), session_store=store,
            tasks=_tasks(), commit_url=commit_url,
            # THE SERVING READ PATH: one index yType query per page, and `require_index` so a future
            # edit that drops it FAILS LOUDLY instead of silently degrading the read into a folder
            # descent (a walk built out of index queries — see `_make_index_query`).
            index_query=_make_index_query(_env("MNEM_INDEX_URL"), kp), require_index=True)
        _STATE.update(ready=True, store=store, svc=svc)
    return _STATE


def _handle_refusal(exc: Exception) -> JSONResponse:
    """The ONE place a handle-gate refusal becomes a status, because the pair kept getting split.

    `HandleTaken` and `HandleUnconfirmed` are siblings on purpose — one says the gate answered and
    the answer was no, the other says the gate could not be read — and they need OPPOSITE things
    from the person: pick another name, or send the same one again. Mapping them at each route put
    the second arm at one site and not the other, so the route marked *defensive — a variant might*
    would have met exactly the variant it anticipates and answered a 500 with a traceback.

    A starter app is copied, so the shape is copied too. One mapping, called twice."""
    import session_write

    if isinstance(exc, session_write.HandleUnconfirmed):
        # 503, NOT 409. The gate could not be read, so nothing is known about who holds this name —
        # and 409 would tell the person to pick another one, permanently, over a passing fault.
        return JSONResponse({"ok": False, "error": "could not confirm the handle — try again"},
                            status_code=503)
    if not isinstance(exc, session_write.HandleTaken):
        # **NO FALL-THROUGH, because a fall-through here would be this whole change relocated.** This
        # function is now the extension point: add a third sibling later, forget its branch, and the
        # one place whose job is giving a refusal the right sentence would answer a confident wrong
        # one. Raising costs a line and makes the omission loud.
        raise exc
    return JSONResponse({"ok": False, "error": f"@{exc} is taken"}, status_code=409)


@app.post("/notes")
def post_note(body: dict = Body(...)) -> JSONResponse:
    """Fast-ACK windowed write: validate → stage the append-only note record + schedule the window
    commit → ACK (~ms, NO chain anchor on this path). Blank handle/text → 400."""
    st = _boot()                 # 503s if the reference isn't wired (no wheels / config)
    import session_write          # safe now — _boot proved the wheels are present
    try:
        out = st["svc"].post_note((body or {}).get("handle") or "", (body or {}).get("text") or "")
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    except (session_write.HandleTaken, session_write.HandleUnconfirmed) as e:
        return _handle_refusal(e)      # defensive — post_note doesn't claim, but a variant might
    return JSONResponse(out)


@app.get("/notes")
def get_notes(limit: int = 50) -> JSONResponse:
    """Overlay read: anchored notes ∪ the open window's pending posts, so a just-posted note is visible
    from second 0 (batching invisible)."""
    return JSONResponse({"notes": _boot()["svc"].list_notes(limit=limit)})


@app.post("/handle")
def claim_handle(body: dict = Body(...)) -> JSONResponse:
    """Uniqueness WITHOUT an inline anchor: an atomic create-only claim on the session scratch
    (`store.put_new`) — first-writer-wins at storage speed, no chain round-trip. Taken → 409; a gate
    that could not be READ → 503, which is a retry rather than a verdict (see `_handle_refusal`)."""
    st = _boot()                 # 503s if the reference isn't wired (no wheels / config)
    import session_write          # safe now — _boot proved the wheels are present
    handle = (body or {}).get("handle") or ""
    owner = (body or {}).get("owner") or ""
    try:
        st["svc"].claim_handle(handle, owner)
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    except (session_write.HandleTaken, session_write.HandleUnconfirmed) as e:
        return _handle_refusal(e)
    return JSONResponse({"ok": True, "handle": handle.strip().lstrip("@")})


@app.post("/commit-window")
def commit_window_endpoint(request: Request, payload: dict = Body(None)) -> dict:
    """The window committer a Cloud Task fires — anchors ONE closed window's batch of staged notes in
    ONE commit (`bootstrap.session_commit.commit_window`). Secret-gated (see `_verify_committer`);
    idempotent + re-drivable (the queue's retry IS the recovery). The task carries `{book, w}` in the
    JSON body. Sync so FastAPI threadpools the multi-second anchor off the event loop that serves posts."""
    _verify_committer(request)
    w = int((payload or {}).get("w", -1))
    if w < 0:
        raise HTTPException(status_code=400, detail="w (window) required")
    store = _boot()["store"]              # the GCS session store (stateless — safe to reuse); 503s if unwired
    from bootstrap.session_commit import commit_window
    stack, bk, _ring, kp = _new_stack()   # FRESH chain connection — the cached one goes idle-stale
    try:
        return commit_window(stack, bk.book_uuid, bk.channel_id, w, store=store, signer=kp,
                             committed_at=_now_iso())
    except Exception as e:  # noqa: BLE001 — only a busy window is answered here; the rest re-raise
        if not getattr(e, "busy", False):
            raise
        # `session_commit.WindowBusy`: another committer holds this window's `.committing` lease. 503 so
        # the queue retries into the `.committed` no-op — not an error, so nothing is logged as one.
        return JSONResponse({"ok": False, "busy": True, "error": str(e)}, status_code=503)
