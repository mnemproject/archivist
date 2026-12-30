---
name: mnem-app-data-modeling
expose: operator
description: >-
  Design a mnem application's DATA MODEL with the user — the schema-first backend of an app. Use this
  WHENEVER building/creating an app needs its data designed: gather + iterate requirements, model the
  yTypes (REUSE yettagam.net standard types first; declare book-local custom types ONLY for genuinely-new
  shapes or state-tracking), design the yObj FOLDER TAXONOMY so no path ever holds more than ~1000 entries
  (shard day one), show the user the yType designs + storage structure, and — with consent — build the
  scripts that store/retrieve per the design, then a SIMPLIFICATION pass and a SECURITY review. The app's
  backend is the DATABOOK(s) it designs (one or more, for isolation). Sub-skill of mnem-application-creator;
  delegates the pure yType/schema mechanics to yettagam-software-design; runs the design AS WORKFLOWS.
---

# mnem app data modeling — the schema-first backend of an app

An app's backend is **a databook (or a few) of sealed yObjs**, not a SQL server. This skill designs that
backend WITH the user: what data the app holds, as which yTypes, laid out in a folder taxonomy that scales —
then builds the scripts that read/write it. It is **standard OOP data modeling** (entities, relationships,
state), expressed in Yettagam: reuse the open standard types first, declare your own only where the app is
genuinely new. It is a **sub-skill of `mnem-application-creator`** and delegates the pure yType/`.yobj`/LBFS
mechanics to **`yettagam-software-design`** — this skill owns the *app-context workflow* + the *storage
taxonomy* + the *build/simplify/secure* gates that design alone does not.

> **Run the design AS WORKFLOWS.** This is exploratory, judgment-heavy work — do it with the user in the
> loop and with fan-out where it helps: a judge-panel of candidate models (reuse-heavy vs custom-heavy),
> parallel folder-taxonomy options scored against the ≤1000 rule, an adversarial simplification pass, an
> adversarial security pass. Present, let the user react, iterate. Never one-shot a data model.

> **Vocabulary (`docs/naming-and-taxonomy.md` §2).** A book lives in a **namespace** (a project is optional);
> the **application** is just code that *declares* the book/project TYPES it operates on
> (the yTypes this skill designs); the databook(s) themselves are **owned by the running instance** — a
> **service** for a standing deploy, or the operator's own data for an install-mode launch. So "the app's
> backend IS the databook(s)" below means *the instance's* databook(s): this skill designs the declared
> type vocabulary AND the storage a service instance owns. (Live code symbols like `app_runtime` keep their
> names until Phase 4.)

## Workflow map (render in chat when this skill triggers)

```
┌───────────────────────────┐
│ 1 · Requirements          │  gather from the user; ITERATE (what entities, relationships,
│    (gather + iterate)     │  state to track, access patterns, volumes) — no modeling yet
└──────────────┬────────────┘
               ▼
┌───────────────────────────┐
│ 2 · Model the yTypes      │──▶ yettagam-software-design   REUSE yettagam.net standards FIRST;
│    (reuse-first)          │                               book-local custom ONLY for the genuinely new
└──────────────┬────────────┘
               ▼
┌───────────────────────────┐
│ 3 · Folder taxonomy       │  the yObj storage layout — SHARD so NO path ever holds > ~1000 entries
│    (≤1000 per path)       │  (a judgment call: pick the shard key by access pattern)
└──────────────┬────────────┘
               ▼
┌───────────────────────────┐
│ 4 · Show + CONSENT        │  present the yType designs + the storage taxonomy; the user approves
└──────────────┬────────────┘
               ▼
┌───────────────────────────┐
│ 5 · Build the scripts     │  the app's data-access code — store/retrieve per the design, through the
│                           │  common data gate (the databook's channel_config endpoints)
└──────────────┬────────────┘
               ▼
┌───────────────────────────┐        ┌───────────────────────────┐
│ 6 · Simplify              │        │ 7 · Security review       │  no sensitive data leaked
│    (fewer types, reuse)   │───────▶│    (sealed vs public, PII)│
└───────────────────────────┘        └───────────────────────────┘
```

Render the suite-standard progress panel (✅ ▶️ ⬜ ❌, `[n/m]`, re-render each milestone — `skills/README.md`).

## 1 · Requirements — gather, then ITERATE

Talk to the user first; model nothing yet. Draw out: the **entities** the app holds; their **relationships**;
the **state** each must track over its lifecycle (a status machine? counters? audit trail?); the **access
patterns** (read by id? list by date? search by owner?); and the **expected volumes** (how many of each, how
fast they grow). Write these back as a short requirements list and let the user correct/extend it — loop
until they agree. The volumes + access patterns drive both the yTypes AND the taxonomy (step 3), so get them
concrete.

## 2 · Model the yTypes — REUSE the standard, declare only the new

Standard OOP modeling, Yettagam-style (delegate the mechanics to **`yettagam-software-design`** — its four
phases: pick/shape the yType → inheritance to `/ytypes/base/` → a demo yObj validates → LBFS layout):

- **Reuse first.** Search **yettagam.net** for a standard yType that already fits (document, media, principal,
  timeline, stream, message, …). Adopt it. Reuse is the default; a custom type is a cost (it never graduates
  to the shared schema unless YIP'd — `yettagam-yip-submission`).
- **Declare book-local custom types ONLY** where the app is genuinely new — a shape no standard covers, or a
  **state-tracking** record the app needs (a status machine, a per-entity counter, a workflow row). Define it
  book-local (`content.book_local_types.define_local_type`, `/.ytypes/<name>.ytype`, inherits `/ytypes/base/`);
  it validates via the book-local resolver. Prefer extending a standard over inventing a sibling.
- **Model relationships as graph edges + logical paths**, never embedded copies (identity via
  `identity:controls`-style edges; references by kuri/path). Model the record as the durable, self-describing
  truth (posterity) — logical paths + kuris, never physical URLs.

Offer 1–2 candidate models (reuse-heavy vs a leaner custom set) and let the user pick; a judge-panel workflow
scoring them against the requirements is a good fit here.

> **For anything that must scale, read `docs/scaling-principles.md` first.** It carries the measured limits
> behind this rule and the ones above it, and three findings that change taxonomy decisions:
> per-update cost is FLAT in member count (so stored population is not the constraint — concurrent WRITERS
> are); **nothing in mnem-archivist bounds folder ENTRY COUNT at all** — the `YFF_MAX_ENTRIES = 1000` check
> lives in a different repo (mnembyte-net), so inside this repo the count rule is advisory. Distinct from
> the shard-SHAPE check that EXISTS here but is ADVISORY — `content/shard_audit.py` rides in the signed
> commit summary and never gates the write — plus this skill's own
> `classify_path(p)['sharded']` assertion — shape and count are different rules; and shard DEPTH must be chosen up front
> because it IS the path, while the shard COUNT above it can be deferred — provided routing is by PREFIX
> and never by modulo.

## 3 · Folder taxonomy — the ≤1000-per-path rule

The *namespace* (which book) is chosen first, in `mnem-application-creator` section 0; this taxonomy lives
inside the book (`path-authority` owns the folder question).

Every dynamically-created yObj lives at a logical path in the databook. **Design restriction: no folder path
may ever hold more than ~1000 entries** — not today, not after years of growth. This is a **judgment call**
you make from the volumes (step 1): choose a shard that keeps every leaf folder bounded.

- **Shard by access pattern** (the YFF styles — `yettagam-software-design`):
  - time-ordered append (posts, events, sessions) → **date shard** `…/<YYYY-MM>/<DD>/<id>` (YFF-3);
  - keyed / by-id access (accounts, records by uuid) → **hash-prefix shard** `…/<aa>/<bb>/<id>` on the id
    (YFF-4), so lookup is O(1) and the fan-out is even;
  - a genuinely bounded set (a handful of config rows) → **flat** (YFF-0) — the ONLY case a flat folder is ok.
- **Shard day one.** Never ship a linear folder and retrofit — a path that grows past ~1000 is a redesign,
  and the tree/index pay for it. Estimate the volume, pick the shard depth so the deepest folder stays
  bounded even at the high estimate (two hash bytes = 65k buckets; a date shard bounds by daily rate).
- Explore 2–3 taxonomy options against the volumes (a parallel workflow) and pick the one that stays ≤1000
  with the simplest lookups.

> **The shard must be on the folder that GROWS — check it mechanically, don't eyeball it.** The ≤1000 rule
> above is the design intent; the enforced form is *the leaf's IMMEDIATE PARENT is a shard bucket*. A shard
> higher up the path does not rescue a flat folder below it — `/tenants/<aa>/<bb>/documents/<id>.yobj` is a
> **violation**, because `documents/` is what grows. Verify every path this taxonomy produces:
>
> ```python
> from content.shard_audit import classify_path
> assert classify_path(p)["sharded"], f"the folder holding {p} is FLAT"
> ```
>
> The rule, the two shard families, the bounded-set exemptions, and the classifier's documented blind spots
> (a 2-char *semantic* folder reads as a bucket — a false negative) are owned by
> **com-mnem-data-modelling-auditor** §3. Read it before signing off a taxonomy.

### Taxonomy REVIEW — show the taxonomy in USE before consent

A taxonomy is only as good as its access paths — a shard that is never read along its key is just nesting.
Before step 4's consent, present each new record kind as a **usage table** that proves the design against
its real reads and writes:

1. **Sample path** — one fully-worked path with real ids, never placeholders.
2. **Write path** — which operation files it, at what rate, and why writes stay lock-free (append-only
   unique paths; a shard key that never needs a counter or any cross-writer coordination).
3. **Read path** — which query lists/resolves it, and WHICH FOLDERS that read touches. **The shard key
   should BE the read key**: a read lists O(few) folders, never scans the tree.
4. **Scalability note** — the growth math at expected AND 10× volume: entries per leaf folder, folder
   count over time, the ceiling where ≤1000 would break, and the planned response (accept a transient
   edge / deepen the shard / a named re-shard trigger).

Worked example (loops viewer comments, video-time shard):

| | |
|---|---|
| sample path | `/stream/sessions/2026/07/13/20260713T034410Z-0a399d06/comments/000/47/23-9f3c21ab.yobj` |
| shard key | video offset: `hhh = at_seconds//3600`, `mm` = minute-of-hour; leaf `ss-nonce8` sorts within the minute |
| write | POST comment → one append-only leaf in the current 18 s window; the nonce leaf name means no counter, so concurrent posts never contend |
| read | live chat lists the CURRENT + PREVIOUS minute folders (2 lists); VOD replay lists the folders around the playhead — the shard key IS the read key |
| scale | expected ≤2/s ⇒ ≤120 per minute-folder; 10× (a ~17/s viral peak) ⇒ ~1000 = the edge; `hhh` bounds `comments/` at 999 stream-hours; response: accept the transient edge, re-shard to 30 s buckets only if sustained |

If any row is hard to fill — the read has to scan many folders, or the write needs a counter — the
taxonomy is wrong. Fix the shard key; never ship the scan.

**A small service needs one call.** For a report, a result or a day's records, `book.save("reports/2027-01/05/daily.json", data)`
(`apps/starter-fastapi/book.py`) writes to the service's own data book. The path is still your design: a dated folder for
what grows, a fixed name for what is replaced whole (older versions stay in the history; two copies of the service that each
change a part of one name lose one of the changes). Typed records (`ytype=`) and many small
writes need the rest of this skill.

### 3b · The QUERY SURFACE — indexes + the unified query interface (docs/query-interface-design.md)

The taxonomy above is the WRITE shape; design the READ shape next, as its own pass — the NDB/`index.yaml`
model over the book (full design: **`docs/query-interface-design.md`**; the app's own code book
holds worked code; `apps/starter-fastapi/` is the in-repo starter):
- **Folders ARE indexes; a `list` yObj IS a query result.** Collect the FRONTEND's queries and declare a
  query-shaped **`/idx/…` folder-of-refs per hot query** (index-of-index for nested facets). Refs reference
  records by **uuid + home path, NEVER a frozen kuri** (a leaf re-version then propagates with ONE write);
  refs carry only IMMUTABLE render fields — lifecycle status is encoded by **which folder the uuid is in**
  (a flip = an OCC delete-here/add-there diff on the write rail, in the committer).
- **The unified read contract:** an existing path → return the yObj as-is; an amalgamation → the query
  endpoint returns a **GENERATED `list` yObj** (same shape), **max 100 entries + an opaque cursor** (live,
  or snapshot by pinning the root kuri). Same shape ⇒ a hot generated query is later MATERIALIZED into a
  real `/idx/` folder with zero client change.
- **The runtime observer:** the runtime counts results; any UI query returning **>100** files a `message`
  → custodian relays to the app's owner/coder → reindex. The **reindexer** splits a grown facet fractally
  (geo cells for a map, time buckets for a feed), deepening only dense cells; leaves never move.
- **Expiry: ASK the domain first — REMOVAL or FADING?** (whispersonthenet reversed a built GC on this.)
  *Fading* (a faded record stays listed/greyed, only media gated) = a DERIVED read-time state — no status
  flip, no index move, no GC machinery. *Removal* = GC without a book scan: a task queued AT `expires_at`
  (≤30d horizon) + an expiry-ordered `/idx/expiry/<day>/` index bounding the daily sweep to past-due
  buckets (self-emptying) + a lazy idempotent `/expire {uuid}` on encounter + read-time filtering.

### Counting — every count is a `leaf_count`, never a walk and never an index column

`/ytypes/list/` 2.1.0 (YIP-0028) carries the **subtree LEAF total on every folder**, so "how many" is one
read of the folder that holds them. **That is the only sanctioned source of a count.** Not a tree walk, not
a column added to the index, not an app-maintained tally — those all put the size of the content somewhere
other than the content, and two deployments holding the same tree then disagree about it.

- **Why leaves and not items, and why it matters HERE:** a folder is not a leaf, so shard folders
  contribute nothing of their own. The total is therefore **invariant under re-sharding** — you can deepen
  a shard (which the rule above says you eventually will) and no number above it moves. A direct-child
  count would move, which is exactly why counting items and sharding fight each other.
- **So give anything you need to count its own folder.** A count exists precisely where a folder does.
  "Likes on this post" needs `…/<post>/likes/`; "posts by this member" needs the member's own posts folder.
  **If a number you want has no folder, the model is wrong — add the folder, not a counter.**
- **Count reference yObjs, not mutations.** like / repost / bookmark / view are each "a small reference
  yObj in a folder", so they all count by the same mechanism and none needs a new one. Derive the leaf's
  path from the ACTOR and the count becomes a set cardinality — unique likers, unique viewers — and a
  repeated action is an idempotent no-op instead of a double count. Decide which number you are showing
  (unique actors vs total events) BEFORE building: total events needs bucketing, unique actors is free.
- **Absent means UNKNOWN, never zero.** A folder written before 2.1.0 carries no count, and one
  unaccounted descendant makes the whole total unknown — deliberately, because reading absence as zero
  yields an undercount indistinguishable from a correct answer. **A UI must render unknown as unknown**,
  never as 0. `ops/backfill-leaf-count.py` accounts a whole book in one pass (dry by default).
- **A graft is accounted by whoever grafts it.** A mount's count is obtainable only where the subtree's
  bytes are, so a cross-book graft the cascade cannot read leaves every folder above it unknown. Pass
  `Mount.leaf_count`; `TreeBook.mount_folder` fills it from the readability check it already performs, and
  a caller assembling mounts by hand must do the same.
- **Splitting content from its ordering index makes both cheaper.** If a record sits AT its date-sharded
  timeline path, every interaction with it rewrites the shard the feed reads. Keep the record's own subtree
  (with its `likes/`, `reposts/`) separate from a timeline folder holding one reference yObj per record:
  the ordering index is then written once and never again, and each count still comes from its own folder.

## 4 · Show the design + get CONSENT

Present, in chat: the **yType designs** (each type, its fields, which are reused-standard vs book-local) and
the **storage taxonomy** (the folder tree, the shard key + why, and the **usage table** from the taxonomy
review — sample path, write path, read path, scalability note, per record kind). This is the moment
the user sees the whole backend before a line of app code is written. Get explicit consent to build. Iterate
if they want changes — cheap now, expensive after the scripts exist.

## 5 · Build the scripts — store/retrieve per the design

With consent, build the app's **data-access code** (it lives in the app's code book — filed by plain asks,
then a kilai push into the empty code book while Q3 is open, `mnem-application-creator` section 0): functions that create/read/list/update the yObjs at the
designed paths, validating each against the (book-local ⊕ standard) schema before writing. Custom book-local
types are defined into the databook (`define_local_type`) as part of setup.

**Which access tier the scripts run at is a design decision, not a default** (content-plane-simplification
§4). A first-class app runtime — one with a **store binding** (`app_runtime.environments.store`, set via
`install_app(content_store_ref=…)`) — reads and writes its databook **tier-1**: direct prefix-scoped bucket
I/O (create+get on `gs://<deployment>-content/<app>/<book>/…`) plus chain CAS over any RPC, tree-walking the
anchored root and decrypting with its own held key — **the index is never in this loop**. Model the scripts
against this path by default for any app's own runtime; it's the loops-fix pattern, not an exception. The
**index/media data gate** (endpoints resolved from the databook's `channel_config`, `/authorize-request` +
`/authorize-write`) remains the mechanism for **tier-2**: credential-less parties — browsers, guests, any
caller without a bucket credential or the content key — and stays the right default for scripts serving THOSE
callers (never hardcode its endpoints; resolve from `channel_config` at startup so the same code runs local
or remote against one gate). Design each script's tier deliberately: the app's own runtime code wants tier-1;
anything written to be called by a party the app doesn't control wants tier-2.

### The write pattern — fast-ACK by default; an inline anchor is the EXCEPTION

A user-facing write must never BLOCK on a chain anchor. Chain finality is seconds-to-tens-of-seconds, so
making a request wait for the CAS anchor (an "inline anchor") gives a 30 s+ hang that reads as broken. **The
default write pattern is the windowed session-write**: seal the leaf, append an append-only action to the
current time window, **ACK immediately**, and let a background committer (Cloud Tasks) anchor the whole
window's batch in ONE commit. The request returns in milliseconds; durability lands a window later. This is
how loops' streams/comments/links work — and it is the default for **every** write, INCLUDING account
creation, email-verification, profile edits, pins, and settings, not only the high-tempo streaming ones.

Reads stay correct across the ACK→anchor gap with a **pending overlay**: a read returns the anchored truth
UNIONed with the recent windows' not-yet-committed actions, so the app's own just-written leaf is visible
from second 0. Model every reader that a fresh write must be visible to as overlay-aware (anchored ∪ pending).

**RESERVE the inline anchor for a write whose correctness genuinely needs synchronous global consistency AND
cannot tolerate the overlay's brief eventual-consistency window — and even then, justify it**, because it
costs the user a full chain round-trip on every call.

A uniqueness gate (unique @handle, unique email) is the classic temptation to reach for an inline anchor —
DON'T. Use an **atomic create-only claim on the shared scratch** instead: the session scratch is a shared
object store whose `put_new` is create-only (GCS `if_generation_match=0`), so a claim at a deterministic
key (`claims/username/<handle>`) is an **atomic compare-and-set at storage speed (ms)** — the first writer
wins, a concurrent second gets a "name taken" precondition failure, with NO chain round-trip and NO
collision even inside the window. Then the durable record (the account leaf + its pointer) rides the normal
windowed write and anchors in the background. Notes: the claim's payload carries the owner id so the SAME
signer's idempotent retry (identical bytes) is a no-op, not a false "taken"; the scratch TTL only needs to
outlive the anchor (seconds), after which the anchored pointer is the permanent guard, so the uniqueness
check is `anchored-pointer ∪ scratch-claim`; a claim whose write never commits just expires. This gives
EXACTLY the atomicity the inline chain anchor provided, at storage speed — so a uniqueness gate is never a
reason to block on an anchor. An inline anchor is a documented exception, never the default.

> loops lesson (the rule's origin): signup/verify/profile were first built as inline anchors → **37 s
> signups that looked hung**. The fix, now the standard, is fast-ACK windowed writes + overlay reads —
> exactly the stream path. If you catch yourself calling `anchor_with_rebase` / a synchronous commit on a
> request hot path, stop: that's the inline-anchor smell.

**DEMONSTRATE the pattern, don't just document it.** Documentation alone doesn't propagate — a new author
forks the starter and reaches for whatever the starter shows, which is how loops ended up with inline-anchor
signups even after the rule was written down. So the write pattern must ship as WORKING, TESTED reference
code, applied across EVERY app's data model, not explained once:

- The **starter template** carries a minimal but real fast-ACK windowed write as the shape the next app
  copies — a `POST` that seals a leaf + `record_and_schedule` + ACKs (no anchor on the request path), the
  `commit-window` committer a Cloud Task fires, an overlay-aware read (anchored ∪ pending), AND the atomic
  create-only claim (`store.put_new`) for any uniqueness field. See `apps/starter-fastapi/session_write.py`
  + `server.py` (for a higher-fidelity reference see the app's own code book: `IndexReader`-backed
  reads, in-place OCC updates).
- **Every app's data-access code** (step 5) then exemplifies the same discipline for its own record kinds —
  so the pattern is what the next author sees whichever app they open, and the create-only claim is present
  wherever a uniqueness field is. If a data model ships a user-facing write that is NOT a demonstrated
  windowed write (or a uniqueness gate that is NOT a create-only claim), that is the defect to fix.

## 6 · Simplify

An explicit pass to make the model smaller: collapse two near-identical types into one, replace a custom type
with a reused standard you missed, flatten an over-nested taxonomy, drop a field nothing reads. Fewer types +
shallower paths = less to maintain and fewer ways to drift. An adversarial "what here is redundant?" workflow
lens is ideal.

## 7 · Security review — no sensitive data leaked

Before it ships, review the model for leaks:

- **Sealed vs public.** Everything in a databook is sealed by default — good. But anything **published**
  (a `channel_config`, a directory card, a public projection, an egress like a stream) is world-readable:
  make sure NO PII / secret / private field rides a public surface. (The loops directory card lesson.)
- **PII placement.** Keep identifying/personal data in a **sealed** databook whose key only the app runtime
  holds; never in a path or a public projection.
- **No secrets in the databook at all.** Credentials (OAuth client secrets, API keys) are NEVER app data —
  they are custodian-held config (see mnem-application-creator's auth/secrets flow). A password is a
  **verifier** (scrypt + rotatable pepper), never the password.
- **The §4 wall.** If the app takes public writes, the data model must pair with the sanitization gate
  (per-kind closed params, replay, entitlement — the app-runtime harness). Model the write intents as closed
  shapes.

Run it as an adversarial pass (a reviewer trying to find a leak), and fix what it confirms.

## The databook backend — one or more, for isolation

The app's backend IS the databook(s) the model designs. Use **one** by default; use **more than one** for
ISOLATION where the trust boundary differs — e.g. a private **accounts** databook (holds verifiers; its key
held only by the sign-in path) separate from the **content** databook, so a content-read grant never exposes
accounts. Each databook is its own channel + key; the app runtime is an actant of the ones it writes (the
`app_runtime` descriptor's per-env `data_books`). Isolation is a key-boundary decision — draw it where the
"who may read this" answer changes.

## Boundaries

- **This skill designs + builds the DATA layer.** Identity/auth *design* (accounts, OAuth, secrets custody)
  is `mnem-application-creator`'s auth flow — this skill just ensures the auth data (verifiers, sessions) is
  modeled as sealed yObjs like everything else, and secrets are NOT in the databook.
- **yType mechanics → `yettagam-software-design`.** Publishing a custom type to the open schema →
  `yettagam-yip-submission`. Provisioning the databook (channel + ACL + key) → `mnem-archivist-operator`.
- **Never ship linear-then-retrofit** and never one-shot a model — gather, iterate, show, consent, simplify,
  secure.
