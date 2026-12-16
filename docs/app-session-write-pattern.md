# The app session-write pattern — 18-second group-commit sessions for databooks

> **Status: BUILT (2026-07-09, same day) — §12 W1–W5 landed on `feat/content-plane-simplification`**
> (riding the content-plane build it composes with, so v1 got the FIRST-CLASS action-log replay, not
> the interim refile closure §11 anticipated). W1/W2/W5 = `content/app_session.py` (window identity,
> session records, `record_and_schedule`'s ACK rule, `collect_actions`, `overlay`, the store/task
> seams + fakes); W3 = `bootstrap/session_commit.py::commit_window` (sentinel → collect →
> `Stack.anchor_actions` → mark; the §7 crash rows tested over the CAS fake in
> `tests/test_session_commit.py`); W4 = `ops/provision-session-write.sh` (queue + queue-scoped
> app-SA enqueuer grant + janitor + born-ephemeral `sessions/` TTL + invoker binding). W6 partial: the recipe ships in
> `apps/starter-fastapi/README.md` + the `mnem-application-creator` skill (Layer 3) — the starter
> itself stays chain-free by design, and the first live adopter (example-project check-ins) is
> still to run.
>
> Original status: SETTLED design + BUILD PLAN (2026-07-09). To be built on a separate machine from
> this plan. Derivation and the surrounding architecture live in
> [content-plane-simplification.md](content-plane-simplification.md) (§6 = the action-log
> commit this pattern batches; §8 = how the pattern was settled); the five-layer application
> model it slots into is [mnem-application-pattern.md](mnem-application-pattern.md) — this doc
> is the **write discipline for Layer 3 (ingest) and the runtime** of every multi-user app.
> GCP-dependence (Cloud Tasks / Cloud Scheduler) is accepted: the pattern targets
> web-accessible apps, which are GCP-hosted anyway.

## 1 · The pattern on one screen

```
app ACTIVE:   user requests ──▶ actions appended into the CURRENT 18 s SESSION
              window closes ──▶ ONE batch commit anchors everything in it
              next actions  ──▶ fall into the NEXT session
app IDLE:     no actions → no session → no task → Cloud Run asleep (scale-to-zero)
```

- A **session** is the §6 action-log made multi-author: an append-only set of validated action
  records for one databook, named by its time window.
- The **commit** is the standard pipeline — replay → hash → push → presence-gate → CAS — run
  once per window by the app runtime, as the runtime actant.
- **Nothing app-specific runs when nothing is happening.** The committer is a task-fired HTTP
  endpoint, not a resident loop; the "loop" emerges from activity and stops with it.

## 2 · Scope — databooks yes, codebooks no

| book kind | write shape | pattern |
|---|---|---|
| **DATABOOK** (accounts, check-ins, streams' records, any user-driven state) | many parallel writers, contentious | **sessions — this doc** |
| **CODEBOOK** (server source, client source) | one author (the operator), deliberate pushes | **exempt** — direct kilai/anchor push, unchanged |

The dividing line is contention, not book type per se: codebook writes are single-author and
non-contentious, so batching buys nothing and the existing kilai flow (clone → file → commit →
push, CAS-pinned) stays exactly as it is. Low-write databooks (e.g. a directory book written
once per go-live) MAY skip sessions too — the pattern is mandatory only where parallel user
requests drive writes.

**Amended 2026-09-12 — one author still contends with themselves.** "Single-author" was read as
"serial", and it is not: a front-end that hands each click to a threadpool makes ONE author's own
writes concurrent. Two clicks 300 ms apart in the Reading Room are two `file_request` calls on one
operator key, racing for one channel lock — and, before the per-key signing lock, racing for one
nonce, where the loser was simply lost. So the test is not "how many people write this book" but
**"can two of this book's writes be in flight at once"**. Where they can, the window applies, whoever
the authors are; §14 is that lane. The latency argument points the same way: an immediate push cannot
ack until the chain does, and the window acks as soon as the bytes are durable.

## 3 · Cadence — W = 18 seconds, fixed

- `W = 18 s` ≈ 3 block-times: comfortably covers extrinsic inclusion, and anchored truth is
  never more than one window + ~a block stale. A book's root can only advance once per block,
  so a small block-time multiple is the natural batch clock.
- **Session identity is derived, never looked up:** `window = floor(epoch_seconds / 18)`;
  session id `s<window>`. Every instance computes the same id — get-or-create is atomic **by
  construction**, with no coordination, no lock, no registry. Any explicit marker object uses
  `ifGenerationMatch=0` (create-once; the 412 loser proceeds against the winner's).
- "Locking" a session is implicit: the window closes when time passes. Late arrivals land in
  the next window — harmless, because every action carries its **record-time-pinned**
  timestamp; batch membership never affects the data.
- The adaptive refinement (commit a singleton immediately on an idle book) is a possible later
  optimization — **explicitly not v1**.

## 4 · Identity and provenance

- **The runtime writes every commit.** The app runtime's custodian-minted actant identity signs
  the commit-summary and the CAS. Users have **no chain seat**.
- **Two-layer provenance:** the chain signature means "these actions passed my gates"
  (authenticated, validated, faithfully replayed); per-user attribution lives **in the
  records** — append-only per-actor leaves carrying their author (`account_id`/username),
  validated at record time.
- Multi-instance Cloud Run is **one writer identity** (all instances load the same runtime
  mnemonic). Deterministic replay + the CAS make racing committers converge on the identical
  root — committer election can be lazy; the chain arbitrates.
- Optional non-repudiation tier (not v1): users hold scope-bound `api_participant` credentials
  and sign their own action records — each action provable against the runtime, still no seat.

## 5 · The request path (per user call, ~100–200 ms; no chain, no lock)

```
1  AUTHENTICATE  app session token → account_id
2  VALIDATE      schema + entitlement; BUILD the final record now, with ALL nondeterminism
                 (timestamps, uuids, nonces) pinned into it — never ACK what replay could reject
3  WINDOW        w = floor(now/18) — derived, nothing to look up
4  RECORD        PUT the action → <app>/<book>/sessions/s<w>/<id>.action
                 (create-only, ifGenerationMatch=0, crc32c; every action its own object ⇒
                  zero contention between requests or instances)
5  TRIGGER       ensure the NAMED delayed task exists:
                   name  = commit-<book>-s<w>            ← named ⇒ create is IDEMPOTENT
                   fires = window close (+ ~2 s grace) → POST /commit-window?book=…&w=…
                 every request may attempt the create; exactly one trigger per window exists
6  ACK           only after action durable AND trigger exists
                 → an ACK GUARANTEES a scheduled commit
```

## 6 · The committer (task-fired HTTP endpoint — never a resident loop)

```
POST /commit-window?book=<B>&w=<W>        (OIDC: callable ONLY by the app's task queue SA
                                           + the janitor; never public)
1  SENTINEL   sessions/s<W>/.committed exists? → done (idempotent re-fire)
2  CLAIM opt  PUT sessions/s<W>/.committing (ifGenerationMatch=0) — duplicate-work guard only
3  COLLECT    enumerate the window's actions (see §9), order by sequence/record time
4  PREPARE    (no lock)  snapshot base = live root_kuri → REPLAY actions onto the base tree
              → hash bottom-up → new_root → push closure (create-only PUTs, record size+crc32c)
5  COMMIT     (§6 content-plane lock window, tiny)
                a  commit lock; root still == snapshot? else reload + REPLAY SAME LOG + push deltas
                b  build + sign the COMMIT-SUMMARY {from→to, manifest, previous_commit_kuri,
                   signer=runtime} → push it BESIDE the tree
                c  PRESENCE GATE over the final closure INCLUDING the summary
                   (HEAD exists+size; crc32c compare vs push-time values)
                d  CAS update_custodian_metadata(from=snapshot, to=new_root, commit=summary)
                e  unlock
6  MARK       PUT sessions/s<W>/.committed {root: new_root}     ← the recovery sentinel
7  MIRROR     (public content only) write the cleartext mirror, gated on the ANCHORED
              visibility marking (content-plane §7)
```

Failure → the task queue's retry-with-backoff IS the re-drive; every step is re-runnable
(§7). The index watcher sees the anchor and refreshes its projection — the runtime does
nothing for that.

## 7 · Recovery — every arrow re-drivable

Deterministic replay (nondeterminism pinned at record time) makes the whole commit idempotent:

| crash point | state | recovery |
|---|---|---|
| after RECORD, before commit | actions durable, no `.committed` | task retry (or janitor) re-runs the committer |
| mid-PREPARE / mid-push | partial closure (orphans) | re-drive: same log ⇒ same kuris ⇒ re-push is a no-op; orphans reaped by the reachability GC |
| after CAS, before MARK | root advanced | re-drive replays onto the new root ⇒ identical tree ⇒ nothing to do ⇒ mark |
| duplicate committers | same log + same base | **identical root**; CAS lets one win, the loser's rebase finds no delta |
| ACKed but task-create failed | can't happen for ACKed writes (ACK requires the trigger) | the failed request errored to its user; the next request's idempotent create covers the window |
| app never called again | `.action` files, no task (only possible pre-ACK) | the **daily janitor** (Cloud Scheduler → `/commit-window?sweep`) commits any closed, unmarked window — belt-and-braces; should never find work |

## 8 · Reads — session overlay

Anchored truth lags by up to one window, so the app serves **anchored tree + the open window's
pending actions**, overlaid — read-your-write freshness; the batching is invisible to users.
(The runtime is holding the open window's actions anyway; on a cold instance, re-read the
session prefix.)

**The open window alone is one window short — measured live (mummai, 2026-09-11).** A write in
window W is visible while W is open; the moment W closes the open window is W+1, and W's actions
are in nobody's view until the committer has fired (+grace), anchored (~6 s) AND the index
watcher has projected the new root (~10–30 s more). Two apps built to this section both served
"no such item" for a write the server had acked seconds earlier. The rule is therefore:

- overlay the open window **plus the last N closed windows** (N = 3 covers the tail; ≤ N+1 tiny
  `sessions/` listings per read, memoise them per read);
- it is safe to over-apply: every action pinned its kuri at record time, so re-applying an
  already-anchored add resolves the same path to the same kuri the index returned — the same
  entry, never a duplicate; the overlay never needs to know how far behind the index is;
- on a PAGED read, admit an overlaid path onto a page only if it would sort onto THAT page were it
  projected (the ytype query orders by path); a path that sorts later belongs to the cursor, and a
  continuation page only refreshes rows it already holds — otherwise a gap write duplicates a row
  a later page serves, or displaces an anchored row the keyset cursor has already moved past.

Realized in `sample-starter-app` (`starter_app._recent_actions` / `_belongs_on_this_page`) and
whispersonthenet (`_open_actions`, `OVERLAY_WINDOWS`).

## 9 · Storage — the session scratch prefix

```
<app>/<book>/sessions/s<window>/<id>.action      the durable action records
<app>/<book>/sessions/s<window>/.committing      optional claim (ifGenerationMatch=0)
<app>/<book>/sessions/s<window>/.committed       the sentinel {root}
```

- **Born-ephemeral prefix**: plain GCS lifecycle TTL applies here (this is the one place age
  rules are allowed — content-plane §3), with **TTL ≥ the full task-retry horizon** so
  ACKed-but-unanchored actions are never reaped (same single number as the anchor-retry
  grace).
- **Enumeration**: the committer must list the window's actions and tenants hold no `list`.
  **v1: grant `list` scoped to the app's own subtree** — it is ephemeral and litter-only, a
  defensible carve-out from the no-list rule. The scope is enforced by a **request-attribute** IAM
  condition, **not** a `resource.name` prefix condition: GCS evaluates `storage.objects.list` at the
  *bucket* resource (never per-object), so a `resource.name.startsWith("…/objects/<app>/")` condition
  **can never match a list call and silently denies it with a 403** (create/get are object-scoped, so
  *their* `resource.name` prefix condition works — see §3 of content-plane-simplification.md — but
  `list` is different). Gate `list` on the request's list prefix instead:
  ```
  api.getAttribute("storage.googleapis.com/objectListPrefix", "").startsWith("<app>/")
  ```
  bounding enumeration to the app's own prefix. (A `sessions/`-only scope isn't a static `startsWith`
  — the book uuid sits between `<app>/` and `sessions/` — so `<app>/` is the enforceable carve-out.)
  The comma inside `getAttribute(…, …)` breaks gcloud's inline `--condition expression=…,title=…`
  parsing, so the binding must pass the condition via `--condition-from-file`. Wired in
  `ops/provision-session-write.sh` step 4 (role `mnemSessionLister` = `storage.objects.list` only).
  (Confirmed live on loops 2026-07-12: the `resource.name` form 403s the committer's `collect_actions`.
  Purist fallback if ever needed: dense sequence names `s<w>/<n>.action` claimed via
  `ifGenerationMatch=0`, probed by exact GET — no `list` at all.)
- Session records are **pre-commit state, not book content** — they never get arikuris, never
  enter the tree; the replay's output leaves are what the book contains.

## 10 · Load-bearing constraints (inherited, restated)

1. **Validate before ACK** — schema, entitlement, and record construction happen on the request
   path; replay must never be the first place an action can fail. (Batching widens the failure
   blast radius from one user to one window; validation-at-record is what keeps replay
   conflicts near-impossible.)
2. **Append-only per-actor records** — a user interaction is a NEW leaf (a check-in record),
   never a mutation of a shared field; this is what makes N actions in one window merge-safe
   (disjoint leaves) and cross-window rebases clean.
3. **Pin all nondeterminism at record time** — timestamps, uuids, nonces live IN the action;
   replay is byte-identical or the idempotence/recovery table collapses.
4. **ACK = recorded + scheduled** — never one without the other.
5. **GC/TTL grace ≥ the task-retry horizon** — one configured number, shared with the
   anchor-retry grace.
6. Conflicts replay CANNOT merge (ancestor-deleted, type-conflict — rare under rule 2) are
   surfaced as errors per action, asynchronously; never silently dropped.

## 11 · What exists to reuse — and what this does NOT block on

**Reuse (already on main):**
- `Stack.anchor_with_rebase` — the pinned-base CAS + retry loop the committer drives.
- The durable write path: gateway `make_gateway_put`/`put=` today; direct cloud-mode
  (`CloudObjectStoreBackend`) after the content-plane tier-1 cut-over.
- `update_custodian_metadata(..., commit_kuri=)` — the summary attestation slot exists.
- kilai's `vcs_commit` (`tree_kuri` + `parents`) — the commit-summary extends these fields
  (from→to + manifest), not a new object kind.
- The watcher + incremental `refresh_tree` (#184) — projection updates are automatic on anchor.
- `content.account` / `account_session` — the request path's authenticate step.

**Independence:** v1 does NOT block on the content-plane worklist. The replay can be expressed
as a deterministic `refile` closure over the collected action records and run through today's
`anchor_with_rebase` + gateway `put=`; it gets faster (direct store) and more principled (the
first-class action-log mode) as content-plane §10 items 2–4 land. Build order between the two
plans is free.

## 12 · Build plan (workstreams for the implementing machine)

1. **W1 — the session primitive** (`content/app_session.py` or similar):
   `window_id(now, cadence=18)`, session/object naming, action-record build+validate helpers
   (author stamping, nondeterminism pinning), `.committing`/`.committed` sentinels. Pure
   functions + injected store; unit-tested with fakes.
2. **W2 — the request-path helpers**: `record_action(store, book, action)` (create-only PUT) +
   `ensure_commit_task(book, window)` (injected task-client seam; named-task idempotent
   create) + the ACK rule. The task client is a thin interface so tests use a fake and the
   pattern stays portable off Cloud Tasks later.
3. **W3 — the committer**: `commit_window(stack, book, window)` implementing §6 (sentinel →
   collect → replay-refile → `anchor_with_rebase` → mark), exposed as `POST /commit-window` in
   the starter app; OIDC-restricted to the queue SA + janitor.
4. **W4 — provisioning** (`commission_infra_for_app` extension): per-app Cloud Tasks queue +
   the app SA's queue-scoped `roles/cloudtasks.enqueuer` grant (the SA creates the named
   commit tasks; without it the first `tasks.create_named` fails PermissionDenied) +
   Cloud Scheduler daily janitor + the `sessions/` lifecycle TTL rule + the OIDC invoker
   binding. Recorded in the app's infra config like every other commissioned resource.
   ⚠️ When a deploy wires a NEW secret into an EXISTING Cloud Run service, use
   `--update-secrets`, never `--set-secrets` — `--set-secrets` REPLACES the service's entire
   secrets mapping, silently dropping every previously bound secret env var AND secret volume
   (loops v2, 2026-07-12: two dead revisions). After any deploy that touches secrets, diff the
   new revision's env + volumes against the prior revision.
5. **W5 — overlay reads**: `overlay(anchored_tree, open_window_actions)` helper for the app's
   read endpoints.
6. **W6 — template + rollout**: fold W1–W5 into `apps/starter-fastapi` (the pattern ships as
   the starter's default write path); first live adopter = **example-project check-ins** (the
   originating case: N parallel check-ins → one anchor per 18 s); loops' `append_segments` MAY
   adopt later (its batches are already session-shaped); update the `mnem-application-creator`
   skill (Layer 3) + the starter README when built.

**Test matrix (house style — pure fakes, deterministic):** window naming across boundaries;
ACK-implies-scheduled (fake task client, including task-create failure ⇒ request errors, no
ACK); committer idempotence (run twice ⇒ same root, second run no-ops on the sentinel);
duplicate-committer convergence; every §7 crash row simulated; rebase-replay onto a moved root
(concurrent foreign anchor); validate-before-ACK rejection; overlay read-your-write; TTL/grace
arithmetic. **Live-eval:** a burst of N parallel check-ins lands as one anchor within
~window+block; a solo check-in ACKs <300 ms and anchors ≤ ~21 s; an idle day = zero instances,
zero tasks, zero anchors.

## 13 · Explicitly out of scope (v1)

- The **public-lane generalization** (request-book drain, mail, join intake as task-fired
  landings with watcher-woken fulfillment) — designed in content-plane §8, built separately.
- The **adaptive cadence** (singleton-immediate commit).
- **Per-user chain seats / user-signed commits** (the `api_participant` non-repudiation tier).
- Any change to **codebook** flows — kilai stays as-is.

## 14 · The window off GCP — the local (kilai) lane

*Added 2026-09-12.* The rail was reachable only from an app that has an object store and a task
queue, so every other caller anchored **once per action**. N writes in one second are N anchors
racing for one channel lock, each waiting a block; the fast ones win and a loser can exhaust its
retries. That is not an app property — it is a property of writing a book from anything concurrent —
so the window is the common principle and the app's Cloud-Tasks wiring is one driver of it, not the
pattern itself.

`bootstrap/kilai_window.py::KilaiWindow` is the lane over a shallow kilai worktree. It adds only the
two things a local caller lacks, and reuses everything between them:

| the rail | app driver | local driver |
|---|---|---|
| session store | `ObjectSessionStore` (a GCS prefix) | `FileSessionStore` (a directory) |
| trigger | a named Cloud Task | `TimerTaskClient` — a named daemon timer |
| re-drive of a missed trigger | the queue's retry-with-backoff | `open_windows()` at start-up |
| record + ACK rule | `BatchedWriter` + `record_and_schedule` | **the same** |
| committer | `commit_window` behind an OIDC endpoint | **the same**, called in process |

Three consequences worth stating plainly, because they are what a caller is buying:

1. **The request path never touches the chain.** It seals bytes (write-through to origin, durable
   before any anchor) and writes one small file. The ack means "durable, and a committer is armed" —
   the §5 contract — so filing no longer costs a block time.
2. **A burst is one anchor.** Pinned on the chain double: four writes inside one window advance the
   custodian root exactly once.
3. **Stale local writes are rebased, never overwritten.** This was already true and is unchanged —
   the committer replays onto the root as it is NOW, per path, and a path a concurrent writer moved
   first comes back in `rejected` rather than clobbering them.

The durability of the store is load-bearing here in a way it is not in the app lane: a local process
can die between the ack and the window's close with no queue to remember the trigger, so the actions
are on disk (as `ops/kilai.py` keeps a pending log on disk) and the next run's `due()` sweep is the
retry. `close()` drops armed timers and loses nothing that was acked.

Reads use `KilaiWindow.overlay`, which spans the open window **plus the last three closed** — the §8
amendment: a window closes before its committer has landed anything, and an overlay of only the open
window blinks a just-written record out of the listing for as long as the anchor takes.
