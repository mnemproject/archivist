---
name: yettagam-yip-governance
expose: custodian
description: Propose, validate, review, merge, and deploy a YIP (Yettagam Improvement Proposal) — the unit of change for the open yettagam.net schema. Use whenever adding a new global yType, publishing a new version of an existing type, changing the meta-schema/yObj template, or editing ytypes/index.json — and for the full YIP-0039 lifecycle (draft PR → number → Review → Last Call → approval → Final → deploy → re-mirror into consuming apps). Pairs with yettagam-software-design (which designs the schemas this process publishes).
---

# Yettagam YIP Governance

A **YIP** (Yettagam Improvement Proposal) is the unit of change for the published
yettagam schema — to yettagam what EIPs are to Ethereum. Every addition or revision
to the *global* schema is proposed, reviewed, recorded, and merged as a numbered,
immutable YIP. This skill is the end-to-end runbook: author → validate → PR →
Final → deploy → re-mirror. Use [yettagam-software-design](../yettagam-software-design/SKILL.md)
to *design* the types; use this to *publish* them.

## Roles and repos

- **Canonical schema repo**: `MetariumProject/yettagam-net-website` — where YIPs and `.ytype`
  files live and where the PR is opened (against `main`). **The local checkout path differs per
  machine — discover it, never assume.** Find it and export it once per session, then use
  `$YETTAGAM_REPO` in every command below:
  ```bash
  export YETTAGAM_REPO="$(find ~/Projects ~ -maxdepth 4 -type d -name yettagam-net-website 2>/dev/null | head -1)"
  [ -n "$YETTAGAM_REPO" ] || { echo "clone MetariumProject/yettagam-net-website first"; }
  ```
  (If it's not checked out, `gh repo clone MetariumProject/yettagam-net-website`.)
- **The process is YIP-0039** (`yips/yip-0039.md`, Final; it superseded YIP-0000). Read
  it when a case isn't covered here; where this skill and YIP-0039 differ, YIP-0039 wins.
- **Roles (YIP-0039 §2).** An **author** opens the YIP's PR and answers for it. An
  **editor** is any account with write access: editors assign numbers, move statuses,
  merge and deploy. An **approver** is an editor who is not an author of that YIP. An
  author **never merges their own YIP on the strength of their own review**, and there is
  no fast-track from Draft to Final: every YIP goes through Review and Last Call.
- **Live site**: served by **App Engine project `yetttagam-net`** (note the triple
  `t`), NOT by GitHub. Merging to `main` does NOT make the new URLs serve — a deploy
  does.
- **Consumers** that vendor an offline mirror and must re-pin after a Final YIP: each consuming app keeps
  its own mirror (a ytypes mirror JSON + a catalog) and re-pins on its own schedule.

## What requires a YIP (vs. staying private)

A YIP is required to: add a new global yType, publish a new version of an existing
type, change the meta-schema or yObj template, or add/version/re-point a type in
`ytypes/index.json`.

A type an application **keeps to itself does NOT require a YIP** — it is private org
IP (all rights reserved by default) and lives in that app's own registry. **Submitting
a YIP is a deliberate, voluntary act of publication**: on merge the type is published
under Apache-2.0 and anyone may implement it. There is no automatic graduation. Decide
deliberately whether a type is graduating to the shared schema or staying private.

## Workflow map & progress (render in chat)

Render this map inline in chat when the skill first triggers in a session, when routing is ambiguous, or
when the user asks what's happening; mark the active phase with `▶`. The full lifecycle is shown; the
boxed region is THIS skill's (editor) side.

```
  propose → generalize → validate → open PR (Draft)   (yettagam-yip-submission — contributor)
                          │
                 hand-off ▼  the open PR
┌─────────────────────────┼─────────────────────────────────┐
│ ┌───────────────────────▼──┐                              │
│ │ 1 · Review the proposal  │  widening-only? validates?   │
│ └────────────┬─────────────┘  generalized? number assigned│
│              ▼                                            │
│ ┌──────────────────────────┐    rejected / withdrawn      │
│ │ 2 · number→Review→Last   │───────────▶ close            │
│ │     Call (≥7/14d)→approve│   (Withdrawn / Rejected)     │
│ └────────────┬─────────────┘                              │
│              ▼                                            │
│ ┌──────────────┐   ┌──────────────┐   ┌────────────────┐  │
│ │ 3 · Final in │──▶│ 4 · DEPLOY   │──▶│ 5 · Re-mirror  │  │
│ │  merge + tag │   │  the site    │   │   consumers    │  │
│ └──────────────┘   └──────────────┘   └────────────────┘  │
│   merge alone does NOT serve — the deploy is the step     │
└───────────────────────────────────────────────────────────┘
  design the types themselves → yettagam-software-design
```

For any multi-step run, render the suite-standard progress panel (✅ ▶️ ⬜ ❌, `[n/m]` counter, re-render
the whole block at each milestone, stable step numbers — see `skills/README.md`). Example, mid-lifecycle:

```
Govern YIP-XXXX "recipe-card"                             [4/6]
  ✅ 1  numbered, Review — check-yips.py green, widening-only
  ✅ 2  Last Call closed (7d) + approving review from a non-author editor
  ✅ 3  merged with status Final; tagged schema-vX.Y.Z
  ▶️ 4  deploy — confirming with the user, then gcloud app deploy…
  ⬜ 5  live URLs return 200; index version bumped
  ⬜ 6  consumers re-mirrored + their tests green
```

## Versioning contract (YIP-0039 §7)

Two independent axes: your **application version** and the **schema version** (the
`version` field of `ytypes/index.json`, moved by each Final YIP that changes the published
set; a Meta or Informational YIP that publishes no type leaves it where it is).

- **Within a major version, every YIP is widening-only** — additive, backward
  compatible: new types, new *optional* fields, new enum values, loosened constraints.
  An app pinned to `1.x` can adopt any `1.y`, `y ≥ x`, at its own pace. This is a
  **minor bump** of the affected type(s) (e.g. `media/1.0.0 → 1.1.0`).
- A change that could invalidate a previously-valid yObj — removing/renaming a field,
  narrowing a type or enum, adding a required field or `pattern`, tightening
  `minimum`/`maximum`, closing `additionalProperties`, dropping a parent from
  `inherits_from` — is **breaking** and needs a **new MAJOR version** of that type
  (`{name}/{X+1}.0.0/`). Old permalinks are immutable and served forever.
- A **brand-new type** starts at `1.0.0`.
- A change that leaves the runnable `schema` identical (descriptions, examples,
  `definition`, a `$schema` re-point) is a **patch** bump — still a new version under a
  new YIP.
- **Published files never change.** Once Final and deployed, a versioned file is never
  edited or deleted — no errata in place, however small. `latest.ytype` is the only file
  that moves (a byte-identical copy of the highest version). The validators' SHA-256 pins
  catch any edit.
- **The manifest version** (`version` in `ytypes/index.json`) moves once per Final YIP
  that changes the published set: major if any type goes major or leaves the manifest,
  else minor if a type is added or goes minor, else patch. A Meta/Informational YIP that
  publishes no type does not move it.

Enums: prefer `x:enum` (UI-hint, not enforced) over a real `enum` in the runnable
schema, so future values never invalidate a yObj. Keep new fields OPTIONAL (do not
add to `required`) to stay widening.

## File layout for any schema change

```
ytypes/<name>/<version>/<name>.ytype     # versioned permalink — IMMUTABLE once Final
ytypes/<name>/latest.ytype               # mutable convenience copy, identical to newest
ytypes/index.json                        # entry added/bumped; top-level `version` bumped
yips/yip-XXXX.md                         # the proposal (copy yips/yip-template.md)
yips/index.json                          # add { yip, title, status, type, author, created, url }
```

**Own-fields-only convention (schema 4.0.0, the YIP-0008–0015 freeze campaign).** A `.ytype` declares
**only its OWN new fields**; inherited fields (base's required six + the shared specs) resolve through
`inherits_from`, they are NOT re-declared per type. This reversed the old "re-declare everything" rule and
removed ~3,000 duplicated lines — and it means a change to a shared field (like `source`) is made **once on
the type that owns it**, not copied across the whole inheritance branch.

- **`graph` is an array of edges**, defined once on `base` (`base.graph` is `type:array` of lean edge
  items `{predicate, ytype, ytype_label, yobj, yobj_label}` — the old `type:object {ypath}` collision is
  gone).
- **Two-tier predicate vocabulary, defined once in `base`/meta-schema** (don't copy it per type): an
  **infra** tier — a closed, validator-enforced `enum` of the `custody:`/`identity:` predicates — and a
  **content** tier — closed namespaces (`temporal:`/`spatial:`/`part:`/`cause:`/…) whose names are a curated
  enum that GROWS via widening YIPs. Per-type `definition` is stubbed to `{predicateGroups:{}}` (the
  `principal` type proves `{}` validates) rather than carrying a verbatim copy.
- **`x:` hint keys** (`x:enum`/`x:format`/`x:minimum`/`x:maximum`) are declared in `$defs.propertySpec`
  with `additionalProperties:false`, so a typo'd `x:enom` is rejected. The runnable `enum` stays absent
  (hints don't invalidate future values; see the enum rule above).

Full rationale: [`docs/yettagam-schema-freeze-recommendations.md`](../../docs/yettagam-schema-freeze-recommendations.md).
Don't quote the live schema version from memory: read it
(`curl -s https://yettagam.net/ytypes/index.json`, field `version`). The meta-schema is **1.0.1**, and the
own-fields-only convention has held since 4.0.0.

## Author + validate (script-driven)

Generate the files with a small Python script rather than by hand (keep the builder out
of the commit: a scratch or gitignored path). Per the own-fields-only convention, the
script declares **only the type's own new field specs** (base's required six + the predicate vocab resolve
through `inherits_from`), stubs `definition` to `{predicateGroups:{}}`, writes each `<name>.ytype` +
identical `latest.ytype`, updates `index.json`, then VALIDATEs. A YIP is not done until:

1. every `.ytype` validates against the **meta-schema 1.0.1**
   (`ytype/1.0.1/schema.json`) — name `^[a-z0-9_-]+$`, label `^[A-Za-z0-9\s_-]+$`,
   `inherits_from` items match the `/ytypes/<name>/` directory form;
2. each `schema` section is a runnable JSON Schema (Draft 2020-12 `check_schema`);
3. each concrete type has a demo yObj that validates against its schema;
4. for a widening change, an OLD yObj **without** the new field still validates
   (backward-compat proof);
5. the YIP ships `yips/yip-NNNN/examples/validate.py` that follows **YIP-0039 §8**: it
   reads **only files it pins by SHA-256** (the versions it publishes, the versions it
   compares against, each parent at the version it resolves against, the meta-schema,
   and any other YIP's example files it reuses), **never** a `latest.ytype`,
   `ytype_template/latest/` or `ytypes/index.json`, resolves inheritance at the pinned
   parent versions, exits 0 only when every check passes, and uses **only the packages in
   `scripts/requirements.txt`** (a YIP that needs another adds it there, in the same PR);
6. `scripts/check-yips.py` passes on the branch. It runs every validator plus the
   repo-wide checks (manifest permalinks exist and equal `latest`, every type validates
   against its meta-schema, `yips/index.json` agrees with the YIP files). CI runs it on
   every PR and push to `main`.

Install the checker's dependencies first — system `python3` lacks `jsonschema`, and the
checker then reports every validator as failed:

```bash
cd "$YETTAGAM_REPO"
python3 -m venv .venv && .venv/bin/pip install -r scripts/requirements.txt   # .venv is gitignored
.venv/bin/python scripts/check-yips.py      # must end "ALL PASS"
```

For ad-hoc checks, use any Python with `jsonschema` installed — e.g. one of this repo's service venvs (after `ops/setup.sh`,
`services/bootstrap/.venv/bin/python`), or `python3 -m venv .venv && .venv/bin/pip install jsonschema`.

```python
from jsonschema import Draft202012Validator
import json, os
REPO = os.environ["YETTAGAM_REPO"]                # discovered above — do not hardcode
META = json.load(open(f"{REPO}/ytype/1.0.1/schema.json"))
v = Draft202012Validator(META)
errs = list(v.iter_errors(my_ytype_doc))          # must be []
list(Draft202012Validator(my_ytype_doc["schema"]).iter_errors(demo_yobj))  # must be []
```

## Merge lifecycle (YIP-0039 §3–§6)

`Draft → Review → Last Call → Final → Superseded`, or `Withdrawn` / `Rejected` at any
point before Final (a numbered YIP keeps its index entry either way).

```bash
cd "$YETTAGAM_REPO"
git checkout -b schema/<slug>                 # or add-type/<name>
git add ytypes/ yips/
git commit -m "YIP-XXXX: <title>"
git push -u origin schema/<slug>
gh pr create --draft --base main --title "YIP-XXXX: <title>" --body "<motivation + version impact>"
```

1. **Draft** — a GitHub *draft* PR with the YIP file (from `yips/yip-template.md`), its
   type files and its `validate.py`. The number may still be `XXXX`.
2. **Review** — an editor assigns the number: the next integer after the highest in
   `yips/index.json` **and in any open PR that already holds one**. Numbers are never
   reused, even for Withdrawn/Rejected. Rename `yip-XXXX*` → `yip-NNNN*`, set it in the
   front matter, the index entry and the PR title, then `gh pr ready <n>`.
   `check-yips.py` must pass. `main` never holds an unnumbered YIP.
3. **Last Call** — an editor comments on the PR opening it **with its end date**: at
   least **7 days**, or **14 days** for a Meta YIP or any type going to a new major. If
   no approver is likely, state the extra 7-day wait (step 4b) in the same comment. Set
   status `Last Call` in the YIP and the index. Open it only when **no review comments are
   still open** on the PR (YIP-0039 §3). Any objection is resolved on the PR. A
   substantive change (any type file, or the Specification) returns it to Review;
   wording fixes don't.
4. **Final** — merged by an editor, only after Last Call has ended, only with
   `check-yips.py` green on the merge result, and only with **one of**:
   - **(a)** an approving GitHub review from an approver (an editor who is not an
     author), or
   - **(b)** if no approver is available, a further **7 days** after Last Call with no
     objection, as stated when Last Call opened.

   Flip the status to `Final` in the YIP and the index **in the merge itself**, set
   `final` and `schema_version` on the index entry, merge, and tag:

   ```bash
   gh pr merge <n> --squash --delete-branch
   git checkout main && git pull --ff-only
   git tag schema-vX.Y.Z && git push origin schema-vX.Y.Z
   ```

   - **`final` is the deploy date, not the merge date** (YIP-0039 §9). Set it to the date
     you will deploy, and deploy that day. If the deploy slips to another day, correct
     `final` in a follow-up commit to `yips/index.json` on `main` (the index is not a
     published versioned file), and let it go out with that deploy.
   - **`schema_version`** is the manifest version the YIP produced. For a Meta or
     Informational YIP that publishes no type, that is the **unchanged** current version.
   - **Tag clash (this skill's reading; YIP-0039 does not cover it).** YIP-0039 §9 says
     the merge commit of **every** Final YIP is tagged `schema-vX.Y.Z` with the manifest
     version it produced. When the manifest did not move (a Meta or Informational YIP),
     that tag name already exists on an earlier merge, and the YIP does not say what to
     do. Never move, delete or force-push an existing tag. Our interpretation: leave the
     existing tag where it is, do not tag this merge, and say on the PR that the manifest
     did not move and the YIP was therefore not tagged, so an editor can disagree.
     (`git tag` fails on an existing name; treat that failure as this case, not as
     something to override.) Every merge that moves the manifest is tagged, as §9 says.

Merge YIPs **one at a time**, in the order they become ready. A YIP that falls behind
`main` is rebased and its manifest version recomputed before it merges.

**Superseding.** A Final YIP is immutable. A later change is a new YIP that names it in
`supersedes:`; the old YIP's status and a `superseded-by:` line are the only edits it
ever gets.

**If the person tells you to skip a step** (no Last Call, no approver), that is their
call as an editor, but say plainly that it departs from YIP-0039, and record it in the
merge commit message and in the PR description (e.g. "Last Call waived by the editor").
`yips/index.json` entries have no note field (only `yip`, `title`, `status`, `type`,
`author`, `created`, `url`, `final`, `schema_version`), so do not add one there.
Never skip one on your own.

## Post-merge: DEPLOY (the step that's easy to forget)

Merging to `main` does NOT make the new URLs serve. Deploy the App Engine site — from
`main` only, at a commit where `check-yips.py` passes:

```bash
cd "$YETTAGAM_REPO"
gcloud app deploy app.yaml --project=yetttagam-net    # triple-t project id
```

Then verify the live URLs return 200 (not 404):

```bash
curl -so /dev/null -w "%{http_code}\n" https://yettagam.net/ytypes/<name>/latest.ytype
curl -s https://yettagam.net/ytypes/index.json | python3 -c "import sys,json;print(json.load(sys.stdin)['version'])"
```

> Production deploy is outward-facing — confirm with the user before running
> `gcloud app deploy` unless they've told you to ship it.

## Post-merge: re-mirror into consumers

Apps consume the schema **offline-first and pinned** — they poll
`https://yettagam.net/ytypes/index.json`, compare `version`, and refresh their mirror
on their own schedule. For a consuming app that vendors a mirror (do this after the types exist locally or live):

- Add new types + replace bumped docs in the app's ytypes mirror JSON
  (`types` dict keyed by name; this seeds the validation registry via
  `mirror_standard_types()`), bump its `index_version`.
- The curated `yettagam_ytypes_catalog.json` is the **agent upload/content** contract,
  NOT a full mirror — it stays its core 17 (matching how earlier graduated types went
  mirror-only). Only bump versions of types already in it; do not add infra types.
  Its test hardcodes `len==17` and `manifest_version=="1.0.0"`.
- Run `tests/test_ytype_registry.py tests/test_yettagam_ytype_catalog.py`; smoke-test
  that a new type flattens through `resolve_flattened` and a demo yObj validates.

**mnem-archivist consumes the schema too** — it uses a bundled snapshot that ships in the mnem-core wheel
(`mnem_core/schemas/yettagam/`) that its validation gate (`content.schema.validate_yobj`)
validates against. After a Final YIP, re-mirror it with **`ops/mirror-schema.py`** (refresh from the
checkout; `--check` is the drift guard, also a test). **Widening (minor)** = re-mirror only — existing
builders still emit valid yObjs and old sealed yObjs still validate. **Breaking (major)** = re-mirror, then
the builders' pinned enum/required constants diverge from the new schema and their tests fail, pointing at
exactly what to update (then add a `build_*`/`make_yobj` change for any new required field).

## Checklist

1. Does this actually need a YIP (global) or stay private? Deliberate publication?
2. Widening (minor bump, optional fields, `x:enum`) or breaking (new major)? Old yObjs still valid?
3. Applied the field change to EVERY type that self-declares it (e.g. all six media types for `source`)?
4. Versioned `.ytype` + identical `latest.ytype` for each; `index.json` entry + top `version` bumped?
5. `yips/yip-XXXX.md` + `yips/index.json` entry added?
6. All `.ytype` validate vs meta-schema 1.0.1; demo yObjs validate; backward-compat proven;
   `validate.py` pins every input by SHA-256 (other YIPs' reused example files too), reads
   no `latest`/`index.json`, and imports only what `scripts/requirements.txt` lists?
7. Draft PR → numbered at Review → Last Call (≥7d, 14d for Meta/major) with its end
   date → approved by a non-author editor (or the stated 7-day wait) → `check-yips.py`
   green → status Final in the merge, `final` = deploy date → tagged `schema-vX.Y.Z`
   (§9; when the manifest did not move, see "Tag clash")? Published files never
   edited again?
8. **Deployed** to `yetttagam-net` and live URLs return 200?
9. Consumers re-mirrored (each app's mirror + catalog) and their tests green?
