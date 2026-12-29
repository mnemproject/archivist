---
name: mnem-domains
expose: custodian
description: >-
  The operating manual for a mnem deployment's DOMAIN NAMES, resource↔URL mappings, and product naming.
  Use this WHENEVER the user wants to: map a resource (a service / app / book) to a domain or subdomain;
  get or change the public URL/host of something; spin up a dev/testnet subdomain (e.g.
  project-<id>.<apex>); PROMOTE a mapping to mainnet (freeze the URL permanently); ask "what's the URL /
  host for X", "what domains do we control", or "is this mapping permanent"; rename / rebrand a product or
  change its display name; or decouple a name from a URL. Anything about domains, subdomains, hosts, URL
  mappings, DNS bindings, or product/brand names for a deployment routes here first. The custodian controls
  the root domain; every mapping + product name is BOOK-RECORDED in the custodian inventory — permanent,
  testnet-by-default, MAINNET-IMMUTABLE, append-only. Delegates the deep rename RUNBOOK to `mnem-rebrand`,
  the DNS / Cloud-Run deploy mechanics to `mnem-arann`, and provisioning + DNS custody to
  `mnem-archivist-operator`. Full design: `docs/domain-and-branding-design.md`.
---

# mnem-domains — resource↔URL mapping + product naming (custodian-rooted, permanent)

The single entry point for **domain names** in a deployment: who controls the root, how a resource gets a
URL, when that URL becomes permanent, and how a name changes without breaking anything. It owns the
**mapping + naming + permanence**; it routes the deep **rename runbook** to `mnem-rebrand` and the **DNS /
deploy mechanics** to `mnem-arann`.

## The model — one authority, two projections
- **The custodian CONTROLS the root domain(s).** DNS zone control IS custody (registrar + DNS provider, e.g.
  a Cloudflare zone) — each held apex is a first-class **`held_domain` record** in the inventory
  (`held_domains/`, one per apex; onboard with `commission_held_domain` — verify zone control first, then
  file), with its zone token as a `credentials/` DNS record referenced from `held_domain.credentials`
  (see `mnem-archivist-operator`). A mapping may only sit under a root the custodian actually holds;
  releasing an apex with active MAINNET mappings under it is refused (permanence extends upward).
- **The BOOK is the source of truth.** Every resource→host binding is a `domain_mapping` yObj in the
  custodian inventory; every product name is a `product` yObj there. **DNS (the CNAME / Cloud-Run mapping)
  and the deployment registry's `domain:` field are PROJECTIONS of these records — never a parallel truth.**
- **Naming is decoupled from the URL and from the code.** A `product` binds a STABLE `product_id`
  (e.g. `PLAT-2`) → `display_name` (e.g. `Live`) → `resource_id` → `host`. Code references the `product_id`;
  the name and the URL are data that can change under it.

## The through-line — mainnet is forever, testnet is a sandbox
- **Everything starts `testnet`** (the default `tier`). Testnet mappings are **freely re-mappable** — during
  development use whatever subdomain you like: `project-<id>.<apex>`, `project-<id>.<sub>.<apex>`,
  `project-<id>.<apex>` — remap at will, retire, rename.
- **Promote to `mainnet` → the URL is FROZEN, permanently.** Promotion is **one-way**; from then on the
  permanence gate REJECTS any re-map (host→resource change), retire, or demote. **Once a product is mainnet,
  its URL never changes — you cannot lose or repoint a mainnet mapping.**
- **Append-only.** Retire (testnet only), never delete; the version trail keeps history; a mainnet host stays
  reserved forever. *You never lose an old mapping.*

## Functions — what to call (all book-recorded in the custodian inventory)
| Intent | Call |
|---|---|
| Register a held apex (onboard a domain) | `physical.commission.commission_held_domain(inventory, apex=…, verify=<the zone-control proof>, signer=…, committed_at=…)` |
| List held apexes / the gate's held set | `inventory.list_held_domains()` / `inventory.held_domains()` |
| Map a resource to a host (atomic: DNS + record) | `physical.commission.commission_domain_mapping(inventory, host=…, resource_id=…, root_domain=…, tier="testnet", signer=…, committed_at=…, held_domains=inventory.held_domains(), provision=<the DNS create>)` |
| Record an apex that is ALREADY live on App Engine (no DNS, routing or certificate change) | toolbox `bind_apex` with `{apex, resource_id, project, record_existing: true, also_hosts: ["www.<apex>"]}` — the apex must be held first (`attach_apex`) and the running deployment recorded. Refuses unless the mapping, public DNS and dispatch rules already agree |
| File a mapping directly (gate runs at file time) | `build_domain_mapping(...)` → `inventory.file_domain_mapping(mapping, signer=…, committed_at=…, held_domains={…})` |
| Look up "what's the URL for X" / list mappings | `inventory.list_domain_mappings()` → `host → resource_id, tier, status` |
| **Promote to mainnet (freeze the URL)** | re-file the mapping with `tier="mainnet"` — **irreversible; present-for-approval** |
| Name a product / change its display name | `build_product(product_id, display_name, resource_id, host, …)` → `inventory.file_product(...)` (same `product_id` supersedes) |
| List products | `inventory.list_products()` |
| Rename a code identifier / full rebrand | → **`mnem-rebrand`** (the runbook: `ops/rebrand.py` + the assert-no-stragglers gate) |
| Publish a service onto a subdomain (deploy + map) | `physical.publish.fulfil_publish_application` (files the `domain_mapping` too) — deploy detail in **`mnem-arann`** |

## The permanence gate — the rule, enforced at FILE time
`domain_mapping.check_mapping_change(existing, new, *, held_domains)` runs inside `file_domain_mapping`
(defense in depth — re-checked at the decision, never trusted from the build):
1. **Custodian-root scoping:** `new.root_domain` must be in `held_domains` (the custodian's DNS-controlled
   apexes — `inventory.held_domains()` assembles the set from the `held_domain` records + the principal
   `default_domain` + active mapping roots) — else reject. The host must be a subdomain of its `root_domain`.
2. **Testnet (or brand-new) → allow** (freely mutable: remap resource_id/target, retire, or promote).
3. **Mainnet → FROZEN:** reject a different `resource_id` (host permanently bound), reject retire, reject
   demote to testnet; an idempotent same-resource re-file (e.g. updating `dns_record_id`) is allowed.
4. **Promotion testnet→mainnet is one-way;** thereafter rule 3 holds forever.
> **Currency:** resume/`refresh()` the inventory book to the live chain root before filing, so the gate sees
> the real existing record (a stale book could miss a mainnet binding). Same discipline as every write.

## Decoupling — why a rename is cheap (the whole point)
Code, skills, and records reference the **stable `product_id`**, never the display name or the URL. A
rebrand is a **one-record supersede** on the `product` (name/host change) — code doesn't move. The past
`stream → live` rebrand (a ~10-commit manual sweep) becomes: one `product` display-name edit + one gated
`ops/rebrand.py` pass for the residual code symbol. That is the payoff of this system.

## Rebrand — overview (the deep runbook is `mnem-rebrand`)
Three routes; take the cheapest that applies:
- **A. Display-name / tagline** → edit the `product` record (one place). Never sweep code for a display name.
- **B. Host / URL** → edit the `domain_mapping`. **A mainnet host is FROZEN** — "renaming" a mainnet URL is a
  NEW mapping under a new host, never a change to the old; testnet hosts remap freely (+ the DNS change).
- **C. Code identifier** (a residual symbol like `stream`→`live`) → `ops/rebrand.py check` then `apply`, which
  ends in the **assert-no-stragglers gate** (re-grep the old token → non-zero if any remain, except
  `# rebrand-ok` lines). The rename isn't "done" until the gate is green.
See **`mnem-rebrand`** for the full step-by-step, the gate mechanics, and the `stream → live` worked example.

## DNS / Cloud-Run mechanics (deploy detail is in `mnem-arann`)
How a mapping is realized in DNS depends on the target:
- **VM / public-IP origin** → a plain Cloudflare CNAME/A (proxied) — "just works".
- **Cloud Run** → a **domain mapping + DNS-only CNAME to `ghs.googlehosted.com`** (a plain proxied CNAME 404s
  — Cloud Run routes by Host; the Host-rewrite Origin Rule is Enterprise-only; and domain mappings are
  **not** offered in every region — `asia-southeast1` isn't, use `asia-east1`/`asia-northeast1`).
- **`get.mnem.com`** → the getmnem download service (Cloud Run, `services/getmnem`; code-distribution plan D3):
  a Cloud Run target like the above, filed as a `domain_mapping` under the `mnem.com` apex.
Full mechanics + the gotchas: **`mnem-arann` → "Publishing a public service" + "Cloud Run + custom-domain gotcha"**
(cross-referenced so it lives in one place, not duplicated here).

## When a domain route FAILS — read the status code, it names the cause

Domain routes fail by CONFIGURATION far more often than by logic, and each status maps to one gap. Do not
debug the domains code until these are excluded (all three seen live on mummai 2026-09-14):

| status | what it means | the fix |
|---|---|---|
| **502** on any domains route | NO Cloudflare token resolved. `CloudflareUnavailable` subclasses `CfError`, and the gateway maps `CfError` → 502 with its message — deliberately, so an unresolvable token reads as a typed failure instead of a fallback to the fake | provision the token; see `mnem-archivist-operator` → "Domains are a SEPARATE provisioning step" |
| **501** from a hand tool | an UNCONFIGURED SEAM — the driver raises `NotImplementedError` rather than fabricating a client. The message names the exact env var | set what it names (`MNEM_HAND_IDENTITY`, `cf_zone_id`, …) |
| **409** with `blockers` | the hand got through and REFUSED, naming the remaining human act | render the sentences VERBATIM — they are the operator's instructions |

**`held` does not mean a `held_domain` record exists.** `describe_apex` computes `held` from a THREE-SOURCE
union — the held_domain registry, the default_domain, and *the `root_domain` of every active mapping*. So an
apex with mappings under it and NO registry entry reads as held in the console, and `attach_apex` looks
already done when it never ran. This is what a "secondary domain that was added as an apex" usually turns
out to be. Check the registry itself before believing the console:

```
GET {index}/books/{principal_book}/list?ytype=/ytypes/held_domain/
```

Zero entries with mappings present means the apex was never attached — the fix is to run `attach_apex`
(needs `zone_id` + the token's `secret_name`), which is also the ONLY thing that records custody.

**There is no detach.** No `detach_apex` tool exists; release is a re-file with `status="released"`, and the
release wall REFUSES it while any active MAINNET mapping sits under the apex. Mainnet bindings are frozen
permanently — no re-map, no retire, no demote — so keep exposures on `tier: testnet` until a URL is meant
to be forever.

## Routing — where a domain ask goes
| The user wants… | Go to |
|---|---|
| map / change / look-up / promote a domain·subdomain·URL·host mapping | **HERE** (the functions table above) |
| rename / rebrand a product, domain, or code identifier (the full runbook) | **`mnem-rebrand`** |
| deploy a service + wire its DNS resident (Cloud Run, Cloudflare, the region/Origin-Rule gotchas) | **`mnem-arann`** |
| hold a domain (DNS zone custody), provision the archive, the `credentials/` DNS record | **`mnem-archivist-operator`** |

## Design of record
`docs/domain-and-branding-design.md` — the full three-part model (the `domain_mapping` registry, the
`product` naming manifest, the rebrand skill) and the mainnet-is-forever / testnet-is-a-sandbox rule.
