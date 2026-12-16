---
name: mnem-cloudrun-deploy
expose: custodian
description: >-
  The custodian's playbook for DEPLOYING a mnem app to Cloud Run by DRIVING THE TOOLBOX — the deterministic
  fulfilment path an approved `deploy_service`/`expose_service`/`stop_service`/`resume_service` request runs
  through. Use this WHENEVER a custodian must fulfil a Cloud-Run deploy ask end to end: an operator files the
  request, it surfaces for human approval (console or the machine-run loop), the toolbox forks the app's
  codebook and runs `gcloud run deploy --source`, the result is verified + recorded, and any deploy error is
  sent back to the operator to fix their code and retry. This skill is about USING the toolbox
  (`custodian_toolbox`) — it drives `fork_codebook` + `deploy_service` (platform=`cloud_run`, the default) +
  `expose_service` + stop/resume; it does NOT own the deploy mechanics (those are `services/physical` +
  documented in `mnem-gcp-deploy`, its delegation target) and does NOT approve on the operator's behalf
  (that gate is `mnem-request-loop`). Its App Engine twin is `mnem-appengine-deploy`.
---

# mnem-cloudrun-deploy

The **custodian playbook** for turning an approved Cloud-Run deploy request into a running service, by
driving the **toolbox** (`custodian_toolbox`) — the single shared registry of deterministic fulfilment
tools. The intelligence is here (which tool, what to tell the operator, how to recover); the *act* is the
toolbox's, and the *mechanics* are `mnem-gcp-deploy`'s. This is the flow a custodian follows whether it runs
the loop **on a machine** (the autoapprover / intelligent loop) or the ask comes through the **cloud console**
— both call the same toolbox.

**What this skill IS:** the end-to-end fulfilment flow, the toolbox tools + their params, the requirements an
operator's app must meet to be Cloud-Run-deployable, and the error → correspondence → retry loop.

**What this skill is NOT:** it does not own the deploy CODE (`services/physical/physical/deployer.py`
build+`gcloud run deploy --source`, `rebuilder.py` the redeploy decision loop, `commission.py`,
`cloudrun.py` the record) — extend those, don't reimplement here. It does not hold the GCP mechanics
(secrets, IAM grants, the verify recipe, log-reading, the footgun ledger) — those are **`mnem-gcp-deploy`**,
which this skill DELEGATES to. It does not decide approval — **`mnem-request-loop`** presents the extrinsic
and the human approves. It does not fork/push codebooks — **`mnem-kilai`** does. It does not message the
operator — **`mnem-correspondence`** does.

## The flow (one approved request → a running service)

```
operator files `deploy_service` (platform=cloud_run) into the request book
   └▶ mnem-request-loop surfaces it → HUMAN approves (console, or a decision_policy rule on the machine loop)
       └▶ TOOLBOX (this skill drives it):
            1  fork_codebook        clone the app's codebook via kilai + CHECK IT OUT → `dep_dir` = the source dir
            2  deploy_service       gcloud run deploy --source <dep_dir>  (is_source=True)
            3  verify               GET / → configured, one real call green   (mnem-gcp-deploy §5)
            4  (record)             the audit dict lands in the request's result; the fleet picks it up
       └▶ on ERROR → send the failure to the operator (mnem-correspondence) → they fix + kilai-push → retry
   └▶ optional follow-ups: expose_service (subdomain), stop_service/resume_service (park/unpark)
```

Cloud Run is **delegable-but-leashed** (`physical/policy.py`): a service is recoverable and its cost is
leash-bounded, so a `deploy_service`/`cloud_run` ask MAY auto-fulfil under a matching operator-authored
`decision_policy` rule. It is still the operator's rule doing the authorizing — never an agent-invented one.
(Contrast the App Engine path, which is non-delegable — always a human. See `mnem-appengine-deploy`.)

## The toolbox tools this skill drives

All are dispatched through `custodian_toolbox` (`registry.dispatch(kind, ctx, params)`); the `ctx` carries the
custodian's signer + config. Params below are the request's, splatted in.

| tool (`kind`) | what it does | key params |
|---|---|---|
| `fork_codebook` | kilai-clones the app's codebook into a local worktree AND checks the `main` branch out to `<as_name>/src`; `dep_dir` is that checkout — the `--source` build context, which `deploy_service` now wires up for you on `cloud_run` too. A clone alone writes no source — #501 | `origin_book`, `origin_channel`, `as_name` |
| `deploy_service` | `gcloud run deploy` from the worktree (`is_source=True`) → audit `{service,url,revision,argv,platform}` | `service`, `project`, `region`, `image_or_source`/`dep_dir`, `sa`, `env`, `secrets`, `vpc`, `is_source` |
| `expose_service` | maps `<subdomain>.<apex>` → the service's `run.app` host via a **proxied** Cloudflare CNAME | `apex`, `subdomain`, `service_host` |
| `stop_service` / `resume_service` | parks/unparks by routing 0% / 100% traffic + flipping the fleet record (act-then-record, always re-issued) | `provider_ref` |

`deploy_service` REFUSES a missing `project` (would land in the ambient gcloud project) or a missing `sa`
(would run as the broad default Compute SA) — both wrong-tenant / privilege footguns. Region is required
(Cloud Run is regional). Secrets ride as `--update-secrets` references, never `--set-secrets` (mnem-gcp-deploy
§2) and never in `env` (the argv is logged verbatim).

## What the operator's app must provide (the build context)

Cloud Run builds from **source** at the codebook branch root. Before an operator files the request, their
app code (in their own codebook) must have:

- **A `Dockerfile` at the branch root.** Cloud Run builds the image from it (`gcloud run deploy --source .`).
- **Serve on `$PORT`** (Cloud Run injects it) and answer **`GET /`** — Cloud Run probes `/`, not `/healthz`,
  so the shell must serve the moment its host maps or the revision 502s (mnem-gcp-deploy ledger).
- Any sibling `mnem-*` deps vendored per the wheels/force-reinstall rule (mnem-gcp-deploy §1).

If the app is instead shaped for another platform (an `app.yaml` and no server-on-`$PORT`, or an App Engine
descriptor), it is not Cloud-Run-ready — tell the operator which shape is missing (see the twin skill
`mnem-appengine-deploy` for the App Engine shape), and have them correct it in their codebook and re-push.

## What to tell the operator (requirements + how to request)

The operator owns their code; the custodian owns the deploy. So the custodian's job on a not-ready or failed
deploy is to send **requirements + a request recipe**, not to edit the operator's code. A message worth
sending names:

1. **The build-context requirements** above (Dockerfile at root, serve `/` on `$PORT`).
2. **How to file the request** — a `deploy_service` request naming: the app `service`, the target `project`
   and `region`, the app's service-account, and (for a first public URL) a follow-up `expose_service` with a
   `subdomain`. The codebook coordinates come from their push; the custodian supplies project/region/SA from
   the deployment config.
3. **That approval is human** (unless a standing `decision_policy` rule covers it) and the deploy runs from
   the pushed codebook — so the fix must be **pushed** (kilai), not just local.

## Error → correspondence → retry

A deploy can fail at build (bad Dockerfile, a vendored-dep drift), at boot (500 on `/`), or at verify. The
custodian does NOT silently absorb it:

1. **Capture the failure.** `deploy_service` surfaces the `gcloud` error; for a deployed-but-500ing revision,
   reconstruct the traceback from Cloud Logging (mnem-gcp-deploy §6) so the operator gets the real exception,
   not "it failed".
2. **Send it to the operator** via `mnem-correspondence` — answer on the request (or deliver into the
   operator's principal book) with the exact error + which requirement it points at.
3. **They fix + re-push** their codebook (`mnem-kilai`) and the request is retried (re-filed, or re-run once
   the fix is pushed). The deploy is idempotent-enough: a new revision supersedes the failed one; nothing is
   orphaned.

Never invent a fix in the operator's code, and never grant broader IAM to dodge a boot 403 — the scoped grant
is the fix (mnem-gcp-deploy §3/§4), reported for the operator to apply.

## After it is live

- `expose_service` maps a subdomain (proxied CNAME) — record it via `mnem-domains` (testnet-default,
  mainnet-immutable).
- `stop_service`/`resume_service` park/unpark without redeploying (traffic split), for cost or maintenance.
- Decommission (durability-gated teardown, **dry-run first**) is `ops app decommission` — see
  `mnem-appengine-deploy`'s teardown note and `mnem-gcp-deploy` §8; it is platform-aware and covers Cloud Run.

## Boundaries

- Deploy/redeploy CODE → `services/physical` (extend, don't reimplement here).
- GCP mechanics (secrets, IAM, verify, logs, footgun ledger) → **`mnem-gcp-deploy`** (delegate).
- Approval / request lifecycle → **`mnem-request-loop`**. Operator messaging → **`mnem-correspondence`**.
- Codebook fork/push → **`mnem-kilai`**. Domain/host records → **`mnem-domains`**.
- App Engine deploys (a genuinely different mechanism) → **`mnem-appengine-deploy`**.
