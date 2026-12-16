# Chain lifecycle — new chain, deploy mode, infra plan, bring-up

This covers standing up a chain from nothing. The deep mechanics (runtime wiring, the
build, genesis patching, the GCP fleet scripts, the gotchas) live in the
**`metarium-chain-deployment`** skill — this file is the operator's decision flow and the
artifacts that must be produced and saved. Follow this top to bottom; hand off to the
deployment skill at the "Bring-up" step.

## Phase 1 — New chain: fork, name, currency

Goal: a private chain repo forked from `MetariumProject/Metarium` with a distinct identity.

1. **Confirm the name (always ask · sanitize · show the user the rule).** Prompt for the chain id —
   never derive it silently from the archive/anything else. It MUST match **`^[a-z][a-z0-9-]*$`**
   (lowercase letters, digits, and hyphens; starts with a letter; no spaces or other characters),
   because it becomes `spec_name`, `impl_name`, `id`, and `name` in the runtime + chain spec, the
   data-dir (`chains/<id>/`), and the repo name. **Sanitize** the user's answer to that form —
   lowercase it, collapse spaces/invalid runs to a single `-`, trim leading/trailing `-`, drop a
   leading digit (e.g. `"Family Chain!"` → `family-chain`) — then **state the sanitized id + the rule
   back to the user and confirm** before using it; re-prompt if it sanitizes to empty. The genesis hash
   is derived from the name + keys, so it is **permanent** — changing it later means a new chain.

2. **Confirm the currency.** **Default is MAI** (12 decimals, ss58 42, genesis issuance
   **exactly 100 units, all to sudo**; supply grown later via sudo, never via a bigger
   genesis). Explicitly confirm with the user: *"Token = MAI, 12 decimals, ss58 42,
   100 MAI minted to sudo at genesis — keep these?"* Only change if they ask. Whatever is
   chosen must be set consistently in three places or the local and cloud chains
   disagree: `chain_spec.rs` properties, the genesis preset / patch, and the `--dev`/
   `--local` presets.

3. **Fork the source — name the fork after the chain.** The new repo MUST be named with the **chain id
   from 1.1** (the sanitized `^[a-z][a-z0-9-]*$` name), never left as `Metarium` — the chain id is the repo
   name, the `spec_name`/`impl_name`, the data-dir, and the genesis identity, all one and the same. Fork +
   name + clone in one step (`gh repo fork MetariumProject/Metarium --fork-name <chain-id> --clone`, add
   `--org <org>` to land it in an org → `<you-or-org>/<chain-id>`). Keep it **private**; secrets must never
   land in it. The template ships **no genesis** — you generate your own in Phase 4 (`build-spec`).
   **Keep the credit:** leave the upstream `NOTICE` and the `LICENSE` copyright lines intact, and add to
   the fork's README (and any chain/about page or Portal footer) a line crediting Metarium's creator, e.g.
   `Built on [Metarium](https://github.com/MetariumProject/Metarium), created by Vignesh Sundaresan (Metakovan).`

4. **Pin the toolchain.** Drop `rust-toolchain.toml` pinning `1.86.0` at the repo root
   (deployment skill `assets/rust-toolchain.toml`) — the SDK snapshot won't build on
   current stable. Commit it first.

5. **Rename + review the runtime (it's already wired).** The forked template ships the solochain
   runtime PRE-WIRED — `pallet-metarium`, `pallet-nfts`, `pallet-session`, and the sudo
   `pallet-validator-set` are already present in `templates/solochain/runtime/src/lib.rs`, with
   `spec_name`/`impl_name` defaulting to `"metarium"`. Your job is to **rename `spec_name`/`impl_name`**
   to your chain id (Phase 1.1) and review/customize the wiring per the deployment skill's
   `references/runtime-wiring.md` — you are **not** adding the pallets from a bare SDK. Invariants to keep
   if you re-order anything: **ValidatorSet must have a lower pallet index than Session**, and aura/grandpa
   genesis authorities stay empty (session fills them). For reference, the template's indices are
   System 0 … ValidatorSet 8, Session 9, Nfts 10, Metarium 11.

   ⚠️ **Pallet-version trap:** the metarium pallet has two incompatible generations —
   an older "Topic"/`u16`/22-call v1 and the upstream-`main` "Channel"/`u64`/29-call v3.
   Whatever you fork determines the on-chain API. Record which generation you wired in
   `inventory.md` and the registry; `references/pallet-api.md` documents v3.

## Phase 2 — Deploy mode: local, remote, or hybrid

Decide *before* generating genesis (the keys/bootnodes differ). Present these honestly
with their requirements, then recommend.

### Remote (cloud) — the production default · **GCP is the reference**
A persistent fleet, **offered minimal-first — cost scales per node, so present the topology options and
let the operator pick** (see the deployment skill §2.4; both start with ONE authority in genesis, so
growing is additive, never a redeploy):
- **T1 · minimum (the recommended start): 1 node** — validator + archive combined (the authority runs
  with archive pruning). Fully functional: produces + finalizes blocks AND keeps full history.
- **T2 · split: 2 nodes** — 1 validator + 1 archive.
- **3+ nodes are NOT required at provisioning** — a custodian adds a validator later on the live chain
  (`rotateKeys → session.setKeys → validatorSet.addValidator`); a dedicated public-RPC node is split out
  only when client load demands (until then, RPC/gateway rides on the existing node).
(+ an ephemeral build host in all cases.) The bundled tooling is GCP (see the deployment skill's *Cloud
provider* mapping for AWS/Azure/VPS equivalents); what it needs, in GCP terms:
- A cloud project/account with billing; compute + IAM enabled (GCP: a project, Compute + Resource Manager + IAM APIs).
  **Explicitly confirm the provider + exact project name/id with the operator before creating anything** —
  never assume GCP or derive the project id silently (the deployment skill's §2.5 isolation gate enforces this).
- Node credentials for `mnemctl`/nodes (GCP: a service-account key, cloud-platform scope; AWS: an IAM role; etc.).
- A domain + DNS control (Cloudflare or similar) — only once a public RPC TLS endpoint is actually wanted.
- Cost: **≈ $730/mo** at GCP list price for the full 4-node fleet — T1 is roughly a quarter of that,
  T2 roughly half (examples; other clouds differ — see `node-operations.md`). This is real, recurring
  money — say so, per topology.
- Best when: the chain must be continuously available to external users/apps.

### Local — laptop / single box
One or more nodes on the operator's machine, sharing **production's exact genesis** (the
local chain is only "the same chain" if it boots from the committed `genesis/chainspec-raw.json`).
What it needs:
- The node binary (build it locally, or pull it from the object store, e.g. `gs://<bucket>/<chain>-node`
  on GCS) — a local build needs ~16 GB RAM; build time scales with cores (observed **~10–15 min on an
  n2-standard-16 build VM**; a typical laptop takes longer the first time).
- **Disk:** a local build compiles the whole SDK — ~9 GB of Rust toolchain + crate cache
  (`~/.cargo` + `~/.rustup`) plus tens of GB of `target/` artifacts. The binary is small
  (~84 MB); a running node's DB grows — a pruned validator/full node stays modest, but an
  **archive** node (full history) is unbounded (the live archive node is ~3 GB after ~9 days,
  provisioned on a 500 GB disk). For sustained local use prefer a dedicated box or just pull a
  pre-built binary; the cloud is the easy durable answer.
- `git clone` access to the chain repo (that's how you obtain the genesis wasm).
- Best when: a **sovereign / local-first or offline archive** — a legitimate way to run; start here, then
  grow to hybrid by adding a cloud node for durability + reach. Also for development or experimenting with
  pallets/RPC. (`--dev` gives Alice/Bob with none of the above, for genuinely throwaway experiments.)

> **Can a local chain move to the cloud later? Yes — if it's persistent (not `--dev`).** A chain is
> location-independent: it's just (1) the genesis chainspec, (2) the block DB, (3) the validator's session
> keys — all copyable. A cloud node started on the **same `chainspec-raw.json` is the same chain** (same
> genesis hash), not a fork. Migrate **without exposing your local box** (a home/NAT'd machine should never
> open its p2p port to the internet — public IPs belong to the cloud validator/RPC nodes, not your laptop).
> **Preferred — reverse-dial:** point the **local** node at the **cloud** node as its bootnode. The local
> node dials OUT (NAT-friendly, nothing exposed), the connection establishes, and the cloud node syncs the
> full history over that link. (Alternative, for a large history or a fully-offline seed: an **offline block
> transfer** — `export-blocks` locally → copy the dump OUT → `import-blocks` on the cloud node, exactly what
> `backup-blocks.sh` / `recovery.md` do.) Then make the cloud node a validator (`session.setKeys` + sudo
> `validatorSet.addValidator`) and optionally retire the local node. **The one thing that does NOT move is
> a `--dev` chain** — it's ephemeral (throwaway base-path, resets on restart), so there's no durable genesis/
> state to carry; you'd generate a real genesis (build-spec, persistent `--base-path`) first, which is
> effectively starting the real chain. (Content/sealed bytes are content-addressed and portable regardless.)
>
> **⚠️ Cloud-primary cutover ordering — the GRANDPA voter-set trap (a real run stalled finality at this).**
> Going 1-authority(local) → 1-authority(cloud) passes through a transient **2-voter GRANDPA set**
> `[local, cloud]`, and a voter-set change must itself be **FINALIZED** before the next one applies. So:
> (1) `addValidator(cloud)` → wait a session boundary → **confirm the cloud node is AUTHORING + finality is
> advancing** with both; (2) only THEN `removeValidator(local)`; (3) **keep the local node running as a
> GRANDPA VOTER (i.e. still `--validator`) until finality advances PAST the removal's transition block** —
> the pending `[local, cloud]`→`[cloud]` handoff needs the local node's vote to reach quorum. If you stop /
> restart-as-non-validator the local node too early, the round can't finalize and **finality stalls** (best#
> keeps climbing, finalized# frozen). Recovery if you hit it: bring the local node back as `--validator`
> briefly; the handoff finalizes, the set becomes `[cloud]` alone, and the local vote becomes irrelevant —
> then drop it. Verify the end state by the **GRANDPA authority set count == 1** (runtime API), not just
> AURA. **Post-cutover follower wrinkle:** the former authority can wedge on its own head
> (`💔 Verification failed … Bad signature`, `Syncing 0.0 bps`) — **restart it** to reorg onto the cloud's
> canonical chain. And **don't pass `--pruning archive` on a DB created with default pruning** (rejected,
> can't convert in place) — a follower needn't be an archive; the cloud node holds full history.

### Hybrid — the usual real answer
Production validators/archive/RPC in the cloud (GCP reference), **plus** a local full node that the operator
runs against day-to-day (fast, free, private RPC) which syncs from the public bootnodes.
You get a cheap local query/play surface without exposing extra cloud RPC. Also the
natural shape for a **local archive backup** (see `node-operations.md`). Recommend hybrid
for any chain that's both production-facing and actively operated.

> If the user is unsure, recommend: **remote for the live chain, plus a local full node
> (hybrid)** for hands-on work — and a `--dev` chain for throwaway experiments.

## Phase 3 — Infra plan (get it approved, save it to the repo)

Before provisioning anything, write an **infra plan** and get explicit approval. Save it
to the repo at `ops/INFRA-PLAN.md` and commit. The plan is the thing the user signs off
on; it also seeds `inventory.md`. Contents:

- **Topology:** every planned node (name, role, machine type, disk, zone), the public RPC
  host, DNS plan.
- **Deploy mode** chosen and why.
- **Cost estimate** (per-line + monthly total at list price).
- **Key plan:** every key from the custody checklist (`inventory.md` reference), who will
  hold it, where it's stored.
- **Genesis parameters:** chain id, token/decimals/ss58, genesis issuance + recipient
  (sudo), initial validator count.
- **Open decisions / risks** for the user to confirm (e.g. region, domain, who is sudo).

Use `AskUserQuestion` for the genuine decisions (region, deploy mode, who holds sudo,
domain). Present the cost number plainly. **Do not provision until approved.** On
approval, commit `ops/INFRA-PLAN.md`.

## Phase 4 — Bring-up (spin the network up)

Now execute, following the deployment skill for each step:
1. **Build** the binary on a GCE build VM → `references/gcp-fleet.md` (Build VM).
2. **Keys + genesis** → `references/keys-and-genesis.md`: generate sudo + validator keys
   (secrets to a 600 file kept OFF repo/GCS), patch the chain spec **with Python** (not
   jq — u128 balances), `build-spec --raw`, generate stable node keys. Confirm token =
   MAI and issuance = 100 MAI to sudo here.
3. **Publish genesis to the repo** → `ops/genesis-to-github.sh`: commit
   `genesis/chainspec-raw.json` + extracted wasm + `GENESIS.md` (records the genesis
   hash). This is the durable block-0 source for recovery and local bootstrap.
4. **Deploy the fleet** → `references/gcp-fleet.md` (Fleet) + `mnemctl up …`. Reserve
   static IPs, firewall (p2p tcp/30333 tag `mnem-node`; web 80/443 tag `mnem-public`).
5. **Insert validator session keys** and restart → only then do validators author.
6. **Public RPC + TLS** → `public-tls.sh` (nginx → 127.0.0.1:9944, certbot). Point DNS
   first.
7. **Verify:** one shared genesis hash across all nodes; best + finalized advancing;
   peers connected.

## Phase 5 — Record it (mandatory close-out)

The network isn't "up" until it's recorded:
- **Create `ops/inventory.md`** from `assets/inventory-template.md`, fill the nodes /
  interfaces / key-custody tables from what you just built, commit it.
- **Write the chain's memory registry entry** (`references/chain-registry.md`) and add
  the `MEMORY.md` pointer — so next time the user says "the chain", it's known.
- Confirm `INFRA-PLAN.md`, `GENESIS.md`, and `inventory.md` are all committed.

Only then report the chain as live, with its genesis hash, public RPC, and current block.
