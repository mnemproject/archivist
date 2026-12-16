# Design: App Engine deploy support in the mnem governance deploy path

**Status:** DESIGN — approved for implementation on another machine. Plan-of-record; executable by a fresh
session with no originating conversation. Implement via the mnem build loop (PR → review → merge).

## Problem

The governance deploy path is **Cloud-Run-only** and cannot deploy an app to **App Engine**. This surfaced
onboarding **mnembyte** (mnem project `mnembyte-net` — a mnem-side project name, NOT a GCP project id; see
"GCP project identity" below): the app is consistently described as "the App Engine app", and the mnem
tenant index itself runs on App Engine `default` — but there is no way to file/fulfil an App-Engine deploy
through governance.

### GCP project identity (this design is project-id-agnostic; ids are resolved at call time)

`mnembyte-net` names a *mnem* project/tenant, not a GCP project. The design does not hardcode a GCP project
id — the fulfilment arm resolves it the same way the existing Cloud Run path does, from `ops/tenant-config.py`
(mnem-cloud) at call time, keyed by the tenant. For concreteness, two GCP project ids already run App Engine
apps and are useful reference points (both probed live):
- **`example-tenant-project`** — the mnembyte tenant's own GCP project. Its App Engine `default` service is
  **already live and in use**: it IS the tenant index (`GET https://example-tenant-project.as.r.appspot.com/health`
  → `{"ok":true}`, no `-dot-` prefix ⇒ the `default` service). Any App-Engine deploy fulfilled against this
  project **must not** target `default`.
- **`<web-project-id>`** — the mnem.com web project. Its App Engine `default` service is **propertyBook.AI**
  (`services/web/dispatch.yaml` header, mnem-cloud), with `mnem-web` routed in by `dispatch.yaml` rules, not
  `default`.

Whichever GCP project ends up hosting mnembyte's own App-Engine-platform service, `default` is taken there
too by construction (App Engine always provisions one) — so the rule in "Request contract" below (no
App-Engine deploy may target `service=default` without an explicit override) applies regardless of which
project id is resolved at call time.

## Current state (verified at file:line)

- **Request kinds** — `services/physical/physical/requests.py`:
  - `deploy_service` (graduated `run_service`): `target` = service name; `params` = `{service_kind ∈
    content.service.SERVICE_KINDS, image?, state_book?, ingress?}`. `SERVICE_KINDS` is a CLOSED infra vocab
    (`services/content/content/service.py:25` — validator/light/bootnode/archive/rpc/gateway/coordinator/
    index/media/intelligence/backup/build/worker/storage/other) — **no generic "app", no "platform" notion.**
  - `expose_service` (graduated `publish_application`): `deploy_service` + `{subdomain}`.
  - Neither carries a deploy-**platform** choice.
- **Fulfilment** — `services/physical/physical/commission.py::commission_cloudrun` builds a
  `cloudrun_service` record (`services/physical/physical/cloudrun.py`), and
  `services/physical/physical/{rebuilder,deployer}.py` run **`gcloud run deploy --source`**, building a
  **Dockerfile at the code book's checkout root**. Cloud Run only.
- **App Engine deploy KNOWLEDGE already exists, but only as ops runbook — not in the governance path:**
  - `mnem-gcp-deploy` §7 **row 18** (App Engine Standard: no Dockerfile — an `app.yaml` + sibling packages
    vendored side-by-side + a hand-maintained `requirements.txt` that DRIFTS; guard = a static AST import
    scan vs requirements; `gcloud app deploy --no-promote` → hit the version URL → `set-traffic` to promote).
  - `mnem-gcp-deploy` §7 **row 19** (App Engine runs as the default `<project>@appspot` SA unless `app.yaml`
    sets `service_account:`; grant that SA `roles/secretmanager.secretAccessor` on each secret).
  - `ops/deploy-web.sh` / `ops/deploy-control-plane.sh` (in mnem-cloud) already deploy the control plane to
    App Engine — the reference pattern to lift.
- **mnembyte's code book** (`services/mnembyte/`) is **Dockerfile + FastAPI/uvicorn, NO `app.yaml`** — i.e.
  Cloud-Run / App-Engine-**Flex** shaped, NOT App-Engine-**Standard**.

## The Standard-vs-Flex fork (decide first, WITH the operator)

This is a real architecture choice and gates the code-book shape:

| target | code book must contain | fulfilment | fit for mnembyte |
|---|---|---|---|
| **Cloud Run** (today) | Dockerfile at root | `gcloud run deploy --source` (exists) | ✅ fits as-is |
| **App Engine Flex** | Dockerfile at root (+ a minimal `app.yaml env: flex`) | `gcloud app deploy` (new arm) | ✅ minimal change |
| **App Engine Standard** | `app.yaml` + vendored deps + `requirements.txt`, **no Dockerfile** | `gcloud app deploy` (new arm) + the row-18 preflight | ⚠ needs a code-book reshape |

Recommendation to confirm with the operator: if "App Engine" is a hard requirement, **Flex** is the
low-friction path (reuses the Dockerfile); **Standard** only if the operator wants the App-Engine-Standard
runtime + is willing to reshape the code book (drop the Dockerfile, add `app.yaml` + vendored requirements).

## Design

Keep the Cloud Run path behavior-preserving; add App Engine as a parallel, opt-in target.

1. **Request contract** — add an optional **`platform`** (or `runtime_target`) to `deploy_service` +
   `expose_service` params, `∈ {"cloud_run", "app_engine"}`, **default `cloud_run`** (back-compat). Validate
   it in `requests.py` (a CLOSED enum, like the codebook-source knobs). For `app_engine`, allow an optional
   `ae_env ∈ {"standard","flex"}` (default `flex`) + **`service`** (App Engine service name). **`service` has
   NO default and is REQUIRED for `platform=app_engine`** — validation must reject a missing `service`, and
   must additionally reject `service == "default"` unless the request carries an explicit
   `allow_default_service: true` override (mirroring the existing deploy_service pattern of a closed,
   explicitly-opted-into param rather than a convenient default — see how `ingress`/`state_book` are
   opt-in-only, never silently assumed).

   > **SUPERSEDED — the override was removed, not implemented as designed (operator ruling, #459).** The
   > opt-in above is a wall the REQUEST layer can open and the FULFILMENT layer cannot:
   > `physical.appengine.deploy_appengine` refuses the `default` service unconditionally and no flag reaches
   > it, so every ask the override let through was unfulfillable. Building #458's toolbox bridge surfaced the
   > contradiction; the ruling was to delete the hatch rather than plumb one down to `deploy_appengine`,
   > because no legitimate case exists — `default` carries live tenant traffic in every real project by
   > platform design, not by policy choice, and an escape hatch there reopens exactly the risk #432/#437
   > built walls to prevent. `service == "default"` is now refused outright, and `allow_default_service:
   > true` is itself refused rather than ignored, so a caller who sets it learns it authorizes nothing. The
   > original paragraph is kept above because the reasoning it gives for the closed-vocabulary pattern is
   > still right; only the escape hatch is retired.

   Rationale (verified live, see "GCP project identity" above): in
   `example-tenant-project` the App Engine `default` service already carries the tenant index's live traffic; in
   `<web-project-id>` it carries propertyBook.AI. A `service` default of `"default"` would let a routine
   App-Engine deploy silently overwrite whichever live service already occupies `default` in the target GCP
   project. `service_kind` stays for the record's role; `platform` is orthogonal (WHERE, not WHAT).
2. **Record** — extend `cloudrun_service` (or add an `appengine_service` sibling in
   `services/physical/physical/`) so the deploy record captures platform + AE service/version. Reuse the
   commission "deploy + record atomic" shape.
3. **Fulfilment arm** — a `deployer` path that runs **`gcloud app deploy`** for the App Engine target:
   - Materialize the code book at the checkout root exactly like the Cloud Run path — **checkout the kilai
     BRANCH `main`** (so `/worktrees/main/*` lands at the checkout root; the operator import via kilai puts
     files under `/worktrees/main/`, NOT the book root — this is a live gotcha, see the mnembyte-net clone).
   - Standard: run the **row-18 AST-import-vs-`requirements.txt` preflight**, then `gcloud app deploy
     --no-promote` → poll the version URL (`/`, `/healthz`, `/openapi.json`, with cold-start retry) →
     `gcloud app services set-traffic <svc> --splits=<ver>=1` to promote. Flex: `gcloud app deploy` of the
     Dockerfile-based service.
   - Grant/verify the run-as SA (**row 19**): the service's `app.yaml` `service_account:` (and `actAs` for
     the deployer) OR the default `@appspot` SA + `roles/secretmanager.secretAccessor` on each secret.
4. **Skill fold** — every new App-Engine footgun hit during implementation → `mnem-gcp-deploy` §7, through
   the same build loop.
5. **Gates — App-Engine-platform deploys become NON-DELEGABLE; the Cloud Run path is genuinely unchanged.**
   `deploy_service`/`run_service` are **not** human-gated today in the sense the earlier draft of this design
   claimed — verified against current source: they are **absent from `NON_DELEGABLE_KINDS`**
   (`services/physical/physical/policy.py:50-51`), and `policy.py:45-49` explicitly documents that
   `run_service`/`commission` "stay delegable-but-leashed" (cost is bounded by the leash's
   `max_cumulative_amount`, not walled off). The only thing keeping either kind off the autoapprover today is
   their omission from `SUPPORTED_KINDS` in `services/autoapprover/autoapprover/execute.py:57-58` — and
   `policy.py:43` itself warns that this wall "must not rest on that single omission — a future executor is
   one line away."

   That recoverability argument does not carry to App Engine: `gcloud app create --region` is
   **irreversible** — a GCP project can create its App Engine app exactly once, in one region, forever, and
   the app itself cannot be deleted or moved — and App-Engine-Flex holds **≥1 VM continuously** (an ongoing
   cost the per-request leash does not bound the way a Cloud Run scale-to-zero service does). So this design
   adds a genuinely new gate, not a status-quo one: **`platform=app_engine` on `deploy_service`/
   `expose_service` must be added to `NON_DELEGABLE_KINDS`-equivalent treatment** — since `NON_DELEGABLE_KINDS`
   today gates by `kind` alone (not by params), PR 1 must either (a) extend `policy.py`'s non-delegable check
   to also inspect `params.platform` for these two kinds (a params-level wall alongside the existing
   kind-level `NON_DELEGABLE_KINDS` tuple, checked at both `policy.py:143` and `:210`), or (b) mint a distinct
   `kind` (e.g. `deploy_service_appengine`) that IS listed in `NON_DELEGABLE_KINDS` outright. Recommend (a) —
   it keeps one request kind and matches how `service_kind`/other params are already validated per-kind in
   `requests.py`. Either way: an App-Engine-platform deploy is **always-prompt, no standing `decision_policy`
   rule can auto-fulfil it** — a new gate this design must build, not an unchanged one. The Cloud Run path
   (platform unset or `"cloud_run"`) is genuinely byte-identical and its current delegable-but-leashed status
   is unaffected.

## `expose_service` on App Engine: domain mappings + `dispatch.yaml` (read-merge-write, never overwrite)

The earlier draft added `platform` to `expose_service`'s params but never addressed how the subdomain step
itself changes for App Engine — this section fixes that gap.

Today (`services/custodian-toolbox/custodian_toolbox/tools/deploy.py:185-200`) `expose_service` creates a
**proxied Cloudflare CNAME straight to the bare service host**. That is Cloud-Run-shaped and already
known-broken for host-routed backends: `skills/mnem-domains/SKILL.md:95` records that a plain proxied CNAME
404s against Cloud Run because Cloud Run routes by Host header. App Engine needs a **different** mechanism
entirely:

1. **`gcloud app domain-mappings create`** (DNS-only CNAME to `ghs.googlehosted.com`, plus domain
   verification) — this is the App-Engine analogue of the Cloud Run domain mapping, and per
   `services/physical/physical/domain_mapping.py:37` (`MAPPING_KINDS = ("proxied_cname", "domain_mapping",
   "a_record")`) the closed-enum shape for a mapping already exists; App Engine needs its own
   `MAPPING_KINDS` member (or a `platform` tag alongside `domain_mapping`) rather than being forced into
   `proxied_cname`.
2. **A `dispatch.yaml` rule**, required whenever the target service is not `default` — and this is **shared
   mutable state across the whole App Engine app, not per-tenant**. Verified: `mnem-cloud/services/web/
   dispatch.yaml` exists specifically so that mnem.com/www.mnem.com route to the `mnem-web` service while
   **every other host falls through to `default` (propertyBook.AI)** — a naive redeploy of `dispatch.yaml`
   that doesn't preserve propertyBook's rules would break propertyBook's routing, and the reverse is equally
   true for any other tenant sharing an App Engine app. **`expose_service`'s App-Engine fulfilment arm must
   read the current `dispatch.yaml` off the target GCP project, merge in only the new host→service rule (add
   or update its own `url:`/`service:` pair, leave every other entry untouched), and deploy the merged file
   — never regenerate or overwrite `dispatch.yaml` from scratch.** This is a read-merge-write, matching the
   general shape used elsewhere in this codebase for shared config (never a blind overwrite of state another
   tenant depends on).
3. **Prerequisite: the `default` service must already exist** before any named service can be deployed to a
   given App Engine app at all (a GCP platform constraint, not a mnem one). mnem-cloud already solved this
   once — `ops/appengine-default/app.yaml` is a checked-in minimal health-stub `default` service (verified:
   `service: default`, `runtime: python312`, an F1 health handler, deployed via `gcloud app deploy
   ops/appengine-default/app.yaml --project mnem-administration --quiet`). The App-Engine fulfilment arm
   should **reuse this pattern** (probe whether `default` exists in the target GCP project; if not, deploy
   the existing stub rather than inventing a new one) instead of building a second default-service artifact.

## PR breakdown

- **PR 1 — request contract + gate**: `platform` (+ `ae_env`, `service`) params on
  `deploy_service`/`expose_service`, closed-enum validated in `requests.py`; `service` required
  (no default, `"default"` refused without an explicit override) for `platform=app_engine`; back-compat
  (unset ⇒ cloud_run). Wires the new always-prompt gate for `platform=app_engine` (extend `policy.py`'s
  non-delegable check to inspect `params.platform`, per the "Gates" section above). Tests, including a test
  that a standing `decision_policy` allow-rule does NOT match an `app_engine` request.
- **PR 2 — the deploy record**: platform-aware record (extend `cloudrun_service` or add `appengine_service`).
  Tests.
- **PR 3 — the App Engine fulfilment arm**: `gcloud app deploy` (Flex first: Dockerfile-based), the branch-
  checkout-to-root materialization, the run-as-SA grant, the `dispatch.yaml` read-merge-write + `default`-
  service-exists probe (see "expose_service on App Engine" above), a new `domain_mapping.py` `MAPPING_KINDS`
  member for App Engine domain mappings. Tests against a fake gcloud.
- **PR 4 — Standard support**: the row-18 AST preflight + `--no-promote`→verify→`set-traffic` promotion; the
  code-book reshape convention (`app.yaml` + vendored deps). Tests.
- **PR 5 — skill fold**: fold the App-Engine deploy path into `mnem-gcp-deploy` + the app-creator's "deploying
  the service side" section.

## Coordination

Work touches `services/physical/{requests,commission,cloudrun,rebuilder,deployer}.py` and `policy.py`
(mnem-archivist), and references `ops/deploy-web.sh` + `ops/appengine-default/app.yaml` + `services/web/
dispatch.yaml` (mnem-cloud) as the App-Engine reference. A PARALLEL session owns the custodian-toolbox /
provisioner / book_registrations — do NOT touch those in this PR series.

**Explicit scope decision:** this design covers the **physical-layer governance path only**
(`services/physical/`). `services/custodian-toolbox/custodian_toolbox/tools/deploy.py` has its own,
independent Cloud-Run-only `deploy_service`/`expose_service`/`stop_service`/`resume_service` (the
deterministic console+toolbox fulfilment path) and is explicitly OUT OF SCOPE for this PR series. Until a
follow-on PR wires `platform` support into that path too, a `platform: app_engine` request that reaches the
custodian-toolbox path **must be rejected with a clear, explicit error** (e.g. `"platform=app_engine is not
yet supported on the custodian-toolbox deploy path; file via the physical-layer request path"`) rather than
silently defaulting to a Cloud Run deploy or silently no-op'ing. PR 1 or PR 3 (whichever touches the
custodian-toolbox call site, if any) must add that explicit rejection so the gap is stated in code, not left
silent. A follow-on PR (outside this series) is expected to extend custodian-toolbox to parity.

No live chain writes/deploys needed to build + test (fake gcloud + unit tests); an actual App-Engine deploy
of `mnembyte-net` is the human/infra gate AFTER this lands.

## Known quirks / coordination notes (informational, accepted as-is)

- **Request identity vs. back-compat.** `requests.py:606-610`: `params` joins the request uuid's
  determinism seed, so back-compat holds at *fulfilment* (unset `platform` behaves exactly like today) but
  NOT at *identity* — a caller that starts explicitly sending `platform: "cloud_run"` gets a different uuid
  than the same ask with `platform` omitted, so an explicit re-file **coexists** with an old unset-platform
  leaf rather than superseding it. Accepted as a known quirk for this design: callers that want a re-file to
  supersede an old pending `deploy_service` ask should omit `platform` when they mean `cloud_run`, or
  explicitly close the old leaf first.
- **mnem-cloud #211 coordination.** The operator-console-consolidation plan's **A3** (min/max parallel
  instances, custodian-settable, book-recorded) is Cloud-Run-shaped (`gcloud run services update
  --min-instances/--max-instances`); it will need an App Engine equivalent (`app.yaml`
  `automatic_scaling`/`manual_scaling`) or must explicitly refuse to apply to an `app_engine`-platform
  target. Not built here — flagged for whichever PR lands A3 against an App-Engine-capable fleet.

## Concrete driver: mnembyte-net

`mnembyte-net` (project_uuid `33075465-…`, code book `5b12f7ba-…` ch17 — the mnembyte source is already
pushed there) is the app waiting on this. Its `deploy_service` request (`03ae7090-…`, `service_kind:worker`,
Cloud Run) is currently **on hold** pending this design + the platform decision. Once App-Engine support
lands (or Cloud Run is chosen), re-file/approve the deploy with the right `platform`.
