# The mnem application pattern — apps are SKILLS, installed as workspaces inside mnem

**Status: DESIGN v2 (2026-07-04).** The operator's product model, refined: **mnem is the one
installed piece of software** — the platform app. Applications like **kodi** (the Timeline) are not
separate installs; they are **skill-shaped workspaces** installed *from the app store inside mnem*.
`kodi.mnem.com` is an **informational page only** — it explains the app and points you into mnem;
the install happens in-app. Once installed, the app is **invoked in chat** — it is a skill — and it
is **multi-instance**: kodi creates *timelines*, plural, one book per purpose, not one hardwired
timeline.

The rule: *an application is a skill over a book type, packaged as a workspace.* The deployment
already has every primitive — taxonomy, book-local yTypes, filers, the generic ingress, and
crucially **skills installed into books** (`content.project.install_skill` files a skill yObj into a
book; the `agent` schema declares how it runs). The pattern is those primitives plus a product
layer: a name, an info page, an in-store listing, and one enrollment.

> **This pattern in the naming taxonomy (`docs/naming-and-taxonomy.md` §2/§4/§5).** An application is one
> **project** outcome. A **project** is the general unit of directed work; its outcome is classified by
> **MODE × GENRE** — a closed set of consumption modes (**install** · **deploy** · **acquire** · **fork**)
> crossed with open genre metadata. A software application sits in **install** (*code the consumer runs on
> their own data*); its deployed, data-owning counterpart is a **service** (**deploy**). Two derived kinds
> complete the picture and recur below: a **release** is a project's kuri-pinned, publisher-signed snapshot
> (in the project's primary book — the git-tag analog), and a **listing** is the discoverable offer that
> points at a release in one or more venues. So "the in-store listing" here is precisely a *listing → release
> → project*. During the Phase-3/4 migration the graduated request kinds (`new_project`, `deploy_service`,
> `expose_service`, `release_project`, …) are additive; live code symbols (`app_runtime`, `install_app`, the
> `application`/`app_runtime` records) keep their names until Phase 4 renames the code.

## The five layers of an application

| layer | what it is | kodi (the timeline) |
|---|---|---|
| **1 · Name + info page** | a short product name and `<app>.mnem.com` — INFORMATIONAL only (what it is, screenshots, docs, "open in mnem"). No downloads here. | **kodi** · kodi.mnem.com |
| **2 · Book type** | the server-side substance: folder taxonomy, book-local yTypes, the app's registries. One book **per instance** the user creates. | timeline books — YFF-n shard styles, MP-n metadata policies, `timeline_post`/`timeline_manifest` |
| **3 · Filer** | the app's drain-time write strategy in `content.inbox.FILERS`, reached through the ONE generic ingress (`POST /books/{book}/ingest`) | `filer="timeline"` |
| **4 · Skill + workspace** | the app's EXECUTABLE form: a skill invoked in chat (create/drive/read instances) + the workspace UI mnem renders for it. Installed from the **in-mnem app store**; the skill yObj is filed into the user's book (`install_skill`) so what's installed is part of the archive. | the kodi skill: "start a timeline for X" → new timeline book; "post these to my travel timeline"; the timeline workspace view |
| **5 · Wire kit** | the shared client core the mnem platform app uses for the app's ingest (canonical JSON, R3 signing, outbox) — per-app only if the wire shape is app-specific | `MnemTimelineKit` (repo `mnemproject/mnem-timeline-ios` — becomes the kit consumed by the mnem app; the share sheet target is **mnem**, kodi handles photos inside) |

An app is DONE only when 1–4 exist (5 is shared plumbing). Layers 2–3 live in mnem-archivist;
layer 4's skill lives with the suite's skills and is *also* filed into the book on install.

## The connection config — one endpoint per app, many books per endpoint

**An installed app (or service) is an artifact PLUS a config, and the config pins its connection.** The
config declares the **index API endpoint** (and media endpoint) the app is allocated to, its book
coordinates, and the keys/capability it presents. Installation is therefore *"the app/service + its
configs, set up WITH the custodian"* — the custodian **allocates** the endpoint; you don't ship an app that
guesses where to connect.

- **Binding is many-to-one; hosting is one-to-many.** A custodian may run several index+media servers, but
  **each app binds to exactly ONE** index+media endpoint (its config), and **each index+media hosts MANY**
  books/channels. So apps → endpoint is many-to-one, endpoint → books is one-to-many. Adding an app is a new
  config against an existing endpoint, not a new server.

- **This is how the master-data / one-master-index invariant is ENFORCED — at the config layer.** Because
  the endpoint is config, and **the same config is used whether the app is run or accessed locally or in the
  cloud**, every writer/reader of a book resolves the SAME authoritative index for its channels. There is no
  "local index vs cloud index" divergence to reconcile — the configured endpoint IS the master. (The
  canonical invariant "one master index per channel; cloud-hosted ⇒ the cloud is master" stops being a
  discipline you hope every tool follows and becomes a property of the config.) A local run is not a
  different deployment; it is the same app pointed — by the same config — at the same endpoints.

- **Custodian tracks sharing, proposes scaling later.** The default is SHARED: one index + one media server +
  one object-store bucket serving many apps/books (e.g. the content store and the stream mirror both on the
  one bucket, one media server fronting every book by kuri + capability). The custodian **follows how many
  services share each media server and each GCS bucket** and **proposes to scale out** (additional
  index/media pairs, additional buckets) only when load demands it. Because both the index (replay the
  chain) and the content store (replicate by kuri) rebuild from chain truth, moving a book/channel to
  another server is a **hosting change, not an architecture change** — readers rediscover the host via the
  on-chain `NodeInfoMap`, and the app's config is repointed. Start shared; split on evidence.

> Provisioning an app instance is thus a custodian act (allocate the endpoint + book + keys → hand back the
> config), which is why book/app creation routes through the request book when the user isn't the custodian.
> `mnem-archivist-operator` owns endpoint allocation + the sharing/scaling call; `mnem-application-creator`
> treats the config (endpoint binding) as part of every install.

## Apps are skills — invoked in chat, multi-instance

- **Invocation is conversational.** Installing kodi gives the mnem chat a new capability: *"start a
  timeline for our renovation, monthly, no location data"* → the skill walks the registries (YFF by
  expected frequency, MP by the user's metadata stance), creates a NEW timeline book, files its
  manifest. *"Post these three photos to my travel timeline"* → routes to that instance's book.
- **Multi-instance by design.** An app instance = a book. kodi manages N timelines (personal,
  travel, studio, a project's build log), each its own book, own YFF/MP choices, own ACL — so a
  timeline can later be shared (listeners) without exposing the others.
- **Install = a book record, not just a client state.** Installing an app files its skill yObj
  (`install_skill`: name, entrypoint, role) — the archive itself records what tooling operates on
  it. Uninstall/upgrade is a new skill yObj version. The in-store listing is the distribution
  surface; the book is the truth of what's installed.
- **The share sheet stays mnem's.** iOS surfaces one share target — **mnem**; inside, the platform
  routes by content type + installed apps (photos → kodi asks which timeline). One app-extension
  registration, N apps.

## APP-n — the application registry

Registered by number (the YFF-n / MP-n move) so there is one list to reference and keep honest:

| id | name | info page | book type | filer | skill | status |
|---|---|---|---|---|---|---|
| **APP-1** | **kodi** | kodi.mnem.com | timeline | `timeline` | kodi (timeline flows; today: mnem-archivist-file §Timeline + `ops/timeline.py`) | server LIVE (acme ch7); wire kit green; workspace + in-store listing pending |
| APP-2 … | *(next: conversations viewer · accession/disks · requests)* | | | | | reserved |

When APP-2 ships, promote the table to data — a **`project`** record per app in the registry book (the
`application` record graduates to `project` in Phase 4; §8) — so a deployment answers "what projects do I
serve?" from the book.

## The install → first timeline flow

```
kodi.mnem.com (info page) ──▶ "open in mnem" ──▶ the IN-MNEM APP STORE ──▶ install kodi
      │                                            (a workspace + its skill; the skill yObj
      │                                             is filed into the user's book — install_skill)
      ▼
mnem chat: "start a timeline for my travels, ~10 a week, no location"
      ──▶ the kodi skill: YFF-1 + MP-3 chosen from the registries → a NEW timeline book
          (created via the request book if the user isn't its custodian) → manifest filed
      ▼   thereafter, publish-first:
share to mnem / "post these" in chat → outbox → POST /books/{book}/ingest (filer=timeline)
      → 202 + ticket → the deployment drains → YFF shard → root_kuri anchored
```

Properties every app inherits: the chain key never touches the device (R3 enrollment is mnem's, done
once for the platform, not per app); an instance's state is its book (the workspace is disposable);
one ingress, per-app filers (edge-checked fast, drain re-checked — the x:enum wall).

## What building "the next app" means (the checklist)

1. Name it + reserve `<app>.mnem.com` (info page only) + take the APP-n row.
2. Design the book type schema-first (yettagam-software-design): taxonomy, book-local yTypes,
   registries; shard growing folders on day one (YFF ids).
3. Write the filer (`content.inbox.FILERS`) + tests; the ingress needs nothing new.
4. Write the SKILL (the app's chat surface: create-instance walks its registries; act-on-instance
   routes by book) + the workspace view; list it in the in-mnem store; on install, `install_skill`
   files it into the user's book.
5. Wire kit only if the app's wire shape is new — otherwise the platform's shared kit carries it.
6. Register: APP-n row, deployment registry, info page.

## The canonical app recipe — data model + deployable (generalize; don't clone a named app)

Two apps now realize the same shape end-to-end — **example-project** (an event check-in + exhibition
archive) and **whispersonthenet** (voice traces on a map). Neither is "the pattern": they are REFERENCE
IMPLEMENTATIONS of the recipe below. Build the next app from THIS, and read those two only for worked code.

**The data-model save patterns (four; compose them per entity — designed via `mnem-app-data-modeling`):**
1. **Append-only create → a sharded LBFS path.** Each record is ONE sealed, content-addressed yObj leaf at
   a folder that shards so no path exceeds ~1000 entries — a **date shard** `/<kind>/<YYYY-MM>/<DD>/<uuid>.yobj`
   on the SERVER-receive date (client clocks lie), or a **hash shard** `/<kind>/<ab>/<uuid>.yobj` (first
   2 hex of the uuid) when there's no natural date. Written the **session-write** way
   (docs/app-session-write-pattern.md): stage chain-free → an 18-second window's committer anchors the batch.
2. **Media rides `source.ypath`, never the yObj body.** A file (audio/image/video) is sealed as its OWN
   content-addressed blob; the record yObj is a `/ytypes/{audio,image,video,media}/` leaf that POINTS at the
   blob via `source.ypath` (`content.leaf.build_media_leaf`). Keeps the yObj small + dedupes identical bytes;
   the reader follows `source.ypath` to fetch + unseal the media.
3. **Entity STATE is a field, mutated by card-update-in-place + OCC — not a new record.** A status/lifecycle
   flip (`pending→approved`, `pending→checked_in`) re-versions the SAME yObj at the SAME path, pinning
   `Action.base_kuri` to the leaf it was computed from; the commit does a compare-and-swap (first-writer-wins,
   drops a stale update) so concurrent mutations never clobber. A rejected/retired record is marked, NOT
   hard-deleted (books are append-only; the read filter hides it).
4. **Book-local yTypes are staged ONCE on the same write rail.** The app's custom types live at
   `/.ytypes/<name>.ytype`; the first write per process stages any missing definition in its own window
   (idempotent), so there's no out-of-band definer run. Reuse yettagam.net standard types first; declare
   book-local only for genuinely-new shapes or state-tracking.

**Reads: path→kuri via the MASTER INDEX, never a tree-walk.** An `IndexReader` (mimics `TreeBook`'s
`.retrieve`/`.resolve`/`.list`) resolves a logical path through the index's watcher-maintained projection,
then fetches by kuri — lock-free, always the live anchored root, no chain call. Relational-style queries
(list-all-of-kind) walk the shard folders via the index; a maintained secondary index is the follow-up if a
shard tree grows large.

**The deployable — one code book, built by the custodian's rebuilder:**
- The **mnem SDK is Python-only**, so a Python backend service owns ALL book I/O (session-write writes +
  IndexReader reads + the committer). A JS/Next.js front-end is fine but never imports the SDK — it calls
  the backend over HTTP.
- Ship the front-end as a **prebuilt static export committed under the code book** (`web/`) + a
  **single-stage Python Dockerfile** that `pip install`s the custodian-injected `mnem-wheels/` (the repo is
  private — Cloud Build can't pull it) and serves `uvicorn`, mounting the static export at `/`. (A
  multi-stage Node build works too but adds a Cloud-Build failure surface; prefer prebuilt static.)
- Files live at the code book's branch root — with a **kilai** push that is `/worktrees/main/…`; the
  custodian's deployer checks out the branch tip. Env/secrets (data book uuid+channel, content bucket,
  Cloud Tasks queue, commit + any app secret, runtime mnemonic + keyring) are **custodian-provided at
  deploy**, never in the image.
- **File uploads: check `starlette.datastructures.UploadFile`, NOT `fastapi.UploadFile`.** `await
  request.form()` yields the STARLETTE class; `fastapi.UploadFile` is a SUBCLASS, so
  `isinstance(form_file, fastapi.UploadFile)` is `False` for every real upload — silently rejecting all of
  them (the whispersonthenet "Missing audio recording on every submit" bug, 2026-07-16). Import `UploadFile`
  from starlette. A multipart route is untested until a `TestClient` posts a real file part through it.

**The build → deploy flow (operator files, custodian fulfils):** `new_project` (the graduated `create_app`:
fork the starter → code book + data book + runtime identity) → build the port locally → **kilai remote-actant
push** into the code book → file a **`deploy`** request (the CI redeploy cycle, kept distinct) → file
**`expose_service`** (the graduated `publish_application`: a testnet subdomain at create; promoting to
mainnet FREEZES the URL permanently). The first standing instantiation is **`deploy_service`** (graduated
`run_service`); a signed, kuri-pinned **`release_project`** cut is what a store **listing** then points at.
All the new kinds are additive — the legacy strings still fulfil via `canonical_kind()` until Phase 4. See
**mnem-application-creator** (orchestration), **kilai → codebook** (the push), **mnem-request-loop** (the
tickets), **mnem-gcp-deploy** (the GCP mechanics).

## Open build items for kodi under this model

- The **in-mnem app store** itself (platform surface — listing, install, upgrade) — the biggest new
  piece; the store's catalog is itself a book (apps as yObjs — dogfood).
- The **kodi skill** as a first-class installable skill package (today its flows live in
  mnem-archivist-file §Timeline; extract → a `kodi` skill whose create-flow is explicitly
  multi-instance: name the timeline, pick YFF by frequency, pick MP).
- The **workspace view** (timeline rendering over media permalinks) inside the mnem app.
- `mnem-timeline-ios` repositioned: `MnemTimelineKit` = the wire kit the platform consumes; the
  standalone share-extension scaffold folds into the mnem platform app.
