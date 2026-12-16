# The mnem application runtime pattern — clone, mutate, push, delegate

> **Status: DESIGN (2026-07-07).** This is the design of record for how a mnem app *does work at
> runtime* — distinct from how one is *built* (`docs/mnem-application-pattern.md` + the
> `mnem-application-creator` skill, the five-layer build) and from a book's *project lifecycle*
> (`mnem-project`). It names a pattern the codebase already converges on (messenger, intake,
> stream-capability, kilai push, the `pull_request` kind are instances) and turns it into a contract.
>
> It has a **proven half** and an **unproven half**, kept strictly apart: **book-as-DATA** (an app
> reads/writes yObjs — the shipped, tested case) and **book-as-CODE-that-executes** (an app whose
> cloned book *is* the program it runs — novel, and the execution + supply-chain layer is **not yet
> built**). Do not read the code half as shipped.

## 1. Thesis

Every mnem app — a consumer app, an agent, a human at a keyboard, a public-facing server — is a
**compute process over a mnembook**: it CLONES the book (root from the chain, bytes from the store via
the index/media service — "pull main"), works on a **local throwaway fork**, and PUSHES back through
the one on-chain CAS the whole system shares. A mnembook is uniformly a `TreeBook`; it may carry DATA
(yObjs at arbitrary paths) and/or CODE (a kilai repo: `vcs_repo`/`vcs_commit`/`vcs_ref` under
`/repo/*` + materialized `/worktrees/*`). The *mechanics* are uniform; the **trust and safety
consequences are NOT**, and the two cases below draw every line that the uniformity slogan hides.

The compute substrate is ordinary: a local filesystem for a workstation, Cloud Run's **ephemeral**
per-instance disk for a server. Ephemerality is a feature here — a kilai fork is explicitly
throwaway/rebuildable-from-origin (`services/content/content/kilai.py`), so a wiped or evicted
instance just re-clones. It also *forces* the discipline that makes the pattern correct: concurrent
instances are concurrent writers, so the push-time merge/CAS path is load-bearing, never optional.

The layering, which the rest of this doc holds to:

- **yettagam-software-design** owns *what a valid yObj/ytype is* (schema, the meta-schema, the
  book-local resolver, `.yobj` generation, closed-vocab `x:enum` walls).
- **kilai** owns *how a tree of yObjs versions and reconciles* (clone/fetch/commit/push, 3-way merge,
  the pinned-base anchor, the `pull_request` handoff).
- **the mnem-application-runtime operator** owns *the loop* that clones, invokes yettagam to shape
  yObjs, invokes kilai to push — plus the things neither of those provides (§8): the delegated-auth
  boundary, the execute-the-checkout step, the runtime/data compatibility gate, the trusted-signer
  allow-list, the external-effect outbox, and startup lock-reconciliation. It is **not** "thin."

## 2. The runtime loop (book-as-DATA — the proven case)

1. **Clone / pull.** `KilaiLocal.clone(origin_book_uuid, origin_channel_id, …)` reads the live root
   from the chain (`channel_custodian_metadata`) and replicates the closure into a **local** store +
   index, attaching a worktree at that root. `fetch()` re-syncs the closure into the local store and
   advances the fork base **without moving a local ref** (buffered commits survive — this is
   deliberately *not* the Follower's projection refresh).
2. **Mutate on the fork.** Add/modify/delete is at the **yObj** level: yettagam shapes + validates the
   yObj against the (book-local) schema; `KilaiLocal.file()`/`commit()` write into
   `/worktrees/<branch>/` and buffer commits with **zero chain writes**. Path existence is answered by
   the **fork's own tree** (`TreeBook.has_path` on the underlying book — note `KilaiLocal` itself
   exposes reads via `read`/`resolve_tree`/`vcs_index`, not a `has_path`), which is race-free and free.
   **Rule (existence):** reading existence off the fork is fine; **any write whose correctness depends
   on uniqueness or monotonic allocation** (a "next number", "claim this slot", "first writer wins")
   MUST be validated at push/anchor against the **live** root, never decided from the fork's stale
   view. (The `pull_request` number in slice C is allocated at file-time against the book's then-current
   tree; two contending filers can collide on `<N>` — the allocation is not yet push-validated. Treat
   monotonic allocation as a known sharp edge until it is.)
3. **Push.** `KilaiLocal.push(branch, …)` reconciles and anchors:
   - **Merge granularity is per-path / per-yObj, NOT per-field** (`content/merge.py` merges on paths,
     taking whole leaf kuris). So: concurrent edits to **different** paths auto-merge; concurrent edits
     to the **same** yObj **always conflict** and **always become a `pull_request`**. There is no
     automatic field-level reconciliation — the "clean 3-way self-merge" only ever applies to
     disjoint-path work.
   - The anchor **pins its CAS base to the observed root** and HALTs (never clobbers) if a writer raced
     inside the window (`docs/anchor-concurrency-audit.md`; the sole root-transition extrinsic gates
     `from_kuri == current custodian metadata` on-chain). On HALT it re-fetches, re-merges, retries.
   - **Retry MUST use decorrelated jitter + a bounded ceiling** — never a tight spin. `KilaiLocal.push`
     today loops with a small fixed `max_retries` and no backoff; a fleet of instances against a hot
     origin needs randomized exponential backoff so they de-synchronize, plus an honest
     `halted_exhausted` giving-up surface (→ file a `pull_request` rather than spin).

## 3. The PR-vs-self-merge decision — authority FIRST, mergeability SECOND

A merge is either a bare self-anchor (the app holds a write-actant key and just advances the root) or
a `pull_request` a human merges. Decide in this order:

1. **No write-actant on the target channel → ALWAYS a `pull_request`**, even for a clean, disjoint-path
   merge. Authority is the first gate; the app never self-merges into a book it cannot write.
2. **Has write-actant, but same-yObj conflict (or `base_ambiguous`) → `pull_request`** (report-first;
   the fork carries the deferred `vcs_merge_state`, the handoff).
3. **Has write-actant, disjoint-path clean merge or fast-forward → self-merge** (bare anchor) —
   *subject to the lock-ownership rule* (4).
4. **The lock-ownership rule (built — `KilaiLocal.push`).** Even with a write-actant and a clean merge,
   the anchor must ACQUIRE the channel's commit-thread lock, and **its atomic acquire outcome is the
   decision** — kilai never pre-reads the lock holder (a read-then-act is a TOCTOU; there is no
   `commit_lock_holder` chain read). Lock free → acquire + anchor (self-merge); already ours → anchor;
   **held by ANOTHER writer → the pallet returns `AlreadyLocked`, a bounded transient (~1 block); after
   the retries exhaust it is still held → file a `pull_request` (`kind="contended"`) rather than keep
   contending** (`on_contention="pr"`, the default). You never jump another writer's in-flight commit.
   (A *moved base* — `Mismatch`/`res.halted` — is the different branch: merge + re-anchor, not a PR.)
5. **CODE book, protected-branch advance → ALWAYS a `pull_request`**, human-gated, regardless of
   mergeability (§7). Self-merge of an executable's protected branch is forbidden.

`pull_request` is deliberately outside the auto-approver's `SUPPORTED_KINDS` — no `decision_policy`
rule can auto-sign a merge (`tests/test_pull_request_governance.py` locks this). The lock read is
app-layer politeness; the on-chain CAS remains the correctness wall
(`docs/anchor-concurrency-audit.md`).

## 4. The delegated-auth boundary — the sanitization contract (the crux)

A public-facing app server holds **its own actant key** and writes on behalf of an untrusted caller
who is **not** an actant. That key is a **capability amplifier**: it can write things the caller never
could, so **the server's validation IS the security wall** — not the chain, which only checks that
*some* actant signed. Any app crossing this boundary MUST satisfy this contract; a sloppy one lets the
public write arbitrary yObjs under the server's authority.

**Required (must-address):**

- **Authenticate the caller cryptographically.** Never trust a client-supplied identity field.
  (Concretely: do **not** expose the principal-trusting `/authorize` across the boundary; use the
  R3 device-signed `/authorize-request` path or the api-participant lane below.)
- **Per-kind params schema, validated at ingress.** A request/intent's `params` is caller-controlled;
  today `ingest_filer` forwards it verbatim into an opaque `{"type":"object"}`. Each kind MUST name a
  **closed params shape** (fields, types, closed vocabularies) validated at drain — the sanitization
  contract. Re-check every closed vocabulary at **decision time**, not just authoring (the `x:enum`
  wall lesson).
- **Decision-time authority wall (tier × kind).** The "which authority may fulfil which kind" split is
  only a comment today. Make it a **per-request-book kind allowlist enforced at BOTH ingress
  (reject-at-drain) and fulfilment** — separate "may write this book" from "may request this
  governance kind here."
- **Fail-closed scope for amplifying kinds.** Any auto-delegable capability-minting kind
  (`stream_capability`, and any future auto-merge kind) MUST require a **non-empty `scope.books`** on
  its allow-rule; a rule with no scope is a blank check across every book and MUST NOT match.
- **Entitlement recheck at execution.** `grant_read`/`grant_write` (and every capability kind) MUST,
  independent of any matched policy, re-verify book-side entitlement at execution — the
  `stream_capability` "re-verify actant-hood on chain at execution" gate, generalized.
- **Least-privilege amplifier key.** Prefer a **dedicated, minimally-funded, minimally-scoped signing
  identity per autonomous service** over the operator's full custodian key, so a compromised service
  cannot reach `grant_balance`/`create_book`/validator ops.
- **Replay defense.** `seen_nonce` (or equivalent) is **required**, not optional, on any public write
  ingress, with retention ≥ the max request age, and idempotency across the leash so a day-shifted
  re-ask cannot silently redraw a spent quota.
- **Re-verify at anchor + idempotent retries.** The server's actant-hood and the caller's delegated
  authorization are re-verified at the push/anchor decision point (the chain's authorize + CAS is the
  wall; the pre-check is only an optimization); a retried public call dedupes to one effect.

**Reference contract (adopt this shape):** the api-participant lane
(`services/*/api_participant.py`, `uploads.py::_authorize_api`) — **write-only**, **one filer per
scope** (`API_FILER_SCOPES`), reads never accept an api key, **None-on-any-failure** (no oracle), and
an **enforced** (not advisory) rate limit. It is the tightest existing instance of the boundary; new
apps should mirror it.

## 5. Concurrency & staleness

- **How an operator learns its book's policy — the channel config (BUILT).** The custodian holds a
  per-mnembook `channel_config` record in its principal book (the source of truth,
  `physical/channel_config.py` + `PrincipalBook.define/file/list_channel_config`), and PUBLISHES it —
  content-first, PUBLIC/unsealed — to the channel's on-chain `functional_metadata`
  (`MnembookClient.set_functional_metadata` / `channel_functional_metadata`, extrinsic #19; the pallet
  enforces the pointer target be an existing arikuri). ONE-WAY custodian→channel. An operator reads it
  at startup with `read_channel_config` — a chain read + a store read, **no content key** — and
  operates per policy. **`channel_config` is ADVISORY** (e.g. `protected_main` asks operators to PR
  rather than self-merge); the ACTANT SET is the hard enforcement (§3–4). Config expresses intent; the
  ACL enforces.
- **Write-correctness vs read-your-writes are different guarantees. State both.** WRITE correctness is
  guaranteed by the pinned-CAS/HALT rule regardless of staleness — a stale fork just HALTs and retries,
  loses nothing. READ-your-writes is **NOT** guaranteed across instances: instance A's post-push
  in-process `known_root` is A's alone; a follow-up request landing on instance B reads B's older fork
  base (and possibly a lagging chain-read replica). An app that must reflect a just-made change MUST
  either read through the **live chain root** for that read, or route the follow-up to the same
  instance (sticky), or accept eventual consistency explicitly.
- **Fork-freshness / cadence.** A long-lived instance's fork can accumulate an unboundedly deep
  unpushed branch and drift arbitrarily far from origin. Discipline: **push (or fetch-and-FF) per unit
  of work**, not in large batches; bound how stale a fork may get before a forced re-sync; treat a fork
  as abandonable at any time.
- **Projection-before-advertise ordering.** Push-to-receivers is advisory and decoupled from the CAS,
  so a chain-attested root can momentarily reference bytes the master index cannot resolve yet. The
  serving invariant: **the master-index projection (and the serving node's closure) for a root MUST be
  durably landed before that root is advertised as servable.** (`one-master-index-per-channel`: a
  fork's local index is private scratch, never a competing master; the chain root is truth.)
- **Startup lock-reconciliation.** Ephemeral hosts make mid-anchor death routine; a SIGKILL between
  `request_commit_lock` and the releasing CAS orphans the commit-thread lock. Every app that anchors
  MUST, on start (or on an `AlreadyLocked` that does not clear within a bounded wait), reconcile a
  stale lock on its own channel via the Root `force_release_commit_lock` before proceeding.

## 6. Failure, idempotency, external effects

- **Two anchor paths, two recovery stories — state which one an app uses.**
  - *Drain path* (`Stack.drain_chain_writes` + the outbox): recovery is automatic — the resident drain
    self-heals via the idempotent `current == to_root` skip and re-drives head-of-line; the app does
    nothing on restart but re-run the drain.
  - *Synchronous push path* (`KilaiLocal.push`, no outbox): on restart the app MUST **re-read the live
    origin root** and redo — the fork is throwaway, and `kilai.json`'s `known_root` is a **cache, never
    authoritative** (every push re-reads the live root before pinning any CAS base).
- **External side-effects are at-most-once against an at-least-once-safe state store.** The treebook
  gives crash-safe *state* (root advances iff all arikuris landed + recoverable), **not** exactly-once
  *effects* (send email / charge card / call a service). Mandatory discipline: (a) **effect-after-
  anchor** ordering — never emit an effect before the anchor that authorizes it; (b) an **effect
  outbox with idempotency keys** — do not fire effects inline on the success branch (the messenger
  `/send` webhook does exactly that and is neither exactly-once nor restart-safe); record the intended
  effect, fire it from a separate at-least-once worker keyed so a redelivery is a no-op.
- **Re-drive idempotency.** Re-cloning + redoing work is safe for the *tree* (content-addressed, dedup
  by kuri). It is **not** automatically safe for out-of-tree state (a monotonic allocation, an external
  effect) — those need the push-time validation (§2) and the effect outbox above.

## 7. Book-as-CODE (the unproven extension — execution layer NOT built)

The "a mnembook can be code" claim is real as *storage* and false as *execution* today:

- **A code-book is DATA AT REST. Nothing in the system executes one.** `materialize` only projects
  branch content into the in-tree `/worktrees/<branch>/`; there is **no** checkout-to-disk, no
  interpreter/runtime boundary, no process that reads `/worktrees/main` and runs it. This step is
  **not yet built** and the doc says so plainly. The runtime operator (§8) is where it would live:
  *what* process, on *what* host, under *what* interpreter, reads the materialized tree and runs it.
- **Self-merge of code is forbidden.** Advancing a code-book's protected branch = shipping a new
  version of a running app; that MUST be a human-gated `pull_request` (§3.4), never a bare self-anchor —
  otherwise an unattended process ships itself.
- **Supply-chain trust is separate from anchor authenticity.** A signed anchor attests *who anchored*,
  not *that the code is safe to run*. A puller MUST verify the anchoring signer against an **allow-list
  of trusted publisher addresses** before executing, not merely that the root is chain-valid.
- **Two version axes, not one.** A running app has a **runtime version** (the code/interpreter/deps a
  host is actually executing — today a git checkout + venv, *not* a book-pull) and a **data-book
  version** (the schema/root it reads). Keep them distinct and mandate a compatibility gate; config-in-
  inventory (slice B) versions *config*, not the binary.
- **Do not over-generalize.** "Same for app/agent/human/server" holds for book-as-DATA (the proven
  exemplars — messenger, intake, stream-capability — are all data). It does **not** hold for a server
  that executes pulled code; that is case (B), unproven, and carries every gap above.

## 8. Skill topology

- Distinct from **mnem-application-creator** / `docs/mnem-application-pattern.md` (BUILD-time: the
  five-layer app + install-as-skill model) and from **mnem-project** (a book's goal-driven lifecycle).
- **Orchestrates** `yettagam-software-design` (yObj/ytype shape + validation — note: there is no
  separate "yettagam-software-operator" skill; design is the one that exists) and `kilai` (tree/commit/
  push). There is no runtime *skill* yet; if one is added it must own what neither delegate provides:
  the execute-the-checkout step, the runtime/data compatibility gate, the trusted-signer allow-list,
  the delegated-auth sanitization contract (§4), the external-effect outbox (§6), and startup lock-
  reconciliation (§5). Not "thin."

## 9. Proven vs open

**Proven (shipped + tested):** the clone/fetch/commit/push loop and the pinned-base anchor
(`test_kilai_local.py`); the lock-ownership rule — free→acquire, mine→anchor, held-by-another→retry-
then-`contended`-PR (§3.4; `test_kilai_local.py`); no-lost-write / CAS-chain integrity / orphan-freedom
under concurrent writers + crash points, over the thread-safe fake (`test_concurrent_actants.py`,
`test_orphan_prevention.py`, `test_anchor_crash_points.py`); the `pull_request` governance flow, always
human-gated (`test_pull_request_governance.py`); the same invariants against a **live chain + real GCS**
on acme testnet (`ops/live-loadtest-<tenant>.py` — attended; smoke + N-distinct-actant concurrency +
drain/anti-clobber).

**Open / not-yet-built:** the code-execution boundary (§7) and its supply-chain + version gates; the
sanitization contract (§4) as enforced code (today partly convention); decorrelated backoff/jitter + a
shared `anchor_with_rebase` inside `KilaiLocal.push`'s HALT loop (the `contended`-PR escape now bounds
it, but the retry itself is still a tight loop); push-validated monotonic allocation (§2); the effect
outbox (§6); read-your-writes routing (§5); a `mnem-application-runtime` operator skill (§8).

## 10. The `app_runtime` descriptor + build phases (in progress, 2026-07-07)

The runtime binding is a concrete book-local yType — `physical/app_runtime.py` (`build_app_runtime`,
`test_app_runtime.py`). It ties §1 together and holds the three identities apart: `owner` (the provisioning
operator / code-pusher), `runtime_address` (the app's OWN actant key — the §4 amplifier), and the CUSTODIAN,
the **infrastructure controller** (holds the record, mints `runtime_address`, provisions, watches the code
book to rebuild, gates the mainnet promotion). Shared fields: `code_book` (the kilai repo the runtime
executes, READ-only), `trusted_publishers[]` (§7 allow-list), `runtime_version`/`data_book_version` (the two
version axes §7), `secrets_ref`.

**Two environments, one code book — the promote-to-mainnet model.** The SAME source is promoted; only DATA
and HOST differ. `environments: {testnet, mainnet}`, each with its own `host`, `data_books[]` (runtime =
actant HERE), `endpoint` (the ONE index+media pair), `ingress`, `status`, `cloudrun_ref`, and `permanent`:

- **testnet** — provisioned IMMEDIATELY on a subdomain at create (the operator experiences a live app at
  once), writes its own testnet data book, decommissionable. Iterate here: push code → the custodian's
  watcher redeploys → see the change.
- **mainnet** — stood up on PROMOTION (operator asks, custodian deploys), on a `permanent: true`
  hard-to-decommission host (the `mnem-domains` mainnet-freeze / the `retire_domain` permanence gate),
  writing its own mainnet data book. The operator keeps testing on testnet; mainnet only ever writes the
  mainnet book (dev/prod data isolation). A deployed instance is told WHICH env it is (an env var); that
  binds it to that env's data books — the gate's target-wall is **env-scoped** (`runtime_can_write(.., env=)`),
  so a testnet instance can never write the mainnet book.

**Three invariants enforced structurally at build:** (1) `code_book` MUST NOT be a data book in ANY env — the
runtime cannot write the code it runs (§3.5/§7); (2) a `status="running"` env REQUIRES a non-empty
`trusted_publishers` — the fail-closed supply-chain gate (§7); (3) the `mainnet` env MUST be `permanent: true`
— retire only through the mainnet decommission gate. Helpers: `runtime_can_write(.., env=)`,
`is_trusted_publisher`, `is_permanent`, `environment`.

The operator lifecycle this expresses: **create → scaffold (code book + testnet data book + live testnet
subdomain) → iterate (push code, custodian redeploys testnet) → promote (request mainnet → custodian deploys
the permanent mainnet host + its own data book).**

The phased build this doc drives toward (each phase testable before the next):

1. **`app_runtime` descriptor + invariants + two environments** — DONE. Schema-first config, offline-tested.
   The backbone the rest binds to.
2. **The §4/§6 harness** — DONE (`services/app-runtime`): the per-kind params registry, the replay
   nonce-store, the effect outbox, and the env-scoped sanitization `RuntimeGate` (authenticate → authority →
   env-scoped target wall → params → replay → vocab recheck → live entitlement), UNIFORM reject, two auth
   lanes (R3 + api-participant). Adversarially reviewed, 0 confirmed bypasses.
3. **The runtime template** — a Cloud Run app skeleton that loads its identity + this config for its `env`,
   clones the code book, gates public requests through the harness, and writes its env's data books via
   `runtime_address`.
4. **The custodian side** — mint `runtime_address` (`provision_agent`/`provision_principal`); a **create =
   scaffold** flow (code book + testnet data book + immediate testnet subdomain deploy); extend
   `publish_application` to deploy the template bound to an `app_runtime` env; the **rebuilder agent**
   (`watch_subscription` on the code book → verify the anchoring signer ∈ `trusted_publishers` → rebuild +
   redeploy); and **promotion** (testnet→mainnet: deploy the permanent host + bind the mainnet data book,
   through the `mnem-domains` mainnet-freeze). This is where the code-execution + supply-chain gates (§7)
   become real.
5. **The creator side** — push-code-to-book (kilai; protected-branch advance = human-gated PR, §3.5) +
   `mnem-application-creator` wiring, and provisioning additional data books via the request book (recorded
   back into the `app_runtime` config).
