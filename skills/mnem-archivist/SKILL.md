---
name: mnem-archivist
expose: operator
description: >-
  mnem-archivist — the INTAKE skill for "keep this for future reference": any
  task shaped like *download this / save this link / store this file on my
  drive / archive this for later* is taken over by this skill. Use this WHENEVER
  the user hands over external material to be kept — a video, a paper, an mp3, a
  page, a dataset, an artifact from a chat — and the real questions are **what
  may we DO with it** and **where does it go so it is found again**. It resolves
  the LICENCE FIRST — recorded faithfully, and enforced at **publication rather
  than intake**, so a `personal-reference` tier admits any licence and marks the
  item `non_distributable` while the redistributive tiers keep their floors (a
  refusal there, with a clear report, is a successful run). It offers THREE base
  folders drawn from the tree the principal can actually reach plus a box for
  their own, date- or uuid-shards below it, and loops until the ONE
  validation passes — **the folder that will HOLD the item must be a shard
  bucket** (a shard higher up the path does not bound it). Every judgement call
  is recorded with the deciding MODEL NAMED, and
  everything for ONE item lands in ONE date-sharded folder — the media, its
  companions, a `.license.md`, and the `archive_process_report` (yObj + a
  rendered `.md`), all in the same commit. The tier policy is the ARCHIVE
  OWNER'S setting, not a recommendation this skill makes on their behalf.
  It DECIDES; it does not reimplement mechanics —
  archive contact goes through **mnem-kilai**, the day-to-day file/retrieve verbs are
  **mnem-archivist-file**, and provisioning is **mnem-archivist-operator**. Packaging: mnem-studio
  ships WITH mnem-archivist, which delegates to mnem-kilai; an archive such as mnembyte attaches
  SEPARATELY, from the archive itself, and the studio works with it.
---

# mnem-archivist — intake: may we keep it, and where does it go?

> **Status (2026-07-28): AUTHORED.** The decision discipline is complete and runnable here, and every
> mechanic it *calls* exists today (`content.shard_audit` for both verify steps, `services/index`'s
> `/list` for reading the tree, `physical.directory`'s facets for stats, mnem-kilai for the write).
> Three things it *describes* are **NOT BUILT YET** and are marked **PLANNED** inline wherever they
> appear: folder-level `license_policy` declarations (§2), the archives/books members of `/whoami.yobj`
> plus the role-partitioned keyring layout (§0), and — the important one —
> **the egress enforcement of `non_distributable` (§3) is a policy the archive's tooling must honour, and
> no serving component reads that marker today.** Nothing in this skill silently depends on any of them:
> every step has a stated behaviour for today's repo, and §3 says plainly what does and does not enforce.
>
> **The tier policy in §2–§3 is a SETTING, not doctrine.** Where the licence gate sits — intake or
> publication — is the **archive owner's** call about their own archive, and the publish-gated form
> described here is the setting of the archive this skill was authored in. It is written down so that
> archive's behaviour is auditable, **not** as a recommendation this skill makes on any other operator's
> behalf. If you run a different archive, §2's tiers are the shape of the knob; the position is yours.
> Publishing this file at `mnem.com/skill/mnem-archivist.md` is a separate human gate, and whether the
> publish-gated policy should ship as *suggested* doctrine for other archives is a question that gate
> decides — not this file.

The **intake actant**. Somebody says *"save this for reference"* — a talk, a song, a spec PDF, a dataset —
and hands over a link or a file. That sentence hides two hard questions, and this skill exists to answer
them before a single byte is stored:

1. **What is its licence, and what does that let us DO with it?** — resolved from the source **FIRST**,
   before downloading, and recorded faithfully. The licence does not decide whether we may *keep* the
   thing; it decides whether we may ever *pass it on*. **The gate is at publication, not at intake** (§3).
2. **Where does it go so it is RECALLED?** — one base folder out of the tree the principal can actually
   reach, then a shard. Chosen with the future retrieval in mind, not the current convenience.

Everything else about the run — the seal, the leaf, the cascade, the anchor — is somebody else's job and
this skill does not duplicate it (see **Boundaries**).

> **This is a DECISION skill, not a transport skill.** Its output is a *placement + a verdict + a report*.
> If you find yourself writing push/commit/anchor code here, stop: that is **mnem-kilai**.

> **Prerequisite for the two verify steps.** Both are Python against `content.shard_audit`, so they need a
> `mnem-archivist` checkout on the machine (`cd <checkout>`, `PYTHONPATH=services/content`). If you are
> reading this from `mnem.com/skill/mnem-archivist.md` with no checkout, you cannot run the gate — and the
> gate is not optional. Get a checkout (`git clone` the repo, `ops/setup.sh` is not needed — `shard_audit`
> is a pure module with no dependencies), or ask the custodian to run it. **Do not eyeball the path
> instead.** The 2-char blind spot in §5 is exactly why eyeballing fails.

## The boundary against its two siblings — say this out loud when routing

The three `mnem-archivist*` skills are deliberately disjoint. Nothing below is a synonym for anything above.

| skill | owns | does NOT own |
|---|---|---|
| **mnem-archivist** (this one) | **intake judgement** for externally-sourced material: licence resolution + policy verdict, base-folder choice, shard choice, the sharding VALIDATION, the `archive_process_report` | the write itself, the verbs, any provisioning |
| **mnem-archivist-file** | the day-to-day **verbs** over a provisioned deployment — `file` / `retrieve` / `list` / permalink / commit, sync-vs-lazy, the remote-write lanes | *whether* a file is allowed in, or what path it deserves |
| **mnem-archivist-operator** | the **infrastructure** control plane — chain, store, index, media server, books, ACLs, keyrings, registry | anything about one file |

So: a user asking *"file this contract at `legal/2026-07/x.pdf`"* already knows the path and the rights —
that is **mnem-archivist-file**, straight through. A user saying *"here's a link, keep it"* is **this
skill**, which ends by handing a settled `(bytes, path, report)` triple to mnem-kilai / mnem-archivist-file.
Never run both judgement flows; never let this skill grow a `stack.commit` call.

## Routing — is this a mnem-archivist task?

| The user says… | Route |
|---|---|
| "save / keep / archive this **link**", "download this and keep it", "store this for future reference", "keep this for later" | **this skill** — full flow below |
| "store this mp3 / video / paper / dataset I found" | **this skill** |
| "archive these links at midnight" | **this skill**, once per item (the licence gate is per-file, never batched away) |
| "file this at `<path>`" — path known, material is *ours* | **mnem-archivist-file** |
| "push my staged folder to the book" | **mnem-kilai** |
| "why is this folder unsharded / audit my paths" | **com-mnem-data-modelling-auditor** (owns the rule) |
| "grant X read access", "provision a book", "rotate a key" | **mnem-archivist-operator** |
| "publish this reel publicly with a licence" | **mnem-storyboard** (publication, not archival) |

## Workflow map & progress (render in chat)

Render this map inline in chat when the skill first triggers in a session, when routing is ambiguous, or
when the user asks what's happening; mark the active phase with `▶`.

```
        ┌────────────────────────────┐
        │ 0 · Read the base folders  │  the books whose key is in the ring,
        │   the principal can REACH  │  listed through the INDEX (never a tree-walk)
        └─────────────┬──────────────┘
                      ▼
        ┌────────────────────────────┐
        │ 1 · RESOLVE the licence    │  from the source's own metadata.
        │    (still no bytes)        │  Silence ⇒ `unknown`, never permissive.
        └─────────────┬──────────────┘
                      ▼
        ┌────────────────────────────┐
        │ 2 · Candidate base folders │  3 reachable + a box · think RECALL ·
        │    — the folder sets the   │  the folder determines the TIER, and the
        │    TIER                    │  tier is what governs egress
        └─────────────┬──────────────┘
                      ▼
        ┌────────────────────────────┐   redistributive   ┌─────────────────────┐
        │ 3 · TIER verdict — what    │──────────────────▶ │ SUCCESSFUL EXIT     │
        │     may we DO with it.     │  tier + licence    │ nothing stored, the │
        │ personal-reference admits  │  below its floor   │ report says WHY     │
        │ ANY licence + marks it     │                    └─────────────────────┘
        │ non_distributable.         │
        │ THEN fetch bytes.          │
        └─────────────┬──────────────┘
                      ▼ admitted (personal-reference always is)
        ┌────────────────────────────┐        ┌──────────────────────────────┐
        │ 4 · Shard (date | uuid)    │───────▶│ 5 · VERIFY — the HOLDING     │
        │  new keyword ⇒ suggest/ask │        │  folder is a bucket. THE one.│
        └────────────────────────────┘        └──────────────┬───────────────┘
                      ▲              fails                   ▼ passes
                      └──────────────────────────────────────┤
                          loop, always                       ▼
        ┌────────────────────────────┐        ┌──────────────────────────────┐
        │ 8 · Store — hand off to    │        │ 6 · archive_process_report   │
        │   mnem-kilai, AFTER the    │◀───────│  licence + path + DECISIONS  │
        │   commit-leaf-set gate     │        │  (each one names its MODEL)  │
        └────────────────────────────┘        └──────────────────────────────┘
   §7 runs THROUGHOUT: every judgement above is recorded in the report with its MODEL NAMED
   verbs → mnem-archivist-file · write → mnem-kilai · books/ACLs/keys → mnem-archivist-operator
```

For any multi-step run, render the suite-standard progress panel (✅ ▶️ ⬜ ❌, `[n/m]` counter, re-render
the whole block at each milestone, stable step numbers — see `skills/README.md`). Example, mid-intake:

```
Archive "a conference talk recording" → <archive-name>          [4/8]
  ✅ 1  reachable books read from the keyring + index (2 books, 4 base folders)
  ✅ 2  licence resolved — Standard YouTube License, from the source's own metadata + a control
  ✅ 3  candidates offered — reference/ (personal-reference), internal book (CC-NC floor)
  ▶️ 4  tier verdict — personal-reference admits it, marks it non_distributable…
  ⬜ 5  shard chosen (date, on the talk's own UPLOAD date — not today)
  ⬜ 6  VERIFY: the holding folder is a shard bucket
  ⬜ 7  archive_process_report + .license.md filed beside the media
  ⬜ 8  commit-leaf-set audit gate, then stored via mnem-kilai — report the anchored root
```

## 0 · Read the base folders the principal can REACH

The options you offer are **not invented** — they are folders that already exist in books this principal
can actually open. Derive them, today, in two steps:

1. **Which books can I open?** The content key is **per book** — `KeyRing.key_for(book_uuid)`
   (`services/content/content/keyring.py:186-206`; the module header at `keyring.py:1-10` states the
   per-book-key model). The reachable set is `KeyRing.book_uuids()` (`keyring.py:218`) plus, on an
   intentional single-key deployment, every book (`KeyRing.single`, `keyring.py:180-184`). The secret bytes
   live in the operator's **local vault**, one per `(deployment, ss58)` —
   `~/.mnem/<deployment-slug>/<ss58>/vault.json` (`services/content/content/whoami.py:63-80`); the
   custodian's delivery lands as an in-book grants leaf at `/keyring/<book_uuid>.yobj`
   (`ops/collect-keys.py:201`).
2. **Which folders are in each?** `GET {index}/books/{book_uuid}/list?folder=/`
   (`services/index/index/app.py:207-211`) for the top-level folders, then descend one level at a time.
   The anchored root is `GET {index}/books/{book_uuid}/root_kuri` (`app.py:198-205`).

> **Two properties of `/list` that matter here.** It is **paginated** — `limit` is capped at
> `MAX_CHILDREN_LIMIT` and you page with `cursor` / `next_cursor` until `next_cursor` is `None`
> (`app.py:211,217-218`); a single call is a *page*, not the folder. And it is **ACL-gated** on the signed
> `X-Mnem-Token` + `X-Mnem-Delegation` header pair, verified against the book's listener set
> (`app.py:209-216`) — unsigned requests are served only while the deployment has not set
> `require_list_auth`. Both matter precisely because §4's reason for sharding is the
> ~1000-entries-per-path bound: you must page to know a folder's real size.

> **Read the tree through the INDEX, never by walking the store.** A freshly-built local index is an empty
> shadow and will lie to you ("book is empty") about leaves that are anchored and present — the full
> argument is in **mnem-archivist-file → Retrieve**. Do not `walk_leaves` the store to build a folder list.

**PLANNED, not built — do not look for these and do not tell the operator they exist:**

- A **per-base-folder** ypath recorded against a delivered key. There is no folder scope on a grant: the
  on-chain grants leaf's schema is exactly `{book_uuid, grants}` and nothing else
  (`services/content/content/keygrants.py:34-36`). Keys are per *book*, full stop.
- **`/whoami.yobj` carrying archives / books.** Its members are exactly `operator_address`,
  `enc_public_hex`, `principal_book`, `custodian`, `deployment`, `applications`, `projects`, `updated_at`,
  `seated_at` (`services/content/content/whoami.py:108-113`), and the top level is strictly closed
  (`whoami.py:114-117`). An archives/books member is **plan PR B2's** to-build wording.
- The **role-partitioned keyring layout**
  `<address>/<archive>/<project>/<book>/<role>/keyring` — the operator's *target* design (**plan PR B10**),
  which nothing in this repo writes or reads today.

Present what you found as *reachable base folders*, grouped by book, with the shape each one already uses
(that shape is usually the right answer — a folder that already date-shards should keep date-sharding).

## 1 · RESOLVE the licence first — before you download

**Order is the rule, not a preference: resolve, then decide the tier, then fetch bytes.** Resolving first
is what makes the record honest — a licence looked up after the file is on disk is a licence looked up to
justify a decision already taken. It also means the *refusal* path (a redistributive tier, §3) never leaves
an unlicensed copy behind.

1. **Resolve** from the source's own machine-readable metadata where one exists (the platform's API /
   `--dump-json`-style metadata field, the file's embedded rights tags, a `LICENSE` file, an `SPDX-License-Identifier`
   header, a page's `rel=license` / structured-data markup). Record *where* the claim came from.
2. **Never infer a licence from silence.** No marker found ⇒ the licence is **`unknown`**, not permissive.
   A page scrape that finds no CC marker is *inconclusive*, not a negative.
   A platform's boilerplate terms-of-service ("Standard <platform> License" and its cousins) is **not** a
   reuse grant — it is all-rights-reserved with a viewing permission, and it must be recorded by that name.
3. **Distinguish "no licence" from "not extracted."** A null metadata field is ambiguous on its own. Run
   the same extraction against a source *known* to carry the licence you are looking for; if the field
   populates there, the null on your target is a genuine negative. Record the control in the report.
4. **Record platform terms separately from copyright**, when they differ. A platform's ToS may prohibit
   downloading *regardless* of personal use — that is **contract**, not copyright, and the exposure is
   account-level rather than rightsholder-level. Do not fold it into the licence identifier and do not gloss
   it: name it in the report and tell the operator, so the decision is knowingly theirs. Not legal advice.

Resolving is mechanical-ish; *reading* a compound or bespoke grant is a **judgement call** — record it as a
decision with the model named (§7).

## 2 · Candidate base folders — and the TIER each one puts the item in

**Offer exactly three base-folder candidates + one free-entry box.** The three are drawn from §0's
reachable set; the box lets the principal type a path you didn't think of. Keep this fast — it is a choice,
not an interview.

**Choosing well means thinking about how the file will be RECALLED.** Make this explicit in the offer, and
name the recall route per option — the operator is picking a *retrieval story*, not a folder:

- **How will someone look for this in two years?** By *when* it was published or captured → **date-shard**.
  By *what it is called* or its id → **uuid/hash-shard**. If neither, the base folder is probably wrong.
- **What sits beside it?** A folder whose neighbours are the same kind of thing is findable by browsing one
  level; a folder that mixes kinds is findable only by search.
- **Will the folder still be listable when there are 10,000 of these?** The ~1000-entries-per-path bound is
  the reason the shard exists (see **mnem-app-data-modeling**).
- **Would a NEW base folder serve recall better than any of the three?** This is the one genuine
  intelligence moment in the path step, and it is a plain **yes / no**. If **yes**, define the base folder
  path and the tier it will carry. Either way, **record the decision with the model named** (§7).

### The base folder determines the TIER, and the tier is what governs egress

A base folder does not carry an *admission* rule. It carries a **tier**, and the tier says what the archive
may ever *do* with what sits under it. There are two kinds:

| tier | lives in | admits at intake | what it means downstream |
|---|---|---|---|
| **`personal-reference`** (the default) | the principal's own book | **ANY licence** — `unknown`, all-rights-reserved, platform-ToS-only, everything | every item is marked **`non_distributable: true`** and may never leave (§3) |
| **enterprise · internal** | its **own book** | **CC-NC or better** — at minimum a licence granting non-commercial copying: `CC0`, `CC-BY*`, `CC-BY-SA*`, `CC-BY-NC*`, public domain, self-authored, or an explicit grant | redistributable *internally*; the floor exists because the tier's purpose is to be passed on |
| **enterprise · commercial** | a **SEPARATE book** — never a folder inside the internal one | **NC-free only**: `CC0`, `CC-BY*`, `CC-BY-SA*` (obey share-alike), self-authored, or a written commercial grant on file | redistributable commercially; strictest floor for the same reason |

"Or better" means *fewer restrictions*: `CC-BY` clears a CC-NC floor, `CC-BY-NC-ND` sits at it, an
all-rights-reserved page sits below it. The **redistributive** tiers keep their floors precisely because
those tiers exist in order to hand material onward — for them, intake *is* an early egress decision.
`personal-reference` has no floor because nothing under it is ever handed onward.

**Where the tier comes from, today.** From the **account tier** — that is the only source that exists. A
per-folder declaration (`license_policy` on the base folder) is **PLANNED, not built**: no schema declares
it, nothing reads it, so today *every* folder takes its account-tier default. That makes the provenance
mandatory rather than decorative: the report's `policy.source` **MUST** record `"tier-default"` (or
`"declared"` once folder declarations land) and `policy.declared_at` the folder that declared it, or `null`.
Without that field a reader cannot tell a considered tier from a defaulted one — and right now they are all
defaulted.

## 3 · The TIER verdict — the gate is at PUBLICATION, not at intake

**The licence floor is enforced at egress.** Intake records the licence faithfully and, for a
`personal-reference` tier, **always proceeds** — marking the item `non_distributable: true`.

**Why the gate lives here and not at intake** (state this reasoning when the rule surprises someone): the
risk in a restrictively-licensed work lives in **republication, not retention**. A floor at intake blocks a
harmless act — keeping a reference copy nobody else ever sees — while doing nothing about the harmful one,
because a CC-NC file admitted at intake can still be published where it shouldn't be. Egress is the only
gate point that is both necessary and sufficient. Moving it there is strictly safer *and* admits the
reference copy.

So the verdict is per tier, and it is short:

1. **`personal-reference` ⇒ admitted, always.** Store it. Set `tier: "personal-reference"` and
   `non_distributable: true` in the report, and write the `.license.md` that says so in words (§6).
2. **A redistributive tier (`internal` / `commercial`) ⇒ check the floor.** Below it ⇒ **refused**; do not
   fetch bytes. Offer `personal-reference` instead if the principal can reach such a folder — that is not
   folder-shopping, it is the correct placement for a non-redistributable item, and the report records both
   verdicts.
3. Only after the tier is settled do you fetch bytes.

**This is also why licence-first has no ordering problem.** The licence is resolved for *recording*, not
for admission, so it does not depend on the base-folder choice. The folder choice then determines the tier,
and the tier governs egress. Resolve → choose folder → tier verdict → fetch. No circularity.

> **Whose rule this is.** Where the gate sits is **the archive owner's setting**, and moving it to
> publication was an explicit, recorded decision by the owner of the archive this skill was authored in. It
> is written here so that archive's behaviour is auditable — **not** as a rule this skill imposes on, or
> recommends to, anyone else's archive. If you operate a different archive and its owner wants the floor at
> intake, that is a legitimate position and this section is the knob, not the answer. What the skill *does*
> require either way, and will not bend on: the licence is resolved **before** any bytes are fetched, the
> resolution is **recorded faithfully** with its evidence, **no file is ever stored with no licence
> determination on record**, and **every stored item carries its tier and its egress marker** — a
> publish-gated setting that admits a file without marking it is not a publish-gated setting, it is no gate
> at all. Those are the invariants; the gate's *position* is a setting.

### What `non_distributable: true` must refuse

The marker is the whole enforcement, so it has to be unambiguous. An item marked non-distributable may
**not** be:

- served, published, or exposed through **any** endpoint (index, media server, permalink, QR);
- exported, shared, or transferred to another principal (mail, messenger, a key delivery that would let
  another party read it);
- included in an archive **promoted from `draft`** to a shared or cloud archive;
- redistributed in whole or in part, in any form, including as a derived excerpt or transcript.

> **The honest limit — write this into every `.license.md`, do not soften it.** Enforcement is **policy at
> the serving layer, not cryptography, today.** Anyone who can read the folder can read the file; the marker
> constrains what the archive's own tooling does with the bytes, not what a person holding them can do.
> **And no serving component reads the marker yet** — it is a contract this skill writes down and the
> archive's tooling must be built to honour. Treat any endpoint that has not been taught the marker as a
> place a non-distributable item must not be reachable from.

### Cryptographic tier separation: a change at three layers, not an impossibility

Be precise here, because it is easy to overstate in either direction.

**Per-subtree encryption is NOT ruled out by the storage primitive.** `TreeBook.file(path, data, *, key,
signer)` (`services/content/content/treebook.py:112-113`) and `TreeBook.retrieve(path, *, key)`
(`treebook.py:388-392`) take the key **per call**, so different subtrees of one book can be sealed under
different keys as far as the tree layer is concerned.

What is book-scoped sits three layers above:

1. **`Databook` pins one key** for the whole book — `self.key` (`content/databook.py:45`), used by
   `retrieve` (`:80`) and by every record write (`:134`).
2. **`KeyRing` maps `book_uuid` → one key** (`content/keyring.py:186-206`); there is no subtree dimension.
3. **The grant envelope and its AEAD context are book-keyed** — `mnem-content-key:{book_uuid}`
   (`content/keygrants.py:57-59`), and delivery seals per `book_uuid` (`content/keydelivery.py:53-71`).
   A subtree key would additionally need a **subtree component in that AEAD context**, or a grant minted for
   one subtree could be replayed as the book key.

So: folder-tier policy is **serving-layer enforcement, not cryptography, today**, and cryptographic tier
separation is a bounded change at those three layers — not something the design forecloses. **Until it is
built, a tier that needs cryptographic isolation gets its own book.** Concretely: do not put
NC-restricted material under `commercial/` and shareable material under `internal/` in the *same* book and
then deliver "the key for `internal/`" — a content key unlocks the whole book (`keyring.py:186-206`) and
index reads are gated on **the book's** read ACL / listener set (`services/index/index/app.py:209-216`), so
the holder reads `commercial/` in full. A single *archive* can hold both tiers; a single *book* cannot
isolate them.

### A refusal is a SUCCESSFUL run — say so, in those words

When a redistributive tier refuses, the run has **succeeded**: it resolved the licence, stored nothing, and
filed a report naming exactly which term failed. It is the intended, expected exit — the same way *"keep it
private"* is a legitimate expected exit of a YIP submission (**yettagam-yip-submission** → first gate), not
a failure of the submission skill.

Report it that way: *"Not stored to `<internal book>` — <source> is <licence>, and that tier is
redistributable, so it admits CC-NC or better. It CAN go to `<personal-reference folder>` as a
non-distributable reference copy — want that? Report filed at `<path>`."* Do **not** apologise. Do **not**
quietly re-run the same item against a laxer *redistributive* folder to get a pass — offering
`personal-reference` is allowed and is a different thing, because it changes what the archive may do with
the item rather than pretending the licence is better than it is. And do not offer to store it "just
locally, off the record" — the local drive is the archive's draft form, not a policy-free zone; a local copy
still gets a tier, a marker, and a report.

## 4 · Shard below the base folder

| shard | when | shape |
|---|---|---|
| **date** | the thing has a meaningful date — published, captured, released, received | `<YYYY-MM-DD>`, or `<YYYY-MM>/<DD>`, or `<YYYY>/W<week>` for a slow stream |
| **uuid / hash** | the natural key is an id, a hash, or a name — no meaningful date | `<aa>/<bb>/` two-hex fan-out over the uuid or content hash |

> Use the thing's **own** date (upload/publication/capture), never "today" — an archive shelved by
> ingest-day is unsearchable by anyone who knows the work but not when you happened to file it.

**Put the shard bucket directly above the leaf.** `/<base>/notes/<YYYY-MM-DD>/talk.md`, not
`/<base>/<YYYY-MM-DD>/notes/talk.md`. This is not a style preference — §8's commit-leaf-set gate
*deterministically* refuses the second shape, because the report rides in the same commit and two leaves
under one flat parent is a violation. Measured, on this repo:

```
["/reference/2026-07-28/notes/talk.md"]                            -> passed: True   (flat-bounded, 1 leaf)
+ ".../talk.archive_process_report.yobj"                           -> passed: False  (flat-growing on /reference)
```

**If the principal types a NEW keyword in the box**, do not silently guess the layout: **suggest the shard
you would use and why, or ask them for theirs**. Then loop.

**Loop until the validation passes.** Every rejected candidate is an attempt recorded in the report
(`path_validation.attempts`) — the loop is visible, not hidden.

## 5 · VERIFY — the folder that will HOLD the item must be sharded

**This is THE validation. It is the whole gate.** Not prose, not advice — a check that runs and returns a
boolean, and a `❌` on the progress panel until it returns True.

> **Rule statement (corrected 2026-07-28).** The operator's rule is *"there needs to be sharding at any one
> level"* — and the level that matters is **the one that HOLDS the item**. A shard higher up the path does
> NOT bound the folder the leaf actually lands in. Earlier versions of this section gated on
> `bool(c["shard_styles"])` (a shard *anywhere*), which **passed paths that §8's signed audit then refused** —
> `/tenants/ab/cd/documents/doc.yobj` has two `YFF-4` levels yet `documents/` grows flat forever. The gate
> below is now the same rule §8 signs, so §5 can no longer green-light work that §8 blocks.
> Full rule + the two shard families + every blind spot: **com-mnem-data-modelling-auditor** §3.

```bash
cd <mnem-archivist checkout>
PYTHONPATH=services/content python3 - <<'PY'
from content.shard_audit import classify_path

path = "<the candidate ypath, with LITERAL segments — not /{aa}/{bb}/ placeholders>"
c = classify_path(path)

gate = c["sharded"]                     # ← THE validation: the HOLDING folder is a shard bucket
# The calibration guard: a LONE 2-char segment is `classify_path`'s DOCUMENTED false
# negative (`_PREFIX = ^[0-9a-z_-]{2}$`, shard_audit.py:77; blind spot 3 at :132-138) —
# `/archive/ai/paper.pdf` reads as a bucket and would print PASS. A real 2-char fan-out has
# MORE THAN ONE such level (`<aa>/<bb>`), so require that.
two_char_only = c["shard_styles"] == ["YFF-4"] and len(
    [s for s in path.strip("/").split("/")[1:-1] if len(s) == 2]) < 2
print("path            :", c["path"])
print("shard levels    :", c["shard_styles"], c["shard_families"])
print("holding folder  :", c["parent_family"], "(bucket)" if c["sharded"] else "(FLAT)")
print("GATE            :", "PASS" if gate and not two_char_only else "FAIL")
assert gate, (
    f"REJECT: the folder that would HOLD {path} is FLAT — a shard higher up the path does not "
    f"bound it. Return to §2/§4 and re-choose the placement.")
assert not two_char_only, (
    f"REJECT: {path}'s only shard evidence is a single 2-char segment — that is "
    f"classify_path's known false negative, not a fan-out. Use <aa>/<bb>, or a date bucket.")
PY
```

Measured behaviour of exactly that snippet — every row RUN, exit code real, not silent:

| path | output | exit |
|---|---|---|
| `/reference/talks/2026-07-28/talk.mp4` | `GATE: PASS`, `shard levels ['date'] ['time']`, holding folder `time (bucket)` | **0** |
| `/reference/talks/2008/06/talk.mp4` (a `<YYYY>/<MM>` split shard) | `GATE: PASS`, `['numeric','numeric'] ['numeric']`, holding folder `numeric (bucket)` | **0** |
| `/media/songs/a1/b2/song.mp3` | `GATE: PASS`, `['YFF-4','YFF-4'] ['uuid/hash']` | **0** |
| `/reference/talks/talk.mp4` | `GATE: FAIL` + `AssertionError` (holding folder FLAT) | **1** |
| `/archive/ai/paper.pdf` | `GATE: FAIL` + `AssertionError` (the 2-char guard) | **1** |
| `/tenants/ab/cd/documents/doc.yobj` | `GATE: FAIL` + `AssertionError` — **the case the old `shard_styles` gate wrongly passed** | **1** |

> **Why this does not break §6's item folder.** §6 puts everything for one item *directly into* the
> date-sharded folder (the media, its report, its licence), so the holding folder IS the bucket and both the
> old and new gates pass — verified on `/reference/talks/2026-07-28/report.yobj`. The rule only bites on a
> flat subfolder nested under a shard, which intake never produces.

> **Don't be surprised by the family tag on `<YYYY>/<MM>`.** A split year/month shard classifies as
> **`numeric`**, not `time` — `_MONTHLY` only matches a joined `<YYYY-MM>` segment (`shard_audit.py:73`),
> so `2008` and `06` each fall through to the bare-numeric rule. Both are buckets and both pass; only the
> *family label* is coarser. The audit's blind-spot note names this class of imprecision explicitly
> (`shard_audit.py:135-136`). Report the label you got; do not "correct" it to `time`.

Read **two** verdicts off that output, and report both:

| field | meaning | consequence |
|---|---|---|
| `sharded is True` (`parent_family` not None) | the folder that will **hold** the leaf is itself a shard bucket | **THE GATE.** False ⇒ loop back to §2/§4 and re-choose. No exceptions, no override flag. Same rule §8 signs. |
| `shard_styles` non-empty | a recognized shard bucket exists **somewhere** between the folder and the leaf | **NOT the gate** — necessary but insufficient. Use it to *explain* a verdict ("the shard is at `ab/cd`, but `documents/` is what grows"), never to decide one. |

Even so, `sharded is True` is **not a promise about §8**: the leaf-set audit verdicts per *top-level folder
over the whole commit's changed paths*, so a compliant path still fails alongside one flat sibling in the
same folder. §8 remains the authority for what gets signed.

Two structural exemptions, and only these: a **singleton** (whose shard prefix would be a constant) and the
dot-prefixed **type registry** (`/.ytypes/<name>.ytype`). Neither is a growing folder. Everything a
principal *archives* is a growing folder.

**Why `content.shard_audit` and nothing else.** It is the **single mechanical authority** for both halves:
`classify_path` here for the candidate, `build_report` in §8 for the leaf set — and since 2026-07-28 both
halves apply the *same* rule, so they cannot disagree. If they ever do, `build_report` wins, because that is
what gets signed. The rule itself (all three audit conditions, the two shard families, the exemptions, and
every documented blind spot) is owned by **com-mnem-data-modelling-auditor**; this section is the intake
flow's *use* of it, not a second statement of it.

## 6 · The item's folder — everything for one item in ONE place

The **store-path validation report and the licence-discovery report are ONE artifact**: an
`archive_process_report`. Every stored item has one, every *refused* run has one, and every item's licence
and report are **viewable** — that is the point of combining them.

**SETTLED DESIGN — this is the shape the operator's live artifact has, reproduce it exactly:**

Everything belonging to one item sits in **one folder**, date-sharded on **the thing's own date** (the
upload / publication / capture date — never the ingest date):

```
/<base>/<kind>/<YYYY>/<MM>/
    <slug>.<ext>                              the media itself
    <slug>.<companion>                        subtitles, page images, stems — as many as the item has
    <slug>.info.json                          the source's own metadata, verbatim, as fetched
    <slug>.license.md                         the LICENCE, in words, including what it forbids
    <slug>.archive_process_report.md          the human-readable report
    <uuid>.md.yobj                            the machine record (the archive_process_report yObj)
```

**Worked shape**, for a conference-talk recording placed under a `reference/talks/` base folder and shelved
on its publication date — `/reference/talks/<YYYY>/<MM>/` holding the `.mp4`, two `.vtt` subtitle tracks,
`.info.json`, `.license.md`, `.archive_process_report.md`, and `<report-uuid>.md.yobj`. **Measured against
§8's gate: 7 leaves, `/reference` verdict `sharded`, no violations, `passed: True`.** (Its two tracks,
`.en.vtt` + yt-dlp's `.en-orig.vtt`, predate the video-subtitle standard in `skills/mnem-concierge/SKILL.md`,
"Video subtitles". Today a video keeps one `<slug>.<lang>.vtt` per language: the spoken language and English, so
an English talk keeps one file, de-rolled, with `[unclear]` cues counted in its record. The tool is `ops/subtitles.py`.)
One folder per item is
what makes that work — the `<MM>` shard bucket is every leaf's immediate parent, so nothing in the set can
drag the commit into a violation.

- **The `.license.md` is not optional and not a copy of the report.** It is the standalone answer to *"what
  may I do with this file?"* — the licence identifier, the rightsholder, the tier, and, for a
  non-distributable item, the refusal list from §3 plus **the honest-limit paragraph verbatim** (policy at
  the serving layer, not cryptography; the marker is not yet read by any endpoint).
- **A superseding report NEVER overwrites its predecessor.** When a decision is revisited — a policy change,
  a new licence finding, a re-placement — file a **new** report with a `supersedes` pointer to the old
  report's uuid, and **retain the old one where it is**. A policy decision and its reversal are *both*
  record. So a re-run after a policy change files a *second* report carrying
  `"supersedes": "<uuid of the first>"`, and the first — including a *refusal* filed at a different path
  under the policy as it then stood — stays exactly where it was. **Never edit a filed report to agree with
  the present**, and never delete the one it replaced.
- **Integrity hashes ride in the yObj**, not just the kuri: `media_bytes` plus a sha256 per artifact
  (`media_sha256`, `report_sha256`, `license_sha256`). The kuri addresses the *sealed* blob; these address
  the plaintext the operator can re-verify with `shasum` on any copy.
- `archive_process_report` is a **BOOK-LOCAL yType**, registered once into the book's own `/.ytypes/`
  registry. It is **NOT** a published yettagam type and **no YIP is opened for it.** The precedent is
  `book_summary` (`services/physical/physical/directory.py:29-31`) and `agent` — book-local types serving
  one book's own bookkeeping.
- **Who registers the type:** the **book's custodian**, via **mnem-archivist-operator**, using
  `content.book_local_types.define_local_type` (`services/content/content/book_local_types.py:23-34`) —
  *not* mnem-kilai, whose verbs do not register types. Two traps, both documented in the repo and both the
  registrant's problem, not this skill's:
  - the type-definition leaf must be appended to `book._pending` so it rides the **same anchor's**
    `documents` / `leaf_kuris`, "otherwise a real tree write goes un-attested"
    (`services/content/content/keygrants.py:40-44`; mirrored in `physical.inventory._define_record_type`);
  - an `_ensure_type`-style registrar registers only if **absent**, so a version bump is silently ignored
    on a book already holding 1.0.0 (plan PR B10 records the sibling case). Bump ⇒ re-register deliberately.
- **It is referenced from the commit via the already-global `summary.refs`**: `report:<kuri>`, the same
  `<kind>:<value>` shape as `request:<uuid>` (`services/content/content/commit.py:36-37`).
- **Do NOT add members to the global `commit` type.** It is published, strict, and closed at the top level
  (`commit.py:66-72`); a new member there needs a YIP *and* would leak mnem-specifics into the shared
  schema. `summary.refs` is already global and is the whole mechanism.

> **Where the signed audit verdict actually rides — and where it does NOT.** `summary.audit` exists on
> exactly one lane: kilai's `push_shallow`, which builds `build_report(paths=…)` and passes it to
> `anchor_actions_delta` (`content/kilai.py:242-248`), landing inside the signed summary
> (`content/commit.py:98-99`). **`KilaiLocal.push` — the `clone → import-dir → commit → push` lane §8
> prescribes — anchors via `anchor_book` with no `audit=` argument at all** (`content/kilai.py:471-474`),
> so it carries **no** `summary.audit`. On that lane the report leaf is the only record of the verdict, and
> §8's gate is the only thing that stops a violation being committed. Do not tell the operator the verdict
> "rides for free"; say which lane they are on.

Shape:

```json
{
  "ytype": "/ytypes/archive_process_report/",
  "uuid": "<uuid>",
  "created_at": "<iso-8601>",
  "deciding_model": "<model id>",
  "supersedes": "<uuid of the report this replaces, or omitted>",
  "outcome": "archived | refused",
  "tier": "personal-reference | internal | commercial",
  "non_distributable": true,
  "subject": {"source_url": "<where it came from>", "title": "<title>",
              "rightsholder": "<who holds the rights>", "upload_date": "<the thing's OWN date>",
              "external_id": "<the source's id>"},
  "license": {
    "identifier": "<SPDX-ish id | Standard <platform> License | unknown>",
    "is_creative_commons": false,
    "resolved_before_download": true,
    "method": "<the extraction that established it>",
    "corroboration": ["<control against a known-licensed source>", "<page-level count>"],
    "confidence": "high | medium | low",
    "platform_terms_note": "<contract exposure, named separately from copyright — or null>"
  },
  "policy": {
    "gate_point": "publication",
    "rule": "any licence admitted at intake for personal-reference; the licence governs egress",
    "source": "tier-default | declared",
    "declared_at": null,
    "base_folder": "<base>", "book_uuid": "<uuid>",
    "floor": "none (personal-reference) | CC-NC-or-better | NC-free",
    "verdict": "admitted | refused", "failing_term": null,
    "candidates": [{"base_folder": "<base b>", "tier": "commercial",
                    "verdict": "refused", "failing_term": "NC"}]
  },
  "store_path": {
    "path": "<base>/<kind>/<YYYY>/<MM>/<slug>.<ext>",
    "options_offered": ["<base a>", "<base b>", "<base c>", "custom"],
    "shard": "date, on the thing's own upload date (not ingest date)",
    "shard_levels": ["date"], "shard_families": ["time"],
    "gate": {"rule": "the holding folder is a shard bucket", "passed": true},
    "parent_is_bucket": true,
    "attempts": 1,
    "recall_note": "found by publication date under the talks base folder"
  },
  "companions": {"media": "<slug>.<ext>", "subtitles": ["<slug>.en.vtt"],
                 "source_metadata": "<slug>.info.json", "license": "<slug>.license.md",
                 "human_readable": "<slug>.archive_process_report.md"},
  "integrity": {"media_bytes": 0, "media_sha256": "<hex>",
                "report_sha256": "<hex>", "license_sha256": "<hex>"},
  "commit_leaf_set": {"leaves": ["<every leaf this commit carries>"], "audit_passed": true},
  "enforcement": {"kind": "serving-layer policy, not cryptography",
                  "note": "<the honest limit — see §3>"},
  "decisions": [{"question": "...", "answer": "...", "because": "...",
                 "by": "<model id>", "at": "<iso-8601>"}],
  "checked_at": "<iso-8601>"
}
```

**A refused run files the report too** — same shape, `outcome: "refused"`, no `integrity`/`companions`, into
the item folder of the tier that came closest to admitting it (`policy.candidates` records every verdict).
That is how a later session learns the question was already asked and answered instead of re-downloading and
re-refusing — and, if the policy later changes, the new report `supersedes` it rather than erasing it.

## 7 · Every intelligence decision is recorded, with the deciding MODEL NAMED

Some steps are mechanical (does this segment match a date bucket). Some are **judgement** — and judgement
is only auditable if the report says *who judged*. So: **every judgement call carries the model that made
it**, by exact model id, in the report.

```
decision: yes, a new base folder is warranted — by claude-opus-5
decision: no, the existing reference/ folder recalls this better — by claude-fable-5
```

The judgement moments in this flow, all of them:

| # | the call | shape |
|---|---|---|
| 1 | **Is the resolved licence what the evidence actually supports?** (compound, bespoke, or ToS-only grants; did the control run) | the licence + confidence |
| 2 | **Are platform terms in play separately from copyright, and does the operator know?** | the contract exposure, named — or `null` |
| 3 | **Which tier does the chosen folder put this in, and does that tier's floor admit it?** | tier + admitted / refused per candidate + the failing term |
| 4 | **Was the tier DECLARED or DEFAULTED?** — today always defaulted; record it, never leave it implicit | `tier-default` / `declared` + where |
| 5 | **Do we need a NEW base folder path, or do the candidates suffice?** | plain **yes / no** + the path if yes |
| 6 | **Which shard family fits how this will be recalled?** | date / uuid + why |
| 7 | **Does a tier need its own BOOK rather than a folder?** (any time two tiers would share one book, or a tier needs cryptographic isolation) | yes / no + why |
| 8 | **Does this supersede an earlier report?** — if a prior decision on the same item exists, cite it; never silently replace it | the superseded uuid, or `null` |

Each one is an entry in `decisions[]`:

```json
{"question": "does this file warrant a NEW base folder?",
 "answer":   "no",
 "because":  "the reachable reference/ folder already date-shards talks; a new folder would split one recall route in two",
 "by":       "claude-opus-5",
 "at":       "<iso-8601>"}
```

`by` is the **model id of the model that actually decided** — the one running this turn, not a policy
default and not a family name. If a human made the call, say so (`"by": "operator"`); never attribute a
human's decision to a model, or the reverse.

## 8 · Store — the commit-leaf-set gate, then hand the triple to mnem-kilai

You now hold `(bytes, verified path, report)`. **One more gate before the hand-off**, and it is a hard one:
run the audit over **the exact leaf set this commit will carry** and refuse to hand off while `passed` is
False. This is the same `shard_audit` authority as §5, applied to what actually gets signed — and it is why
§5's `sharded` column is not a promise about the audit.

```bash
cd <mnem-archivist checkout>
PYTHONPATH=services/content python3 - <<'PY'
import json
from content.shard_audit import build_report

# The EXACT leaf set this ONE commit will carry — the media, EVERY companion, the .license.md,
# the rendered report, the report yObj, and (first registration only) the /.ytypes/ type-definition
# leaf. Nothing else, nothing missing: a leaf you forget here is a leaf the signed audit still sees.
_d = "/reference/talks/2008/06/<slug>"     # <slug> = the item's own name; any literal works here
leaves = [
    _d + ".mp4", _d + ".en.vtt", _d + ".en-orig.vtt", _d + ".info.json",
    _d + ".license.md", _d + ".archive_process_report.md",
    "/reference/talks/2008/06/<report-uuid>.md.yobj",
]
report = build_report(paths=leaves, checked_at="<the commit's committed_at>")
print(json.dumps(report["sharding"]["folders"], indent=1))
print("violations :", report["sharding"]["violations"])
print("AUDIT      :", "PASS" if report["passed"] else "FAIL")
assert report["passed"], (
    "REFUSE the hand-off: this leaf set would sign `summary.audit.passed: false`. "
    "Move the shard down so it is each leaf's immediate parent, then re-run.")
PY
```

Measured on the live artifact's leaf set above: `/reference`, 7 leaves, verdict `sharded`, no violations,
**exit 0**. The same set with the shard *above* a flat folder (`/reference/2008-06/talks/…`) ⇒
`flat-growing` on `/reference`, **exit 1** — which is why §6 puts every leaf of an item under the shard
bucket. Use `checked_at` = the commit's own timestamp so the verdict is deterministic (that is what kilai
does, `content/kilai.py:235-237`).

Then **delegate the archive contact to mnem-kilai** — whichever archive is connected (local origin, GCS cloud
origin, or the media gateway for a principal with no node; mnem-kilai's three-origins table picks). The verbs are
`clone` → `import-dir` / `file` → `commit` → `push`; push syncs the blobs before the anchor and the anchor
CASes the root. **Do not reimplement any of that here.** For a single leaf onto a live book that you already
hold a seat on, **mnem-archivist-file** → *Git-push* is the same machinery with fewer steps.

> **What the codebook write audit does and does not catch.** `content.shard_audit` (built in **PRs
> #408–#410**; #412–#414 are the later `book_write` façade) has two checks. **Check A** — the sharding
> verdict over changed leaf paths — is the one that runs on a write path, and only on kilai's
> `push_shallow` lane (`content/kilai.py:242-244`). **Check B** — `audit_write_mechanisms`, the source scan
> that would flag a hand-rolled write — **never runs on any write path**: `kilai.py:236-237` says exactly
> why ("Advisory Check B (source scan) is not available here — we hold paths, not the source tree"), and it
> has no non-test callers in the repo. Its remedy string is "route the write through a sanctioned front-end
> (kilai/session_write)" (`shard_audit.py:214-216`) — naming `session_write` as equally sanctioned, not
> kilai alone. **So there is no automated deterrent against inventing a write path here.** Use kilai
> because reimplementing anchor/CAS/blob-sync correctly is the hard part and it is already done — not
> because an audit would catch you. It would not.

## Access, encryption, and stats

- **Even leaves are encrypted.** Every leaf's bytes are sealed; a store holds ciphertext only.
- **Parent folder trees are CLEARTEXT.** The folder structure above a leaf is readable — so **path secrecy
  is not an access control and must never be used as one.** Do not encode a secret in a folder name, and do
  not assume an unlisted path is a private path.
- **The isolation boundary is the BOOK, not the folder — today.** A delivered content key unlocks a whole
  book (`keyring.py:186-206`), and index reads are gated on the book's read ACL / on-chain listener set
  (`services/index/index/app.py:209-216`). There is no per-folder key and no per-folder ACL *in use*, though
  the tree primitive would support one (§3 — `TreeBook.file`/`retrieve` take the key per call). Grants are the
  operator's act (**mnem-archivist-operator** → `add_actant` / `add_listener` + key delivery) — never
  self-granted here. If material must be unreachable by a key-holder, it belongs in a **different book**.
- **`non_distributable` is a policy marker, not a permission bit.** Nothing enforces it yet (§3). Do not
  describe it to the user as protection; describe it as the recorded constraint every egress path must be
  built to honour, and name any endpoint that has not been taught it.
- **Deletion is not revocation.** Removing a keyring leaf stops future deliveries; anyone already holding
  ciphertext plus an unwrapped key keeps access. Real revocation = remove the leaf **and** rotate the
  content key **and** re-deliver. Describe deletion to the user as best-effort, always.
- **Stats: scoped per BOOK, off the existing facets, and only if they exist.** Show only books whose key is
  in the ring; a book you hold no key for is not listed and not counted, and its absence must not reveal
  that it exists. *Within* a book you can open, you see everything — there is nothing to hide a folder
  behind, so do not imply otherwise.
  The facets come from the `book_summary` card's **`structure[]`** member — per-path `path`, `count`,
  `ytypes`, `media` (mime→count), `date_range` (`services/physical/physical/directory.py:67-85`) — read
  from the request book's **`directory/`** folder (`services/physical/physical/inventory.py:56`).
  **`structure` is explicitly OPTIONAL** (`directory.py:84-85`) and the card may not exist at all. When
  either is missing: **say counts are unavailable and why**, and offer to have the custodian refresh the
  card. Do **not** compute counts by walking the store, and **never introduce a second counter**. Name the
  freshness when you do show them: the card is filed when a session finishes — event-driven, not live.

## Before designing a media layout — study a media reference that already works

Do **not** invent a folder shape for media (an album, a video with subtitles and a poster, a scanned
document with page images) when the archive already holds one that works. Find the archive's existing media
reference and follow it: how the media leaf, its metadata yObj, the artwork, and any record object sit
relative to each other, and which of them are separate leaves versus fields.

> **Worked examples (both from the author's own archive — you will not have either).** The
> *anbenumperuveli* song NFT models it for audio: audio leaf, metadata yObj, artwork, and the NFT record.
> A conference-talk recording under `reference/talks/<YYYY>/<MM>/` models it for video: media, two subtitle tracks,
> `.info.json`, `.license.md`, the rendered report, and the report yObj — **all in one shard folder**.
> Cited as illustrations of *what a media reference looks like*, not as things to go and read.

**If your archive has no media reference yet**, that is the normal starting state: use §6's item-folder
shape for this first item, record the decision with the model named (§7), and treat it as *the* reference
every later media intake follows. The failure mode this rule exists to prevent is a second, divergent media
layout in the same archive — which is a recall failure waiting to happen.

Read whichever reference you have **through the index service** — `GET {index}/books/{book_uuid}/list?folder=<path>`,
descending one folder at a time, paging on `next_cursor`. **Never tree-walk the store to find it** (the same
rule as §0: a local index is an empty or stale shadow, and a store walk is not a listing API).

## Boundaries

- The write, the push, the anchor, a staged worktree — **mnem-kilai**.
- The day-to-day verbs, permalinks, sync-vs-lazy, remote-write lanes — **mnem-archivist-file**.
- Books, channels, ACLs, keys, keyring delivery, **registering the book-local report type**, the index +
  media server, stats plumbing — **mnem-archivist-operator**.
- Folder-taxonomy design for a whole app (the ≤1000-per-path model) — **mnem-app-data-modeling**.
- Publishing something publicly under a licence (outbound) rather than archiving it (inbound) —
  **mnem-storyboard**.
- Deciding a *type* deserves the open schema — **yettagam-yip-submission**. (Not this report: it stays
  book-local, by settled design.)

## What "getting it right" looks like

- The licence was resolved **before** any bytes were downloaded, and the report names where the claim came
  from — not "assumed permissive". A null field was corroborated with a **control**, not read as a negative.
- Platform terms were recorded **separately from copyright** where they differed, and the operator was told
  rather than shielded from the distinction.
- The gate was applied at **publication**, not intake: a `personal-reference` placement admitted the item
  and marked it `non_distributable: true`, and the `.license.md` says in words what that forbids —
  **including the honest limit** that nothing enforces it yet.
- A redistributive-tier refusal was reported as the **success it is**, with the failing term named, nothing
  stored, and `personal-reference` offered as the correct alternative placement — not as a way to launder a
  pass out of a laxer folder.
- The report records whether the tier was **declared or defaulted** (`policy.source`) — today always
  `tier-default`, and said so rather than left blank.
- Exactly **three** base-folder options came from books whose key is in the ring, plus a box — not three
  folders you invented, and not folders you claimed to read out of a keyring layout that does not exist.
- Two tiers that must not see each other ended up in **separate books**; no folder boundary was described as
  isolation, and per-subtree encryption was described as *unbuilt at three named layers*, never as impossible.
- The chosen path was justified by **how the file will be recalled**, and the shard uses **the thing's own
  date** (not the ingest date) or its own key, sitting **directly above the leaf**.
- **Both** verify steps ran and printed PASS — `classify_path` on the candidate (§5) and `build_report` on
  the commit's whole leaf set (§8) — and a failure looped back instead of being argued around.
- Every judgement call in the report carries the **exact model id** that made it.
- **Everything for the item sits in one folder**: the media, its companions, `.info.json`, `.license.md`,
  the rendered `.archive_process_report.md`, and the `<uuid>.md.yobj` with integrity hashes — cited from
  `summary.refs` as `report:<kuri>`, and the global `commit` type was not touched.
- A revised decision **superseded** the earlier report by uuid and **left it on disk**; no filed report was
  edited to agree with the present.
- The write went through **mnem-kilai**; no push/anchor code was written here.
- Stats covered only books the principal holds a key for, off the existing `structure[]` facets — and said
  "unavailable" when the card had none.
