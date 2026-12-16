---
name: yettagam-software-design
expose: operator
description: Schema-first software design with Yettagam — yTypes, yObjs, and LBFS. Use when designing or reviewing data objects, metadata schemas, folder/list structures, upload pipelines, custom types, or anything touching yettagam.net schemas, .yobj generation, or VFS/LBFS lookup paths in propertyBook.
---

# Yettagam Software Design

Yettagam ("yettu" = eight, "pettagam" = box, in Tamil — a digital safe storage box) is a set of versioned JSON schemas (yTypes) that can be instantiated into validated objects (yObjs). It exists for data sovereignty and preservation: simple, immutable formats that stay readable independent of any cloud vendor, while still using cloud infrastructure deliberately. It powers propertyBook's data layer.

Canonical source: https://yettagam.net — part of metarium.net, maintained by onemai foundation, authored by metakovan. Apache 2.0, contributions via https://github.com/MetariumProject/yettagam-net-website.

## Where this fits (related skills)

This skill is the **design** foundation; it hands off in three directions (full map: [.claude/skills/README.md](../README.md)):

- **Publishing a custom yType to the open schema** — a type you design here is private org IP by default. To graduate it into the global yettagam.net schema, use [yettagam-yip-submission](../yettagam-yip-submission/SKILL.md) (propose) → [yettagam-yip-governance](../yettagam-yip-governance/SKILL.md) (merge + deploy).
- **A list yObj's life *as chain state*** — this skill designs the `list` yType; once a folder's list yObj becomes a content-addressed kuri that cascades to a book's root, that on-chain life (kuri marking, root-kuri → custodian metadata) belongs to [mnem-chain-acl](../mnem-chain-acl/SKILL.md).
- **Running the chain** those kuris/ACLs live on — `metarium-chain-operator` / `metarium-chain-deployment` (user-global infra skills).

## Workflow map & progress (render in chat)

Render this map inline in chat when the skill first triggers in a session, when routing is ambiguous, or
when the user asks what's happening; mark the active phase with `▶`.

```
┌───────────────────────────┐
│ 1 · Pick / shape the yType│  standard catalog FIRST;
│    (schema-first)         │  custom only when none fits
└─────────────┬─────────────┘
              ▼
┌───────────────────────────┐
│ 2 · Inheritance           │  must resolve to /ytypes/base/;
│    validate vs meta-schema│  child overrides parent on conflict
└─────────────┬─────────────┘
              ▼
┌───────────────────────────┐
│ 3 · yObj / .yobj          │  demo yObj validates against the schema;
│    instances              │  logical paths ONLY (no URLs/buckets)
└─────────────┬─────────────┘
              ▼
┌───────────────────────────┐
│ 4 · LBFS lookup paths     │  folders = /ytypes/list/; inbox/files/objects
│    layout + sharding      │  week-shard; shard GROWING folders up front
└─────────────┬─────────────┘
              ▼  hand-offs
  publish the type → yettagam-yip-submission ─▶ yettagam-yip-governance
  list yObj as chain state → mnem-chain-acl · chain infra → metarium-*
```

For any multi-step run, render the suite-standard progress panel (✅ ▶️ ⬜ ❌, `[n/m]` counter, re-render
the whole block at each milestone, stable step numbers — see `skills/README.md`). Example, mid-design:

```
Design "recipe-card" yType                                [2/5]
  ✅ 1  standard catalog checked — no standard fit, going custom
  ▶️ 2  inheritance /ytypes/base/ — validating vs meta-schema…
  ⬜ 3  demo yObj validates (logical paths only)
  ⬜ 4  LBFS layout — growth checked, folder list sharded if unbounded
  ⬜ 5  design checklist pass
```

## Vocabulary

- **yType** — a JSON schema/type definition (a `.ytype` file). The "y" is silent.
- **yObj** — a concrete object instance that validates against its yType's `schema` section.
- **LBFS (List-Based Folder System)** — every folder is a `/ytypes/list/` yObj. Navigation resolves lists down the path; a folder contains files *or* sub-folders, never both.
- **VFS / lookup path** — the logical path of an object. The lookup_path → physical storage (GCS) mapping is private and lives outside yObjs.

## Three-layer chain of trust

1. **Meta-schema** — `https://yettagam.net/ytype/1.0.0/schema.json` validates every `.ytype` type definition.
2. **yType definitions** — each `.ytype` references the meta-schema via `$schema` and carries a `schema` section.
3. **yObj instances** — validate against their yType's `schema` section.

Nothing is trusted until it validates: every generated or persisted yObj must validate against its selected yType schema **before** it is returned, cached, or used for folder navigation. Reject or mark invalid any yObj/yType whose ancestry cannot be proven back to `/ytypes/base/`.

## URL patterns and discovery

| Resource | URL |
|---|---|
| Type index (machine-readable) | `https://yettagam.net/ytypes/index.json` |
| Meta-schema | `https://yettagam.net/ytype/1.0.0/schema.json` |
| Type template | `https://yettagam.net/ytype_template/1.0.0/schema.json` |
| Versioned permalink (immutable) | `https://yettagam.net/ytypes/{name}/{version}/{name}.ytype` |
| Latest alias (mutable) | `https://yettagam.net/ytypes/{name}/latest.ytype` |
| Directory shorthand (use in `inherits_from` and `ytype` refs) | `https://yettagam.net/ytypes/{name}/` → logical form `/ytypes/{name}/` |
| Agent metadata endpoint | `https://yettagam.net/agent-context/` |
| Integration guide | `https://yettagam.net/integration/` |

## Standard yType catalog (17 types, all v1.0.0)

Abstract types (inherit, never instantiate):

| yType | Inherits from | Purpose |
|---|---|---|
| `base` | — (root) | Base type all types ultimately inherit from |
| `ibase` | `/ytypes/base/` | Adds a standard thumbnail image |
| `media` | `/ytypes/base/` | Points to a single `source` path |
| `imedia` | `/ytypes/ibase/` | media + thumbnail imports from ibase |
| `platform_specific` | `/ytypes/base/` | Base for platform URL archives (YouTube, X, …) |

Concrete types:

| yType | Inherits from | Purpose |
|---|---|---|
| `list` | `/ytypes/base/` | List of yObjs — **every LBFS folder is one of these** |
| `document` | `/ytypes/media/` | Text-based content |
| `audio` | `/ytypes/media/` | Audio content (requires `duration`) |
| `video` | `/ytypes/media/` | Video content (requires `dimensions`, `duration`) |
| `image` | `/ytypes/imedia/` | Image content (requires `dimensions`, `thumbnail`) |
| `commit` | `/ytypes/base/` | Cryptographically signed commit summary of LBFS/VFS operations |
| `url` | `/ytypes/base/` | Archived web URL with metadata |
| `x_tweet` | `/ytypes/platform_specific/` | X (Twitter) tweet archive with downloaded media |
| `youtube_video` | `/ytypes/platform_specific/` | YouTube video archive with downloaded media |
| `exhibition` | `/ytypes/base/` | Exhibition content |
| `venue` | `/ytypes/base/` | Venue content |
| `vr_device` | `/ytypes/base/` | VR device content |

In this repo the catalog is learned once offline into [src/config/yettagam_ytypes_catalog.json](../../../src/config/yettagam_ytypes_catalog.json) (via [scripts/yettagam_learn_ytypes.py](../../../scripts/yettagam_learn_ytypes.py)); agents use that baked contract instead of fetching live on every request. Refresh the catalog from `index.json` when types change.

## Design rules

Single construction + validation gate (no hand-rolling) — the load-bearing rule:
- A yObj has exactly **two** legitimate entry points into a codebase: **one factory** that builds the dict
  (`{"ytype": ..., ...}`) and **one gate** that schema-validates it before it is persisted/sealed. Every
  write path — regardless of how many distinct yTypes an app has — calls through these two, never
  constructs `{"ytype": ...}` inline and never persists without validating first.
- **Constructing IS the risk surface.** A hand-rolled dict literal can silently drop a required field, typo
  a `ytype` string, or omit a field the schema gained in a later version — and once written it is sealed
  into **immutable, content-addressed storage forever**. There is no "fix it in prod" for a yObj; the only
  correctness backstop is that it never gets constructed wrong in the first place.
- **A construction site that never reaches the validation gate is worse than one that hand-rolls the dict
  but still validates it.** Bypassing the *factory* is a style smell; bypassing the *validator* means
  literally nothing checks the object before it seals — the exact gap `content.schema.py`'s own docstring
  names ("the gap that let the uuid-less root and the hand-rolled service/device yObjs through").
- When reviewing or designing ANY new yType-producing code path, ask explicitly: *(a) does this go through
  the shared builder, and (b) does the object it produces pass through the validation gate before the
  write/seal call?* If either answer is no, that is a finding to fix before the code ships — not a "future
  cleanup." **The gate to call is `content.schema.validate_yobj_strict(yobj, load=…)`** — never bare
  `validate_yobj`, whose defaults (`require_schema=False, strict=False`) silently pass an undefined ytype
  and leave the top level open.
- **Two traps this rule used to state wrongly** (corrected 2026-07-28; full treatment in
  **com-mnem-data-modelling-auditor** §2):
  - **`strict=True` alone is a NO-OP for an unbundled ytype** — there is nothing to close against, so a
    book-local type stays lenient unless `require_schema=True` is ALSO set. A reviewer who checks "is it
    strict?" and stops has verified nothing. The flags are not independent, which is exactly why
    `validate_yobj_strict` exists and cannot be called half-armed.
  - **"always strict" is not quite the policy.** ~13 call sites legitimately want `require_schema` WITHOUT
    `strict` — a leaf whose top level is deliberately open for descriptive fields (`content.leaf`'s document
    and media leaves). The real policy is two-tier: **closed vocabulary ⇒ strict; deliberately descriptive
    content ⇒ open, and annotated `# strict-exempt: <field(s)> — <why>`** so the next reader can tell intent
    from oversight. Track the migration with `ops/strict-validation-ledger.py`.
- **The gate is not structural, so it can regress silently.** `TreeBook.file(path, data, ytype=…)` takes raw
  bytes plus an arbitrary ytype string and validates **nothing** — same for `file_many`, `apply_leaves`,
  `kilai.stage`, and `book_write.seal_add_action`. Enforcement lives only in the *callers*. Any new caller of
  `TreeBook.file` bypasses validation with no warning; that is the mechanism behind the case study below.
- **Case study (2026-07-20, mnem-archivist):** an audit surfaced **45 construction sites across the app +
  physical-infrastructure layers hand-rolling `{"ytype": ...}` dicts outside the shared factory**, of which
  **24 never called the validation gate at all** — the entire app-infrastructure surface (channel configs,
  Cloud Run services, domain mappings, subscriptions, products, policies, app roles/registry) was sealing
  yObjs with zero schema check. This was invisible for months because each hand-rolled builder *looked*
  correct in isolation; it only surfaced when a schema change (adding a new required field, `ytype_version`)
  needed to reach every write path and couldn't, because most of them were never wired to the gate that
  would apply it. Don't let this precedent repeat: a new app/feature is exactly the moment to wire the
  builder + gate correctly, since retrofitting N call sites later is strictly more expensive than writing
  them right once.

Schema-first:
- Learn standard yTypes (from yettagam.net or the versioned local catalog) **before** designing objects.
- Pick the best-fitting **standard** yType first; only declare a custom yType when no standard one fits.
- Never invent UI-only fields inside a standard yObj unless its schema permits them (`additionalProperties` / `extra_metadata`).
- Validate every demo yObj against the live or cached yType schema before trusting it.

Inheritance (custom yTypes):
- Choose inheritance **before** schema design. Every custom yType must inherit from `/ytypes/base/` directly or via a chain that resolves to it — no orphan types.
- Inheritance resolves by merging parent and child schema definitions; child properties override parents on conflict.
- Validate the custom yType against the meta-schema, and validate at least one demo yObj against it.

Logical/physical separation (hard rule):
- yObjs contain **only logical LBFS/VFS paths**. Never external URLs, signed URLs, raw GCS URLs, bucket names, or object names inside a yObj.
- The lookup_path → physical GCS object mapping lives in private datastore/storage records. Worker inputs/outputs may carry private paths; generated yObjs may not.

LBFS layout and dynamic generation:
- Raw uploads land first in `inbox/W<week-number-from-unix-start>`.
- Organized source files: `files/W<week>/<parent_path_hash_first4>/filename.extension`.
- Organized metadata objects: `objects/W<week>/<parent_path_hash_first4>/filename.extension.yobj`.
- Any lookup ending in `.yobj` is generated dynamically on request and may be cached for 7 minutes; folder-level updates burst the relevant folder/list caches.
- Folder `.yobj` responses always use `/ytypes/list/` and are generated from the actual list.ytype schema.
- A folder's list yObj is **content-addressed**: its blake3 digest *is* its kuri. Designing/validating the list yObj is this skill; the on-chain cascade (recompute leaf→root, mark as arikuri, promote the root list yObj's kuri to the book's `root_kuri` / custodian metadata) is [mnem-chain-acl](../mnem-chain-acl/SKILL.md).
- Never post to an existing lookup path by default — overwrite only when `force=true` is explicit.
- While metadata extraction is pending, return a schema-valid `/ytypes/base/` placeholder (name/label indicating processing), then regenerate with the best-fitting standard yType once extraction completes.

Folder-list scalability (shard a GROWING folder — never leave it linear):
- Whenever you design a yType that is a **folder whose child sub-yObjs grow over time**, decide the shard layout **up front**. A single flat folder (`<folder>/<id>.yobj`) is an anti-pattern at scale: the folder's `/ytypes/list/` yObj is O(N), so **every** add rewrites (and every read re-fetches + re-verifies) an O(N) list. Fine for a bounded set; a smell for an unbounded one — always ask "how many of these over the system's life?" first.
- Shard into a **bounded fan-out**; pick the axis by access pattern. The house styles are **registered by number as YFF-n (yettagam folder format)** — reference styles by id (registry + rationale: mnem-archivist `docs/timeline-app-design.md`):
  - **YFF-0 flat** `<folder>/<id>` — the registered ANTI-PATTERN for anything that grows; bounded sets only.
  - **YFF-1 weekly** `W<week>/<id>` (week number from unix epoch) — low-cadence appends (≤~10/week); the upload `inbox`/`files`/`objects` convention; the personal-timeline default.
  - **YFF-2 monthly** `<YYYY-MM>/<id>` — sparse appends.
  - **YFF-3 daily (date shard)** `<YYYY-MM>/<DD>/<id>` — for time-ordered, append-heavy sets a resumable loop processes (e.g. `conversations/`, `requests/`). Order is chronological; each add rewrites only the small day/month list.
  - **YFF-4 hash-prefix** `<aa>/<bb>/<id>` (the id, or `blake3(key)`) — for keyed/random access needing balanced fan-out with no natural time order (e.g. `principals/`, `addresses/`). Lookup by key is a deterministic path.
  - When a book lets the user choose the style up front (e.g. a timeline sized by expected posting frequency), record the chosen YFF id in the book's manifest yObj; changing style appends a `format_epochs` entry — never retrofit existing shards.
- Pair the shard with a **resumable, shard-PRUNING cursor**: the leaf path encodes `(shard-key, id)`, so a lexical `path > cursor_path` compare prunes every earlier shard **without decrypting it** → O(new) resume, not O(total). Carry the cursor as `(shard-key, id)`. This is the `list_requests` / `list_conversations` pattern.
- Learned the hard way: `requests/` first shipped as a flat `requests/<uuid>.yobj`, then had to be date-sharded and given a shard-pruning cursor after the fact. Design it sharded the FIRST time.
- **The shard must be on the folder that GROWS.** Nesting a flat folder under a shard prefix does not bound
  it: `/tenants/<aa>/<bb>/documents/<id>.yobj` is a violation, because `documents/` is what accumulates. The
  mechanically enforced rule is *the leaf's IMMEDIATE PARENT is a shard bucket* —
  `content.shard_audit.classify_path(p)["sharded"]`, and **not** `bool(...["shard_styles"])`, which reports a
  shard *anywhere* in the path and so passes the example above. Rule + families + blind spots:
  **com-mnem-data-modelling-auditor** §3.

No counters, ever — counts are subtree leaf counts (folder-state):
- **Never store a number that counts things.** A stored counter is a second copy of the truth that WILL
  drift from the data (missed increment, double decrement, partial replay). Every count the system needs
  must be obtainable as **the leaf count of a sub-tree** — counting IS listing.
- Corollary: **model STATE in the PATH, not in a mutable field**, whenever you'd otherwise filter-then-count.
  Split the folder by state (`<thing>/active/…` vs `<thing>/rotated|revoked|retired/…`, each sub-folder
  YFF-sharded per the table above) and make a state transition **MOVE the leaf** (file under the new state,
  unfile under the old, one anchor). Then "how many active X" = count `X/active/` leaves; the transition is
  atomic in the tree; and terminal states can carry extra fields (e.g. a rotated seat's
  `rotated_at`/`rotated_to`) without polluting the active schema.
- A status FIELD (`status: active|revoked` re-filed in place) is acceptable only when you never need
  per-state counts/listings at scale and the version trail is the point (e.g. `decision_policy`'s
  consumption audit). If you'll ever ask "list/count the active ones", folder-state is the design.
- Worked examples: the custodian member registry (`members/active/<aa>/<bb>/<uuid>.yobj` vs
  `members/rotated/…` — rotation moves the leaf; a rotated address is NEVER reinstated, enforced at
  file-time) and app roles (`app_roles/active/…` vs `app_roles/revoked/…`) — see
  mnem-archivist-operator §"App roles" / §"Seat-time records".
- **A transition is not finished when the leaf has moved.** Anything that POINTS AT the old path —
  a facet leaf, an ordering index — must move in the same anchor, or the record becomes present and
  unfindable at once. And the re-file must carry the STORED bytes, not the caller's copy of them.
  Both traps are worked through in §"What a live build taught this skill" below.

## What a live build taught this skill (OAR residency, 2026-09)

Nine people, thirteen books, seventeen book-local yTypes, six adversarial review rounds. Each item
below was a DEFECT that passed review until something mechanical caught it — so each is written as the
check, not as the principle.

### `x:enum` IS NOT ENFORCED BY ANYTHING — wall it in the factory

`x:enum` is a yettagam extension keyword. `jsonschema` ignores unknown keywords and
`content/schema.py` never reads it, so **every "closed vocabulary" you declare is decorative** unless
something checks it. Measured, not assumed: a record with `source_type="TOTAL-NONSENSE"` passed
`validate_yobj_strict` without complaint.

The estate knows this (`physical/app_role.py`: *"jsonschema's x:enum is a hint, not a wall"*) and
hand-writes a check per builder. **With one factory you can do better — wall them mechanically:**

```python
from content.schema import resolve_schema          # the EFFECTIVE schema, inheritance merged
schema = resolve_schema(record["ytype"], load=book_local_resolver(...))
for field, spec in (schema.get("properties") or {}).items():
    allowed = (spec or {}).get("x:enum")
    if allowed and record.get(field) not in allowed:
        raise ...        # and handle `type: array` + `items.x:enum` separately
```

**`resolve_schema`, never `doc["schema"]`.** A type doc carries only its OWN properties, and
vocabularies are inherited: `hardware.ytype` declares `connection_interface` with an `x:enum`, and
`device` / `vr_device` inherit it. Walking one doc therefore walls the fields the type happens to
declare and silently ignores every inherited vocabulary — the wall passing while observing nothing,
inside the section that names that failure. Measured, after the first version of this snippet did
exactly that.

Driven off the schema, a vocabulary added next year is walled the moment it is DECLARED, with nobody
remembering to add a check. Two traps: an unresolvable ytype must RAISE rather than skip every check
(a wall whose failure mode is "wall removed" is not a wall), and a string where a list of vocabulary
values belongs iterates CHARACTER BY CHARACTER, so the refusal names a character and reads as nonsense.

### The shard rule's PROXY is not the shard rule

`classify_path(p)["sharded"]` asks whether the leaf's IMMEDIATE PARENT is a shard bucket. That is a
proxy for the real rule — *no folder grows unbounded* — and the proxy is wrong for one legitimate
shape: a record that accumulates interactions gets its own subtree (`posts/<aa>/<bb>/<id>/post.yobj`
beside `replies/`). There the thing being PLACED is the entity FOLDER; `<id>/` holds a fixed handful of
names, and what grows is `posts/`, which is what must be sharded.

**AND THE REFINEMENT IS DANGEROUS ON ITS OWN**, because asking the classifier about the parent folder
also passes `/tenants/<aa>/<bb>/documents` — the exact violation this file forbids two sections up.
Two walls beside the idea are what make it safe in practice: a **CLOSED set of manifest
filenames** (only a leaf named `post.yobj` / `session.yobj` / … re-points the question at its folder,
never any leaf in a subtree), and a **declared-flat list** naming each folder that is bounded on
purpose and why. Without both, this "refinement" is a licence. With them it is a rule. If you take
one paragraph from here, take that: **write the exemption as a closed list, or do not take the
exemption** — and for the general case, defer to com-mnem-data-modelling-auditor §3, which frames it
more safely than a summary can.

And check it with a SWEEP over every branch that produces a path, not by reading. THREE folders were
flat in a design whose own docstring stated the rule correctly — the author had annotated none of
them, because reading is what produced the mistake.

### A state transition must carry the RECORD'S REFERENCES with it

"State in the path" means a transition MOVES the leaf. If search is folder-shaped (facet leaves, an
ordering index), those leaves were written pointing at the OLD path — so after `open` → `done` the
search returns a pointer that resolves to nothing. The record is simultaneously present and
unfindable, which is worse than absent because nothing reports it. **Re-file the references in the
same window as the move.**

### A move must re-file the STORED bytes, never the caller's copy

The sharp one, found by an adversarial probe. If a move re-seals whatever dict it is handed and the
path is derived from `uuid + recorded_at + state`, then **every content field is free to change while
the path stays put** — so "move this record's state" becomes a way to rewrite its content, under its
original author's name, in their own book.

**The property to enforce is PLAINTEXT equality, and emphatically NOT kuri equality.** Sealing is
nondeterministic — a fresh random nonce per seal, with the kuri taken over the SEALED blob
(`content/book_write.py`: *"two calls with identical bytes yield DIFFERENT kuris"*, and measuring
confirms it). So a re-filed leaf always has a NEW kuri and is anchored under whoever MOVED it, while
the record's `author` field still names the original author — which is what a move IS. An earlier
version of this section claimed the kuris match and the author's signature therefore already covered
the re-filed bytes; that is false, and it would send a reader to write a guard that can never pass.
Read the bytes back from the book and re-file THOSE: the guarantee is that the record still says the
same thing, never that it carries the same address.

Two more, both discovered the same way. **A delete does NOT verify presence, and does NOT pin the leaf
it saw** — `kilai.stage_delete` records an unpinned retirement (`record_delete`'s `expected_leaf_kuri`
defaults to `""`, and `replay_delta` only pins `if a.leaf_kuri`), so it removes whatever is at the path
and no-ops silently on an absent one. A "the leaf is there" guard wrapped around it can never fire. The
pinning, presence-checking lane is `ActionSession.delete`, and that distinction is the whole finding.

**AND THE WAY THIS ENTRY WAS FIRST WRITTEN IS THE LESSON.** An earlier version said `stage_delete` pins
the leaf — because its own docstring says so, verbatim, and I read it instead of measuring it. The
docstring is wrong (an upstream bug worth its own issue). A section about checks that observe nothing
had its correction sourced from a claim nobody had run. Measure the mechanism, including when the
mechanism describes itself.

### References, never copies

A facet or index leaf points at the record; it does not contain it. A copy forks the truth from what
it points at — edit the record and the copies go stale with nothing saying which is current. **The apparent exceptions are not "rebuilt wholesale", and assuming they are makes this a licence.** A
`book_summary` is filed precisely where the source book is UNREADABLE to its holder, so they cannot
regenerate it; a directory card has no regeneration function at all. What makes both safe is neither
copying nor regenerating — it is that each carries a MEASURABLE STALENESS PIN (`as_of_root_kuri`, with
a `summary_is_stale` check) plus a sweep that acts on it. So the exemption is not "a cache is fine"; it
is **a copy must carry the source root it was taken from, and something must compare that root**. Same
closed-list discipline as the shard exemption above: if you cannot say what makes your copy checkably
current, you have a fork, not a cache.

### FILE THE TYPE DOCS INTO THE BOOK, and negotiate their version

Book-local types are not in the global bundle, so a record declaring `/ytypes/<your_type>/` resolves
only because your process handed the validator a doc from memory. **A reader in 2031 with the book,
the key, and none of your code gets "no schema for ytype" on every leaf** — the archive depending on
its own tooling surviving, which is the dependency the format exists to remove. File them into `/.ytypes/`
**before or with** the first record — noting that `book_local_resolver` cannot see a doc that is still
unanchored in the same window, so the writer must carry its own `load` for that first write (which is
exactly why `stage`/`record_add` take one).

Then do not write them unconditionally. Use `content.book_local_types.local_type_state` — `absent` /
`stale` / `current` / `ahead` / `major_mismatch` — and **`major_mismatch` is HANDS-OFF IN BOTH
DIRECTIONS**: a non-additive gap is not an upgrade to apply nor a downgrade to refuse, it is a
migration a person performs. An older deployment re-filing its OLDER doc strips
properties the newer code's records depend on, and because `file_record` validates `strict=True`
against the BOOK's copy, the damage shows up as records being REJECTED — which reads as a bug in the
writer rather than in the type. A book whose copy is NEWER is left alone: downgrading invalidates real
data, refusing hard-breaks the deployments that are ahead.

### Validate at BUILD time, not only at seal

One factory and one gate is the rule; calling the gate INSIDE the factory is the refinement. An
invalid record that can be built, passed through three modules and refused at the write is a refusal
that arrives a long way from the mistake — and any path that stops short of sealing never refuses it.

### Placement follows who must WRITE, not who may read

Reading is solved by moving a copy up; writing is not solved by anything. A record placed in a book
its author holds no key for cannot be written AT ALL. The worked case: peer feedback filed into an
artist's own book, where peers hold no key — the whole feature was unwritable on paper and nobody
noticed, because the design read as generous rather than as impossible.

Its mirror: a note addressed to ONE person, filed where a group can read it, has already been
disclosed by the time anyone notices. **Ask "who must write this" and "who does this book disclose it
to" as two separate questions.**

### Visibility is enforced by the BOOK — so say what your smallest unit is

A book is the unit of encryption **for ordinary records**, and for those it is the smallest thing
whose visibility is enforced. It is NOT the smallest mechanism in the estate: `content/mail.py` does
per-recipient envelope encryption inside ONE shared book, and `keygrants` / `keywrap` seal a payload
to a single recipient's key. A designer reading the flat claim would build a book per recipient and
call it necessary. What is true is narrower and still load-bearing: **a record you file through the
ordinary write path is disclosed at its book's level**, and nothing about that path is per-field or
per-reader. Two consequences people get wrong:

- **Per-FIELD visibility cannot be expressed.** A profile is one leaf in one book, so a
  `field_visibility` map is at best a request to the UI. Shipping it as though it were enforced turns
  a model gap into a promise made to a person about their own contact details.
- **Say who holds the key, not who the record is about.** A table reading *"private — the artist
  alone"* was false where it mattered most: the deployment holds every book's content key, because it
  signs and seals on the participants' behalf and they hold no keys. `private` meant private from the
  other participants, not from the software. If a person will rely on the word, the honest sentence
  belongs beside the consent wording, not after it.

### Guard the field names MECHANICALLY

A placement module read `in_reply_to_id`, `project_id` and a `person_id` field — none of which any type
declared. `record.get()` answers `None` for a field that does not exist, so each failed SILENTLY:
comments filed under an empty parent id, projects under their uuid. Nothing raised.

Reasoning is what produced the bug, so the guard does not reason — it reads the field names out of the
module's source and requires each to be a declared property of some type:

```python
read = set(re.findall(r"record\.get\(\s*[\"']([A-Za-z_]\w*)[\"']", src))
assert read, "the guard matched NOTHING — it is passing without looking"   # the line that matters
assert not (read - declared)
```

**That first assert is not decoration.** The regex sees `record.get("x")` and nothing else: against
`record["x"]`, `rec.get("x")` or `record.get(var)` it yields an empty set, and `not (read - declared)`
is then trivially true. A guard that passes because it found nothing is `bool(shard_styles)` again,
inside the section that condemns it — so assert it FOUND something before trusting what it says about
what it found, and widen the pattern to whatever accessor the module actually uses.

### EDGES ARE PART OF THE TYPE, and they are designed with it

**Design the `graph[]` edges at the same time as the fields, and write them at the same moment as the
record.** Not as a later enrichment pass, not as something a read surface infers from a matching
field — as part of what the record IS.

**Why at write time.** A relationship reconstructed afterwards is a GUESS. The code doing the guessing
has to decide that `author == the address on some profile` means "this person made this", and that
inference is invisible, unversioned, and wrong the first time two records share a field by coincidence.
An edge written by the hand that made the record is a CLAIM by the party who knew. Backfilling also
means walking the archive, which is the cost the folder-shaped search design already refuses.

**The vocabulary is CLOSED** — `content.predicates.CLOSED_PREDICATES`, across
`owl/rdfs/skos/cause/intent/axiom/spatial/temporal/part/rel` plus `custody`/`identity`. An edge is
`{predicate, ytype, ytype_label, yobj, yobj_label}`, ALL FIVE REQUIRED (the base schema enforces it),
and exactly ONE authoritative direction is stored. **Reverse edges are derived at read time and never
written**, so "what did this person make" is a query and can never disagree with the forward edge.

Three rules that decide the design, in order of how often they are got wrong:

1. **Nothing the PATH already says should be an edge.** A record at `/projects/<id>/…` does not need an
   edge to its project; adding one creates a second place for the same fact to be wrong. Edges carry
   what the tree cannot — which is every relationship that crosses a folder, a book, or a type.
2. **An edge may point at a record the reader cannot open**, and in a multi-book design that is normal
   rather than an error. Render it as *a reference you cannot follow* — never as broken, and never as
   nothing. The existence of the relationship is usually disclosable even when its target is not, and
   hiding it makes the archive lie by omission about its own shape. Decide per predicate which of those
   two it is, at design time.
3. **Pick the predicate for what it ASSERTS, not for what is convenient.** `rel:references` is the
   honest default for "this mentions that". `cause:prerequisite` says the earlier work was NEEDED for
   the later one — a claim about the world, not about filing, and the one an author should make
   deliberately.
   `rel:depicts` (yettagam 4.1.0, YIP-0037) runs from a media record (an image, video or audio yObj) to
   the person, thing, place or event it SHOWS or RECORDS: "this photo shows X". Use `rel:references`
   when the record cites or mentions X as a source; use `rel:depicts` when X is what the media is of.
   A photo taken AT an event links to it with `temporal:during`; keep `rel:depicts` for what the frame
   actually shows. Store only that direction; "X appears in" is a read-time reverse query, never a stored edge.
   The intake round that writes these edges on every batch, and the entity records they point at, is
   **mnem-graph-review**.

**A worked set beats a rule**, so enumerate the edges a design needs before the first type ships —
an upload to its maker's profile, a citation to its source, a reply to what it answers, a selection to
what it selects. A type that ships without its edges is one whose records are already written by the
time anybody notices they carry no relationships, and those records are the ones nothing can repair.

**AN EDGE NEEDS ITS OWN FACTORY, for the same reason a record does — and you will not predict this
one, so take it from the build that found it.** The package-wide guard against hand-rolled records
(the one that greps for a `{"ytype": …}` literal outside the factory) fired on a module that built no
records at all. It was building EDGES, inline, and an edge carries `ytype` and `ytype_label` — so it
wears a record's shape and trips a record's guard. The instinct is to exempt the file. That is exactly
backwards: the guard had found a real instance of the defect it exists to catch, one namespace down.
Every argument for a single record factory transfers without modification — five required fields that
a caller can silently omit, a closed vocabulary a caller can silently step outside, and a result that
seals into immutable storage where nothing can fix it. So: **one `edge()` builder beside `build()`,
checking the five fields and the closed predicate set, and no module outside it naming those keys.**

Two details that builder should own, both cheap only before the callers exist:

- **Check the predicate in the FACTORY, not only at seal.** The schema can refuse a bad predicate, but
  only once the record is built, and it reports an enum violation at an array index. The factory can
  say *this predicate is not in the vocabulary, and the vocabulary is closed — widening it is a YIP,
  not a keyword argument*, which is the sentence that stops the caller doing the wrong thing next.
- **Refuse a self-edge.** It needs the source path, so it is a parameter the factory must ask for and
  callers must pass. A record referencing itself is permanent once sealed and makes a backlink walk
  cycle on a record that looks fine read on its own.

### The recurring shape, named

Across six review rounds the failure was **never a wrong idea**. It was a check that read correctly and
observed nothing: `bool(shard_styles)` reporting a shard anywhere above; `path.endswith(MANIFESTS)`
matching `bestpost.yobj`; a guard reading `stack.config.keyring_paths` where the field lives on
`stack`; a scan of the IMMEDIATE writer's buffer on a BATCHED lane; `except Exception: return "absent"`
turning a version check into a constant. Every one of them passed review by reading. Every one was
caught by something mechanical — a sweep, a probe, a mutant.

**When you write a check, ask what it would observe if the thing it checks were absent — and then
arrange for it to be absent and look.**

## Authoring shapes

A custom yType (all fields required):

```json
{
  "$schema": "https://yettagam.net/ytype/1.0.0/schema.json",
  "$version": "1.0.0",
  "$role": "type-definition",
  "name": "my-custom-type",
  "label": "My Custom Type",
  "description": "a custom type for my application",
  "kind": "concrete",
  "final": false,
  "singleton": false,
  "inherits_from": ["/ytypes/base/"],
  "definition": {},
  "schema": { "type": "object", "properties": {} }
}
```

A yObj instance (reference types by directory path):

```json
{
  "ytype": "/ytypes/image/",
  "ytype_label": "Image",
  "name": "my-photo",
  "label": "My Photo",
  "description": "a photograph",
  "graph": []
}
```

Runtime validation: fetch the `.ytype`, extract its `schema` section, run JSON Schema validation (e.g. `jsonschema.validate(obj, type_def["schema"])` in Python, AJV in JS).

## propertyBook specifics

- Every upload reserves exactly one Yettagam metadata yObj. Upload yTypes in use: `document`, `image`, `audio`, `video` — required fields per type are baked in [src/config/yettagam_ytypes_catalog.json](../../../src/config/yettagam_ytypes_catalog.json) (`propertybook_upload_ytypes`).
- Agent-proposed facts go in `metadata.extra_metadata`; propertyBook nests them under `yObj.extra_metadata`. Structured fields (dimensions, duration, thumbnail paths) use the schema's own fields, not extra_metadata.
- Folder hierarchy is capped at 1000 files per leaf; uploads shard by week (`W<n>` from unix epoch) plus the first 4 chars of the parent-path hash.
- Related code: [src/services/yettagam_ytype_catalog.py](../../../src/services/yettagam_ytype_catalog.py), [src/services/yettagam_agent_tool_service.py](../../../src/services/yettagam_agent_tool_service.py), [scripts/yettagam_agent_tools.py](../../../scripts/yettagam_agent_tools.py), tests in [tests/test_yettagam_ytype_catalog.py](../../../tests/test_yettagam_ytype_catalog.py).
- The operational/runtime rules (upload handling, datastore writes, cache bursting) live in the attachable datastore skills exported at [agents/skills/](../../../agents/skills/) — this design skill informs how to *design* objects, schemas, and one-off tools (validators, extractors, thumbnailers) that those operations call; it is not the uploader itself.

## Design philosophy (why it looks this way)

- **Sovereignty without isolation** — own your data and formats; use cloud infrastructure knowingly, not dependently.
- **Preservation-ready** — simple, immutable, self-describing formats (schema + JSON) outlive any third-party platform.
- **Modules that don't change** — each layer does one thing dependably; history is immutable and so is the format, because the design is simple.
- **Validate before trust** — the chain of trust from meta-schema to instance is what makes cached, dynamically generated, and federated data safe to use.

## Checklist for any yettagam design

1. Does a standard yType fit? (Check the catalog/index first.)
2. If custom: chosen inheritance? Resolves to `/ytypes/base/`? Validates against the meta-schema?
3. Does at least one demo yObj validate against the chosen yType's schema?
4. Any physical URL/bucket/object name inside a yObj? (Must be none — logical paths only.)
5. Folders are `/ytypes/list/`, files-or-folders never mixed, lookup paths follow the inbox/files/objects week-shard layout?
6. Overwrites gated on explicit `force=true`? Pending extraction returns a valid `/ytypes/base/` placeholder?
7. **Does this folder-list GROW unboundedly?** If yes, is it **sharded** (date `<YYYY-MM>/<DD>/` for time-ordered/append; hash-prefix `<aa>/<bb>/` for keyed access) rather than a flat O(N) folder, and does its reader use a resumable shard-pruning cursor? (Don't ship linear then retrofit.) Check it mechanically — `classify_path(p)["sharded"]` must be True, i.e. the shard is on the folder that GROWS, not merely somewhere above it.
8. **Does every write path for this yType go through the shared factory AND call `validate_yobj_strict(yobj, load=...)` before the persist/seal call?** No inline `{"ytype": ...}` construction that skips either, and no bare `validate_yobj` (its lax defaults silently pass an undefined ytype). If a leaf's top level must stay OPEN for descriptive fields, that is allowed — but annotate it `# strict-exempt: <field(s)> — <why>` rather than leaving it ambiguous. (See "Single construction + validation gate" above — this is the rule that prevents the 45-site hand-roll precedent from repeating.)
