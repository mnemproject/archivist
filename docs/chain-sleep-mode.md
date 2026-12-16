# Chain sleep mode — decommission a chain tenant into a project on another chain, and wake it later

Status: DESIGN AGREED 2026-11-26 (decisions §6), nothing built or run yet. First subject: `example-studio` (project
`<tenant-project>`, chain genesis `0x6f5fda29…3225`). Host chain: `mnembyte`.

Builds on, and does not replace: `docs/deployment-lifecycle.md` §4–§5 (decommission and restore,
no chain mutation), `docs/chain-tapping-plan.md` (tap disks, block ranges §4.3), the skills
`mnem-custodian-decommission`, `mnem-sudo-decommission`, `mnem-restore`, `mnem-accession`.

## 0. The idea

A chain that is not needed for a while goes to **sleep**: everything needed to rebuild it is kept as a
**project on another, running chain** (the host), and the tenant's GCP footprint is torn down. Waking
it rebuilds the same chain (same genesis hash, same head) from that project.

The sleeping chain's project on the host has two books:

| book | role | holds |
|---|---|---|
| **code book** (`chain-<name>` codebook) | how to run it | chain code ref (repo@commit, `spec_version`, runtime wasm), `chainspec-raw.json` VERBATIM, node launch config, the backup + recover scripts at the version used, the tenant's service manifest (image digests, non-secret env, App Engine index version, the control-plane `Custodian` record), the restore manifest, the wake runbook |
| **data book** (the chain's "disk") | the archive node's chain | `chain/blocks/<from>-<to>.bin` + `.sha256` + `.json` (flat, the same layout as a tap volume's `chain/blocks/`) and the final **sleep record**. Every leaf is an attested kuri (data-book rule). Only what brings the chain back up |

**The host project saves the archive node's chain, never the channels' contents.** The contents of
the books (sealed blobs in the content store) are the tap's job, internal to the chain: tap disks,
with their location manifests in the chain's own tapping book. Waking the chain from the host brings
back every channel's `root_kuri`; the tap disks bring back the bytes those roots name.

While the chain is awake, its node writes into the data book **as a session writer, now and then**
(a seat on the host chain). Going to sleep is one last write past the last tap, a verification, and
then the stop. Nothing on the sleeping chain is written past F (§3), so waking is a replay plus a restart.

Two copies of the chain, always: the **host data book** (online, on another chain) and the tap
disk's `chain/blocks/` (offline). The contents have their own copies on the tap disks. Teardown waits
for both the chain copy and the content tap to verify.

## 1. One-time setup (per sleeping chain)

1. **Host project.** On mnembyte, file `new_project` with target `chain-example-studio`,
   `role: owner`, `codebook_source: empty`. The custodian (mnembyte) approves it. That gives one code
   book and one data book under the project.
2. **Node seat.** Mint a dedicated identity for the chain's node on the host (`chain-<name>-node`),
   seat it as `data-editor` on the data book (`join_project` + `grant_write`, the
   `join-accepted-is-not-seated` order), and give it a small host-chain balance for its anchors. The
   node's host key lives in the tenant's Secret Manager while awake (`node-host-key`), and in the vault.
3. **Code book, first push** (kilai, from the operator's machine): chainspec verbatim at
   `chain/chainspec-raw.json` (from `gs://<tenant-project>-artifacts/chainspec-raw.json`, via `push-spec`), code ref + `spec_version` read live over RPC,
   node config, the scripts, the service manifest.
4. **Ranges, not full dumps.** The node's cron must run the range exporter (`backup-blocks.sh`, T4/T5),
   and not the old weekly full dump. example-studio still runs the old one
   (`blocks/metarium-blocks-<date>.bin`, 111 MB on 2026-11-22, all of history every time), so
   re-install the cron first (deployment step, on the custodian's word).

## 2. Awake: periodic session writes

A second sink on the node's existing cron, after the range lands in the artifacts bucket:

- **push the new range** into the data book (`chain/blocks/…`, every leaf attested), as a kilai remote-actant
  session write over the host's relay + media gateway (no node access to the host needed);
- **on a runtime upgrade** (`spec_version` changed), push the new runtime and code ref to the code book;
- **pull** is the reverse and is used only when waking (§4) or when replay-checking.

Cadence: weekly with the range export (blocks are small: under 120 MB for all of this chain's
history). The node never pushes content: the tap does content (§3 step 3).

## 3. Going to sleep (the decommission)

Each step is presented and waits for the operator's word. Step numbers are stable.

**The chain keeps making blocks.** The chain runs AURA + GRANDPA, so it authors a block every slot even
with no transactions; its head never stops moving. So the sleep point is not "the head": it is **F**,
the finalized block the last range export ends at (step 4). The sleep record's final hash is the hash
of block F. A chain woken from the book resumes at F; the empty blocks the old node made after F are
dropped, and the old node must never run again once the chain is woken from the book (§4).

1. **Preconditions.** Host project and node seat exist (§1); the code book holds the chainspec (§1.3).
   The node has NO public RPC, checked live: no extra entry in the tenant's deployment config `rpcs`,
   no `public-tls` / nginx on the node, no firewall rule opening 9944 or 30333 beyond the connector
   range, and no other VM in the node's network (`default-allow-internal` opens every port to it). (example-studio: services reach the node at its reserved internal IP 10.0.0.10.)
   **A recent tap is required**: the chain's tap series exists and its last tap completed and verified.
   Without one, decommission does not start. The tap that makes the sleep safe is step 6's, which ends
   at F.
2. **Freeze writes.** Scale `intake`, `autoapprover`, `custodian-session`, `mnem-toolbox`,
   `custodian-signer` to zero (`--scaling=0`) and pause the Cloud Tasks queues. From here only the
   operator anchors, and only in step 3. Keep `chain-relay`, the node and the index up.
3. **Content tap and its manifests (the last anchor).** Tap content past the previous tap
   (`ops/shelf.py tap`), verify, and file that tap's location manifests into the chain's own tapping
   book (`ops/stage-locations.py`). This is the LAST write to the sleeping chain. (Check first that the
   room's push still lands with the step-2 services at zero.) Once that anchor is finalized, close
   every write path into the node at once. Every Cloud Run service that reaches the node — `chain-relay`,
   `concierge-hands` if deployed, anything added later — does so through the VPC connector, and the
   connector also has an IMPLICIT allow rule that never shows in `firewall-rules list`, so disabling
   `allow-run-connector-to-rpc` is not enough. Add a DENY that outranks both:
   `gcloud compute firewall-rules create deny-connector-to-node --network=default --direction=INGRESS
   --action=DENY --rules=tcp:9944 --source-ranges=<connector range> --target-tags=mnem-node --priority=900`,
   and scale `chain-relay` (and `concierge-hands`, if present) to zero. Prove the cut live: a probe from a
   connector-attached revision gets no answer on 9944 (never infer it from the rule list). The tap reaches
   the node over the IAP tunnel (port 22, forwarded on the VM itself), which this rule does not touch.
   Resume = delete `deny-connector-to-node`.
4. **Last range → F.** Disable the node's weekly `backup-blocks.sh` cron (it would write a range past
   F). Then run `backup-blocks.sh` by hand from the end of the last range to the finalized head, after
   step 3's anchor is finalized. Its `to` is **F**, its `to_hash` is **H(F)**. Push it to the host data
   book (`ops/chain-book.py push-ranges`).
5. **Replay proof.** Pull every range from the DATA BOOK and the chainspec from the CODE BOOK, import
   them into a scratch node (`recover-chain.sh --spec … --ranges …`), and check the scratch node's block
   F hash equals H(F). This is the only proof that the books rebuild the chain. No proof → no step 9.
6. **Final tap (closes the disk at F).** Tap again: it copies the tapping book's new blobs from step 3
   and the final range. Gates: the tap's block `to_height` = F and `to_hash` = H(F); every channel's
   tapped root equals its `root_kuri` at F, read at block H(F) on the archive node (which keeps state at
   every block), not from the tap record (a tap reads roots at its own, later, finalized head). Its own manifests are not filed (that would be a write after
   F); they stay on the volume under `manifests/` and staged on the machine, and the tap record says so.
   Close the volume.
7. **Keys.** No key bytes go into either book. Record custody pointers in the restore manifest:
   validator/session/node keys, sudo, custodian, the node's host key. The book keys are escrowed by K2
   as LEAVES of the custodian's home book (`/keyring/escrow/…`), which is content: the blocks hold only
   that book's root, and the bytes are on the tap disks. Waking therefore needs the home book's content
   back from the disks before any key opens with the custodian's 12 words. Move the node keys in
   `gs://…-artifacts/nodekeys/` to the vault before that bucket goes.
8. **Sleep record.** File a `chain_sleep` yObj in the host data book: genesis, F and H(F), each
   channel's `root_kuri` at F (read at block H(F) on the archive node), the range list, the tap series and final tap, the code book commit, the
   key custody pointers, the date. The restore manifest goes into the code book. Read both back on the
   host chain. This is "the mark on another chain".
9. **Check nothing moved past F, flip, then stop.** Read every channel's `root_kuri` at the current
   finalized head; each must equal its root at F, read at block H(F) on the archive node, and the sleep record's. Any difference → a write landed
   after F: go back to step 4. Then move the `Custodian` record to `SLEEPING` FIRST (so nothing that
   reconciles LIVE → running restarts anything), then stop the node VM (instance and disk kept).
10. **Teardown (thorough, later, on a separate word).** Delete the VM + its disk, the VPC connector,
    Cloud Run services, App Engine, queues, the content and artifacts buckets, then (last, optional)
    the GCP project. Gate: steps 3–8 verified, and a wake rehearsal (§4 in read-only mode) has passed
    once from the host books + tap disks.

## 4. Waking (the recommission)

Wake from ONE source. If the VM disk kept at step 9 still exists, either start that node (fast path, its
chain continues past F) or wake from the books (resumes at F) — never both, or the chain forks. After a
wake from the books, delete the old disk.

1. New GCP project (or the old one if kept), node VM from the code book's node config.
2. Build or fetch the node binary at the recorded commit; pull the chainspec from the code book
   (`ops/chain-book.py pull-spec`) and start from it **verbatim** (same genesis hash: every `bookUUID`,
   permalink and grant binds to it).
3. Pull every range from the data book (`pull-ranges`), `recover-chain.sh --spec … --ranges …`, check
   block F's hash equals the sleep record's H(F).
4. Restore validator/session keys from the vault; the chain produces blocks again from F.
5. Content: new content bucket, restored from the TAP DISKS (`replicate_book` disk → store, located by
   the tapping book's manifests plus the final tap's manifests on the volume), the home book first so
   the K2 escrow opens; verify every channel against its `root_kuri` at F.
6. Redeploy services from the service codebooks and image digests; rebuild the index (Datastore) from
   chain + content. Waking in the OLD project: delete `deny-connector-to-node` first, or the redeployed
   services cannot reach the node.
7. Control plane `SLEEPING → LIVE`; file a `chain_wake` record next to the sleep record.

Read-only mode stops after step 3 (+ 5): the chain is browsable without being operated.

## 5. What has to be built

| piece | where | size |
|---|---|---|
| range + chainspec push/pull between a node and the host books, every leaf attested | `ops/chain-book.py` + `backup-blocks.sh` hook | small |
| `recover-chain.sh --spec <file>` (no `REPO` needed) | metarium-chain-deployment | small |
| `chain_sleep` / `chain_wake` yTypes | local types | small |
| `SLEEPING` custodian state | mnem-cloud contracts + tenantctl | small |
| janitor stop fix: `update --no-traffic` does not stop serving; use `--scaling=0` | mnem-cloud billing janitor | small |
| sleep / wake skill (`mnem-chain-sleep`, pointer from mnem-restore) | skills | medium |

## 6. Decisions (settled by the operator, 2026-11-26: "Accept defaults")

1. Host chain = **mnembyte**, project **`chain-example-studio`**.
2. Final custodian state = a new **`SLEEPING`** state (mnem-cloud `states.py`; `SUSPENDED` stays the
   billing pause). Transitions: `LIVE → SLEEPING` and `SUSPENDED → SLEEPING` (step 9), `SLEEPING → LIVE`
   (wake step 7).
3. Teardown depth = **stop first (step 9), full teardown later (step 10)** on its own word, after the
   wake rehearsal passes.
4. The `create_book` request `f3e2c9d6…` ("tapping") filed on the sleeping chain is **kept**: the tap
   is internal to the chain, so its manifests live in the chain's own tapping book. (Briefly marked
   "withdraw" on 2026-11-26; reversed the same day when the operator said the host saves only the
   archive node's chain, and taping takes care of contents.)
5. The node's host-chain seat is a dedicated identity, **`chain-example-studio-node`**.

## 7. Build plan (PR by PR, mnem-build-loop)

Each PR branches off fresh `main` of its repo, is gated by a background reviewer, and merges on green
(standing authorization: "merge on green", 2026-09-07). Conversation line: `save declined`.

| PR | repo | branch | what | acceptance |
|---|---|---|---|---|
| S0 — merged #1010 | mnem-archivist | `chain-sleep/plan` | this doc | committed; §6 decisions recorded |
| S1 — merged #1012 | mnem-archivist | `chain-sleep/records` | `services/content/content/chain_sleep.py`: local yTypes `/ytypes/chain_sleep/` + `/ytypes/chain_wake/` and pure builders, on the `tapping.py` envelope pattern; paths `sleep/<genesis8>/<YYYYMMDDTHHMMSSZ>.yobj` (+ `wake-<YYYYMMDDTHHMMSSZ>.yobj`) | builders validate against their own type; a sleep record without a final block hash, genesis, or one channel root REFUSES; edges use closed predicates only; tests pin each refusal |
| S2 — merged #1013 | mnem-archivist | `chain-sleep/range-book` | `ops/chain-book.py push-ranges <src> --deployment <host> --identity <seat> --book <data book>` (kilai remote-actant push of `blocks/ranges/*.{bin,sha256,json}` into `chain/blocks/` flat, create-only, `.json` last, verifies sha256 before push; skips ranges the book holds), `pull-ranges --to <dir>`, `push-spec` / `pull-spec` (`chain/chainspec-raw.json` in the code book), `recover-chain.sh --spec <file>` (REPO not required with it); optional `HOST_BOOK_PUSH` hook at the end of `backup-blocks.sh` | a range whose sha256 does not match is refused before any write; every written leaf is in the anchored kuri set (data-book rule); a second push writes nothing; pull → `recover-chain.sh --ranges` contiguity check passes on a fixture; `--spec` without REPO passes argument checks; the hook is a no-op when unset |
| S3 — merged mnem-cloud #414 | mnem-cloud | `chain-sleep/sleeping-state` | `CustodianState.SLEEPING` with `LIVE→SLEEPING`, `SUSPENDED→SLEEPING`, `SLEEPING→LIVE`, tenantctl steps `SLEEP` / `WAKE`, janitor treats SLEEPING as stopped, admin loop lists it | transition table tests; billing `evaluate` never resumes a SLEEPING tenant on a top-up |
| S4 — merged mnem-cloud #415 | mnem-cloud | `chain-sleep/janitor-scaling` | `GcloudServiceController`: stop = `services update --scaling=0`; start = `--scaling=auto` (drop `--no-traffic`, which leaves the old revision serving) | argv tests updated; a test names why `--no-traffic` does not stop serving |
| S5 | mnem-archivist | `chain-sleep/skill` | `skills/mnem-chain-sleep/SKILL.md` (sleep §3 + wake §4 as a runbook, gates marked), pointer from `mnem-restore` | skill-name + installed checks pass; every command it names exists at file:line |

Order: S0 first; S1–S4 in parallel; S5 last. Human/infra gates (never run by the loop): every chain
write on either chain, approving the host `new_project` (filed 2026-11-26 as `d2d0944d…` on mnembyte),
seating the node identity, re-installing the node cron, every stop/teardown step, the control-plane flip.
