---
name: mnem-appengine-deploy
expose: custodian
description: >-
  The custodian's playbook for DEPLOYING a mnem app to Google App Engine by DRIVING THE TOOLBOX — the
  deterministic fulfilment path an approved `deploy_service`/`expose_service` request with
  `platform="app_engine"` runs through. Use this WHENEVER a custodian must fulfil an App-Engine deploy/expose
  ask: an operator files the request, it surfaces for the ALWAYS-human approval App Engine requires, the
  toolbox forks the app's codebook and runs the App-Engine deploy (deploy `--no-promote` → verify the
  version's own URL → set-traffic), exposing it maps a subdomain via a DNS-only CNAME to `ghs.googlehosted.com`
  + a `dispatch.yaml` rule, and any error is sent back to the operator to fix + retry. This skill is about
  USING the toolbox (`custodian_toolbox`) — it drives `fork_codebook` + `deploy_service`/`expose_service`
  (platform=`app_engine`) + stop/resume; it does NOT own the mechanics (`services/physical/physical/appengine.py`
  + `mnem-gcp-deploy` §8, its delegation target) and does NOT approve (that is `mnem-request-loop`). Its Cloud
  Run twin is `mnem-cloudrun-deploy`.
---

# mnem-appengine-deploy

The **custodian playbook** for turning an approved App-Engine deploy/expose request into a running,
domain-mapped service, by driving the **toolbox** (`custodian_toolbox`). Same division of labour as the Cloud
Run twin — intelligence here, the *act* the toolbox's, the *mechanics* `mnem-gcp-deploy`'s — but App Engine is
a **genuinely different mechanism**, not Cloud Run with a different verb, and the differences are the reason
this is its own skill.

**What this skill IS:** the App-Engine fulfilment flow, its toolbox params, the ALWAYS-human gate, the app.yaml
requirements (Standard vs Flex), the expose mechanism (domain mapping + `dispatch.yaml`), and the operator
error → correspondence → retry loop.

**What this skill is NOT:** it does not own the deploy CODE — `services/physical/physical/appengine.py`
(the `deploy_appengine_standard`/`_flex` arms, the row-18 preflight, `expose_appengine`),
`service_teardown.py` (the platform-aware teardown). It does not hold the GCP mechanics — **`mnem-gcp-deploy`**
(especially **§8, the governance deploy path**), which this skill DELEGATES to. Approval is
**`mnem-request-loop`**; operator messaging is **`mnem-correspondence`**; codebook fork/push is
**`mnem-kilai`**; domain records are **`mnem-domains`**.

## Why App Engine is its own skill (four load-bearing differences)

1. **Deploys are NON-DELEGABLE — ALWAYS a human.** The wall is params-level (`physical/policy.py`
   `NON_DELEGABLE_PARAMS`), not kind-level, so it walls only `platform="app_engine"` and leaves the Cloud Run
   path delegable. A walled request matches NO standing `decision_policy` rule (allow or reject), and
   `build_policy` refuses to author a rule scoped to it — so a custodian never auto-signs an App-Engine deploy.
   Why: `gcloud app create --region` is **irreversible** (one app, one region, forever, undeletable) and Flex
   holds ≥1 VM continuously. Neither premise that makes Cloud Run leashable survives.
2. **`service` is required with no default, and `default` is REFUSED outright.** App Engine always provisions a
   `default` service that in any real project already carries live traffic, so a convenience default would
   take it. `service="default"` is refused with **no override** (the `allow_default_service` flag was retired
   by the #459 ruling — a knob that authorizes nothing must not read as though it does).
3. **`ae_env` (`standard`|`flex`) is required with no default** — it changes the code-book shape, the bill at
   rest, and the janitor class. A caller who did not name one has not made the decision.
   **And `ae_app_region` is required only for a project with NO App Engine application yet — opt-in, never
   implied.** A project that has never run `gcloud app create` has no application at all and every deploy
   into it fails; creating one fixes that project's App Engine region **permanently**, for this service and
   every future App Engine service in it, undoable only by deleting the GCP project. So it is its own
   named param: pass it to mean "create the application in this region, then deploy"; omit it and a fresh
   project is REFUSED with the exact command rather than having its region fixed as a side effect.
   It is **not** the Cloud Run `region` knob (refused on this platform) — **an irreversible act gets its own
   parameter, never a reused one**, because inheriting one flag's value for another flag's meaning is how a
   routine deploy makes a permanent decision nobody took. `describe_service_target` tells you which case a
   target is in BEFORE you approve.
4. **Never promote blind.** The arm deploys `--no-promote` → hits the new version's OWN `-dot-` URL → only
   then `set-traffic`. A version that fails verification is left parked at 0% and the live service is
   untouched. This is not optional politeness — it is what made the row-18 boot crashes survivable. **The
   same sequence applies by hand**, and skipping it is not free: a promoted broken index build took a
   tenant's whole read path down for ~2 minutes.
   ```bash
   gcloud app deploy <staged>/app.yaml --project=<project> --no-promote --quiet
   curl -sSf "https://<version>-dot-<svc>-dot-<project>.<region>.r.appspot.com/<known route>"  # retry: cold start
   gcloud app services set-traffic <svc> --splits=<version>=1 --project=<project> --quiet
   ```

## The flow (one approved request → a running, mapped service)

```
operator files `deploy_service` (platform=app_engine, ae_env, service) into the request book
   └▶ mnem-request-loop surfaces it → HUMAN approves (ALWAYS — no rule can pre-authorize this)
       └▶ TOOLBOX (this skill drives it):
            1  fork_codebook       clone the app's codebook via kilai + CHECK IT OUT → `dep_dir` = the source dir
            2  deploy_service      deploy_appengine_<ae_env>: [preflight, standard] → deploy --no-promote
                                   → verify the version's -dot- URL → set-traffic
            3  (record + warnings) audit dict carries the version id AND row-19 SA-grant commands the
                                   operator must run — surfaced, never performed
       └▶ on ERROR → send the failure to the operator (mnem-correspondence) → they fix + kilai-push → retry
   └▶ expose_service (platform=app_engine): domain-mapping + DNS-only CNAME to ghs + dispatch.yaml rule
```

## The toolbox tools this skill drives

Dispatched through `custodian_toolbox` (`registry.dispatch(kind, ctx, params)`).

| tool (`kind`) | what it does | key params |
|---|---|---|
| `fork_codebook` | kilai-clones the app's codebook into a worktree AND **checks the `main` branch out to `<as_name>/src`**; `dep_dir` is that checkout, not the worktree dir (the worktree also holds kilai's state + the replicated store, which must never enter a build context). A clone alone writes no source — #501 | `origin_book`, `origin_channel`, `as_name` |
| `deploy_service` | routes `platform=app_engine` to `deploy_appengine_standard`/`_flex`; audit `{service,url,version,revision,ae_env,runtime_class,warnings}` | `platform="app_engine"`, `ae_env`, `service`, `project`, `dep_dir`, `ae_app_region` (fresh projects only — PERMANENT) |
| `expose_service` | routes `platform=app_engine` to `expose_appengine`: probe `default` → domain-mapping create → DNS-only CNAME to `ghs.googlehosted.com` → merge the host→service rule into `dispatch.yaml` and deploy it | `platform="app_engine"`, `apex`, `subdomain`, `service`, `project`, `dep_dir`, `dispatch_path` |
| `stop_service` / `resume_service` | parks/unparks by `gcloud app versions stop`/`start` on the record's version (NOT a traffic split — that verb does not exist on App Engine) | `provider_ref` |

`deploy_service` refuses `service="default"`, a missing `ae_env`, a missing `project`, a missing build
context (`dep_dir`), and a project with no App Engine application when no `ae_app_region` was named. `expose_service` for a NAMED service needs the forked worktree (`dep_dir`) to read + merge
its `dispatch.yaml`; `default` is the fall-through and needs neither.

## What the operator's app must provide (Standard vs Flex)

App Engine builds from a descriptor, and the two environments take different inputs:

| | **Standard** (`ae_env=standard`) | **Flex** (`ae_env=flex`) |
|---|---|---|
| descriptor | **`app.yaml`** declaring the runtime + `service: <name>` | **`app.yaml`** declaring **`env: flex`** + `service: <name>` |
| build input | vendored sibling sources + a hand-maintained `requirements.txt`, **NO Dockerfile** | **a root `Dockerfile`** (Flex builds a container) |
| import preflight | **runs** (a static AST scan — Standard cannot install path deps, so `requirements.txt` drifts and the service 502s at boot) | **skipped** (the image installs its own closure) |
| cost / janitor | scales to zero (`runtime_class=cloudrun`) | holds ≥1 VM continuously (`runtime_class=vm`) |

**Two Standard staging facts that turn a green build into a boot crash** (both cost a broken tenant-index
deploy; ledger 35). They are properties of the STAGED TREE, so they bite whoever assembles it — the operator
for their own codebook, the custodian for a hand-staged service:

- **Vendored packages sit FLAT at the APP ROOT, never under `pkgs/`.** App Engine puts the app root on
  `sys.path` and nothing else, so `pkgs/index/` is unimportable: `ModuleNotFoundError: No module named
  'index'`. The `pkgs/` layout is the **Cloud Run image** shape (`COPY pkgs/` + `pip install
  /app/pkgs/*`) and does not transfer — a Dockerfile installs what it is told, App Engine imports what it
  can see.
- **The dependency file must be staged AS `requirements.txt`.** The buildpack reads exactly that name; a
  repo-side `requirements-appengine.txt` copied under its own name installs **nothing**, and the first
  symptom is `exec: gunicorn: not found` — which reads like a missing entrypoint and is really an empty
  install.

**Carry the LIVE env forward on every redeploy** (ledger 36). A committed `app.yaml` correctly holds no
tenant values, so the runtime env lives only on the SERVING version — a staged redeploy that doesn't
re-read it ships an empty `env_variables`, boots healthy, and serves wrong, with no deploy error anywhere:

```bash
gcloud app versions describe <serving-version> --service=<svc> --project=<project> \
  --format="json(envVariables)"      # → merge into the staged app.yaml BEFORE deploying
```

**A Cloud-Run-shaped app (a Dockerfile and no `app.yaml`) is NOT App-Engine-ready.** For the lowest-friction
move, an app that already has a Dockerfile becomes **Flex** by adding an `app.yaml` with `env: flex` and
`service: <name>` alongside it. For **Standard**, the operator removes the Dockerfile and ships an `app.yaml`
+ vendored deps + `requirements.txt`. Either way the fix is in the operator's codebook, pushed — not the
custodian's to make.

## Expose: a DIFFERENT mechanism from Cloud Run

Cloud Run maps a subdomain via a proxied CNAME to a `run.app` host. App Engine cannot use that — it routes by
Host header, and a proxied CNAME **404s** (recorded in `mnem-domains`). `expose_service`/`app_engine` instead:

1. **Probes that a `default` service exists** — App Engine cannot reach a NAMED service without one. If absent
   it REFUSES with the checked-in health-stub remedy (`gcloud app deploy ops/appengine-default/app.yaml
   --project <project>` — the tool prints this verbatim; the stub lives in the **mnem-cloud** deploy tree
   the governance deploy path runs from, not this repo), rather than standing up `default` (which carries
   other tenants' traffic) as a side effect.
2. **Creates the domain mapping** (`gcloud app domain-mappings create`). This REQUIRES the apex be
   **domain-verified** in the project first (an operator/console act `create` cannot do itself); an unverified
   apex fails with a clear remedy.
3. **Creates a DNS-only (never proxied) CNAME** `<host> → ghs.googlehosted.com`.
4. **Merges the `<host>/* → <service>` rule into `dispatch.yaml`** and deploys it — a **textual read-merge-write**
   (`appengine.merge_dispatch_rule`) that preserves every other tenant's rule byte-for-byte. `dispatch.yaml` is
   shared mutable state for the WHOLE App Engine app; a regenerate would reorder rules (first match wins) and
   take another tenant's routing with it. Named services only; `default` is the fall-through.

Managed TLS provisions once DNS resolves — allow a few minutes after the CNAME lands.

## Row 19: report the SA grants, never perform them

An App-Engine service runs as `<project>@appspot.gserviceaccount.com` unless `app.yaml` sets
`service_account:`. A secret granted to a dedicated SA is then invisible and the service 403s at boot. The arm
**states which SA the service will run as and emits the exact `gcloud secrets add-iam-policy-binding …` per
secret** in the audit `warnings` — and a test asserts it never runs one. These bindings are operator IAM
(the auto-mode classifier refuses an agent-inferred grant). Pass the `warnings` straight to the operator; do
not "helpfully" automate them.

## What to tell the operator (requirements + how to request)

On a not-ready or failed App-Engine deploy, send the operator **requirements + a request recipe**:

1. **The descriptor requirements** above — pick Standard or Flex and provide the matching `app.yaml`
   (+ Dockerfile for Flex, or vendored deps for Standard), with `service: <name>` (never `default`).
2. **How to file the request** — `deploy_service` naming `platform="app_engine"`, `ae_env`, `service`,
   `project`; then `expose_service` naming `subdomain` (+ that the apex must be domain-verified first).
3. **That approval is ALWAYS a human** for App Engine, that the deploy runs from the pushed codebook (fix →
   kilai-push), and that any `warnings` in the result (row-19 SA grants) are IAM they must apply.

## Error → correspondence → retry

Same discipline as the Cloud Run twin: capture the real failure (a preflight miss names the missing
distribution; a boot 502 → reconstruct the traceback via `mnem-gcp-deploy` §6; a verify failure means the
version is parked at 0% and the live service is untouched), send it to the operator via
**`mnem-correspondence`**, they fix + **kilai-push**, retry. A failed verify is recoverable by design — the
error even prints the `set-traffic` command to promote the version once fixed.

## Teardown (dry-run first)

App-Engine teardown is platform-aware and lives behind `ops app decommission` (durability-gated), which is
**dry-run by default**: it prints the exact `gcloud` deletes and changes nothing; `--execute` performs them and
retires the records. `make_platform_teardown` REFUSES to delete a resource whose project it cannot confirm (a
delete is not the place to guess the tenant), and the un-deletable `default` service is reported, never
deleted. Full mechanics: `mnem-gcp-deploy` §8.

## Boundaries

- Deploy/expose/teardown CODE → `services/physical/physical/appengine.py` + `service_teardown.py` (extend, don't reimplement).
- GCP mechanics + the governance deploy path → **`mnem-gcp-deploy`** (esp. §8) — delegate.
- Approval / request lifecycle → **`mnem-request-loop`**. Operator messaging → **`mnem-correspondence`**.
- Codebook fork/push → **`mnem-kilai`**. Domain/host records → **`mnem-domains`**.
- Cloud Run deploys → **`mnem-cloudrun-deploy`**.
