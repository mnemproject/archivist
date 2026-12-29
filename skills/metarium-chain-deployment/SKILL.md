---
name: metarium-chain-deployment
expose: custodian
description: >-
  Build, deploy, and operate a Metarium / Substrate solochain on Google Cloud —
  forking the MetariumProject/Metarium polkadot-sdk monorepo into a runnable solochain,
  wiring the metarium + pallet-nfts + sudo validator-set + session pallets into
  the runtime, compiling the node binary, generating keys + a raw genesis chain
  spec, and standing up validator / archive / public-RPC nodes that can be spun
  up on demand. Use this WHENEVER the user wants to deploy or extend the
  a Metarium chain, add or remove validators, build the node binary,
  generate a chain spec, provision chain infrastructure on GCP, set up a public
  RPC endpoint with TLS, or troubleshoot Substrate solochain build/deploy issues
  (Rust toolchain errors, GCE startup-script failures, node sync/peering, GRANDPA
  finality). Reach for it even when the user just says "spin up another validator"
  or "rebuild the chain" without naming the pallets.
---

# Metarium chain deployment

This skill captures a complete, working path for taking the **MetariumProject/Metarium**
codebase (a fork of the full `polkadot-sdk` monorepo) and standing up a live
**solochain** on GCP: validators that produce and finalize blocks, an archive
node, and a public RPC node — plus tooling to add more nodes on demand.

> **`MetariumProject/Metarium` is the public, GPL-3.0 chain template** —
> https://github.com/MetariumProject/Metarium. Anyone forks it, names their own chain, and builds.
> It ships **pre-wired**: the solochain runtime already includes `pallet-metarium` + the sudo
> `validator-set` (`spec_name`/`impl_name` default to `"metarium"`), and it carries **no genesis** —
> you generate your own. So a new chain is *fork → rename → build → build-spec*, not wire-from-scratch.

> **Sibling skill — `metarium-chain-operator`.** This skill is the *engine* (build,
> genesis, GCP mechanics, gotchas). For the *operator* layer — the multi-chain registry
> ("which chains do I have"), the canonical `inventory.md` + key-custody discipline,
> deploy-mode/infra-plan decisions, node add/destroy with the **archive-backup safety
> guard**, and the sudo/RPC playground (metarium + NFT pallet recipes) — use
> `metarium-chain-operator`. It calls back here for the mechanics below.

It was distilled from a real end-to-end deployment on a live Metarium network. The
bundled scripts in `assets/` are the exact, battle-tested artifacts; the
`references/` files explain the reasoning and the non-obvious traps.

## Workflow map & progress (render in chat)

Render this map inline in chat when the skill first triggers in a session, when routing is ambiguous,
or when the user asks what's happening; mark the active phase with `▶`.

```
┌───────────────┐   ┌──────────────────┐   ┌───────────────────────┐
│ 1 · Fork &    │──▶│ 2 · Audit/wire   │──▶│ 2.4 · TOPOLOGY choice │
│ name the chain│   │ runtime pallets  │   │ T1 1-node auth·archive│
└───────────────┘   └──────────────────┘   │ T2 1 valid + 1 archive│
                                           └──────────┬────────────┘
                                                      ▼
                                           ┌───────────────────────┐
                                           │ 2.5 · CLOUD ISOLATION │
                                           │ GATE — confirm GCP/   │
                                           │ project id EXPLICITLY │
                                           └──────────┬────────────┘
                                                      ▼
┌──────────────────┐   ┌──────────────────┐   ┌──────────────────┐
│ 5 · Deploy the   │◀──│ 4 · Keys + raw   │◀──│ 3 · Build binary │
│ chosen topology  │   │ genesis chainspec│   │ (build VM/local) │
│ (mnemctl up)     │   └──────────────────┘   └──────────────────┘
└────────┬─────────┘
         ▼
┌──────────────────┐   ┌──────────────────┐   ┌──────────────────┐
│ Verify finality  │──▶│ 6 · Client access│──▶│ 7 · Recovery     │
│ one genesis hash,│   │ RPC+TLS or light-│   │ genesis→GitHub + │
│ finalized climbs │   │ client gateway   │   │ block dumps      │
└──────────────────┘   └──────────────────┘   └──────────────────┘
  8 · Operate (validators · sudo · upgrades) ──▶ metarium-chain-operator
```

For any multi-step run, render the suite-standard progress panel (✅ ▶️ ⬜ ❌, `[n/m]` counter,
re-render the whole block at each milestone, stable step numbers — see `skills/README.md`). Example:

```
Deploy "family-chain" · GCP · topology T1                 [3/7]
  ✅ 1  fork named + runtime identity set
  ✅ 2  topology confirmed (T1) + isolation gate — project confirmed, check passed
  ▶️ 3  binary building on the build VM…
  ⬜ 4  keys generated + raw chainspec on the artifacts bucket
  ⬜ 5  node(s) up per topology — T1: single validator+archive
  ⬜ 6  finality verified — one genesis hash, finalized advancing
  ⬜ 7  genesis published to the repo (recovery)
```

## Platforms (build / run host)

The stack is OS-agnostic by construction — Python services + a Rust node + Substrate — but the **build
prereqs differ per OS**, and the `ops/` helpers are POSIX shell:

- **Linux — canonical, best supported.** The GCE build VM is Linux; a *local* Linux build needs the same
  packages: `apt-get install -y build-essential clang libclang-dev llvm protobuf-compiler pkg-config libssl-dev cmake make`
  (Debian/Ubuntu; see `assets/build-vm.sh`). No libclang dance.
- **macOS (Apple Silicon + Intel) — works** (a real cold-start proved it on Apple Silicon).
  Build prereqs need the **libclang / DYLD** handling in `references/gotchas.md` #13.
- **Windows — via WSL2 only.** Native Windows doesn't build polkadot-sdk reliably, and the `ops/*.sh`
  scripts + skill-install symlinks need a POSIX shell. Run everything inside WSL2 → it's the Linux path.

The Python services (`ops/setup.sh` picks Python ≥3.11), the bundled media server (Rust, `rust-toolchain.toml`
pinned), and the node binary all build on Linux + macOS; the chain DB/keys are portable across them.

## Cloud provider (GCP is the reference, not a requirement)

The remote fleet (build host + validator/archive/RPC nodes + an object store) is described in GCP terms
because the bundled tooling — `mnemctl`, `node.sh`, `build-vm.sh`, `public-tls.sh`, `recover-chain.sh`,
`backup-blocks.sh` — is the **GCP realization**, battle-tested on a live Metarium network. But a chain is
just a node binary + chainspec + keys + an object store; **nothing is GCP-locked.** On another cloud,
provision the equivalent primitives and run the *same* node binary the *same* way:

| primitive | GCP (reference) | AWS | Azure | bare VPS |
|---|---|---|---|---|
| **isolation boundary (a NEW one per chain)** | **new project** | **new account (Organizations); ≥ a dedicated VPC + scoped IAM** | **new subscription; ≥ a dedicated resource group** | **a dedicated box/tenancy + its own creds** |
| compute VM | GCE instance | EC2 | VM | any Linux box |
| object store (artifacts + block backups) | GCS `gs://` | S3 `s3://` | Blob | S3-compatible / rsync |
| node credentials | service account | IAM role | managed identity | env / keyfile |
| CLI | `gcloud` | `aws` | `az` | ssh + scp |
| instance metadata (`node.sh` reads role/bucket) | GCE metadata server | IMDS | IMDS | env vars |
| static IP + firewall | reserved IP + firewall rule | EIP + security group | public IP + NSG | the box's IP + ufw |

The **content object store is already provider-agnostic in code** (an `ObjectStoreClient` Protocol — GCS
today; S3/Blob just implement it). The chain *fleet scripts* are GCP-specific; porting them is re-expressing
the same steps (create VM → attach SA/role → push binary + chainspec to the object store → boot with
metadata/env). The node, genesis, keys, and the `keys-and-genesis.md` **Local single-validator run** recipe
are identical on every provider. **Pick GCP for turnkey; pick anything else and follow the generic recipe.**

> **⚠️ A NEW, dedicated ISOLATION BOUNDARY per chain — on ANY cloud, never an existing/ambient one.** The
> FIRST cloud step is to **create a fresh isolation boundary** for this chain (the *isolation boundary* row
> above): so its VMs, IPs, buckets, and credentials can't collide with or clobber another deployment's — or a
> production — resources, and teardown is a single delete of the boundary. **Never provision into whatever
> account/project the CLI is currently pointed at.** This is provider-agnostic — only the boundary's *name*
> differs:
> - **GCP** — a new **project** (`gcloud projects create <project-id>` → billing link → isolated
>   `CLOUDSDK_CONFIG` → `services enable`; the worked sequence + gotchas are in `references/gcp-fleet.md`).
>   **Fix the `<project-id>` ONCE, confirm it, and use that EXACT string VERBATIM everywhere after** (create,
>   `config set project`, the isolation check, the registry). Don't re-derive it per step — a run appended
>   `-chain` to a chain already named `…-chain` (→ `family-chain-chain`) and another referenced a
>   differently-derived id downstream than the one it created. Suggest a default (`<chain>` — the chain name
>   is already unique), but whatever the operator confirms is the verbatim id from then on.
> - **AWS** — a new **account** via Organizations is the true peer of a GCP project; at minimum a **dedicated
>   VPC + scoped IAM** so the fleet can't touch other resources.
> - **Azure** — a new **subscription** (true peer), or at least a **dedicated resource group**.
> - **bare VPS / other** — a **dedicated box/tenancy with its own credentials**, never a box already running
>   other (prod) services.
>
> Name it from the chain (`<chain>-chain`), confirm it (and billing) with the operator, isolate the CLI
> config to it, and **record the boundary id in the deployment registry** (so teardown is unambiguous). Reuse
> an existing boundary ONLY on the operator's explicit, eyes-open instruction. (This is the cloud expression
> of the operator's prime directives — *one infra set per deployment* and *never disturb live infrastructure*
> — and the object store / fleet primitives map across providers per the table above.)
>
> **HARD GATE — this is not advisory; a real run violated it.** Before the **first** gcloud command that
> touches a project — *including a readiness check or `services enable`, not just creating VMs* — you MUST be
> pointed at the dedicated NEW project, and **`assets/gcp-isolation-check.sh <project>` must PASS** (it
> refuses if the project already holds instances / buckets / functions — i.e. it's a shared/existing one).
> **Do NOT run gcloud against the currently-active project** to "check readiness" or enable an API — a run
> did exactly that (it enabled the Compute API on a pre-existing project with live workloads before the
> operator caught it with *"use a fresh one"*). The order is: decide the project → `gcloud projects create`
> → billing link → set active → **isolation-check passes** → only THEN `services enable` + provision. If the
> CLI is pointed at any project you didn't just create for this chain, STOP and create the dedicated one.

## arann chain — building and running a node for a person's own chain

The `arann` CLI (skill `mnem-arann`) already does this skill's steps for ONE single-validator chain on the
person's own machine: `arann chain init` derives the spec from their words (every dev account replaced,
`//sudo` as sudo with the 100 MAI, the validator's Aura key from a one-way seed and the `//grandpa` key,
only those two seeds in the keystore), and the node runs as an arann service. What this skill adds for such
a chain:

- **The node binary, for a chain on Google Cloud** (`services.chain.where: gcp`): `arann chain build <dep>
  --project <project>` builds the node and the runtime from Metarium's source at the commit `arann.yaml` pins, on a
  temporary VM in the person's own project (`assets/node-build.sh`; at most about $1, their yes first; `--plan` shows
  it and runs nothing). The VM gets public values only and is deleted when its files are checked. `arann chain init`
  then needs no node on this machine, and `arann apply` uses the node that was built. `--commit <sha>` builds a later
  Metarium commit the same way; it changes no running chain. A failed build says where its log is.
  A bucket that has held a build has grants with conditions, so every other grant on it says `--condition None`.
- **The node binary, for a chain on this machine.** The person builds it once and
  arann adopts it by checksum: `cargo build --release -p solochain-template-node` in a Metarium checkout,
  then `arann adopt <dep> metarium-node <path>`. If the person will ever sign with a **Ledger**, the RUNTIME
  must be built with its `metadata-hash` feature and `runtime/build.rs` must name the chain's real token
  (`.enable_metadata_hash("MAI", 12)`) — without it every hardware-wallet transaction fails with
  `CannotLookup`. The exact build commands and the device-free check are in `references/runtime-wiring.md`
  §8. The arann chain built so far does NOT have it (plan step A13 turns it on). Rebuilding and adopting
  the NODE is not enough for a chain that already exists: its runtime is the genesis wasm in
  `spec.raw.json`, so it needs a `spec_version`-bumped runtime upgrade (sudo `setCode`, signed with the
  person's sudo after showing the call; `metarium-chain-operator` → `references/runtime-upgrade.md`), and
  the device-free check must pass afterwards. Only a chain made after the rebuild starts with it.
- **More nodes for the same chain** (another machine, or GCE with this skill's fleet steps): use the
  arann chain's `spec.raw.json` VERBATIM — never regenerate it, or the genesis changes and arann refuses the
  chain. The governance side (bootnode, reachability, adding a validator by sudo, removal) is in
  `metarium-chain-operator` → **arann chain**. Keep the local node's p2p on loopback unless the person
  decides otherwise.

## The mental model (read this first)

A few decisions shape everything downstream — get them right up front:

- **Solochain, not parachain.** "Validators that produce blocks" means a
  standalone chain with its own AURA (authoring) + GRANDPA (finality). Parachains
  have collators and borrow finality from a relay chain — wrong tool here. In the
  Metarium monorepo, build from **`templates/solochain`**, not `templates/parachain`.
- **The metarium pallet is portable — and already wired.** It lives at
  `templates/parachain/pallets/metarium` but only depends on `frame-support` /
  `frame-system`, so it drops straight into the solochain runtime as a path/workspace
  dependency — no porting needed. **In the template it is already pulled into
  `templates/solochain` for you**; the steps below document that wiring, they aren't from-scratch.
- **`pallet-nfts` is already vendored** in the monorepo at `substrate/frame/nfts`
  (the mature NFT pallet). Just wire it; don't add an external crate.
- **On-demand validators ⇒ `pallet-session` + a sudo `pallet-validator-set`.**
  With plain AURA the authority set is fixed at genesis. Adding a session-managed
  validator set lets sudo add/remove validators on a live chain. A ~150-line
  vendored pallet (in `assets/validator-set-pallet/`) is more robust than fighting
  a third-party crate's version pins against a bleeding-edge SDK.
- **Token = MAI, genesis issuance = 100 MAI.** The gas token is `MAI` (12 decimals,
  SS58 42). Genesis mints **exactly 100 MAI, all to sudo**; validators start at 0 and
  supply is expanded later via sudo (`Balances.force_set_balance` as root). Set this
  in both the chain-spec properties/patch AND the `--dev`/`--local` presets so the
  GCP chain and the localhost chain agree. Changing token or issuance on a live chain
  needs a full genesis reset (purge each node's `chains/<id>/{db,network}`, keep the
  keystore, restart).
- **Build once on a beefy Linux host, distribute via an object store.** Compile the node on a build VM
  (GCE in the reference), push the binary + raw chain spec to an object store (GCS `gs://` here; S3/Blob
  elsewhere), and have every node download them at boot. This is what makes "spin up a node on demand" a
  one-liner — on any cloud.

## Workflow

Work top to bottom. Each step links to a reference file for the detail.

### 1. Fork the public template and create your chain repo
- **Fork `MetariumProject/Metarium`** (https://github.com/MetariumProject/Metarium — public, GPL-3.0;
  a ~200 MB / 12k-file polkadot-sdk monorepo, so the clone takes a while). It's **pre-wired** (the
  solochain runtime already has `pallet-metarium` + the sudo `validator-set`).
- **Name the fork after the chain** — the repo must be named with the **chain id the user entered**
  (the sanitized `^[a-z][a-z0-9-]*$` name from the provision step), NOT left as `Metarium`. The chain id
  is the repo name, the `spec_name`/`impl_name`, the data-dir, and the genesis identity — keep them one
  and the same. Fork + name + clone in one step:
  ```bash
  gh repo fork MetariumProject/Metarium --fork-name <chain-id> --clone   # e.g. --fork-name family-chain
  # (add --org <org> to fork into an org; the fork lands at <you-or-org>/<chain-id>)
  ```
- Then **rename the chain identity in code** — `spec_name` / `impl_name` in
  `templates/solochain/runtime/src/lib.rs` (they default to `"metarium"`) — to the same `<chain-id>`, and
  push. Keep the fork **private** — secrets must never land here. (The wiring steps below explain that
  pre-wired runtime so you can customize it; you are not wiring from a bare SDK.)
- **Keep the credit.** Metarium's creator is named in the upstream `NOTICE`. Leave the upstream
  `NOTICE` and the copyright lines in the `LICENSE` files untouched (GPL-3.0 requires it), and add a
  credit line to the fork's README (and any chain/about page or Portal footer), e.g.
  `Built on [Metarium](https://github.com/MetariumProject/Metarium), created by Vignesh Sundaresan (Metakovan).`

### 2. The wired runtime — audit / customize → see `references/runtime-wiring.md`
The forked template **already wires all of this** into `templates/solochain`; this section documents what's
there so you can verify or customize it (you are **not** adding pallets to an empty runtime):
- `pallet-metarium`, `pallet-nfts`, `pallet-session`, and the vendored
  `pallet-validator-set` — present as workspace deps + runtime pallets.
- Each pallet configured + registered in the `#[frame_support::runtime]` block
  (ValidatorSet **before** Session so genesis order is correct).
- Rewrite the genesis presets so `validator_set` + `session` are populated and
  `aura`/`grandpa` genesis authorities are left empty (session fills them).
- Set `spec_name`/`impl_name` to your chain id.
- **Pin the Rust toolchain** with a root `rust-toolchain.toml` (see
  `assets/rust-toolchain.toml`). This is mandatory — see gotcha #1.

### 2.4 — FLEET TOPOLOGY — offer the options, start minimal (cost scales per node)
Before any cloud spend, **present the topology choice to the operator** — don't default to a multi-node
fleet. Both options put exactly ONE authority in genesis, so growing later is purely additive (no genesis
change, no redeploy):

```
T1 · minimum (DEFAULT)   1 node    validator + archive COMBINED — the authority runs with
                                   --state-pruning archive --blocks-pruning archive
T2 · split               2 nodes   1 validator + 1 archive
T3+ · more validators    NOT offered at provisioning — a custodian adds one LATER on the
                                   live chain (§8: rotateKeys → setKeys → addValidator)
```

- **T1 is the recommended start** — minimum cost, fully functional (produces + finalizes blocks AND keeps
  full history for recovery/block dumps). Upgrade to T2 by standing up the archive node and relaxing the
  validator's pruning at the next restart.
- The public-RPC / light-client-gateway role **rides on an existing node** (the single T1 node, or the
  archive in T2) — split a dedicated public node out only when client load demands it.
- Record the chosen topology in the deployment registry alongside the project id.

### 2.5 — CLOUD ISOLATION GATE (do this BEFORE any gcloud command that touches a project)
The next step is the first that hits the cloud. **Stop and establish the dedicated project FIRST** — never
run gcloud (not even a readiness check or `services enable`) against the currently-active project:
1. Decide the project id ONCE (default `<chain>` — the chain name is already unique; don't blindly append
   `-chain`, which doubles a `…-chain` name). **Then EXPLICITLY confirm with the operator, in so many
   words: "Provisioning on GCP (or <provider>), project `<project-id>`, billing account `<acct>`, topology
   T1/T2 — confirm?" — and wait for the answer. Never proceed on an assumed provider or a derived project
   id.** Use that EXACT id VERBATIM in every step below + the registry (never re-derive it downstream).
2. `gcloud projects create <project>` → `gcloud billing projects link <project> --billing-account=<acct>` →
   isolate the config (`export CLOUDSDK_CONFIG=/tmp/<project>-gcloud`) → `gcloud config set project <project>`.
3. **`bash assets/gcp-isolation-check.sh <project>` — it must PASS** (refuses if the project already has
   instances/buckets/functions, i.e. it's shared/existing). If it fails, you're pointed at the wrong project.
4. Only now `gcloud services enable …` + provision. Record the project id in the deployment registry.
Full sequence + rationale: `references/gcp-fleet.md` "Project isolation". (A real run skipped this and enabled
the Compute API on a pre-existing project with live workloads — the gate exists to make that impossible.)

### 3. Build the binary → see `references/gcp-fleet.md` (Build VM)
- Provision a high-CPU GCE VM (e.g. `n2-standard-16`, 200 GB pd-ssd), install the
  toolchain (`assets/build-vm.sh`), clone the repo (a read-only deploy key is the
  clean way to pull a private repo onto the VM), and
  `cargo build --release -p solochain-template-node`.
- Smoke-test with `--dev`: you should see `🏆 Imported #N` AND `finalized #M`
  climbing. If blocks import but finality is stuck, the session/validator-set
  genesis wiring is wrong.

### 4. Keys + genesis → see `references/keys-and-genesis.md`
- Generate the sudo key and, per validator, an sr25519 account (also the AURA key)
  + an ed25519 GRANDPA key (`key generate` / `key inspect --scheme ed25519`).
- Build a plain chain spec (`build-spec --chain local`), patch the
  `genesis.runtimeGenesis.patch` with your real keys **using Python, not jq** (jq
  mangles u128 balances), then `build-spec --raw` → `chainspec-raw.json`.
- Generate stable libp2p node keys for the bootstrap validators (fixed peer IDs →
  stable bootnodes).
- Upload the node binary, `chainspec-raw.json`, and `nodekeys/<name>` to the GCS
  artifacts bucket.
- Keep all secret seeds **off the repo and off GCS** (validator session keys are
  inserted directly into each node's keystore; see the reference).
- *(optional)* **Pre-seed the founder's principal channel at genesis** — `pallet-metarium`'s
  `GenesisConfig { principal_channels }` (LIVE on `MetariumProject/Metarium` main — the inventory
  map from PRs #1+#2 was renamed to `principal_channels` in PR #5; fork `main`) lets a fresh chain
  ship address→inventory resolution with **no runtime upgrade per new operator**. Add
  `"metarium": {"principalChannels": [[founder, 1]]}` to the spec patch. The template ships
  no live seed — operators seed their own. See `references/keys-and-genesis.md` →
  "Pre-seed the founder's principal channel" and `references/runtime-wiring.md` §6.

### 5. Deploy nodes → see `references/gcp-fleet.md` (Fleet)
- Deploy **the topology chosen in §2.4** — T1: one combined node with **`--role validator-archive`**
  (node.sh sets `--validator --pruning archive --blocks-pruning archive --unsafe-rpc-external
  --rpc-methods safe --rpc-cors all` — a validator REFUSES plain `--rpc-external`, gotcha #17, so the
  role uses `--unsafe-rpc-external`, in-VPC only); T2: one `--role validator` (RPC localhost) + one
  `--role archive`.
- Reserve static IPs, create firewall rules (p2p tcp/30333 for tag `mnem-node`;
  http/https for tag `mnem-public`), create the artifacts bucket.
- Use `assets/mnemctl up <name> --role validator-archive|validator|archive|full [--bootnodes …]`.
- **Validator session keys**: set the `mnem-session-secret` metadata attr to the SM secret holding the
  validator's session-key mnemonic → node.sh auto-inserts aura+gran into the keystore on boot (a rebuilt
  validator self-heals; the node SA needs `secretmanager.secretAccessor` on that secret). Otherwise insert
  them manually post-boot (step 4 / gotcha #16).
  Each node's GCE startup-script is `assets/node.sh`, which downloads artifacts and
  writes a `mnem-node` systemd unit, parameterized entirely by instance metadata.
- For **validators**, after boot insert the session keys (aura + gran) into the
  keystore and restart — only then do they author.
- Confirm: all nodes share one genesis hash, validators show `🏆 Imported` +
  `finalized` advancing, others sync with peers.

### 6. Client access — public RPC + TLS → `assets/public-tls.sh`
- The public/full node serves RPC on localhost; put nginx in front (proxy 80/443 →
  `127.0.0.1:9944` with WebSocket upgrade) so https/wss work. certbot needs a DNS
  A record pointing at the node first (DNS-only / grey-cloud for the HTTP-01
  challenge).
- **No-public-RPC design target → see `references/light-client-gateway.md`.** Instead of
  exposing RPC, clients use a **smoldot light client** over **gated reserved-peering** to a
  gateway node (verified, no node fork). Prefer this for new/permissioned deployments; the
  nginx public-RPC path above is the legacy/open mode.
- **Human chain UI = the Portal.** `<org>/<chain>-portal` is a themed fork of
  **polkadot-js/apps** (v0.171.1) — the full Metarium/Substrate UI (defaults to
  `wss://<rpc-host>`, repoint at any chain's RPC). Use it as the ready-made operator
  console for a chain.
- **Lightweight per-archive EXPLORER (repurpose the Portal).** For a mnem tenant archive, ship
  a slim **state browser** — reads the archive's chain RPC directly (ws/wss), **no DB**,
  latest blocks held in an in-memory **cache** (`chain_subscribeNewHeads`) + on-chain state
  queries — NOT a full block explorer/indexer. Repurpose polkadot-js: prefer a slim
  `@polkadot/api` build (the full `apps` UI is heavy) reusing `<chain>-portal`'s theming.
  Its code lives in its own repo and is **forkable into the ARCHIVE's codebook** (kilai) so
  each archive improves its explorer separately; it takes **NO separate codebook** (rides the
  archive's shared one) and may be shipped as a per-archive mnem application.

### 7. Recovery & local bootstrap → see `references/recovery.md`
> **mnem TENANT archives: the chain's code+genesis home is a CODEBOOK, not GitHub** (see
> `references/gotchas.md` #18). A per-custodian own-chain stood up by the mnem-cloud provisioning loop is
> self-describing from its OWN chain+content plane: push the chain-creating code (the fork tree = identity
> rename + genesis spec + build recipe) to a **codebook** via the `kilai` git-over-books flow, as the
> archive's **first non-system channel** (after the custodian's system channels — request-book, inventory).
> Sequence: chain up → **services up (content plane)** → custodian channels → codebook push. The GitHub flow
> below is the STANDALONE (non-tenant) path; keep it for chains you run directly.

Make the chain reconstructable from two durable sources, so node-disk backups
aren't the safety net:
- **GitHub = genesis.** Commit `genesis/chainspec-raw.json` (it embeds the genesis
  wasm under the `:code` key) + the extracted `*.wasm` + a `GENESIS.md` recording the
  genesis hash. `ops/genesis-to-github.sh` regenerates this after any genesis change.
- **Block dumps = history.** `ops/backup-blocks.sh` runs `export-blocks` on an archive
  node and uploads to `gs://<bucket>/blocks/` (the node SA, unlike the build VM's,
  has write scope). By default it appends finalized RANGES (`blocks/ranges/<from>-<to>.{bin,sha256,json}`,
  create-only, `.json` last) and restarts the node whatever happens; `FULL=1` also writes the one-file
  dump. Recover from ranges with `recover-chain.sh --ranges <prefix or dir>`. A block explorer indexing the chain is the human view + a second
  source.
- **Recover** with `ops/recover-chain.sh`: clone genesis from GitHub → `import-blocks`
  a dump on top → start; the node live-syncs anything newer from peers. Validated:
  `import-blocks` re-initializes the *same* genesis hash, so a recovered chain is
  provably identical.
- **Local setups require GitHub access** — that's how the operator obtains the genesis
  wasm; the local chain then shares production's exact genesis.

### 8. Operate
- **Add a validator on a live chain:** new node syncs → `author_rotateKeys` on it →
  validator account submits `session.setKeys` → sudo
  `validatorSet.addValidator(account)` → active next session.
- **Rotate sudo:** `sudo.sudo(sudo.setKey(<new>))`.
- **Forkless runtime upgrade:** rebuild wasm → `sudo.sudo(system.setCode(<wasm>))`.
- **Grow token supply:** sudo only — `sudo.sudo(balances.forceSetBalance(<acct>, <amt>))`.
- **Regenesis in place (scrap + restart a chain on the SAME fleet, NEW genesis).** When a chain's state is
  a write-off (a botched founding, junk channels) and you'd rather start clean than do surgery: keep the
  fleet + the chain name + the keys, but ship a **fresh genesis**. Recipe (validated live): (1) build the
  node binary at the runtime you want AT genesis (a fresh spec-N genesis wants the spec-N binary —
  `build-spec` bakes the binary's native runtime wasm into `:code`, so a chain born at spec-100 + `setCode`'d
  to 103 still has spec-100 in genesis; building from the spec-103 binary yields a **new genesis hash for
  free** because the genesis `:code` differs); (2) `build-spec --raw` a new chainspec reusing the SAME sudo +
  validator accounts (100 MAI to sudo) — do NOT genesis-seed `principalChannels` if you'll run
  `found_deployment` after (provision-once trap); (3) publish binary + chainspec to the artifacts bucket
  (back up the old ones first); (4) per node: `systemctl stop mnem-node` → **purge
  `/var/lib/mnem/chains/<id>/{db,network}` but KEEP `keystore` + `node-key`** (so validators re-author
  immediately + peer IDs/bootnodes stay stable) → drop in the new binary + chainspec → restart; (5) verify a
  NEW `chain_getBlockHash(0)`, best + finalized advancing, empty state. All post-genesis on-chain state is
  gone by design — this is deletion, so confirm hard first.

## Gotchas — read before you start

The deployment hit a series of traps that each cost a build/deploy cycle. They are
documented with root causes and fixes in **`references/gotchas.md`**. The
highest-impact ones: pin the Rust toolchain (newer Rust hard-errors on the SDK's
`#[deprecated]` usage); use `curl -f` when reading optional GCE metadata; clean the
destination file in the GCS downloader on non-200; pass comma-containing values
(bootnodes) via `--metadata-from-file`, not `--metadata`. Skim that file first — it
will save you hours.

## Bundled assets
- `assets/node.sh` — metadata-driven node bootstrap (GCE startup-script).
- `assets/mnemctl` — on-demand node launcher (`up`/`down`/`list`/`logs`/`ssh`).
- `assets/build-vm.sh` — build-VM toolchain installer.
- `assets/public-tls.sh` — nginx + certbot for the public RPC node.
- `assets/rust-toolchain.toml` — the toolchain pin to drop at the repo root.
- `assets/validator-set-pallet/` — the vendored minimal validator-set pallet
  (Cargo.toml, src/lib.rs, src/weights.rs) ready to copy into
  `templates/solochain/pallets/validator-set`.
- `assets/genesis-to-github.sh` — publish genesis (raw spec + extracted wasm) to the repo.
- `assets/backup-blocks.sh` — archive-node `export-blocks` → append-only finalized ranges in GCS
  (`FULL=1`: the one-file dump too).
- `assets/recover-chain.sh` — rebuild a node from GitHub genesis + a block dump, or `--ranges`.
- `references/recovery.md` — the full GitHub-genesis + block-dump recovery design.
