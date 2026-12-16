---
name: yettagam-yip-governance
expose: custodian
description: Propose, validate, merge, and deploy a YIP (Yettagam Improvement Proposal) — the unit of change for the open yettagam.net schema. Use whenever adding a new global yType, publishing a new version of an existing type, changing the meta-schema/yObj template, or editing ytypes/index.json — and for the full merge lifecycle (PR → Final → deploy → re-mirror into consuming apps). Pairs with yettagam-software-design (which designs the schemas this process publishes).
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
- **Maintainer = the repo owner** (the maintainer's git user). The submitter
  opens the PR; the maintainer decides and merges. When you are the maintainer this is a
  **self-merge** — you may fast-track Draft → Final (as YIP-0001 did via PR #2).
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
boxed region is THIS skill's (maintainer) side.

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
│ │ 2 · Draft→Review→Last    │───────────▶ close            │
│ │     Call→FINAL           │                              │
│ └────────────┬─────────────┘                              │
│              ▼                                            │
│ ┌──────────────┐   ┌──────────────┐   ┌────────────────┐  │
│ │ 3 · Merge to │──▶│ 4 · DEPLOY   │──▶│ 5 · Re-mirror  │  │
│ │     main     │   │  the site    │   │   consumers    │  │
│ └──────────────┘   └──────────────┘   └────────────────┘  │
│   merge alone does NOT serve — the deploy is the step     │
└───────────────────────────────────────────────────────────┘
  design the types themselves → yettagam-software-design
```

For any multi-step run, render the suite-standard progress panel (✅ ▶️ ⬜ ❌, `[n/m]` counter, re-render
the whole block at each milestone, stable step numbers — see `skills/README.md`). Example, mid-lifecycle:

```
Govern YIP-XXXX "recipe-card"                             [4/6]
  ✅ 1  reviewed — widening-only, validates vs meta-schema
  ✅ 2  status → Final (yip frontmatter + yips/index.json)
  ✅ 3  merged to main
  ▶️ 4  deploy — confirming with the user, then gcloud app deploy…
  ⬜ 5  live URLs return 200; index version bumped
  ⬜ 6  consumers re-mirrored + their tests green
```

## Versioning contract (widening-only)

Two independent axes: your **application version** and the **schema version** (the
`version` field of `ytypes/index.json`, bumped by each Final YIP).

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
The current live schema is **4.2.0** (yettagam.net, 39 types) — 4.1.0 widened `principal` (self-declared
profile + device host facts), 4.2.0 added the project-mode base library (`north_star`, `milestone`, `skill`).
(Meta-schema is **1.0.1**; the own-fields-only convention has held across all of it.)

## Author + validate (script-driven)

Generate the files with a small Python script rather than by hand (see prior builders
`/tmp/build_yip0002.py`, `/tmp/build_graduation.py` for YIP-0001). Per the own-fields-only convention, the
script declares **only the type's own new field specs** (base's required six + the predicate vocab resolve
through `inherits_from`), stubs `definition` to `{predicateGroups:{}}`, writes each `<name>.ytype` +
identical `latest.ytype`, updates `index.json`, then VALIDATEs. A YIP is not done until:

1. every `.ytype` validates against the **meta-schema 1.0.1**
   (`ytype/1.0.1/schema.json`) — name `^[a-z0-9_-]+$`, label `^[A-Za-z0-9\s_-]+$`,
   `inherits_from` items match the `/ytypes/<name>/` directory form;
2. each `schema` section is a runnable JSON Schema (Draft 2020-12 `check_schema`);
3. each concrete type has a demo yObj that validates against its schema;
4. for a widening change, an OLD yObj **without** the new field still validates
   (backward-compat proof).

Use any Python with `jsonschema` installed — e.g. one of this repo's service venvs (after `ops/setup.sh`,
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

## Merge lifecycle (Draft → Final)

Status: `Draft → Review → Last Call → Final` (or `Withdrawn`/`Rejected`). The
maintainer merges; a solo maintainer may go straight to Final.

```bash
cd "$YETTAGAM_REPO"
git checkout -b schema/<slug>                 # or add-type/<name>
git add ytypes/ yips/
git commit -m "feat(schema): YIP-XXXX <title>"
git push -u origin schema/<slug>
gh pr create --base main --title "YIP-XXXX: <title>" --body "<motivation + version impact>"
```

On acceptance (maintainer), flip the YIP to **Final** in both `yips/yip-XXXX.md`
frontmatter and the `yips/index.json` entry, commit, then merge:

```bash
git commit -am "yip: mark YIP-XXXX Final"
git push
gh pr merge --squash --delete-branch      # maintainer self-merge
```

Final YIPs are immutable; superseding one requires a new YIP. Assign the next free
number (check `yips/index.json`) — the maintainer owns numbering.

## Post-merge: DEPLOY (the step that's easy to forget)

Merging to `main` does NOT make the new URLs serve. Deploy the App Engine site:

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
6. All `.ytype` validate vs meta-schema 1.0.1; demo yObjs validate; backward-compat proven?
7. PR opened against `main`; status → Final on merge; immutable thereafter?
8. **Deployed** to `yetttagam-net` and live URLs return 200?
9. Consumers re-mirrored (each app's mirror + catalog) and their tests green?
