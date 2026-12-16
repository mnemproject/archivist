# `create_app` realities, and a new principal

> Moved word for word from `SKILL.md` of `mnem-application-creator` (hone step SK2, `docs/design/hone-mnem-application-creator.md` §6). **Load this when `create_app` is run or recovered, or a new principal must be commissioned.**

## `create_app` realities (gh#143 — lessons from the first live run)

The two-party `create_app` (fork a template → code book + data book, mint the runtime identity, record a deploy
plan) is a long, custodian-run orchestration. Four things bit the first live run (loops on `mnem-archives`);
set them as expectations:

- **RUN IT HEADLESS (in the background) — a foreground call TIMES OUT mid-orchestration.** The flow chains
  many extrinsics (fork = create channel + bind uuid + copy+anchor content; install = data book + seats +
  runtime config + data gate + infra ledger), and from an operator laptop each anchor round-trips to a cloud
  RPC, so the whole thing runs well past a ~2-minute foreground limit and the client is killed **mid-anchor**.
  Launch it as a background job and poll the result file, so a slow-but-fine run isn't mistaken for a failure
  (and a real failure leaves clean on-chain state to resume from, not a half-killed anchor).
- **No default template ⇒ `resolve_fork_source` RAISES.** With no `bootstrap_template` default pointer set on
  the custodian principal (and none filed), `create_app` fails immediately with *"no default bootstrap_template
  configured — name a template_id or a source book"* — BEFORE forking anything (so it's safe to retry). Pass
  `source_book_uuid` + `source_channel_id` of the template book explicitly (a book's uuid is deterministic:
  `content.book_id.book_uuid(genesis, channel)`), or set the default pointer first.

- **The runtime identity is CUSTODIAN-minted + held — never requester-supplied.** The app's own actant
  identity (the key the deployed runtime signs its data-book git-pushes with) is minted, funded,
  scribe-whitelisted, key-held, and seated on the data book BY THE CUSTODIAN — stored like a sudo/custodian
  key file (`<deployment>-<app>-runtime.json`, 0600), exactly as they already hold book content keys. The
  `create_app` request's `runtime_address` is an advisory hint at most (the custodian mints at fulfilment);
  the operator/owner NEVER supplies or holds it. (The docstring is ambiguous on WHO generates it — this is
  the answer.)
- **A blank template is unforkable — seed at least one item.** `setup_bootstrap_template(...,
  data_model_types=(), skills=(), app_card=None)` anchors NOTHING (an empty tree is a no-op commit), so
  `channel_custodian_metadata` stays `None` and the next `create_app` fails far downstream with *"source book
  has no anchored root to fork."* Code now guards this (PR #145 raises on an all-empty seed), but the rule
  stands: a forkable template needs ≥1 seed (a data-model type, a skill, or an app card).
- **`install_app` MINTS a new data book — unless you tell it to ADOPT one.** By default create_app/install_app
  create a fresh data book. Pass `data_book={book_uuid, channel_id}` (added PR #145) to reuse/resume an
  existing one — otherwise an operator who was granted books via the plain `create_book` request kind BEFORE
  `create_app` existed on their deployment ends up with orphaned/superseded books (loops' ch11/ch12 became
  dead once create_app minted ch16). Either adopt the existing book, or explicitly retire the old ones and
  tell the operator which book is "real."
- **⛔ PERSIST THE MINTED PER-BOOK KEYS — TO ≥2 PLACES — RIGHT AFTER create_app/install/setup-template.** Each
  of `create_template_app` (template book), `install_app` (data book), and `create_app` mints per-book keys
  into the IN-MEMORY keyring; **nothing auto-saves**. If the process exits first, the keys are LOST and
  `key_for` silently falls back to the deployment default — every book resolves to one key and a joiner seeds
  records nobody can read (mummai-archives ch5–8, 2026-07-08). Run `ops/app.py` in **keyring mode** with
  `MNEM_KEYRING_PATH` (+ `MNEM_KEYRING_BACKUP`) set — `mint_book_key` auto-persists to every configured path
  when `keyring_paths` are wired, so with them set the key can't be "minted but never saved"; a programmatic
  caller with no paths must invoke `stack.save_keyring(<primary>, <backup>)` itself. NEVER single-key mode for
  an app. **Every book is created through ONE primitive — `stack.provision_book`** (channel + uuid + its OWN
  minted key + the creator seat + writer/reader seats + the seed), the SAME call whether it's the DATA book
  (empty seed, runtime as writer), the CODE book (fork seed — the template's content RE-SEALED under the
  book's own fresh key + channel context; owner as writer), or a plain granted book. No book is ever born
  key-less, creator-unseated, or sharing/inheriting a key (the old byte-copy-then-`reset_book` dance is
  gone). So create_app leaves clean, own-keyed code + data books; the only key work left is the HANDOVER —
  DELIVER the code key to the owner (directive 5) and HOLD the data key for the runtime (injected at deploy). Verify a delivered key by DECRYPTING a real leaf, never "collected OK". Full rule + the
  `register_encryption_key` custody pointer: **mnem-archivist-operator** (Persist every minted key). The whole
  book/key/handover model — custodian vs operator vs app books, the enc + handover flows — is the abstract map
  in **mnem-chain-acl → references/book-architecture-and-flows.md** (channel-number-free; read it first).
- **`create_app` only RECORDS a deploy plan — nothing is deployed.** The `deploy_plan` output
  (`gcloud run deploy <app>-testnet`, a host mapping) is bookkeeping: the identity + books + config now exist
  on-chain, but the service is NOT running. A real deploy is a distinct, later, human-triggered step (see
  below) — and reusing an existing subdomain (e.g. a `loops.mnem.com` that's already an A-record to a VM) for
  a NEW Cloud Run worker needs a fresh **domain-mapping decision**, not an assumption of reuse.
- **A new app's deployable STARTS as `apps/starter-fastapi/` — a runnable FastAPI Cloud Run shell.** So
  `create_app` yields something that actually serves (build → 200 on `/` + `/healthz`) the moment its host is
  mapped, instead of an empty code book that 502s until the owner writes a server (the loops code-book gap,
  gh#143). The starter is `server.py` (FastAPI `app`, name/owner from `APP_NAME`/`APP_OWNER` env) +
  `requirements.txt` (`fastapi`+`uvicorn[standard]`, no chain client) + `Dockerfile` (`uvicorn server:app
  --port $PORT`). Seed it into the template book so a fork inherits it, or push it into the code book right
  after create; the custodian's rebuilder `gcloud run deploy --source .`s it unchanged. The owner grows real
  behaviour over the top. Anything richer (a chain client, book-local data model) is added onto this shell,
  never in place of a runnable entrypoint.

  **THE STARTER CARRIES BOTH DISCIPLINES — the fast-ACK windowed WRITE and the bounded, index-backed
  READ — and the read one had to be put there, which is the lesson.** The skill has said "reads resolve
  via the master index, never a tree walk" for a long time (see the DEPLOYED RUNTIME section below), and
  the starter's own `_anchored_notes` walked the whole book and filtered by prefix, deferring the index
  to "the prod upgrade". **A seed teaches louder than a paragraph.** Every app forked from it inherited
  O(the archive) on its main read path — a cost invisible on day one and unfixable by the time it shows.
  A rule stated in a deploy-realities section and contradicted by the canonical starting point is a rule
  that will be broken by every app that starts correctly.

  So when a doctrine is worth stating here, check what `apps/starter-fastapi/` actually does about it,
  and **pin it by COUNTING**: `test_the_anchored_read_is_BOUNDED_and_never_walks` wraps the reader,
  counts `list` calls and makes `walk` raise, and a companion test asserts a **20-day** book costs the
  same read as a **2-day** one. A test that only checks the right notes come back passes just as
  happily for a walk — the answer is identical and the COST is what differs, so cost is the thing to
  assert.

  **THE COST TEST NEEDS THREE THINGS, and it took two rounds of review to get all three.** (1) Two
  fixtures that genuinely DIFFER — the first version built both books in one day, the second silently
  built a one-leaf book twice because `_commit` replayed a constant window while the fixture advanced
  the clock, so the comparison was of identical inputs and no mutant could kill it. Assert the fixture
  before measuring it. (2) The notes must COME BACK, asserted beside the count: the read wrapped in a
  bare `except Exception` swallows the counter's refusal, leaving zero listings and zero notes, and a
  cost assertion alone cannot tell "cheap" from "did nothing". (3) The comparison stated as a
  COMPARISON, never a constant — a bound that holds at two days and drifts at twenty is not a bound.

One cross-cutting hazard this flow shares (owned by other skills, flagged here so you expect it):
**a client timeout mid-orchestration is not a failure — never blind-retry the whole `create_app`**
(`fork_book` isn't idempotent → a re-run FORKS A DUPLICATE code book). **Resume from on-chain
state instead:** inspect what landed (which channels exist, which inventory records are filed — application,
book_registrations, app_runtime), then re-drive only the unfinished tail by re-running **`install_app`** over
the already-created books — pass `data_book={book_uuid, channel_id}` so it ADOPTS the created data book rather
than minting a second one. `install_app`'s per-book seats (`add_actant`/`add_listener`) are now IDEMPOTENT
(a no-op when the seat already exists), so a resumed install re-asserts them harmlessly instead of dying on
`NodeAlreadyExists…` — its docstring's resume-safety claim now holds. (`create_app` = `fork` + `install_app` +
`register_book(code)`; the fork is the only non-idempotent step, so the resume entry point is `install_app`,
never `create_app`.) (The old "a forked book inherits the source key, re-mint + reset" hazard is GONE —
`fork_book` re-keys the fork itself now.)

## A new principal (the join flow)

**The join.mnem.com flow** (the "commission a new principal" path — the deployment's one public front door):

```
# discover + mint + backup-gate + deposit Packet 1, then poll for Packet 2:
DEP=~/.mnem-archivist/<name> ops/join-request.py --name <name> --intake-url https://join.mnem.com \
    [--full-name … --email … --role streamer …]
DEP=~/.mnem-archivist/<name> ops/join-request.py --name <name> --confirm-backup "<where you backed the keys up>"
DEP=~/.mnem-archivist/<name> ops/join-request.py --name <name> --poll        # collects Packet 2 when seated
```

`GET /` on the intake self-describes (deployment name + genesis + ss58) so the signed claim never mismatches;
the backup gate withholds the shareable packet until you confirm the keys are backed up off-system. If the
intake advertises **no deployments** (`"deployments":{}`), it isn't fronting the deployment yet — that's a
custodian wiring gap (register the deployment behind the intake), not a joiner error. See
`docs/onboarding-plan.md` for the full tier-0/tier-1 architecture.

> **Two-step, not three.** Packet 1 carries a REQUIRED `principal_signature` (a joiner sig over
> `principal._claim_msg(address)` — the same attestation the principal proof needs), verified at the intake
> door alongside `self_signature`. So the custodian builds + files the joiner's principal AT seat time. The
> joiner's whole self-keyed contribution is `set_principal_channel`; there is no separate "seed your
> principal + hand it back" round-trip, and no `403 not authorized` window where the seat exists but the
> principal doesn't verify. (`ops/seed-principal.py` is used only for offline manual seating and for adding
> later addresses.)

## Lessons kept from the hone rewrite (moved from SKILL.md, verbatim)

> Naming coexistence during the migration (Phases 3–4): the request kinds this skill files have graduated
> — `create_app → new_project`, `run_service → deploy_service`, `publish_application → expose_service` (all
> additive, legacy names still fulfil via `canonical_kind()` until Phase 4). New prose uses the new names;
> where a passage names a live code symbol (`app_runtime`, `install_app`, the `application` record) it keeps
> the current name until Phase 4 renames the code.

> **Superseded while open question Q3 is unsettled:** a template fork is the `new_project` path, which puts code and data under ONE namespace; see section 0 of `SKILL.md` (plain asks, then a kilai push into the empty code book).

> **Start by FORKING (scaffold instantly).** A new app is a **fork of a template code book**
> (`Stack.fork_book`) — either an explicit source app the user names, or, with none named, the custodian's
> **default bootstrap template** (`bootstrap_template.resolve_default_template` → `Stack.create_template_app`
> seeds the yType-core + skills + app card). The fork is scaffolded + stood up on a testnet subdomain
> instantly (the host derived from the custodian's `default_domain` — `domain_mapping.derive_testnet_host`),
> so the user experiences a live app at once, then iterates. Promotion to mainnet is a deliberate, permanent
> host binding. Connection settings are NOT hardcoded — a forked app reads its data gate (index/media) from
> the databook's `channel_config` at startup, so the same code runs local or remote.

The two install-identity rows with the full join and fund detail:

| Choice | When | What it does | Drives |
|---|---|---|---|
| **Commission a NEW principal** | A distinct actor should own this instance under its OWN identity + principal book (a different person, an org, a dedicated bot). | The **join.mnem.com flow** (TWO joiner acts): mint a fresh sr25519 + X25519, self-sign Packet 1 (which carries a REQUIRED `principal_signature`), deposit at the intake, get seated — then one self-keyed `set_principal_channel`. A new principal book, a new enc_key. | `ops/join-request.py` (deposit) → `set_principal_channel` (the joiner's ONE self-keyed act). The custodian BUILDS + FILES the joiner's principal at seat time from Packet 1 (`ops/join-accept.py --packet-json …` → `ops/file-principal.py`), so **the joiner hands back nothing** — `ops/seed-principal.py` is now used ONLY for offline manual seating / hand-authoring. · **mnem-archivist-operator** for the custodian side |
| **New ADDRESS under the existing principal** | Same identity, a new key — a second device or a headless agent that will run this app under your existing principal (no new principal book). | Add a new sr25519 to your principal: scribe-set → fund ≥1 MAI (transfer) → channel actant/listener grants → record in `addresses/` and **re-co-sign the principal** so the address→principal binding stays forgery-proof. Same enc_key/identity, one more controlled key. | `content.address`/`content.principal` · **metarium-chain-operator** `references/add-address.md` · **mnem-chain-acl** for the grants |

## Drain-filer detail (moved from SKILL.md)

A filer in `content.inbox.FILERS` is reached through the ONE generic ingress (`POST /books/{book}/ingest`) — edge-checked fast, drain re-checked (the x:enum wall). Right for share-to-mnem uploads that can spool and settle.

## Small lessons kept from the hone rewrite (moved verbatim from SKILL.md; line numbers are `SKILL.md` at bdb5c178)

- *(lines 134-135, Layer 1, info page)*
```
  recorded, loops = live). The info page `<app>.mnem.com` is **informational only** — what it is,
  screenshots, "open in mnem" — never a download; the install happens in-app.
```
- *(lines 166-167, Layer 2, accounts book key)*
```
> book type, not infrastructure. **The app's backend IS the databook(s)** the model designs — one, or more
> for isolation (e.g. a private accounts databook whose key only the sign-in path holds, separate from the
```
- *(lines 176, Layer 2, posterity)*
```
- Model the record as the durable, self-describing truth (posterity), logical paths + kuris only — never
```
- *(lines 233-234, Layer 5, wire kit core)*
```
Only if the wire shape is app-specific. The kit is the shared client core: canonical JSON + R3 signing +
blake3 + an on-device outbox (+ the app's payloads). Reuse the platform kit when the app just files
```
- *(lines 249, Register, hygiene gate)*
```
4. Run the hygiene gate: `ops/check-skill-names.sh` (no real deployment names, hashes, or IPs).
```
