# Application development guide — building and running an app on a mnem deployment

This is the end-to-end path an external developer follows: join a deployment as an
operator, get a project, get books, push code, request a deployment, and run against the
platform at runtime. Every step that touches shared infrastructure travels as a **governance
request** the custodian fulfils; everything you build stays verifiable, sealed, and
anchored on the chain.

Companion docs: [kilai-quickstart.md](kilai-quickstart.md) (the clone/edit/push mechanics,
with runnable examples), [mnem-application-pattern.md](mnem-application-pattern.md) (the
five layers of an app), [mnem-application-runtime.md](mnem-application-runtime.md) (the
runtime contract), [app-session-write-pattern.md](app-session-write-pattern.md) (the write
discipline), [architecture.md](architecture.md) (the system model).

## 1. What a mnem application is

An application is an **artifact plus a config**:

- a **codebook** — a mnembook holding the app's source tree, updated with
  [kilai](kilai-quickstart.md) (git-over-books: clone a throwaway worktree, commit, push;
  merges reconcile, history is never rewritten);
- a **databook** — a mnembook holding the app's typed, strict-validated mutable state
  (accounts, records, posts), written by the app's **runtime key** and anchored in batches;
- a **config** that pins the app to exactly **one** index+media endpoint (the custodian may
  host many books on one endpoint; each app binds to one — that binding is what makes the
  configured endpoint the single master for the app's data), plus its book coordinates,
  keys, and deploy-time secrets.

The chain is the only shared component: a public skeleton of pointers and ACLs. Content is
sealed and content-addressed; a whole book is verifiable by one root hash.

## 2. The actors and how requests travel

- **You, the operator** — hold your own sr25519 chain key and actant seats; file requests;
  push code; own your project.
- **The custodian** — runs the deployment (chain access, index, media gateway, cloud
  infrastructure); fulfils requests; mints identities; holds the keys that provision.
- **The console** (the custodian's hosted UI, e.g. on mnem.com) — where the custodian
  reviews the request **Inbox** and fulfils or rejects. The console never signs and never
  holds production keys; signing happens in the custodian's own loop.

A request is a typed yObj filed into the deployment's **request book**:
`kind` + `target` + a strictly validated closed `params` shape, with lifecycle
`pending → in_progress → done / rejected / failed`. Some kinds auto-fulfil under a
custodian-authored `decision_policy`, with spend bounded by the policy's leash; the
**irreversible or blast-radius kinds, and those a standing rule cannot express** —
`pull_request`, `connect_book`, `discover`, `retire_domain`, `revoke_address`,
`reset_book`, `add_validator`, the decommission pair — are always human-gated
(`physical.policy.NON_DELEGABLE_KINDS`). You read the outcome back from the request's
`result`/`response`, and custodian replies also land sealed in your own **principal book**.

Two ways to file, both in this repo:

```bash
PY=services/bootstrap/.venv/bin/python    # both filers run via the bootstrap venv

# generic ingress — an R3-signed HTTP envelope (needs your join keyfile + actant seat)
$PY ops/file-request.py --index https://index.<host> --book <request-book-uuid> \
    --keyfile <join-keys.json> --kind <kind> --target "<target>" --params '<json>'

# kilai relay — the request lands as a sealed leaf you push yourself
MNEM_RELAY_URL=… MNEM_RELAY_TOKEN=… MNEM_CLOUD_STORE_REF=https://media.<host> \
MNEM_INDEX_URL=… MNEM_OPERATOR_MNEMONIC=… MNEM_KEYRING_PATH=… \
$PY ops/file-request-kilai.py --book <request-book-uuid> --channel <N> \
    --kind <kind> --target "<target>" --params '<json>'
# (or bind your operator vault with --deployment/--identity instead of exporting the env)
```

Free-text questions to your custodian ride the same rail as `kind=message`
(always human-answered).

## 3. Step 0 — join: become an operator

Joining is a two-packet exchange (design: [onboarding-plan.md](onboarding-plan.md)):

```bash
$PY ops/join-request.py --dep <workspace> --name <label> --full-name "…" --email "…" \
    --intake-url https://join.<host>                    # mints your identity
$PY ops/join-request.py --dep <workspace> --name <label> --confirm-backup "<where>"
```

Packet 1 (your self-signed claim: sr25519 address + X25519 encryption key + profile) is
delivered to the custodian's intake (with no `--intake-url` it prints for you to send by
hand); they verify, seat you, and answer with Packet 2. **Back up the mnemonic
before anything else — the tool withholds the packet until you confirm custody.** After
registration (`ops/register-join.py`) you hold:

| you hold | what it does |
|---|---|
| **sr25519 keypair** (mnemonic, vault-stored) | your chain identity; signs requests, commits, gateway authorizations |
| **X25519 encryption key** | content keys and replies are sealed TO you with it |
| **actant seat on the request book** | write access to file governance requests |
| **your principal book** (+ its coordinates) | your mailbox — custodian replies and shared coordinates land here, sealed to you alone |
| **per-book content keys** (sealed keyring) | unseal the books you're seated on (`MNEM_KEYRING_PATH`) |
| **relay token** | bearer for the keyless chain relay — you anchor without node access |
| **custodian + deployment coordinates** | request-book uuid/channel, index / media / relay endpoints |
| **whoami** (in your principal book) | your declared project memberships and roles |

## 4. Step 1 — get a project

Coordinates are never guessed — ask first:

```bash
# what projects exist / what books live under one (custodian hand-picks what to share)
--kind discover --target projects --params '{"scope": "projects"}'
--kind discover --target "<project-uuid>" --params '{"scope": "books", "project_uuid": "<uuid>"}'
```

Then **create** a project or **join** one:

```bash
# create: the custodian provisions the project record + a CODE book + a DATA book,
# and mints + scribes the app's RUNTIME identity at fulfilment (never yours to supply)
--kind new_project --target "my-app" --params '{"project_id": "my-app",
                              "display": "My App", "codebook_source": "template"}'

# name the parent namespace it goes under (params.namespace, e.g. "/team"): from NS2a the toolbox
# places both books under it (it must already exist, or the ask is routed back with nothing made);
# the console carries it from NS3; required later (docs/entities-and-namespace-projects-plan.md)
--kind new_project --target "my-app" --params '{"project_id": "my-app", "namespace": "/team"}'

# join an existing project (or pass no params to be assigned your personal project)
--kind join_project --target "my-app" --params '{"project_id": "my-app", "role": "committer"}'
```

`codebook_source` is `empty | template | fork`; `template` forks the platform starter
([apps/starter-fastapi](../apps/starter-fastapi/README.md) — a deployable FastAPI app
carrying the session-write reference you copy and wire), so your code book serves from
minute one.
Roles come from the standard vocabulary (owner, editor, committer, code-editor,
code-viewer, reviewer, deployer, data-editor, data-viewer). Both kinds are human-gated; the fulfilment
delivers your seats, the book coordinates, and sealed content keys.

## 5. Step 2 — request more books

Every book belongs to a project — name it:

```bash
--kind create_book --target "field-notes" --params '{"project_id": "my-app"}'
```

A book may also name its parent namespace (`"namespace": "/team"`): from NS2a the toolbox places it
there (the namespace must already exist, or the ask is routed back with nothing made); the console
carries it from NS3. Required later.
A new namespace is its own kind, `create_namespace`: the target is the path, and the params are exactly
`display`, `sealed` and `admin`.

For access to a book that already exists under the custodian, file `grant_read` /
`grant_write` with the book's uuid as target (read = listener seat + sealed key;
write additionally requires the on-chain scribe gate). `connect_book` subscribes one book
to another's channel (always human-gated).

## 6. Step 3 — develop

**Code** goes into your codebook with kilai —
[kilai-quickstart.md](kilai-quickstart.md) walks the whole loop, and
[examples/kilai_code_update.py](../examples/kilai_code_update.py) is the same loop as a
Python function you can embed:

```bash
K="services/bootstrap/.venv/bin/python ops/kilai.py"
$K clone --origin-book <code-book> --origin-channel <N> --as ~/wt-myapp
$K checkout --as ~/wt-myapp --refish main --to ./src
# … edit …
$K import-dir --as ~/wt-myapp --branch main --from ./src   # adds/overwrites; deletions need `rm`
$K commit --as ~/wt-myapp --branch main -m "the change"
$K push --as ~/wt-myapp --branch main
```

Work on **a throwaway worktree of the one origin book** — never a long-lived fork, which
would be a second source of record. A conflicted push **defers** by default (a
`vcs_merge_state` on your fork, origin untouched); wire the PR seam — `--pr-book` +
`--pr-channel` on the CLI, `pr_filer=` in code — and it instead files a **`pull_request`**
into the request book, a numbered, per-book, always-human-gated queue
([kilai-pr-design.md](kilai-pr-design.md)).

**Data** goes into your databook —
[examples/databook_connect.py](../examples/databook_connect.py) shows connect / read /
write / anchor. Model your records as book-local yTypes — the definition standard, the
validated add-a-yObj-via-kilai process, and the content-file (media) upload conventions are
[kilai-quickstart.md §5.1–5.3](kilai-quickstart.md) — keep growing folders **sharded**
(date- or uuid-buckets, the bucket directly above the leaf), and in a serving app: writes
through the [session-write pattern](app-session-write-pattern.md), reads through the
deployment's index.

## 7. Step 4 — deploy

Deployment is a governance ask; the custodian runs the cloud side
([cloud-orchestration-plan.md](cloud-orchestration-plan.md)):

```bash
# run a standing service (fulfilment = a Cloud Run deploy from your code book)
--kind deploy_service --target "my-app-web" \
    --params '{"service_kind": "gateway"}'      # platform defaults to cloud_run

# deploy PLUS a public subdomain under the custodian's apex
--kind expose_service --target "my-app-web" \
    --params '{"service_kind": "gateway", "subdomain": "myapp"}'

# bind an EXISTING deployment to a host under an OFFERED apex (deploys nothing)
--kind link_domain --target "myapp.<apex>" \
    --params '{"host": "myapp.<apex>", "resource_id": "<provider_ref>"}'

# lifecycle
--kind stop_service   --target "<provider_ref>"
--kind resume_service --target "<provider_ref>"
```

`service_kind` is a **closed vocabulary** (`content.service.SERVICE_KINDS` — gateway,
worker, index, media, rpc, storage, build, other, …); an app-facing HTTP service is
typically `gateway` (the default) or `worker`. The fulfilment result carries
`{provider_ref, endpoint, public_host}`. Releases and store
distribution ride `release_project` / `publish_release` / `install_application`
([naming-and-taxonomy.md](naming-and-taxonomy.md)). Domain rules — testnet-by-default,
mainnet bindings permanent — are in [domain-and-branding-design.md](domain-and-branding-design.md).

## 8. Runtime: saving, the config and the runtime key

### 8.1 A service from a code book: `book.save`

On an archive whose setup gives services a key of their own (a self-hosted one with a relay, once it is updated to that
version; not App Engine, and not hosted archives yet), one approval of a `deploy_service` from a code book gives the service a
key of its own, a data book of its own (beside the code, or the one the request names as `state_book`) and a first balance.
Elsewhere `book.save` raises `NoBook`; ask the custodian first, or use §8.2. The deploy sets two settings on the service, `MNEM_SERVICE_KEY` and `MNEM_SERVICE_BOOK`, and
[apps/starter-fastapi/book.py](../apps/starter-fastapi/book.py) reads them:

```python
from book import book

book.save("report.json", {"total": 3}, note="the daily count")   # bytes, text, or anything JSON can hold
book.read("report.json")                                          # the bytes; KeyError: no such file. ReadFailed: no answer
```

- There is nothing to set yourself: a deploy request that names either setting is refused. Never print, copy or log them,
  never return `os.environ` from a route, and never put a key in the code, the code book or the image. `book.py` takes both
  out of the environment when it is imported, so import it at the top of the app. A program the app starts is not handed the
  key, but like any code in the container it can still look it up in `/proc`: run only code you trust there.
- **Who can read the key.** Anybody who may view the services of the archive's Google project can read it there. Take it that
  Google's activity log holds it too: its documentation does not say that settings are left out, it keeps that log for 400
  days, and nobody can remove an entry. This is accepted because the key is worth little: it writes and reads one book and
  spends one small balance. If it leaks, stop the service's access and deploy under a new name.
- At its first deploy a service starts some seconds before its key may write, so do not save while the app starts.
- `save` returns when the chain has it, after some seconds. Save a report or a day's records, not each click: many small
  writes use the windowed pattern (`session_write.py`). It raises `SaveFailed`, with the reason, when it did not save. With
  `e.maybe_saved` the last answer was lost and the data may still arrive: read it back before saving it again. `read` raises
  `KeyError` when the book has no such file and `ReadFailed` when the archive does not answer: never take that for an empty book.
- The chain may be asleep, and waking it takes some minutes. `save` and `read` wait more than three minutes, so call them from a
  plain `def` route or a job, not from an `async def` route, which would stop the whole service meanwhile. For a job behind
  an HTTP request, leave Cloud Run's 5 minutes as they are.
- Two copies of a service may save at once and neither save is lost. But if both read one name, change it and save it, the
  last one is the current version. Give each item its own name, or run one instance.
- A file is held in memory several times while it is saved. Keep it well under the instance's memory: tens of megabytes at most.
- The key writes that one book. It cannot read another book, seat anybody or govern the archive. An update keeps the key
  and the book. After the archive stops the service's access, `save` raises `SaveFailed`, and `NoBook` in a copy started later.
- **Its balance.** Each save costs a little, paid from the service's own balance. On an archive whose console offers it, the
  console's timer fills that balance from the custodian's own when it is below 1 MAI, up to 5 MAI and at most 20 MAI in 24
  hours, and never wakes a sleeping chain for it. The custodian sees the balance and the last top-up on the Services page and
  can change those amounts, switch it off, or stop the service's access there. A custodian with too little of their own fills
  nothing, and the page says so.
- Put a growing collection under dated folders: `reports/2027-01/05/daily.json`, not thousands of files in one folder.

### 8.2 A service set up by hand

Older services, and ones the custodian wires by hand, receive this, never baked into the image:

| env | meaning |
|---|---|
| `MNEM_INDEX_URL`, `MNEM_MEDIA` | the ONE index+media endpoint the app is bound to |
| `MNEM_RPC` **or** `MNEM_RELAY_URL` (+ token) | the chain anchor door (relay wins when both are set) |
| `MNEM_KEYRING_PATH` | the app's per-book content keys |
| `MNEM_RUNTIME_MNEMONIC` | **the runtime key** (a secret reference, resolved at boot) |
| app-specific | data book uuid + channel, content bucket, task queue, commit secret |

**The runtime key** is the app's own low-privilege sr25519 identity: minted and scribe'd by
the custodian at project creation, seated as the **actant on the app's databook** (and only
there). It signs every commit the app anchors and every R3 index/media authorization. Your
users have **no chain seat** — the runtime signature attests "these writes passed my app's
gates", and per-user attribution lives inside the records. Keep it out of images, logs, and
version control; in code it is simply the `signer=` you pass through the stack (see
[kilai-quickstart.md §6](kilai-quickstart.md) and
[apps/starter-fastapi/server.py](../apps/starter-fastapi/server.py)).

## 9. Request kinds an app developer uses

| kind | asks for | gate |
|---|---|---|
| `discover` | which projects / books / apexes you may target | human-curated |
| `new_project` | project + code book + data book + runtime identity | human |
| `join_project` | membership (or your default personal project) | human |
| `create_book` | a new book under your project (optional `namespace`) | policy (only with a `namespace`) or human |
| `create_namespace` | a new namespace (target = its path; params `display`, `sealed`, `admin`) | always human |
| `grant_read` / `grant_write` | access to an existing book | policy (auto-deliverable to a verified principal) or human |
| `pull_request` | merge a conflicted/governed code push | always human |
| `deploy_service` / `expose_service` | run (and publish) a service | policy-quota or human |
| `stop_service` / `resume_service` | service lifecycle | policy-leashed or human (both kinds alike) |
| `link_domain` | bind a host to an existing deployment | delegable (mainnet: human) |
| `connect_book` | subscribe one book to another's channel | always human |
| `message` | free-text correspondence with the custodian | always human |

## 10. Doc map

| doc | covers |
|---|---|
| [kilai-quickstart.md](kilai-quickstart.md) | clone/edit/push, connection modes, Python API, databook, runtime key |
| [examples/](../examples/) | runnable: code update via kilai; databook connect/read/write |
| [mnem-application-pattern.md](mnem-application-pattern.md) | the five layers of an app; endpoint binding; index-read doctrine |
| [mnem-application-runtime.md](mnem-application-runtime.md) | the app runtime contract; PR vs self-merge |
| [app-session-write-pattern.md](app-session-write-pattern.md) | the serving-app write discipline (18 s group-commit) |
| [apps/starter-fastapi](../apps/starter-fastapi/README.md) | the canonical deployable starter; carries the session-write reference (chain-free until wired) |
| [kilai-git-protocol.md](kilai-git-protocol.md) / [kilai-treebook-design.md](kilai-treebook-design.md) / [kilai-pr-design.md](kilai-pr-design.md) | the git-over-books protocol, worktree design, PR queue |
| [onboarding-plan.md](onboarding-plan.md) / [join-discovery-design.md](join-discovery-design.md) | joining; discovery before joining |
| [cloud-orchestration-plan.md](cloud-orchestration-plan.md) / [app-engine-deploy-support-design.md](app-engine-deploy-support-design.md) | how the custodian runs deploys |
| [naming-and-taxonomy.md](naming-and-taxonomy.md) | project → release → listing lifecycle |
| [domain-and-branding-design.md](domain-and-branding-design.md) | domains, testnet/mainnet permanence |
| [architecture.md](architecture.md) | the system model of record |
