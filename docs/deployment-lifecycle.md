# Deployment lifecycle — principal book · request-book topology · commission / decommission / restore

Design of record for the full deployment lifecycle, folding the 2026-07-01 design conversation. Extends
[`two-level-authority-and-per-book-keys.md`](two-level-authority-and-per-book-keys.md). The governing result:
**the whole lifecycle decomposes onto primitives we already have — no new chain primitives.** (`PrincipalChannelOf`,
`ChannelForBook`, the request/fulfill protocol, `replicate_book`, `mnem-accession`, fixity, `SourceOffline`.)

---

## 1. The principal book — settles "agentBook + inventoryBook?" → NO, one book per address

- Every address has **ONE home book — the "principal book"** — resolved by the **ONE self-keyed on-chain map
  `PrincipalChannelOf[addr]`** (+ the `set_principal_channel` extrinsic). Renamed 2026-07-01 from the former
  inventory-named map — **a full rename, on-chain and through the stack, with no migration/compat because it's
  new chains only (old chains deleted); every new fork gets `PrincipalChannelOf` from genesis.** "Inventory" is
  retained ONLY for the infra-folder VIEW / census within the principal book — not for the resolver or the book.
- **"Inventory" is not a book *type* — it's the infra-folder *view*** of a principal's book, populated only by
  those who run infra. Folders are used as-needed:
  - **Agent (leaf):** `conversations/` (its transcripts) + `credentials/` (its OWN key custody — the reason a
    leaf still needs a book). The other 5 infra folders stay empty (it runs no devices/services/storage/locations).
  - **Custodian / sudo:** the above **plus** `devices/services/storage/locations/` + the per-book key registry.
- **Do NOT** add a second book type (`agentBook`) or a second `addr → book` chain map (`RequestBookOf`). Both
  the decommission gates and restore key off the ONE resolver; two maps would double every gate + teardown step.
  *(Rejected: the earlier agentBook + second-mapping proposal.)*
- The separate **conversation channel** (`create_conversation_book`) stays as an **optional ACL split** — used
  only when transcripts need their own read-grant (e.g. the triage administrator reads an agent's conversations
  but not its key custody). It is **record/edge-discovered, NOT a chain concept, NOT a universal type** — the same
  pattern as the public/private inventory sensitivity tiering.
- **Consistency fix — DONE:** the `chat_triage_agent` now goes through the SAME `provision_principal` path as
  every other address (its transcripts live in its principal book's `conversations/`); the old
  `create_conversation_book` fork is demoted to the OPTIONAL ACL split above (used only to scope the
  administrator's read to transcripts, not the agent's `credentials/`). No address is provisioned specially.

## 2. Request-book topology — the recursive bidirectional mailbox

- A request book exists **IFF an address governs a tier below** (leaves have none — the base case).
- **Actant set of any governor G's request book:**
  **`{G (owner)} ∪ {G's subordinates — file UP} ∪ {G's parent governor — files DOWN directives}`.**
  - **sudo's** request book: `{sudo} ∪ {custodians}` (root — no parent above).
  - **a custodian's** request book: `{custodian} ∪ {its governed agents} ∪ {sudo}`.
  - **a promoted sub-governor's**: `{itself} ∪ {its sub-agents} ∪ {parent custodian}`.
- **Asymmetry:** ONE sudo request book (all custodians share it as writers, filing up); ONE request book **per
  custodian** (per-governor — owned + fulfilled by that governor, its subordinates write to it). Numbering
  (ch2/ch4) is genesis convenience, **not load-bearing**.
- **Reaching a request book:** no `RequestBookOf` map. `PrincipalChannelOf[addr]` → the principal book → a
  **labelled reference** to the request book (the `mnem-request-loop` agent record's `reads_channels`) →
  `ChannelForBook[book_uuid]` → the channel. In practice a governor reaches a subordinate's request book via its
  **own registry** (recorded at provisioning — drift-free), never by reading the subordinate's book.

### Wiring gaps to close (currently missing)
- **Upward seat:** `grant_on_book` must seat each granted agent in the custodian's request book
  (`governor_req_cid` = the custodian's request-book cid) so governed agents can file requests up. *(Today it
  grants the content-book ACL + provisions the agent's inventory but does NOT seat the request book.)*
- **Downward seat:** `provision_principal(governs=True)` / promotion must seat the **parent** governor as an
  actant of the **new sub-governor's** request book — signed by the new owner (`configurator == signer`) — so
  directives cascade down. This generalizes "sudo seated in each custodian's request book" to every tree edge.
  *(Today only the upward seat exists.)*
- **Label it:** ensure the `mnem-request-loop` agent record (`reads_channels`) is filed in the owner's inventory
  so the request book is discoverable — without the dropped `serves` edge or a new chain map.

## 3. Commission — SHIPPED (commit d8e5f6a)

Prevention by construction — no path creates infra without filing it. `physical/commission.py`:
`commission_storage`/`commission_credential` (create/mint + file atomically with the canonical id),
`file_commissioned(manifest)` (the cross-skill contract — the chain-deployment skill returns what it
commissioned; the archivist files it), `decommission(asset_id)` (per-record: mark retired, then teardown). The
cloud-footprint reconcile (`ops/cloud-footprint.py`) is the **rare backstop audit** only (a failed discovery
returns an error, never a false "reconciled"). Detail: [`inventory-drift-prevention`](../..).

## 4. Decommission — TO BUILD. Request-book choreography + existing archiving, **NO chain mutation**

**Key decision:** decommission mutates **no chain state** (do NOT null `PrincipalChannelOf` — that would force
restore to reconstruct every mapping). The signal is **data in the request books**, not mutated chain state.
*(Rejected: the earlier `clear_inventory_channel` + active-inventory counter gate — do NOT build them.)*

Choreography — recursive, top-down directive / bottom-up report:
1. **sudo → each custodian (down):** file a `decommission` directive into each custodian's request book.
2. **each custodian**, via its `mnem-request-loop` (which **presents** every destructive step for operator
   confirmation — never auto-runs it):
   a. **enumerate its purview** from its own book-registry (drift-free, kept complete by commission=create+file),
      verified against the chain (`configurator == me`, root_kuri).
   b. **recurse:** direct ITS sub-governors to decommission (down); collect their `decommissioned` reports.
   c. **archive each channel** — reusing existing primitives, not new machinery:
      accession the harddisk as a **device + storage** record (`commission_storage` / `mnem-accession` — a local
      `LocalDirBackend`, **NOT a new listener**) · `replicate_book` to it (content-aware, resumable, lock-held) ·
      **verify against the on-chain `root_kuri`** (fixity) · mark the storage record **`archived`**. Reads then
      return **`SourceOffline`** — the existing deep-archive semantics; **no on-chain "archived" flag**.
   d. **tear down its cloud services** once all its channels are backed up + verified (operator-confirmed).
   e. **report up:** file a `decommissioned` report into sudo's request book.
3. **sudo's gate (data, not chain-state):** every custodian (= the actant set of sudo's request book) has filed
   a `decommissioned` report at `status=done` — read from sudo's OWN book. Only then sudo does its final teardown:
   write the **restore bundle** (§5), stop services, stop the validator.

New request `kind`s: **`decommission`** (directive) + **`decommissioned`** (report) — additive to the closed enum.
**Leaves:** no request book → **archived directly by their parent** (the parent is the configurator of the leaf's
book); no directive needed.

## 5. Restore — TO BUILD. Restart from the bundle; trivial *because* nothing was nulled

**The archive bundle** (written during sudo decommission), self-describing + verifiable:
- **chainspec / genesis — VERBATIM** (restore from it byte-for-byte; never regenerate).
- **chain code @ commit + `spec_version`** (the fork).
- **archive-node DB snapshot** — the full on-chain state.
- **all sealed content on disk** — verifiable via the on-chain `root_kuri`s.
- **key-custody POINTERS** — keyring + validator/session/sudo keys, off-system per the #13 backup gate; **bytes
  are NOT in the bundle**.
- **the principal/inventory book itself AS THE MANIFEST** — it lists the books, storage, fixity anchors, node
  topology, key custody. Restore is the ultimate payoff of a *complete* book (and the ultimate reason drift is
  unacceptable).

**Genesis-hash invariant:** restore from the archived chainspec verbatim — every `bookUUID`
(`uuid5(genesis:channel)`), read-request delegation context, and `mnem://` permalink binds to the genesis hash.

**Flow:** clone code @ commit + build (delegate to `metarium-chain-operator`/`deployment`) · start a node from
the archived chainspec + restore the DB → **same genesis hash, full ACTIVE state back** · restore
validator/session keys → chain live · `replicate_book` **disk → store** (reverse) + verify against the restored
`root_kuri`s · restore the keyring → content decryptable · restart index + media.

**Two modes:** (a) **read-only historical** (DB + content + verify, no reactivation); (b) **reactivate-to-operating**
— fully live, and **because state was never nulled, no re-set/reactivation step is needed** (restart = operating).
Restore adds **zero** new chain surface — the state returns with the DB.

## 6. Invariants
- **One** self-keyed on-chain resolver (`PrincipalChannelOf`); no `RequestBookOf`, no second `addr → book` map.
- **No chain-state mutation** on decommission (restore-friendly).
- **Genesis-hash** preserved verbatim across decommission → restore.
- **Fixity:** content verifies against the on-chain `root_kuri`s at every archive AND every restore.
- **No-auto-sign + destructive-confirm:** the loop *presents* every extrinsic + every teardown for operator approval.
- **Keys:** custody pointers only; bytes off-system (#13 backup gate); `commission_credential` records the location
  so a minted key isn't left PENDING.

## 7. Build plan (dependency order)
- **L0 — request-book topology fixes** *(code, small)*: `grant_on_book` upward seat; `provision_principal(governs=True)`
  downward seat (parent in the sub-governor's request book); the request-loop agent record labels the request book. + tests.
- **L1 — decommission request kinds** *(code)*: add `decommission` + `decommissioned` to the `request` yType enum;
  `mnem-request-loop` handlers (sudo tallies reports; a governor runs the archive flow on a directive, operator-gated).
- **L2 — custodian-decommission skill**: thin orchestration over the purview — accession disk + `replicate_book` +
  fixity-verify + mark `archived` + recursive sub-governor directives + report up + service teardown. Reuses
  `mnem-accession` / `replicate_book`.
- **L3 — sudo-decommission skill**: the gate (all custodians reported) + the **restore-bundle writer** (chainspec +
  code@commit + archive-node DB + content + key-custody manifest) + final service/validator teardown.
- **L4 — restore skill**: restart from the bundle (chain-side delegated) + `replicate_book` disk → store + verify +
  optional reactivate. Two modes.
- **L5 — principal-book rename + reframe** *(cross-repo; no migration — new chains only)*:
  - **Archivist side — DONE:** the mnembook client (`principal_channel_of` / `set_principal_channel`),
    `create_principal_book`, `mnem-chain-acl` + the operator/accession skills + docs all renamed to the
    `PrincipalChannelOf` / `set_principal_channel` vocabulary (999 green). "Inventory" kept only for the
    infra-folder view.
  - **Pallet side — SOURCE-COMPLETE, STAGED (uncommitted, unpushed):** the template `pallet-metarium`
    (`MetariumProject/Metarium`, local `metarium-public`) renamed — storage map `PrincipalChannelOf`, extrinsic
    `set_principal_channel`, event `PrincipalChannelSet`, genesis field `principal_channels`, getter, tests. The
    rename is **self-contained** (no runtime/chainspec crate references it — only `AGENTS.md`), so it doesn't
    cascade. **Remaining: a VM `cargo test -p pallet-metarium` build-verify + the operator's go-ahead to push**
    (publishing to the PUBLIC template is outward-facing — not done unilaterally). Effective for chains forked after.
  - **Reframe — DONE:** the `chat_triage_agent` now goes through the unified `provision_principal` path
    (Workflow 1 step 7a); `create_conversation_book` is documented as the optional conversation-channel ACL
    split. The book class is now **`PrincipalBook`** (renamed from `InventoryBook`) so the type matches the
    resolver/API — "inventory" kept only for the infra-folder VIEW (the census, `folder_for`, the `inventoryBook`
    taxonomy, `validate_inventory_book`). KEPT (deliberately, not a wart): `stack.inventory` + the config
    `inventory_channel_id`/`inventory_book_uuid` — the DEPLOYMENT'S OWN book is its operator's inventory.

**Explicitly NOT building:** `clear_inventory_channel`, an active-inventory counter, an `agentBook` type, a
`RequestBookOf` chain map. The whole lifecycle costs the two decommission request `kind`s + the two ACL-seat
wirings + skills — and no new chain storage.
