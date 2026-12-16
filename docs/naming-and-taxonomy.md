# Naming & taxonomy — projects, outcomes, audiences, platforms

Status: **proposed** (plan of record once merged). Scope: mnem-archivist, mnem-cloud, studio, the
app skills. Origin: operator design session 2026-07-18, grounded in code audits of the principal
book, the request book + directory, the custodian console, the janitor, and every app-keyed
construct in both repos. Companion docs: `mnem-application-pattern.md` (the five layers),
`identity-and-inventory.md` (the principal book), mnem-cloud `docs/tenant-provisioning-loop.md`.

The problem this solves: the system has grown equivalents of GitHub, Google Drive, Datastore, and
App Engine, and the words *app / application / service / project / session* were carrying several
meanings each. This doc fixes the vocabulary, maps it onto what already exists (most of it does),
and defines the refactor — **no working around design drift; the names change at the source.**

Two root decisions:

1. **PROJECT is the general unit of directed work, and software is one outcome among many.** A
   project may produce an application — or an animated film, a photo book, a site. This
   PROMOTES `content/project.py`'s existing outcome-agnostic concept ("every book is a project
   run toward a north star") instead of narrowing it.
2. **The audience is part of the archive.** Self-publication (hold your own audience) and
   platform distribution (reach audiences already seeking) are the same machinery with
   different *venues* — and however a relationship is formed, it **settles in the creator's
   books**, not the platform's database. The endpoint of the design is an economy of projects
   and their releases, with archives as both studios and stores.

---

## 1. The two axes (not a list of kinds)

Everything is placed by two orthogonal axes:

- **Artifact** — what a thing *is*: a **codebook** (versioned code; kilai git-over-books) or a
  **treebook/databook** (content/state; file folders or typed yObj collections — `TreeBook` is
  literally the class every book already is; a codebook is a treebook under kilai management).
  Books are distinguished by *taxonomy*, never by a new category.
- **Binding** — how a running thing *binds to data*: **unbound** (binds at launch; borrows the
  session's capability) or **bound** (a standing instance that owns state + an endpoint + keys).

**The one decision rule: who owns the data?** If the user points it at data → *application*. If
it owns its databook(s) + endpoint + keys → *service*. There is no third case.

The familiar equivalents are **views over these axes**, not categories:

| equivalent | what it is here | console surface |
|---|---|---|
| GitHub | codebook (kilai) | Books → History / PRs (exists) |
| Google Drive | treebook, file taxonomy | Books → Folders (exists) |
| Datastore | treebook, typed yObjs | Books → Database (exists) |
| App Engine | services (runtime records) | **Console → Services (new — the one missing surface)** |

## 2. The kinds

### PROJECT — directed work toward an outcome (the general unit)

A project is a **growing body of work aimed at an outcome**: *make an animated film*, *build a
photo timeline app*, *publish a family history*. It is not a dev unit — a software project is
one species.

- **Identity**: `project_id` (authored slug, today `app_id`) + `project_uuid` (derived
  `uuid5(namespace, seed)`, today `app_uuid`). The derived-uuid scheme is kept — deterministic,
  supersede-able, no id registry. ⚠ **Continuity**: the uuid5 seed string is
  `"application:{id}"` today; changing it changes every derived uuid. Legacy records keep the
  legacy seed; new records use `"project:{id}"`; readers accept both during migration.
- **Books under it**: N books via registrations (`book_registration` already supports this).
  The **primary book's taxonomy follows the outcome** — a codebook for software, a treebook for
  a film (storyboards/footage/cuts) — and projects mix freely (`purpose` is an open string:
  `code`, `data`, `footage`, `storyboards`, `drafts`, …).
- **Lifecycle** (the existing `project_state`, promoted): **forming → active → complete →
  preserved**, with north star + milestones. **The outcome crystallizes in `forming`** —
  "undecided" is legal; deciding the outcome is what forming is for. The declared outcome then
  determines which *applications* the catalog offers to work on it.
- **Outcome = MODE × GENRE.** The classifier is *how the outcome reaches its consumer* — a
  small, **closed** set of consumption modes — while genre stays **open** metadata:

  | mode (closed) | the consumer… | examples (genre, open) |
  |---|---|---|
  | **install** | runs it on *their own* data | applications, skills |
  | **deploy** | gets standing compute run *for* them | services, chains, archives, sites |
  | **acquire** | gets sealed access to view/listen/read | films, albums, books, podcasts, datasets |
  | **fork** | seeds their *own* project from it | templates, starter kits |

  **Exposure is orthogonal, not a mode**: any deployed service may be exposed at a domain
  (`expose_service`). A *website* = a content-serving service + a domain. A *publication* = a
  release flowing into that deployed site (an update — the rebuilder/`auto_deploy` pattern
  generalized from code to content) **or** an acquirable work in the media store — a
  *distribution choice*, not a kind. ("Publication" was a genre masquerading as a kind.)
  The stress test — chain (deploy: we stood one up as a project outcome), archive (deploy),
  skill (install), dataset (acquire or open-listed), template (fork), physical works
  (tracked, not digitally delivered) — needed no fifth mode.
- **Process is preserved, not just product**: a `complete` project keeps its working materials
  (storyboards, drafts, decisions) alongside the release — provenance of the outcome includes
  the whole project. This is the archive's differentiator over GitHub/Drive.
- A project owns **no runtime** and **no release** — those are downstream artifacts that
  *reference* it. Work-directedness is **opt-in**: system books (request, principal, messages)
  are not projects.
- **A project sits under a namespace** (docs/entities-and-namespace-projects-plan.md): `new_project`
  and `create_book` carry `params.namespace` (the parent path), accepted from NS1a and required from
  NS1b; namespaces themselves are made with the `create_namespace` request kind.

### RELEASE — a versioned, signed snapshot of a project (outcome-agnostic)

A release is a **kuri-pinned, publisher-signed snapshot** of a project's work at a version.
Content-addressing doesn't care what the bytes are — an app package, a film cut, an album, a
site version are the *same mechanism*: tamper-proof, pinnable, verifiable by kuri. (Net-new —
no release object exists today; the closest act is mainnet URL-freezing.)

**A release record lives IN the project's primary book** (at a known path, like a git tag —
kilai refs are the precedent), so mirrors and installers verify it *in-book*; the publisher's
**listing** (§3) points at it. Species: application (install) · service (deploy) · media /
site version (acquire / site-update).

### APPLICATION — the installable software package (one outcome species)

- **Still just code.** An application never owns a databook. Its manifest **declares the book
  *and project types* it operates on** (yType taxonomies — "works on: image books", "works on:
  film projects"), never instances. General-purpose vs specialized is only *declaration
  breadth* (a photo editor declares `image/*`; kodi declares timeline books; a storyboard tool
  declares film projects) — same mechanism.
- At **launch** it binds: session picks backend + a book/project the operator has capability
  on. The app borrows the session's capability; it can never expand it. Book integrity comes
  from filer/schema validation at ingest — books never trust apps.
- **Applications operate on projects — and the tooling is self-hosting**: apps are skills (the
  app pattern), so `mnem-application-creator` is itself an application whose declared type
  support is *software projects*; a storyboard tool is an application for *media projects*.

### SERVICE — a deployed instance

- A running instance: codebook (via a release or a project head) + **owned** databook(s) +
  endpoint + identity/keys + billing meter. Today's `app_runtime` **is** this record (per-env:
  code_book read-only, data_books, host, status, `trusted_publishers`) — renamed, plus:
- **`runtime_class: cloudrun | vm` facet** (a facet, not a folder, per doctrine):
  - `vm` (today: only the chain node) → **janitor required** — instances stop/start on billing
    suspend, plus the idle-pause/dynamic chain lifecycle. Two policies, one record.
  - `cloudrun` (everything else) → scale-to-zero; no idle janitor; on suspend, the existing
    `--no-traffic --min-instances=0`.
- The **resident session service** (custodian-session, one per tenant) is recorded as a service
  like any other. The janitor's per-tenant service list is **read from these records** (the
  principal book is the registry), keyed by runtime_class — closing the gap `janitor.py` left
  open.

### SESSION — ephemeral context (cloud or studio)

- Owns **nothing standing**. Rule: *books record existence; logs record occurrence; billing
  records consumption; content books record what you choose to keep.* Ephemeral sessions are
  never recorded.
- **Resumability**: a session earns exactly one small `session` checkpoint record — in the
  **operator's own principal book** (like `decision_policy`; portability: studio and cloud both
  read it) — only when it must survive (enters `waiting` on user input, or explicit save).
  Shape: `{uuid, status: active|waiting|closed, surface, binding, transcript{ypath,kuri,as_of},
  waiting_on, resume{small cursor}}`. **One leaf, overwritten** (like whoami), never per-turn
  appends; transcripts stay in `conversations/`; `closed` is a prunable tombstone.
- The payoff: a `waiting` cloud session's compute **dies** (scale to zero) and rehydrates from
  the checkpoint — waiting costs one yObj, not an idle instance.

## 3. Audience — listings, venues, relationships

The audience layer adds **exactly three primitives** on the existing stack (principal · book ·
project · release · request · session):

1. **LISTING** — a thing made discoverable: `{referent: release | content | event, publisher,
   terms (license/price), venues[]}`. A *post* is a listing whose referent is content (no
   formal release); an *event* is a listing with time + place + RSVP. They compose — no new
   kinds. Listings live in the **publisher's principal book**.
2. **VENUE** — where listings meet audience — and it is a **composition, not a new record**:
   an operating *service* (runtime record) + a *catalog book* of placed listings (the existing
   appstore-card pattern) + a *curation policy* (the decision_policy pattern reused venue-side).
   `{operator, shape: catalog | storefront | directory | feed | channel | search}`. **Owned
   venues** (your domain/site, your channels, your rosters, permalinks/QRs, direct invitation)
   and **platform venues** are the same primitive with a different operator.
3. **RELATIONSHIP** — the audience edge: follow · member · purchase · rsvp · grant · seat. A
   **conceptual** primitive realized almost entirely by **existing records**: member =
   `operator_seat`; access/purchase = the on-chain **listener grant + sealed content key**
   (and the **receipt is the request record** that granted it — the request book is already
   the audit trail); follow = `watch_subscription` widened with a `watcher_kind:
   agent | principal` **facet**; rsvp = a deposit into the event's book via the generic
   ingress (the intake/post-office lane pattern).

**The settlement rule** (the design's spine): *discovery belongs to the venue; the relationship
belongs to the creator.* However someone finds you — store, feed, directory — the resulting
record settles in **your** archive's books, delivered by the venue through **your ingress**.
The platform keeps only what it needs to operate the venue. "Hold your own audience" therefore
holds even for platform-distributed work — the funnel *platform audience → owned audience* is a
first-class flow, not a growth hack.

**Audience is a VIEW, not a store**: the console's (eventual) Audience surface reads your
seats/subscriptions/grants — exactly as "inventory" is the infra-view of the principal book. No
new folder.

**Methods of audience gathering**, mapped (most primitives already exist):

| method | mechanism | status |
|---|---|---|
| come to me | domains + sites; stable permalinks/QRs | ✓ exists |
| I bring you | messenger invites (roster policy); **intake** join-packets — the stranger-conversion front door | ✓ exists |
| you follow me | `watch_subscription` + `watcher_kind` facet; newsletter = messenger broadcast over the roster | facet net-new |
| you seek by category | directory cards (`book_summary`) lifted platform-wide | lift net-new |
| ambient discovery | feed venues over listings (kodi is the personal timeline precedent) | venue net-new |
| tune in | channels / stream infra | ✓ exists |
| carried by others | third-party re-listing (`origin: third_party` anticipated), embeds via permalinks | partial |
| events (the Luma composite) | listing + time + RSVP; private = invitation venue, public = directory too — same object, venue choice | flow net-new |

**The two loops that make platforms work:** *conversion* (audience → creator: every principal
is one "Begin an archive" from creating; each venue carries its native affordance — store →
**fork** (built), media → **remix** (license-gated), events → attend → host, feed → post) and
*retention* (feeds are the habitual check-in; directories/stores capture episodic intent;
**follows pull, digests push** via messenger). Creators arrive carrying owned audiences; venues
convert browsers into creators; relationships settling creator-side means the platform competes
on discovery quality, not hostage audiences.

## 4. The graduation lifecycle (as request kinds)

```
project (books, growing — kilai commits, pull_request, milestones)
   │ release_project — cut a kuri-pinned signed release (any outcome)
   ├─ mode install → app store: publish / install / update
   ├─ mode deploy  → deploy_service (+ expose_service adds a domain;
   │                 site updates = releases flowing into the running service)
   ├─ mode acquire → media store / channels: publish / acquire
   └─ mode fork    → template listings: publish / fork
```

Request-kind mapping (all changes **additive** to the closed enum; old kinds deprecate):

| today | becomes | nature |
|---|---|---|
| `create_app` | `new_project` | rename **+ widened semantics**: outcome-agnostic; today's fork-a-template flow is the *software specialization* |
| — | `release_project` | **net-new** (cut a signed, kuri-pinned release; params carry mode + genre) |
| `run_service` | `deploy_service` | rename (first instantiation) |
| `deploy` | `deploy` (unchanged) | the CI redeploy cycle — a *different act*, kept distinct |
| `publish_application` (today = run_service + CNAME) | `expose_service` | rename — retires the old name |
| — | `publish_release` | **net-new**: place a release's listing in one or more **venues** (`venues[]` param) |
| — | `install_application` | **net-new**: pull an app from a store (read-only) |
| — | `acquire_release` | **net-new**: acquire media (listener grant + sealed key / replica) |
| — | `update_application` | **net-new**: pull an upstream app update |
| — | `rsvp` (candidate) | **net-new**: attend an event listing (may ride the ingress instead of a kind) |
| `stop_service` / `resume_service` | unchanged | |

⚠ **Naming safety**: `publish_application` is NOT re-minted with a new meaning — the venue push
is `publish_release` for every mode. Never both meanings live at once.

## 5. Distribution & the platforms

**One substrate, many storefronts.** listing → release → kuri verification → credit settlement
is shared; venues differ by *shape* (how the audience browses), and stores differ by *mode*:

| mode | publish → venue | acquire verb | delivery / enforcement |
|---|---|---|---|
| install | app-store listing + codebook | **install** (read-only kilai mirror) | runtime executes the code book read-only; `trusted_publishers` |
| acquire | media-store listing + media book | **acquire** (listener grant + sealed key / replica) | the media gateway — sealed keys + listener seats *are* the access control |
| fork | template listing | **fork** | new local project, upstream as ancestor |
| deploy | blueprint listing (app store) | **deploy** | tenant Cloud Run / VM |

Three relationships an archive has to a listing — **independent concerns, tracked and displayed
independently**: **released** (mine, local; I cut releases) · **published** (mine, in venues;
updates **push** from my books) · **installed / acquired** (someone else's; **read-only,
chain-ACL-enforced**; updates **pull**, request-gated; **fork/remix** is the escape hatch,
license-governed for media). Updates ride governance (`update_application` under a leashed
`decision_policy`, else human-gated). Settlement may be **paid** — the credit ledger / MAI /
Stripe rails exist. **mnem.com is publisher #0** — its first-party apps and media publish from
its own archive through the same flow.

**The platform catalog** (each captures a different visit-intent — that's why they're distinct):

| # | platform | venue shape | visit-intent | domain | foundation |
|---|---|---|---|---|---|
| 1 | **App Store** | catalog | "I need a tool" | install/fork releases (apps, skills, templates, blueprints) | store service + cards + fork flow ✓ |
| 2 | **Media Store** | storefront | "I want a work" | acquire releases (films, albums, books, datasets) | media gateway, sealed keys, credit rails ✓; storefront net-new |
| 3 | **mnemstream** *(working name)* | channel + on-demand | lean-back / "tune in"; live + streamed media | streaming | the existing stream server + mirror (the "mnem TV" infra); whether *mnem TV* survives as its programmed-channels layer is an open naming call |
| 4 | **mnemloops** | feed | ambient, habitual scroll | **short / looping media** | loops platform groundwork; feed venue net-new |
| 5 | **The Timeline** | feed | "what's new from who I follow" | posts + releases from followed archives | kodi (personal timeline) ✓; the aggregated public feed net-new |
| 6 | **Events** | directory | calendar intent, "what's on" (the Luma shape) | events + RSVP | messenger invites ✓, intake conversion ✓; directory + RSVP net-new |
| 7 | **Archive Directory** | directory | "find creators/archives about X" | the archives themselves | `book_summary` cards ✓, lifted cross-archive |
| 8 | **Search** | search | query intent | everything public | net-new view over all listings/cards |

**Venues are franchisable**: a venue is `{operator, shape, policy, settlement}` and venue
software is itself a project → release, so **any archive can operate one** (a label's media
store, a festival's events directory) — installed from the App Store like anything else. The
store-card `kind` enum already contains `"platform"`; PLAT-n ids exist. mnem.com operates the
flagship instances; the platform layer itself is distributable.

## 6. Discovery — catalog vs content

- **Tier 1, the catalog (universal)**: the custodian's index serves a card for every *listed*
  book to every operator — name, taxonomy, description, and the permissions *you* hold
  (computed from chain ACL). Metadata only. Generalizes the request book's `directory/`.
- **Tier 2, the content (gated)**: reads stay behind the per-book listener/actant ACL.
- **Request-to-unlock**: a locked card files the existing `grant_read` / `grant_write`.
- Cards carry **no ACL data** (unchanged). One schema addition: optional **`taxonomy`** on
  `book_summary` so pickers can filter. **Visibility**: listed | unlisted (no card) | system.
- One catalog, three consumers: Studio pickers, console Books, agent discovery.

## 7. The console

- **Books** — holdings (Folders / Database / History / PRs — built). Projects surface here as
  their books + the project overlay (mode, north star).
- **Services** — the **one new surface**: runtime records via the gateway (name, runtime_class,
  live health, per-class controls; the chain's always-on|dynamic toggle; the resident session
  service listed). Health = live gateway probes; the book holds latest-state only.
- **Apps / Store — three independent lists**: *Installed & acquired* · *Released* ·
  *Published*.
- **Audience** *(later)* — rosters (members, followers, purchasers, guests) read from **your
  own books** (the settlement rule made visible).
- No per-session rows anywhere; sessions are activity.

## 8. Identifier & record refactor map

| today | becomes | where |
|---|---|---|
| `application` record (`app_registry.py`) | **`project`** record (+ mode×genre + promoted lifecycle) | archivist |
| store card `application` (`appstore.py`) | **`listing`** (typed by mode; gains `venues[]`, terms) — **reconcile with the existing `product` record** (brand/naming overlap) | archivist — splits the double-claimed `/ytypes/application/` |
| `book_registration.app_id/app_uuid` | `project_id` / `project_uuid` | archivist |
| `content/project.py` `project_state` | **promoted into the `project` record** | archivist |
| `app_runtime` | **`service`** runtime record (+ `runtime_class`, `origin`, upstream ref) | archivist |
| `app_role` / `whoami.applications[]` | `project_role` / `whoami.projects[]` (additive; studio migrates, then deprecate) | archivist + studio |
| `watch_subscription` | + `watcher_kind: agent \| principal` facet (human follow) | archivist |
| — | **`release`** record — **in the project's primary book** (git-tag analog) | archivist, net-new |
| — | **`session`** checkpoint record (operator's book) | archivist, net-new |
| — | `follow` / `rsvp` **filers** on the generic ingress (venue hand-off lanes) | archivist, net-new |
| `AppRecord` / `StoreCard` (`gateway.py`) | `Project` / `Listing` (additive routes; old deprecate) | mnem-cloud |
| console `Apps.tsx`/`Store.tsx` | three-list Apps + mode-typed venues | mnem-cloud |
| gateway `/v1/apps` | `/v1/projects` (+ alias during migration) | mnem-cloud |

## 9. Foundation impact (the audit)

Does the audience/platform layer require foundation-level changes? **No — it is additive at the
book-local layer.** Verified against the principal-book, request-book, and chain audits:

**UNCHANGED:**
- The **7 closed infra folders** (principals/addresses/devices/services/locations/storage/
  credentials) — nothing new enters them.
- The **chain**: no pallet changes. Listener/actant ACL already enforces read-only installs and
  acquired access; payments ride credits/`grant_balance`; releases verify by kuri.
- The **request-book mechanics**: statuses, sharding, ingress, decision_policy — reused as-is
  (curation = decision_policy venue-side; receipts = the existing request trail).
- **whoami mechanism**, the generic-ingress/filer architecture, the anchor/commit model.

**ADDITIVE:**
- *Renames* (already planned): `application`→`project`, card→`listing`, `app_runtime`→`service`.
- *Net-new book-local record types*: `release` (in the project's book), `listing` (publisher's
  principal book), `session` (operator's book). Each follows the established
  `define_/file_/list_` pattern with strict validation.
- *Facets*: `service.runtime_class`, `watch_subscription.watcher_kind`, `listing.venues[]`.
- *New ingress filers*: `follow`, `rsvp` — the venue → creator hand-off lanes (the intake/
  post-office deposit pattern, reused).
- *New request kinds* (§4) — additive to the closed enum, as always.
- *Views, not stores*: Audience (over existing relationship records), the platform venues
  (services + catalog books + policy — compositions of existing primitives).

**Verdict**: the foundation holds. The three elegant confirmations — *receipts are the request
trail* (no receipt store), *audience is a view* (no audience store), *a venue is a composition*
(no venue record) — are what keep this layer from bloating the principal book.

## 9b. Schema governance — book-local vs global (the YIP boundary)

Every yType lives on one side of a line, and the side decides whether a change needs a **YIP**
(Yettagam Improvement Proposal, `yettagam-yip-governance`) — a YIP governs ONLY the **global
yettagam schema** (`services/content/content/schemas/yettagam/index.json`, the meta-schema, the
yObj template). Book-local types (defined per-book in `/.ytypes/` via the define/file/list trio)
need **no YIP**.

- **Book-local (no YIP)** — internal infra/ownership/state records: `project` (ownership),
  `service` runtime records, `cloudrun_service`, `session` checkpoint, `project_state`, the
  request book's governance kinds, directory cards. Phases 1–4 correctly built ALL the new
  types book-local (the code dogfoods this — `project.py`: *"defined per-book in `/.ytypes/`, not
  in the global schema"*). No YIP was warranted and none was pushed. This is the default.
- **Global (YIP-governed)** — shapes that must **interoperate ACROSS archive boundaries**. The
  distribution/platform layer (§4–§5) creates exactly this need: an archive installs/acquires a
  release from *another* archive, and an app declares the content types it operates on across the
  ecosystem. Book-local would fragment the ecosystem here.

**The rule**: a type graduates from book-local to global (via a YIP) when a *second archive* must
understand it. Strong candidates, to decide **before Phase 5**:
- **`listing`** and **`release`** — the cross-archive store trades in these; a per-archive shape
  can't be listed/verified/installed elsewhere.
- **App-declared content types** (`image`, `timeline`, a film-project shape, …) — an app that
  declares "works on image books" only composes if `image` is a shared global type. These are the
  clearest YIP cases: interop is what yettagam.net exists to standardize.
- Possibly the audience **`relationship`** edges if they settle cross-archive.

**Process** (per `yettagam-yip-governance`): PR → Final → deploy → re-mirror into
`schemas/yettagam/index.json` and the consuming apps. This is a **prerequisite to Phase 5**, so
the platform/store surfaces are built on versioned shared types, not book-local shapes that drift.
Keep everything else book-local — promote only what crosses the boundary.

## 10. Collisions, resolved deliberately

1. **"project" vs GCP project**: `GcpProject`, `<tenant-project>`, `MNEM_PROJECT` stay (internal,
   namespaced). **All user-facing copy changes**: "project: <tenant-project>" → "**cloud project**:
   <tenant-project>". The unqualified word *project* is reserved for the work unit.
2. **`content/project.py` (`project_state`)**: **promoted**, not narrowed (§2).
3. **`/ytypes/application/` double-claim**: split into `project` vs `listing` (§8).
4. **`publish_application` meaning change**: avoided — the venue push is `publish_release`; the
   old kind renames to `expose_service` and is never re-minted.
5. **`product` vs `listing`**: the existing `product` record (brand/naming, mnem-domains)
   overlaps the new listing — reconcile in Phase 1 (likely: product = the *name*, listing = the
   *offer*; a listing references a product).

## 11. Doctrine (adopted from the principal book, unchanged)

- **The one test**: does it help *run or hold* the archive, or is it something the archive is
  *about*? Inventory stays pure.
- **Facets, not folders**; **closed modes, open genres**; closed additive enums; strict
  validation + `reject_unmapped_ytype` + `catalogued_once`.
- **Existence vs occurrence**: books record existence and configuration; logs record
  occurrence; billing records consumption; content books record what you choose to keep.

## 12. Migration plan

Phase 0 — this doc merges as the plan of record.
Phase 1 — **archivist records + kinds** (additive): `project`/`listing`/`release`/`session`
  types; `watcher_kind` facet; `follow`/`rsvp` filers; new request kinds; uuid5 seed
  continuity; compat readers; `product`↔`listing` reconciliation. Tests per change.
Phase 2 — **mnem-cloud**: contracts (`Project`/`Listing`, `/v1/projects`), store service
  (mode-typed listings), console (Services surface; three-list Apps; "cloud project" copy),
  janitor reads runtime records + `vm` branch.
Phase 3 — **studio + skills**: whoami `projects[]`, studio types, the app skills; store docs.
Phase 4 — deprecations removed: old kinds drained, `applications[]` dropped, legacy-seed
  reader retired.
Phase 4.5 (**prerequisite to Phase 5**) — **YIP triage** (§9b): promote the cross-archive interop
  types to the global yettagam schema via `yettagam-yip-governance` — `listing`, `release`, and the
  app-declared content types — keeping internal records book-local. Platforms build on the
  YIP'd shared types, not book-local shapes.
Phase 5 — **platforms**: the venue services from §5's catalog, flagship instances by
  publisher #0 — sequenced by visit-intent value (App Store and the Timeline first; mnemstream/
  mnemloops as the media pipeline matures; Events + Directory + Search as listings accumulate).

**Coordination**: Phases 1–2 start only after the in-flight tenant-services and explorer
workstreams land — no refactor under their feet.

## 13. Open questions

- **mnemstream naming**: does *mnem TV* survive as mnemstream's programmed-channels layer, or
  retire? (mnemloops = short/looping is settled.)
- **Licensing vocabulary** for media listings (remix/fork rights, pricing) — minimal v1 set?
- **Paid acquisitions**: settlement flow store ↔ credit ledger (platform-mediated vs
  archive-to-archive) — rails exist, flow needs design.
- **Follow consent**: does a creator's ingress accept follows keylessly (intake-style) or by
  roster policy (messenger-style)? Per-archive policy, probably — needs a default.
- Where do per-app *settings* live (session checkpoint vs the operator's principal book)?
- Explorer precedent: "archive-native apps" (code rides the archive's shared codebook — no own
  project) — a named pattern, or an exception?
- Release signing for publisher #0 (which key signs mnem.com's first-party releases?).
- **YIP triage details** (§9b / Phase 4.5): the exact global-type set + versions to publish — is
  `listing`/`release` v1 minimal enough to standardize now, or do they stabilize through the first
  platform builds first? (Resolved in principle: interop types graduate; the *timing* is the open bit.)
