# Deploying the service side: custodian realities

> Moved word for word from `SKILL.md` of `mnem-application-creator` (hone step SK2, `docs/design/hone-mnem-application-creator.md` §6). **Load this when you are about to ask the custodian to build or deploy, or a deploy has failed.**

> **The GCP deploy layer delegates to `mnem-gcp-deploy`.** When a layer touches Cloud Run / Cloud Storage
> IAM / Secret Manager / Cloud Tasks — building the image, shipping a revision, wiring secrets, reading a
> failing app's logs — follow `mnem-gcp-deploy` (the footgun ledger + correct patterns), don't re-derive
> the mechanics here.

## Deploying the service side — custodian realities (learned the hard way)

If the app ships or EXTENDS a service (a new media-server namespace, a Cloud Run app, a platform
surface like `<app>.mnem.com`), four things bite — set them as expectations up front:

> **First decide the PLATFORM, because it fixes the code-book layout.** The governed deploy path takes
> `platform ∈ {cloud_run, app_engine}` (default `cloud_run`), and under `app_engine` an `ae_env ∈
> {standard, flex}` that is REQUIRED with no default. The three shapes are not interchangeable:
>
> | target | the code book must contain | fulfilment |
> |---|---|---|
> | **Cloud Run** (default) | `Dockerfile` at the branch root | `gcloud run deploy --source` (`custodian_toolbox.tools.deploy`) |
> | **App Engine flex** | `Dockerfile` **+** a minimal `app.yaml` with `env: flex` | `gcloud app deploy` (`physical.appengine`) |
> | **App Engine standard** | `app.yaml` + vendored sibling sources + `requirements.txt`, **NO** Dockerfile | `gcloud app deploy` + the row-18 import preflight |
>
> Choosing App Engine has three consequences worth saying out loud before the code book is shaped:
> **(1)** the deploy becomes **non-delegable** — always human-prompted, no standing `decision_policy` rule
> can auto-fulfil it, because `gcloud app create --region` is irreversible; **(2)** **flex holds ≥1 VM
> continuously** (`runtime_class: vm`), so it never scales to zero and it costs money at rest; **(3)** the
> App Engine **application and its `default` service can never be deleted**, so teardown reaches only
> services and versions. Full path + footguns: `mnem-gcp-deploy` §8 and ledger rows 18, 19, 25–29.

- **The code-book deployable layout: a `Dockerfile` at the branch root** (Cloud Run and App-Engine-flex;
  App-Engine-standard is the exception — see the platform table above). A deploy materializes the code
  book's tree at the trusted root and runs `gcloud run deploy --source` (Cloud Build builds the image from
  that root Dockerfile). So what you push into the code book (via `kilai` / operator-push) must have a
  **`Dockerfile` at the branch root** + whatever it needs to build. The concrete build/deploy arm is the
  custodian's `deploy_service` tool (`custodian_toolbox.tools.deploy`), which a custodian runs; there is no
  automatic push-triggered rebuild today (that loop is designed in
  `docs/kilai-actions-deployer-design.md`, not built).
<!-- verify: stale? "enforcing it automatically is part of the unbuilt rebuild loop" may no longer be true (open question Q8) -->
- **Trusted publishers — usually just `["*"]` (the code book's actant set).** Only a root anchored by a
  trusted publisher should be deployed. The chain ALREADY gates anchoring on the code book's actant set (only
  an actant can move the root), and the custodian curates who is an actant — so for most apps
  `trusted_publishers == ["*"]` is right: any actant-anchored root is trusted BY CONSTRUCTION, and the
  anchoring signer need not even be read. Reserve a NAMED allow-list for the stricter case where only SOME
  actants of the code book may trigger a production deploy. (Recorded on the `app_runtime`; enforcing it
  automatically is part of the unbuilt rebuild loop — today the custodian is the gate.)

- **⚠️ The grown deployable lives ON THE CODE BOOK, NOT in the mnem-archivist repo.** The code book (ch_N) IS
  the app's source control — every anchored root is a version. Author against a LOCAL WORKING COPY (a
  checkout, e.g. `~/.mnem-archivist/<app>/codebook/`), test it there, then push to the code book via the
  durable operator push. NEVER commit an app's grown `server.py`/`runtime.py`/`Dockerfile`/business logic to
  the PLATFORM repo — the repo holds only the mnem-* packages (the wheels) + the `apps/starter-fastapi`
  template a fork inherits. (Committing loops' deployable to the repo + PR-ing every change was a real
  mistake — the code book is the SCM, the repo is the platform.)

- **An app can have MULTIPLE code books — one per code artifact, all under the ONE app.** The server/runtime
  deployable is one code book; the DESKTOP/mobile CLIENT (e.g. loops' Swift mac streamer) is its OWN separate
  code book under the same app — NOT the platform repo, and NOT a separate GitHub repo. Each is versioned
  on-chain (its anchored root is its version) and pushed via the durable operator push. Only the code book
  that IS a Cloud Run deployable (Dockerfile at root) is wired into the rebuilder; a client source book is
  distributed/built differently (no rebuild-loop deploy). So "app = a code book + a data book" generalizes to
  **app = one-or-more CODE books (server, client, …) + one-or-more DATA books**, all registered under the app
  (`register_book(app_id=…, role="code"/"data", purpose=…)`).

- **The operator→custodian code-book push — get ALL of these right (learned live on loops).** An operator
  pushing a deployable code book from a laptop has to nail these together, or the deploy fails downstream in
  ways that only show at build/run time:
  1. **Files at the BOOK ROOT, not `/worktrees/<branch>/`** — `make_treebook_checkout` writes each leaf to
     `<workdir>/<path>` then `gcloud run deploy --source <workdir>`, so the Dockerfile must land at the
     checkout root. Push a plain root-level tree, not kilai's branch-worktree layout.
  2. **Write DURABLY to the authoritative bucket, never the media node's local disk.** Two ways to be durable,
     by whether the pusher holds bucket creds (the tier model — `docs/content-plane-simplification.md §4`):
     - **tier-2 (credential-less operator push, the default for a laptop push):** the **index-minted signed
       PUT** (`content.gateway_backend.make_gateway_put` → `POST /authorize-write`), NOT the media accept
       route (ephemeral local store → orphaned when the content plane moves; a real loops incident). This
       broker path stays correct + first-class for any party without a prefix SA.
     - **tier-1 (a creds-holding push):** a pusher that already holds a prefix-scoped SA on
       `gs://<deployment>-content/<app>/` writes the closure DIRECT (create-only, `ifGenerationMatch=0`), the
       index never in the loop — same durability, no broker hop. This is the same capability the deployed
       runtime uses once cut over (see the tier-1 write path below); `install_app(content_store_ref=…)` is
       what binds an app to that prefix.
     Either way, VERIFY by fetching a file back FROM the bucket + unsealing it before the custodian builds.
  3. **Private-repo deps → custodian-injected wheels** — the custodian drops version-matched wheels at
     `<workdir>/mnem-wheels/`; the Dockerfile `COPY mnem-wheels/` + `pip install --find-links ./mnem-wheels
     mnem-content mnem-index …`. `gcloud run deploy --source` can't `git+https` a private repo.
  4. **Re-collect the book key right before the push** (`ops/collect-keys.py`) — a re-minted/rotated key
     means a stale seal the deployer can't unseal.
  5. **Anchor shape**: `update_custodian_metadata(ch, from_kuri=<live chain root>, to_kuri=new_root,
     commit_kuri=new_root, signer=…, release_lock=True)`; `from_kuri` is the CAS base (no tree-load
     needed, so a fresh root cleanly replaces an orphaned one). Since metarium v5 the call writes
     `to_kuri`+`commit_kuri` as arikuris ITSELF (pre-`add_arikuri`ing them is a harmless no-op); on a
     commit+root-only channel (`adhoc_arikuri_allowed=false`) it needs no lock either — one extrinsic.
  6. **The runtime MUST survive an EMPTY book** — every fresh deploy starts empty; a read/viewer endpoint
     walking a never-filed book raises `NotInTree` (or `KeyError` via `stream.get_session`) → a 500 on the
     first request. Guard: `GET /live`→`[]`, a playlist→a valid empty playlist. (loops 500'd on `/live` live.)
  7. **Add a `GET /` route** — Cloud Run's default probe hits `/`, not `/healthz`; a `/healthz`-only service
     returns a frontend (GFE) 404 at the root.
  8. **Test the PACKAGED form** — the custodian builds the app's deps as WHEELS; a method the app imports but
     that isn't in the shipped package fails only at deploy (loops: `Stack.book_for` was absent from the
     bootstrap wheel — the source-green-vs-installed-green gap).

- **⚠️ Adding a secret to an EXISTING service: `--update-secrets`, NEVER `--set-secrets`.** `gcloud run deploy
  --set-secrets` REPLACES the service's entire secrets mapping — every previously wired secret env var AND
  secret volume is silently dropped (loops v2, 2026-07-12: a `--set-secrets` deploy killed
  `MNEM_RUNTIME_MNEMONIC`, the session secrets, AND the `/secrets/keyring.json` volume — two dead revisions,
  caught only by the app's `configured:false` surface and a 500 on `POST /verify`). `--update-secrets` merges.
  After ANY deploy that touches secrets, diff the new revision's env + volumes against the prior one
  (`gcloud run revisions describe`).

<!-- verify: stale? "PREPARED, not yet deployed" below may no longer be true (open question Q8) -->
- **The DEPLOYED RUNTIME's write path — two stacks by tier; NEW apps default to tier-1 (direct), the
  gateway `put=` path is the fallback.** The content-plane simplification (`docs/content-plane-simplification.md
  §4/§10.4`) makes a first-class deployed runtime a **tier-1 creds-holder**: it writes its OWN prefix of
  `gs://<deployment>-content/<app>/` DIRECT under its workload-identity SA, tree-walks + CASes the chain over
  any RPC, and the **index is never in its write loop** — the entire §1 authorize-per-object class is gone.
  - **Tier-1 (the default for new apps):** build the runtime's stack in **direct cloud mode**
    (`CloudObjectStoreBackend` over the `gs://` ref, per-book prefixing) — **no `HttpGatewayBackend`, no
    `put=`**. The switch is `MNEM_CLOUD_STORE_REF=gs://<deployment>-content/<app>` (set ⇒ tier-1; unset ⇒
    the gateway fallback below). This binding is recorded by `install_app(content_store_ref=…)` in
    `app_runtime.environments.store`; the deploy carries `--service-account <app-runtime SA>` (workload
    identity — `gcloud_run_deploy_argv` supports it). The worked cut-over for loops (worker on ch15,
    sequence + rollback) is `ops/loops-tier1-cutover.md` — PREPARED, not yet deployed: until that
    push+deploy lands the DEPLOYED loops worker still runs the fallback stack below.
  - **Tier-2 (the gateway fallback, for a runtime WITHOUT a prefix SA):** if the app's server builds its
    content stack as `HttpGatewayBackend(media, bu, mint)` with **no `put=`**, every request-time write
    (`/signup`, `/go-live`, `append_segments`) falls back to the media ACCEPT route → the media server's
    EPHEMERAL local disk, never GCS (loops go-live/signup 500s, 2026-07-08). On Cloud Run (stateless,
    multi-instance, recycled) a later read on another instance then 500s intermittently — `unknown kuri …`
    or `authorize-request failed (0): read operation timed out` (same root, different spot). **Wire
    `put=make_gateway_put(index_base=…, **r3)` into the `content_backend_factory`** (the runtime key already
    anchors the books, so its actant-gated `/authorize-write` is authorized). This path stays correct + kept
    for runtimes that hold no prefix SA — it is the fallback, not the aspiration.
  Either stack: **VERIFY with a FRESH-INSTANCE read-back, never a same-instance round-trip** — a same-instance
  test passes on the ephemeral disk and hides the orphan. And note the trap that lets this ship silently: a
  deployment-wide orphan HIDES behind the deployer (the worker runs fine because the deployer materialized the
  tree from a store that still held the blobs at deploy time; the orphan only surfaces on a fresh gateway
  read). Recovery needs the party that holds the blobs + owns the deploy layout — if you can't clone the
  orphaned base or confirm flat-vs-branched layout, hand the one-function fix to the custodian rather than
  blind-push a live code book.

- **The DEPLOYED RUNTIME's READ path + request-path performance — resolve via the INDEX, build the stack
  ONCE, keep session writes LOCK-FREE (learned live on example-project).** A serving runtime is a long-lived
  multi-instance process behind a load balancer, NOT a CLI invocation — three things that are fine in a script
  will melt it under a crowd:
  0. **A PER-FOLDER LISTING DESCENT IS A TREE WALK, AND IT IS THE ONE THAT HIDES.** This is the operator's
     standing instruction — *"I have been asking for the index to be used for queries — you go back to using
     tree walks"* — and the reason it keeps needing repeating is that the defective shape LOOKS compliant.
     `list(folder)` IS an index query. Calling it once per folder while descending a shard tree is therefore
     a walk built out of index queries, and every individual call passes any review that asks "does this use
     the index". Measured on a live feed: `/feed/<YYYY-MM>/<DD>/<aa>/<bb>/` cost **~273 round trips a day,
     2516ms of a 5.9s cold load**. The index was being used as a filesystem.

     **The query that replaces it already exists.** `GET /books/<book>/list?ytype=<type>` switches the page
     from "this folder's children" to **this BOOK's entries of that yType, spanning every folder** — one
     call, newest-first, `order=asc` for the other direction, `cursor` to page. It rides the composite
     `(ancestor, ytype, sort_key DESC)`, which is **generic over ytype: a new type needs no new index**.
     Same feed, re-cut onto it: **50 folder listings → 0**, which-reels 2516ms → **353ms**, same items in
     the same order.

     **Three things that follow, and each has cost a defect:**

     - **Shard your paths so PATH ORDER CARRIES THE MEANING**, because `sort_key` is path order. An index
       keyed on the date a record is ABOUT (a meeting's `starts_at`, a task's `due`) is then answerable by
       one ascending ytype query; one keyed on filing time can only ever answer "most recently entered".
     - **A ytype query is BOOK-WIDE — it does not scope by ancestor** (the Datastore path omits the ancestor
       deliberately). So two indexes that share one yType cannot be told apart by it. If you have two
       ordering indexes, give them two yTypes; discovering this after both are written is a migration.
     - **"We never call `walk()`" is not the claim.** A module can be free of `walk` and still descend a
       tree one listing at a time. The check is the NUMBER OF ROUND TRIPS for a read, not the absence of a
       function name — count them in a test, against a fixture big enough for a descent and a query to give
       different numbers.

     The tree read stays as the fallback for a caller with no row in hand (offline, local mode, a repair
     tool). It is not the read path for a page.

  1. **READS resolve path→kuri via the MASTER INDEX, never a tree walk.** `GET /books/<book>/list?folder=<parent>`
     returns the folder's `{path, kuri}` children (O(1), watcher-maintained to the live root); pick your leaf's
     kuri and fetch it BY KURI (`archiver.retrieve(kuri)` / `RemoteReader`). Do NOT `book.load(root)` +
     `book.retrieve(path)`: with the gateway backend `load` fetches EVERY folder node over HTTP to walk the
     tree, and a session-write app advances the root every window, so a tree-walking reader re-walks the whole
     book on essentially every request → the instance stalls and flaps. Wrap this as an `IndexReader` that
     mimics `TreeBook`'s read surface (`.retrieve(path, key)`, `.archiver`, `.channel_id`) so your model's
     readers take it UNCHANGED (and unit-test them against a real `TreeBook` — same interface). It replicates
     `_content_kuri`: a sealed `file()` leaf IS the sealed content (unseal the fetched bytes); an ingested
     leaf carries `source.ypath` → fetch that content kuri. Reads become HTTP-only → lock-free + concurrent.
  2. **Build the content stack ONCE per process, not per request.** A fresh `SubstrateInterface` websocket +
     `KeyRing.load` + `build_stack` per request cost ~8s warm / 80s+ cold and flapped the min-instance under a
     small burst. Build it in a cached module singleton, warmed from a FastAPI `startup` hook so the instance
     is `ready` before it takes traffic; memoise immutable content (web-opt images, identity yObjs) in-process.
  3. **Keep the SESSION-WRITE request path LOCK-FREE — that IS the pattern's point.** Staging is chain- AND
     substrate-free (seal + `store.put`, no tree mutation: `ActionSession.add` for a media append, or
     `archiver.archive` + `ActionSession(...).log.record_add` for an ENTITY-yObj re-version — point 6) and
     `record_and_schedule` is an independent create-only PUT + an idempotent named window task, so concurrent
     requests NEVER wait on each other. The ONLY serialization is the on-chain commit-thread lock, held by the
     COMMITTER at window close — never a user request. A global app-lock around the write defeats the design;
     the process lock is needed ONLY around the one-time `boot` (the committer runs on its OWN fresh stack —
     point 5 — so it needs no shared lock either). Aggregate throughput scales horizontally: Cloud Run spins
     more instances; the chain's commit-thread lock serializes their anchors.
  4. **The committer on a PUBLIC service authenticates with a SHARED SECRET in a CUSTOM header — NOT OIDC, NOT
     Cloud Run IAM.** IAM auth (`--no-allow-unauthenticated` + `run.invoker`) is service-wide (all-or-nothing),
     so a service that must stay public for its users (QR check-in) can't IAM-gate just `/commit-window`. And
     app-level OIDC does NOT work either: **Cloud Run AUTHENTICATES + STRIPS an `Authorization: Bearer <Google
     OIDC>` whose audience is the service BEFORE the container sees it — even on `--allow-unauthenticated`**
     (verified live on example-project: the token never arrived, the committer 403'd, the Cloud Tasks queue
     wedged with the commit never landing). So carry a high-entropy secret in a CUSTOM header (`X-Commit-Secret`
     — Cloud Run forwards custom headers verbatim): the Cloud Tasks task + the Scheduler janitor set it via
     `http_request.headers` / `--update-headers` (NOT `oidc_token`), the app checks it with `hmac.compare_digest`,
     fail-closed once set. A secret (not identity) is proportionate because the harm surface is tiny even if
     leaked — the committer only anchors actions ALREADY staged in the runtime-SA-write-gated scratch, and is
     idempotent. Keep the secret in Secret Manager; never in the request book or the code.
  5. **The committer needs a FRESH chain connection per call.** A serving process's cached `SubstrateInterface`
     websocket dies while idle — nothing else uses the chain post-boot (reads are index/HTTP, staging is
     chain-free) — so the committer's anchor hits `BrokenPipe`. Build a fresh stack per `/commit-window` (it's
     low-frequency + background; the user's ACK already happened) rather than sharing the boot connection.
  6. **Cloud-Run IAM gotcha for the session scratch: `objects.list` needs the `objectListPrefix` condition.**
     The committer (and any listing overlay) calls `objects.list` on `sessions/`, but an `objectAdmin` grant
     conditioned on `resource.name.startsWith(".../objects/<app>/")` does NOT authorize a bucket-level list —
     add a binding conditioned on `api.getAttribute("storage.googleapis.com/objectListPrefix","").startsWith("<app>/")`.
     A read path that GETs the specific `sessions/s<w>/<id>.action` key DIRECTLY (the read-your-write cache,
     next bullet) avoids needing list at all — reserve list for the committer.

- **Grant the app its content-store prefix (tier-1 provisioning) + deploy with its SA.** For a new app on
  the two-bucket content plane (`docs/content-plane-simplification.md §3`), provisioning has two extra steps
  the custodian runs alongside the deploy:
  1. **Provision + grant the prefix.** `ops/provision-content-plane.sh` stands up the deployment's two
     buckets (`gs://<dep>-content` private + `gs://<dep>-public`) and the create+get `mnemContentWriter`
     custom role (create+get only — **no delete** ⇒ write-once, **no list** ⇒ readers tree-walk); then
     `ops/provision-content-plane.sh grant <app> <sa|->` binds a prefix-scoped SA to
     `gs://<dep>-content/<app>/` (a trailing-slash-audited IAM condition — the `<app>/` prefix is stable
     forever, so adding a book never re-touches IAM). `install_app(content_store_ref=…)` records the binding
     in `app_runtime.environments.store`.
  2. **Deploy with `--service-account`.** The tier-1 runtime authenticates as that SA via **workload
     identity** — the deploy plan carries `--service-account <app-runtime SA>` (`gcloud_run_deploy_argv`
     supports it); no key file to distribute or rotate.
  Reachability GC + per-prefix usage are the custodian's, not lifecycle age-rules: `ops/orphan-gc.py`
  (dry-run default, grace window; reaps only what's unreachable from the live root) and `ops/prefix-usage.py`
  (per-prefix usage/cost alerting).
- **Apps with PUBLIC content — decide visibility BEFORE the first public byte; the mirror is gated.** If the
  app serves any tier-3 public content (a public stream, a public page), it writes cleartext to
  `gs://<dep>-public` fronted by a CDN. That mirror is the one plaintext path in the design, so the runtime's
  public write goes through `content/public_mirror.py` — `PublicMirrorWriter` gates every plaintext byte on
  the marking being **exactly `public`**, re-read from a chain-root-pinned resolve (`anchored_visibility`;
  unresolvable ⇒ deny), never a request param or in-memory flag. Publishing is a **one-way door**: public
  objects are write-once and the runtime holds no delete, so `public → granted` cannot un-publish what was
  served — **visibility is decided before the first public byte**, a live stream cannot retroactively narrow.
  De-publishing is a **custodian runbook** (`ops/depublish.py` — bucket delete + CDN purge), not a visibility
  toggle. `allUsers` on the public bucket = `objects.get` only, never `list`. Design the visibility marking
  into the record (Layer 2) as a signed, anchored field.
- **Ship the code BEFORE the request means anything.** A `publish_application`/`run_service` request
  does NOT carry code — it deploys whatever image the custodian builds. If your app extends the media
  server (a new route/namespace), the custodian must **rebuild + redeploy the media server from the
  merged code**; an old build silently returns a bare `404` on the new route. So: merge the PR to main
  FIRST, *then* file/deploy. Verify the route exists (a *shaped* 404/401, not a bare 404) before
  declaring it live.
- **⚠️ Source-tree-green ≠ installed-artifact-green — the deployed IMAGE is a different thing than the repo
  you test in.** Two real 2026-07-05 intake bugs both came from this gap: (1) a Python package's runtime
  DATA files (`content/schemas/*.ytype` (now `mnem_core/schemas/`, in the mnem-core wheel), `content/taxonomies/*.json`) were present on disk so dev + the
  whole test suite passed, but `pip install` DROPPED them (no `[tool.setuptools.package-data]`) → the
  deployed image `FileNotFoundError`'d on the first request that touched a schema. (2) The deploy script
  never templated the service's discovery env vars, so it deployed "successfully" while fronting NOBODY
  (`GET /` → `"deployments":{}`). Two defenses, both cheap: **(a) test the PACKAGED form** — a test that
  `pip install`s the package (or asserts every `_BUNDLE`/data-dir file is covered by `package-data`), not
  just imports from source (`services/content/tests/test_packaging.py`); and **(b) SMOKE-CHECK the live
  endpoint after every deploy** — hit its discovery/health route and assert the expected content (the
  deployment name, a shaped response), and FAIL the deploy if absent (`deploy-intake.sh` now does this).
  "Deployed" is not "working"; prove the packaged artifact behaves before handing anyone the URL.
- **Service deploys are HUMAN-approved, not auto.** The reference auto-approver's allowlist is
  `{grant_balance, create_book, grant_read, grant_write}` ONLY. `publish_application` / `run_service` /
  `stop_service` are **not** in it — they route to the human custodian (they spend money + expose
  endpoints). So `create_book` auto-fulfils in seconds, but a service deploy sits `pending` until an
  operator runs their request loop and approves it. Tell the user this; don't poll forever for an
  auto-fulfil that will never come — nudge the human (a manual runbook), or deploy on a custodian you
  operate.
- **File service requests with `--params`.** `ops/file-request.py --kind publish_application
  --params '{"subdomain":"<sub>","service_kind":"media-server","ingress":"public"}'` — plain
  `--target`/`--amount` can't carry the subdomain/service shape.
- **Deploy is the CUSTODIAN's act.** A guest/joiner files the ask but cannot deploy on the custodian's
  infra (no creds, not their GCP). Route the deploy to whoever runs that deployment; if that custodian
  is unresponsive, hand over the manual runbook (`vendor/mnem-media-server/ops/deploy-tv.sh` is the
  media-server template) or stand it up on a custodian you control.
