---
name: com-mnem-data-modelling-auditor
expose: operator
description: >-
  com-mnem-data-modelling-auditor — THE single authority for whether a mnem write is well-modelled, and the
  audit report that gates a commit. Three conditions, one rule each: (A) every yType a stored yObj declares
  RESOLVES to a definition — global bundle or book-local `/.ytypes/`; (B) every yObj VALIDATES against that
  definition through the one gate (`content.schema.validate_yobj_strict`); (C) every growing folder is
  SHARDED — the leaf's IMMEDIATE PARENT is a shard bucket, not merely some ancestor. Use this WHENEVER the
  ask is: audit a book / a commit / a path, "is this folder unsharded", "does this yObj validate", "which
  ytypes have no definition", "can we gate commits on the audit", or reviewing a design's storage taxonomy
  for compliance. It OWNS the rule statements that were previously duplicated (and contradicting each other)
  across mnem-archivist §5/§8, mnem-app-data-modeling §3, and yettagam-software-design; those skills route
  here for the verdict. It AUDITS and REPORTS — it does not choose a base folder (mnem-archivist), design a
  taxonomy (mnem-app-data-modeling), design a yType (yettagam-software-design), or perform the write (mnem-kilai).
---

# com-mnem-data-modelling-auditor — the three conditions, one authority

A yObj is written into **immutable, content-addressed storage forever**. There is no fix-it-in-prod. So the
question "is this well-modelled?" has to be answerable mechanically, the same way every time, and the answer
has to ride *inside the signed commit* so a future reader can check what the writer claimed.

This skill is that answer. It exists because the rule was previously stated in five places in four mutually
inconsistent forms (see §7), and one pair of those statements genuinely disagreed — the intake skill's
candidate-path gate would PASS paths that the signed commit audit then REFUSED.

> **Status, read this first.** The auditor is a **RECORD, not a GATE**, today. `content.shard_audit` is
> computed on exactly ONE of ~10 production commit lanes, and its `passed` boolean is read only by tests —
> there is no `raise` anywhere in production. §5 states precisely what is and is not enforced, and §6 states
> what it would take to make it binding. Do not tell an operator their commits are gated. They are not.

## Routing — what this skill owns and what it delegates

| ask | here? |
|---|---|
| "is this path sharded / why is this folder unbounded" | **yes** — §3 |
| "does every yObj in book X validate" · "which ytypes have no definition" | **yes** — §2 |
| "audit this commit's leaf set" · "what goes in `summary.audit`" | **yes** — §4 |
| "can we gate commits on this / is the gate enforceable" | **yes** — §5, §6 |
| WHICH base folder this item belongs in; the licence/policy verdict for intake | `mnem-archivist` |
| DESIGNING the taxonomy + the shard key for a new app | `mnem-app-data-modeling` |
| DESIGNING a yType; graduating one to the global schema | `yettagam-software-design`, `yettagam-yip-*` |
| performing the write / the push | `kilai`, `mnem-archivist-file` |
| a stale book-local yType rejecting new fields on a DEPLOYED book | `arann` (its deployed-drift note) |

## 1 · The three conditions

| | condition | the one gate | enforced? |
|---|---|---|---|
| **A** | every yType a stored yObj declares RESOLVES to a definition — the bundled global snapshot OR the book's `/.ytypes/` | `require_schema=True` | **yes**, at all 47 call sites |
| **B** | every yObj VALIDATES against that resolved definition, with a CLOSED top level | `strict=True` | **partly** — 13 sites still leave the top level open |
| **C** | every growing folder is SHARDED | `content.shard_audit` | **advisory only** — computed on 1 of ~10 commit lanes, never raises |

A and B are the same function call. C is a separate module that never sees a ytype.

## 2 · Conditions A + B — the validation gate

**One call. `content.schema.validate_yobj_strict(yobj, load=book_local_resolver(book, key=key))`.**

```python
from content.schema import validate_yobj_strict
from content.book_local_types import book_local_resolver

validate_yobj_strict(yobj, load=book_local_resolver(book, key=key))   # raises YObjValidationError
```

**Why the strict form and never bare `validate_yobj`.** Its defaults are `require_schema=False,
strict=False`, and both are silent-pass holes:

- without `require_schema=True`, a yObj whose ytype resolves to **nothing** returns clean after only the
  predicate check. Condition A is simply unchecked at that call site.
- without `strict=True`, the top level is OPEN — a typo'd field (`desciption`) is sealed forever.

**The trap that makes this non-obvious: the two flags are not independent.** `strict=True` *alone* is a
documented no-op for an unbundled ytype — there is nothing to close against. A reviewer who checks "is it
strict?" and stops has verified nothing about a book-local type. `validate_yobj_strict` cannot be called
half-armed, which is the whole reason it exists.

### What the gate actually checks, in order

1. **closed edge predicates** — unconditional, always, even for an unknown ytype;
2. `ytype` present;
3. **resolvability** — condition A's enforcement point;
4. **abstract types cannot be instantiated** (`kind: abstract`) — unconditional. This is the gap that once let
   the commit yObj masquerade as `/ytypes/base/`;
5. **stamping** — fills `ytype_version`, and `ytype_uri` *only* when the resolved leaf type IS the global
   bundle type of that name;
6. **JSON Schema** over `base ⊕ … ⊕ type` across the full inheritance chain. `strict` closes the **top level
   only** — nested objects keep their own rule, by design.

### Three things that look like violations and are not

- **A book-local type has no `ytype_uri`, correctly.** It has no global permalink. An auditor checking "does
  every yObj carry its type permalink?" will get `no` for every book-local leaf, and `no` is the right answer.
  This includes a local type that *shadows* a bundled name — stamping there would mint a permalink resolving
  to the wrong schema.
- **A pre-4.0.0 sealed leaf has no `ytype_version`.** It can never be retroactively stamped. Re-validate
  those with `stamp=False`, which both skips the mutation and grandfathers the required field.
- **A leaf with a deliberately OPEN top level.** `content/leaf.py`'s document and media leaves carry
  descriptive fields beyond their schema on purpose. These are annotated `# strict-exempt: <reason>` and are
  accounted for, not outstanding.

### The migration state — do not guess it, read it

```bash
services/physical/.venv/bin/python ops/strict-validation-ledger.py          # the table
services/physical/.venv/bin/python ops/strict-validation-ledger.py --check   # the ratchet
```

47 call sites: **0 lax, all 47 already `require_schema=True`.** So **condition A is fully enforced today**;
the outstanding 13 are all `partial` (open top level), i.e. condition B only. Plan of record:
`docs/strict-validation-ratchet-plan.md`. Migrate onto the strict API, or annotate with a reason — both are
progress, and the ratchet only ever demands the count fall.

### Where B is NOT enforced — the structural hole

`TreeBook.file(path, data, ytype=…)` takes **raw bytes and an arbitrary ytype string, and validates
nothing.** Same for `file_many`, `apply_leaves`, `graft_shortcuts`, `kilai.stage`, and
`book_write.seal_add_action` — the shared leaf-staging primitive *both* write modes use. Enforcement lives
only in the *callers* (`Databook.file_record`, `inventory.put_asset`, `leaf.build_*`, `tree.build_list_yobj`).

**So "validation is enforced on the write path" is aspirational, not structural.** Any new caller of
`TreeBook.file` bypasses B silently. This is the mechanism behind the recorded finding of 45 hand-rolled
construction sites of which 24 never called the gate.

Second-order consequence: **a leaf's declared ytype (in the parent folder list item) is a different value
from `yobj["ytype"]`.** `Databook.file_record` keeps them consistent; the tree primitives let them diverge
freely. So neither A nor B can be audited from tree metadata alone — you must read the leaf bytes. And
reading sealed leaf bytes needs the book key, so a keyless watcher can do A but **not** B. Report B as
`skipped: no key`, never as `ok`.

## 3 · Condition C — sharding. THE rule, stated once

> **A growing folder's leaves must sit in a shard BUCKET as their IMMEDIATE PARENT.**
> A shard higher up the path does **not** rescue a flat folder below it.

That is the rule. `/tenants/ab/cd/documents/doc.yobj` is a **violation**: `ab`/`cd` are buckets, but the
folder that actually grows is `documents/`, and its leaves' immediate parent is a semantic name.

**A shard bucket** is a mechanical fan-out segment, in one of two families:

- **uuid/hash** — a short fixed-width token: a hex pair from a blake3 fan-out, or a 2-char id/username prefix
  (a short username's finest segment may be all-pad, e.g. `--`). The key IS the shard.
- **time** — weekly `W<week>`, monthly `<YYYY-MM>`, daily `<DD>` after a `<YYYY-MM>`, or the fuller
  `<YYYY-MM-DD>` / `<YYYY-MM-DD-HH-MM>` buckets, optionally with a finer **numeric** sub-bucket.

```python
from content.shard_audit import classify_path

c = classify_path("/tenants/ab/cd/documents/doc.yobj")
assert c["sharded"], f"REJECT: the folder holding this leaf is FLAT — {c}"
```

**`c["sharded"]` is the gate. `c["shard_styles"]` is NOT.** `shard_styles` lists shards found *anywhere*
between the folder and the leaf, so it is non-empty for the violation above. Use it to explain a verdict,
never to decide one. (This corrects the weaker `bool(shard_styles)` check previously published in
`mnem-archivist` §5 — that check passes paths the signed commit audit refuses. See §7, C-1.)

### The exemptions — a bounded set is allowed to be flat

Flat is correct for a set that **does not grow**: a singleton (`/whoami.yobj`, `/policy/commit`,
`/deployment_config/<uuid>.yobj`), the dot-prefixed type registry (`/.ytypes/<name>.ytype`), a bounded
catalog, and a per-item container folder holding a fixed handful of leaves under a shard
(`/posts/<shard>/<post_id>/post.yobj` + its items).

**Annotate the intent in code**, e.g. `# flat — the catalog is a BOUNDED set (YFF-0 sanctioned)`. Without an
annotation, the next auditor cannot distinguish "bounded on purpose" from "nobody thought about it", and the
folder-level audit only tolerates it by accident (see the leaf-count note in §4).

### Blind spots — know these before you trust a verdict

The classifier leans **permissive** on short segments, deliberately, because a false positive on a real
bucket is worse than a missed flat folder *while the audit is only advisory*. Four documented gaps:

1. **A 2-char SEMANTIC folder that grows flat is a FALSE NEGATIVE** — `db`, `js`, `ui`, `v1`, `en` all match
   the 2-char prefix shape. A name of ≥3 chars never does, so this is the whole residue.
2. **A numeric entity-id parent that grows flat reads as a bucket** — `/rooms/5/msg*.yobj` passes.
3. **An all-digit hex pair** (`01`) is labelled `numeric` rather than `uuid/hash` — still a bucket; only the
   family tag is imprecise. Report the label you got; do not "correct" it.
4. **Unbounded growth at the archive ROOT is not detected** — the audit keys folders by top-level segment.

Blind spots 1–3 flip from harmless to harmful the moment `passed` gates a write: each becomes a *false
failure* that blocks a legitimate commit, or a false pass. **Re-read this list before making the gate
binding.**

### Auditing a path you are about to write

Ask what the shard key IS, not just whether one exists. **The shard key should BE the read key** — a shard
that is never read along its key is just nesting, and it will force a full scan. If the read is
"newest-first", a hash shard cannot prune and a time shard can. If the read is a point lookup by id, the
reverse. If a folder's read requires listing every shard, the taxonomy is wrong: fix the key, never ship the
scan.

## 4 · Auditing a commit's leaf set

```python
from content.shard_audit import build_report

report = build_report(paths=changed_leaf_paths, checked_at=committed_at)
print(report["sharding"]["folders"], report["sharding"]["violations"])
```

Per top-level folder, the verdict is `sharded`, `flat-bounded`, or `flat-growing`. **Only `flat-growing` is a
violation**, and a folder counts as flat-growing when its leaves are unsharded **and it holds more than one
leaf in the audited set**.

Two consequences of that leaf-count rule, both easy to misread:

- the singleton exemption is a **side effect of the audited set's size**, not a rule. A commit touching two
  unrelated root singletons will be flagged;
- a folder that grows **one leaf per commit** is never caught by the per-commit view. Auditing a whole book
  catches it; auditing a push does not.

`checked_at` is passed **by the caller** (the commit's own timestamp) — no wall clock — so the report is
deterministic, unit-testable, and safe inside a signed summary.

### Where the report lives

`build_commit(..., audit=report)` places it at **`commit.summary.audit`**, inside the signed summary, so the
signature attests the audit. Tampering with the audit flips signature verification to false. That part is
sound and worth relying on.

## 5 · Is the gate enforceable? — the honest answer

**Today: no. It is a record.**

- `shard_audit.build_report` has **one** production caller: `content/kilai.py`'s `push_shallow`. Its own
  comment says *"the audit never gates the write."*
- `report["passed"]` is **written once and read only by tests.** No `raise` in production.
- `audit=` is threaded through five `Stack.anchor_*` signatures as an unpopulated passthrough. `anchor_window`
  — the session-write committer's entry point — **has no `audit` parameter at all**, so the entire batched
  rail is unaudited. `Databook.anchor` (every principal, request, inventory, and app databook) passes no
  audit either. `kilai`'s FULL worktree `push` doesn't pass one; only `push_shallow` does.
- The only real gate today is **human**: an operator running the snippets above and reading the output.

**Structurally, one function can fix the coverage.** `content.commit.build_commit` is the chokepoint — every
commit yObj this codebase produces is built there, it already strict-validates, and it already signs.
Computing the report *there* rather than accepting it from a caller covers **100% of Python-built commits**
in one edit, instead of threading `audit=` through six more signatures.

**But it can never bind a foreign writer.** The chain stores `commit_kuri` as an **opaque string it never
dereferences** — nothing on-chain can know whether `summary.audit.passed` is true, false, or absent. Any
actant seat with a different client, a hand-rolled extrinsic, or the `POST /chain/prepare` relay lane (which
exists precisely for node-less operators) can advance a root with any commit blob it likes. So:

| tier | scope | strength |
|---|---|---|
| **1** | a gate in `build_commit` | **hard** for every first-party writer |
| **2** | watcher-side detection → quarantine the offending delta, alarm the operator | **quarantine, not prevention** — the root has already advanced |
| **3** | foreign clients, the relay lane, chain-free stagers | **advisory, permanently** |

Say this plainly to an operator. A Python gate is advisory-by-construction for anyone not running this Python.

## 6 · Making it binding — the three landmines

If you are asked to turn the record into a gate, these will bite:

1. **Exclude Check B from `passed`.** `shard_audit`'s second check (`classify_write_source`) is a **substring
   scan over source text** — a comment containing `push_shallow` defeats it. Its own docstring calls it
   advisory. It currently folds into `passed`. As a gate it is trivially bypassed and must be removed from
   the boolean.
2. **The blind spots become false failures.** §3's list is written for an advisory audit. Re-derive each one
   against a gating audit before flipping the switch.
3. **`/ytypes/ytype/` is not in the global bundle.** Every book-local type-definition leaf is filed with it.
   A condition-A check over changed leaves would flag **every `/.ytypes/*.ytype` leaf in every book** on day
   one. Needs a bundled meta-type or an explicit carve-out — decide before, not after.

Also decide the carve-outs for leaves whose bytes are **not a yObj at all** but are declared as
`/ytypes/document/`: raw HTML site pages, public inner-sealed delivery payloads, `.ydata` byte blobs.
Condition B must skip non-JSON leaves explicitly, or those writers must stop declaring them as documents.

## 7 · Contradictions this skill resolves

All of these were **fixed at source on 2026-07-28** — the consuming skills now route here rather than
restating the rule. Kept on the record so a reader who finds old wording in a cached copy, an installed
symlink, or a transcript knows which one wins.

| skill | what changed |
|---|---|
| `mnem-archivist` | §5's gate switched from `bool(shard_styles)` to `c["sharded"]`; the measured table re-RUN with real exit codes and the nested-flat case added; header, flow diagram, progress panel, and report `gate.rule` all re-worded; routing row points here |
| `mnem-app-data-modeling` | §3 gained the holding-folder rule + the mechanical check |
| `yettagam-software-design` | the validation rule now names `validate_yobj_strict`, states the two-tier policy, and records both traps (C-6, C-7) + the `TreeBook.file` hole; checklist items 7 and 8 updated |
| `mnem-storyboard` | the false "the platform refuses an over-full folder" claim corrected |

- **C-1 · "sharding at any level" vs "the immediate parent must be a bucket".** The sharpest one, and a real
  disagreement: `mnem-archivist` §5 published `gate = bool(c["shard_styles"])`, which PASSES
  `/tenants/ab/cd/documents/doc.yobj`, while the signed commit audit REFUSES it. **The immediate-parent rule
  wins** (§3) — it is what gets signed, and it is what catches the actual bug.
- **C-2 · "the gate is enforced on the write path".** It is not, at the tree layer — `TreeBook.file`
  validates nothing (§2).
- **C-3 · "the platform refuses an over-full folder".** False, published in `mnem-storyboard`. Nothing counts
  folder entries. The audit inspects path **shape**, never **cardinality**.
- **C-4 · the commit audit runs on one lane only** — not on every write, as three skills' framing implies (§5).
- **C-5 · Check B has zero non-test callers** and is slated for replacement. Do not present it as a deterrent.
- **C-6 · "always `strict=True, require_schema=True`"** was published as a blanket rule, but ~13 sites
  legitimately want `require_schema` without `strict`. The real policy is two-tier: **closed vocabulary ⇒
  strict; deliberately descriptive content ⇒ open + annotated** (§2).
- **C-7 · `strict=True` alone does nothing for an unbundled type** — unstated anywhere before (§2).

## 7b · Condition D — a count that does not come from `leaf_count` is a finding

`/ytypes/list/` 2.1.0 (YIP-0028) puts the subtree LEAF total on every folder, which makes the tree able to
state its own sizes. **So any OTHER source of a count is a violation, and it is a violation of the same
kind condition C is:** it puts a property of the content somewhere the content is not, and it breaks when
the sharding changes.

What to flag:

- **a walk to count.** `len(list(walk_*))`, a `for` accumulating a total, a `.count()` over a listing — the
  folder holding those leaves already knows. One read replaces all of it.
- **a count column in the index, or an app-maintained tally.** Both drift from the tree and neither
  survives the book being read by anything else. The index projects; it does not own arithmetic.
- **counting ITEMS where leaves were meant** — `len(folder["items"])` on a SHARDED folder counts shards.
  This is the C-adjacent trap: the deeper the shard, the more wrong it gets, and it looks right on the day
  it ships because a shallow folder's items and leaves agree.
- **absent read as zero.** `yobj.get("leaf_count", 0)` and `or 0` are the defect: absence means UNKNOWN,
  one unaccounted descendant makes the total unknown, and a UI showing 0 for unknown is indistinguishable
  from a correct answer. Flag the default, not just the display.
- **a number with no folder behind it.** If the app wants "likes on this post" and likes do not live under
  the post, the finding is the MODEL, not the query — the fix is a folder, never a counter.
- **an unaccounted graft.** A mount without `leaf_count` leaves every folder above it unknown. Legitimate
  when the subtree's bytes are unreachable from this store (the count is only obtainable where they are);
  a finding when the grafting code simply never passed it.

Condition D is cheap to check and has no sweep of its own yet — see the gaps below.

## 8 · The checklist

```
  ⬜ A  every declared ytype RESOLVES (global bundle or the book's /.ytypes/)
  ⬜ B  every yObj passes validate_yobj_strict — or is annotated `# strict-exempt: <field(s)> — <why>`
  ⬜ B′ yobj["ytype"] == the tree item's declared ytype (they can diverge; check, don't assume)
  ⬜ C  every growing folder's leaves have a shard BUCKET as their IMMEDIATE PARENT
  ⬜ C′ each flat folder is annotated as a bounded set, or it is a violation
  ⬜ C″ the shard key IS the read key (else the read becomes a scan)
  ⬜ D  every count comes from a folder's `leaf_count` — no walk, no index column, no app tally
  ⬜ D′ no `leaf_count` defaulted to 0 (absent means UNKNOWN; a UI showing 0 is a wrong answer)
  ⬜ D″ every graft the code can read carries `Mount.leaf_count` (else the tree above it reads unknown)
  ⬜    report the verdict you GOT, including imprecise family labels — never "correct" one by hand
  ⬜    state which conditions were SKIPPED and why (no key ⇒ B skipped, not B passed)
```

## 9 · Known gaps — build these, do not pretend they exist

0. **No condition-D sweep.** Nothing greps a book's app code for a count that bypasses `leaf_count`, and
   nothing walks a tree asserting every owned folder is accounted. The second is the easy one and is worth
   building first: `navigate.walk_folder_kuris` + `read_folder`, flagging any folder with no `leaf_count`
   whose subtree contains no unaccounted graft — the one shape the builder cannot produce, so it means a
   pre-2.1.0 folder that backfill missed. `ops/backfill-leaf-count.py` already refuses that shape for a
   whole book; per-folder attribution is what is missing.
1. **No condition-A sweep** over a book: nothing asks "is every ytype referenced here resolvable?" The pieces
   exist (`schema.available`, `book_local_resolver`, `navigate.walk_leaf_entries`) and are never composed.
2. **No generic condition-B sweep** over an arbitrary book. Two exist but are hard-wired to one book kind
   each — `physical.integrity.book_integrity` (inventory) and `content.integrity.verify_leaves_are_yobjs`
   (plaintext content books). Generalizing the former to `(records, load)` over `walk_leaf_entries` would
   give a book-wide A+B audit cheaply.
3. **No CLI for `shard_audit`.** Only the snippets above. `ops/book.py census` is the natural host and
   carries none of the three checks.
4. **No construction-site scanner.** The tool that found the 45 hand-rolled sites was a one-off; nothing in
   the repo reproduces it.
5. **No B gate at `TreeBook.file`**, so B can regress silently (§2).
