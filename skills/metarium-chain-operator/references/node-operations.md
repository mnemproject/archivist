# Node operations — add, destroy, back up, cost

The cloud mechanics are provided by the chain repo's `ops/mnemctl` (and the identical
copy in the deployment skill's `assets/mnemctl`). This file is the operator's procedure
around them: the mandatory inventory/registry updates, and the **archive backup safety
guard** that prevents irreversible history loss.

`mnemctl` defaults: project `<your-gcp-project>`, zone `<your-zone>` (e.g.
`asia-southeast1-b`), SA `<your-service-account>@<your-gcp-project>.iam.gserviceaccount.com`,
image `ubuntu-2204-lts`, machine `e2-standard-4`. Override per-chain from the registry.
Subcommands:
`up <name> --role validator|archive|full [--ip <addr-name>] [--bootnodes <multiaddr,…>]`,
`down <name>`, `list`, `logs <name> [-f]`, `ssh <name>`.

## Adding a node

1. **Resolve the chain** (registry) and read current `inventory.md` for the bootnode
   multiaddrs (`/ip4/<ip>/tcp/30333/p2p/<peerid>` of the two bootstrap validators).
2. **Reserve a static IP** if the node needs a stable address (validators/public node do;
   transient full nodes may not): `gcloud compute addresses create <chain>-<name>-ip --region=<region>`.
3. **Create the node:**
   ```bash
   mnemctl up <name> --role <validator|archive|full> [--ip <chain>-<name>-ip] --bootnodes "$BN"
   ```
   - `full` also gets the `mnem-public` firewall tag (80/443). validators/archive get
     `mnem-node` (30333) only — their RPC stays off the public internet.
   - Pass multi-bootnode values via the `--bootnodes` flag (mnemctl writes them to a
     metadata *file* — commas break `--metadata`).
4. **If it's a validator**, it won't author until its session keys are inserted: on the
   synced node `author_rotateKeys` → the validator account submits `session.setKeys(<result>,"0x")`
   → sudo `validatorSet.addValidator(<account>)` → active next session (e.g. ~Period=100
   blocks ≈ 10 min). Full procedure: deployment skill `keys-and-genesis.md` §"Adding
   a validator later". For a fresh genesis validator instead, insert aura+gran from the
   secret phrase (§4 there).
5. **Verify** it syncs: shares the genesis hash, `best:` rising, peers ≥ 1.
6. **Record it (mandatory):** add the node row to `ops/inventory.md` (name, role, machine,
   disk, zone, IPs, static-IP name, peer id, RPC exposure, purpose); if it changed the
   public surface, update the interfaces table and the registry. `git commit`. Then report.

## Destroying a node

1. **Resolve the chain and identify the node's role from `inventory.md`** — the guard
   below depends on it.
2. **If the node is the/an archive node → run the Archive backup safety guard first
   (next section). Do not skip.**
3. If it's a **validator** in the active set, remove it from consensus *before* destroying
   so the set stays healthy: sudo `validatorSet.removeValidator(<account>)` (respect
   `MinValidators=1`; never drop below it). Then destroy.
4. **Destroy:** `mnemctl down <name>`. Note: `mnemctl down` deletes the **instance**.
   Check whether the **boot disk and static IP** are also released or left dangling —
   a released-but-reserved static IP and an orphaned disk both keep billing
   (`gcloud compute disks list`, `gcloud compute addresses list`). Decide explicitly and
   tell the user which you removed.
5. **Record it (mandatory):** remove the node row from `inventory.md`, add a dated
   changelog line ("destroyed <name>, backup verified at <location>"), update the registry
   if a public endpoint moved. `git commit`. Then report.

## Archive backup safety guard (irreversible-loss prevention)

**Prime directive #3: never destroy an archive node or its disk without a verified,
restorable backup.** The archive holds the only full, pruning-free copy of history on the
fleet. Before `mnemctl down` on an archive, or `gcloud compute disks delete` of an archive
disk, ALL of these must hold — verify, don't assume:

1. **A fresh block dump exists.** Check `gs://<bucket>/blocks/latest.bin` exists and its
   timestamp is recent relative to the current head:
   ```bash
   gcloud --project=<project> storage ls -l gs://<bucket>/blocks/
   ```
   If stale or missing, **make one first** via `ops/backup-blocks.sh` on the archive
   (it stops `mnem-node`, `export-blocks --binary --from 1`, uploads `latest.bin` +
   a timestamped copy). Don't destroy until the fresh dump is uploaded.
2. **The dump covers up to ~current head.** Compare the dump's height to the chain head
   (Quick status). A dump far behind head means recent history would be lost — refresh it.
3. **The dump is restorable (proven, not assumed).** Genesis + a block dump must
   reconstruct the chain. Verify by importing into a throwaway base-path and confirming
   the genesis hash matches and it reaches the dump height:
   ```bash
   <chain>-node import-blocks --chain genesis/chainspec-raw.json --base-path /tmp/verify --binary <dump>
   <chain>-node --chain genesis/chainspec-raw.json --base-path /tmp/verify --tmp & # check best == dump height, genesis hash matches
   ```
   (Or use the deployment skill's `ops/recover-chain.sh`.) `import-blocks` re-initializes
   the *same* genesis hash, which is the proof the recovered chain is identical.
4. **Genesis is in GitHub.** Confirm `genesis/chainspec-raw.json` + extracted wasm are
   committed (recovery needs genesis + dump). If not, run `ops/genesis-to-github.sh` and
   commit first.
5. **There is a second archive, OR the user explicitly accepts the gap.** Ideally don't
   tear down the *only* archive without a replacement archive already synced. If the user
   insists, state plainly that history older than the dump survives only via the dump +
   GitHub genesis, and get explicit confirmation.

Only when 1–4 hold (and 5 is addressed) may you destroy. Record the backup location in
the inventory changelog.

### Recommended archive backups (offer proactively)
- **GCS dump on a schedule:** cron `ops/backup-blocks.sh` hourly/daily on the archive →
  `gs://<bucket>/blocks/`. The cheap always-on baseline.
- **Local archive copy (hybrid):** run a local archive full node
  (`--pruning archive`) that syncs from the bootnodes — a continuously-updated off-cloud
  replica of full history. The strongest protection; recommend it for any chain the user
  cares about. (This is the archive arm of the hybrid deploy mode.)
- **Periodic dump pulled local:** `gcloud storage cp gs://<bucket>/blocks/latest.bin ./`
  on a schedule so a copy lives off GCP too.
- A block explorer / indexer pointed at the RPC is a third, queryable copy of history.

## Cost (for "what does this cost")

List instances, disks, and addresses, then estimate at GCP list prices (730 h/mo,
region from the registry; asia-southeast1 figures below):

```bash
gcloud --project=<project> compute instances list --format="table(name,machineType.basename(),status)"
gcloud --project=<project> compute disks list     --format="table(name,sizeGb,type.basename(),users.basename())"
gcloud --project=<project> compute addresses list --format="table(name,address,status,users.basename())"
```

Rules of thumb (asia-southeast1, list price):
- **e2-standard-4** (4 vCPU/16 GB): ~$124/mo each running. (SUD can cut ~20%.)
- **pd-ssd:** ~$0.20/GB/mo → 100 GB ≈ $20, 200 GB ≈ $40, 500 GB ≈ $100.
- **Static external IP in use:** ~$3.65/mo each.
- **Stopped VM:** $0 compute but its **disk still bills** — flag idle disks (e.g. a
  build VM's 200 GB ≈ $40/mo for nothing; snapshot+delete to save it).

A typical 4-node fleet ≈ **$730/mo** (4× e2-standard-4 + ~1.1 TB pd-ssd + 4 IPs),
plus egress (unknown without billing; small for low traffic). Offer to pull real spend
with Cloud Billing if they want exact numbers rather than list-price estimates.
