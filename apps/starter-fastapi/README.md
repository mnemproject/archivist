# starter-fastapi — the canonical mnem app starter

The minimal deployable a new mnem application begins as: a tiny FastAPI service a custodian's rebuilder can
`gcloud run deploy --source .` **unchanged**, so `create_app` produces something that actually serves the
moment its host is mapped — not an empty code book that 502s until the owner writes a server (the loops
code-book gap, gh#143).

## Files
- `server.py` — FastAPI app: `/` and `/healthz` (name/owner from `APP_NAME` / `APP_OWNER` env, no chain
  deps), **plus** the wired fast-ACK windowed-write routes (`POST /notes`, `GET /notes`, `POST /handle`,
  `POST /commit-window`). The chain imports are LAZY, so the app still boots on `fastapi`+`uvicorn` alone
  and the write routes 503 until an author wires them (see below).
- `book.py`: **`book.save("report.json", data)`**, the one call that keeps what a service makes, in its own data book. The
  archive mounts the service's key and book card when it deploys it from a code book, so there is nothing to set.
- `session_write.py` — the **fast-ACK windowed session-write REFERENCE** (`GuestbookService`): the one
  write discipline every databook-writing mnem app must copy. Pure logic (no chain/GCP), unit-tested.
- `requirements.txt` — `fastapi` + `uvicorn[standard]`, and the public `mnem-core` release (pinned by hash) that `book.py`
  needs. An app that saves nothing can drop that line and `book.py`.
- `Dockerfile` — `uvicorn server:app --port $PORT` (Cloud Run injects `$PORT`). Carries a commented,
  ready-to-uncomment block for installing bundled mnem service wheels **cache-safely** — the mnem wheels
  are pinned `0.0.1` forever, so a plain `pip install --find-links` can ship a stale layer; the block pairs
  the rebuilder's per-push cache-bust stamp with `pip install --force-reinstall --no-deps`.
- `constraints.txt`: the exact version of every package, so a rebuild of the same code gets the same ones.
- `test_book.py`: names, and what `book.py` says without a key.
- `test_server.py` — proves build → 200 on `/` and `/healthz`, AND that the windowed-write reference
  works: a write acks with no anchor, a read overlays pending, the committer anchors the batch, and the
  uniqueness claim is create-only (not an inline anchor).

## How it's used (custodian fulfilling a `create_app` request)
1. **Seed the bootstrap template once** (`ops/app.py setup-template`) — the fork source. This starter is the
   deployable the template carries.
2. **Mint the runtime identity** (custodian-held): a fresh sr25519 key → `stack.provision_agent(addr,
   sudo_signer=…, fund_amount=…)` (fund + scribe + custodian).
3. **`ops/app.py create --app-id <name> --owner <ss58> --runtime-address <minted> …`** — forks the template
   into the app's code book + a data book, registers the app. Env: `APP_SHARED_INDEX_ENDPOINT`,
   `APP_SHARED_MEDIA_ENDPOINT`, `APP_DEFAULT_DOMAIN`.
4. The owner git-pushes real behaviour into the code book over this starter; the custodian
   `publish_application`s the host (paid, human-gated).

## Local run
```
pip install -r requirements.txt
uvicorn server:app --reload
# GET / and GET /healthz -> 200
pytest test_server.py
```

## The default write path — 18-second group-commit sessions (SHOWN HERE, not just described)

A databook-writing app (user-driven state: check-ins, accounts, records) adopts the **session-write
pattern** ([docs/app-session-write-pattern.md](../../docs/app-session-write-pattern.md)) as its
default Layer-3 write discipline — NEVER a synchronous inline anchor (a 30 s+ chain round-trip on the
request path — the loops 37 s-signup bug). This starter **demonstrates** it in `session_write.py` +
`server.py`, so you copy a working example, not a paragraph. The starter stays chain-free until you
wire it (uncomment the Dockerfile wheels block + set the `STARTER_*` env), so it is the recipe, not a
baked dependency:

1. **Request path** (~100–200 ms, no chain, no lock) — `GuestbookService.post_note` / `POST /notes`:
   authenticate → validate + seal the leaf + pin everything now → `content.app_session.
   record_and_schedule(store, tasks, book_uuid=…, window=window_id(now), …)` — ack ONLY after that
   returns (recorded AND the window commit task scheduled, never one without the other).
2. **The committer** — `POST /commit-window` (secret-gated; a Cloud Task fires it at window close)
   calls `bootstrap.session_commit.commit_window(stack, book, channel, w, store=…, signer=runtime_kp,
   committed_at=now_iso)`. Idempotent + re-drivable: the task queue's retry IS the recovery.
3. **Reads** — `GuestbookService.list_notes` / `GET /notes`: **ONE index yType query** for the anchored
   page (`GET /books/{book_uuid}/list?ytype=…&order=desc` — this book's entries of that type across
   every shard folder, newest first, `cursor` to page), then one fetch-by-kuri per returned leaf,
   overlaid with the open window (`content.app_session.overlay`) — read-your-write, batching invisible.
   **Do NOT descend the shard folders** (`/notes/<YYYY>/<MM>/<DD>/`, one `list(folder)` per folder): a
   per-folder descent is a WALK, and it hides because each of its calls LOOKS like a read of the same
   kind. It is not an index query — the default `reader` is the `TreeBook`, so a descent reads the TREE
   (`reader.list`), which is why counting index queries alone never caught it. Measured on the module's
   own 30-day fixture, and pinned by the round-trip test: `limit=50` costs 34 listings against the
   query's 1, and fetches nothing by kuri — the listings hand it the leaves, which is why a budget
   counting by-kuri fetches never saw it. The seam is
   `GuestbookService(index_query=…)`; a serving app also passes `require_index=True` so a missing
   index fails loudly instead of degrading into the descent (`server.py._make_index_query`).
4. **Uniqueness WITHOUT an inline anchor** — `GuestbookService.claim_handle` / `POST /handle`: an
   atomic create-only claim on the session scratch (`store.put_new` → GCS `if_generation_match=0`),
   first-writer-wins at storage speed. A unique @handle/email never needs a chain round-trip.
5. **Provision once**: `ops/provision-session-write.sh <project> <region> <app> <deployment>
   <commit-url>` — the Cloud Tasks queue, the daily janitor, the born-ephemeral `sessions/` TTL
   (≥ the retry horizon), the invoker binding.

Codebooks are EXEMPT (single-author kilai pushes, unchanged); low-write databooks may skip too —
sessions are mandatory only where parallel user requests drive writes.
