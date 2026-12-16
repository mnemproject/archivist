# kilai as the local treebook / index server — the config-in-inventory install convention + the PR queue

> **Status: DESIGN (approved 2026-07-06); "not yet built" is NO LONGER TRUE of any of the three slices.**
> A (`content/kilai.py` + `ops/kilai.py`), B (`physical/service_config.py`, filed through
> `bootstrap.record_growth`) and C (the `pull_request` queue) all have substantial shipped code. What each
> still lacks is REACHABILITY in places — see the corrected "what already exists" bullet below, and
> `docs/kilai-pr-design.md` (2026-08-22) for slice C's verified census and build plan. This is the design of record for turning the
> existing **kilai** git-over-books protocol (`docs/kilai-git-protocol.md`) into (a) a local, throwaway
> worktree/index every operator runs, (b) an install convention where the inventory book is the single source
> of truth (config embedded per record), and (c) a per-book pull-request queue in the request book. It is
> mostly *reframing + wiring what already exists*, not greenfield. Implementation slices + verification below.

## Context — why

One convention unifying three things that are separate today:
1. **Local development** — a throwaway *local* treebook you fork and push, git-style.
2. **Application/service installation** — the **inventory book is the single source of truth**: every service
   and app is a *record* in it, and **each record carries its own config embedded in the same yObj**.
3. **Governance** — the request book gains a **per-book pull-request queue**: contributors *push + propose*,
   mergers *merge* — while every existing request kind keeps working unchanged.

The insight: the operator/custodian split + the anchor/CAS mechanics ARE git. `Stack.anchor_book` already
fuses **push** (`add_arikuri`) and **merge** (`update_custodian_metadata` CAS) under the commit-lock; kilai
already implements git-over-books. So the convention wires what exists, with the inventory book as the control
plane.

**Scope:** this doc is the **generic feature** only. Wiring a *particular* application's go-live (e.g. a
specific stream) builds ON this once it lands and is out of scope here.

## The model

1. **kilai = a local worktree of an origin book.** It *knows its remote origin*, clones from it, forks locally
   (**local DB + local store, throwaway, not on chain**), builds on the **last-known origin `root_kuri` as a
   fork**, and pushes back. On push: lock → pull the remote root → base unchanged ⇒ fast-forward + transition
   the root; base moved ⇒ **reconcile onto the new base**, then push. `git clone` + `git worktree`.
2. **Install local-first, config in the book.** Install the treebook + principal/inventory book locally — **no
   chain drain**. Every **service** and **application** is a record in the inventory book, and **each record
   embeds its config** (endpoints, keys, book↔channel bindings, store mode). Read the book ⇒ know everything.
   Push to origin when ready.
3. **Request book = existing requests PLUS a per-book PR queue.** It **keeps handling all current kinds
   unchanged** (`create_book`, `grant_balance`, `grant_read/write`, `publish_application`, …). It *gains* (a)
   **categorization by target mnembook**, and (b) a **numbered `pull-requests/<N>`** subdivision per book.
   **`pull_request` is simply ONE MORE request kind** the request loop dispatches. A contributor **pushes their
   files to chain WITHOUT flipping the `root_kuri`** and files a `pull_request`; the **merger fulfils it by
   reviewing (diff) + merging** (reconcile onto the live root, CAS).

## What ALREADY EXISTS — reuse, do not rebuild

**kilai git-over-books — near-complete, slices 1–7 shipped + tested** (`docs/kilai-git-protocol.md`):
- Types (`services/content/content/kilai_types.py`): `vcs_repo`, `vcs_commit` (tree_kuri, parents[],
  generation), `vcs_ref` (heads/tags), `vcs_tag` (immutable), `vcs_merge_state`; path helpers (`head_path`,
  `commit_path`, `worktree_prefix`, `branch_projection_key`).
- Merge (`services/content/content/merge.py`): `merge_base`, `is_ancestor`, `merge_trees` (3-way,
  Merkle-pruned, **report-first** conflicts).
- Porcelain (`services/content/content/gitbook.py`, `GitBook`): `init/commit/branch/delete_branch/read/diff/
  status/merge/resolve_merge/finish_merge/abandon_merge/tag/materialize/dematerialize/log/branches/
  rescue_branch`; `VcsIndex`; `validate_coherence`; the **non-FF lease guard**.
- Stack wrappers + operator-approval seam (`services/bootstrap/bootstrap/stack.py`): `vcs_init/vcs_commit/
  vcs_branch/vcs_merge/vcs_tag/vcs_delete_branch`; `present_decision`/`approved_set`; `extra_arikuris`; the
  **B#3b `rescue=` hook** in `drain_chain_writes` (divert stranded commits to a rescue branch, merge home).
- Serving (`services/content/content/serving.py`): `GET /<book>/vcs/<ref>/<path>`, keyless ref/tree resolution.
- Replication (`services/content/content/replicate.py`): `vcs_closure` follows `vcs_commit.tree_kuri`.
- **Deliberately NOT built** (per spec): `rebase` — the spec forbids history rewrite ("make new history via
  commit/merge").
- ⚠️ **STALE AS WRITTEN (corrected 2026-08-22).** This bullet used to add that `clone`/`fetch`/`push` were
  not verbs and that "the PR workflow was sketched but never wired". Both have since been overtaken and the
  second one is misleading enough to have cost a build: `content/kilai.py` (`KilaiLocal`) supplies
  clone/fetch/push/checkout as real verbs behind `ops/kilai.py`, and slice C's PR machinery — the
  `pull_request` kind, the numbered per-book queue with collision-safe allocation,
  `list_pull_requests`/`update_pull_request_status`, the keyless diff, the merge anchor, and the
  always-human-gated wall — is **built and pinned end to end** by `tests/test_pull_request_governance.py`.
  What is genuinely missing is REACHABILITY, not protocol: nothing in production files a PR or reads the
  queue. See `docs/kilai-pr-design.md` for the verified census and the build plan.

**Treebook push/anchor primitives:**
- `TreeBook` (`services/content/content/treebook.py`) is a **full working copy**: `load(root)` rebuilds the
  leaf set without re-cascading; `file()` re-cascades → new `root_kuri`, **no chain touch**.
- `Stack.anchor_book` (`stack.py`) = the **CAS push**: returns `AnchorResult{landed, halted, chain_root, base}`;
  **halts when the base moved** (`current != base`). It **decouples `add_arikuri` (push) from
  `update_custodian_metadata` CAS (merge)** under the commit-lock — the two halves a PR sits between.
- `_rebase_to_chain_root` (`ops/ingest.py`) + `PrincipalBook.refresh()`/`_ensure_current`
  (`services/physical/physical/inventory.py`) = **"git pull"** (load the live chain root as the base).
- The **outbox** (`services/index/index/outbox.py` + `Stack.drain_chain_writes`) already **buffers local
  commits and drains head-of-line**; it **HALTs on stale base** (no auto-rebase) — the `rescue=` path is the
  half-built reconcile.

**Inventory book + config layer** (`services/physical/physical/`):
- Book-local record types extend **freely (no YIP)** via `book_local_resolver`
  (`services/content/content/book_local_types.py`): `cloudrun_service` (`cloudrun.py` — closest to
  service+config: `provider_ref/endpoint/image/secrets_ref/public_host/…`), `agent` (`agents.py`),
  `product`/`domain_mapping`. The **global `service` type is strict** (adding a field needs a YIP *unless*
  shadowed book-locally).
- **Config lives nowhere durable today** — env vars (`MNEM_*`) + hand-written runner scripts
  (`run-processor.sh`, `ops/arann-install.sh`) + `deployment.json`. That is what moves into the book.

## The work — three slices

### Slice A — kilai as the local worktree / index server
Package existing pieces into a **local, throwaway kilai instance** (local DB + local store) that knows its
origin and works as a worktree fork:
- `clone(origin_book)` = `replicate_book`/`ReplicationProject` → then `GitBook.init` on the local copy.
  `fetch` = the `Follower` (refs update on root flip). `push` = `anchor_book` (FF) or `vcs_merge`/`rescue`
  (reconcile). Thin wrappers over existing infra, exposed as a coherent local surface + a `kilai` skill.
- The local kilai serves reads (its `VcsIndex`/index projection) and buffers writes (local commits on the
  fork) — the "index server" role, explicitly local + rebuildable-from-origin.
- Representative files: `services/content/content/gitbook.py` (add `clone`/`push` porcelain over
  replicate+anchor), a `kilai` local-server entry (mirrors `ops/start-serving.sh`), `skills/mnem-kilai/SKILL.md`.

### Slice B — config embedded in the inventory record (single source of truth)
- Add an embedded **`config` object** to the book-local service/app records (no YIP). Shape (union by
  `service_kind`): `{index_endpoint, media_endpoint, store_ref, capability_key (custody ref, not bytes),
  book_channels:{uuid:channel}, stream_mirror_dir?, spool_dir?, …}`.
- For the **global `service`** type, **shadow it book-locally** in the inventory `.ytypes/service/` (adds
  `config`, keeps the global strict). For `cloudrun_service`/`agent`, extend the local type directly.
- The inventory book becomes the control plane: services read their config **from the book at startup**
  (resolved by canonical id — `endpoint`/`peer_id`/`provider_ref`); **arann generates runner scripts from the
  config record** instead of hand-writing them.
- Representative files: `services/physical/physical/cloudrun.py` (extend `CLOUDRUN_LOCAL_TYPE` +
  `build_cloudrun_service`), a new `service_config` book-local type, `services/physical/physical/bootstrap.py`
  (file config during `record_growth`), `ops/arann-install.sh` (read from book), tests in
  `services/physical/tests/`.

### Slice C — `pull_request` as a NEW request kind + the per-book PR subdivision
**Additive — every existing request kind and its handling stay exactly as they are.** Add:
- **A new `pull_request` request kind**, dispatched by the request loop **alongside** the existing kinds (not
  replacing them). Human-gated like any merge — never auto-signed (not on the auto-approver allowlist).
- **Per-book organization** of the request book + a **numbered `pull-requests/<N>`** subdivision under each
  target book. The existing flat `requests/` handling continues; this is *added* structure.
- A **PR record** referencing the **proposed commit / `to_root` + delta** (the contributor's pushed
  branch/bundle).
- Fulfilment: **review = `GitBook.diff`** (Merkle-pruned, keyless); **merge = `vcs_merge`/`anchor_book`**
  (reconcile onto the live root, then CAS → root flips).
- Representative files: `services/physical/physical/requests.py` (add the `pull_request` kind + PR record type
  + per-book layout, leaving other kinds untouched), `skills/mnem-request-loop/SKILL.md` (the merger flow as a
  new kind), `gitbook.py` (merge/diff), `serving.py` (diff surface).

## Design decisions (recommended)

1. **Reconcile-on-moved-base = MERGE, not literal rebase.** kilai deliberately forbids history rewrite; its
   `merge_trees` + `finish_merge` already reconcile a fork with a moved origin (report-first, deferrable) —
   the same outcome as "reconstruct a fresh root on the new base, then push", without rewriting history. Use
   merge (reuses built+tested machinery); a literal linear-history `rebase` porcelain is optional-later.
2. **PR "push without flipping root" — two lanes, same PR record.**
   - **Actant contributor → feature-branch lane (recommend):** commit on a `vcs_ref` feature branch — anchors
     (book root flips to include the branch ref+commit) but **MAIN's ref is untouched**; merge = advance MAIN.
     Reuses kilai branches + the non-FF guard.
   - **Non-actant contributor → bundle lane:** upload blobs as arikuris only (no root CAS); the PR carries the
     proposed root; the merger does the sole CAS. kilai's spec already has `receive_push`/`split_delta`.
   Either way the request-book PR record is identical (points at proposed commit/root + delta).
   - **The lock-ownership rule (retry-then-PR) — BUILT (`KilaiLocal.push`).** The commit-thread lock's
     *atomic acquire outcome IS the decision*; kilai never pre-reads the lock holder (a read-then-act
     would be a TOCTOU, and there is deliberately no `commit_lock_holder` chain read). Free → acquire +
     anchor (self-merge); already ours → anchor; **held by ANOTHER → the pallet rejects `AlreadyLocked`,
     a bounded transient (the holder needs ~1 block to land) → SLEEP `contention_backoff` (~one block,
     `BLOCK_TIME_SECS`; skipped on the final attempt) so the holder can land + release, THEN retry — the
     next loop sees the moved root and reconciles by merge, landing the push DIRECTLY. Only if still held
     after `max_retries` → file a `pull_request` (`contended`) rather than keep contending** (`on_contention="pr"`,
     the default; `"retry"` reports `halted_exhausted`). The backoff is what lets the retry land under real
     cross-process contention — without it, all `max_retries` acquire-extrinsics fire inside the holder's
     single block and a PR is filed on every transient collision (`contention_backoff=0` disables it: tests,
     or a single-writer channel where contention can only mean a stuck lock). A *moved base* (`Mismatch` /
     `res.halted`) is the DIFFERENT branch: merge + re-anchor IMMEDIATELY (no backoff — the holder already
     landed). The lock read is app-layer politeness — the on-chain CAS (`from_kuri == current`) remains the
     correctness wall (`docs/anchor-concurrency-audit.md`).
3. **Config type placement:** embed `config` on **book-local** records directly; **shadow** the global
   `service` type book-locally (keeps the global schema strict, per-deployment freedom). No YIP.

## Verification (end-to-end)

- **Unit:** existing kilai suites stay green (`services/bootstrap/tests/test_vcs_stack.py`,
  `services/content/tests/test_kilai_types.py|test_vcs_closure.py|test_vcs_serving.py`). Add config
  round-trip (file a record with `config`, read back via `book_local_resolver`) and PR-queue (file PR #1,
  diff, merge → root flips) over `MetariumFake`.
- **Local kilai:** stand up a local instance (local db+store), `clone` a book, fork, commit locally, `push`
  (FF); then diverge origin and push again → reconcile (merge) → verify root advanced.
- **Config-as-truth:** provision a service record with embedded `config`; start the service reading config
  **from the book** (not env); confirm arann regenerates the runner from the record.
- **PR governance:** contributor files `request-book/<book>/pull-requests/1`; merger `diff`s then merges;
  assert MAIN ref + `channel_custodian_metadata` advanced and the PR marked merged.

## Shallow worktree — O(1) clone, O(depth) append (add one leaf to a 10 000-leaf book)

The default clone is O(book): it replicates the whole closure into the local store and `load()`s the tree
(two O(#folders) walks). For a writer who only wants to **append a few leaves to a large book** — a runtime
streaming a data book, an operator patching one file of a code book — that is wasted work. `clone --shallow`
is the git-shallow analogue, and it "isolates the sub-tree, changes it, pushes" without ever pulling the
book. It is content-agnostic: identical for a data book and a code book (both are just a `TreeBook`).

Two pieces, both **reuse** — no new anchor path:

1. **`content.store.CachingProxyBackend`** — the shallow worktree's store: a local-dir cache in front of the
   ORIGIN backend. **Reads** serve from cache, falling through to origin on a miss (write-through) — so
   resolving one path reads only the folder yObjs ALONG it (O(depth)); the other ~10 000 leaves are never
   pulled. **Writes** go THROUGH to origin FIRST, then cache — so a new leaf/folder/commit is durable in the
   shared store-of-record BEFORE the root is anchored, and **push-before-anchor holds by construction** (no
   separate "sync the closure up" step). Content-addressing makes the cache always valid.

2. **`content.kilai.KilaiLocal.clone(shallow=True)` + `stage`/`stage_delete`/`push_shallow`** — clone copies
   nothing (no `replicate_book`, no `load`, no `GitBook.init`); it only pins origin's live root as the fork
   base. `stage` seals a leaf through the proxy (durable in origin) and buffers an `ActionLog` add;
   `push_shallow` lands the log via the EXISTING `Stack.anchor_actions_delta` — the proven O(commit) rebase
   loop (reattach live root → `replay_delta` per-path → `cascade_delta` → `anchor_book_delta`, CAS-pinned,
   leaf-routing + O(delta) index refresh included). A shallow worktree has **no branches/merge**: a moved
   origin is handled by the delta rebase (reattach + replay), not a 3-way merge; a `delete-vs-modify` or a
   type collision surfaces as `conflicts` for the caller to reconcile. Requires a delta-safe (post-`size`-
   field) tree; every live book qualifies (a restored legacy tree clones fully).

CLI: `ops/kilai.py clone … --shallow` then `file`/`rm`/`push` (which route to the shallow methods; `commit`
is a no-op — `push` lands directly on main). The remote master-index refresh is a delta `sync-index-projection`
(printed as a follow-up), never the O(book) `walk()` the full push uses — that would defeat shallow.

## Out of scope (deferred)

Site-specific application go-lives — wiring any one app's first stream/deploy on top of this — are **not**
part of this generic feature. They build on kilai + the config-in-inventory records once this lands.

Routing the SINGLE-commit archivist path (`Stack.commit` / `TreeBook.file`) through the delta cascade so a
one-file archivist commit is O(depth) CPU too (the delta machinery already exists — `anchor_window` does it
for the session/action-log path) is a natural follow-up, deliberately **not** bundled here to keep this
change off the hottest write path.
