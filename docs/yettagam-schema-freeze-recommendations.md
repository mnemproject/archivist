# yettagam schema — last-chance freeze recommendations

From the schema audit (5 lenses → synthesis → adversarial critic, all claims verified against
`~/Projects/yettagam-net-website/ytypes/`). Nothing is in production, so **reductive and
breaking changes are allowed now and only now**. Ship as **one breaking meta-schema bump (`ytype/1.1.0`) +
a coordinated re-publish** of the touched types. This is the YIP source; turn it into proposal(s) via the
`yettagam-yip-submission` skill.

Today: 36 listed types (manifest 2.0.0), meta-schema `ytype/1.0.1`. The critic verified the corrections
below — heed them; the raw synthesis over-reached in four places.

## DO — high-confidence, evidence-backed
1. **Resolve the `graph` object-vs-array collision** *(the single clearest bug)*. `base/latest.ytype`
   declares `graph` as `type:object {ypath}`; `principal` + ~20 children declare it `type:array` of triples —
   irreconcilable under base's own `conflictResolution=merge`. Make `base.graph` the **array-of-edges**
   form; if the `{ypath}` pointer is still wanted, keep it as a separate `graph_ref`. Adopt `principal`'s
   **lean 5-field** edge item `{predicate, ytype, ytype_label, yobj, yobj_label}`; drop the verbose
   `inverse` + `properties{symmetric,transitive,reflexive,weight,confidence,temporal,provenance}` (these
   are the derived/cached fields the model bans in immutable yObjs). **Keep an optional
   `valid_from`/`valid_until`** on the edge item now — address lifecycle needs it, and re-adding it later
   is a second breaking change.
2. **Make predicate validation real — in TWO tiers; do NOT collapse the vocabulary.** Today only the
   `namespace:name` *shape* is patterned and the *name* is free text, so a typo (`spatial:wthn`) seals into
   an immutable yObj forever. Fix the validation without shrinking expressiveness:
   - **Infra tier — `custody:` + `identity:`** — a **closed, validator-enforced `enum`** of the 9
     predicates (sealed_on, runs_on, stored_on, within, controls, signs_with, serves, supersedes,
     replicates), defined **once on `base`**. Non-negotiable: the inventory is machine-walked by
     `locator.py` (which already enforces this exact set) and immutable. Align `locator.py` to the final
     form — **namespacing the infra predicates keeps ONE uniform `namespace:name` format** (a one-line
     locator change). `within` *is* spatial containment, so the infra walk may simply **reuse
     `spatial:within`** rather than mint `custody:within`.
   - **Content tier — the semantic namespaces (`temporal:`, `spatial:`, `part:`, `cause:`, `skos:`, …)** —
     **KEEP the vocabulary** (it actively associates content yObjs and must stay extensible). Validate the
     **namespace** (closed allow-list, no `customns:`) and make the **names a curated `enum` that GROWS via
     widening YIPs** — typo-safe *and* extensible (a new relationship = a minor additive bump, the yettagam
     way). Seed the enum with the relationships actually in use.
   Drop the dead `x:pattern` and the per-type `inverse` x:enum; the two real enums replace them. Keep an
   optional `valid_from`/`valid_until` on the edge item (address lifecycle).
3. **Deduplicate the predicate vocabulary — hoist, don't delete.** The identical 7129-char block is
   copy-pasted across ~22 types. Define **both** enums (the infra set + the curated content set, per #2)
   **once in `base`/meta-schema**, inherited by all, then stub the per-type copies to
   `{predicateGroups:{}}` (`principal` already proves `{}` validates). Still ~3,000+ lines removed — but the
   vocabulary survives in one canonical place, **not** deleted.
4. **Harden the `x:` hint convention.** The un-prefixed `enum/format/minimum/maximum/pattern` already exist
   in `$defs.propertySpec`; what's missing are the **`x:`-prefixed** variants the infra types actually use.
   Declare `x:enum`/`x:format`/`x:minimum`/`x:maximum` and set `propertySpec.additionalProperties:false` so
   a typo'd `x:enom` is rejected. (Declarative hardening — *not* the structural emergency the synthesis
   framed; no yObj is mis-validated today because `x:enum` is a hint.)
5. **`gcs` cleanup — carefully.** Delete **only** `ytypes/gcs/latest.ytype` (the de-listed file a
   directory-walker would treat as a 37th type). **Keep `gcs/1.0.0/gcs.ytype`** — YIP-0005 promises it
   immutable and served forever; deleting the family violates that.
6. **Hygiene:** re-point the 10 `$schema`-1.0.0 stragglers (commit, ibase, list, exhibition,
   platform_specific, url, venue, vr_device, x_tweet, youtube_video) to the new version; unify the
   divergent `provider` enum (machine/network_policy 6-value vs cloud_object_store 5-value) into one.

## DO WITH MODIFICATION — the critic's corrections matter here
7. **Device merge — spare `hardware`.** Collapse the **infra** subtree (machine + harddisk +
   hardware_wallet + the abstract `device`) into ONE concrete `device` with a required `device_kind` enum +
   kind-specific optional fields. **Keep `hardware` as the shared physical-identity parent** — `vr_device`
   (a *content/exhibition* type) still inherits make/model/serial from it; deleting `hardware` orphans it.
   `device` must re-declare the `storage_location` fields it loses when it stops inheriting it.
8. **New forward-fit types + `principal` reshape + storage split** — genuinely missing, worth doing
   greenfield, but: (a) **every new type carries base's 6 required fields** (ytype, ytype_label, name,
   label, description, uuid); (b) the new `service.service_kind` enum must cover **all 9** existing
   `machine.roles` values (validator/archive/rpc/gateway/coordinator/**build/worker/storage**/other) or
   that vocabulary is silently lost; (c) **sequence** the `storage_location` rename (`location_kind`→`kind`)
   / place-vs-store split / device-re-parent rather than doing all three on the most-inherited field at
   once.

## DROP / DEFER — over-reach
9. **Do not fold `entity_individual`/`entity_institution`.** They carry real distinct fields
   (`masked_identifiers` vs `catalog_slug`/`registry_id`/`registry_scheme`), they're **content-domain**
   (out of the infra scope this audit forward-fits), and folding is a line-count nit. **Fold only
   `account_register`** (verified zero added fields over `account`). Guardrail: `entity` (archive subjects,
   no keys) and `principal` (key-holding operator identity) stay distinct even though both model person/org.

## Agreed as-is
- **Drop `machine.roles[]`** (node-role) once `service` exists — but preserve the full role vocabulary in
  `service_kind` (see #8b). `runs_nodes` is a derived back-pointer the model forbids.
- **Merge `network_policy` + `network_observation`** into one `network_facet` (facet enum {policy,
  observation}) — both are dead today, low-risk; keep it a **facet, not a folder**.
- **Do NOT graduate the 6 draft physical schemas** — superseded by YIP-0005; they bake the forbidden
  scalar/reverse edges (`runs_nodes`/`stores`) and app-specifics YIP-0005 deliberately generalized out.
  Retire the draft dir after the new types land; graduate only genuinely-missing *fields* via a widening YIP.

## Watch-outs for the YIP author
- A meta-schema bump means **new versioned `.ytype` dirs + `latest` pointers for ~22 files + an
  `index.json` version bump** (immutable-versioned-file convention) — not a one-file edit.
- Before deleting the `base.graph={ypath}` object form or the RDF predicate vocabulary, **grep the content
  apps (parann / propertyBook) for live yObjs** that rely on either; the inventory is greenfield but
  already-authored *content* yObjs are not.
