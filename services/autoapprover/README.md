# mnem-autoapprover — custodian request-loop auto-approver (local service)

A **local service the custodian runs on their own machine** — alongside the local lookup-path index +
media server and the chain-watcher — that runs the custodian request-loop cycle on an HTTP trigger. It
is the standing, **headless** form of the `mnem-request-loop`: instead of a human agent walking pending
requests, this service fulfils the ones the operator has **already signed for in advance** via
`decision_policy` allow-rules, and routes everything else to a human / the intelligence service.

It holds the custodian's **real** configurator/custodian keys — the **same custody** as the interactive
request loop (the keys are already on this machine). There is **no hot cloud key** and **no dedicated
sub-governor key**: because the processor signs as the real custodian (who is the configurator of the
custodian's own books), it can grant on all the custodian's existing books. It binds to `127.0.0.1`
only — the sole caller is the local chain-watcher.

## What one tick does (`POST /tick`)

1. **Drain** the ingest spool (an injected `drain()` callable — spool mechanics stay injectable; the
   live wiring passes `ops/ingest.py`'s drain).
2. **Read** pending ch4 requests after a persisted cursor:
   `list_requests(status="pending", after=<uuid>, after_date=<created_at>)`.
3. **Decide** each request (pure — see the table below).
4. **Execute** (AUTO), **route** (ROUTE), or **reject** (REJECT).
5. **Advance** the request status.
6. **Append** to the session log; advance the cursor.

Triggered by the **local chain-watcher** (`ops/watch-channels.py`): its hook fires `POST /tick` on a
ch4 root change (a new request anchors → the watcher wakes this service within a block, instead of a
polling loop).

## The decision table (`decision.py`, pure, stdlib-only, unit-tested offline)

The **allowlist IS** the set of active `decision_policy` **allow**-rules. The decision reuses
`physical.policy.match_policy` **verbatim** — it does not reimplement matching (leash expiry, scope
caps, reject-beats-allow, the non-delegable wall are all `match_policy`'s).

| Situation                                                              | Outcome  |
|-----------------------------------------------------------------------|----------|
| A `reject` rule matches                                               | `REJECT` (cite rule uuid) |
| An `allow` rule matches **and** kind is delegable **and** kind is AUTO-supported | `AUTO` (cite rule uuid) |
| No rule matches (policy miss)                                         | `ROUTE`  |
| Kind is non-delegable (`revoke_address`, `add_validator`, `decommission`) | `ROUTE` — **always**, never AUTO |
| An `allow` rule matches but the kind is not AUTO-supported            | `ROUTE`  |

**AUTO-supported kinds** (`execute.SUPPORTED_KINDS`): `grant_balance`, `create_book`, `grant_read`,
`grant_write`. Everything else routes even under an allow-rule.

Non-delegable kinds are defense-in-depth: `match_policy` already refuses them, and `decide` asserts
that and forces `ROUTE`.

**Directive 1 holds, just pre-authorized.** The service auto-signs **only** what a standing
operator-authored `decision_policy` allow-rule already permits, and **ROUTEs everything else** to the
intelligence service / operator. It never auto-signs in the absence of a matching rule.

## Trust model — the custodian's local keys

The service signs with the custodian's **real** configurator/custodian key (local, same custody as the
interactive loop). What that key does autonomously, and where the human is structurally back in the
loop:

- **`grant_balance`** → `balances.transfer_keep_alive(target, amount)` from the custodian's **own
  funded, quota-bounded balance**. Never `force_set_balance` (that mints — the transfer *spends* from
  the standing budget, it does not create money). The `decision_policy` leash
  (`max_cumulative_amount`) is that budget. **Reaches `done` fully autonomously** — no content key, no
  seal.
- **`create_book`** → the custodian's key is the **configurator**: `create_book(configurator_addr,
  signer=custodian_key)`, `mint_book_key`, `grant_on_book(cid, requester, tier="writer",
  content_signer=custodian_key, ...)`, then register the key-custody pointer.
- **`grant_read` / `grant_write`** → `grant_on_book` on an **existing** book. Because the custodian is
  the configurator of every book it created, it can grant on all of them. The `configured_by_service`
  check stays as the **router** for a grant that targets a book this custodian did **not** create (e.g.
  another custodian's book): the pallet requires `channel.configurator == signer`, so a different
  configurator makes execution **fail cleanly and the request ROUTEs** to intelligence (which grants it
  via that book's own configurator).

### Book grants auto-deliver; the seal step is NEVER automated (load-bearing invariant)

After **any book grant** (`create_book`, `grant_read`, `grant_write`) the service:

1. does the on-chain grant with the custodian's key,
2. **tries to auto-deliver** the content key to the requester's **verified principal**
   (`content.keydelivery`): the recipient's `enc_key` is part of their co-signed principal, so it is a
   verified identity — not a free-floating stranger key. On success the grants yObj (cleartext,
   per-recipient sealed) is filed into the book and the request reaches **`done`** (`DELIVERED`), no
   human step.
3. If delivery **defers** (no verified principal / no `enc_key`) — or no deliverer is wired — it
   registers the encryption-key custody pointer (a pointer, **never key bytes**), sets the request to
   **`in_progress`** (NOT `done`), and files a **`seal_task`** into the state book's **`seal-queue/`**
   area for a **human** to complete with `ops/seal-content-key.py`. A delivery that errors falls back
   to this seal path too — auto-delivery never blocks the grant.

**Only `grant_balance` and an auto-**`DELIVERED`** book grant reach `done` autonomously.** The service
never seals a content key to an unverified key in-process.

## Routing to intelligence (`intelligence.py`)

For a `ROUTE` outcome: if an `intelligence` service endpoint (the `intelligence` SERVICE_KIND) is
configured, POST a request **summary** (public metadata, no secrets) to it and leave the request
`pending`; if none is configured, leave it `pending` (the human `mnem-request-loop` picks it up).
Either way it is recorded in the state book's **`routed/`** list. The HTTP client is injectable.

## Keys & custody

The service loads the custodian's **real** signing key **locally** from env at boot
(`MNEM_OPERATOR_MNEMONIC`, or a per-book keyring via `MNEM_KEYRING_PATH`) — the same key custody as the
interactive request loop. Key material is **never hardcoded, returned over HTTP, or logged**. Because
the keys are already on this machine, there is no hot cloud key to protect and no dedicated
sub-governor key to mint.

## Cursor & watch state

The resume cursor (last uuid + created_at) persists in a tiny sqlite file beside the process
(`state.SqliteCursorStore`, mirroring `bootstrap/watcher.py` `SqliteWatchState`). On a restart the
cursor rebuilds from the file (or, if gone, re-reads the book — advancing status is idempotent). All
human-readable state (seal-queue / routed / session log) lives in the **state book**.

## HTTP surface

| Route              | Purpose |
|--------------------|---------|
| `POST /tick`       | Run one request-loop cycle; returns the `CycleReport`. |
| `GET  /healthz`    | Liveness + the current cursor. |
| `GET  /routed`     | The `routed/` list (requests handed to intelligence / left pending). |
| `GET  /seal-queue` | The `seal-queue/` list (book grants awaiting the **human** seal step). |

`create_app(processor, state, cursor_store)` is a factory (tests inject fakes). `live_app(...)` wires
the real components against the local node + the books.

## Run locally

Serve on the loopback only (the sole caller is the local chain-watcher):

```sh
cd services/autoapprover
pip install ".[live,api]"
# stack + signer via env (mirrors ops/timeline.py::_build_book_from_env):
export MNEM_RPC=ws://127.0.0.1:9944 \
       MNEM_CONTENT_KEY_HEX=<hex>  MNEM_OPERATOR_MNEMONIC="<the custodian's mnemonic>" \
       MNEM_STORE_DIR=<store>      MNEM_INDEX_DB=<index.db> \
       AUTOAPPROVER_REQUEST_CHANNEL=<ch4> AUTOAPPROVER_REQUEST_BOOK_UUID=<request book> \
       AUTOAPPROVER_POLICY_BOOK_UUID=<policy book> AUTOAPPROVER_STATE_BOOK_UUID=<state book>
uvicorn --factory autoapprover.api:live_app --host 127.0.0.1 --port 8068
```

Point the chain-watcher's ch4 hook at `curl -X POST http://127.0.0.1:8068/tick` so a new request wakes
the service within a block.

**Make it resident across reboots via launchd**, exactly as the local index + media server are: add a
per-user LaunchAgent (`RunAtLoad` + `KeepAlive`) that runs the `uvicorn` line above. `ops/install-reboot-units.sh`
is the pattern to follow (it writes the index + media agents; add a third agent for this service the
same way). The chain node is not installed there — its lifecycle belongs to `metarium-chain-deployment`
(a local devnet node, or a remote RPC you point at).

## Tests

```
cd services/autoapprover
python -m pytest        # needs the `test` extra; makes `physical` importable via tests/conftest.py
```

`test_decision.py` — the full decision table (AUTO / ROUTE / REJECT, reject-beats-allow, leash expiry,
scope caps, non-delegable, unsupported-kind). `test_processor.py` — a full cycle with duck-typed fakes
(grant_balance→done, create_book→in_progress+seal_task, run_service→routed, wrong-configurator→routed,
reject, cursor advance, drain). `test_delivery.py` — the key-delivery seam (book grant auto-delivered
to a verified principal → `DELIVERED`; deferred / no-deliverer / delivery-error → the seal fallback).
All tests run **offline** — no substrate, no network.
