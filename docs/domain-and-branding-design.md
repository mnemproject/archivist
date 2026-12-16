# Domain mapping & branding — a permanent, book-recorded naming system

A custodian **controls its root domain** (DNS zone control IS custody — see the operator skill), so the
custodian's **inventory book is the AUTHORITY** over what URL points where and what a product is called.
The live DNS records and the deployment registry's `domain:` field become **PROJECTIONS** of the book,
never a parallel truth. This design has three parts, built in sequence. **Everything starts testnet;
mainnet URLs are PERMANENT.**

## The through-line: mainnet is forever, testnet is a sandbox

Development churns — a host gets re-mapped, a service is renamed, a resource is torn down and rebuilt.
That churn belongs to **testnet**, where records are freely mutable. A **mainnet** promotion is a
deliberate, one-way, irreversible act: it FREEZES the binding permanently. So the invariant the whole
system leans on is: *once a URL is mainnet, it never changes what it points to, and it is never retired.*
Names and URLs you publish to the world are promises; the registry makes that promise structural.

## Part 1 — the `domain_mapping` registry  *(BUILT NOW)*

`services/physical/physical/domain_mapping.py` — a **book-local `domain_mapping` yType** (the twin of
`cloudrun_service`), recorded in the custodian's inventory under `domain_mappings/`. One record per host.

**Fields:** `host` (the full FQDN — the record's IDENTITY, a deterministic `uuid5` on the normalized
lowercased host), `resource_id` (what it maps to — a cloudrun_service `provider_ref`, a `book_uuid`, or a
service endpoint), `root_domain` (the custodian's apex the host sits under), `tier` (`testnet`|`mainnet`,
**default testnet**), `status` (`active`|`retired`, default active), and optional `target` (the DNS
target — the run.app host, or `ghs.googlehosted.com` for a Cloud Run domain mapping), `mapping_kind`
(`proxied_cname`|`domain_mapping`|`a_record` — how it's realized in DNS), `dns_record_id` (the
Cloudflare record id — a non-secret pointer), `created_at`.

`build_domain_mapping(...)` validates every closed vocabulary and that `host` is a syntactically valid
FQDN **ending in `.<root_domain>`** (a host must sit under its root) — `ValueError` otherwise.

**The permanence gate — the load-bearing invariant** (`domain_mapping.check_mapping_change`, a pure,
chain-free, unit-testable function; **re-checked at FILE time** in `PrincipalBook.file_domain_mapping`,
not merely at build — the x:enum discipline: closed vocabularies and the permanence rule are enforced at
the DECISION, never trusted from the build):

1. **Default testnet, freely mutable.** No existing record, or the existing is `tier=testnet` → allow
   (supersede in place — dev may re-map `resource_id`/`target`, retire, or promote).
2. **Mainnet host is FROZEN — immutable, append-only.** If the existing is `tier="mainnet"`:
   - a re-file with a DIFFERENT `resource_id` → **raise** (`mainnet host <host> is permanently bound to
     <resource_id> — cannot re-map`); the binding is permanent.
   - retire/delete → **raise** (the URL binding is permanent).
   - demotion mainnet→testnet → **raise**.
   - a same-resource re-file (idempotent — e.g. updating a non-binding field like `dns_record_id`) → allow.
3. **Promotion testnet→mainnet is one-way + allowed** (flip `tier` to mainnet on the same host+resource).
   Once mainnet, rule 2 applies forever.
4. **Custodian-root scoping.** `file_domain_mapping` accepts `held_domains: set[str]` (the custodian's
   DNS-controlled apexes); if provided and `root_domain not in held_domains` → raise. The caller SHOULD
   pass it — `PrincipalBook.held_domains()` computes the full set from the first-class `held_domain`
   records + the principal `default_domain` + active mapping roots (see below).
5. **Append-only / never lose a mapping.** No hard delete. Retiring (testnet only) sets `status="retired"`
   but keeps the record; superseding a testnet mapping is fine (the tree versions it);
   `list_domain_mappings(include_retired=True)` shows the history.

**Surface:** `PrincipalBook.define_domain_mapping_type` / `file_domain_mapping` / `list_domain_mappings`
(mirroring the cloudrun trio, plus the gate); `commission.commission_domain_mapping(...)` (run the DNS
`provision` first, then build + gate-check + file atomically — the domain twin of `commission_cloudrun`).
**Every publish records one:** `publish.fulfil_publish_application` files a `domain_mapping` (tier
`testnet`) alongside the CNAME + the cloudrun_service `public_host`, so a published service always has a
first-class, permanent mapping record.

### The `held_domain` registry — every apex is a registered fact *(BUILT 2026-07-21)*

`services/physical/physical/held_domain.py` — a **book-local `held_domain` yType** recorded in the
custodian's inventory under `held_domains/`, one record per apex (identity = uuid5 on the normalized
apex; re-file supersedes). Fields: `apex`, `dns_provider` (`cloudflare`|`other`), `zone_id?`,
`credentials?` (capability → credential-record uuid — custody POINTERS into `credentials/`, never
secret bytes), `status` (`active`|`released`, append-only), and an optional `email` block
(`mail_domain`, `routing: off|enabled|live`, `mx_cutover_at?`) carrying the apex's mail state for the
envelope service (docs/envelope-build-plan.md).

**Its gate** (`check_held_domain_change`, re-checked at file time in `file_held_domain`): releasing an
apex that still has ACTIVE MAINNET mappings under it RAISES — mainnet URL permanence extends upward to
the apex. **Its commission** (`commission_held_domain`): `verify()` proves zone control FIRST
(`GET /zones?name=<apex>` with the zone token), then build + file atomically.

**`held_domains()` sources from it:** `domain_mapping.held_domains(default_domain, mappings,
held_records)` unions the registered active apexes with the legacy derivations, and
`PrincipalBook.held_domains()` assembles all three from the book — so a second apex no longer needs the
explicit `held_domains={apex}` assertion at its first publish; registering it once
(`commission_held_domain`) is the onboarding act. `fulfil_retire_domain` defaults its held set from the
book when the caller passes none.

## Part 2 — the naming / branding manifest  *(BUILT NOW)*

`services/physical/physical/product.py` — a **book-local `product` yType** (the twin of `domain_mapping`),
recorded in the custodian's inventory under `products/`. One record per stable `product_id`.

**Fields:** `product_id` (the STABLE identity — the record's `uuid5` is on it, e.g. `PLAT-2`; **it NEVER
changes** — it is the decoupling anchor code/skills/records reference), `display_name` (the human/brand
name, e.g. `Live` — **freely changeable**), `resource_id` (what realizes it — a cloudrun_service
`provider_ref` or a `book_uuid`), and optional `host` (the public host — SHOULD match a
`domain_mapping.host`; kept a string, the link is by value), `tagline`, `status` (`active`|`retired`,
**default active**), `created_at`.

`build_product(...)` validates the closed `status` vocabulary and that `product_id` matches the stable-token
shape (an uppercase family + `-N`, e.g. `PLAT-2` — **not** a display name or a URL) — `ValueError` otherwise.

**No permanence gate — renaming is cheap, on purpose.** The `domain_mapping` (§1) freezes a *mainnet host*
because a published URL is a promise; a *brand name* is deliberately renamable, so the `product` record has
no gate. Because the identity is the `product_id` (uuid5 on it), a display_name / host / tagline change is a
**one-record SUPERSEDE** keyed on the unchanged id — the cheap-rename payoff. (A mainnet host the product
points at is still frozen — but that rule lives on the `domain_mapping`, where it belongs.)

**The decoupling principle (the whole point).** Code and skills reference the **stable `product_id`**, never
the display name or URL. The `display_name` + `host` are RESOLVED from the `product` registry (+ the
`domain_mapping`) at the display surface — not hardcoded. So a rebrand **edits the record; code doesn't
move.** What a thing IS (its id + resource) is decoupled from what it's CALLED (its name/host).

**Surface:** `PrincipalBook.define_product_type` / `file_product` / `list_product` (mirroring the
domain_mapping trio, minus the gate — identity = `product_id`, so a rename is one supersede). `products` is
in `NON_INFRA_TOP` so the census/reconcile ignore it (like `domain_mappings`). Retiring keeps the record
(append-only — the naming history survives); `list_product(include_retired=True)` shows it.

## Part 3 — the rebrand skill  *(BUILT NOW)*

A comprehensive, **verified rename**: `ops/rebrand.py` (the executor + verifier, stdlib only — no chain,
no DNS) and `skills/mnem-rebrand/SKILL.md` (the "don't-miss-anywhere" workflow).

**`ops/rebrand.py`** (tested by `tests/test_rebrand.py`):
- `rebrand.py check --old <TOKEN> --new <TOKEN> [--scope code|skills|docs|all]` — DRY RUN: grep every
  occurrence of `<old>` in scope, grouped by file + category (code / skills / docs / config), with counts.
- `rebrand.py apply --old <TOKEN> --new <TOKEN> [--scope ...] [--substring] [--exclude <glob>]` — rename
  `<old>→<new>` (WORD-BOUNDARY by default, so `stream` ≠ `streamer`; `--substring` opts into inside-word),
  then RUN the **assert-no-stragglers gate**: re-grep `<old>` → exit non-zero listing any survivors,
  EXCEPT lines carrying a `# rebrand-ok` marker (the exact allowlist-marker discipline of
  `ops/check-skill-names.sh`). Prints changed files + a green/red verdict.
- Scope: `code`=`services/**`,`ops/**`; `skills`=`skills/**`; `docs`=`docs/**`,`*.md`; `all`=union. Never
  touches `.git`/`.venv`/`node_modules`/`vendor/**` (fork territory) unless `--include-vendor`. It renames
  CODE/SKILL/DOC text ONLY — never on-chain records or DNS.

**The decoupling means most code needs no touching** — a display-name change is a one-record `product`
supersede (§2), a host change is a `domain_mapping` edit (§1); the residual code SYMBOL is the only thing
`rebrand.py` sweeps. The assert-no-stragglers gate is what makes a rebrand trustworthy rather than a source
of drift (a green gate = "nothing left behind", not a hope). **Mainnet URLs, being permanent, are NOT
rebranded** — renaming a mainnet URL is a NEW `domain_mapping`, never a change to the old one; a rename
changes the name, not the promised URL. The `mnem-rebrand` skill documents the worked `stream → live`
example as THE reference: an 11-commit manual hunt reduced to (a) a `product` display_name edit, (b) one
`rebrand.py apply --scope code` for the residual symbol, (c) the gate.

`ops/install-skills.sh` symlinks `skills/*`, so `mnem-rebrand` installs with the suite automatically; it
passes `ops/check-skill-names.sh`, and is wired into the operator routing table + the `skills/README.md`
suite table.
