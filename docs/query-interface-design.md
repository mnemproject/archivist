# The unified query interface — every read is a list yObj (the NDB/index.yaml model over a databook)

> Status: DESIGN (2026-07-16). Folds into **mnem-app-data-modeling** (a first-class "query surface" pass
> next to the yType/taxonomy design). Worked example: **whispersonthenet** (the traces app —
> `apps/whispersonthenet/whispers_index.py` is the first realized index module). Companions:
> `docs/mnem-application-pattern.md` §"the canonical app recipe" (the save patterns these indexes sit over)
> and `docs/app-session-write-pattern.md` (the write rail that maintains them).
>
> **Provenance note:** the GAE NDB / Cloud Datastore facts below are grounded in working knowledge of the
> Google Cloud / App Engine documentation (the model is stable and long-documented), NOT a fresh citation
> pass — the research harness was blocked by an org spend limit at authoring time. Verify citations before
> treating any NDB specific as load-bearing; the mnem-side mechanics are verified in-repo (tests named).

## 0 · The model in one paragraph

An app's databook already has ONE read shape: a **folder IS a list yObj**, a **leaf IS a record yObj**, and
a content-addressed leaf can be referenced from many index paths at once (folders are just indexes). The
unified query interface makes that the ONLY read shape the frontend ever sees. A read is EITHER (a) a
**path read** — an existing leaf or folder, returned as-is — or (b) a **query read** — an amalgamation that
exists at no single path, answered by a query endpoint whose response is a **GENERATED yObj of ytype
`list`**, same shape as a stored folder listing, capped at **100 entries** with a **dynamic cursor**. A
materialized index and a generated query result are indistinguishable to the client; the only difference is
whether the list lives in the book or was synthesized per request. This is Google App Engine's
NDB/Datastore model — `index.yaml`, ancestor queries, cursors — mapped onto a content-addressed folder
tree, with one deliberate difference in enforcement (§4).

## 1 · The two read paths

### 1a · Path read — it exists; just return it
`GET` a logical path → the yObj at that path: a leaf (a record) or a folder (its list yObj). No wrapper, no
transformation, no custom logic. This covers: a record by home path, an index facet folder
(`/idx/roots/emotion/fear`), a thread folder, a ytype definition. Access rules are the book's (sealed vs
public leaf) plus the app's own gates (e.g. whispersonthenet serves audio only for approved + non-faded).

### 1b · Query read — it doesn't exist at one path; generate it
When the frontend needs an **amalgamation** — a join, a filter the taxonomy doesn't encode, a facet union,
a viewport intersection — it goes through the **query endpoint**, and the app returns a **generated `list`
yObj** built by custom logic:

```json
{ "ytype": "/ytypes/list/", "generated": true,
  "query": {"kind": "roots", "category": "emotion", "theme": "fear"},
  "entries": [ "...max 100 ref entries..." ],
  "cursor": "<opaque; absent when exhausted>" }
```

Rules:
- **Default AND maximum page = 100 entries.** Never more in one response; the client pages with the cursor.
  (NDB analog: `fetch_page(page_size)` returning `(results, cursor, more)`; queries are always
  fetch-limited — legacy Datastore even hard-capped early responses at 1000 entities.)
- **The cursor is dynamic + opaque** — it encodes (query shape, position after the last returned entry),
  like a Datastore websafe cursor (an index-position token, not an offset). Two variants:
  - **live cursor** — position only (the ordering key of the last entry); the next page reads the live
    root, so inserts/removals may shift page boundaries. Right for feeds/maps.
  - **snapshot cursor** — additionally pins the **root kuri** observed at page 1; later pages walk the SAME
    anchored snapshot. Content-addressing gives this for free (old roots stay fetchable) — a stability
    guarantee Datastore cursors never had (their docs warn a cursor may skip/duplicate under concurrent
    writes). Right for a moderation queue you're working through.
- **Entries reference records by `uuid` + home path — NEVER a frozen kuri.** Verified in-repo: a leaf
  re-version at its home path propagates to every uuid/path reference with ONE write, while a stored kuri
  is a stale immutable snapshot (`apps/whispersonthenet` — content-addressing verification, 2026-07-16).

### 1c · The symmetry that pays
Because 1b returns the SAME shape as 1a, a query that gets hot is **materialized** into a real `/idx/`
folder with zero client change — the endpoint stops generating and starts serving the stored list. That is
the whole indexer story: **generation is the prototype; materialization is the optimization.**

## 2 · `/idx/` = `index.yaml` — the declared-index registry

The NDB/Datastore ↔ mnem mapping, term by term:

| NDB / Datastore | mnem databook |
|---|---|
| entity | leaf yObj (content-addressed; ONE logical home path) |
| kind | ytype |
| built-in single-property index (automatic, asc+desc per property) | the master index's path→kuri projection (free for every leaf) |
| `index.yaml` composite index (kind + ordered properties [+ ancestor]) | a declared **`/idx/…` folder-of-refs shaped to ONE query** |
| index row = property-tuple → key, kept sorted | **ref yObj** = immutable render fields + `trace_uuid` + `home_path`; folder order = the sort |
| ancestor query (entity-group prefix scan; strongly consistent in legacy Datastore, vs eventually-consistent global queries) | folder/prefix-scoped read (`/idx/threads/<root>/`, a facet subtree) — always consistent with the anchored root it reads |
| query with NO matching index → **refused** (`NeedIndexError`; the dev server auto-appends the needed spec to index.yaml) | served **generated** — but the runtime OBSERVES any >100-result generation and files a `message` → custodian relays → owner/coder: "declare an index" (§4) |
| deploying index.yaml (`gcloud datastore indexes create` / vacuum) | the **indexer** pass in mnem-app-data-modeling: propose `/idx/` folders, stage refs on the session-write rail |
| cursor (websafe, index position; breaks with `!=`/`IN` in legacy — those rewrite into multiple queries) | opaque cursor over folder listing order (+ optional pinned root kuri = snapshot pagination) |
| **exploding index** (multi-valued properties → cartesian index rows; per-entity entry limits, composite-index count limits) | **ref fan-out** — one record occupying many facet folders; cap the facet axes per record (propose ≤8 index paths/record) |
| projection / index-only query (answered from the index without fetching entities) | rendering straight from ref fields — the facet folder listing IS the map-pin payload; no per-leaf fetch |
| zigzag merge join (intersecting single-property indexes for multi-equality queries without a composite) | merging two sorted ref folders at read (e.g. category ∩ near-cell) instead of materializing every facet combination |
| geo: no native geo queries → geohash string prefixes / geocells / S2 cells (prefix range scans over a cell id) | the **reindexer**'s fractal cells: `/idx/geo/<cell>/<subcell>/…` — a cell id IS a path segment; a viewport query = the union of covering cells' folders |

**The design rationale carried over from Datastore:** there is no query planner. Every servable query is a
contiguous scan of an index built for it, so **query cost scales with the RESULT SET, never with the size
of the book** — perfectly aligned with a folder tree, where listing a folder is O(folder) regardless of
total records. Datastore enforces this by refusing unindexed queries at development time; we enforce it as
a feedback loop (§4) because a small book can afford generation.

## 3 · Status is membership; maintenance is a diff

A record's lifecycle state is encoded by **which index folders its uuid occupies**, not by rewriting refs:
`index_paths_for(record, status)` is the single source of truth; a status flip applies the set-diff (delete
the ref here, add it there) as OCC-pinned session-write actions in the committer — adds never contend
(each ref is its own path), deletes pin the leaf they saw (`ActionSession.delete`; a concurrent modify is a
MergeConflict, never a silent delete-wins; verified in-repo). The record leaf itself re-versions ONCE at its
home path; every uuid reference resolves to the current version. Realized for whispersonthenet in
`apps/whispersonthenet/whispers_index.py` (+ `test_whispers_index.py`, 6 tests):

```
/idx/roots/<category>/<theme>/<uuid>.yobj    approved ROOTS, faceted (the map)   [index-of-index]
/idx/by-uuid/<ab>/<uuid>.yobj                uuid → home path (O(1) lookup)
/idx/threads/<root_uuid>/<uuid>.yobj         a root's approved replies
/idx/moderation/pending/<uuid>.yobj          the admin review queue
```

## 4 · The runtime observer — index.yaml as a governance loop

Datastore's "no matching index → refuse" is a dev-time hard error. The mnem equivalent is a RUNTIME
responsibility: the app runtime knows its query shapes (it serves them), counts each list/generation
result, and when any UI-displayed query returns **>100 entries** it FILES a `message` (correspondence) to
the custodian's request book — which query, which list/generation, the count, the trend. The custodian
relays it to the app's **owner/coder** (the existing relay lane), who runs the indexer/reindexer. Same
invariant as index.yaml — *every hot query has an index shaped to it* — enforced as observe→message→reindex
instead of a hard refusal. (Agent fallback until the hook exists: advise a reindex on a >100 observation or
a performance ask.)

## 5 · The reindexer — fractal splitting as sets grow

When a facet folder approaches ~1000 entries (the taxonomy shard rule) or a generation stays hot, SPLIT by
introducing an intermediate axis and deepening **only the dense cells** — index-of-index, recursively:
- **geo** (a map): quadtree/geohash-style cells, `/idx/geo/<cell>/<subcell>/…`; a viewport read = the union
  of covering cells (the Datastore geohash/S2 prefix-scan pattern, folder-native).
- **time** (a feed): month → day → hour buckets, deepened only where traffic clustered.
The leaf yObjs never move — their home paths stay; only ref folders reshape. Splitting is itself just the
indexer re-run with a deeper `index_paths_for`.

## 6 · Expiry — FIRST ask the domain: does it mean REMOVAL or FADING?

The design question the skill must ask before wiring anything (whispersonthenet answered it the second
way, reversing a built GC — ask FIRST):

**(a) Fading (presence kept)** — the record STAYS in its indexes and on the UI, rendered as a
ghost/greyed mark, with only its MEDIA/detail gated. Then expiry is a **derived, read-time state**
(`is_faded(expires_at)`, and `expires_at` rides in the ref's row so the client derives it too): NO status
flip, NO index move, NO GC, no machinery at all. This is whispersonthenet's semantics ("there are traces
of hope here" — a faded trace is a presence, not garbage; audio denied once the TTL hits 0).

**(b) Removal (the record disappears)** — then GC it WITHOUT ever scanning the book: (1) at CREATE, queue
a task to fire AT expiry (Cloud Tasks; horizon ≤30 days) → an **idempotent** `POST /expire {uuid}` — flip
`status→expired` (card-update, OCC) + delete its refs from active facets; (2) an **expiry-ordered index**
(`/idx/expiry/<YYYY-MM-DD>/<uuid>`) bounds the daily sweep to past-due day-buckets only — and since expire
removes the record from `/idx/expiry` too, a processed bucket self-empties; (3) **lazy
expire-on-encounter** + read-time filtering as backstops. Idempotent + OCC ⇒ N concurrent triggers
converge; nothing ever scans the whole book.

## 7 · What mnem-app-data-modeling does with this

During app design (a first-class pass next to yTypes + taxonomy): (1) collect the FRONTEND's query surface;
(2) propose the `/idx/` declarations — the index.yaml moment — and which queries stay generated; (3) wire
the 100-entry + cursor wrapper as the default read contract; (4) register the runtime observer + the expiry
pattern for any `expires_at` type; (5) on a >100 observation or a performance ask, run the reindexer
proposal (split axis, fractal depth) and implement on consent. As the user codes the app, these are the
areas the skill identifies and proposes — not hand-rolled per app.

## 8 · Open items
- Cursor token spec (query-shape hash + last ordering key + optional pinned root kuri; websafe).
- Ref fan-out cap per record (the exploding-index analog): proposed ≤8 facet paths/record.
- Snapshot-cursor staleness: a pinned root outlives ref GC (bytes stay fetchable) — a snapshot page may
  show records whose live status has since flipped; bounded + explicit, document per app.
- Facet-union reads (zigzag analog): when to merge sorted ref folders at read vs materialize a combined
  facet — needs a worked case.
- The NDB citation pass (blocked on org spend limit at authoring time).
