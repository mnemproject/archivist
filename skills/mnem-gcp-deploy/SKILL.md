---
name: mnem-gcp-deploy
expose: custodian
description: >-
  mnem-gcp-deploy — the GCP-specific operational knowledge for running a mnem APPLICATION on Google Cloud
  (Cloud Run + Cloud Storage + Secret Manager + Cloud Tasks + Cloud Logging): the correct deploy/secret/IAM
  patterns, the provisioning grants an app instance needs, the traceback-reconstruction recipe for reading
  a deployed app's logs, and a running LEDGER of avoidable footguns with the guard for each. Use this
  WHENEVER an app is being DEVELOPED on GCP (build the image, ship a new revision, wire secrets, verify a
  deploy) or INSTALLED/enrolled onto a GCP deployment (bucket + Cloud Tasks + IAM grants), OR when a
  deployed app is failing and you need to see its logs. It is the DELEGATION TARGET the app skills defer
  their GCP mechanics to — mnem-application-creator (dev), mnem-application-installer (install), mnem-arann
  (custodian services), mnem-archivist-operator (the master infra control plane). It does NOT own the
  deploy CODE (that is services/physical: deployer/rebuilder/commission/cloudrun) or provision the content
  plane from scratch (that is ops/provision-content-plane.sh + the operator skill) — it is the operator's
  FIELD MANUAL for the GCP layer, and the home where every avoidable deploy issue is folded into a durable
  check so app development + installation get smoother over time.
---

# mnem-gcp-deploy

The **GCP field manual** for mnem applications. GCP is mnem's *reference* cloud (the object store, deploy,
and secret layers are provider-abstracted in principle — see `mnem-archivist-operator`), but in practice
apps run on Cloud Run against Cloud Storage, and the operational details bite. This skill is the single
place those details live, so `mnem-application-creator`, `mnem-application-installer`, `mnem-arann`, and
`mnem-archivist-operator` can DELEGATE the GCP mechanics here instead of each re-learning them.

**What this skill IS:** the correct patterns (deploy, secrets, IAM, Cloud Tasks, logging), the grants an
app instance needs, the log-reading recipe, and the **footgun ledger** (§7 — the running list every new
avoidable issue appends to).

**What this skill is NOT:** it does not own the deploy CODE — `services/physical/physical/deployer.py`
(build+`gcloud run deploy --source`), `rebuilder.py` (the trusted-publisher redeploy decision loop),
`commission.py` (create+file atomically), `cloudrun.py` (the `cloudrun_service` record),
`appengine.py` (the App Engine arms + the row-18 preflight — §8), `service_teardown.py` (the
platform-aware teardown). It does not stand
up the content plane — that is `ops/provision-content-plane.sh` + `mnem-archivist-operator`. It does not
deploy chain nodes — that is `metarium-chain-deployment`. When those own the act, this skill is the
checklist you run alongside them.

## Deploying an App Engine service — three traps, all paid for on 2026-08-18

**A REDEPLOY must merge the SERVING version's env first.** App Engine env vars live only on the deployed
version, so a redeploy from a repo `app.yaml` that declares one variable ships an index with no channels,
no namespace and no store ref. It BOOTS HEALTHY and serves wrong, which is the worst failure shape.
Read them off the serving version and merge before staging:
`gcloud app versions describe <version> --service=<svc> --project=<p> --format="json(envVariables)"`.

**Stage the tree FLAT.** App Engine Standard puts only the app root on `sys.path`, so a `pkgs/` layout
builds green and boots into `ModuleNotFoundError`. The staged tree is `app.yaml` · `requirements.txt` ·
the packages at the root. And stage `requirements-appengine.txt` AS `requirements.txt` — the buildpack
reads exactly that name and under any other installs nothing (`exec: gunicorn: not found`).

**Materialize the context from the SOURCE OF RECORD, and verify it before deploying.** A deploy this week
shipped a context missing three modules. Do not hand-patch a deploy directory and do not reuse a stale one;
rsync it whole with `--delete`, then ASK IT THE QUESTION the failure would ask —
`PYTHONPATH=<ctx> python -c "import <the app>"` and check the specific symbol the outage named. Thirty
seconds, before a live promotion rather than after. Beware the local working tree that LOOKS like the
source: ours was missing a whole module the code book had.

**Trust the verify gate.** `physical.appengine.deploy_appengine` does materialize → import preflight →
`deploy --no-promote` → verify the version's OWN url → `set-traffic`. On verification failure it parks at
0% and leaves live traffic untouched. Read the parked version's logs; never promote past it.

**A 403 from a Cloud Run service is usually IAM, not the app.** Google's frontend returns an HTML
`403 Forbidden` page; the app would answer JSON. `Authorization: Bearer $(gcloud auth print-identity-token)`
is the difference. (Do NOT reach for this on `index`/`media` — those are public-but-chain-gated by design
and an id-token is the wrong fix there.)

**A Datastore composite index must exist BEFORE the query.** A newly created index is `CREATING` for
minutes and every query against it fails `FailedPrecondition: The index for this query is not ready to
serve` — a 500 that looks like a code defect. Create indexes first, wait for `READY`, then promote. Sort
DIRECTION is part of the index: ascending alone 400s every descending call.

## Workflow map

```
  DEVELOP (ship a revision)                 INSTALL (enrol an app instance's GCP grants)
  ┌───────────────────────────┐            ┌────────────────────────────────────────┐
  │ 1 build context           │            │ a  content bucket: create+get+LIST       │
  │   = app source            │            │      (LIST via objectListPrefix — §3)    │
  │   + mnem-wheels/          ─┼──┐         │ b  Cloud Tasks: queue + enqueuer grant   │
  │ 2 pip --force-reinstall   │  │         │ c  Cloud Run: run.invoker (queue+janitor)│
  │ 3 gcloud run deploy       │  │         │ d  Secret Manager: secretAccessor        │
  │ 4 secrets: --update-secrets│ │         │ e  queue + janitor + sessions TTL        │
  │ 5 verify (/ + a real call)│  │         │      (ops/provision-session-write.sh)    │
  └───────────┬───────────────┘  │         └────────────────────────────────────────┘
              ▼ 500? ─────────────┘                          │
  DEBUG ┌──────────────────────────────────────┐            ▼
        │ reconstruct the traceback from Cloud  │   pre-flight + post-deploy:
        │ Logging (§6) — app frames + exception │   ops/preflight-gcp-install.sh
        └──────────────────────────────────────┘   (runs the ledger's checks — §7)
  Every avoidable issue found ▶ add a row to §7 AND fold the guard into the owning script/skill.
```

For any multi-step deploy/install run render the suite-standard progress panel (`✅ ▶️ ⬜ ❌`, `[n/m]`,
re-render at each milestone — see `skills/README.md`). Example:

```
Deploy <app> revision · GCP                               [3/5]
  ✅ 1  build context assembled (source + mnem-wheels/)
  ✅ 2  wheels force-reinstalled (layer-cache bust)
  ▶️ 3  gcloud run deploy --source … — building image
  ⬜ 4  secrets reconciled (--update-secrets)
  ⬜ 5  verified: / configured:true + one real call green
```

Placeholders used throughout: `<project>` (GCP project), `<region>`, `<deployment>` (the content-store
name; buckets are `gs://<deployment>-content` private + `gs://<deployment>-public`), `<app>` (lowercase
app id), the app SA `mnem-app-<app>@<project>.iam.gserviceaccount.com`, the app host `<app>.<domain>`.

## 1 · The deploy — build context, wheels, and the force-reinstall rule

A mnem app ships as a Cloud Run service built from a Dockerfile at the app CODE book's root. The mnem
service packages (`mnem-content` / `mnem-index` / `mnem-mnembook` / `mnem-physical` / `mnem-bootstrap`) are
NOT on PyPI (the repo is private), so the custodian injects locally-built wheels into the build context at
`./mnem-wheels/` right before deploy; the Dockerfile `pip install --find-links ./mnem-wheels …` them, and
their external deps (blake3/cryptography/…) resolve from PyPI. `services/physical/physical/deployer.py` +
`rebuilder.py` own this for the automated path; the manual path is:

1. **Materialize the code book at the target root** into a local dir (a kilai checkout, or
   `make_treebook_checkout`). This is the build context.
2. **Build the wheels from the CURRENT repo `main`** (`pip wheel --no-deps -w <ctx>/mnem-wheels
   ./services/{content,index,mnembook,physical,bootstrap}`). Match the wheels to the index/media the app
   talks to.
3. **`gcloud run deploy <app> --source . --project <project> --region <region>`** (+ `--service-account`
   and env only on the FIRST deploy — see §2/§4 for why you rarely repeat those flags).
4. **Verify** (§5) — never assume a green build is a green app.

> **⚠️ FOOTGUN — the mnem wheels are pinned `0.0.1` FOREVER, so Cloud Build's Docker layer cache will
> ship STALE code.** Because the version never bumps, a cache-hit on the `COPY mnem-wheels/` layer reuses
> the previous `RUN pip install` layer even when the wheel bytes on disk are current — so the running
> container executes an OLD module (classic symptom: `AttributeError: 'Stack' object has no attribute
> '<a method added recently>'`, while the source and the on-disk wheel both have it). **Guard: force the
> mnem packages to reinstall every build** — in the build-context Dockerfile, before the normal install:
> ```dockerfile
> COPY mnem-wheels/ ./mnem-wheels/
> RUN pip install --no-cache-dir --force-reinstall --no-deps --find-links ./mnem-wheels \
>     mnem-content mnem-index mnem-mnembook mnem-physical mnem-bootstrap
> RUN pip install --no-cache-dir --find-links ./mnem-wheels \
>     mnem-content mnem-index mnem-mnembook mnem-physical mnem-bootstrap <pypi deps…>
> ```
> The durable fix belongs in the build pipeline (`custodian_toolbox.tools.deploy` + the app starter
> Dockerfile) so EVERY app inherits it — this is the recurring "installed-artifact ≠ source" trap. After
> deploy, ALWAYS smoke-check the live packaged form (§5), never just the source tree.

## 2 · Secrets — `--update-secrets`, never `--set-secrets`

Cloud Run secrets are set from Secret Manager. Two gcloud flags look interchangeable and are NOT:

- `--set-secrets` **REPLACES the service's entire secrets mapping** — any secret env var or secret VOLUME
  you don't re-list is DROPPED.
- `--update-secrets` MERGES — adds/updates the named bindings, leaves the rest.

> **⚠️ FOOTGUN — a plain `gcloud run deploy … --set-secrets FOO=…` silently drops every other secret.**
> Observed cost: two dead revisions when adding one secret wiped the runtime mnemonic, the session secret,
> the app pepper, AND the keyring secret VOLUME — the app booted "unconfigured" and endpoints 500'd.
> **Guard: use `--update-secrets` to add a binding**, and after ANY secret-touching deploy, DIFF the new
> revision's env + volumes against the prior revision:
> ```
> gcloud run revisions describe <prev> --region <region> --format='json(spec.containers[0].env,spec.volumes)'
> ```
> Mint a new secret with `gcloud secrets create <name>` + `versions add … --data-file=-` (pipe the value,
> never echo it on the command line — the auto-mode classifier flags an inline secret as leakage), grant
> the app SA `roles/secretmanager.secretAccessor` on it (§4d), then reference it by name — a secret VALUE
> never appears as a plaintext env var (queryable via `describe`).
>
> **Use `printf %s`, not `echo`, for the value — and `.strip()` a credential in code.** `echo` (and most
> pastes) append a TRAILING NEWLINE to the stored value. The runtime reads that `\n` verbatim from its env,
> and any credential used in an HTTP header then dies at `urllib`'s header-injection guard (`ValueError:
> Invalid header value b'…\n'`) → the call silently returns `status=0`. It is INVISIBLE to a shell test
> because `$(gcloud secrets versions access …)` strips the trailing newline — the hand reproduction passes
> while the runtime fails. Always `.strip()` a credential before a header (§7 #6).

> **⛔ NEVER have the operator paste a secret VALUE into the chat — it lands in the transcript/logs = leaked.**
> An agent must never ask for, and an operator should never paste, a raw token/key/password into the
> conversation (or onto a command line, where it hits shell history + `ps` argv). The secret goes STRAIGHT
> into Secret Manager via a **silent read**, its value never crossing the chat, argv, or history:
> ```bash
> read -rs "CF?paste the token then Enter: "     # -s = silent (no echo to screen or chat)
> printf %s "$CF" | gcloud secrets create <name> --project=<project> --data-file=- 2>/dev/null \
>   || printf %s "$CF" | gcloud secrets versions add <name> --project=<project> --data-file=-
> unset CF
> ```
> Then the agent references the secret BY NAME (reads it in-process for a test, e.g. `gcloud secrets
> versions access` piped to the API call — never printing it). **If a secret is ever exposed in the chat,
> it is compromised: ROTATE it immediately** (revoke + re-mint at the source) — do not reuse it. (Hit live
> 2026-07-24 wiring the mnembyte Cloudflare token: a multi-line paste with an inline `#` comment broke in
> zsh, the value got pasted raw into chat → rotated + re-stored via the silent read above.) This is the
> secret-handling contract the build-loop / operator skills delegate here.

Secret VOLUMES (e.g. a keyring mounted at `/secrets/keyring.json`) are set the same way and are equally
subject to the replace trap; re-list them or use `--update-secrets` / `gcloud run services update
--update-secrets /secrets/keyring.json=<secret>:latest`. Note the inverse footgun for file-mount volumes:
**repeated `--update-secrets` of the SAME mount path accumulates DUPLICATE volumes** — merge deliberately, and
re-list on a full set to collapse them.

`--set-env-vars` / `--set-secrets` REPLACE the whole list; `--update-env-vars` / `--update-secrets` MERGE.

> **⚠️ FOOTGUN — bake the FULL runtime env into the deploy SCRIPT; never hand-apply it post-deploy.** A
> one-off `gcloud run services update --set-env-vars …` after a deploy looks like it worked — but the NEXT
> redeploy (which re-runs the script's `--set-env-vars`) silently REGRESSES it, and the service breaks at
> runtime with no deploy error. A partial `--set-env-vars` on the deploy line has the same effect: it WIPES
> every var not re-listed. **Guard: the deploy script carries a COMPLETE, deterministic `--set-env-vars` /
> `--set-secrets`** (or `--update-*` used deliberately to merge) — the full runtime env is a property of the
> script, never a manual afterthought. And whatever the deploy script wires, the **tenant PROVISIONER** (which
> stands the SAME service up for a new tenant — see `mnem-administration`) must wire too: both paths need the
> full runtime env, or a fresh tenant boots Ready and breaks on first real act (§4a).

## 3 · Cloud Storage IAM — the two-bucket model and the LIST trap

`ops/provision-content-plane.sh` creates a PRIVATE `gs://<deployment>-content` and a PUBLIC
`gs://<deployment>-public`, plus the custom role `mnemContentWriter` (`storage.objects.create` +
`storage.objects.get`, no delete/list — write-once by construction). Per-app SAs are bound to that role
CONDITIONED to the app's own prefix (`resource.name.startsWith(".../objects/<app>/")`), which requires
uniform bucket-level access.

> **⚠️ FOOTGUN — a `resource.name` IAM condition does NOT grant `storage.objects.list`.** GCS evaluates
> `storage.objects.list` at the BUCKET resource, so a condition on the OBJECT name (`resource.name
> .startsWith(.../objects/<app>/)`) can NEVER match a list call — it silently denies (while `create`/`get`
> work, because those ARE object-scoped). Symptom: an app that writes and reads fine but 403s the moment it
> must ENUMERATE a prefix (`… does not have storage.objects.list access to the bucket`). This bites the
> session-write committer's `collect_actions` and any list-based flow.
> **Guard: condition the list role on the REQUEST attribute instead:**
> ```
> expression: api.getAttribute("storage.googleapis.com/objectListPrefix", "").startsWith("<app>/")
> ```
> Every list must then pass an `<app>/…` prefix (which the app's own enumerations do), so it stays
> prefix-scoped without leaking bucket-wide list. The comma inside `getAttribute(...)` breaks gcloud's
> inline `--condition expression=…,title=…` parsing — pass it via `--condition-from-file <yaml>`
> (`expression:` / `title:` / `description:` keys). Fold this into whichever script grants list
> (`ops/provision-session-write.sh` for the session-write carve-out).

Public plane: `allUsers` gets `storage.legacyObjectReader` (read WITHOUT list); the app SA holds
create+get on `<app>/` only (NO delete — publishing is one-way; `ops/depublish.py` is the sole reverse).

## 4 · The grants an app INSTANCE needs (install checklist)

When enrolling an app onto a GCP deployment (this is where `mnem-application-installer` delegates), the app
SA `mnem-app-<app>@<project>.iam.gserviceaccount.com` needs, at minimum:

- **a · content bucket** — `mnemContentWriter` (create+get) conditioned to `<app>/` (object-scoped
  condition is fine here), AND, if the app enumerates its own prefix, `storage.objects.list` via the
  **objectListPrefix** condition (§3). List is a SEPARATE binding from create+get.
- **b · Cloud Tasks** — if the app schedules commit windows: `roles/cloudtasks.enqueuer` on the queue.
  > **⚠️ FOOTGUN — creating the queue does NOT grant enqueue rights.** Provisioning can create the
  > per-app queue (`mnem-<app>-commits`) AND the `run.invoker` binding yet bind no enqueuer, so the app's
  > first `tasks.create` fails `PermissionDenied` and the calling endpoint 500s (e.g. go-live). Hit live
  > 2026-07-12 despite being ledgered. **Guard (LANDED, commit 19d4df9):** `ops/provision-session-write.sh`
  > step 2 now applies the idempotent queue-scoped grant (`gcloud tasks queues add-iam-policy-binding
  > mnem-<app>-commits --location <region> --member serviceAccount:<app SA> --role
  > roles/cloudtasks.enqueuer`). **Check** (pre-flight / post-install):
  > ```
  > gcloud tasks queues get-iam-policy mnem-<app>-commits --location <region> \
  >   --flatten="bindings[].members" \
  >   --filter="bindings.role:roles/cloudtasks.enqueuer AND bindings.members:serviceAccount:<app SA>"
  > ```
  > Empty output = the grant is missing; re-run the provisioning script.
- **c · Cloud Run invoker** — `roles/run.invoker` for the queue's OIDC SA and the janitor, so only they can
  fire a secret-gated committer endpoint (`ops/provision-session-write.sh` sets this — but it references
  the service by name, so re-run it AFTER the first deploy if the service didn't exist yet).
- **d · Secret Manager** — `roles/secretmanager.secretAccessor` on each secret the revision mounts, or the
  SA-switched revision won't boot.
- **e · session-write infra** — `ops/provision-session-write.sh <project> <region> <app> <deployment>
  <commit-url>` creates the queue, the daily janitor, and the born-ephemeral `sessions/` TTL (keep TTL ≥
  the task-retry horizon ≥ `ops/orphan-gc.py --grace-hours` — one number).

**Region + project must match.** The queue, the service, and `GCP_REGION` in the app env must be the same
region; a mismatch lets `create_task` succeed yet the task never deliver. Enabling `cloudtasks` /
`cloudscheduler` APIs on a fresh project is a one-time `gcloud services enable`.

## 4a · A KEYED tool-runner / session needs its COMPLETE env — the THREE ARMS

The hardest install failure is not a crash — it is a service that **boots Ready, passes `/healthz`, and
then dies on the first REAL act.** A keyed tool-runner (the archivist Stack behind seat / provision /
file / anchor — the "hand" a session calls) does not do its job with the chain arm alone. It has **three
arms**, and the install is not done until ALL THREE are wired at deploy time:

| arm | what the runner needs at install | wired as |
|---|---|---|
| **chain** | the RPC endpoint (private ⇒ VPC connector, §7 #13), and the **custodian/sudo signing key** | `MNEM_RPC` + `--vpc-connector`; the mnemonic from Secret Manager (`--update-secrets`) |
| **Stack** | the deployment **keyring MOUNTED AS A FILE** + its path env, the content-store ref, and the **index URL(s)** for the write-through projection | keyring as a **secret VOLUME** at `MNEM_KEYRING_PATH` (§2) + `MNEM_CLOUD_STORE_REF` + `MNEM_SHARED_INDEX_URL` (and `MNEM_INDEX_DB` if it owns one) |
| **onboarding** | genesis / the custodian book **coordinates + channels**, the **deployment name**, and the intake **url + token** | env from the deployment record (book UUIDs / channel ids / `<deployment>` / intake URL + bearer) |

**THE SAME ARMS APPLY WHEN YOU RUN A CUSTODIAN TOOL LOCALLY — sourced from Secret Manager, not
`--set-secrets`.** This table reads as deploy-time wiring, so it is easy to skip when the act is a local
one-shot: closing a request, driving the toolbox by hand, running the arann loop from a laptop. It is the
same runner and it needs the same arms. Measured 2026-08-18 closing a `deploy_service` request — two failed
attempts, one per missing arm:

```bash
gcloud secrets versions access latest --secret=book-keyring  --project=<tenant>   # -> MNEM_CONTENT_KEY_HEX
gcloud secrets versions access latest --secret=relay-token   --project=<tenant>   # -> MNEM_RELAY_TOKEN
gcloud secrets versions access latest --secret=custodian-key --project=<tenant>   # -> the signer (stdin)
```

- **Stack arm** — `MNEM_CONTENT_KEY_HEX`. `bootstrap.kilai.build_stacks` reads it directly and dies with a
  bare `KeyError: 'MNEM_CONTENT_KEY_HEX'`. Take it from the `book-keyring` secret's **per-book map**, keyed
  by the book uuid, and fall back to `default` ONLY when the ring says `single` — `keyring.key_for` raises
  rather than silently defaulting on a per-book ring, and that is the ch5-8 hardening working.
- **Relay arm** — `MNEM_RELAY_TOKEN`. Without it, reading the channel root fails as
  `relay GET /chain/channel-metadata -> HTTP 401`, which reads like a broken endpoint and is a missing
  bearer. **The relay is bearer-gated for READS too**, not just writes.
- **Chain arm** — the custodian mnemonic, piped on stdin. The credential IS the identity on this path;
  there is no actor header (that belongs to the console's BFF and records which PERSON clicked).

`umask 077`, write to scratch files, and delete them in the same command that uses them.

**A FOURTH, OPTIONAL arm — relay-token minting. Deliberately NOT one of the three:** the three above are
what the runner cannot work without, so they gate the install; this one is a per-tenant *feature*, and a
tenant that doesn't use it is correctly configured without it. Wire it only when the tenant issues
per-operator relay tokens — the hand then needs the relay **MASTER** secret (`MNEM_RELAY_TOKEN` in the
**same** `--set-secrets` mapping, plus optional `MNEM_RELAY_TOKEN_TTL_DAYS`) so a seat can MINT the
joiner's own capability token into Packet 2 + the sealed whoami.

**The relay is bearer-gated — "keyless" means it holds no CHAIN SIGNING KEY, not that it is
unauthenticated.** Every relay endpoint but `/healthz` checks a bearer; per-operator **capability tokens**
(`mnemop.<ss58>.<expiry>.<sig>`, a stateless HMAC of the master — mnem-archivist `content/relay_tokens.py`)
are minted **at seat time** by the hand and delivered in Packet 2 + the sealed whoami, so an isolated
operator can anchor with no chain node. Two deploy-time consequences, both landed and both easy to miss:

- **The mint side is OPT-IN BY SECRET PRESENCE, and the grant goes BEFORE the deploy.**
  `ops/deploy-mnem-toolbox.sh` **wires** `MNEM_RELAY_TOKEN` only when the `relay-token` secret EXISTS (the
  mint itself happens in the hand, at seat time — `custodian_toolbox…tools/onboarding.py`), so a tenant not
  using per-operator tokens still deploys (whoami/Packet 2 just keep `relay_url`). When it exists: grant the
  hand SA `secretAccessor` **first**, so the new revision boots able to read it, THEN append
  `MNEM_RELAY_TOKEN` to the **same** `--set-secrets` mapping — the script emits ONE complete mapping, so a
  *separate* `--set-secrets` would replace it and drop the keyring volume (ledger row 1; and §2's own
  heading says "never `--set-secrets`" — the reconciling rule is its COMPLETE-mapping guard: one
  deterministic `--set-secrets` owned by the script beats an incremental one).
  Default TTL is `0` = non-expiring; **revoke** via the relay's `MNEM_RELAY_DENY` (comma-sep ss58s) or by
  rotating the master. Never treat "no `relay-token` secret" as a failure — treat it as the feature-off state.
- **The VERIFY side needs the algorithm INSIDE the relay image** — see §7 #31. The relay is deliberately a
  light image and does NOT install `content`, so `ops/deploy-chain-relay.sh` **vendors** the one pure-stdlib
  file into the `chain_relay` package at deploy (fresh copy each time ⇒ one source, no drift). A relay
  deployed without it silently rejects every capability while master-token traffic keeps working.

> **⚠️ FOOTGUN — boot-Ready ≠ working: a runner wired with only the chain arm passes health then
> `FileNotFoundError`s on the first seat.** Observed: a runner deployed with `MNEM_RPC` + the signing key
> but **no keyring volume** booted Ready and answered `/healthz` green; the first real `join_accept` /
> seat threw `FileNotFoundError` at `MNEM_KEYRING_PATH` because the Stack arm was never mounted. The
> keyring is a **secret VOLUME** (not an env string), and a missing volume is invisible until a code path
> actually opens the file. **Guard: wire all three arms at deploy, and the install is not done until a
> live seat SMOKE-PASSES** — deploy-time health is necessary, not sufficient (§5 step 2 is that smoke).
> The Stack arm is the one that silently gets dropped, because the chain arm is what everyone remembers.

**The IAM matrix a keyed runner needs — set it as a SET at install, don't discover it one 403 at a time.**
The runner deploys `--no-allow-unauthenticated` with an ingress choice, so nothing reaches it until you
grant the callers in:

- **`run.invoker` to EVERY caller identity** — not just the web/BFF SA, but **any sibling SERVICE SA that
  calls the runner** (e.g. the session SA that invokes the hand). A hand with no sibling-invoker binding is
  a service nothing internal can call — it 403s the moment one service tries to reach another.
- **a Serverless VPC connector** on the runner if its RPC is the in-VPC/node-local endpoint (§7 #13).
- **the RUNTIME SA** needs **content-bucket write** (§7 #17 — `storage.objectAdmin` on `<deployment>-content`
  and `-public`) and **`secretmanager.secretAccessor`** on every secret the revision mounts (§4d, §7 #7/#19).
- **if the invoker-SA is an OPTIONAL install param, SURFACE it** — a silently-skipped invoker grant ships a
  runner nothing can call, and the failure surfaces far from the omission. Make the param loud (fail, or
  warn+record), never a quiet default that skips the grant.
- **the DEPLOY authority** — a runner that raises services (`deploy_service`/`expose_service`/`stop`/
  `resume`) needs `run.admin`, `appengine.deployer`, `appengine.serviceAdmin`, `cloudbuild.builds.editor`,
  `artifactregistry.writer`, `iam.serviceAccountUser`, re-asserted by the deploy script — see §4b below.

## 4b · The hand SHELLS OUT and IMPORTS — the image must prove its binaries AND stage its packages, the script must own its IAM AND its env

The keyed runner is not only a Python service: `custodian_toolbox.tools.deploy.live_runner` and
`physical.appengine.deploy_appengine` **shell out to `gcloud`**, and the deploy tools **import** archivist
code across a packaging boundary. Four install facts follow, and every one was invisible until it failed in
production — in the worst possible place: **inside a Cloud Task, AFTER the custodian had already clicked
Approve.** The human decision is spent, the leaf is decided, and the failure lands in a log nobody reads.

> **⚠️ FOOTGUN — a service that shells out to a binary its image does not contain.** The toolbox image was
> `python:3.12-slim` + pip; every deploy/stop/resume/expose tool died on `FileNotFoundError: gcloud`. It
> passed every test, because the **chain** tools reach the node over RPC and never touch `gcloud` — so the
> tools that WERE exercised were exactly the ones that could not notice. **Guard: install the binary AND
> gate the build on it** (mnem-cloud `services/mnem-toolbox/deploy/Dockerfile`):
> ```dockerfile
> RUN … apt-get install -y --no-install-recommends google-cloud-cli … && rm -rf /var/lib/apt/lists/*
> RUN gcloud --version     # build-time GATE: an image missing gcloud CANNOT build
> ```
> `google-cloud-cli` with **no components** is enough — `gcloud app deploy` uploads a source tree and Cloud
> Build does the rest, so `app-engine-python` is not needed in the image. The general rule: **if a service
> shells out to a binary, the image must PROVE that binary is present at build time** — a `RUN <bin>
> --version` line costs nothing and converts a production-only failure into a build failure. Applies to
> `git`, `docker`, `wrangler`, anything the service execs.

> **⚠️ FOOTGUN — runtime permissions applied BY HAND are regressed by the very next redeploy, and a fresh
> tenant never gets them at all.** The tenant SA held `run.admin` but not `appengine.deployer`, so an
> approved App-Engine `deploy_service` would have failed on IAM after approval — the same late, invisible
> shape as the missing binary. **Guard: the deploy script grants them, every deploy.** This is the same
> `#38` rule `ops/deploy-mnem-toolbox.sh` already follows for the STACK env (§2's "bake the FULL runtime env
> into the deploy SCRIPT"), extended from env to IAM: the script now re-asserts
> `roles/run.admin`, `roles/appengine.deployer`, `roles/appengine.serviceAdmin`,
> `roles/cloudbuild.builds.editor`, `roles/artifactregistry.writer`, `roles/iam.serviceAccountUser`.
> **Grant for every platform the deploy vocabulary NAMES** (`DEPLOY_PLATFORMS` = `cloud_run` AND
> `app_engine`), not just the one that broke today — a request kind the hand accepts and then dies on IAM is
> worse than one refused at approve time, because the approval is already spent.

### A SERVICE MUST NOT IMPORT FROM A CLI DIRECTORY

> **⚠️ FOOTGUN — a governed request, approved on a live tenant, answered
> `501 fork_codebook driver unavailable: the archivist kilai toolchain is not importable (No module named
> 'ops')`.** `custodian_toolbox.tools.deploy.live_kilai` did `from ops.kilai import _build_stacks,
> save_worktree`. Three faults compounded, and any one of them alone would have been survivable:
>
> 1. **`ops/` is the CLI script directory and has NO `__init__.py`.** It resolves at all only through
>    PEP-420 namespace packages, and only while the repo root happens to sit on `sys.path` — which is true
>    on a developer machine and in pytest, and false in a container.
> 2. **The toolbox image stages `services/{physical,bootstrap,content,mnembook,index}` and never stages
>    `ops/`.** The import could not have worked in the deployed artifact under any circumstances.
> 3. **`_build_stacks` is UNDERSCORE-PRIVATE.** A private name was being reached across a packaging
>    boundary, so even a correct import was depending on something its owner had declared internal.
>
> **The rule: if a service imports it, it must be a STAGED PACKAGE, and the name must be PUBLIC.** A
> `from ops.*` import inside a service is a deploy-time failure waiting to happen — not a style
> preference. The fix is not to stage `ops/`; it is to move the code the service needs into a package the
> image already installs and give it a public name (`bootstrap.kilai.build_stacks` / `save_worktree`,
> which `live_kilai` now imports alongside `content.kilai.KilaiLocal`). `ops/` keeps its own copy as a
> thin CLI over the same package.
>
> **Same shape as the missing-`gcloud` row above, one layer up:** the image is the artifact, and anything
> the artifact does not contain — a binary, a package, a private symbol — is a production-only failure.

### A TEST SUITE THAT RUNS FROM THE REPO ROOT CANNOT CATCH A PACKAGING GAP

Every test passed. They pass because **pytest runs from the repo root, where `ops` resolves** — so the
suite was proving the import works in the one environment where the deployed image does not exist. A green
suite proves the algorithm; it says nothing about what got staged.

**The pattern for any seam a deployed image depends on: import the module WITHOUT the repo root on
`sys.path`, and assert the failure mode you designed.**

```python
def test_live_kilai_imports_only_staged_packages(monkeypatch, tmp_path):
    # strip the repo root: exactly what the container does NOT have
    monkeypatch.setattr(sys, "path", [p for p in sys.path if p not in (str(REPO_ROOT), "", ".")])
    for name in [m for m in sys.modules if m == "ops" or m.startswith("ops.")]:
        monkeypatch.delitem(sys.modules, name, raising=False)
    # the seam must either work off STAGED packages, or raise its OWN typed refusal —
    # never ModuleNotFoundError from a directory the image never had
    with pytest.raises(NotImplementedError):
        live_kilai(cfg, signer)
```

Two properties make this worth writing rather than eyeballing: it fails on the *day the bad import is
added*, and it pins the refusal **type** — `live_kilai` raises `NotImplementedError` (→ a clean 501 that
names the missing toolchain), so a bare `ModuleNotFoundError` escaping the seam is itself a test failure.
Write one per seam that only the deployed image exercises: the kilai driver, the fleet driver, anything
resolved lazily behind `# live-only`.

### THE ENV THE HAND NEEDS BELONGS IN THE DEPLOY SCRIPT — the #38 rule, again

> **⚠️ FOOTGUN — `MNEM_INVENTORY_BOOK_UUID` / `MNEM_INVENTORY_CHANNEL` were never passed to the toolbox, so
> `live_fleet` raised outright and the entire record half of the deploy vocabulary was dead in
> production.** No `deploy_service` could file its `cloudrun_service` record, and `stop_service` /
> `resume_service` could not flip one — a deployed service was born an orphan to `physical.footprint`
> (`unfiled`), invisible to `app_fleet`, and unresolvable by a later teardown, which resolves a service
> from its RECORD's project.
>
> **The coords were never missing.** The custodian's inventory IS its principal book — the same
> `SESSION_PRINCIPAL_BOOK_UUID` / `_CHANNEL` the session already receives. They were simply never handed
> to the hand.
>
> This is the **`#38` rule** (§2's "bake the FULL runtime env into the deploy SCRIPT", extended to IAM in
> the block above) with a third concrete case, and the rule reads the same every time: **anything the hand
> needs at fulfilment time is emitted by the deploy script on every deploy, or it is not reliably there.**
> `ops/deploy-mnem-toolbox.sh` now emits, beside the Stack env:
>
> | var | why the hand cannot work without it |
> |---|---|
> | `MNEM_INVENTORY_BOOK_UUID` + `MNEM_INVENTORY_CHANNEL` | the book that holds every `cloudrun_service` record — deploy files into it, stop/resume flip in it |
> | `MNEM_GCP_PROJECT` + `MNEM_GCP_REGION` | the deploy TARGET. The tool refuses the ambient `gcloud config` project on purpose (ledger 30), so the custodian's answer to "which project" must arrive as env, not as whatever the machine points at |

### AN UNSET SENTINEL THAT READS AS A CONFIDENT ANSWER

`live_fleet` fails closed on **channel 0**, not only on absent coords — and that second wall is the
interesting one. The deployed hand's `stack.inventory` addresses **channel 0, the unset sentinel**, and a
read against channel 0 does not error: it answers **empty**. So the coords being "set" to 0 would have
been worse than missing them. Every existing service would have come back `fresh`, every redeploy would
have been presented to the approving custodian as a **first provisioning**, and a deploy would have filed
a duplicate lineage over a live one — with the record agreeing, because the record is what was read.

**Generalise it: an unknown must never render as a definite negative, and a sentinel that reads as data
must be refused explicitly.** The class already has three members in this system, and they are the same
bug in three costumes:

- **channel 0 reads empty** → "no such service" (above; `live_fleet` refuses `channel <= 0` by name,
  saying that ids allocate from 1 and that 0 returns a confidently empty listing rather than an error).
- **`--dry-run` printed `currently None`** for a channel it could not read because the RPC was
  unreachable → operators re-submitted a seat they already held. It now prints `currently UNKNOWN (RPC
  unreachable from here)` (mnem-operator §2).
- **a 403 rendered as "DID NOT resolve"** → a permission failure reported as a factual absence, which is
  the answer an operator then acts on.

The guard is always the same shape: at the boundary where the read happens, separate *"the answer is no"*
from *"I could not obtain an answer"*, and make the second one loud. An advisory surface may degrade to
"unknown ⇒ don't block"; a **fulfilment** decision must refuse.

## 5 · Verify a deploy (never trust a green build)

A successful `gcloud run deploy` means the image built and routed — not that the app works. Always:

1. **`GET /`** (or the app's status route) — confirm it reports `configured:true` / the expected version.
   Cloud Run's front-end can eat `/healthz` with its own 404 before the container; use the app's real
   status handler.
2. **Exercise ONE real write path** that uses the app SA directly (not just gateway-mediated reads) — this
   is what catches the IAM/secret/wheel footguns. Reads and gateway writes can pass while a direct-SA path
   (bucket write, `tasks.create`) 403s.
3. If the app has a secret-gated self-check (e.g. a `/verify`), run it.
4. On 500, go to §6 — do not guess from the outside (guessing costs a round-trip with the coder).

**Verify the revision that is actually SERVING — read traffic by PERCENT, never by position.**

> **⚠️ FOOTGUN — `--format="value(status.traffic[0].revisionName)"` names a TAGGED revision at 0%.**
> Tagged revisions (`cutover`, `joinfix`) sort to the FRONT of `status.traffic` with `percent=None`, so
> `[0]` is routinely a revision serving nothing — and the check happily "confirms" a weeks-old image while
> the thing you deployed is not live. (Made twice in one day; nearly verified a stale deploy both times.)
> **Guard — select the 100% entry:**
> ```bash
> gcloud run services describe <svc> --project <project> --region <region> --format=json \
>   | jq -r '.status.traffic[] | select(.percent == 100) | .revisionName'
> ```
> **Related:** a `--tag` cutover **PINS traffic by revision name**, so every later plain `gcloud run deploy`
> builds, reports success, and never serves. A green deploy is not a served deploy — after any tagged
> cutover, check the split and `gcloud run services update-traffic <svc> --to-latest` when you mean latest.

## 5a · A CODE-BOOK app: the image is not your checkout, and only one check knows the difference

Applies to any app whose source lives in a **mnembook** and reaches the mnem packages by PATH — the
`assemble → push → deploy` shape (`mnem-application-creator`, `mnem-kilai`). **This is the PATH-vendored
model, not §1's wheel-install model**: both ship mnem packages into an image and their failure modes are
different, so establish which one an app uses before applying either section (§1's force-reinstall rule
is about stale pip layers; nothing here replaces it for a wheel-built app). The image is the app's own source plus
exactly three things you control at assembly: the **vendored packages**, `requirements.txt`, and the
**ENV the Dockerfile bakes**. Your checkout gives you none of those three — it has every sibling service on `sys.path`, the operator vault's variables
in the shell, and a key in the agent. So a check that runs in the checkout answers a different question
from the one the deploy asks, and it answers it green.

> **⚠️ FOOTGUN — four consecutive revisions, one sentence, four different causes, every suite green.**
> An app served sign-in and then refused every content page with *"the archive could not be opened"*.
> In order: (1) the reader signed as **nobody** — `build_stacks` takes an injected `signer` or falls
> back to an env var an operator's shell sets and a revision never does; (2) **no chain door** — the
> stack builder dials the chain while assembling even a READ stack and `raise SystemExit`s when it has
> **NEITHER** `MNEM_RPC` **nor** `MNEM_RELAY_URL` — either door satisfies it, and which one you bake is a
> REACHABILITY question, not a default (a tenant whose RPC is VPC-internal must use the relay; see
> `mnem-kilai` §"The anchor door and the content door are SEPARATE questions"). `SystemExit` is not an
> `Exception`, so it walked past every handler and **killed the instance** (health then times out, and the request log simply STOPS — that gap is the tell); (3) **a
> package the image did not carry** — the vendored list was written by hand and said "nothing imports
> `index`", true of the app's own import lines and false of what they pull in (`build_stack` imports
> `index.repository` unconditionally, three calls down); (4) not a defect at all — an approval that
> landed on a **different pending request**, so nothing built while everyone waited.
>
> Each was found only by a resident opening a page. Each cost a full assemble → push → approve →
> deploy cycle, because each was discovered AFTER the push.

**The rule: never trust the checkout to tell you about the image.** Three guards, cheapest first — the
first two are static and belong in the assembler, the third is the one that actually opens the book.

1. **The vendored set is the import CLOSURE, walked — never a list somebody wrote.** Walk the import
   graph from the app through the sibling services, **module-level AND function-level** (the lazy
   imports are the ones that bite, since they are invisible to a grep of the top of a file), and
   refuse to assemble a tree that would import a package it does not carry.
2. **Every third-party import the reachable code makes UNGUARDED must be pinned** in the image's
   requirements. Same defect through pip. Bound it by REACHABILITY (a module nothing imports may
   import anything) and make it **guard-aware** — an import inside a `try:` whose handler catches the
   failure is deliberate, and flagging it produces noise. *A check that cries wolf is one somebody
   turns off*, so name the deliberate exceptions in a list WITH their reasons: adding to that list is
   then a visible act a reviewer can question.
3. **Then open the book on the assembled tree, with the image's environment.** The check that catches
   all of the above plus anything needing a live index, a gateway or a key — short of the edges it has
   to inject (a probe run off-deployment has no Secret Manager client, so name that limit in the probe
   itself rather than leaving the next reader to assume it proved more than it did). Run the deployed
   read path against the ASSEMBLED TREE with `PYTHONPATH` = the vendored packages and the app **and
   nothing else**, the ENV **parsed out of that tree's own Dockerfile** (never restated in the probe —
   a second copy is the next variable somebody forgets), and a real person's key. Assert the packages
   resolve INSIDE the vendored tree before trusting a word of it: resolving to the checkout is exactly
   the mistake the probe exists to catch. Worked implementation: `ops/probe-codebook.py` in the OAR
   dashboard repo (a SEPARATE repo — not in this one), run there as checklist item 19a before every push.

**Verifying the deploy afterwards — health is not evidence.** A lazily-built reader reports
`reader: true` until the first page actually opens the book, so the health body said the same on the
broken revisions as on the fixed one. What is evidence:

```bash
# 1 · what the serving revision was BUILT from — not what you think you pushed
gcloud run revisions describe <rev> --region <r> --project <p> \
  --format="value(metadata.annotations['run.googleapis.com/build-source-location'])"
# → gs://…zip — download it, read its VENDORED.json, grep the fix you expect to be in it
# 2 · the revision's OWN stderr for a traceback, and the REQUEST LOG FOR A STOP
#     (a log that simply ends is an instance that died — §6)
# 3 · a signed-in page. Nobody else can do this for you; ask, and read the log while they look.
```

**And confirm the approval reached YOUR request.** On a governed deploy the console acts first and
records after, so a request sitting `pending` while a revision appears means the approval landed on a
DIFFERENT one. Read the request's own status off the book — `physical.inventory.PrincipalBook.list_requests(...)`
(per `mnem-request-loop`) is the canonical read; a **shallow** kilai clone of the request book plus
`read --path <the leaf>` also answers and is the quicker one-off (**shallow is load-bearing**: `ops/kilai.py`
dispatches to `read_shallow`, which resolves against origin's live root — a NON-shallow clone takes the
`--refish` path and fails `unknown branch 'main'`, which reads as a broken book and is not one) — rather
than inferring from the fact that something deployed.

## 6 · Reading a deployed app's logs (the debug recipe)

> **⚠️ FOOTGUN — Cloud Run fragments tracebacks and hides the real error.** Each traceback line is a
> SEPARATE log entry, and only the FIRST line is tagged `severity=ERROR` — the app frames and the actual
> exception land at DEFAULT severity. A `severity>=ERROR` query returns only the uvicorn wrapper prefix,
> never the cause. So the naive query looks empty-of-cause and you conclude "no useful logs."

**Guard — reconstruct one full traceback:**

1. Scope to the CURRENT revision and a tight window:
   ```
   gcloud logging read 'resource.type=cloud_run_revision
       AND resource.labels.service_name=<app>
       AND resource.labels.revision_name="<rev>"' \
     --project <project> --limit 400 --freshness 5m --order=asc --format='value(textPayload)' > /tmp/log.txt
   ```
   (No `severity` filter — that is what drops the app frames.)
2. Find the app frames + exception: `grep -nE '/app/|^[A-Za-z_.]+(Error|Exception)|Denied|Forbidden|NotFound' /tmp/log.txt`.
3. Print the block around the deepest `File "/app/…"` frame to read the exception line beneath it.

For request-status correlation: `--format='value(timestamp,httpRequest.status,httpRequest.requestUrl)'`
with a `httpRequest.requestUrl:"<path>"` filter shows which endpoint 500s and when.

**The real fix is app-side, and it's the coder's leverage:** an app that returns the exception TYPE +
short message + a correlation id in its 500 body (and writes the full traceback to a `diagnostics/<id>`
leaf the owner reads) removes the custodian from the loop entirely for handler-level failures — the coder
sees their own error without GCP access. The custodian log-relay above is the backstop for failures the
app can't self-report (boot crashes, OOM, the platform layer). Prefer building the app-side handler; use
this recipe until it exists.

## 6b · Datastore — an ANCESTOR carries uniqueness and AUTHORIZATION, not just scoping

Nearly shipped 2026-08-18, caught at the gate — twice, because the first write-up committed the same
defect it was warning about. The reasoning was: `example-tenant-project` runs Firestore in **`DATASTORE_MODE`**
(`gcloud firestore databases list --project=example-tenant-project` → `DATASTORE_MODE PESSIMISTIC`), so
non-ancestor queries are strongly consistent and the legacy ~1-write/sec-per-entity-group ceiling is gone.
Both facts are TRUE and both were measured. The conclusion — "the ancestor is mostly cost, drop it" — was
false.

**What the ancestor actually carries, on THIS code.** Datastore mode retires the first two; it retires
none of the rest.

| | what it carries | retired by Datastore mode? |
|---|---|---|
| 1 | strong consistency for its queries | **yes** |
| 2 | the 25-entity-group transaction limit | **yes — measured**: 30 distinct groups touched in one read-write transaction on the live database (zero-mutation commit, throwaway namespace), so the legacy ceiling is not enforced — and moot here anyway: this module opens NO transaction (`grep -c 'transaction(' datastore_repository.py` → 0; `:251` says outright "Datastore has no single multi-kind transaction of this shape", and `put_book` is a `delete_multi` plus N independent puts, `:124-134`) |
| 3 | query scoping | no |
| 4 | **key uniqueness** | no |
| 5 | **the only record of a row's `book_uuid`** | no — `:129-130` deliberately does not store it, and the adapter returns `dict(e)`, dropping the key (`:441`) |
| 6 | **binding an API key to its book** | no — see below |

**(4) is the data consequence.** `_key` (`datastore_repository.py:422-423`) builds
`(ArchivistBook, book_uuid, ArchivistPath, <path>)` and the entity **name is the bare path string**
(`repository.py:20-24`). Ancestor-less, every book's `/manifest.yobj` is the SAME key — books overwrite each
other, no error. And `delete_where(_PATH_KIND, equals={}, ancestor=anc)` at `:124` inside `put_book` becomes
a **whole-kind wipe**. That is 3 unscoped-wipe sites across 2 kinds once `remove_book` (`:227-229`) is
counted.

**(6) is the SECURITY consequence, and it is the one the first write-up missed.** `ArchivistApiParticipant` is
ancestor-scoped too (`:231-243`), and the ancestor is the ONLY thing binding an API key to its book:
`runtime.py:256-259` calls `check_api_key(repo.get_api_participant(book_uuid, key_id), …)`, and
`check_api_key` (`content/api_participant.py:192-209`) checks status, scope and secret hash — **never
`book_uuid`**. Ancestor-less, a key minted for book A and presented against book B resolves to A's row and
PASSES: cross-book deposit authorization.

**The rule: before removing a structural element, enumerate everything it CARRIES — not just the reason it
was documented for, and not just the kind you happened to be looking at.** The first write-up of this very
section named one kind and four jobs; it was wrong about one of the four and missed two more, including an
auth boundary. Grep every `ancestor=` call site and every kind, not the one in front of you.

**Uniformity, not capability — do not repeat this mistake.** Going ancestor-less does NOT unlock cross-book
queries; they already work. `_query` passes `ancestor=None` when none is given (`:425-426`) — the whole-kind
wipe above IS a cross-book query. The real gap is that rows come back unattributable (job 5), which is
fixed by **storing `book_uuid` as an indexed property — additive, no re-key**. Note it populates only rows
written from then on, so cross-book queries stay incomplete until each book's next `put_book`
(`:124-134`) backfills it: a backfill, free with the next write, not an instant switch. The repo
already demonstrates the ancestor-less shape working: `ArchivistIntegrityAlarm` names itself
`f"{book_uuid}|{missing_kuri}|{kind}"` (`:319`) and serves `integrity_alarms(book_uuid=None)`
(`:338-341`).

So a re-key buys uniformity only, and costs: the entity name must carry the book, `delete_where` must filter
on an indexed `book_uuid`, every composite must be redefined and **deployed AND `READY` before** the querying code — created is
not ready; check with `gcloud datastore indexes list --project=<project>`, whose `STATE` column must read
`READY` for every composite the query needs, every `ancestor=` call site changes, and existing entities keep their old
keys — so the cutover is a full re-projection, safe only where the index is derived and rebuildable.

**The recipe above is a PLAN TO BE VALIDATED, not a proven migration.** An agent reported implementing it
correctly during this work and reverting when the motive dissolved — but no artifact survives: no branch, no
commit, no stash, and every checkout still carries all 8 `ancestor=anc` call sites. Implemented is not
implemented-correctly is not verified. An earlier draft of THIS section asserted "known-good" on that
self-report alone, which is the defect this section exists to warn about, committed inside the warning.
Validate every step yourself. This is a price, not a prohibition — and not a shortcut.

**A live gap found while writing this, unrelated to the ancestor:** `delete_where` is unchunked TODAY
(`:457-459`, a one-batch `delete_multi`; the installed client does no client-side chunking), and the delete
set is the same size with or without the ancestor. So any book over the per-commit mutation cap **already**
fails `put_book`/`remove_book` on the Datastore backend. Chunk it regardless of whether anyone touches the
ancestor.

## 7 · The footgun ledger (append every avoidable issue here)

The standing practice: when an avoidable GCP issue costs a debugging round-trip, (a) fix it, (b) fold the
guard into the owning script/skill, and (c) **add a row here**. Newest issues at the bottom.

The ledger is EXECUTABLE, not advisory: **`ops/preflight-gcp-install.sh <project> <region> <app>
<deployment> [service] [app-url]`** mechanically runs every machine-checkable row (#1 dropped-secret
diff, #3 list-condition shape, #4 enqueuer grant, plus §4c/§4d/region agreement) read-only, and exits
non-zero on any ❌. Run it BEFORE enrolling an app and AFTER every deploy — row 4 fired live AFTER it
was ledgered precisely because nothing was running the checks. A new ledger row with a checkable guard
should also land as a check in that script.

| # | Symptom | Cause | Guard (and where it lives) |
|---|---------|-------|----------------------------|
| 1 | Secret-mounted env/volumes vanish; app boots "unconfigured", endpoints 500 | `gcloud run deploy --set-secrets` REPLACES the whole secrets mapping | Use `--update-secrets`; diff prior revision's env+volumes after (§2) |
| 2 | `AttributeError: 'Stack' has no attribute '<recent method>'` on a deployed app whose source+wheel have it | pinned-`0.0.1` wheels + Cloud Build layer cache reuse a stale `pip install` layer | `pip install --force-reinstall` the mnem wheels every build (§1); fold into `custodian_toolbox.tools.deploy`/starter Dockerfile |
| 3 | App writes+reads fine but 403s on ENUMERATE (`storage.objects.list denied on the bucket`) | list IAM conditioned on `resource.name` (object-scoped); list is bucket-scoped | Condition on `objectListPrefix` request attr via `--condition-from-file` (§3); fold into the granting script |
| 4 | An endpoint that schedules a commit window 500s; first `tasks.create` PermissionDenied (hit live 2026-07-12: queue + `run.invoker` provisioned, enqueuer missing) | queue created but no enqueue binding on the app SA | LANDED (commit 19d4df9): `ops/provision-session-write.sh` step 2 does the idempotent queue-scoped `roles/cloudtasks.enqueuer` grant; check with `gcloud tasks queues get-iam-policy` filtered to enqueuer+SA (§4b) |
| 5 | "No useful logs" / only the uvicorn wrapper shows for a 500 | Cloud Run tags only line 1 `severity=ERROR`; app frames are DEFAULT severity | Query without `severity`, scope to revision+window, grep `/app/` (§6) |
| 6 | An outbound API call that puts a secret in an HTTP HEADER silently fails (`status=0`/no response), yet the identical key works from a shell test (hit live 2026-07-14: the Brevo verify-email "silent no send", chased all the way to a bogus "Cloud Run egress is blocked → move to App Engine" theory before the log showed it) | the Secret Manager value has a TRAILING NEWLINE (from `echo`/a paste); urllib REFUSES a header value containing `\n` (`ValueError: Invalid header value b'…\n'`); a shell `$(…)`-read of the same secret STRIPS the newline, so every hand reproduction passes and masks the bug | `.strip()` EVERY credential before using it in a header (guard in code — loops `verify_ext.brevo_send`/`turnstile_verify`); create secret values with `printf %s`/`--data-file`, never `echo` (§2); and never trust a `$(…)`-read key to match a runtime that reads the raw env secret |
| 7 | Deploy fails at revision-create: `Permission denied on secret …/<new-secret>/versions/latest … service account must be granted roles/secretmanager.secretAccessor` (hit live 2026-07-13, loops Phase A: minted new secrets, `--update-secrets` referenced them, the SA was never granted) | a NEWLY-minted secret is referenced by `--update-secrets` but the app SA holds `secretAccessor` only on the OLD secrets — the grant is easy to forget precisely because the existing ones were granted long ago | On minting ANY new app secret, immediately `gcloud secrets add-iam-policy-binding <secret> --member serviceAccount:<app SA> --role roles/secretmanager.secretAccessor` (per-secret, least-privilege) BEFORE the deploy; a deploy preflight should assert the grant for EVERY secret the new revision references, not a fixed set |
| 8 | Every tenant Cloud Run deploy 403s at image-pull: `artifactregistry.repositories.downloadArtifacts denied` (hit live standing up the first managed tenant — granted by hand to unblock) | tenant service images live in the CENTRAL `mnem-images` Artifact Registry (project `mnem-administration`), a DIFFERENT project than the tenant; the tenant's Cloud Run service agent `service-<projectNumber>@serverless-robot-prod.iam.gserviceaccount.com` holds no reader grant there, so the cross-project pull is denied. The agent is named from the tenant project NUMBER (not id), which only exists after project creation | LANDED (mnem-cloud provisioner GCP_READY, commit 66125c9): `services/provisioner/src/mnem_provisioner/steps/project_factory.py` reads the tenant projectNumber back via `gcp.get_project` and idempotently grants that Run service agent `roles/artifactregistry.reader` on the central repo (fully-qualified `projects/<p>/locations/<l>/repositories/<r>` resource, derived from one `artifact_registry` config source); FakeGcp unit test asserts the binding. Any new central-registry-backed multi-project deploy needs the same per-tenant grant |
| 9 | A background WORKER (no HTTP server — e.g. chain-watcher, custodian-loop) deployed as a Cloud Run *service* never reports Ready / flaps; or a one-shot worker exits 1 ("nothing to watch") (hit live, first tenant SERVICES_READY) | Cloud Run *services* must serve HTTP on `$PORT` and are health-checked on it — a worker has no server; and a duty-less worker no-ops and exits non-zero | Deploy genuine run-to-completion workers as Cloud Run **JOBS** (`gcloud run jobs deploy`), never services; pass the duty via `--args`. Classify every unit HTTP-service vs worker-job up front. **CORRECTION (wake model, ledger 21):** `custodian-loop` is RETIRED (WORKER_SERVICES is now `{chain-watcher}`), and `chain-watcher` is NOT a run-to-completion job — it must run **RESIDENT** (a persistent, reconnecting chain subscription) on a **node VM**, not a `--once` Cloud Run Job (deployed as a Job it "Completes" once and never fires again — exactly what stranded a `<chain>-testnet` tenant). `custodian-session` is a resident HTTP **service** |
| 10 | A service boots then crashes/500s on its first write: `Read-only file system` / `unable to open database file` (hit live: autoapprover's relative sqlite) | the Cloud Run container filesystem is **read-only except `/tmp`**; a service writing to a RELATIVE path (cwd) hits the read-only image layer | Point durable state at a writable dir — set `WORKDIR`/`HOME` to a writable path (a `useradd`'d home) or `/tmp`, or a mounted GCS volume; never write relative to cwd. LANDED in the autoapprover image (writable appuser home). Check any service that keeps local sqlite/state |
| 11 | The public, keyless front door (intake) 403s every visitor | Cloud Run deploys **IAM-gated** (`--no-allow-unauthenticated`) by default; a public front door needs anonymous invoke | Deploy public surfaces with `--allow-unauthenticated`; keep signing keys OUT of them (intake carries only a bearer token). Tag which services in the set are public so the deploy sets the flag deterministically (don't rely on a default) |
| 12 | A unit that FAILED its first deploy (a broken shell revision) is never healed — the provisioner re-run reports "already exists, skipped" and the tenant stays half-broken | `service_exists`/`job_exists` idempotency keys on PRESENCE, not health — a not-Ready shell counts as "exists" and is skipped | Redeploy when the resource is ABSENT **or not Ready** (inspect `status.conditions[type=Ready].status`); skip only a healthy one. Idempotency must *heal*, not merely *avoid recreating* |
| 13 | A Cloud Run service times out reaching a service bound to a VM's internal IP (the chain node RPC on `10.x:9944`) | Cloud Run has no VPC route by default — a GCE internal IP is unreachable without egress into the VPC | Create a **Serverless VPC connector**, attach it (`--vpc-connector`) with `--vpc-egress private-ranges-only` **only on the services that touch the in-VPC endpoint**, and open a firewall for the connector's CIDR → the target port. LANDED (tenant `mnem-run-connector`; a `VPC_SERVICES` subset, not the whole set). Pairs with metarium gotcha #17 (the node must bind `--unsafe-rpc-external --rpc-methods safe --rpc-cors all`) |
| 14 | A service image builds green but crashes at import: `ModuleNotFoundError: google.cloud.storage` (hit live: index/autoapprover) | the service uses a lib pulled only TRANSITIVELY by a sibling package (`content`) that doesn't declare it; a `pip install <service>` alone doesn't get it | Each service DECLARES its own runtime deps (added `google-cloud-storage` to index/autoapprover); never rely on a sibling's transitive dep. A green build is not a green boot — always run the §5 first-request check |
| 15 | `gcloud iam service-accounts add-iam-policy-binding <email>` → `NOT_FOUND: Service account projects/<UNRELATED>/serviceAccounts/<email> does not exist`, where `<UNRELATED>` is some stray active project (hit live at GCP_READY) | given the BARE SA email, gcloud resolves it against `core/project` (the shell's current active project), NOT the SA's own project encoded in the email | Pass the fully-qualified `projects/-/serviceAccounts/<email>` — the `-` wildcard makes gcloud infer the SA's project from the email. LANDED (provisioner `gcp.add_iam_binding`). Same class as the "always `--project`" rule (§ below) |
| 16 | A per-project gcloud call fails against a project you never named — e.g. `billing budgets create` → `billingbudgets API not enabled on <stray-project>` — even though every resource `--project` was correct (hit live at GCP_READY) | some gcloud commands charge API quota / resolve context to `core/project` (the shell's active project), which on an operator machine is whatever was last `config set` — not the resource's project | Run provisioning with `CLOUDSDK_CORE_PROJECT=<control-project>` exported for the WHOLE run so any fallback lands somewhere sane, AND pass `--project` on every resource call; treat secondary guardrails (a budget alert) as **best-effort** so a stray-project quota gap can't fail the whole step (LANDED: budget is best-effort in `project_factory`). Never rely on `gcloud config set project` for correctness (see §"config set is not reliable") |
| 17 | Every service blob read 403s: `storage.objects.get denied` on the tenant CONTENT bucket — services reach the chain + index fine but no bytes come back (hit live standing up the first managed tenant's codebook: every read of `gs://<dep>-content` was denied; granted by hand to unblock) | provisioning grants the tenant RUNTIME SA Run/Tasks/Secrets/AR roles but NO storage role on the tenant content buckets — the services read/write blobs DIRECTLY against `gs://<dep>-content` / `gs://<dep>-public`, so every object op is denied. Easy to miss because the health checks that don't touch blobs all pass | Grant the runtime SA `roles/storage.objectAdmin` on `gs://<dep>-content` AND `gs://<dep>-public`. The guard is the PROVISIONING ACT — the mnem-cloud provisioner (CONTENT_PLANE_READY/GCP_READY) must make the grant idempotently when it creates the buckets, never a hand fix; §5's first-request check must exercise a real blob read so a missing grant fails the stand-up, not the first user |
| 18 | An **App Engine** service that BUNDLES sibling packages into a self-contained deploy dir crashes on boot — `ModuleNotFoundError`, every request 502/503 (hit live redeploying the mnem.com control plane: `mnem-web` missing `pyotp`+`google-cloud-datastore` — it vendors `auth_service`→`twofa`; `control-api` missing `httpx` — `build_app()`→`BrevoMailer`) | App Engine Standard can't install uv-workspace path deps, so `ops/deploy-web.sh`/`deploy-control-plane.sh` vendor the package SOURCES side-by-side and ship a hand-maintained `requirements.txt` of third-party deps — which DRIFTS: a dep added to a vendored package isn't reflected in the bundling service's requirements. (The App Engine analog of Row 14.) Worse for **deferred** imports (`import httpx` inside `BrevoMailer.__init__`) — they don't fail until `build_app()` runs, so `import <svc>.app` "passes" locally while boot crashes | PREFLIGHT with a **static AST scan** of the vendored source set for every top-level third-party import, diffed against the service's `requirements.txt` — this catches deferred/function-level imports a bare module import misses. Use **python3.12** for any local import check (system `python3` is often <3.10 → dies on `str\|None` annotations, a false negative). ALWAYS `gcloud app deploy --no-promote` first → hit the version URL (`/openapi.json`/health/known route, retry for cold start) → only then promote (`gcloud app services set-traffic <svc> --splits=<ver>=1`). Every one of these was caught with ZERO production impact this way |
| 19 | An **App Engine** service 403s at boot: `PermissionDenied: secretmanager.versions.access denied` — though the secret exists and a same-named SA can read it (hit live first-deploying `billing`: `stripe-secret-key` was granted to a dedicated `billing@…iam` SA, but the service booted as the default SA and 403'd) | App Engine Standard runs a service as the **default `<project>@appspot` SA** unless its `app.yaml` sets `service_account:`. A secret granted to a DEDICATED service SA is invisible to a service still running as the default SA. (auth/control-api boot fine because the default SA holds `auth-session-secret`.) | Match the SA the service ACTUALLY runs as to the secret's accessor: either (a) set `service_account: <dedicated-SA>` in `app.yaml` — but then the deployer needs `iam.serviceAccounts.actAs` on it AND that SA needs the service's OTHER roles (datastore/bigquery); or (b, simplest, matches the control-plane pattern) grant the default `@appspot` SA `roles/secretmanager.secretAccessor` on the secret. Same class as Row 7, with the run-as-SA twist. A boot check must exercise a real secret read. **Note:** these grants are operator IAM — the auto-mode classifier blocks an agent-inferred binding; the operator names the exact grant or runs it |
| 20 | A tenant is provisioned + "live" but **cannot accept operators** — a join deposit sits `/pending` forever, or there's no stable URL to deposit to (hit: a `<chain>-testnet` tenant — the `intake` service is deployed but only on a raw `*.run.app`, and no admit/seat loop runs) | provisioning stood up the intake SERVICE but never established the ONBOARDING **capability**: (a) no **domain** mapped to the intake (a joiner has only a raw `*.run.app` hash URL — not a real entry point), and (b) no **admit + seat back half** wired (the onboarding loop + `file-principal`/`file-whoami` never run for a funnel/Cloud-Run tenant) — see the two-halves model | Provision the onboarding CAPABILITY, not just the intake process — **the real blocker is the back half, not the URL. (a) Sharing:** the raw `*.run.app` of `intake` IS a shareable join entry point; a **domain** (`join.<tenant>.<apex>`, `mnem-domains` + Cloud Run domain-mapping) is a branding/stability **upgrade, not a gate** — do NOT treat a domainless tenant as un-joinable. Expose a shareable **`skill.md`** at the join URL (a join skill an operator hands a prospective joiner) and support **revert/withdraw** of a pending intake request. **(b) The admit+seat back half = the WAKE MODEL** (ledger 21): a join deposit is a book update → resident `chain-watcher` POSTs the index → index wakes `custodian-session` → surfaces the join request → **human admits by signing with the CUSTODIAN key** → seat (`file-principal`/`file-whoami`, whoami born at seat) AS the tenant, in-VPC. NOT a separate admit/seat loop. So **joinability = the resident watcher + session running (+ the runtime-key listener grant)**, not a domain. Provisioning VERIFY: watcher alive (index "last heard from chain" fresh) + a test Packet-1 surfaces. Full spec: mnem-cloud `docs/design/custodian-cloud-session.md` + `docs/plans/tenant-onboarding-and-join.md`; operator side in `mnem-administration` §Onboarding |

| 21 | The tenant "back half" is deployed wrong: `chain-watcher` as a `--once` Job (dead after one run), `custodian-loop` present, no `custodian-session`, and/or `index`/media locked at **Google IAM** (403) — so book updates wake nothing, reads fail, and the instinct is to break glass every time (hit: a `<chain>-testnet` tenant) | the funnel provisioned the *shell*, not the WAKE MODEL, and reached for the wrong auth layer | Deploy the tenant runtime per `docs/design/custodian-cloud-session.md`: **(1)** `chain-watcher` RESIDENT on a node VM (reconnecting on drop), a thin detector that **POSTs channel root-changes to the index**; **(2)** the **index is the hub** — updates the full-channel projection + fires CI actions by channel type (request book → wake `custodian-session`; codebook → deployer) + surfaces **"last heard from chain" / "never heard from watcher"**; **(3)** `custodian-session` a resident HTTP service on a **runtime key** (never the sudo seed); **(4)** retire `custodian-loop`. **Auth is the CHAIN, never Google IAM:** every index query is **substrate-key-signed** + ACL-checked against the cached projection; `index`/media are **public but chain-gated** (a remote operator reads the same way) — do NOT add `run.invoker`/id-tokens to "fix" a 403. **Two keys:** custodian key = human sign-only; runtime key = **listener** by default, **actant on a single channel** only on per-channel auto-approve. **All system services are codebook-managed** (index·media·session·autoapprover·intake·gateway·watcher) — mnem-cloud holds the common upstream; tenants fork + opt-in update via the index codebook-CI route |
| 22 | A keyed tool-runner (the archivist Stack — seat/provision/file/anchor) deploys, reports **Ready**, passes `/healthz`, then `FileNotFoundError`s on `MNEM_KEYRING_PATH` at the FIRST real seat/anchor (hit live standing up the first managed tenant's runner) | the runner was wired with only the **chain arm** (`MNEM_RPC` + signing key); the **Stack arm** — the deployment keyring as a secret VOLUME at `MNEM_KEYRING_PATH`, the content-store ref, the index URL — was never mounted. A missing secret VOLUME (unlike a missing env string) is invisible until a code path opens the file, so boot + health both pass | Wire all **three arms** at deploy (chain · Stack · onboarding — §4a); the keyring is a `--update-secrets /path=<secret>:latest` VOLUME, never an env string. **Boot-Ready ≠ working:** the install is not done until a LIVE seat smoke-passes (§5 step 2), not merely `/healthz` green |
| 23 | A service-to-service call inside the tenant 403s — a session/BFF reaches the keyed runner ("the hand") and gets `PermissionDenied`, though the runner is healthy (hit live: the session SA had no invoker binding on the hand) | the runner deploys `--no-allow-unauthenticated`; `run.invoker` was granted to the web/BFF SA but NOT to the **sibling SERVICE SA** that calls it. A hand with no sibling-invoker grant is a service nothing internal can call. Compounded when the invoker-SA is an OPTIONAL install param that silently skips the grant when unset | Grant `run.invoker` to **every** caller identity as a SET at install — the web/BFF SA AND each sibling service SA (§4a IAM matrix). If the invoker-SA param is optional, make it LOUD (fail/warn+record) — never a quiet default that ships a runner nothing can call |
| 24 | A redeploy silently DISARMS a feature: a `custodian-session` redeploy dropped `MNEM_TOOLBOX_URL` + `MNEM_CUSTODIAN_SS58`, so `SeatConfig.seat_backend_armed` went false and Approve 503'd — the seat backend vanished though the service was healthy (hit live redeploying for the whoami-seal, mnem-cloud #167) | this is the **env-var twin of Row 1's `--set-secrets` trap**: `gcloud run deploy --set-env-vars` REPLACES the entire env mapping, so any var the deploy SCRIPT doesn't re-emit is dropped. The two coords were never in `ops/deploy-custodian-session.sh`'s `ENV_PAIRS`, so every redeploy silently disarmed the seat | The deploy script must emit the FULL env set (all arming coords) as passthroughs — `[[ -n "${VAR:-}" ]] && ENV_PAIRS+=("VAR=${VAR}")` for each. After ANY `--set-env-vars` deploy, DIFF the new revision's env against the prior (`gcloud run revisions describe <prev> --format='value(spec.containers[0].env)'`) — a missing arming var = a silently-disarmed feature. Same guard as Row 1, env side |

| 25 | An import-vs-`requirements.txt` preflight (row 18) reports a dep as MISSING that is plainly required — `google-cloud-datastore` is right there in the file — so a good deploy is blocked and the natural next move is to distrust the whole check (hit building the governed App Engine arm, caught by its own test) | `from google.cloud import datastore` parses to an `ImportFrom` whose **module is `google.cloud`** — the child name lives in `node.names`, not the module. Matching on the module alone hunts for a `google-cloud` distribution that does not exist. The same trap applies to every namespace package (`google.auth`, `opentelemetry`, `azure`) | For a namespace-package prefix, record `module + "." + alias` and try dist candidates **most-specific-first** (`google-cloud-datastore`, then `google-cloud`); for everything else the top-level name, through an import→dist map for the known mismatches (`yaml`→`pyyaml`, `jwt`→`pyjwt`). `physical.appengine._dist_candidates`. A preflight that cries wolf gets switched off, so a FALSE POSITIVE here is worse than the drift it guards |
| 26 | An App Engine deploy's post-deploy verification "only retries N times" but actually issues N x len(paths) HTTP calls — so a budget sized for a cold start silently over- or under-shoots, and a **Flex** deploy sized with **Standard's** patience fails a perfectly healthy version (caught by a test whose arithmetic was wrong before the code was) | an "attempt" is one **round over every verify path** (`/healthz`, `/`, `/openapi.json`), not one fetch. Standard's 5 rounds = 15 calls; Flex's 20 = 60. Flex provisions a VM and boots a container, so first response is MINUTES not seconds | Size the budget in ROUNDS and state the multiplier where it is set (`physical.appengine._VERIFY_ATTEMPTS`: standard 5, flex 20) — but rounds are **not the resource being budgeted; TIME is.** 5 vs 20 *immediate* retries cover the same wall clock, so Flex's claimed patience for a boot "measured in minutes" bought nothing at all until real backoff landed (#437 review): `appengine.verify_backoff_delays` is pure so the budget is assertable without a clock (flex ~8.5 min, standard ~15 s) and `sleep` is an injected seam. The failure mode to design against is **"good version rejected"** — an operator burned by a spurious verify failure starts promoting without verifying at all, which discards the entire reason for the `--no-promote` split |
| 27 | Decommissioning an App Engine service by porting `gcloud run services delete` leaves resources alive and/or issues commands certain to fail — and an operator reasonably believes the app is gone when it is not | THREE App Engine facts have no Cloud Run analogue. **(a)** The App Engine **APPLICATION can never be deleted** — one per project, one region, permanently (the same irreversibility that makes the deploy non-delegable); teardown can only reach a SERVICE or a VERSION. **(b)** The **`default` service can never be deleted either** — App Engine refuses, *and* it is where another tenant's live traffic sits. **(c)** For **Flex**, deleting the service does release the VM, but it is `gcloud app versions stop` that releases it PROMPTLY | `physical.service_teardown.teardown_plan` (pure, so the ORDERING is testable): for Flex, `versions stop` FIRST (so the VM is released even if the delete then fails for an unrelated reason), then `services delete`; `default` is never deleted, only **warned** about; always warn that the APPLICATION survives. Standard skips the stop — it scales to zero, so issuing it is just another command that can fail. **What `default` does differs by env** (#437 review): FLEX `default` still gets its `versions stop`, because there the stop releases a VM that is genuinely costing money; STANDARD `default` issues **NO command at all** and warns TWICE — the un-deletable refusal, plus the stop it deliberately did not issue, quoting the exact manual command — because a command that releases nothing, on the one service the operator is simultaneously being told is untouchable, is the most confusing failure available. **And the teardown runs FIRST, the retirement is filed only once it lands** (`physical.commission.decommission`, `bootstrap.app_decommission.decommission_app`): retiring first was #450's mutate-then-risk class over again (#437 findings 4+5) — a teardown that raised for any reason (a stale `ae_version`, a version already stopped, a permission gone) left record-says-gone / resource-still-billing, and `physical.footprint` did **not** report that state at all: the retired record MATCHED its own running service and landed in `filed`. It does now, via a `retired_but_live` bucket that FAILS the reconcile. Teardown-first also inverts which way a partial failure lands — an ACTIVE record for a resource that is gone, reported `stale`, the module's own lower-severity drift |
| 28 | Running row 18's import preflight against an App-Engine-**FLEX** build context reports the image's own dependencies as missing and blocks every good Flex deploy | row 18 guards a **Standard-only** packaging hazard: Standard cannot install path/workspace deps, so a service vendors sibling SOURCES and hand-maintains `requirements.txt`, which drifts. **Flex builds a Dockerfile** — its dependency closure is whatever the image installs, and there is no vendored-vs-requirements gap to drift at all | Scope the preflight to `ae_env == "standard"`. Pin BOTH directions in tests (the same context Flex ships, Standard must refuse) so the skip reads as a deliberate boundary rather than a hole someone later "fixes" |
| 29 | A service silently starts costing money at rest: an `app.yaml` declaring `env: flex` is deployed by a path that believes it is Standard, so a VM is held continuously and **no janitor watches it** (Standard needs none, because it scales to zero) | App Engine deploys **what the DESCRIPTOR says**, not what the caller intended. The two environments differ in cost at rest, in build input, and therefore in `runtime_class` (`app_runtime.RUNTIME_CLASSES`: flex is the **`vm`** case, standard is `cloudrun`) | CROSS-CHECK the descriptor against the request and refuse a mismatch in BOTH directions (`appengine.app_yaml_env` vs the requested `ae_env`) — and likewise refuse when `app.yaml`'s `service:` disagrees with the target service, or declares none at all (App Engine would deploy it AS `default`). A wall must know **every spelling of the thing it guards**: `vm: true` is App Engine's LEGACY spelling of flexible, and while the reader knew only `env:`, a `runtime: custom` + `vm: true` descriptor read as `standard`, walked through this very cross-check, and filed `runtime_class="cloudrun"` on a service holding a VM (#437 review) — the exact leak the row exists to stop. A descriptor declaring BOTH and contradicting itself (`env: standard` + `vm: true`) RAISES rather than guessing; either guess is wrong half the time. Read every key through ONE column-0-anchored, comment-tolerant reader (`appengine.app_yaml_scalar`, reused from the `dispatch.yaml` treatment rather than a second parser) serving `env`/`vm`/`service`/`service_account`, so a trailing `# comment` cannot blind one key while another sees through it — the `service:` key had that same defect failing the OTHER way, rejecting correct descriptors. DERIVE `runtime_class` from `(platform, ae_env)` rather than accepting it from a caller: `cloudrun.runtime_class_for`. Getting it backwards is a silent money leak, not a cosmetic mislabel |
| 30 | A decommission deletes the WRONG TENANT's live service — same service name, different project — or lands in whatever project the machine happens to be pointed at (found by the #437 adversarial review, before any live run) | `gcloud` with **no `--project`** falls back to the ambient `gcloud config` project: a machine-local setting neither the record nor the caller controls, so the delete lands wherever that happens to point. And the record carried no `project` at all, so the caller's closure was the ONLY thing saying which tenant a teardown meant — nothing could contradict it. Two tenants legitimately run same-NAMED services (`custodian-session`, `mnem-web`), so this is the normal shape, not a contrived collision | Put the project **on the record** (`cloudrun_service` `$version` 1.3.0) and make the RECORD authoritative: `service_teardown.resolve_project` REFUSES a caller that names a different project rather than picking a side, and refuses the case where NEITHER names one — falling through to ambient config is the blast radius, not a default. No argv the module builds can omit `--project`. Reach the type bump from a **WRITE path** (`Inventory.file_cloudrun_service` → `ensure_cloudrun_type`, register-or-upgrade), never founding-time only: #422's F1 lesson is that a founding-only bump is INERT and strict validation then rejects the first record carrying the new property |
| 31 | A capability/bearer feature is deployed, every unit test passes, and the feature is **100% dead in production** while the surface stays healthy — a freshly minted per-operator relay token 401s at the relay, though master-token traffic works perfectly (hit live on the relay-op-token e2e; mnem-cloud #184 fixing #181) | the verifier was loaded through a **lazy import wrapped in a broad `except Exception` that returns `None`**, and the relay is a deliberately LIGHT image (`mnembook[live]` + `chain-relay`; `mnembook` declares `dependencies = []`) so `content` — where `relay_tokens.py` lives — **is not installed in it at all**. Every capability check therefore got verifier `None` and fell through to reject. The **fallback path (the master token) kept working, which is exactly what masked it**: all pre-deploy validation exercised the master and passed. Row 14's missing-transitive-dep, but silent instead of a crash, because the failure was caught and degraded rather than raised | **VENDOR the algorithm into the image at deploy** — `ops/deploy-chain-relay.sh` copies the one pure-stdlib `content/relay_tokens.py` into the `chain_relay` package (fatal if the source is absent), and `auth._load_verifier` prefers `chain_relay.relay_tokens` with `content.relay_tokens` as the dev/test fallback: ONE source, copied fresh each deploy ⇒ no drift, and the relay stays light. The general guard: **a swallow-and-return-`None` around a SECURITY check is a silent feature-kill** (and the clause here is `except Exception`, broader still than the `ImportError` it was meant to catch) — make the degraded path either fail loudly at BOOT or be asserted by a §5 post-deploy check that exercises the NEW credential type, never only the old one. A green test suite proves the algorithm, not its presence in the image |

| 32 | Every governed deploy/stop/resume/expose request fails with `FileNotFoundError` on `gcloud`, **inside a Cloud Task, after the custodian already approved it** — while every chain tool on the same hand works perfectly (hit live standing up a managed tenant) | the tool-runner image was `python:3.12-slim` + pip, but `custodian_toolbox.tools.deploy.live_runner` and `physical.appengine.deploy_appengine` **shell out to `gcloud`**. Nothing noticed because the CHAIN tools talk to the node over RPC and never exec a binary — so every test that exercised the hand passed, and the one class of tool that needed the binary was the one class nobody's test path covered. Failure lands after the human decision is spent, in a log nobody reads | Install `google-cloud-cli` in the image (**no components** — `gcloud app deploy` uploads a tree and Cloud Build does the rest) **and add `RUN gcloud --version` as a build-time GATE**, so an image missing it cannot build. General rule: **a service that shells out to a binary must PROVE that binary at build time** — one `RUN <bin> --version` converts a production-only failure into a build failure. §4b |
| 33 | An approved App-Engine `deploy_service` would have failed on IAM at fulfilment: the tenant SA had `run.admin` but no `appengine.deployer` — and the grant, once applied by hand, vanishes at the next redeploy while a FRESH tenant never has it at all (hit live standing up a managed tenant) | a hand-applied grant is state the deploy does not own, so the next deterministic redeploy silently regresses it — the IAM twin of §2's "`--set-env-vars` REPLACES the whole mapping". Only the platform that broke gets noticed, so the *other* platform in `DEPLOY_PLATFORMS` stays a landmine | The deploy script GRANTS them and re-asserts on every deploy (`ops/deploy-mnem-toolbox.sh`, the `#38` rule this file already applied to the STACK env): `run.admin`, `appengine.deployer`, `appengine.serviceAdmin`, `cloudbuild.builds.editor`, `artifactregistry.writer`, `iam.serviceAccountUser` — covering **every platform `DEPLOY_PLATFORMS` names**, not the one that broke. A kind the hand accepts and then dies on IAM is worse than one refused at approve time. §4b |
| 34 | A deploy is "verified" against a revision that serves NO traffic — the check reads a weeks-old image and passes (made twice in one day) | `--format="value(status.traffic[0].revisionName)"` reads by POSITION, and **tagged** revisions (`cutover`, `joinfix`) sort to the front of `status.traffic` with `percent=None`. `[0]` is therefore routinely a 0% revision. Compounded by the known `--tag` pin: a tagged cutover pins traffic BY REVISION NAME, so later plain deploys build, succeed, and never serve | Select by percent, never position: `gcloud run services describe … --format=json \| jq -r '.status.traffic[] \| select(.percent == 100) \| .revisionName'`. After any tagged cutover, check the split (and `update-traffic --to-latest` when latest is what you mean). §5 |
| 35 | An **App Engine** deploy builds green then dies at boot with `ModuleNotFoundError: No module named 'index'`, or with `exec: gunicorn: not found` (both cost a broken tenant-index deploy) | App Engine Standard puts the **app root** on `sys.path` and nothing else, so vendored packages staged under `pkgs/` are unimportable — the Cloud Run image shape (`COPY pkgs/` + `pip install /app/pkgs/*`) does NOT transfer, and the archivist doc that said "vendors content + index into `pkgs/`" was describing the wrong runtime. Separately, the buildpack reads exactly `requirements.txt`: staged under its repo name (`requirements-appengine.txt`) it installs **nothing**, and the first symptom is a missing entrypoint binary, which reads like a runtime bug rather than an empty install | Stage packages FLAT at the app root (`app.yaml` · `requirements.txt` · `index/` · `content/`), and stage `requirements-appengine.txt` **as** `requirements.txt`. Assert both in the staging script rather than by eye. Row 18's `--no-promote` → verify the version's own `-dot-` URL → `set-traffic` discipline is what makes either of these survivable — a promoted broken index build took a tenant's whole read path down for ~2 minutes |
| 36 | An **App Engine** redeploy silently DROPS the service's runtime env — the new version boots healthy and serves wrong (no channels, no namespace, no store ref) | the committed `app.yaml` carries only COMMENTS where the env goes (correctly — tenant values are never committed), so the env lives ONLY on the serving version. A staged deploy that doesn't re-read it ships an empty `env_variables`. This is Row 24's `--set-env-vars` replace-trap in App Engine clothing, and quieter: there is no deploy error, and health passes | READ the live env off the serving version and write it into the staged `app.yaml` before deploying: `gcloud app versions describe <version> --service=<svc> --project=<project> --format="json(envVariables)"`. For the tenant index the set is `INDEX_DATASTORE_NAMESPACE`, `INDEX_CLOUD_STORE_REF`, `INDEX_TRUSTED_PUSHERS`, `INDEX_CAPABILITY_KEY_SECRET`, `INDEX_TASKS_QUEUE`/`INDEX_TASKS_LOCATION`. **Not `INDEX_BOOK_CHANNELS`** — the index resolves every book from the watcher-projected `BookUuidToChannel` map, and a static map (one generated for channels 1–11 sat on mummai's index until 2026-09-27) only shadows it; drop it if a serving version still carries it. Diff staged-vs-live before promoting, the same way Row 1 diffs Cloud Run revisions |

| 37 | A governed request, APPROVED on a live tenant, comes back `501 fork_codebook driver unavailable: the archivist kilai toolchain is not importable (No module named 'ops')` — while every other tool on the same hand works (hit live on a tenant `deploy_service`) | the deploy tool did `from ops.kilai import _build_stacks, save_worktree`, and **`ops/` is the repo's CLI SCRIPT directory**: no `__init__.py`, so it resolves only via PEP-420 namespace packages while the repo ROOT happens to be on `sys.path`. The toolbox image stages `services/{physical,bootstrap,content,mnembook,index}` and **never stages `ops/`**, so the import could not have worked in the artifact under any circumstances. Compounded by reaching a name its owner marked private (`_build_stacks`) across a packaging boundary. Fails after the human approval is spent, in a Cloud Task log nobody reads | **If a service imports it, it must be a STAGED PACKAGE and the name must be PUBLIC.** Move the code into a package the image already installs and export it publicly (`bootstrap.kilai.build_stacks` / `save_worktree`), leaving `ops/` a thin CLI over the same package — never stage the script dir to make a bad import work. A `from ops.*` import inside a service is a deploy-time failure waiting to happen. §4b |
| 38 | The whole test suite is green and the feature is 100% dead in the deployed image (row 37's own failure; also the shape of rows 31 and 32) | **pytest runs from the repo root**, which is precisely the one environment where the unstaged directory resolves. The suite proved the algorithm and said nothing about what got staged — and no test could have caught it, because every test ran with the repo root on `sys.path` | For **any seam a deployed image depends on**, write the test that imports it with the repo root STRIPPED from `sys.path` (and the stale `sys.modules` entries deleted), asserting the seam either works off staged packages or raises **its own typed refusal** (`NotImplementedError` → a clean 501), never a bare `ModuleNotFoundError`. One per `# live-only` lazy seam. §4b |
| 39 | Every governed deploy 501s on the record half: no `deploy_service` can file its `cloudrun_service` record, and `stop_service`/`resume_service` cannot flip one — so a deployed service is born `unfiled` (an orphan to `footprint`, invisible to `app_fleet`, unresolvable by a later teardown) | `MNEM_INVENTORY_BOOK_UUID` / `MNEM_INVENTORY_CHANNEL` were never passed to the toolbox, so `live_fleet` raised outright. The coords were never *missing*: the custodian's inventory IS its principal book, the same coords the session already gets — they simply were not handed to the hand | The **`#38` rule** again (§2 for the STACK env, row 33 for IAM, this row for the record + target coords): the deploy script emits them on EVERY deploy — `MNEM_INVENTORY_BOOK_UUID` + `MNEM_INVENTORY_CHANNEL` from `SESSION_PRINCIPAL_*`, plus `MNEM_GCP_PROJECT` + `MNEM_GCP_REGION` (the deploy TARGET — the tool refuses the ambient gcloud project on purpose, row 30, so the custodian's answer must arrive as env). §4b |
| 40 | Worse than row 39's outright refusal: the coords are "set" to **channel 0** and every read succeeds — every existing service reports `fresh`, every REDEPLOY is presented to the approving custodian as a **first provisioning**, and a deploy files a duplicate lineage over a live one | the deployed hand's `stack.inventory` addresses **channel 0, the unset sentinel**. A read against channel 0 does not error — it answers **EMPTY**. An unset sentinel that reads as data renders "I have no idea" as a confident "there is nothing here", and the record then agrees, because the record is what was read | **Refuse the sentinel by name, at the boundary**: `live_fleet` rejects `channel <= 0` saying ids allocate from 1 and that 0 returns a confidently empty listing rather than an error — no fallback to `stack.inventory`. General rule: **an unknown must never render as a definite negative.** Same class as `--dry-run` printing `currently None` for an unreachable RPC (now `currently UNKNOWN`, mnem-operator §2) and a 403 rendered as "DID NOT resolve". An advisory surface may degrade to "unknown ⇒ don't block"; a FULFILMENT decision must refuse. §4b |
| 41 | A routine App Engine deploy into a fresh project PERMANENTLY fixes that project's App Engine region — for that service and every future App Engine service in the project, forever, with no way back short of deleting the GCP project | `gcloud app create --region` is irreversible, and it was implemented NOWHERE — only NAMED, as the reason App Engine deploys are non-delegable. The tempting wiring is to reuse the neighbouring Cloud Run `region` knob — which would let a flag meaning "deploy in this region" silently make a permanent, project-wide decision nobody took | **An irreversible act gets its OWN parameter, never a reused one.** `ae_app_region` is opt-in and never implied: absent, a project with no App Engine application is REFUSED with the exact command; present, it means "create the application in this region if it does not exist, then deploy". It is explicitly not the Cloud Run `region` param (`_refuse_cloud_run_only_knobs` rejects that one on this platform). §8 |
| 42 | On App Engine, `GET /healthz` returns Google's own `Error 404 (Not Found)!!1` HTML page while every OTHER unrouted path reaches the app and gets its framework 404 JSON. A liveness probe therefore reports on the platform's frontend, not on the process (hit live 2026-08-12 on a Standard service whose `/` and every other route served fine) | App Engine's frontend RESERVES `/healthz` and answers it before the request reaches the instance. No dispatch rule or handler in the app can win the path back | Serve the liveness answer at a second, unreserved path (`/livez`) and probe THAT on App Engine; keep `/healthz` for Cloud Run and local clients. Diagnose the class in one call: if an arbitrary nonsense path reaches your app and a specific one does not, the platform is answering that path — compare `curl -s -o /dev/null -w '%{content_type}'` on `/healthz` against `/definitely-not-a-route` |
| 43 | The App Engine import preflight fails a deploy on `pytest`/test-only imports, and the tree gets 'fixed' by DELETING its test suite from the source of record (which is exactly what happened to a code book on 2026-08-12) | `gcloud app deploy` honours `.gcloudignore` and never uploads what it matches, but the preflight scanned every `.py` in the build context — including files the deploy would not send | LANDED (archivist #552): `physical.appengine` parses `.gcloudignore` and scans only what will actually be uploaded, failing CLOSED (an unsupported pattern never causes a skip; an unsupported NEGATION disowns the whole file). Give any source-of-record tree a `.gcloudignore` that excludes `tests/`, `docs/`, `*.md` and build artefacts — and never the assets the app SERVES |
| 44 | A feature that reads a secret at boot is silently OFF in production — its config endpoint reports `enabled: false` and the app serves happily (hit live 2026-08-12: the signup bot-gate reported dormant for weeks while its site-key secret existed, had an enabled version, and was named correctly in `app.yaml`) | ONE of the app's several secrets had no `secretAccessor` binding for the run-as SA. The app's declared grants are applied by NOTHING — they are prose in a deploy request — so a set of three secrets can be granted two-thirds of the way and read as fully wired. The degradation is silent by design (an absent optional secret means 'feature off'), which makes an UNREADABLE one indistinguishable from an unconfigured one | After every deploy, assert a binding for EVERY secret the descriptor references, not a fixed set: `for s in $(grep -oE '[A-Za-z0-9_]+_SECRET: "[^"]+"' app.yaml | cut -d'"' -f2); do gcloud secrets get-iam-policy $s --project <project> --format='value(bindings.members)'; done` and eyeball for the run-as SA. Better: make the app distinguish 'secret absent' from 'secret unreadable' and SAY so on its config endpoint (a 403 is an answer, not an absence). A boot-time read also means the grant does not take effect until a NEW instance boots — redeploy, do not wait |
| 45 | Every verification / confirmation link a service emails is dead, while the service itself is perfectly healthy and every probe of it passes (hit live 2026-08-12: `MNEMBYTE_SITE_BASE` pointed at a bare apex that had never been given a DNS record, so signup could not be completed by anyone) | An origin that appears ONLY inside a mail body is on no path any site probe takes. The app is deployed at `www.<domain>`; the config names `<domain>`; nothing in the request path ever resolves the second one | Resolve every origin the app pastes into outbound mail, as its own check: `for o in $(grep -oE 'https://[a-z0-9.-]+' app.yaml | sort -u); do curl -sS -o /dev/null -w "$o %{http_code}\n" $o || echo "$o UNRESOLVABLE"; done`. A deploy pre-flight should refuse a `*_SITE_BASE`/`*_VIEWER_BASE` whose host is not among the hosts being mapped to the service |
| 46 | A module is a hard `SyntaxError` on the interpreter its image runs, and NOTHING is red — the author's editor is happy, the suite passes, the build is green, and the module is simply unimportable in production (hit 2026-08-22: `services/content/content/canvas.py` used a backslash inside an f-string EXPRESSION part, so the site engine `index/site_app.py:42` imports could not load at all on its own `python:3.11-slim` image — from the commit that introduced the file until it was found by hand) | **The author's python is newer than the deploy image's.** PEP 701 legalised that f-string in 3.12; the repo's floor is 3.11 (`ops/setup.sh`: "the services need Python >= 3.11") and index/intake/messenger/postoffice/bootstrap/autoapprover are all `python:3.11-slim`. Nothing pinned or checked the floor. Two traps make it worse than a typo: **one service can declare two runtimes** — `services/index/deploy/app.yaml` says `runtime: python312` while its Dockerfile says 3.11, so "it worked on App Engine" is no evidence about the Cloud Run image — and `ast.parse(src, feature_version=(3,11))` does NOT reject it on a 3.12+ interpreter (measured on 3.12/3.13/3.14; PEP 701 lives in the tokenizer), so the obvious in-process guard reports clean | LANDED (archivist #604). `ops/check-syntax-floor.py` parses every `.py` under `services/`, `ops/` and `tests/` with the FLOOR INTERPRETER ITSELF — in-process when the runner is at or below the floor, else `python3.11` as a subprocess, and exit 2 rather than 0 when neither can answer. Reachable, not merely present: `tests/test_check_syntax_floor.py::test_the_repo_itself_parses_at_the_floor` runs it over this repo, and it found a SECOND live instance the moment it was written (`services/physical/tests/test_service_config.py`, which had silently un-collected a whole shell-injection module for every 3.11 runner). On the deploy path `physical.appengine` runs the same parse against the floor `runtime:` pins and refuses before `gcloud app deploy` is invoked; an unparseable file now FAILS the row-18 preflight instead of being collected and ignored |
| 47 | A code-book app serves sign-in then refuses every content page; health says `reader: true`; four consecutive revisions, four different causes | The image is (vendored packages + requirements + baked ENV); the CHECKOUT has sibling packages on sys.path, vault env in the shell and a key in the agent — so every local check answers a different question, green | §5a: walk the import closure (module- AND function-level) and refuse an unclosed vendored set; pin every unguarded third-party import; then RUN the deployed read path on the assembled tree with the image's ENV (`ops/probe-codebook.py`, in the OAR dashboard repo). Verify by build-source zip + stderr + a signed-in page, never by health |
| 48 | **(derived, not yet hit — found while reviewing the change that creates the hazard)** A vendored app would raise `TypeError: put_object() got an unexpected keyword argument 'strict'` on every session write, while the import-closure check reports the vendored set CLOSED | a closed set is not the same as a CONSISTENT one: the closure walker looks for MISSING modules, and nothing was missing — one vendored file was simply an older version of itself, whose sibling had since grown a keyword-only argument. The call that broke was duck-typed through an injected client, so there was no import edge to walk at all | **Vendor a SNAPSHOT: every vendored file from ONE commit, recorded as that commit.** §5a closes the set; this closes its VERSION. Neither of §5a's other guards covers it either — guard 3 RUNS the deployed READ path, and this `TypeError` is on the WRITE path, so `probe-codebook.py` comes back clean. Record the source commit in `VENDORED.json` and refuse an assemble whose vendored files do not all come from it — a file-by-file refresh is how two halves of one contract drift apart. The failure is loud, which is the only mercy in it |
| 49 | Every Cloud Task delivers fine for days, then EVERY task 404s at once and windows stop anchoring — while the session store reports every write durable and every person was told "staged" | the task's target URL named a REVISION rather than the SERVICE. A revision URL is absolute, reachable, and correct — until that revision is replaced, at which point the host it names no longer exists. The failure is therefore deferred to the NEXT deploy and looks nothing like the deploy that caused it | **A queued task outlives the revision that queued it, so its URL must name the service.** An absolute-URL check catches a placeholder (`local://…`) and cannot catch this: a revision URL and a service URL differ only by a hostname convention. Deploy-time check — read the committer URL the revision is configured with and refuse a host carrying a revision suffix. **Also confirm the host is in the app's own allowlist**: a task pointed at the raw `*.run.app` URL of a service whose allowlist holds only the mapped domain is answered 421 and retried until the queue gives up |
| 50 | Row 43's fix is LANDED, tested, and merged — and the deploy it exists for fails anyway, with row 43's exact error, because the tree being deployed carries its OWN copy of the guard and that copy predates the fix (hit live 2026-08-14: a faithful `kilai checkout` of mnembyte's ch17 `main` scanned 251 files and failed on `pytest`/`harness`/`test-index-book`; the same tree through the archivist's `physical` scanned 206 and passed). Worse, the book's `.gcloudignore` **described the matcher in a comment** — "restoring it needed both this file and `physical.appengine`'s matcher, which reads it and scans only what will actually be uploaded" — so the tree read as fixed to anyone who opened it | App Engine Standard cannot install path deps, so a deployable tree VENDORS its dependencies (`physical/`, `content/`, `index/`, `mnembook/`) — and a vendored package is a POINT-IN-TIME COPY that no CI, no test run, and no merge ever touches again. Fixing the upstream module leaves every vendored copy stale, and the copy is what runs. The comment made it invisible: **a shipped comment describing a guard is evidence of intent, never evidence of presence** — the same defect class as a route that is declared, registered, mutation-tested, and on no live call path, and the same class as rows 31/37/38 (green suite, dead in the image) | Two halves, and the second is the durable one. **(a)** When a fix lands in a package that trees VENDOR, re-vendor it into every tree that carries a copy and verify from THAT copy — `PYTHONPATH=<checkout> python -c "import physical.appengine as m; print(m.preflight_imports('<checkout>').summary())"`, run with the cwd OUTSIDE the repo so the import cannot silently resolve to the fixed source (it will, and it will print OK). Archivist #552 → ch17 re-vendor, 2026-08-14. **(b)** A comment claiming a guard is a claim a TEST must carry: `test_the_ch17_ignore_file_ships_the_app_and_holds_back_the_record` pins the real ch17 `.gcloudignore`'s patterns, verbatim and in order, in the matcher's own suite, so the promise now fails a test run rather than a deploy. **Never let a tree be the only place a guarantee is written down** |
| 51 | A bucket-wide age rule (the drive's 7-day draft delete) also deletes a prefix you meant to keep longer (`held/`, meant for 30 days) | GCS lifecycle rules are OR'd: any rule whose condition matches deletes, and there is no "except this prefix" condition | An object that must outlive a bucket-wide age rule goes in its OWN bucket. A shorter rule for one prefix (`rescan/`, 1 day) is fine beside a longer one. Replace the lifecycle as a whole file that keeps the existing rules (`--lifecycle-file` replaces, never merges). Found in mnemdrive security S7 (`ops/mnemscan-deploy.sh lifecycle`) |
| 52 | A Cloud Run service with ingress `internal` refuses calls from another Cloud Run service in the same project | Another service's calls reach the `run.app` URL from the internet unless the caller sends ALL its egress through the VPC; `private-ranges-only` does not cover `run.app` | For a service-to-service call, ingress `all` + `--no-allow-unauthenticated` + `run.invoker` for the caller's SA only is the default. `internal` is a hardening step that moves the caller to `--vpc-egress all-traffic` (and Cloud NAT for what it reaches publicly). mnemscan (S7) took ingress `all` + IAM |

### A LAZILY-OPENED CLOUD STREAM ANNOUNCES ITS ABSENCE WHEN YOU READ IT, NOT WHEN YOU OPEN IT

`bucket.blob(key).open("rb")` returns IMMEDIATELY. The GET happens on the FIRST READ. So this catches
nothing:

```python
try:
    return bucket.blob(key).open("rb")          # never raises for a missing object
except gexc.NotFound as e:
    raise FileNotFoundError(key) from e         # dead code
```

`google.api_core.exceptions.NotFound` escapes from `stream.read()` instead, several frames away inside
whatever consumes the stream, and a route that correctly maps `FileNotFoundError` to 404 returns **500**.
Measured live on mnembyte 2026-08-18: a well-formed but never-uploaded `upload_id` 500'd, while the same
code passed 828 tests.

**No test over an in-memory store can catch this**, and that is the whole trap: fakes are dicts, so they
raise `KeyError` at OPEN. The absence arrives on a different call, in a different exception type, at a
different time from anything the fakes can express. This is the same class as the `#572` read-fallback bug
(fallback keyed on `FileNotFoundError`/`KeyError` while real GCS raises `NotFound`) — the SECOND time it
has cost a deploy.

**The fix — translate at the boundary, in a wrapper you can actually test:**

```python
class AbsenceTranslatingStream:            # takes the absence type as a PARAMETER
    def read(self, *a):
        try:    return self._inner.read(*a)
        except self._absent as e: raise FileNotFoundError(self._key) from e
```

Put it in the module under test, not in the `pragma: no cover` live-GCS wiring where nothing can reach it,
and pin it with a fake stream that **opens happily and raises only on read** — the shape a dict-backed fake
cannot produce. Wrap `__enter__` too when the consumer uses `with open_stream(key) as s:`.

**The general rule: for any lazy cloud handle, ask WHICH CALL touches the network, and translate there.**
Open, read, iterate, and close are four different chances for the cloud to say "not found".

## 8 · App Engine — the GOVERNANCE deploy path (not just the runbook)

**THREE THINGS APP ENGINE DOES THAT NOTHING WARNS YOU ABOUT** (all three measured live 2026-08-12; ledger
42–44 carry the one-line guards):

1. **The frontend answers `/healthz` itself.** Not "the route is unrouted" — UNROUTABLE. An arbitrary
   nonsense path reaches the app and gets its framework 404; `/healthz` gets Google's `Error 404 (Not
   Found)!!1` HTML. Serve liveness at a second unreserved path and probe that one here. The diagnostic is
   one command: compare the content-type of `/healthz` against `/definitely-not-a-route`.
2. **`gcloud app deploy` uploads the whole build context, and `.gcloudignore` is the only thing that
   narrows it.** A tree that is a source of RECORD (tests, plan, licence beside the code) needs one, or the
   import preflight fails the deploy on a test-only dependency and the tempting "fix" is to delete the
   tests. Never exclude the assets the app SERVES.
3. **Secrets are read at BOOT.** Granting `secretAccessor` after a deploy changes nothing until a NEW
   instance starts — redeploy rather than wait, and remember Standard scales to zero, so the instance
   holding the stale config may live for hours.


Rows 18 + 19 above are **ops runbook**: what bites when a human runs `gcloud app deploy` by hand. This
section is the **governed** path — filing an App-Engine deploy as a request and having the custodian fulfil
it — which did not exist before `docs/app-engine-deploy-support-design.md`.

**The ask.** `deploy_service` / `expose_service` carry `platform ∈ {cloud_run, app_engine}`, default
`cloud_run`. Under `app_engine`, TWO params are **required with no default**:

| param | why no default |
|---|---|
| `service` | App Engine ALWAYS provisions a `default` service, so in any real project it already carries live traffic — `default` IS the tenant index in `example-tenant-project`, propertyBook.AI in `<web-project-id>`. A convenience default would take that traffic. `service="default"` is refused **outright — there is no override.** There WAS one (`allow_default_service: true`), retired by the #459 ruling: this layer could open a wall `physical.appengine.deploy_appengine` refuses UNCONDITIONALLY, so every ask it accepted was unfulfillable. The flag is now refused, not ignored — a knob that authorizes nothing must not read as though it does. |
| `ae_env` (`standard`\|`flex`) | it changes the code-book shape, the bill at rest, AND the janitor class. A caller who did not name one has not made the decision. |

**`ae_app_region` — the FRESH-PROJECT knob, and why an irreversible act gets its OWN parameter.** A GCP
project that has never run `gcloud app create` has **no App Engine application at all**, and every deploy
into it fails. The fix is one call — and its `--region` is **permanent**: it fixes the region for that
service and for every future App Engine service in that project, and the only way to change it is to delete
the GCP project. Until now it was implemented **nowhere** — it was merely NAMED, as the reason App Engine
deploys are non-delegable at all.

- **Passing `ae_app_region` means**: create the application in this region if it does not exist, then
  deploy. An explicit, named, irreversible decision, taken by the human who is already approving this
  request.
- **Omitting it means**: a fresh project is REFUSED, with the exact `gcloud app create` command quoted —
  never a silent region fix as a side effect of a deploy.
- **It is deliberately NOT the Cloud Run `region` param** (which `_refuse_cloud_run_only_knobs` rejects on
  this platform). Inheriting a permanent choice from a flag that means something else on the other platform
  is exactly how a routine deploy comes to make a decision nobody took. **The rule generalises: an
  irreversible act gets its own parameter, never a reused one** — reuse is what turns "I set the deploy
  region" into "I fixed the project's region forever." Use `describe_service_target` to learn which case a
  target is in BEFORE approving.

**The gate — App-Engine deploys are NON-DELEGABLE, and this is a NEW wall.** `deploy_service` is *not*
human-gated for Cloud Run: `physical/policy.py` deliberately keeps `run_service`/`commission`
"delegable-but-leashed" because a Cloud Run service is recoverable and its cost is leash-bounded. Neither
premise survives App Engine — `gcloud app create --region` is **irreversible** (one app, one region,
forever, undeletable) and Flex holds ≥1 VM continuously. So the wall is **params-level**
(`policy.NON_DELEGABLE_PARAMS`), not kind-level: walling the *kind* would wall the Cloud Run path too. A
walled request matches **no** standing rule — allow *or* reject — and `build_policy` refuses to author a rule
scoped to it, so an operator never files a rule that can never fire.

**The two arms.** `physical/appengine.py` — `deploy_appengine(ae_env=…)`, plus `_standard` / `_flex`
wrappers. What differs, and why each difference is load-bearing:

| | Standard | Flex |
|---|---|---|
| row-18 import preflight | **runs** | **skipped** (ledger 28) |
| build input | `app.yaml` + vendored sources + `requirements.txt`, **no** Dockerfile | `app.yaml` (`env: flex`) **+ a root Dockerfile** |
| verify budget | 5 rounds, ~15 s of backoff | 20 rounds, ~8.5 min of backoff — a VM boot is minutes (ledger 26) |
| `runtime_class` | `cloudrun` (scales to zero) | **`vm`** (holds an instance) |

Both arms keep the **row-18 promotion discipline** (`--no-promote` → hit the version's own `-dot-` URL →
`set-traffic`) and the **row-19 SA reporting**. Neither is Standard-specific: one is about not promoting code
that cannot boot, the other about which identity the service actually runs as.

**Row 19 is REPORTED, never performed.** Row 19's own note records that these bindings are operator IAM and
that an agent-inferred grant is refused by the auto-mode classifier. So the arm states which SA the service
will run as and emits the exact `gcloud secrets add-iam-policy-binding …` per secret — and a test asserts it
never calls one. Do not "helpfully" automate this.

**`dispatch.yaml` is READ-MERGE-WRITE, never regenerated.** It is shared mutable state for the whole App
Engine app: `mnem-cloud/services/web/dispatch.yaml` exists so mnem.com reaches `mnem-web` while every other
host falls through to `default` (propertyBook.AI). `appengine.merge_dispatch_rule` is a **textual**
add-or-update that preserves every byte it did not come to change — a parse-and-regenerate drops comments,
**reorders rules (first match wins)**, and discards unknown keys, taking another tenant's routing with it.

**Domain mapping.** App Engine gets its own `domain_mapping.MAPPING_KINDS` member,
`appengine_domain_mapping` — a DNS-only CNAME to `ghs.googlehosted.com` + domain verification, plus a
`dispatch.yaml` rule whenever the service is not `default`. Do NOT force it into `proxied_cname`:
`mnem-domains` records that a proxied CNAME **404s against a host-routed backend**, which App Engine is.

**Teardown is a different act.** `physical/service_teardown.py` (`teardown_plan` is pure;
`make_platform_teardown` dispatches on `cloudrun.platform_of`, so pre-`platform` records tear down as Cloud
Run — which is what they were). See ledger 27 for the three App Engine facts that break a naive
`gcloud run services delete` port, **and for the teardown-BEFORE-file ordering** — the record is retired only
once the teardown has actually landed. Purity is what makes that ordering safe to rely on: the whole plan —
project cross-check, name normalization + validation, platform dispatch, the `default` refusal — is computed
and validated before the first command issues, so a record that is not safe to tear down raises with nothing
attempted and nothing filed.

**A teardown must NAME its project, and the RECORD is the authority.** `resolve_project` takes the project
off the record; a caller that names a *different* one is REFUSED, not overridden — one of the two is wrong
about which tenant this is, and a delete is not the place to find out which. A teardown where **neither**
side names a project is refused as well: `gcloud` with no `--project` falls back to the ambient
`gcloud config` project, so the delete would land wherever that machine-local setting points. Not
theoretical — two tenants legitimately run same-named services (`custodian-session`, `mnem-web`), and before
the record carried `project` the caller's closure was the only thing standing between a decommission and the
wrong tenant's live service (ledger 30).

**`dry_run=True` makes the whole decommission inert**, not just the cloud half. It returns the plan without
issuing it — worth using where one of the acts is irreversible — and `make_platform_teardown` PUBLISHES it on
the callable as `teardown.dry_run`, which `physical.commission.decommission` and
`bootstrap.app_decommission.decommission_app` both read: **no record is filed and nothing is anchored**, and
a dry `decommission_app` stops before retiring the book registrations and the application record too. Until
the #437 review the flag lived only inside the closure — so the one place it was settable could not stop the
book from being written, and a "preview" permanently retired the record while touching no cloud at all. The
converse is refused rather than run: a WET teardown handed to `decommission(dry_run=True)` raises, because
"dry" that issues real deletes is the more dangerous surprise of the two.

**The record.** One `cloudrun_service` type covers both platforms (`platform`, `runtime_class`, `ae_env`,
`ae_service`, `ae_version`, and — `$version` 1.3.0 — `project`, so a teardown has something authoritative to
check the caller against), a documented misnomer kept on purpose: four consumers already read
`list_cloudrun_services()` — the app-decommission sweep, the fleet panel, the attribution ledger, the
footprint reconcile — and a sibling type in its own folder is invisible to all four.

## Boundaries (what NOT to do here)

- Do not re-implement the deploy/redeploy CODE — extend `services/physical` (`deployer`/`rebuilder`/
  `commission`/`cloudrun`) and reference it; this skill documents the patterns, the code enforces them.
- Do not provision a content plane or a chain from scratch here — that is `ops/provision-content-plane.sh`
  + `mnem-archivist-operator` (content) and `metarium-chain-deployment` (chain nodes). Run this skill's
  checklists ALONGSIDE them.
- Do not hard-code real project/deployment/app names, SA emails, hosts, content hashes, or IPs into this
  skill — placeholders only (the `ops/check-skill-names.sh` hygiene gate enforces this).
- Do not grant broader IAM than an app needs to dodge a footgun (e.g. bucket-wide list) without operator
  approval — the scoped guard (§3) is the correct fix, not the broad one.
