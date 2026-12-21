---
name: metarium-chain-operator
expose: custodian
description: >-
  Operate and govern the lifecycle of Metarium-forked Substrate solochains (the chains you run
  and any others). Use this WHENEVER the user wants to: create a brand-new chain (fork
  MetariumProject/Metarium, pick a name, confirm the MAI currency), decide local vs remote vs
  hybrid deployment and get an infra plan approved, check whether a chain's nodes are
  running / what block height it's at / how much it costs, add or destroy nodes, back up
  or restore the archive node, maintain the canonical node inventory and key-custody
  record, or call the chain as sudo (query state, grow supply, add/remove validators,
  rotate sudo, runtime upgrade) and play with the metarium pallet and NFT pallet (mint
  collections/items, channels, arikuris). ALSO use it whenever the user asks anything
  vague like "is my chain up", "what block are we on", "spin up another node", "what
  chains do I have", or "mint an NFT on chain" — there may be more than one chain, so
  this skill first recalls which chains the user operates from local memory. For the
  low-level build/runtime-wiring/genesis mechanics it defers to the metarium-chain-deployment skill.
---

# Metarium chain operator

This is the **control plane** for running Metarium-forked solochains as their sudo
operator. It exists to solve one recurring failure mode: **losing track of live
infrastructure** — forgetting which nodes exist, where they are, what block they're on,
and who holds the keys that keep them alive. Every workflow here funnels back to two
durable records that must never go stale.

It is the sibling of the **`metarium-chain-deployment`** skill. That skill is the
*engine* (how to wire the runtime, build the binary, generate genesis, provision the GCP
fleet, and the gotchas that cost a build cycle). This skill is the *operator*: the chain
registry, the inventory discipline, lifecycle decisions, node add/destroy with safety
guards, and the sudo/RPC playground. When a workflow here needs raw build/genesis
mechanics, follow the deployment skill — don't re-derive them.

## Prime directives (read first — these are non-negotiable)

1. **There is always more than one possible chain.** When the user says "the chain",
   "my chain", "the nodes", never assume which chain it is. **First recall the chain
   registry from local memory** (`references/chain-registry.md`). If exactly one chain
   matches, use it and say which. If more than one, ask which. If none is recorded yet,
   that's a bug in the registry — discover it and record it.

2. **Inventory is sacred. Update it on every topology change.** The canonical list of
   nodes, interfaces, and key custody lives in **`ops/inventory.md` committed in the
   chain's own repo** (`references/inventory.md`). Any time you create, destroy, rename,
   or re-IP a node — or rotate a key — you update `inventory.md` and commit it *in the
   same unit of work*. An inventory that lags reality is worse than none. If you ever
   find yourself running `gcloud compute instances list` to *discover* what exists, the
   inventory failed — reconcile it afterward.

3. **Never destroy an archive node (or its disk) without a verified backup.** The
   archive node holds full chain history. Before `mnemctl down` on an archive, or
   deleting an archive disk, you MUST verify a fresh, complete block dump exists and is
   restorable (`references/node-operations.md` → "Archive backup safety guard"). No
   exceptions, even if the user is in a hurry — surface the risk and confirm.

4. **You are sudo. Act like it.** The sudo seed is the master key to the whole chain.
   Treat every sudo extrinsic as a privileged production change: know what it does,
   prefer reversible actions, and never put a seed phrase on a command line or in the
   transcript (`references/rpc-playground.md`).
5. **Every signed extrinsic is an explicit operator decision — never auto-sign.** Before
   `create_signed_extrinsic` + `submit_extrinsic` with any operator/sudo key, present the
   exact call + params + the signing key + the on-chain effect (+ cost/irreversibility for
   sudo, funding, validator changes, runtime upgrades) and get a yes. Queries/reads don't
   sign and need no approval; signing always does.
6. **A chain's files live in its own DATA book, filed before a runtime is enacted.** Manifest, Wasm and
   the pre-upgrade record go to the data book before `set_code`; the enactment read-back is appended after
   (`references/runtime-upgrade.md` step 3a; `ops/chain-set-code.py` refuses until they are filed).

## Routing — pick the workflow

| The user wants to… | Go to |
|---|---|
| Know what chains they operate / "what chains do I have" | `references/chain-registry.md` |
| Check status: nodes running? what block? cost? | **Quick status** below, then `references/rpc-playground.md` |
| Create a brand-new chain (fork, name, currency) | `references/lifecycle.md` → "New chain" |
| Decide local / remote / hybrid + requirements + infra plan | `references/lifecycle.md` → "Deploy mode" + "Infra plan" |
| Spin the network up the first time | `references/lifecycle.md` → "Bring-up", then the **deployment skill** |
| Add a node / destroy a node | `references/node-operations.md` |
| Back up or restore the archive node | `references/node-operations.md` → "Archive backup" / `references/recovery` in deployment skill |
| Maintain the node inventory & key-custody record | `references/inventory.md` |
| Call the chain: query, grow supply, validators, sudo | `references/rpc-playground.md` |
| **Upgrade the runtime** (forkless, on a live chain) | `references/runtime-upgrade.md` |
| Play with the metarium pallet / NFT pallet | `references/rpc-playground.md` + `references/pallet-api.md` |
| Resolve an address → its inventory channel / bootstrap or migrate inventory | `references/rpc-playground.md` → "Inventory resolution" + `references/pallet-api.md` |
| **Add a new address (key) to the chain** — scribe gate, fund, channel ACL, inventory | `references/add-address.md` |
| **A person's own arann chain** (made by `arann begin`): status, add or remove a node, sudo calls | **arann chain** below |

## arann chain — a person's own single-validator chain

`arann begin` (skill `mnem-arann`) makes a chain for ONE person, from their 24 words, on their own machine.
It is a normal Metarium solochain with these differences, which every action here must respect:

- **Where its record is.** Not in the chain registry by default: in the deployment folder
  (`~/.mnem-archivist/<dep>/arann/chain/` — `spec.raw.json` kept verbatim, `keys.public.json` with the
  public sudo address, the recorded genesis). `arann chain info <dep>` is its quick status (genesis, best
  and finalized block, sudo, peers, and the genesis check). Add it to the registry only if the person asks.
- **Its sudo is `//sudo` of the person's words, never stored on the machine.** Every sudo call — supply,
  `set_key`, validator-set changes, a runtime upgrade — signs with the words (or a Ledger account made sudo
  by `set_key`, plan step A13) and follows prime directive 5: show the exact call, get their yes.
- **One validator, loopback only.** RPC 9944 and p2p 30333 listen on 127.0.0.1, with no mDNS, no
  telemetry, archive pruning and safe RPC methods. A second node therefore needs a deliberate change of
  exposure first (see *Adding a node* below); never just open 30333 to the internet.
- **The genesis hash is the identity.** arann refuses a chain whose genesis differs from the recorded one.
  Never regenerate the spec: a new node joins with the SAME `spec.raw.json`.

**Which "second node" do they mean?** Ask before anything else. Most people asking for "another node" want
a copy or a public endpoint, not a second block producer, and the difference matters:

- **A non-validator (archive or RPC) node** — a second copy of the chain, or the public endpoint. It needs no
  sudo signature and cannot stop the chain. This is the default recommendation.
- **A second VALIDATOR** — say plainly first: with two validators, GRANDPA finality needs BOTH online (it
  needs more than 2/3 of the votes). If the laptop sleeps or the other node is down, finality stops while
  blocks keep coming; and removing a dead validator then deadlocks, because the set change itself needs a
  finalized block (recovery is a sudo `grandpa.note_stalled`). Recommend staying at one validator, or going
  to THREE on machines that stay up. Proceed with two only if they still want it.

**Adding a node.** To MOVE an arann archive to another machine or home from GCP, the new validator is
added (and the old ones removed) by `arann move` — the guided handover in `mnem-arann` → **Moving an
archive**; do not do it by hand. A node added to STAY (an extra validator, a public RPC node) is still
manual; on the person's word, step by step:

1. **Where and how it connects.** Another machine of theirs, or GCE through `metarium-chain-deployment`
   (a NEW dedicated project per its isolation rule). The local node listens on loopback only, so the two
   reach each other through a private tunnel (WireGuard, or an SSH tunnel to the local p2p port) — never by
   opening 30333 to the internet.
2. **Sync it.** Run the new node with the arann chain's `spec.raw.json` VERBATIM and the local node as its
   bootnode, as a non-validator, until it shares the genesis hash and reaches the finalized head.
3. **A public RPC node** stops here: give it TLS on the machine that runs it
   (`metarium-chain-deployment` → `assets/public-tls.sh`, which needs a domain whose DNS they control) and
   say that it makes the chain readable from the internet.
4. **A VALIDATOR** continues (each signed step is shown first and waits for their yes):
   - restart it with `--validator`;
   - `author_rotateKeys` on that node — an UNSAFE RPC method, so call it over loopback on that machine only
     (arann's own node runs `--rpc-methods safe` and refuses it);
   - the validator needs its OWN account (a key the person holds, never `//sudo`); fund it from `//sudo`
     with a transfer (all 100 genesis MAI start at `//sudo`) — signed with the sudo key;
   - that account submits `session.setKeys(<rotateKeys result>, "0x")` — without it pallet-session drops the
     validator and `addValidator` is wasted;
   - sudo `validatorSet.addValidator(<account>)`; it authors and finalizes from the next session (Period
     100 blocks), checked with `arann chain info`.
5. **Record it** in the deployment folder (`~/.mnem-archivist/<dep>/arann/`), which is this chain's record:
   an arann chain has no repo, so `ops/inventory.md` (prime directive 2) applies only if the person keeps
   one, and the archive's inventory book too if they file infrastructure there.

**Removing a node.** "Stop it for now" is `arann down` (or stopping that machine); "remove it" is permanent —
ask which. Refuse to remove the last validator or the only archive node. For a validator: remove it from the
set by sudo first and wait two sessions before stopping it (on a two-validator chain whose other node is
already down, see the stall above). Back up an archive node's database before destroying it
(`references/node-operations.md` → "Archive backup").

## Workflow map & progress (render in chat)

Render this map inline in chat when the skill first triggers in a session, when routing is ambiguous,
or when the user asks what's happening; mark the active workflow with `▶`.

```
                  ┌────────────────────────────┐
                  │ 0 · Recall chain registry  │  which chain? (never assume)
                  └─────────────┬──────────────┘
      no chain yet              │               chain exists
    ┌───────────────────────────┼────────────────────────────────┐
    ▼                           ▼                                ▼
┌────────────────┐    ┌───────────────────┐          ┌────────────────────┐
│ 1 · Lifecycle  │───▶│ 2 · Operate       │◀────────▶│ 3 · Maintain       │
│ new chain ·    │    │ status · nodes ·  │          │ inventory.md ·     │
│ deploy mode ·  │    │ sudo/RPC playground│         │ key custody ·      │
│ bring-up       │    └─────────┬─────────┘          │ archive backup     │
└───────┬────────┘         rare │ sudo               └────────────────────┘
        │                       ▼
        │             ┌───────────────────┐
        │             │ 4 · Runtime       │
        │             │ upgrade (forkless)│
        │             └───────────────────┘
        ▼
 build / genesis / fleet mechanics ──▶ metarium-chain-deployment
 book·channel ACL, scribe gate ──▶ mnem-chain-acl · every topology change re-commits inventory.md
```

For any multi-step run, render the suite-standard progress panel (✅ ▶️ ⬜ ❌, `[n/m]` counter,
re-render the whole block at each milestone, stable step numbers — see `skills/README.md`). Example:

```
Add validator "node-3" to family-chain                    [2/6]
  ✅ 1  chain resolved from registry — confirmed with operator
  ▶️ 2  node provisioned + syncing (mnemctl up)…
  ⬜ 3  session keys rotated + setKeys submitted
  ⬜ 4  sudo validatorSet.addValidator — approved + finalized
  ⬜ 5  authoring next session — imports + finality advancing
  ⬜ 6  inventory.md + registry updated, committed
```

## Quick status (the most common ask)

"Is the chain up / what block?" — resolve the chain from the registry, then:

```bash
# 1. Are the VMs running? (project/zone come from the registry)
gcloud --project=<gcp-project> compute instances list \
  --format="table(name,machineType.basename(),status,EXTERNAL_IP)"

# 2. What block? Query the chain's public RPC (endpoint from the registry).
#    If DNS doesn't resolve locally, hit the RPC node IP with --resolve <host>:443:<ip>.
RPC="https://<public-rpc-host>"
curl -s -d '{"jsonrpc":"2.0","id":1,"method":"system_health","params":[]}'    -H 'Content-Type: application/json' "$RPC"   # peers, isSyncing
curl -s -d '{"jsonrpc":"2.0","id":1,"method":"chain_getHeader","params":[]}'  -H 'Content-Type: application/json' "$RPC"   # best block (hex "number")
curl -s -d '{"jsonrpc":"2.0","id":1,"method":"chain_getFinalizedHead","params":[]}' -H 'Content-Type: application/json' "$RPC"
```
`assets/chain-status.sh <rpc-url>` wraps all of this and prints best/finalized block
numbers in decimal plus health. Decode a hex block number with `$((0x...))`.

Healthy = best and finalized advancing within a few blocks of each other, `isSyncing:false`,
`peers ≥ 1`. RPC bound to localhost on validators is normal — only the public/full node
exposes RPC (behind nginx on 443). **The validators' RPC is NOT in the firewall.**

> Do NOT `gcloud compute ssh` into a production node to read status unless the user
> explicitly authorizes that host — the RPC query above is the non-invasive path and the
> safety classifier will block unsolicited prod SSH.

**Human chain UI — the Portal.** For a visual browse of a chain (blocks, state, extrinsics,
sudo), point the **Portal** at its RPC: `<org>/<chain>-portal` is a themed fork of
**polkadot-js/apps** (v0.171.1; defaults to `wss://<rpc-host>`, repoint per chain). For a
**per-tenant archive**, ship a slim **state-browser explorer** instead — repurpose polkadot-js
(prefer `@polkadot/api` over the heavy `apps` UI, reuse the portal's theming): reads the archive's
RPC directly, **no DB**, latest blocks in an in-memory cache + state queries. Its repo is forkable
into the **archive's codebook** (kilai) and takes **no separate codebook**. See
metarium-chain-deployment §6 + gotchas #18.

## Cost snapshot

For a "what does this cost" ask, list instances + disks + addresses and estimate at
GCP list prices (730 h/mo). A typical 4-node fleet (4× e2-standard-4, ~1.1 TB
pd-ssd, 4 static IPs in asia-southeast1 (example region)) is **≈ $730/mo** at list price; a stopped
build VM still bills its disk (~$40/mo) — flag idle disks. See `references/node-operations.md`
for the per-line breakdown and the gcloud commands.

## What "getting it right" looks like

- The user asks about a chain → you already know it from memory, name it, and report
  live block height without hunting.
- A node is added or destroyed → `inventory.md` and the memory registry both reflect it
  before you report "done".
- The archive is never destroyed without you first proving the backup restores.
- The user can ask "mint me an NFT" or "add a validator" and you know the exact
  extrinsic, origin, and args from `references/pallet-api.md`.
