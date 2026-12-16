# kilai as a repository + ACTIONS + deployer — a design + build plan for another machine

> **STATUS (2026-08-10): the PR-2/3/4 implementation of this design was REMOVED; this doc is again the
> only plan of record.** `physical/action_registry.py`, `physical/action_dispatch.py`,
> `physical/action_runs.py` and the pre-toolbox build+deploy arm (`physical/deployer.py`,
> `physical/rebuilder.py`) were built ahead of a consumer and never acquired one: no code outside their own
> tests ever imported them. They sat next to the live deploy path in
> `custodian_toolbox/tools/deploy.py` as a second, more permissive way to do the same job — notably a
> `gcloud run deploy` argv builder that defaulted `allow_unauthenticated=True` and let `project` and
> `service_account` fall back to ambient values, all three of which the live builder refuses. A parallel
> path that exists is a path someone will copy, so the code went and the design stayed.
> The data layer (`content/actions.py`, the `action` + `action_run` yTypes) is UNAFFECTED and still present.
> When this is rebuilt, build it against the live toolbox deploy tool rather than a second deploy arm.

> **DESIGN PR — not code; the plan of record.** Execute it PR-by-PR with **mnem-build-loop** on the build
> machine. Companion to `docs/kilai-treebook-design.md` (kilai as the local treebook/index server + the
> `pull_request` queue) and `docs/mnem-application-runtime.md` §7 (the rebuilder). This doc adds the layer
> those stop short of: **actions** — configurable, event-triggered automation over a book (CI, deploy, and
> book-type-specific jobs) — plus the console surfaces that make a codebook feel like a code host and a
> treebook browsable as folders. Read the two companions first; this extends, it does not restate them.

## The one-line vision

A **treebook is more generic than GitHub** — it is a versioned tree of *anything*, not just code. kilai
already gives it clone / branch / push / pull / PR (`docs/kilai-git-protocol.md`). What's missing to make it
a real **repository + deployer** is **actions**: "on this event, run these steps" — the GitHub-Actions idea,
but book-native and **abstracted over book type**. For a **codebook** that means build / test / deploy (a
git-style host). For other book types it means their own jobs (publish, fixity, index-refresh, …). The same
actions layer is drivable **over kilai (headless API)** *and* surfaced in the **custodian console UI**.

```
        ┌──────────────────────── one actions layer, two drivers ───────────────────────┐
  kilai API  ──►  ACTIONS(book)  ◄──  custodian console UI
                     │  on <event> run <steps>, gated per policy, recorded as runs
        book-type registry:  codebook → {build, test, deploy}   treebook → {publish, fixity, index}   …
```

## What ALREADY EXISTS — reuse, do NOT rebuild

This design is 80% *generalizing one hardcoded action into a configurable, pluggable one*. The parts are all
here:

| capability | where it lives today | what this design does with it |
|---|---|---|
| **the ONE hardcoded action** (deploy-a-codebook-on-trusted-publisher-push) | `services/physical/physical/rebuilder.py` — `decide_redeploy(...) → RedeployDecision` (REDEPLOY / DEPLOY_ONCE / UNTRUSTED_PUBLISHER / ENV_RETIRED) | **generalize** it into an action *runner*; the trusted-publisher gate becomes the default build gate |
| **the event source** ("on push") | the chain **watcher** (`bootstrap.watcher` / `bootstrap.block_events`, PR #192) — fires hooks on a channel's `root_kuri` change | the **trigger** engine: a `root_kuri` change → `on: push`; a `pull_request` filing → `on: pull_request` |
| **repo mechanics** (branches, commits, diffs, PRs) | kilai git-over-books + the `pull_request` request kind (`physical.requests`, `pr_shard_path`, `list_pull_requests`) + `vcs_merge_state` | the **codebook-as-repo** browse surface reads these; no new VCS work |
| **where config lives** | config-in-inventory (`docs/kilai-treebook-design.md` Slice B; `physical.service_config.render_runner`) | action **definitions** live in the book, same convention (a book-local record, single source of truth) |
| **governance + human gate** | the request book + `mnem-request-loop` + `decision_policy` + the **non-delegable** wall (`physical.policy`) | an action that deploys/spends is **gated** exactly like `deploy_service` — auto only under an operator rule |
| **the deploy acts themselves** | the deploy skills + `custodian_toolbox` (deploy_service / expose_service / …); `mnem-cloud` `ops/deploy-*.sh` | codebook `deploy` steps CALL these — no new deploy code |
| **the runner + queue** | the chain-action Cloud-Tasks queue (custodian-session `chain_actions`) + the arann resident loop | action runs enqueue + drain the same way; keyed steps run in the keyed loop |
| **the console** | `mnem-cloud` `services/web` (Books surface, the `pull_request` queue, IndexProvider over the content plane) | the browse + actions UI extends this app |

The net-new surface is small: an **action definition** type, an **action run** type, a **book-type action
registry**, the **trigger→run dispatcher**, and the **console/kilai read+config surfaces**.

## The core abstraction — Actions over books

Three records + one registry. All book-local yTypes (design them via `yettagam-software-design` +
`mnem-app-data-modeling`; reuse `content.book_local_types`), sharded per the ≤1000/leaf rule.

1. **`action` (definition)** — the "workflow file", but a book record (config-in-book, like
   `.github/workflows/*` but native):
   `{ id, name, on: {event, filters}, steps: [{kind, with}], gate: auto|human|policy_ref, env_ref }`.
   - `on.event ∈ { push, pull_request, schedule(cron), manual }`. `push` = a trusted-publisher `root_kuri`
     change on a watched branch; `pull_request` = a `pull_request` filing landed.
   - `steps[].kind` is resolved through the **registry** (below) — the definition never hard-codes a runner.

2. **`action_run` (a record, like a CI run)** —
   `{ run_id, action_id, trigger: {event, by, root_kuri|pr_ref}, status: queued|running|done|failed,
   steps: [{kind, status, log_ref, outcome}], started_at, finished_at }`. Append-only, sharded by date;
   projected by the index so the console + kilai can list/stream it. Logs are a leaf (or media ref), never
   inline.

3. **The book-type action REGISTRY (the abstraction opportunity)** — a mapping
   `book_type → { action_kind → runner }`. A runner is a pure decision + a seam-injected effect, exactly
   like `rebuilder.decide_redeploy` + the deploy seam:
   - **codebook** → `build` (materialize the worktree via kilai — the fork/clone already does this),
     `test`, `deploy` (→ `custodian_toolbox.deploy_service`/`expose_service`; Cloud Run or App Engine per the
     deploy skills), `publish_release`.
   - **treebook (generic)** → `publish` (promote a folder / mint a permalink), `fixity` (re-derive vs the
     on-chain `root_kuri`), `index_refresh`, `snapshot`/accession.
   - a NEW book type registers NEW action kinds without touching the dispatcher — that is the whole point of
     the registry (the same shape as the request-kind → tool dispatch in `custodian_toolbox`, and the
     platform → arm dispatch in the deploy code).

4. **The dispatcher** — the generalized rebuilder: `watcher event → match every `action` whose `on` fires →
   enqueue an `action_run` → the keyed runner executes each step through the registry → record the run`.
   Preserve the rebuilder's disciplines verbatim: the **trusted-publisher gate** at decision time (an actant
   may push; only a trusted publisher's push BUILDS), **act-then-record**, and the **dry-run** preview. A
   `deploy` step inherits the **non-delegable / human-gated** treatment when the platform demands it (App
   Engine is always human; Cloud Run may auto under a `decision_policy` rule) — reuse `physical.policy`, do
   not reinvent the wall.

## Codebook = a code host; treebook = browsable folders

- **Codebook** — the code specialization. The console renders it as a **repository**: file tree, branches,
  commits, diffs, the `pull_request` queue (all already in the vcs layer), **plus** an *Actions* tab
  (definitions + run history + logs) and *Settings* (edit the `action` records, trusted-publisher set,
  deploy target/config). This is the "GitHub for codebooks" experience the user asked for.
- **Treebook** — the generic case. The console renders it as a **folder browser** (the LBFS tree, via the
  existing IndexProvider). Its Actions tab offers the treebook action kinds (publish / fixity / index) — the
  registry is what makes the *same* UI shell show different actions per book type.

## Two drivers, one layer — kilai API + console UI

Everything is drivable **over kilai** (headless): define/enable an action (write the `action` record via a
kilai push), trigger `manual`, query/stream `action_run`s. The **console** is a second consumer of the exact
same records + the same runner (mirroring the "toolbox: one registry, console + loop both call it" pattern —
so the two never drift). A machine-run custodian loop and the console UI get identical behaviour.

## Security & governance (inherited, not new)

- **Who can trigger a build**: the **trusted-publisher** gate (separate from the ACL — being an actant lets
  you push; being a trusted publisher is what SHIPS). Unchanged from the rebuilder.
- **What an action may do without a human**: reuse `mnem-request-loop` + `decision_policy` + the
  non-delegable wall. A `deploy`/spend/grant step is human-gated by default; auto only under a matching
  operator rule. An action definition's `gate` field selects `auto | human | policy_ref`, but the *floor* is
  the request layer's wall — a definition can never open a door the request layer keeps shut.
- **Logs are custodian-side**; a run's failure detail is not an oracle to an untrusted caller (same rule the
  rebuilder's `reason` already follows).

## The build plan — PR sequence for mnem-build-loop

Small PRs, each through the review→merge gate. Order chosen so each PR is shippable and testable offline
(pure decision + injected seams, the house style).

1. **PR 1 — the `action` + `action_run` yTypes + the in-book convention.** Book-local types + where action
   defs live in a book (`/.mnem/actions/`-analog). Storage + retrieve scripts; sharding. No behaviour yet.
   *(yettagam-software-design + mnem-app-data-modeling.)*
2. **PR 2 — the book-type action REGISTRY + the codebook runners.** `book_type → {kind → runner}`;
   register codebook `build`/`test`/`deploy` by generalizing `rebuilder.decide_redeploy` into a runner that
   keeps the trusted-publisher gate. Pure + seam-injected; the deploy seam is `custodian_toolbox`.
3. **PR 3 — the trigger→run DISPATCHER.** Watcher `root_kuri` change / `pull_request` filing → match `on`
   → enqueue an `action_run` on the existing chain-action / Cloud-Tasks path. Dry-run first.
4. **PR 4 — run recording + status + logs projection.** `action_run` lifecycle (queued→running→done/failed),
   log leaves, index projection so runs are listable/streamable. Integrity/alarm surface reuse.
5. **PR 5 — the kilai ACTIONS API.** Define/enable/trigger/query over kilai (headless), so a machine loop
   drives it. (Mirror the request-loop's directory surface.)
6. **PR 6 — console: codebook-as-repo.** Extend `mnem-cloud services/web`: file tree + branches + commits +
   diffs + the PR queue + the **Actions** tab (defs, run history, logs) + Settings.
7. **PR 7 — console: treebook-as-folders.** The generic folder browser + its (treebook) Actions tab — the
   registry drives which actions show.
8. **PR 8 — a SECOND book type's action kinds** (treebook `publish`/`fixity`/`index_refresh`) — proves the
   abstraction end-to-end (new kinds, zero dispatcher change).
9. **PR 9 — dogfood: mnem-repo CI as actions.** Add a `build`+`test` action for mnem's OWN codebooks —
   including **the frontend build** (`npm run build` / `tsc`), closing the gap found 2026-08-05 where
   mnem-cloud CI ran only `pytest`+`ruff` and a broken SPA passed review + CI but failed the deploy build.

**Human/infra gates (marked, never guessed):** any `deploy` step that touches live infra, any chain write
(seating, grants), any domain/purchase. The dispatcher PREVIEWS (dry-run) and, for gated actions, files the
extrinsic for approval — the loop never auto-ships an irreversible act without the operator's standing rule.

## AS-BUILT notes (kept current as PRs land — the doc is where the truth lives)

> ⚠️ **HISTORICAL from here down.** Everything below describes code that WAS built by PRs 2–4 and was
> REMOVED on 2026-08-10 (see the status note at the top of this doc). The ✅/⚠️ markers record what those
> PRs did and which walls they found necessary — read them as hard-won requirements for a rebuild, not as
> the current state of the tree. Only the PR 1 data layer (`content/actions.py`) still exists.

- **PR 1 landed (#473).** The in-book convention is **`/.actions/`**, not the "`/.mnem/actions/`-analog" the
  plan sketched: `/.actions/defs/<id>.yobj` + `/.actions/runs/<YYYY>/<MM>/<DD>/<run_id>.yobj`. The repo's
  actual convention is a single dot-prefixed ROOT (`/.ytypes/`, `content.book_local_types`); `~/mnem` (no dot) is the LOCAL
  filesystem key vault — with `~/.mnem-archivist` the legacy scattered dir — never a book path.
- **`steps[].kind` is NOT enumerated in the yType, on purpose.** Enumerating it would force a `$version` bump
  in every existing book each time a book type registers a kind — falsifying this design's central claim. The
  wall is the REGISTRY at dispatch instead: `validate_steps` checks a whole action up front with one good
  error, and `resolve` is the per-step wall `run_step` actually goes through. Both are the same
  registration check, so an unregistered kind cannot run either way.
- **PR 2 landed: the registry lives in `physical`, not `content`.** It needs `rebuilder.decide_redeploy` and
  `app_runtime`, and **content is the LOWER layer** — physical imports content, and the reverse is the repo's stated
  rule rather than a literal invariant (`content/endpoint_resolver.py` does one lazy, exception-guarded
  `from physical…` as a deliberate optional-dependency degrade). A registry in content would invert the
  dependency for real, top-level and unavoidably. PR 1's records stay pure data; the runners live with the
  things they act through.
- **A book's type is never read off the `action` record.** An action is untrusted authoring input, so a
  `book_type` field on it would let an action authored in book X reach book type Y's registered kinds. The
  type is derived from the BOOK and passed explicitly. PR 3 owns *how* it is determined.
  ⚠️ **STILL OPEN AFTER PR 3.** `DispatchContext.book_type` is CALLER-SUPPLIED, with no derivation from the
  book. The negative rule holds (it never comes from the action record), but the positive half is unbuilt,
  and a caller that read the book type off an action would reopen the very hole this was assigned to close.
  PR 4 must derive it from the book, or land a `book_type` resolver alongside.
- ✅ **CLOSED BY PR 4 (with one narrower gap named below): WHICH deployment record applies is resolved from the env.** PR 3 made the
  App Engine wall fail-closed on a MISSING `cloudrun_service`, but a caller can still supply the
  testnet Cloud Run record while the step targets a mainnet App Engine env, and the wall would clear
  it. With the missing-record hole shut, this is the last route past that wall, and it is a CALLER
  contract with nothing enforcing it. `physical.action_runs.dispatch_context_for` now resolves it from
  `environments.<env>.cloudrun_ref`, so the env picks the record. ⚠️ THAT ALONE WAS A CONVENTION, NOT A
  CHOKEPOINT — a caller can still construct a `DispatchContext` directly, and the review defeated the
  App Engine wall in three lines by supplying a `cloud_run` record for an env that resolves to
  `app_engine`. What makes it structural is the CROSS-CHECK in the gate
  (`action_dispatch._platform_record_matches_env`): the record's `provider_ref` must equal the env's
  `cloudrun_ref`, verified on every gate decision no matter how the context was built. A mismatch —
  or a record for an env that claims no deployment — gates to a human. An env with no ref resolves to `{}` (platform-unknown -> human, correct for a
  never-deployed env); a DANGLING ref raises, because a broken pointer must be distinguishable from
  an undeployed env even though both gate to a human.
- ⚠️ **OPEN FOR PR 5 — the cross-check verifies WHICH record, not WHAT it says.** `provider_ref` is
  identity; `platform` is the security-bearing field and is still read from the record the caller supplied.
  A caller who constructs `DispatchContext` directly can therefore pass the env's OWN `provider_ref` with a
  lying `platform` and clear an App Engine deploy — the three-line bypass became a four-line one.
  **Why this is not the same hole:** the wall exists so an UNTRUSTED ACTION RECORD cannot choose its
  platform, and that is fully intact (`_request_for` overwrites `params.platform` from the deployment
  record, and an action cannot supply that record). Lying here requires FIRST-PARTY code, which could
  equally call the deploy seam directly. Closing it properly means carrying the `lookup` into the gate so
  the platform is re-read rather than accepted — a signature change PR 5 should make when it puts an
  external caller in front of these gates. Named rather than left implied, because the bullet above once
  read "not accepted" while the `platform` field still was.

- ⚠️ **STILL OPEN AFTER PR 4: `book_type` is not derived from the book — because there is nothing to
  derive it FROM.** `book_summary` (`physical.directory`) lives in the CUSTODIAN's request book, not
  in the book it describes, and `content.taxonomy`'s book types are a folder-convention vocabulary
  resolved from a bundled snapshot, not something a book asserts about itself. A self-describing
  book-type record is a TAXONOMY-level decision and was not smuggled into PR 4. But "nothing to derive
  it from" was TOO STRONG, and the review was right to push: `app_runtime.code_book.book_uuid` names
  THE code book, so `dispatch_context_for` now REFUSES a `codebook` claim for a different book — a
  partial derivation with no new records. It also refuses a book_type with no registered kinds, so a
  typo fails loudly instead of dispatching nothing. What remains genuinely underivable is the
  POSITIVE case for a non-codebook book. The rule that matters — it never comes from the action
  record — still holds.
- **`deploy` is delegable-but-LEASHED**, not non-delegable (it is absent from
  `physical.policy.NON_DELEGABLE_KINDS`), so a Cloud Run deploy may auto-run under a matching operator rule.

### ✅ THREE ITEMS — CLOSED BY PR 3 (kept here as the record of HOW, since each is a wall)

Recorded here because all three become live the moment the dispatcher lands, and an unwritten assumption is
how they get inherited instead of fixed.

1. **The App Engine wall EXISTS; the gap is that it does not key the `deploy` kind.** `gcloud app create
   --region` is irreversible, so an App-Engine-targeted deploy must be human — and `physical.policy` already
   has the machinery: a params-level table `NON_DELEGABLE_PARAMS = {"deploy_service": {"platform":
   ("app_engine",)}, "expose_service": {...}}` (`policy.py:80`) behind a single predicate (`is_non_delegable`
   / `non_delegable_reason`, `:86`/`:106`) that `autoapprover.decision` already consults (`:25`, `:59`).
   The narrow gap: the table keys `deploy_service`/`expose_service` and `canonical_kind("deploy") ==
   "deploy"`, so a `deploy`-kind ask carrying `platform="app_engine"` slips past — **measured**:
   `is_non_delegable({"kind": "deploy", "params": {"platform": "app_engine"}})` is `False`, while the same
   params under `deploy_service` are `True`.
   **PR 3 EXTENDS that wall; it must not build a second one.** Resolve the platform via the env's
   `cloudrun_ref` → `cloudrun_service.platform` (`cloud_run|app_engine`, `cloudrun.py:141`, the
   `DEPLOY_PLATFORMS` vocabulary in `requests.py`), then either add `deploy` to the table or canonicalize the
   step to the `deploy_service` kind it fulfils. A forked copy of this wall is the exact
   "a forked security wall is one that stops being crossed" failure PR 2's deploy runner exists to avoid.
   *(`runtime_class` is NOT the discriminator: app-level, closed to `("cloudrun","vm")`, answering "does the
   janitor stop/start this" — AE-standard scales to zero like Cloud Run, and it is DERIVED from
   `(platform, ae_env)`.)*
2. **`RunnerSpec.human_always` is published but enforced nowhere.** `run_step` enforces `needs_env` and
   ignores `human_always`, and `StepContext` has no field by which a dispatcher could say "a human approved
   this" — so the floor is currently a promise. PR 3 must both enforce it and add the approval channel; the
   asymmetry with `needs_env` is the tell that it is unfinished. **This is the genuinely open floor** of the
   three.
3. **`params.once` (deploy-once) is sourced from the `action` record**, i.e. from untrusted authoring input.
   It cannot breach the trusted-publisher wall (verified), but it DOES override the operator's
   `auto_deploy=False` CI kill switch and the up-to-date short-circuit. PR 1's rule is that a declaration
   never grants — so PR 3 must re-check deploy-once against the request layer rather than honour the record.

> **Correction, and a lesson worth keeping.** An earlier revision of this section asserted that
> `NON_DELEGABLE_PARAMS` and `is_non_delegable` did not exist, that `app_engine` appeared nowhere in
> `services/physical/physical/`, and that PR 3 must therefore *invent* a discriminator. **All of that was
> wrong**, and it would have sent PR 3 to fork a wall that already exists. The cause: those greps were run in
> the main-repo checkout, which sits on a stale branch predating #432 (the PR that introduced the params
> wall), instead of in a tree based on `origin/main`. **Verify which commit a tree is on before concluding a
> symbol is absent** — an absence is only evidence if the tree is current. The reviewer's original citations
> were correct and my rebuttal of them was not.

**How PR 3 closed each — and what it deliberately did NOT do:**

1. **Extended, not forked.** `physical.action_dispatch.STEP_REQUEST_KINDS = {"deploy": "deploy_service"}`
   names the governance kind a step FULFILS, and the dispatcher passes a request-shaped dict to the EXISTING
   `policy.non_delegable_reason`. No platform check lives in the dispatcher. `policy`'s own docstring blesses
   this reading — it canonicalizes a legacy `run_service` so "the wall must not be sidesteppable by filing
   under a retired name", and a step is the same situation under a different name. The platform is read from
   the deployment record (`cloudrun_service.platform`), never from the action's params: an action that could
   name its own platform could name the one whose wall it prefers.
   **Fail-closed for future kinds:** a spec declaring `needs_env` (it acts on a deployment target) MUST have
   a `STEP_REQUEST_KINDS` entry — the dispatcher refuses to gate it otherwise, so a world-touching kind
   cannot arrive ungoverned by omission. `build`/`test` map to nothing and are correctly ungoverned.
2. **`human_always` is now enforced** in `run_step` against a new `StepContext.human_approved` (default
   False). An unapproved gated step returns `skipped`/`human_required` rather than raising — "waiting on a
   human" is a correct outcome to record, not a wiring error. `step_context()` takes approval as an EXPLICIT
   argument and never derives it from the gate; a first draft set `human_approved=not gate.needs_human`,
   which would have made the floor self-satisfying for every step that did not trip an earlier check.
3. **`params.once` is stripped** from step params and re-added only when the caller passes
   `approved_once=True` — i.e. only the request layer can grant deploy-once. Stripped rather than refused:
   an action carrying `once` is not malformed, it is asking for something only an operator can grant, and
   the right answer is to run it without the override.

### Scope note — PR 2 deliberately did not wire `custodian_toolbox`

The PR-2 entry above ends "the deploy seam is `custodian_toolbox`". PR 2 defines the SEAM and leaves every
caller to inject it, so no toolbox import exists yet. ⚠️ CORRECTION: the wiring did NOT land in PR 3
either — the dispatcher also stops at a seam (`enqueue`) and injects effects from its caller, so the
toolbox wiring belongs to PR 4's executor. Recorded
because this doc's own rule is that a plan absorbs changes by edit, and that applies to scope calls too.

## Verification (end-to-end acceptance)

Push a change to a codebook as a trusted publisher → a `push` action fires → an `action_run` records
build+test → a gated `deploy` step files for approval (or auto-runs under a rule) → the console shows the run
+ logs, and `kilai` returns the same run over the API. Then repeat on a **treebook** with a `publish` action
— the same UI shell, different action kinds — proving the registry abstraction.

## Out of scope (deferred, explicitly)

- Re-implementing kilai's VCS mechanics (branches/PRs/merge) — those exist; this consumes them.
- A general-purpose sandboxed runner for *arbitrary* user code (today's steps are a **closed, registered**
  set per book type — the security model depends on that; an open runner is a separate, heavier design).
- Multi-tenant action billing/quotas; parallel matrix builds — later, once the single-runner path is proven.
- The production load-test harness (`docs/mnembyte-load-test-harness-design.md`) — unrelated.
