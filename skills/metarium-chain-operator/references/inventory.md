# The inventory contract — `ops/inventory.md`

`inventory.md` is the **single canonical record of a chain's infrastructure**, committed
to the chain's own repo at `ops/inventory.md`. It is the answer to "what nodes exist,
how do I reach them, and who holds the keys that keep this alive" — so the operator never
has to *discover* the fleet by scanning the cloud.

Distinction from the registry: the **registry** (memory) says *which chains exist and
where to find each one*; **inventory.md** (repo) is the *full detail of one chain's
fleet + keys*. The registry's `Inventory:` field points here.

**Consumed by mnem-arann supervision.** This inventory is not just a human record — it is the
**watchlist the custodian devops loop (`mnem-arann`) health-checks every cycle**: for each node
row it probes host disk %, node-service liveness, and chain-height advance (mnem-arann skill →
"Infrastructure health (nodes + disk)"). A node missing from (or stale in) this table is a
node nobody is watching — the canonical way a disk silently fills to 100% and crash-loops a
node (truncating RocksDB `db_version` → `Database version cannot be read`) until the public
RPC dies while validators keep producing. The monitoring is only as complete as this list.

## The iron rule

**Every topology or key change updates `inventory.md` in the same unit of work, and the
change is committed.** Create a node → add its row. Destroy a node → remove its row (and
note it in the changelog). Rotate the sudo key → update the custody table. Re-IP a node →
update its address. Then `git commit`. Reporting a node operation as "done" before the
inventory reflects it is incomplete work.

If you ever reconcile by running `gcloud compute instances list` and find a node the
inventory didn't list, that is an incident: add it, note in the changelog how it was
missed, and commit.

## Required sections

A complete `inventory.md` (template in `assets/inventory-template.md`) has:

1. **Header** — chain id, genesis hash, GCP project/zone, artifacts bucket, last-updated
   date. Genesis hash anchors that this inventory describes *this* chain.

2. **Nodes table** — one row per node. Columns:
   `name | role | machine | disk | zone | internal IP | external IP | static-IP name |
   p2p peer id | RPC exposure | status | purpose`.
   - role ∈ validator / archive / full(public) / build(ephemeral).
   - RPC exposure: `localhost-only` (validators), `external` (archive, internal use),
     `public:443` (the public full node behind nginx).
   - peer id matters for bootnodes — record it (validators have stable, pre-generated
     node keys; others generate on boot).

3. **Network & interfaces table** — every externally reachable surface:
   `interface | host/endpoint | port | backing node | TLS | firewall tag | notes`.
   Covers: public RPC (`https/wss://<host>` :443 → rpc node), p2p (:30333, tag
   `mnem-node`), prometheus (:9615 if exposed), the DNS A record, the artifacts bucket
   URL. This is the list the user reaches for when something is "down".

4. **Key custody & responsibilities table** — the part that's usually missing and most
   dangerous to lose. One row per key/secret:
   `key | purpose | type | where stored | held by | rotation/recovery`.
   Enumerate **all** of these (see next section). "held by" = the human/role
   accountable; "where stored" = the exact location (path / secret manager / vault).
   **Never put secret material in this file** — only its location and custodian.

5. **Genesis & recovery pointers** — genesis hash, `genesis/chainspec-raw.json` +
   extracted wasm sha256, latest block-dump location (`gs://<bucket>/blocks/latest.bin`),
   and a one-line "to recover: see ops/RECOVERY.md".

6. **Changelog** — dated lines: every node add/destroy, key rotation, sudo handover,
   runtime upgrade. This is the audit trail that explains how the fleet got to its
   current shape.

## The complete key/secret checklist (for the custody table)

A Metarium solochain is kept alive by these secrets — every one needs a custodian and a
location, or it's a single point of failure waiting to be discovered the hard way:

| Key / secret | Purpose | Typical location |
|---|---|---|
| **Sudo seed phrase** | Root of the chain — every privileged extrinsic, supply, validators, runtime upgrades | off-repo secrets file (e.g. `keys/<chain>-keys-secret.json`), ideally also a vault |
| **Validator account seeds** (one per validator) | sr25519 account = AURA authoring key | same secrets file |
| **Validator GRANDPA keys** (ed25519, derived per validator) | block finality | same secrets file (derived from the account seed) |
| **Session keystores on each validator** | the inserted aura+gran keys the node actually authors with | `/var/lib/<svc>/chains/<id>/keystore` on the VM (not in any file off-box) |
| **libp2p node keys** (bootnode validators) | stable peer IDs → stable bootnode multiaddrs | `gs://<bucket>/nodekeys/<name>` + local `artifacts/nk-<name>` |
| **GCP service-account key** | what `mnemctl`/node VMs use to touch compute + GCS | off-repo JSON (e.g. `<project>-<id>.json`) |
| **GitHub deploy key** (read-only) | pulling the private repo onto the build VM | generated on the build VM; public half is a repo deploy key |
| **DNS / Cloudflare API token** | the public RPC A record | secrets manager / off-repo |
| **TLS private key** (Let's Encrypt) | https/wss on the public node | `/etc/letsencrypt` on the rpc node (auto-renew via certbot) |

Genesis (`chainspec-raw.json` + wasm) is **not secret** — it's committed to the repo on
purpose, as the durable block-0 source.

## Where it lives vs. what's there today

The canonical path is `ops/inventory.md`. For an existing chain whose data is currently
split across `ops/DEPLOYMENT.md` (topology) and `ops/README.md` (procedures), generate
`inventory.md` from the template, pull the node/interface/key facts into it, and make it
the source of truth — leave DEPLOYMENT/README as narrative docs that *link to*
inventory.md rather than duplicating the tables (duplication is how they drift).

## Updating it as part of node ops

`references/node-operations.md` treats the inventory update as a mandatory step of every
`up`/`down`. The sequence is always: do the cloud action → update `inventory.md` (+
registry if the public surface changed) → `git add ops/inventory.md && git commit` →
then report.
