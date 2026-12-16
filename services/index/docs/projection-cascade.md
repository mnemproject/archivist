# Index projection cascade — watcher → index → Cloud Task → adopt (+ fan-out)

**Status: design + build (2026-07-22).** Makes the watcher a *thin detector* and moves the projection
*adopt* onto the always-on, autoscaled index via a task queue — "tasks queuing tasks." Supersedes the
watcher writing the index projection directly (the `--index-db`/`--backend datastore` path), which coupled
the watcher to the storage backend and made the App-Engine (chain-free) index's ACL projection have "no
writer" unless the watcher held Datastore creds.

## The constraint that shapes it

The App-Engine index is **chain-free** (`index.runtime:appengine_app`, Datastore-backed, no RPC). So:

| computation | reads | can run on |
|---|---|---|
| detect a finalized root change | chain (sub) | **node only** (the watcher) |
| ACL membership snapshot (`AclProjector.apply_once`) | **chain** (`channels_snapshot`/`books_snapshot` at the finalized hash) | **node only** |
| path→kuri adopt (`content.index_refresh.refresh_tree`) | **content store** (keyless; "runs on the master") | **node OR index** |
| the Datastore write | — | **index** (App Engine SA has Datastore via `editor`) |

So the ACL snapshot MUST be computed on the node (chain read) and pushed; the content-tree walk CAN and
SHOULD run on the index (offload the node, autoscale, no node creds).

## The flow

1. **Watcher (node, thin):** on any in-scope (`--custodian`) finalized channel-root change, POST to the
   index (signed as an actant of the channel — the custodian or the runtime key; `content.reqauth` R3):
   - `POST /projection-event {token, delegation, changes:[{channel_id, book_uuid, to_root, from_root}]}`
     — the path→kuri trigger. **No tree walk on the node.**
   - `POST /acl/projection {token, delegation, cursor, channels:{cid:{actants,listeners,configurator,custodian}}, books:{book_uuid:cid}}`
     — the chain-computed membership snapshot (the node ran the chain read). Small → the index writes the
     ACL table + cursor to Datastore synchronously in-request.
2. **Index `/projection-event` handler (App Engine):** verify the actant verdict, then **enqueue one
   Cloud Task per changed book** (fan-out) to the `adopt-projection` queue; return `202`. Detection is now
   decoupled from adoption — a burst of changes becomes a burst of independent, retryable tasks.
3. **Index `/_tasks/adopt-projection` handler (OIDC-gated, Cloud-Tasks-only):**
   `refresh_tree(store, repository, book_uuid, to_root, from_root)` — walk the commit tree from the content
   store, apply the path→kuri delta into Datastore. **Idempotent** (no-op if the repo is already at
   `to_root`), **delta from the repo's current root** (so an out-of-order/duplicate task self-corrects),
   **fail-closed** (a `RefreshIntegrityError`/unreadable-tree raises → non-2xx → Cloud Tasks retries; the
   projection stays at its last good root and the integrity gauge surfaces it).
4. **Fan-out ("tasks queuing tasks"):** level 1 = one adopt task per changed book from a multi-change
   event. Level 2 (scale hook) = an adopt task whose delta is very large enqueues **per-subtree child
   tasks** rather than walking the whole tree in one handler — each child bounded, Cloud Tasks + App Engine
   parallelize. Level 2 is designed-for, built when a real tree is big enough to need it.

## Ordering & idempotency (same discipline as `index/outbox.py`)

- **Per-book ordering** is not required to be strict because `refresh_tree` always diffs from the repo's
  CURRENT root and is a no-op at `to_root`: a late task for a superseded root applies nothing; a task for a
  newer root applies the delta. At-least-once + idempotent = eventually-correct without a strict queue.
- **Idempotent by `to_root`** — re-delivery is a no-op.
- **Fail-closed** — a failed adopt never advances the projection; the ACL cursor gauge + `/integrity/status`
  make a stuck adopt diagnosable.

## Why it scales

- Watcher stays **O(1) per event** (POST only) and **credential-free** (no Datastore, no store walk) — it
  deploys anywhere (node, laptop, other cloud).
- Adoption is **horizontal + durable + rate-limited** (Cloud Tasks + App Engine 0→N), and a big cascade
  **decomposes** into bounded tasks (fan-out) instead of one heavy serial pass.
- The index **owns its own storage** for both projections (previously only path→kuri was URL-pushable).

## Pieces

- `index/projection_cascade.py` — the two ingest routes + the task handler + a `TaskEnqueuer` Protocol
  (`CloudTasksEnqueuer` real / `InProcessEnqueuer` for tests, running the handler inline).
- `index/runtime.py::appengine_app` — build the GCS store + Datastore repo + the enqueuer, mount the routes.
- `ops/watch-channels.py` — a `--index-url` PUSH mode (POST the event + ACL snapshot; sign as an actant),
  replacing `--index-db`/`--backend datastore` for a managed (App-Engine) index.
- A Cloud Tasks queue per tenant project (`index-projection`), App-Engine push target, OIDC invoker SA.

## Reuse (not reinvented)

- **Adopt logic:** `content.index_refresh.refresh_tree` (path→kuri) + `index.acl_projection.AclProjector`
  (membership snapshot, node side) — unchanged.
- **Auth:** `content.reqauth` R3 (`RequestToken`/`Delegation`) + the actant verdict — the same wall
  `/ingest` and `/books/{book}/projection` use.
- **Enqueue:** the `tenantctl/driver.py` Cloud Tasks pattern (OIDC HTTP push).

## Auth (§auth) — watcher routes are trusted-pusher, not ACL-table actant

`/projection-event` + `/acl/projection` come from the **trusted watcher** (the only thing reading the
chain), so they are authed by verifying the R3 signature chains to a **configured trusted pusher ss58**
(`INDEX_TRUSTED_PUSHERS` — the custodian / runtime key), via keyless sr25519 crypto. They are **NOT** gated
on the ACL table's actant set: that table is the root of every actant check, so it cannot gate the very
push that populates it (circular on the first snapshot), and a chain-free index has no chain to fall back
to. Only the holder of the custodian chain key (the node's watcher) can push. This is distinct from
`/books/{book}/projection` (the W2 remote-operator surface), which stays actant-gated once the table is warm.

## Review fixes (2026-07-22, PR #313)

Three blockers from review, resolved:

- **F1 (HIGH, auth):** `/acl/projection` now binds the R3 token to a **digest of the whole body** —
  `token.kuri == content.index_sync.acl_snapshot_kuri(channels, books, cursor)` (blake3 over canonical
  JSON, int/str-key agnostic), computed identically on the pusher + the index. A captured trusted-pusher
  token can no longer be replayed with an attacker-authored ACL table. The **cursor is monotonic** (a
  snapshot older than the applied one → `409`), closing stale-replay. No nonce store needed: the digest
  makes a re-POST of the exact body idempotent, and monotonicity blocks an old body.
- **F2:** adopt now falls back to `full_projection(to_root)` when `project_delta` raises on an unreadable
  base (pruned blobs) — mirroring `refresh_tree`'s wholesale escalation — instead of a permanent `500`.
- **F3 (atomicity):** **root-last** — `refresh_paths(root_kuri=None)` applies paths without touching the
  book root; `set_root` stamps `to_root` only after every path lands. A mid-adopt crash leaves the OLD root
  → the retry re-applies + advances (self-healing); a reader never sees `to_root` with missing paths.
  **Multi-task fan-out is DEFERRED** (single task per book) — it needs a completion protocol (a
  transactional batch counter; the last batch stamps root) so a lost batch can't strand paths under an
  already-advanced root. Threshold-driven `/_tasks/adopt-batch` was removed until then.

Follow-ups (non-blocking): F4 chunk removals (moot until fan-out returns), F5 sign per-change for a genuine
multi-book `changes[]` (today: one book per request), F6 `reproject` is wired-but-unenqueued + `remove_book`
also drops `_PARTICIPANT_KIND` rows (restore them on reproject).

## Pause-aware ACL + the cursor-advancing heartbeat (2026-07-22, corrected)

The fail-closed ACL gate assumed an always-on content-node watcher heartbeating constantly — which
CONFLICTS with the dynamic chain (node pauses when idle). Resolved so the two coexist WITHOUT re-POSTing the
whole snapshot every cycle, and — crucially — without the cursor freezing on a live-but-quiet chain.

- **`/acl/heartbeat`** — the cheap keep-warm for a membership-quiet chain (NO table rewrite). It carries the
  projector's TWO opposite quiet signals, and the split is the whole correctness:
  - **`block_number` SET** → the projector fetched membership at `finalized_head` and CONFIRMED it equals
    the applied snapshot (the unchanged-snapshot fast path). The route `advance_acl_cursor`s the cursor to
    that block, so `finalized_head − block_number` stays ≈0 on a live-but-quiet chain and the gate stays
    OPEN. **This is the fix**: the first cut refreshed only the heads, so the cursor froze at the last
    membership CHANGE and `cursor_lag` grew unbounded until the gate fail-closed (the mnembyte "error
    loading request" incident) — a heads-only heartbeat keeps the *heartbeat-age* gauge green but does
    nothing for the *cursor-lag* gauge.
  - **`block_number` NONE** → heads-only: the cursor is already current, OR the projector HALTED on
    undecodable state. Refresh heads + `updated_at` (a dead watcher is still caught by the age gauge) but
    NEVER advance the block, so a halt still lets `cursor_lag` grow and authorize fails closed.
  Trusted-pusher authed AND body-bound (`token.kuri == acl_heartbeat_kuri(finalized_head, chain_head,
  block_number)`), with monotonic block+heads, so a captured heartbeat can't be replayed to advance the
  cursor past what its signer legitimately asserted. A heartbeat NEVER fabricates a cursor: with no applied
  snapshot it is a no-op (the gate stays fail-closed until a real `/acl/projection` lands).
- **`/acl/pause`** — the dynamic-chain **pauser** marks the ACL paused BEFORE stopping the node. The gate
  (`AclTableView`) then short-circuits to `ok` despite a stale heartbeat: a FROZEN chain's last-applied ACL
  is still authoritative. Any heartbeat/apply/advance on wake clears `paused` (across all three repos). A
  genuinely-dead watcher on a LIVE chain is never paused, so it still fails closed — the gate distinguishes
  "paused (serve)" from "dead (deny)" by an explicit signal, not wall-clock.
- **Lean on-node watcher** (`services/index/ops/push-watcher.py`, the versioned replacement for the
  hand-mounted node script): full `/acl/projection` only on a membership change (projector dedup);
  `/projection-event` only when a channel root actually moves; the cursor-advancing `/acl/heartbeat`
  otherwise. Creds-free (signs as the runtime key over HTTPS), so it pauses with the node. `--pause` /
  `--resume` one-shots are the lifecycle hooks.

Wiring the pause marker into the dynamic-chain lifecycle (`chain_seating.lifecycle.pause_if_idle` runs
`push-watcher.py --pause` before `controller.stop`) is the remaining tie-in; the mnembyte node currently
runs always-on (a validator, no auto-pauser), kept correct on its quiet stretches by the cursor-advancing
heartbeat.
