---
name: mnem-application-installer
expose: operator
description: >-
  Install a mnem application INSTANCE onto a deployment. An install = the app ARTIFACT (its skill + book
  type + filer + wire kit, from mnem-application-creator or the store) PLUS its CONNECTION CONFIG — the ONE
  index+media endpoint it binds to, its book coordinates, and its keys/capability — allocated WITH the
  custodian. The SAME config is used whether the app is run or accessed locally or in the cloud, so the
  configured endpoint is the single master for its channels (this is how the master-data / one-master-index
  invariant is enforced, not hoped for). Use this WHENEVER: installing / enrolling an app instance,
  allocating or handing over its endpoint config, wiring a new book into a deployment's servers, setting an
  app up to run locally against a custodian's endpoints, or answering "how do I install / connect this app".
  DISTINCT from mnem-application-creator (which BUILDS the app type) and mnem-archivist-operator (which
  PROVISIONS the infra + allocates endpoints + owns scaling); this is the ENROLLMENT act that binds one app
  instance to one endpoint, files the install record, and restarts a service ONLY if the config demands it.
---

# mnem application installer

**Installation = artifact + config.** The artifact is what `mnem-application-creator` produced (the skill, the
book type, the filer, the wire kit). The **config is the connection** — which index+media endpoint this
instance binds to, its book coordinates, and the keys it presents. This skill performs the *enrollment*: it
allocates (with the custodian) or receives that config, files the install record into the book, wires the
deployment only where the app genuinely needs it, and hands back a config that works **identically local and
cloud**. Full model: `docs/mnem-application-pattern.md` → "The connection config".

> **This is the BINDING act — for both distribution modes (`docs/naming-and-taxonomy.md` §2/§4/§5).** The
> artifact you enrol traces back to a **book → release → listing**: a **book** (in a namespace; a project is
> optional) holds the directed work, a **release** is its kuri-pinned, publisher-signed snapshot (living in the
> book itself, the git-tag analog), and a **listing** is the discoverable offer that points at that release. Acquiring the
> artifact is `install_application`/`acquire_release`/`fork`; **binding it to an endpoint is THIS skill**,
> and it is the same enrollment for the two run-modes:
> - **install (application launch — UNBOUND).** The consumer runs code on *their own* data: the app binds
>   at launch, borrows the session's capability, and **owns no databook**. The config points it at a book
>   the operator already holds a seat on. No standing endpoint of its own.
> - **deploy (SERVICE — BOUND).** The consumer gets standing compute run *for* them: a service **owns** its
>   databook(s) + endpoint + keys + billing meter (today's `app_runtime` record; `runtime_class:
>   cloudrun|vm`). The config allocates those owned books + the tier-1 store prefix.
>
> One skill, one config shape, two bindings — the `who owns the data?` rule (§2) decides which. `expose_service`
> (a domain over a deployed service) is orthogonal, not a third mode. During the migration the graduated
> request kinds (`deploy_service`, `expose_service`, `install_application`, `acquire_release`) are additive;
> live code symbols (`app_runtime`, `install_app`) keep their names until Phase 4.

> **The GCP grants delegate to `mnem-gcp-deploy`.** When enrolling onto a Google Cloud deployment — the
> content-bucket create/get/LIST grants (LIST needs the `objectListPrefix` condition), `cloudtasks.enqueuer`
> on the queue, `run.invoker`, `secretmanager.secretAccessor`, and the queue+janitor+TTL provisioning — run
> the install checklist + footgun ledger in `mnem-gcp-deploy` rather than re-deriving the grants here.

> **The one idea.** A custodian may run several index+media servers; **each app binds to exactly ONE** (its
> config), and **each index+media hosts MANY** books. Adding an app is a new **config against an existing
> endpoint**, not a new server. Because the config is the same run/accessed locally or in the cloud, there is
> no local-vs-cloud index to reconcile. Install once, run anywhere, one source of truth — and that single
> source of truth is the **chain (root CAS) + the one shared content bucket**, with the configured index a
> derived, watcher-fed broker over them (see `store prefix` below and `docs/content-plane-simplification.md`
> §2). A **tier-1** runtime writes its channels directly to its store prefix and CASes the chain, never
> touching the index; the index is the master hop only for **tier-2** (credential-less) readers/writers of the
> app's private content.

## What a connection config contains (the install artifact)

The config is the thing you ship; nothing about "where to connect" is hardcoded in the app. It carries:

| field | what | example (loops on mnem-archives) |
|---|---|---|
| **index endpoint** | the ONE authoritative index API this instance reads/writes through (`MNEM_SHARED_INDEX_URL` / the index origin) | `https://index.mnem.com` |
| **media endpoint** | the content/stream gateway (+ `MNEM_VIEWER_BASE` for a stream app) | `https://loops.mnem.com` |
| **book coordinates** | the app's book(s): `book_uuid` + channel, one per instance | ch7 `6fb90875…` / ch8 `d0e45fdd…` / ch9 `cd593ec3…` |
| **keys / capability** | the content key(s) (delivered to the installer's verified principal → their principal book `keyring/<uuid>.yobj`; unwrapped with their enc-private), the R3 signing identity (their ss58 + device key), and for a media/stream app the capability path (minted by the index over the shared key) | keys delivered to ch6; R3 = `5Gnddj…` |
| **store mode** | how bytes land: cloud (`MNEM_CLOUD_STORE_REF=gs://…`) or local | `gs://<deployment>-content` |
| **store prefix (tier-1)** | for a creds-holding runtime: the direct-I/O binding to its own sub-tree of the shared content bucket — `store.ref` = `gs://<deployment>-content/<app>` and `store.service_account` = the prefix-scoped SA the runtime authenticates as. Recorded by `install_app(content_store_ref=…)` into `app_runtime.environments`; the deploy plan carries the IAM grant + `MNEM_CLOUD_STORE_REF` + `--service-account`. Absent for a credential-less (tier-2) install | `store.ref = gs://<deployment>-content/loops`, `store.service_account = mnem-app-loops@…` |

Same file, same values, whether the app runs on the operator's laptop or is accessed at the cloud endpoint.

> **Two bindings, two tiers.** The **endpoint pair** (index + media) is the app's **tier-2 / serving** binding — how credential-less private readers and the CDN reach it. The **store prefix** is a **tier-1** runtime's direct write path: it holds a long-lived, prefix-scoped SA and does direct bucket I/O + chain CAS over any RPC, with **the index never in its loop** (see `docs/content-plane-simplification.md` §4). A credential-less install has only the endpoint pair. The master-data invariant is enforced by the **chain CAS + the one shared bucket + the watcher-fed index projection** — NOT by routing every write through the endpoint (that hop is only tier-2's).

> **The endpoint pair is chain-RESOLVED at runtime, not just installed (scale-out stages 1+2, PRs #228/#230,
> 2026-07-13).** The install config's endpoints are the STATIC FLOOR, not the last word: chain-backed clients
> resolve **published `channel_config` override → deployment core → static floor**
> (`content.endpoint_resolver`, TTL ~5 min, fail-open to the floor — a resolver can never make a working
> static setup worse), and an index asked for a channel published elsewhere answers **421 Misdirected
> Request** naming the right endpoint — upgraded clients follow it by re-resolving from the CHAIN (a
> hostile/stale 421 body cannot redirect them); keyless ops CLIs print a "retry with `--index X`" hint
> instead. Consequence for installs: a custodian re-publish MOVES an instance's traffic within the TTL,
> without re-enrollment — the install record's endpoint is where the app STARTS, the chain binding is where
> it ENDS UP. Known gap: a RUNNING app-runtime does not refresh its install-pinned media endpoint on
> re-publish — restart the runtime as part of a channel move.

> **Install from a code book (designed, not built).** In the app store design (§5) an install would file the verified
> tree and the archived build into the app's code book (`kilai/<owner>/<app>`, a proposal; see
> `mnem-application-creator` section 0).

## The install (one instance)

1. **Get the artifact.** The app's skill yObj + book type + filer + (if new) wire kit — from the in-mnem store
   or `mnem-application-creator`'s output. Nothing here connects yet.
2. **Allocate the connection config — WITH the custodian.** The custodian owns endpoint allocation (per the
   connection-config doc). Request it: which index+media endpoint this instance binds to (the custodian's,
   **shared by default**), the book(s) it needs, and the keys. When the installer is NOT the custodian, the
   book + grant + key ride the **request book** (`create_book`, which names a namespace, or a project; with neither it is
   refused; the ask order, timing and known issue are in *Where an app lives* in `mnem-application-creator`) → the custodian's `mnem-request-loop` fulfils
   it → the content key auto-delivers to the installer's VERIFIED principal). When the installer IS the
   custodian, allocate directly. Either way the output is a config bound to ONE endpoint.
   **For a tier-1 (creds-holding) runtime install, also allocate its store prefix + SA:** the custodian runs
   `install_app(content_store_ref='gs://<deployment>-content')`, which records
   `store={ref: gs://<deployment>-content/<app>, service_account: mnem-app-<app>@…}` into
   `app_runtime.environments` and adds to the deploy plan the IAM grant
   (`ops/provision-content-plane.sh … grant <app> -` — bind or mint the prefix-scoped SA, trailing-slash
   audited) plus `MNEM_CLOUD_STORE_REF` + `--service-account` (workload identity). A credential-less (tier-2)
   install skips this — it has no prefix SA and reaches its content through the index broker instead.
3. **File the install record.** `content.project.install_skill` files the app's skill yObj into the book — the
   archive itself records what tooling operates on it (name, entrypoint, role). Uninstall/upgrade = a new
   skill-yObj version. (mnem-project owns this primitive.)
4. **Wire the deployment — only where the app needs it (restart ONLY if the config demands it).** Most
   installs touch NO service: a new book under an existing endpoint is resolved by the index from chain truth
   (`channel_for_book` fallback + the pushed projection) and served by the media server by kuri + capability —
   no restart. Wire + restart ONLY for a genuine server-config change, and restart ONLY that unit, verifying
   it returns (an index/media restart is a read-plane blip):
   - a **stream/media app** needs the media server's `MS_STREAM_MIRROR_DIR` set (a gcsfuse mount of the shared
     bucket) → set it + restart `mnem-media` if it wasn't already;
   - a deployment that GATES the index on a static `INDEX_BOOK_CHANNELS` (rather than the chain fallback) needs
     the new book added → restart `mnem-index`;
   - a **resident processing** need (a watcher/processor for the app's book) → file the `watch_subscription` +
     regen the watchlist (no restart — the daemon re-reads) — see `mnem-arann`.
   - a **tier-1 runtime** (the app's own cloud worker, e.g. loops) → apply step 2's deploy plan: the prefix SA
     is granted (`ops/provision-content-plane.sh … grant <app> -`) and the worker deploys with
     `MNEM_CLOUD_STORE_REF=gs://<deployment>-content/<app>` + `--service-account` so it does direct bucket I/O
     off the index's hot path. This is a **runtime deploy, not an index/media restart** — it changes the app's
     own service, not the shared read plane. (`MNEM_CLOUD_STORE_REF` set ⇒ tier-1 direct backend; unset ⇒ the
     `HttpGatewayBackend` gateway fallback + durable `put=`, the pre-cut-over path — the loops cut-over is
     staged in `ops/loops-tier1-cutover.md`, PREPARED not yet deployed, so the live loops worker still runs
     the gateway path.)
   Name the service, change the config, restart only it, confirm health. If nothing above applies, **do not
   restart anything.**
5. **Hand back the config + verify local==cloud.** Give the installer the connection config (endpoints, book
   coordinates, key location, viewer base). Confirm the app resolves the SAME endpoints whether run locally or
   accessed in the cloud — that identity is the point (and the master-data guarantee).

## Restart discipline (the "if necessary" wall)

- **Default: no restart.** Enrolling a book under a running endpoint changes on-chain + object-store state the
  running services already resolve. Prove you need a restart before doing one.
- **A restart is a prod read-plane event.** `mnem-index` mints the capabilities the media server verifies;
  bouncing it briefly stalls reads. Restart the ONE unit whose env you changed, wait, confirm `is-active` +
  the surface answers, and have a rollback (the prior unit/drop-in) ready — mirror `mnem-troubleshooter`'s
  seat→verify→restore care.
- **Config change ≠ code change.** Setting `MS_STREAM_MIRROR_DIR` or adding a channel is a config/env edit
  (a drop-in, an `EnvironmentFile` line) + a restart — NOT a redeploy. A redeploy (stale-artifact) is a
  separate act; don't conflate them.

## Boundaries + siblings

- **mnem-application-creator** BUILDS the app type (the five layers). **This** installs an INSTANCE of it.
- **mnem-archivist-operator** PROVISIONS the deployment (chain, index, media, store) and OWNS endpoint
  allocation + the shared-vs-scale decision. This skill REQUESTS an allocation and enrolls against it; it does
  not stand up servers or decide scaling.
- **mnem-arann** runs the resident services; if an install needs a resident watcher/processor, mnem-arann installs it.
- **mnem-request-loop** is how a non-custodian installer's `create_book` + grant + key delivery actually
  land. **mnem-project** owns `install_skill`. **mnem-troubleshooter** is the repair bench if an install
  half-lands (book created but not keyed/wired).
- Never hardcode an endpoint into an app; never run two masters for one channel; never restart a prod service
  an install didn't actually require.

## Worked example — installing loops (PLAT-2) for the operator on mnem-archives

- **Artifact:** the `live` skill + `content.stream` book type (from `mnem-application-creator`).
- **Config allocated with the custodian:** three books via the request book (`create_book` live-accounts /
  live-directory / live-stream-1 → ch7/8/9, writer grants, content keys auto-delivered to the operator's
  verified principal ch6); endpoint = `https://index.mnem.com` + `https://loops.mnem.com`; store =
  `gs://<deployment>-content`; `MNEM_VIEWER_BASE=https://loops.mnem.com`. loops is a **tier-1** app, so its
  store prefix is also allocated: `install_app(content_store_ref='gs://<bucket>')` records
  `store={ref: gs://<bucket>/loops, service_account: mnem-app-loops@…}`.
- **Deployment wiring (the only service touched):** the stream app needed a stream mirror → set
  `MS_STREAM_MIRROR_DIR=/opt/mnem-content/stream-mirror` (a gcsfuse mount of the SHARED `gs://<deployment>-content`)
  + restarted `mnem-media` (503 "does not serve streaming" → shaped 404 "no such stream object"). No index
  restart (chain fallback resolves the new books); nothing else bounced.
- **Tier-1 cut-over — PREPARED, not deployed:** the worker's move to its store prefix (unset
  `HttpGatewayBackend` → set `MNEM_CLOUD_STORE_REF=gs://<bucket>/loops` + `--service-account`) is
  staged in `ops/loops-tier1-cutover.md` with its sequence + rollback; until that push+deploy lands the live
  worker still writes through the gateway with durable `put=`. Do not describe the tier-1 path as live for
  loops yet.
- **Result:** the operator installs/runs their app against that one config — the same endpoints locally or in
  the cloud — and its channels have a single source of truth (the chain root + the shared bucket), the
  configured index serving tier-2 reads over them.
