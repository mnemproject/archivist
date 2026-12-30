---
name: mnem-application-creator
expose: operator
description: >-
  Build, place, install and update a mnem APPLICATION: an app is a skill plus a book type, its CODE lives in a
  kilai code book at kilai/<owner>/<app>, and its DATA lives in a namespace the owner governs. Use this
  WHENEVER the person wants to: create a new app or platform; turn a book type or a folder of work into an
  installable app; put an app's code in a kilai book (kilai/<owner>/<app>); say where an app's data and code
  should live; file the namespace and book asks an app needs, in order; install an app instance onto a deployment;
  update an app or see its archived build; or register an app in the store. It walks the five layers (name,
  book type, ingest, skill + workspace, wire kit) and hands each specialist layer to the skill that owns it:
  yType design to mnem-app-data-modeling and yettagam-software-design, grants to mnem-chain-acl, GCP deploy to
  mnem-gcp-deploy, provisioning to mnem-archivist-operator. It never mints a namespace, seats a key, signs,
  reads key material or approves a request: those are the person's and the custodian's. NOT for editing one
  app's own code (use that app's skill and mnem-kilai), nor for a one-off folder layout question (path-authority).
---

<!-- skill-refs-ok: kodi, kilai — here `kodi` is the APP/product (app_id "kodi", the drain-filer archetype),
     not a skill reference (the SKILL is mnem-kodi); `kilai` is the code-book namespace path, the skill is mnem-kilai. See skills/RETIRED.md. -->

# mnem-application-creator — build the next app

**An application is a skill over a book type, packaged as a workspace.** mnem is the one installed piece of
software; an app is a skill-shaped workspace installed from the in-mnem store, invoked in chat, and
**multi-instance** (one BOOK per instance). This skill takes an author from "name it" to a registered,
installable app by walking the **five layers** and handing each specialist layer to the skill that owns it. It
sequences them and keeps the checklist honest; it re-implements none of them. Pattern: `docs/mnem-application-pattern.md`;
taxonomy: `docs/naming-and-taxonomy.md` §2, `docs/mnem-platform-plan.md` §1. Hone design:
`docs/design/hone-mnem-application-creator.md`.

- **An app is code; an instance owns the books.** The app's manifest *declares* the book types it works on;
  the standing thing that owns databooks, an endpoint and keys is the deployed instance (`app_runtime`).
- **Every book has exactly one namespace; a project is optional** (`docs/entities-and-namespace-projects-plan.md`
  D7), and an app needs none. Say "book types" and "a book in a namespace".
- **GCP mechanics belong to `mnem-gcp-deploy`** (Cloud Run, IAM, secrets, tasks, logs); don't re-derive them.
- **Build apps AS WORKFLOWS, with the person in the loop**: gather → propose → iterate → consent → build →
  simplify → review. Never one-shot an app.
- **A template fork is the `new_project` path** (code and data under ONE namespace), so it cannot give
  section 0's split. While Q3 is open file the plain asks of section 0, then fill the EMPTY code book with a kilai
  push from the template or `apps/starter-fastapi/`. Detail: `references/create-app.md`.

## Workflow map (render in chat when this skill triggers)

```
 0 · Where it lives   code → kilai/<owner>/<app>, data → a namespace; asks filed in order (section 0)
 1 · Name + card      product name (+ Tamil, thirai-family); the SKL/SRV/APP/PLAT-n row
 2 · Book type        ──▶ mnem-app-data-modeling (requirements → yTypes → taxonomy; shard growing folders day one)
 3 · Ingest           DRAIN filer (content.inbox.FILERS) ─or─ REAL-TIME path ─or─ BOTH
 4 · Skill+workspace  ──▶ mnem-chain-acl (grants) · mnem-archivist-operator (provision); surface × role matrix
 5 · Wire kit         reuse the platform kit, or ship an app kit when the wire shape is new
     register: app: card → OFFICIAL_CATALOG (appstore_catalog) → seed into the registry book
```

For a multi-step build render the suite progress panel (✅ ▶️ ⬜ ❌, `[n/m]`; `skills/README.md`).

## Routing — pick the layer

| The person wants… | Go to |
|---|---|
| Say where the code and data live, file the asks | [0 · Where an app lives](#0--where-an-app-lives--namespaces-first) |
| Name it, take its row | [Layer 1](#layer-1--name--card) |
| Design its data / book type | [Layer 2](#layer-2--book-type) → **mnem-app-data-modeling** |
| Sign-in / auth / secrets | [Auth + secrets](#auth--secrets--the-apps-identity-layer) |
| How content gets IN | [Layer 3](#layer-3--ingest-drain-or-real-time) |
| The app's skill + UI | [Layer 4](#layer-4--skill--workspace) · [Layer 5](#layer-5--wire-kit) |
| List it in the store | [Register](#register-the-app) |
| **Install** an app onto a deployment | [Installing an app instance](#installing-an-app-instance--identity-comes-first) |
| **Update** an app, see its build | [Updating an app](#updating-an-app) |
| A namespace book write failed with 502 | [Known issue](#known-issue--a-book-in-a-namespace-that-was-just-created-fails-at-step-5c) |
| "What may I not do?" | [What an agent must not do](#what-an-agent-must-not-do) |

## 0 · Where an app lives — namespaces first

**An app has code and data, and they live in different namespaces.** The paths below are **proposals** (design
Q1, Q2): show the person each path and get a yes before filing anything. (Path-authority approves the folder
layout *inside* a book; this table is where the book itself goes.)

| what | where | who asks | who approves |
|---|---|---|---|
| **the code** (server, client: one book each) | a kilai code book **`kilai/<owner>/<app>`**; a sibling per server/desktop artifact (a mobile client stays in the external iOS repo) | the owner | the custodian, by hand |
| **the data** (the instance's databooks) | a namespace the owner governs, proposed `/<owner>/<app>` (commissions: `<owner>/commissions/<work>`) | the owner | the custodian, by hand |
| **the built version** | inside the code book, `builds/` (designed, not built; see [Updating](#updating-an-app)) | the install | filed by the install |
| **the namespace itself** | a container: `children/` entries and manifests, **empty of files by design** | the owner | the custodian, with an authenticator code |

Pattern: mnembyte's code moves to `kilai/mnembyte/mnembyte-net` (kilai repos are code books named in a namespace,
`skills/mnem-kilai/SKILL.md`).

**The ask order is fixed: parent namespace → child namespace → book, one at a time.** Read the answer back (the
namespace page, or `GET /api/archives/<a>/namespaces/<path>`) before the next ask; a child filed before its
parent exists is refused or lands nowhere. `create_book` names a **namespace** (preferred) or a project;
with neither it is refused.

```
1  create_namespace  /kilai                 {"display":"kilai","sealed":false,"admin":true}        # only if absent
2  create_namespace  /kilai/<owner>         {"display":"<owner> code","sealed":false,"admin":true}   # only if absent
3  create_book       <app>                  {"namespace":"/kilai/<owner>","purpose":"code"}
4  create_namespace  /<owner>/<app>         {"display":"<App> data","sealed":false,"admin":true}
5  create_book       <app>-data             {"namespace":"/<owner>/<app>","purpose":"data"}
```

`create_namespace` params are **exactly** `display`, `sealed`, `admin`. Steps 1–2 usually exist: check the tree
first and file only what is missing. These are **text for the person to file**, never filed by an agent.
**Each ask is a custodian approval plus an authenticator code and a chain action; a namespace takes about 1–3
minutes and that is normal** (the first took 133 s). Say so before the first ask, then do not press again while
it runs. Whether an app may use `new_project` instead of plain asks is open (Q3): use plain asks.
**Always human:** creating a namespace (`NON_DELEGABLE_KINDS`), seating anyone, the authenticator code, the approval, signing.
A delegated standing rule (design #1443) would only narrow a click for a named person under a parent the
custodian approved by hand; it never lets an agent file asks for itself.

## Layer 1 · Name + card

- **Name it.** A short product name; theme apps take a Tamil name (kodi = timeline, thirai = the screen, loops = live).
- **Take the row** in `docs/mnem-platform-plan.md §1`: `SKL-n` user skill · `SRV-n` custodian service · `APP-n`
  subdomain app · `PLAT-n` multi-user platform surface. Pick by what it IS.
- **Draft the card's four questions now**: **what · for who · how difficult · how costly**, plus chat
  `provocations`; this becomes the `app:` frontmatter. The info page host is the person's call (design Q5).

## Layer 2 · Book type

**Layer 2 declares the book TYPES the app operates on, not an instance** ("works on: image books / timeline
books"; `docs/naming-and-taxonomy.md` §2). The databook of those types is owned by a deployed instance.

> **THE RULE: ALL app data is yObjs in a mnembook, modeled through `yettagam-software-design`. No exceptions,
> and not just "content".** Content AND the identity layer (accounts, profiles, sessions, subscriptions) are
> sealed yObjs filed at a logical path on a channel: no side SQL table, no bespoke user DB. Design it through
> **`mnem-app-data-modeling`** (a workflow with the person; reuse yettagam.net standard types first; **no path
> ever holds > ~1000 entries**; consent; scripts; simplify; security review). The same media server stores the
> yObjs and the content files, the index projects the paths, the chain anchors the root: the app adds a book
> type, not infrastructure. The backend IS the databook(s): one, or more for isolation (a private accounts book).

- Prefer a STANDARD yType; declare a book-local custom type only when none fits.
- **Shard every growing folder on day one**: date `YFF-3` for time-ordered append, hash-prefix `YFF-4` for keyed
  access; flat `YFF-0` only for bounded sets. Never ship linear then retrofit.
- Logical paths + kuris only, never physical URLs. Precedent: `content.timeline`, `content.publisher`,
  `content.stream`. Sign-in types (`account`, `profile`): `references/auth-and-secrets.md`.

## Layer 3 · Ingest (drain or real-time)

Ask: *is content batch-drainable, or live?*

- **Drain-time filer** (kodi photos): a filer in `content.inbox.FILERS` behind the ONE generic ingress
  (`POST /books/{book}/ingest`). For uploads that can spool and settle.
- **Real-time path** (loops HLS): a dedicated low-latency ingest (e.g. a media-server namespace). NOT the drain
  filer (per-chunk filing spams the ledger); use the filer only for the session record. **Both** is common.
- **Build from the canonical recipe**, not a named app: `docs/mnem-application-pattern.md` → "The canonical app
  recipe" (the four save patterns, the index-read surface, the Python-backend + prebuilt-static + injected-wheels
  deployable). Starting point: `apps/starter-fastapi/`.
- **A deployed service saves with `book.save(name, data)`** (`apps/starter-fastapi/book.py`; copy it, its lines in
  `requirements.txt`, `constraints.txt` and its lines in the `Dockerfile`). An archive that gives services a key of their own
  does it in the one approval of `deploy_service` from a code book; there is nothing to configure. Not every archive does yet
  (hosted ones and App Engine do not), so ask the custodian before you build on it: elsewhere `save` raises `NoBook`. Never ask the person for a key, never
  read, print or copy the settings `MNEM_SERVICE_KEY` and `MNEM_SERVICE_BOOK` (the deploy sets them, `book.py` reads them), never
  return `os.environ` from a route, and never put a key in a setting yourself, the code or the image. Import `book` at the top
  of the app and do not save while it starts. In tests pass a fake book. `save` takes seconds, or minutes when the chain was asleep, so call it from a plain
  `def` route. It raises `SaveFailed`: show that to the user of the app, do not swallow it, and when `e.maybe_saved` read the
  name back before saving again. `read` raises `KeyError` for no such file and `ReadFailed` for no answer, which is not an
  empty book. Never read, change and save one shared name from several instances: one name per item. Details: `docs/application-development-guide.md` §8.1.
- **User-facing writes use the session-write pattern** (`docs/app-session-write-pattern.md`): fast ACK, one
  anchor per 18 s window, session-scratch cache first then the index on reads, user state as a field on the
  entity yObj updated in place. A user-facing write never blocks on a chain anchor. Full recipe:
  `references/session-write.md`. Codebooks are exempt (single-author kilai pushes). Provision with
  `ops/provision-session-write.sh`.

> A real-time path in a shared service means the custodian must **redeploy it from the merged code** first:
> `references/deploy-realities.md`.

## Layer 4 · Skill + workspace

The app's executable form: a chat-invoked **skill** + the **workspace** mnem renders. On install,
`content.project.install_skill` (a live symbol, owned by `skills/mnem-project`) files the skill yObj into the
user's book: the archive records its own tooling.

- **The skill** (an `app:` skill like this file): create-instance walks the app's registries and makes a NEW
  book; act-on-instance routes by book. Match the house style (workflow map, progress panel, routing table,
  per-action sections). Delegate grants to **mnem-chain-acl**, provision/deploy-test to **mnem-archivist-operator**.
- **The surface × role matrix**: an app may be produce-only, consume-only, or both, across web / desktop /
  mobile. Fill the grid and mark v1 vs later per cell. iOS surfaces ONE share target (mnem): a second
  app-extension is a later track, not v1.

- **Operator access = app_role policy, not ad-hoc seats.** Books are purpose-classified at registration
  (`book_registration.purpose: code|data`; register EVERY book, including extra code books). Roles (`owner /
  editor / committer / code-editor / code-viewer / reviewer / deployer / data-editor / data-viewer`) live in the
  CUSTODIAN's book, granted only via `ops/assign-app-role.py`. The runtime identity is `data-editor`. Full
  lattice: mnem-archivist-operator §"App roles".

## Layer 5 · Wire kit

Only if the wire shape is app-specific: reuse the platform kit when the app just files yObjs, ship an **app kit**
when the wire is new. The **mobile** kit lives in the external iOS repo: do NOT build iOS client code here.

## Auth + secrets — the app's identity layer

A public-facing app authenticates its users, designed INTO the app. Identity data is sealed yObjs in a **private
accounts databook**. Lanes, the sealed-secret flow and the `.strip()` gotcha: `references/auth-and-secrets.md`. **A secret is never app data and never in the databook; the
custodian holds it** and injects it as config at deploy.

## Register the app

1. Put the `app:` card in the skill's frontmatter (required: `id, name, kind, status, tagline, what,
   for_who`; `kind ∈ {skill, service, application, platform}`, `status ∈ {planned, alpha, beta, live}`).
2. Add a matching `build_application(...)` row to `OFFICIAL_CATALOG` in
   `services/content/content/appstore_catalog.py` and update `docs/mnem-platform-plan.md §1`.
3. Seed it into the registry book: `ops/appstore.py seed --book-uuid <B> --channel <N>` (idempotent).
4. Run the hygiene gate: `ops/check-skill-names.sh`. The store design (signed release, listing) is in the app
   store design; the install is "deploy from a code book".

## Coordinates: the build plan names the book, not a vault or a memory

Every app's build plan (`docs/<app>-build-plan.md`) gets a **coordinates section** the moment the app is
provisioned: **the deployment** (genesis hash, rpc, index, media, relay, custodian ss58, request book + channel,
inventory ledger); **the namespaces and books** (every book: channel, short uuid, purpose; the code book path);
**who signs what** (each identity's ss58, its role, the acts it signs; name the one that pushes code).

**Why:** coordinates only in a vault or an agent's memory go stale silently, and **two stale copies agree with
each other** (a live build, 2026-09-17: a vault cache, a note and the plan all said "books still owed", while
the code book already stood, empty). A stale cache disagrees with the chain silently. Three habits: (1) check a gate's status against the ledger, not the note that
last described it (`ops/refresh-vault.py --deployment <d> --identity <id>`); (2) name the signing identity per
act (`ops/identity.py show <deployment>`; pass `--identity` for the other seat); (3) record what a surface
REFUSES. Operator state (keys, answers) is derived from the principal book, never hand-collected:
`references/operator-state.md`.

## Installing an app instance — identity comes first

Installing puts a live book of the app onto a deployment. A book has an owner, so the FIRST question is "as
whom, on which deployment?" **An install ALWAYS resolves identity before it provisions anything** (a book with
no seated owner is un-fillable). Ask which (never assume the first):

| Choice | When | Drives |
|---|---|---|
| **Existing principal** | You (or the owner) are already seated: you hold a `join-keys.json`, or you're the custodian. | Skip to provision. |
| **Commission a NEW principal** | A distinct actor owns this instance under its OWN identity + principal book. | The Reading Room's `/join` (the person's step; the recovery words are shown there and never by an agent). `docs/onboarding-plan.md`; commands in `references/create-app.md` "A new principal". Custodian side: **mnem-archivist-operator**. |
| **New ADDRESS under the existing principal** | Same identity, a new key (second device, headless agent). | scribe-set → fund → grants → record in `addresses/` and re-co-sign the principal. `content.address`/`content.principal` · **metarium-chain-operator** `references/add-address.md` · **mnem-chain-acl**. |

**Only after identity is resolved** the app-specific install runs: file the namespace and book asks in the
order of section 0 (the namespace first, then `create_book` naming it), grant the owner listener/actant, and
file the skill descriptor with `content.project.install_skill`. Then the app's own skill takes over.
`create_app` is the legacy name of `new_project` (`canonical_kind()`); its runs: `references/create-app.md`. A deploy:
`references/deploy-realities.md`. Five lessons live in those two files: **persist minted keys to two places; never blind-retry `create_app`;
`--update-secrets`, never `--set-secrets`; source-green is not installed-green; the grown deployable lives on
the code book, not in this repo.**

## Known issue — a book in a namespace that was just created fails at step 5c

Until archivist #1448 (the fix designed in #1445) is deployed on the tenant's toolbox: `create_book` into a namespace made by `create_namespace` can answer
**502 `NodeDoesNotExistInChannelActantSet`** at step 5c. `create_namespace` seats nobody but the requester, and
`create_book` then writes the namespace's own book as the custodian, which is not an actant of it. **The book
itself may already exist.** The console's "do not blind-retry" text is its stock message about seats, which this is not.
**What to do:** file no second ask and do not reconcile by hand. Tell the person the book was most likely made and
the namespace record is pending; once the fix is deployed they **approve the same request again** (the re-drive
adopts the registered book; first confirm by one ledger read that it is registered).
Even after the fix, `create_book` is refused, before any book is made, when the custodian hand is not the namespace's
configurator, or when the namespace is sealed and no PERSON approved that very request (`sealed_namespace_ok`, set by
a console where a person approves one request by hand; never by a standing rule).
**Delete this section when the fix is confirmed deployed everywhere.**

## Updating an app

> **Designed, not built** (app store design §12): `builds/` does not exist yet; promise no rollback.

Source stays in kilai; the build (`build.yobj`, SBOM, run recipe) is filed under
`builds/<channel>/<YYYY-MM>/<DD>/<version>/` with `builds/current/<channel>.yobj` pointing at the live one, so any
installed version can run again from the archive alone. An update follows `arann upgrade`'s shape, per app:
**check → plan → apply → verify → rollback**. Check and plan are read-only; **apply is the person's yes**; a
release that asks for more seats stops until they review the table; a data migration is refused in v1; rollback
refuses across a `data_schema.version` change. For the person's own fork: edit in the code book with kilai, show
the diff, deploy on their yes. Never turn on automatic updates, never pass `--allow-unverified`, unless they say so in those words.

## What an agent must not do

You build the app's *design and code*; these stay with the person and the custodian:

1. **Create a namespace**, or ask the person to bypass the approval. Draft the ask; they file it.
2. **Seat anyone**, or add an actant, listener or address (do not "just add the seat" to get past the known issue).
3. **Sign**, push a batch, or register keys on your own; never sign a sudo call (a chain runtime upgrade is the
   person's sudo act). Stage, show, and push on the person's word.
4. **Read, print or copy key material**: a vault, a keyring, a mnemonic, a grant, `join-keys.json`, a runtime key.
   Never type a recovery phrase anywhere.
5. **Approve** a request, click Allow on a permission prompt, or enter an authenticator code.
6. **Deploy**, rotate a secret, or ask for a runtime upgrade on the person's behalf. Name the GCP target and cost; wait for their yes.
7. **Blind-retry** a failed chain action. Read the state back first.
8. **File a second ask** for a book that may already exist.

If a step needs one of these, stop, say which, and hand the person the exact words or page.

## The checklist (an app is DONE when 1–4 exist; 5 is shared plumbing)

1. Named + the SKL/SRV/APP/PLAT-n row taken; **code book at `kilai/<owner>/<app>`, data namespace chosen, asks filed in order** (section 0).
2. Book type designed schema-first (yettagam-software-design); growing folders sharded.
3. Ingest chosen and written (drain filer, real-time path, or both) + tests.
4. Skill authored (house style) + the surface × role matrix; installable via `install_skill`.
5. Wire kit, only if the wire shape is new; mobile kit in the iOS repo.
6. Registered: card → `OFFICIAL_CATALOG` → seed; platform-plan row; hygiene gate green.
7. **Connection config allocated (with the custodian).** An install = artifact + config pinning the ONE index+media
   endpoint the instance binds to + its book coordinates + keys; `mnem-archivist-operator` allocates it
   (`docs/mnem-application-pattern.md` → "The connection config").
8. **Content-store prefix granted + tier decided (deployed runtime).** Tier-1: `ops/provision-content-plane.sh grant
   <app> <sa>`, `install_app(content_store_ref=…)`, `--service-account` on the deploy
   (`docs/content-plane-simplification.md §4`); without a prefix SA it stays tier-2. Public content: decide
   visibility before the first public byte (gate the public mirror on the anchored marking).

## Worked example: loops (PLAT-2), the shape only

A real-time + multi-surface app (kodi is the drain-filer archetype). Kept as the *shape* of a worked example;
its skill and `apps/` code are gone from this repo (design Q4: replace it after a real second app is built here).

Layers: 1 **loops**, PLAT-2 (a public directory of channels) · 2 `content.stream`: `stream` + `stream_session`,
YFF-3 date shard · 3 REAL-TIME via the media-server stream namespace, the drain filer only finalizes the session ·
4 matrix web-watch, desktop-watch, desktop-run in v1 · 5 StreamKit (ffmpeg capture + segment-push protocol).

What loops added to the pattern: **Layer 3 is two-sided**, **Layer 4 is a surface × role matrix**, and **Layer 5
ships an app kit** when the wire shape is new. Fold future apps' new needs back here the same way.
