# S2: deploying a self-hosted mnem cloud console on the person's own GCP

**Status: AGREED, 2026-12-06 (the four decisions in §6 are answered, each the recommended option). Docs only; nothing here changes behaviour.** It is step S2 of
`docs/selfhost-mnem-cloud-plan.md` (decisions already taken there: minimal single-tenant; the person's own chain on a
GCE VM; login by email + password + Google Authenticator, made from the terminal; no mnem.com email; no browser wallet).
Built from two read-only surveys of `mnem-cloud` main and `mnem-archivist` origin/main on 2026-12-06.

## 1. The shape

One **new GCP project per person**, one bill, two halves deployed **in this order**:

1. **The archive half**: already built. `arann render / doctor / apply` (A7.1–A7.6, merged) put the chain node, the content
   bucket, the Datastore-mode database, the index (App Engine) and the media server (Cloud Run) in the project, with a yes
   from the person before every item. `arann` is only the *engine* here (the plan's Q2): its own console stays retired.
2. **The console half**: new. mnem cloud's own sign-in and custodian console, pointed at that archive. This is what S2 builds.

The Archivist's chat walks the person through both, in order, and every spend and every irreversible step is theirs to confirm.

## 2. What exists, and what is missing

| piece | exists | where | for self-host |
|---|---|---|---|
| chain VM, bucket, database, index, media | **yes** | `services/arann` `gcprender.py`, `gcpapply.py` | reuse as is |
| sign-in with email + password + TOTP | **yes**, and S1 added accounts from the terminal and closed signup | `mnem-cloud` `services/auth` | reuse |
| console web app | yes, **tied to production** | `services/web` | parametrise (§5) |
| the console's data and acts | yes | `services/custodian-session` (Cloud Run) | reuse; needs the key and the node (§3, §4) |
| "which tenant is this person?" | **control-api only** | `services/web/.../app.py` (`ControlApiResolver`) | a decision (Q5) |
| deploy scripts | yes, **hard-coded to the production projects** | `ops/deploy-*.sh`, `services/*/app.yaml` | new parametrised copies, not edits (§5) |
| a published Linux node binary | **no** | `arann apply --node-binary gs://…#sha256` waits for one | a decision (Q7) |
| processor, watcher, toolbox, intake on GCP | **no** (they stay on the person's machine in `arann`) | `gcprender.py` `STAYS_WHY` | later; manual console acts first |
| live proof of `arann apply` on GCP | **partial**: the doctor ran live and was fixed; no recorded passing apply or `arann eval` on GCP | PR #1169 and its commit | the S2 live check includes it |

## 3. The console half: the smallest set that works

- **web** (App Engine, the console shell) and **auth** (App Engine, Datastore). Nothing else in mnem cloud is needed to sign
  in and read an archive. **Not deployed:** billing and Stripe (only the Settings balance pages go dark), the LLM gateway,
  feedback, the edge router, the provisioner and tenantctl, the waitlist.
- **custodian-session** (Cloud Run): the console's gateway to the archive. Needs the index URL, the request book's uuid and
  channel, the custodian's keyring file, the custodian's key, and a node it can reach.
- **Added later, only if needed:** chain-signer and chain-relay (the production path for signing through a relay),
  the toolbox (the Deploy and hands pages), the request processor (policies that act on their own), Concierge.
  Acts come first by hand, from the console.
- **control-api** is the open question (Q5): the console asks it "which tenant is this person?" on every call, and without it
  every signed-in person gets "no tenant for this user".
- **The operator login is not used.** It bypasses auth and has no second factor.

## 4. Where the two halves disagree (found, to be settled in the build)

- **Bucket name.** The archive half names it `<project>-<deployment>-content`; the local template says
  `arann-<deployment>-content`. The console half reads the recorded placement, never the template.
- **Media.** The console derives the media URL from the index URL (`//index.` → `//media.`); the archive's media server
  is a private Cloud Run service with no such name. The console is given the media URL explicitly.
- **Reaching the node.** The node has no external IP and its network has no serverless connector, so Cloud Run cannot reach
  it. S2 adds a **VPC connector** (the standard mnem cloud way) so custodian-session reaches the node; it is priced by `arann
  render` before it is created. The alternative, a public RPC, is refused: it would expose the chain.
- **One App Engine app per project.** The archive half creates it (with `default` and `index` services, irreversible, in a
  region chosen once); web and auth join it as more services. Both halves must agree on the region, and the doctor's
  "this project holds only this deployment" check must accept the console services (Q9).
- **Index setting names.** `arann` writes `MNEM_SHARED_INDEX_URL`; a rendered vocabulary also names `MNEM_INDEX_ENDPOINT`,
  which nothing reads. The console half uses the one that is read.
- **Who holds the custodian key** (Q6): the biggest disagreement, below.

## 5. Making the deploy generic (new files, nothing edited)

Production values baked into the current scripts and manifests, to be settings in new `ops/selfhost/` scripts instead:
the production project ids, the cookie domain, the site base URL, the mail sender, the App Engine region code, the default
service-account name that invokes the console's backend, the secrets-project name, and the fixed service names. Rule: the
existing `ops/deploy-*.sh` and `app.yaml` files are **not edited**; a person's deploy cannot change a production one.
Secrets (the session secret, the password pepper) are generated and written to Secret Manager by the person's own `gcloud`,
with the values never printed or kept in a file.

## 6. Decisions (the operator, 2026-12-06)

| # | question | decision |
|---|---|---|
| Q5 | how the console knows the one tenant | **a SELFHOST mode in the console's backend, off by default.** Refined when S2a was read against the code: instead of "any valid sign-in is the owner", the mode binds **only the people on an owner list** (`SELFHOST_OWNER_EMAILS`, set by the deploy), and **refuses to start with an empty list**. That is stronger than depending on closed signup, which stays on as defence in depth. |
| Q6 | where the custodian key lives in cloud mode | **in the person's own project's Secret Manager.** Only the custodian key goes up; the sudo key and the recovery words stay on the person's paper. This reverses the arann plan's "no custodian key to Secret Manager" rule, **for cloud mode only**. |
| Q7 | the Linux node binary | **a temporary GCE build VM** for the first version (no release key involved; the VM is deleted afterwards); signed releases (M1) later. |
| Q9 | one project or two | **one project for both halves.** The archive half's doctor is changed to accept the console's services (S2e). |

## 7. The build, in small additive steps (none starts before §6 is answered)

| step | what | repo | done when |
|---|---|---|---|
| **S2a** | SELFHOST mode in the console backend, off by default: binds only the people on `SELFHOST_OWNER_EMAILS`, refuses to start with an empty list | mnem-cloud | with the flag unset, the web tests pass unchanged; with it set, a listed owner reaches the console and anyone else gets today's 403 |
| **S2b** | `ops/selfhost/` scripts for auth + web on App Engine, all settings by variable; secrets written by the person's `gcloud` | mnem-cloud | a dry-run prints exactly the commands, with no production literal in them |
| **S2c** | custodian-session on Cloud Run (its settings and secrets) plus the VPC connector | mnem-cloud | the dry-run lists it, priced |
| **S2d** | `selfhost wire`: reads the archive's recorded placement and founding record, writes the console's settings (index, store, media, genesis, books, namespace) | mnem-cloud + archivist | no name is guessed from a template |
| **S2e** | a doctor for the console half: APIs on, App Engine region agrees, the connector exists, the key secret is armed, signup closed | archivist | it names exactly what is missing |
| **S2f** | the live check on a throwaway project (§8) | both | below |

## 8. The live check, and its cost

On a **throwaway GCP project the person (the operator) supplies**, with billing linked and a budget alert: the archive half, then the
console half, then a sign-in (email + password + the six digits) and one console act, then **teardown of everything**.
`arann render` prices the archive half: **about US$73.62 a month, 82% of it the node VM** (US dollars, 2026-12, asia-southeast1 list
prices, estimates); the archive half's own plan puts a few days' test **under US$20**. The console half's items (App Engine,
Cloud Run, the connector) are **not priced yet**: S2c makes the Archivist print them before anything is created. Nothing
is created in any cloud until the operator names the project and says go.

## 9. Not in S2

Concierge and its mailbox; billing; the request processor on GCP; moving between local and cloud; a browser wallet; the
arann console. And the S3 skill that walks a person through all of this.
