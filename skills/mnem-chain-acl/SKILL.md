---
name: mnem-chain-acl
expose: custodian
description: How mnem uses the Metarium chain as its control plane — channels as the unit of control, on-chain actant(write)/listener(read) ACL, the scribe set + sudo whitelist-on-request provisioning, actants writing kuris (arikuris), and the root-kuri → channel custodian-metadata update. Also owns the list-yObj-per-lookup-path layer that bridges the LBFS folder tree to the chain. Use whenever working on book/channel access control, granting or revoking read/write, the scribe gate, key provisioning, writing or marking kuris on-chain, custodian metadata / root-kuri commits, the lookup-path cascade, or reasoning about "who can do what" in mnem. For yType/yObj *design* (schemas, the meta-schema, .yobj generation) use yettagam-software-design; for running/deploying/sudo-operating the chain infra use metarium-chain-operator and metarium-chain-deployment.
---

# mnem chain ACL — the chain as the control center

> **The abstract map — read it first.** How the book kinds relate (custodian / operator / app books),
> who holds which content key, and how keys change hands (the encryption flow + the join / create_app /
> request-process handover flows) live in **`references/book-architecture-and-flows.md`** — one
> channel-number-free picture of the whole system. Everything below is the chain-level mechanics under it.

In mnem, the **chain is the control plane**, not just a ledger. It is the source of truth for
**who may do what** (access control), **what exists** (content provenance), and **what the current
state is** (the root of every book). The cloud backend and object storage are a *cache and an
executor*: they hold bytes and fast projections, and they submit extrinsics, but they never own a
security or state decision — they reconcile to the chain.

This skill is the **application-level bridge**. It assumes the chain is already running and teaches
how mnem *uses* it. Its two siblings:

- **`yettagam-software-design`** — the *design* of yTypes/yObjs (schemas, the meta-schema, how a
  `.yobj` is generated and validated). Every LBFS folder is a `/ytypes/list/` yObj; **that skill
  designs the list yType**. *This* skill owns the **list yObj per lookup path as it lives on the
  chain** — how its kuri is computed, cascaded, marked, and promoted to a book's root state.
- **`metarium-chain-operator`** / **`metarium-chain-deployment`** — running the chain: nodes,
  genesis, sudo infra, the node/key inventory. When you need to *operate* the chain (spin up a
  node, hold the sudo key, query state as root), use those. *This* skill is what the **app** does
  against a running chain.

---

## Workflow map & progress (render in chat)

Render this map inline in chat when the skill first triggers in a session, when routing is ambiguous,
or when the user asks what's happening; mark the active flow with `▶`.

```
PROVISIONING — the scribe gate
┌────────────────┐   ┌─────────────────────┐   ┌───────────────────────┐
│ key created    │──▶│ request_scribe      │──▶│ sudo whitelists       │
│ (principal)    │   │ (queued on backend) │   │ off-cloud (chain-op.) │
└────────────────┘   └─────────────────────┘   └───────────┬───────────┘
                                                           ▼
                     ┌─────────────────────┐   ┌───────────────────────┐
                     │ grant / revoke      │◀──│ confirm_scribe        │
                     │ actant(w)·listener(r)│  │ (chain-verified read) │
                     └──────────┬──────────┘   └───────────────────────┘
WRITE PATH — content → root    ▼
┌────────────────┐   ┌─────────────────────┐   ┌───────────────────────┐
│ actant writes  │──▶│ lookup-path cascade │──▶│ root flips → commit → │
│ arikuri_added  │   │ list yObjs leaf→root│   │ custodian metadata    │
└────────────────┘   └─────────────────────┘   └───────────────────────┘
 sudo / chain infra ──▶ metarium-chain-operator · yType/yObj design ──▶ yettagam-software-design
```

For any multi-step run, render the suite-standard progress panel (✅ ▶️ ⬜ ❌, `[n/m]` counter,
re-render the whole block at each milestone, stable step numbers — see `skills/README.md`). Example:

```
Onboard principal "alex" · acme-vault                     [3/6]
  ✅ 1  key created — request_scribe queued
  ✅ 2  sudo whitelisted on-chain (finalized)
  ▶️ 3  confirm_scribe — reading ScribeSetMap…
  ⬜ 4  write grant — actant on the book's channel (approved extrinsic)
  ⬜ 5  read grant — listener set updated
  ⬜ 6  ChannelAcl projection reconciled to the chain
```

---

## The control-center model (the one big idea)

| The CHAIN owns (source of truth) | The APP / object store owns (cache + executor) |
|---|---|
| **Identity participation** — the global **scribe set**: which substrate addresses may participate at all | The principal↔key registry (`PrincipalKey`) — a projection of intent + cached scribe status |
| **Per-channel authority** — custodian / configurator / **actant (write)** / **listener (read)** sets | `ChannelAcl` rows — a projection of the on-chain sets, read on the hot path |
| **Content provenance** — every content hash marked as an **arikuri** (`blake3://…`) on its channel | The bytes themselves, content-addressed in GCS (`objects/blake3/…`) |
| **State root** — each channel's **custodian metadata** = the book's current root kuri, with the commit that produced it | `PropertyBook.root_kuri` + the commit yObjs in GCS — a working copy of that root |

**Invariant:** the chain is authoritative; the app projects from it and reconciles to it. Never let
a database flag decide a security or state question that the chain owns — read the chain to confirm.

---

## Vocabulary

- **Channel** — the on-chain unit of control. **A book = a mnembook = one channel.** It carries the
  actant/listener sets (ACL), the arikuris (content marks), and the custodian metadata (root state).
- **kuri** — a `blake3://<hash>` content identifier. **arikuri** — a kuri *marked on a channel*
  on-chain (a durable, ordered provenance record), via `arikuri_added`.
- **Scribe set** — the global allow-list of addresses that may participate. Sudo-governed
  (`force_*_node_to_scribe_set`, Root origin). A key must be in the scribe set before it can be an
  actant. This is the **whitelist**.
- **Custodian set** — sudo-governed set of addresses allowed to create/own channels.
- **Channel roles:** **custodian** (owns the channel; custody transfer; writes custodian metadata) ·
  **configurator** (manages the actant + listener sets; deletes kuris) · **actant** (writes kuris —
  the write ACL) · **listener** (reads — the read ACL).
- **Custodian metadata** — the channel's current root kuri (the root list-yObj of the book's
  navigation tree), updated with the commit that produced each change. The chain's record of "the
  book is, right now, *this* tree."
- **List yObj / lookup path** — every folder/lookup path is a `/ytypes/list/` yObj (its contents).
  Content-addressed: the yObj's blake3 *is* its kuri.

**App roles → chain seats (the policy plane above this ACL layer).** An operator's per-app role set
(`/ytypes/app_role/` in the custodian's book — see mnem-archivist-operator §"App roles") RESOLVES to seats
here, per the app's purpose-classified books (`book_registration.purpose: code|data`):
`*-viewer` → **listener** on that class's channels (+ the content key sealed to their enc_key — a seat
alone reads nothing sealed); `data-editor` → **actant** on data channels; `committer` → **actant** on code
channels (on a v6 single-committer channel, direct push additionally requires being the
**authorized_committer** — the roles record grants intent, the channel's committer gate enforces it);
`code-editor`/`reviewer`/`deployer` are WORKFLOW roles — no origin seats, they act through the request
book. The chain stays authoritative: the roles record never overrides a seat check, it only says which
seats SHOULD exist (`ops/assign-app-role.py` prints the reconciliation).

---

## The actors and their keys

Three tiers of authority, deliberately separated so the most powerful key is the least exposed:

1. **Sudo (Root) — off-cloud, always.** Holds the chain's sudo key. The only authority that can run
   `force_add/remove_node_to_scribe_set` and `force_add/remove_node_to_custodian_set`. Lives on a
   local/admin machine (ideally offline-signing); **never on the cloud backend**. Operated via the
   `metarium-chain-operator` skill. This is the root of trust.
2. **Site keys — held by the cloud backend (`KuriChainConfig`), *site-mediated*.** The backend
   submits extrinsics on users' behalf so users never need funded keys:
   - **datacustodian** — a custodian-set member. Creates a channel per book (`channel_added`),
     transfers custody, and writes custodian metadata.
   - **configurator** — each channel's configurator. Adds/removes addresses in the actant/listener
     sets; deletes kuris.
   - **actant** — the hot write key. Marks document/path kuris as arikuris.
   None of these is sudo. They must *themselves* be in the scribe/custodian sets (a one-time sudo
   bootstrap) before they can act — assert this, don't assume it.
3. **Principal keys — per user/agent.** A **principal** (stable identity) holds **one or more**
   substrate addresses (`PrincipalKey`, each independently revocable). A principal's address is what
   goes into a channel's actant/listener set — so the **chain ACL is per-principal-key**, even
   though the *site* keys do the signing.

---

## A book = a channel (the unit of control)

When a book is created, a channel is created for it and attached:

1. The **datacustodian** signs `channel_added(configurator=<site configurator>)` → the chain emits
   `ChannelCreated(channel_id)`.
2. The `channel_id` is stored on the book (`PropertyBook.channel_id`).
3. The **configurator** seeds the channel's **actant set** with the site actant (so the writer can
   mark kuris). **This is NOT automatic — `channel_added` does not actant anyone, not even the
   configurator.** Skipping it makes the first write fail with **`CallForbidden`**: the commit-thread lock (pallet call `channel_custodian_metadata_commit_thread_lock_requested`; our client method is named `request_commit_lock`),
   the custodian-metadata update, and `arikuri_added` all check `channel.actants.contains(signer)`. So if
   the configurator is also the writer, it must `node_added_to_channel_actant_set` itself (a scribe can add
   itself). Symptom: `create_channel` succeeds but the first commit/lock → `CallForbidden`.

From then on: the channel's **actant set is the write ACL**, its **listener set is the read ACL**,
and its **custodian metadata is the book's root**. Channel creation is lazy + idempotent (created on
first need) and skips cleanly when the chain writer isn't configured.

Code: `propertybook_channel_service.create_channel_for_book` / `ensure_channel`;
client `MetariumScribe.create_channel`.

### Who creates books — the custodian-creates rule

**Every book under a custodian is created AND configured by that custodian; every other principal is only an
actant (write) or listener (read) on it.** The pallet enforces the gate: `channel_added` requires the signer
to be in **both** the scribe set and the custodian set — a member (scribe-only) cannot create any channel.
Custodian-SET membership is infrastructure authority, granted only by deliberate promotion (sudo
`force_add_node_to_custodian_set`), never as part of a plain join.

This includes a member's **principal (inventory) book**: the custodian creates it (`channel_added` — the
custodian is its custodian + configurator), seats the member as **actant + listener**, and seals its per-book
key to them. Two acts stay the member's, because the pallet **self-keys** them off the signer:

- **`set_principal_channel(cid)`** — the `PrincipalChannelOf` pointer only the member's key can set (guard:
  the channel exists). The custodian creates the book but cannot point the member's address at it — the member
  signs this as their first act (they're pre-funded, so they can).
- **Seeding the principal yObj** — the book arrives empty; the member (an actant) authors their own identity
  record.

Members also get an **actant seat in the custodian's request book** — their only mailbox UP (`grant_balance`
when they run out of MAI; `create_book` when they need a new book): since new books are custodian-created, a
member ASKS and the custodian's request loop fulfils (presented for approval, per directive 7).
`new_project` and `create_book` take an optional `params.namespace` (the parent namespace path, e.g. `/team`; the toolbox and the autoapprover place the book or project under it from NS2a — it must already exist, active in the ledger and marked on chain, or the ask is routed back with nothing made; the console carries it from NS3, and NS1b makes it required), and a new namespace is its own non-delegable kind, `create_namespace` (target = the new path, params exactly `display`, `sealed`, `admin`). A FILED `create_book` names a project, or a namespace and NO project (NS1c, `physical/requests.py` `_validate_create_book_params`; with no namespace the project stays required). Such a projectless book (`/entities`' volume, a team's shared volume; file it with `--namespace /entities` and no `project_id`) is approved by the custodian by hand (the local arann inbox carries it out with the toolbox's own `create_book`, `services/arann/arann/toolbox.py` `Requests._approve_by_hand`), and it is never covered by a standing rule, even for a member of a project living in that namespace (`physical/policy.py` `is_projectless_namespace_book`, Q-A3; D7: every book has exactly one namespace, a project is optional).

(`provision_principal` / `create_principal_book` — the self-signed path where an address creates its own book —
is for principals whose keys you hold: your own local agents, or an operator standing up their own subnet. A
remote member's key never leaves them, so the custodian-creates flow is the ONLY workable join shape — and the
correct governance shape regardless.)

The same split governs **infrastructure**: only custodians run infra (chain node, media gateway, index) —
members are **not expected to run any**; their whole client footprint is their keys + the custodian's hosted
endpoints. Packet 2 states this explicitly so a joiner never stands up their own media/index for nothing.

---

## The inventory channel + identity resolution (`find_principal`)

One channel per operator is the **inventory book** — the same channel/ACL machinery as any book, but it
holds the operator's identity + infrastructure graph (principals/addresses/devices/services/locations/
storage/credentials). It needs **no special service**: the index+media that serve it ARE the inventory
surface. Resolution is a single on-chain map — **SHIPPED** (see `docs/identity-and-inventory.md`):

```
PrincipalChannelOf[address] → channel       # one O(1) read, self-keyed; None = not bootstrapped yet
set_principal_channel(channel_id)           # self-keyed extrinsic; guard: Channels::contains_key
find_principal(address, *, principal_channel_of, read_principal, verify):
    cid = principal_channel_of(address)                # MnembookClient.principal_channel_of (chain read)
    if cid is None: return None                        # → onboarding (not bootstrapped)
    p = read_principal(cid)                             # PrincipalBook.read_principal(cid) — the principals/ subtree
    return p if (verify_principal(p) and address in verified_addresses(p)) else None
```

- **The reader is INJECTED, not hardcoded.** `find_principal` takes `principal_channel_of` (the on-chain
  map read — `MnembookClient.principal_channel_of`) + `read_principal` (the inventory-book read —
  `PrincipalBook.read_principal(channel_id)`, which returns the operator's `/ytypes/principal/` yObj from
  *its own* channel only, else None). `make_resolve_principal(...)` composes these into the index's
  `resolve_principal(address) -> [co-controlled addresses]` hook.
- The **principal yObj is the source of truth** for "who controls this address" — a co-signed claim whose
  `proof[]` carries each controlling address's signature over the `principal_id` (addresses referenced via
  `identity:controls`, **never embedded**), self-verifying and **never duplicated per channel**. A content
  channel's actant/listener set holds only the *address*; *who* it is is resolved here.
- **The index resolves a principal, not a bare address.** `AuthorizingResolver` (injected
  `resolve_principal`) admits any co-controlled address that is a listener (a multi-key user). The old
  `principal-registry` is now a **projection** (`project_from_principals(...)`) derived from the inventory
  book's co-signed principal yObjs — not a second source of truth.
- **No purpose tag, no directory, no channel-1 convention** — the map is both the designation and the
  resolver, and is baked into the metarium template from genesis, so federation never needs a runtime
  upgrade. Inventory is **per-operator** (N=1 is just one operator); each address resolves only to its own
  operator's principal. Sensitivity tiering = a second, location-private channel (see `mnem-accession`).
- ACL / membership / root stay **chain-owned, read live**; the inventory references a channel only by a
  `serves` edge on a `services/` yObj — it never caches the chain's ACL.

---

## The scribe gate + sudo whitelist-on-request (the provisioning loop)

**Why a gate:** only a **scribe-set** address may be added to a channel's actant set. Adding to the
scribe set is `force_add_node_to_scribe_set` — **Root origin → sudo only → off cloud**. So the
backend cannot whitelist anyone itself. It runs a *request queue*; the offline sudo operator drains
it; the backend confirms by **reading the chain**.

```
key created (e.g. custodial wallet at signup)
   └─ backend: request_scribe(key, reason)  → PrincipalKey.scribe_status = "requested"   (the QUEUE)
local sudo operator (metarium-chain-operator skill):
   └─ reads the queue (GET /mnembooks/scribe-queue)
   └─ force_add_node_to_scribe_set(address)   ← offline-signed sudo extrinsic, awaits finality
backend confirm:
   └─ confirm_scribe(key, verify_scribe=is_scribe)  ← READS Metarium.ScribeSetMap
       └─ flips scribe_status → "scribe" ONLY if the chain holds the address; else "not_on_chain"
```

**Rules that make this trustworthy:**
- **Confirm is chain-verified, never operator-asserted.** The flip to `scribe` happens only when
  `MetariumScribe.is_scribe(address)` (a read of `Metarium.ScribeSetMap`) returns true. A DB flag is
  never trusted for this decision.
- **Read is *not* scribe-gated; write is.** A listener (read) grant accepts any active key; an
  actant (write) grant requires a `scribe`-confirmed key. This is the deliberate read/write split —
  preserve it.
- **Revocation is symmetric and sudo-owned.** Site-wide removal is `force_remove_node_from_scribe_set`
  (sudo). A reconciler must re-read `ScribeSetMap` and, for any address that fell out, demote
  `scribe_status` and sweep it from every channel set it sits in.

Code: `principal_key_service` (`request_scribe`, `confirm_scribe`, `write_eligible_addresses`,
`list_scribe_queue`); client `is_scribe`, `add_scribe`/`remove_scribe`. Full design + the security
rules (chain-vs-DB trust, machine-credential auth for the queue API, bootstrap, reconciler):
`docs/scribe-gate-provisioning-plan.md`.

---

## Granting and revoking read/write (the ACL ops)

> **CANONICAL — actant vs listener (never conflate):** an **actant can READ *and* WRITE**; a **listener
> can ONLY read**. A book's owner/writer/creator is an **actant**. So actant is the higher-privilege
> superset, and **every READ gate must admit `actant ∪ listener`** — gating a read on the listener set
> ALONE locks a book's own owner out of it. WRITE admission = the actant set (scribe-gated); READ
> admission = actant OR listener. (The first joiner 403'd reading his own book because the index read gate
> checked listener-only — fixed in `index/authz.py::_can_read`.)

All ACL mutations are **configurator-signed** (site-mediated); the addresses placed are the
principal's keys:

| Operation | Extrinsic (via configurator) | Precondition |
|---|---|---|
| Grant **write** | `node_added_to_channel_actant_set(channel_id, address)` | address is **scribe**-confirmed |
| Grant **read** | `node_added_to_channel_listener_set(channel_id, address)` | active key (not scribe-gated) |
| Revoke write | `node_removed_from_channel_actant_set(channel_id, address)` | — |
| Revoke read | `node_removed_from_channel_listener_set(channel_id, address)` | — |
| Site-wide revoke | `force_remove_node_from_scribe_set(address)` | **sudo** (off-cloud) + reconcile |

A write grant for a principal with no scribe-confirmed key is recorded `pending_scribe` and surfaces
the addresses the operator must whitelist — it does **not** silently fail open.

Access checks read the **projection** (`ChannelAcl`) on the hot path, never the chain per request.
**BUILT** (content-plane simplification, `docs/content-plane-simplification.md` §5/§10 item 1): the
projection is the chain watcher's **second duty** — `ops/watch-channels.py --index-db <path>`
subscribes to the actant/listener **storage keys** at **finality** (state, not event-decode; a
direct call, `batch`/proxy, sudo, or a runtime-upgrade call path all end in the same storage write,
so nothing depends on recognizing a call shape) and applies a **fail-stop cursor**: anything it
cannot decode **halts the cursor and alarms — it never skips a block and advances past it**. Pass
`--store-ref` alongside `--index-db` to also wire the #184 path→kuri refresh on every root change
(the production wiring that was previously never turned on).

The index consumes this **fail-closed**, gated by `INDEX_ACL_FROM_TABLE=1`: `authorize` reads only
the local table, never the chain, and refuses past either lag bound — `finalized_head − cursor`
(watcher behind) or `chain_head − finalized_head` (finality itself stalling) — **no fallback chain
read** on either bound (a per-request fallback would reintroduce the original hot-path bottleneck
under exactly the conditions that trip the bound). Gauges are served at `GET /acl/status`. Because
apply happens **at finality**, a reorg cannot resurrect a revoked grant — "behind, never wrong" is
structural, not a promise. Operator surface: `ops/index-acl.py status --index-db <path>` (read the
gauges) and `ops/index-acl.py resync --index-db <path> --rpc <endpoint>` (force a deterministic
re-derivation from finalized head — `force_resync`; the table is **authoritative-empty** for the
duration, so brokered `authorize` fails closed until the resync completes, never serves a partial
table).

This machinery is **tier-2 only** (§4 of the same doc): credential-less private readers/writers
that must transit `/authorize-request` / `/authorize-write`. Tier-1 creds-holders (app runtimes,
the custodian — long-lived prefix-scoped bucket credentials + direct chain CAS) never call
`authorize` and are untouched by watcher lag, resync, or the `INDEX_ACL_FROM_TABLE` gate. Tier-3
public reads go straight to the CDN and never touch the index at all.

**Grant/revoke latency, concretely:** a `node_added_to_channel_actant_set` /
`node_removed_from_channel_actant_set` (or the listener equivalents) bites the *chain's* own
enforcement immediately at finality, as always. It bites the **broker's** view — what
`/authorize-request`/`/authorize-write` will grant to a tier-2 caller — within **one finalized
block plus one apply**: the watcher's next finalized storage-change fires, the cursor advances by
exactly that block, and the transactional apply lands before the next `authorize` call is served.
A revoke is therefore live at the broker on essentially the same horizon it's live on-chain — not
instantly, but bounded and never stale-forever (unlike a periodic-resync design would be). Tier-1
is unaffected either way, since it never reads this projection.

**The KEY half of a read/write grant — verified delivery (`content.keydelivery`).** The ACL seat alone
reads nothing: the grantee also needs the book's per-book content key. The steady-state handoff is
`keygrants.add_grant` sealed to the grantee's **`enc_key` from their VERIFIED principal** — deliver ONLY
when the principal verifies (every controlled address co-signed), the grantee is one of its verified
addresses, and an enc_key is on file (`keydelivery.deliver_key`; any gate failure raises → the human-run
`ops/seal-content-key.py` instead). The sealed grants yObj lives IN the book (cleartext + per-recipient
sealed — safe to serve openly); the grantee, a listener, reads it and `unwrap_content_key` with their
enc-private. The bootstrap exception is onboarding (Packet 2): a joiner with no verified principal yet
gets their FIRST key sealed to the enc_key from their self-signed `join_request`.

Code: `book_acl_service.grant` / `revoke` / `can_access_book` / `revoke_key_everywhere`; client
`add_actant`/`remove_actant`/`add_listener`/`remove_listener`; keys `content.keydelivery` /
`content.keygrants`.

---

## The cloud session's runtime key + the index as the wake hub

The mnem-cloud custodian **cloud session** (the per-tenant intelligence loop) participates in the ACL
like any other actor — via a **runtime key**, not the custodian's sudo seed. This is the canonical
shape for any automated tenant service. Full spec: mnem-cloud `docs/design/custodian-cloud-session.md`.

**Two keys, never merged:**
- **Custodian key** = the human's sudo key. Used ONLY by the human, at sign time, to admit / fulfil a
  human-gated request (client-side). **Never** mounted in the cloud / the session.
- **Session runtime key** = low-privilege. A **listener** (read) on the channels the session
  surfaces; promoted to an **actant** (read+write) on a **single channel** only when the custodian
  enables **auto-approval** for that channel. Granting the runtime key `actant` on channel X is
  exactly what "the session may auto-fulfil X" means — always per-channel, never global. Register via
  the scribe gate → sudo whitelist → grant **listener** (→ grant **actant** on auto-approve).

**Every index query is substrate-key-signed.** There is no unauthenticated "public projection": the
index checks each query's signature against its cached ACL and returns nothing to a non-member (403,
no leak). The content plane (index/media) is **publicly reachable but chain-gated** — a remote
operator reads the same way (reqauth cross-node read), so **never gate it at Google IAM**; the chain
is the trust anchor.

**The index is the wake HUB, fed by the watcher.** `ops/watch-channels.py` is a thin detector that
POSTs channel root-changes to the index. The index then (a) keeps its projection — **mirroring the
FULL on-chain channel data structure** (custodian/configurator/actant/listener + custodian metadata /
root, not just the ACL sets), applied as fail-closed finalized snapshots; (b) fires **CI-style
actions by channel type** (request book → wake the `custodian-session`; codebook → run the deployer,
related services from the principal book); (c) records **"last heard from chain" / "never heard from
watcher"** so a dead watcher is diagnosable. All system services
(index·media·session·autoapprover·intake·custodian-gateway·chain-watcher) are **codebook-managed**
from a mnem-cloud **common upstream**, forked per tenant, updated **opt-in** via the codebook-CI route.

## How actants write kuri (the content marks)

Every piece of content gets a durable, ordered on-chain mark:

- The **actant** signs `arikuri_added(kuri, channel_id)`, where `kuri = blake3://<content-hash>`.
- **POLICY GATE (metarium v6):** the channel's on-chain `ChannelCommitPolicy.granularity` decides
  which write entrypoints exist. Standalone `arikuri_added` is admitted ONLY on `AdHoc` (legacy)
  channels; on `Minimal` (commit+root-only), `Content`, and `Detailed` it is rejected
  `AdHocArikuriRejected` — on a disciplined channel every attestation rides a commit (`Content`/
  `Detailed` via the batch call, `Minimal` not at all: leaves are reachable from the anchored
  root). Set via `channel_commit_policy_set` (call 35) or the call-33 shim, custodian/
  configurator-gated. On v5 chains the old bool applies (`true` = AdHoc, `false` = Minimal).
- **COMMITTER GATE (v6):** a channel with `authorized_committer` set is single-committer — only
  that address may advance the root (calls 23/34) or take the commit-thread lock; every other
  actant still writes OBJECTS where granularity admits it but pushes root advances via a kilai
  fork + `pull_request`. STRICT: even the custodian bounces until it reassigns via call 35.
  This refines the ACL model: **actant = read+write-objects; committer = advance-ref**.
- **Triggers:** (a) a document is added to a book; (b) the lookup-path cascade creates a folder/node
  yObj (when `write_every_path` is on). Both target **that book's channel**.
- **Write discipline:** writes go through a durable queue (`KuriArikuriWrite`) drained by a
  **single-threaded, idempotent, retry-with-backoff** worker — so a kuri is marked exactly once and
  the writer resumes after any restart. Deletes use `arikuri_deleted` (configurator-signed).

Code: `kuri_writer_service` (the queue + drain + site keys); client `submit_arikuri` /
`submit_arikuri_deleted`. The channel a book's arikuris land on is resolved by `_channel_for_book`.

---

## Lookup paths = list yObjs, and the cascade to the root (the bridge to the chain)

This is the seam between the **file structure** and the **chain state**. Each **lookup path** is a
`/ytypes/list/` yObj — the folder's listing. (The list yType and how a `.yobj` is generated/validated
belong to **`yettagam-software-design`**; here we handle these list yObjs *as on-chain state*.)

- **Content-addressed:** a list yObj's blake3 digest **is its kuri**. Change the folder's contents →
  the list yObj changes → its kuri changes.
- **Cascade (leaf → root):** on any tree change, recompute the changed folder's list yObj, then walk
  up recomputing each ancestor's list yObj. A Merkle short-circuit stops where a kuri is unchanged.
  Each recomputed node can be marked as an arikuri (forward-only, when `write_every_path` is on).
- **The root is special:** the **root list yObj's kuri** is the book's `root_kuri` — the single
  mutable reference that says "this is the whole tree, now." When it flips, the change is committed
  (a commit yObj capturing the changed paths + size delta) and then written to the chain as
  custodian metadata (below).

Code: `lbfs_cascade.cascade_folder` (the leaf→root recompute), `_write_commit` (the commit yObj),
`_flip_root` (the root reference).

---

## Custodian metadata update (the state root, on chain)

The root-kuri flip is promoted to the channel's **custodian metadata** so the chain — not just the
app — knows the book's current state, *with the commit that produced it attached*:

The commit's shape depends on the channel's `ChannelCommitPolicy.granularity` (metarium v6; the
v5 bool maps `true→AdHoc`, `false→Minimal`):

**Ad-hoc channel (`AdHoc` — the legacy per-blob model, and what every pre-v6 channel migrated to):**
1. (optional) the commit yObj's kuri is first marked as an **arikuri** to obtain its on-chain tx hash
   + block — so the metadata move can cite the commit's provenance.
2. The **datacustodian** takes the per-channel **commit-thread lock**
   (`channel_custodian_metadata_commit_thread_lock_requested`), then signs:
   `channel_custodian_metadata_updated(channel_id, from_kuri, to_kuri, commit_kuri,
   commit_transaction_hash, commit_block_number, commit_size, release_lock=true)`.
   (Since v5 the call also writes `to_kuri`+`commit_kuri` as arikuris itself, idempotently —
   pre-filing them is a harmless no-op, no longer a requirement.) A writer may instead batch the
   leaves INTO the commit with `channel_custodian_metadata_updated_with_arikuris` (call 34,
   ≤ `MaxArikurisPerCommit`, lock-free — the CAS serializes; a concurrent locked writer just
   loses the CAS and retries). **The stack auto-selects**: `Stack._chain_commit_root` probes the
   chain (`client.supports_batch_commit()`) and routes every commit through the batch call on a
   v5 chain — leaves ride inside the commit extrinsic, no lock, ~1 chain-write per commit — and
   falls back to the locked pre-file path on a pre-v5 chain. Operators don't choose per-write;
   the channel policy + the chain's metadata decide.

**Commit+root-only channel (`Minimal` — the thin trust model, the default for NEW books):**
- The whole commit is **ONE extrinsic**: `channel_custodian_metadata_updated` with NO lock — the
  `from_kuri` CAS is the sole write serializer. The pallet writes root+commit as arikuris itself,
  atomically with the CAS (a stale base lands NOTHING). Leaves are never individually on-chain;
  "attested" means "reachable from the attested root". This is also a security tightening: there
  is no bare-arikuri entrypoint left, so the stale-base-clobber and delegated-bare-push surfaces
  are structurally closed — the first channel policy the PALLET enforces at dispatch
  (`channel_config.protected_main` remains advisory).

**Batching tiers (`Content` / `Detailed` — the verifiable middle):** every commit is the ONE
lock-free batch extrinsic (call 34) carrying the changed leaves (`Content`) or leaves + folder
list-yObjs (`Detailed`) — standalone `arikuri_added` stays closed, so the v5 security argument
extends to per-blob channels. The tiers differ only in the custodian-signed completeness promise
a verifier checks (the pallet can't tell a leaf from a folder yObj). Granularity is also a
PRIVACY ladder: every batched kuri is a permanent public per-item commitment; `Minimal` keeps
the public surface to root+commit. The book-side residue (checkpoint cadence, `path_overrides`
for client-side batch assembly, PR config) lives in the book at `/policy/commit`
(`content/commit_policy.py`; `stack.set_commit_policy` orchestrates residue → flush anchor →
call-35 flip). Full model: `docs/channel-commit-policy.md`.

**Oversized batches SPLIT, never lock** (rollout step 5, `Stack._split_commit_root`): a
> `MaxArikurisPerCommit` batch on any call-34 chain lands as k chained lock-free call-34
commits — the intermediates hold the BASE root with honest slice-manifest commit yObjs, only the
LAST call advances base→final with the caller's commit. The commit-thread lock is pre-v5-only
now. (An oversized FIRST anchor still raises — no base for the intermediates to hold; seed
smaller or checkpoint early.)

**Verification is policy-aware or false-all-clear** (`content/verify_book.py`, ONE entrypoint):
the invariants vary per channel shape — `Content`/`Detailed` ⇒ every manifest kuri has an
on-chain arikuri; `Minimal` ⇒ root+commit only (leaves off-chain is CORRECT); checkpoint window ⇒
a pending tail is healthy, bounded by `max_anchor_lag`, committer signatures verifiable. The
integrity watcher (`policy-*` alarms on `GET /integrity/status`), accession fixity
(`verify_fixity(chain=…)`), and `Stack.verify_book(book_uuid, cid, key=…)` all call THIS, so
"verified" means the same thing everywhere.

The chain now records: **the new root, the previous root, and the commit (with tx/block/size)** —
a verifiable history of how the book's state evolved. This is what makes the chain the authoritative
"current state of the book," not merely a content log.

**The committer writes a git-style SUMMARY of every custodian-metadata update, inside the commit
yObj** (commit yType 2.2.0, YIP-0019). Pass `summary=…` at the commit surface (`stack.commit` /
`anchor_book` / `anchor_actions*` → `build_commit(summary=…)`): a bare string becomes
`{"title": …}`; the full object is `{"title", "body"?, "refs"?}` — `title` is git's subject line
(also becomes the yObj `description` for listings), `body` the motivation/what+why, and `refs`
names what the commit acts on. **`refs` citing request-book uuids (`request:<uuid>`) closes the
governance audit trail object-to-object**: request → commit → root, verifiable with no database —
a fulfilment commit SHOULD always cite its ask. The chain records WHAT changed; the summary
records WHY. Treat an unexplained interactive commit like an unexplained git commit: allowed,
but poor practice (machine-generated commits — drains, session windows — may omit it).
`refs` also admits **`commit:<kuri>`** — a commit in ANOTHER book this one happens-after
(commit yType 2.3.0, YIP-0020): cross-book causal ordering from the objects alone, since a
cross-channel atomic anchor deliberately doesn't exist.

**Every anchor path also STAMPS the commit with the policy it was built under** (commit yType
2.3.0, YIP-0020) — `policy: {granularity, checkpoint_n, write_model}`, derived automatically
(`content.commit_policy.policy_stamp`) from the chain `ChannelCommitPolicy` (+ the in-book
`/policy/commit` cadence on `stack.commit`, which holds the book key). No caller action; it is
signed with the rest of the commit, so history carries its own rules — a verifier (or an offline
kilai clone) reads which policy governed commit #N off the commit itself, no policy-thread
replay. Full model: `docs/channel-commit-policy.md` §per-commit-policy-stamp.

Code: `propertybook_channel_service.update_custodian_metadata_for_book`; client
`update_custodian_metadata` / `update_custodian_metadata_with_arikuris` /
`set_adhoc_arikuri_policy`; enqueued by the cascade on each root flip
(`/tasks/propertybook-channel-custodian-metadata`). Full policy model + rollout:
`docs/adhoc-arikuri-channel-policy.md`.

---

## Operational flows (step-by-step)

1. **Onboard a principal.** Key created (custodial wallet at signup, or an added key) → backend
   `request_scribe` (queued with a reason) → user works in **read/draft** immediately → sudo
   operator whitelists on-chain → backend `confirm_scribe` (chain-verified) → the key is now
   write-eligible.
2. **Create a book.** datacustodian `channel_added` → store `channel_id` → configurator seeds the
   site actant into the actant set.
3. **Grant a user.** configurator `add_actant` (write; needs scribe) or `add_listener` (read) → record
   `ChannelAcl`.
4. **A document is added.** On an ad-hoc channel: queue `arikuri_added` → drained single-threaded →
   marked on the book's channel. On a commit+root-only channel: NO per-document mark — the leaf
   becomes reachable from the next anchored root (step 5) instead.
5. **The tree changes.** cascade recomputes list yObjs leaf→root → root flips → commit yObj written →
   custodian metadata updated on-chain with the commit attached (one lock-free extrinsic on a
   commit+root-only channel; the locked flow on an ad-hoc channel).
6. **Revoke.** per-channel: configurator `remove_actant`/`remove_listener`. Site-wide: sudo
   `force_remove_node_from_scribe_set` + reconcile (demote + sweep memberships).
7. **Reconcile.** periodically re-read `ScribeSetMap` and channel sets; repair the projections to
   match the chain in both directions. The chain wins, always.

---

## Prime directives (non-negotiable)

1. **The chain is the source of truth.** Never trust a DB flag for an access or state decision —
   read the chain to confirm (e.g. `is_scribe` before flipping `scribe_status`).
2. **Sudo never touches the cloud.** `force_*` (scribe/custodian set) is Root origin — only the
   off-cloud sudo operator runs it. The backend *requests*; it never whitelists.
3. **Never flip a DB status ahead of a finalized on-chain receipt.** Don't infer success from "no
   exception thrown" — confirm finality, then project.
4. **Site keys are first-class scribe/custodian members.** Bootstrap them via sudo and *assert* their
   membership before relying on them — don't silently degrade.
5. **Read open, write scribe-gated.** Preserve the deliberate split; gating reads is a separate,
   explicit decision.
6. **Every state change is provenance-bearing.** Content → arikuri; root flip → custodian metadata
   with the commit attached. The chain should always be able to answer "what is this book now, and
   how did it get here?"
7. **Every signed extrinsic is an explicit operator decision — never auto-sign.** Granting/revoking
   (`node_added_to_channel_actant_set` / listener), writing kuris (`arikuri_added`), the custodian-metadata
   commit, the channel-policy flip (`channel_adhoc_arikuri_policy_set`), and any `force_*`/sudo call all
   sign with the operator's key — an authoritative, irreversible
   on-chain act. Present the call + params + signer + effect and get a yes before submitting. Reads need no
   approval.
8. **Books AND infra are custodian-made.** Under a custodian, every channel — including a member's principal
   book — is created + configured by the custodian, and only custodians run infrastructure (node, media,
   index); members are actant/listener only, are NOT expected to run any infra (keys + the custodian's
   endpoints are their whole footprint), and ask for new books via their request-book seat. Custodian-SET
   membership is a promotion, never a join tier. Only the two self-keyed acts (`set_principal_channel`,
   seeding their own principal yObj) are the member's.

---

## Key code map

| Concern | Where |
|---|---|
| Low-level chain client (all extrinsics + reads) | `src/services/kuri_chain_client.py` (`MetariumScribe`) |
| Per-book channel (create + custodian metadata) | `src/services/propertybook_channel_service.py` |
| Read/write ACL grant/revoke + access law | `src/services/book_acl_service.py` |
| Principals, keys, scribe gate | `src/services/principal_key_service.py` |
| Kuri write queue + drain + site keys | `src/services/kuri_writer_service.py`, `src/models/kuri.py` |
| Lookup-path list-yObj cascade + root flip + commit | `src/services/lbfs_cascade.py` |
| The Metarium pallet (extrinsics, storage, events) | `…/<chain>/…/pallets/metarium/src/lib.rs` |
| Design docs | `docs/mnembook-onchain-acl-plan.md`, `docs/scribe-gate-provisioning-plan.md` |

**Inventory-channel + identity resolution (mnem-archivist, SHIPPED):**

| Concern | Where |
|---|---|
| `PrincipalChannelOf` read + `set_principal_channel` write | `services/mnembook/mnembook/client.py` (`principal_channel_of` / `set_principal_channel`) |
| `find_principal` + `make_resolve_principal` + `build_principal` | `services/content/content/principal.py` |
| Inventory-book reader (`read_principal`, persisted) | `services/physical/physical/inventory.py` |
| Index read-ACL admitting a principal | `services/index/index/authz.py` (`AuthorizingResolver`, injected `resolve_principal`) |
| Principal-registry as a projection | `services/principal-registry/principal_registry/registry.py` (`project_from_principals`) |
| Pallet storage map + extrinsic | `MetariumProject/Metarium` `pallet-metarium` (`PrincipalChannelOf`, `set_principal_channel`, genesis) |

When in doubt about an extrinsic's exact name/params, read the pallet's `#[pallet::call]` block — it
is the contract the app must match (the client tolerates `channel_id` vs `topic_id` param drift).
