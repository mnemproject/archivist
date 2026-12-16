---
name: mnem-rebrand
expose: custodian
description: >-
  Rename a product or domain EVERYWHERE, verifiably — the "don't-miss-anywhere" rename workflow. Use
  WHENEVER the user wants to: rebrand a product (change its display name), move it to a new host/URL,
  rename an internal code/skill symbol, or "rename X to Y across the whole codebase". Decoupling-first:
  most rebrands are a display-name or host change → ONE record edit in the `product` / `domain_mapping`
  registry, NOT a code sweep. The residual (an internal identifier) is a verified `ops/rebrand.py`
  sweep gated by assert-no-stragglers. A mainnet host is FROZEN — renaming a mainnet URL is a NEW
  mapping, never a change. Full model in docs/domain-and-branding-design.md.
---

# mnem rebrand — a comprehensive, verified rename

A rebrand used to be a manual, error-prone hunt: a past `stream → live` rename touched a symbol rename
commit plus ~10 follow-on `feat(live)` commits, and the only proof it was complete was "we think we got
them all". This skill makes a rebrand a **one-record edit + one verified sweep**, and the sweep is not
"done" until an **assert-no-stragglers gate** finds zero leftovers. Model:
[`docs/domain-and-branding-design.md`](../../docs/domain-and-branding-design.md).

## The mental model — decoupling-first

What a thing IS is decoupled from what it's CALLED (design §2):

- The **stable `product_id`** (e.g. `PLAT-2`) is the anchor code / skills / on-chain records reference.
  **It never changes.**
- The **`display_name`** (the brand, e.g. `Live`) and the **`host`** (the URL) are RESOLVED from the
  `product` / `domain_mapping` registry at the display surface — not hardcoded across the tree.

So **most rebrands touch NO code.** If the internal identifier already references the stable id (the
decoupled design), a rename is a single record supersede. Only when an old NAME leaked into an internal
symbol do you sweep code — and even then the gate proves you got all of it.

```
                 what changed?
        ┌───────────────┼─────────────────────┐
        ▼               ▼                     ▼
  display name /     an internal          the host / URL
  tagline           code symbol           moved
        │               │                     │
        ▼               ▼                     ▼
  EDIT the          ops/rebrand.py        EDIT domain_mapping
  `product`         check → apply         (testnet remaps;
  record (ONE       → assert-no-          MAINNET is FROZEN →
  supersede)        stragglers gate       a NEW mapping, never
                                          a change) + DNS CNAME
        └───────────────┴─────────────────────┘
                        ▼
              ops/test-all.sh stays GREEN → done
```

## Route the rebrand

| The user wants… | Do this |
|---|---|
| rename the BRAND (display name) / change the tagline | **A. `product` record edit** — one supersede, no code sweep |
| move the product to a new HOST / URL | **B. `domain_mapping` edit** — testnet remaps freely; **mainnet is a NEW mapping** |
| rename an internal code/skill SYMBOL that carries an old name | **C. `ops/rebrand.py` verified sweep** + the gate |
| "rename X to Y everywhere" (unsure which) | do **A/B** first (that IS everywhere for a name); then **C** only for a residual symbol |

Render this table (or the diagram) when the skill first triggers so the operator sees that a name change
is a record edit, not a hunt.

## A. Display-name / tagline rebrand — the ONE-record edit

The payoff of the decoupling. Because the `product` record's identity is the stable `product_id`, a
display_name change is a single **supersede** keyed on the unchanged id:

```python
from physical.product import build_product
# same product_id → same uuid5 → supersedes the record in place. Code that references PLAT-2 never moves.
book.file_product(build_product("PLAT-2", "Live", resource_id="<provider_ref>",
                                host="live.<example-host>", tagline="watch it live"),
                  signer=<signer>, committed_at=<now>)
```

`list_product()` now shows the new name; the old one lives in the append-only version trail. **Do NOT
sweep code for a display-name change** — that is exactly what the registry exists to avoid. If a display
name is hardcoded somewhere, that is a decoupling BUG: the code should resolve it from the registry (fix
the hardcode, then it never needs renaming again).

## B. Host / URL change — the `domain_mapping` edit (mainnet is FROZEN)

The host is owned by the `domain_mapping` record (design §1), which carries the **permanence gate**:

- **Testnet host** → remap freely (`file_domain_mapping` supersedes in place). Update the DNS CNAME to
  the new target as the projection.
- **Mainnet host** → **FROZEN**. A mainnet URL is a promise: it can never be re-mapped, retired, or
  demoted (the gate raises `DomainMappingError`). Renaming a mainnet URL is a **NEW mapping** at a new
  host, never a change to the old one — the old URL keeps pointing where it always did. Add the new
  mapping, add its CNAME; leave the old alone.

Then point the `product.host` at the new host (an A-type record edit). **DNS** follows the mapping:
testnet CNAME updates; mainnet is immutable.

## C. Code-identifier rename — the verified sweep + the gate

The residual: an internal symbol (module, function, variable, folder token) that still spells the old
name — e.g. the actual `stream` identifier in the `stream → live` history. `ops/rebrand.py` renames
CODE / SKILL / DOC text only (NO chain, NO DNS — those are A/B above).

1. **Dry-run — see exactly what it touches** (grouped by file + category, with counts):
   ```
   ops/rebrand.py check --old stream --new live --scope code
   ```
   Word-boundary by default, so `stream` does NOT clobber `streamer` / `upstream`. Add `--substring`
   only if you truly mean inside-word matches; narrow with `--scope code|skills|docs|all`.

2. **Apply — rename, then the gate runs automatically:**
   ```
   ops/rebrand.py apply --old stream --new live --scope code
   ```
   It rewrites every occurrence (skipping `# rebrand-ok` lines), then re-greps the scope and prints a
   **green/red verdict**. A survivor NOT carrying `# rebrand-ok` → **non-zero exit**, listed file:line.

3. **The assert-no-stragglers gate — why it's trustworthy.** The rename is not "done" until the re-grep
   finds ZERO un-marked occurrences of the old token in scope. This is the same allowlist-marker
   discipline as `ops/check-skill-names.sh`: a line that is a DELIBERATE historical keep (a changelog /
   design-history reference to the old name) carries a trailing `# rebrand-ok`, and the gate ignores it
   (and `apply` never rewrites it). Everything else must be renamed or the gate stays red. So a green
   gate = a mathematical "nothing left behind", not a hope.

4. **Confirm the suite:** `ops/test-all.sh` must stay green after the rename.

## The guarantee

The skill's route table + `ops/rebrand.py`'s assert-no-stragglers gate together mean **nothing is left
behind**: a name change is a one-record edit (A/B), a residual symbol is a verified sweep whose gate
proves completeness (C), and `ops/test-all.sh` is green afterward. A rebrand is trustworthy, not a source
of drift.

## Worked example — `stream → live` (THE reference)

The rebrand this system is designed to replace. As it happened: a symbol-rename commit **plus ~10
follow-on `feat(live)` commits**, chased by hand across services, skills, and docs, with no proof of
completeness. How this system reduces it:

1. **(a) One `product` display_name edit** — supersede `PLAT-2` with `display_name="Live"` (was
   `"Stream"`). Every surface that resolves the name from the registry updates at once; no code moves.
2. **(b) One residual sweep** for the internal symbol that still spelled the old name:
   ```
   ops/rebrand.py check --old stream --new live --scope code   # see the blast radius
   ops/rebrand.py apply --old stream --new live --scope code   # rename + gate
   ```
   Word-boundary spared `streamer`/`upstream`; a couple of changelog lines got `# rebrand-ok`.
3. **(c) The assert-no-stragglers gate** turned green — the proof the ~10 manual commits never had.

If the host had also moved: a testnet host would remap in `domain_mapping`; a **mainnet** host would get
a NEW mapping (the old URL is frozen — it stays a promise), plus a DNS CNAME for the new host.

Result: **a one-record edit + one verified sweep**, replacing an 11-commit hunt.

## Lessons from the live `Live → loops` rename (2026-07-06)

Two traps the reference example doesn't warn about, learned the hard way:

- **A common-word product token collides with MECHANISM + English — never blanket-sweep it.** `live`/`Live`
  had ~975 / ~109 word-boundary hits, and the overwhelming majority were NOT the product: `live.m3u8`,
  `status:"live"`, `announce_live`/`go-live`, `live_stream_card`, the on-chain `live-*` books,
  `chainType="Live"` (Substrate config), "Live-validated"/"live site" (plain English). A
  `rebrand.py apply --old live` would have corrupted unrelated subsystems. **So for a common-word rename the
  routes A/B (the `product` + `domain_mapping` records) ARE "everywhere" for the name + URL; route C runs
  ONLY on unambiguous COMPOUND tokens** (`live.mnem.com`→`loops.mnem.com`, `mnem-live`→`mnem-loops`,
  `services/live`→`services/loops`, `live-design`→`loops-design`) **plus surgical, per-file edits of the
  genuine display-name hardcodes** — never a bare `--old <common word>`. Confirm the blast radius with
  `check` first and read every hit before applying.
- **`ops/rebrand.py apply` MUTATES before it gates — do NOT use `apply` to "just check the gate".** `apply`
  rewrites all matches, THEN runs assert-no-stragglers. Running `apply --old X --new DUMMY` to see whether
  `X` is gone actually rewrites the last surviving (often deliberately-kept, `# rebrand-ok`-worthy)
  occurrence to `DUMMY` — it corrupted a design-doc line this way. For a **read-only** gate check use
  `rebrand.py check` (dry run) or call `assert_no_stragglers` directly; never `apply` with a throwaway `--new`.

## When the token stays live in another namespace — the `kilai/kodi/arann → mnem-*` lesson (2026-07-28)

The `Live → loops` lesson above says "don't blanket-sweep a common WORD". This is its sharper sibling:
**don't expect the whole-token gate to go green when only ONE namespace of the token is being renamed.**

The 2026-07 rename moved three SKILL names (`kilai`/`kodi`/`arann` → `mnem-kilai`/`mnem-kodi`/`mnem-arann`)
and **deliberately kept every other namespace**: `kilai` is also the module `content/kilai.py`, the CLI
`ops/kilai.py`, the state file `kilai.json` and the `kilai+relay` write path; `arann`/`kodi` are also
`app_id`s (and `app_uuid()` is a uuid5 **over `app_id`** — renaming one re-keys the store), hosts
(`arann.mnem.com`), launchd labels (`com.mnem.arann.*`) and `ops/arann-install.sh`. Three lessons:

1. **`rebrand.py check` reports ~1,180 lines for these three tokens and cannot classify a single one.**
   It is a token grep; namespace is not in a token. `# rebrand-ok` is a marker for a HANDFUL of historical
   keeps — using it on ~1,100 live-in-another-namespace lines would (a) put a marker into flowing prose and
   into the body of `content/kilai.py`, and (b) permanently blind the gate on exactly those lines. **Do not
   do it, and do not delete the check either.** Record the split in `skills/RETIRED.md` and gate the
   PRECISE invariant instead (next point).
2. **The gate that CAN be green is `ops/check-skill-refs.py`.** It asserts that no ROUTING surface — a
   `description:` frontmatter block, or a table cell whose entire content is one identifier — names a skill
   with no `skills/<name>/SKILL.md`, for the names registered in `skills/RETIRED.md`. Prose ("a kilai
   push", "arann bundles the services") is excluded by construction, so it never needs a marker war and
   never gets switched off. It is in `ops/test-all.sh`. **Run it, not a bare re-grep, to call a skill
   rename done** — against the pre-fix tree it independently found 21 dead routing rows.
3. **A PREFIXING rename (`kilai` → `mnem-kilai`) used to defeat the gate on its own.** `\bkilai\b` matches
   INSIDE `mnem-kilai` (the `-` is a word boundary), so `apply` was not idempotent (a second run yields
   `mnem-mnem-kilai`) and the gate flagged every CORRECTLY renamed line as a straggler — a green verdict
   was mathematically unreachable no matter how many markers you added. Fixed in `rebrand.py`
   (`_live_matches`); if you ever see the gate blame you for lines that are already right, check that first.

**So: when a rename covers one namespace of a live token, the deliverable is a `RETIRED.md` entry plus a
green precise gate — not a green whole-token gate.**

## Installation & the suite

`ops/install-skills.sh` symlinks every `skills/*` into `~/.claude/skills/`, so this skill is picked up
automatically with the rest of the suite — no extra step. It follows the suite's skill-hygiene rules (no
real deployment names / hashes / IPs — placeholders only) and passes `ops/check-skill-names.sh`.

**Hand-offs:** display-name/host resolution and the registries live with **mnem-archivist-operator** (the
inventory book holding the `product` / `domain_mapping` records); on-chain ACL / anchoring is
**mnem-chain-acl** and the metarium skills; DNS/host provisioning is the operator's `physical.commission`
path. This skill owns only the RENAME workflow and its completeness gate.
